#include "Pipeline.hh"
#include "Layer.hh"
#include "Workload.hh"
#include "astra-sim/system/RecvPacketEventHadndlerData.hh"
#include "astra-sim/system/SendPacketEventHandlerData.hh"
#include <cstdlib>
#include <map>
#include <sstream>
#include <stdexcept>

namespace AstraSim {
namespace {
struct PipelineReceive : RecvPacketEventHadndlerData {
  Pipeline* pipeline;
  bool forward;
  int microbatch;
  int peer;
  PipelineReceive(Sys* node, const ncclFlowTag& tag, Pipeline* pipeline,
                  bool forward, int microbatch, int peer)
      : RecvPacketEventHadndlerData(node, tag), pipeline(pipeline),
        forward(forward), microbatch(microbatch), peer(peer) {}
};

struct PipelineSend : SendPacketEventHandlerData {
  Pipeline* pipeline;
  bool forward;
  int microbatch;
  int peer;
  PipelineSend(Sys* node, int peer, int tag, Pipeline* pipeline,
               bool forward, int microbatch)
      : SendPacketEventHandlerData(node, node->id, peer, tag),
        pipeline(pipeline), forward(forward), microbatch(microbatch), peer(peer) {}
};

void apply_received(void* opaque) {
  auto* context = static_cast<PipelineReceive*>(opaque);
  context->pipeline->receive_finished(
      context->forward, context->microbatch, context->peer);
  delete context;
}

void apply_sent(void* opaque) {
  auto* context = static_cast<PipelineSend*>(opaque);
  context->pipeline->send_finished(
      context->forward, context->microbatch, context->peer);
  delete context;
}

// Transport callbacks originate on rank LPs; all workload state lives on the
// public scheduling LP, alongside compute events and collective wakeups.
void received(void* opaque) {
  auto* context = static_cast<PipelineReceive*>(opaque);
  context->node->NI->sim_schedule_workload({NS, 0}, apply_received, opaque);
}

void sent(void* opaque) {
  auto* context = static_cast<PipelineSend*>(opaque);
  context->node->NI->sim_schedule_workload({NS, 0}, apply_sent, opaque);
}

void wake_pipeline(void* opaque) {
  static_cast<Pipeline*>(opaque)->advance();
}

bool enabled(const char* name) {
  const char* value = std::getenv(name);
  return value && value[0] && std::string(value) != "0";
}
}  // namespace

Pipeline::Pipeline(Workload* workload, const std::string& schedule,
                   const std::string& ranges)
    : workload_(workload),
      rank_(pipeline_rank(workload->generator->id, workload->all_gpus,
                          workload->model_parallel_npu_group,
                          workload->pipeline_model_parallelism)),
      schedule_(schedule),
      actions_(pipeline_actions(workload->pipeline_model_parallelism,
                                 rank_.stage, workload->GA, schedule)) {
#if !defined(NS3_MTP)
  throw std::runtime_error("explicit PP is currently supported by ns3 only");
#endif
  if (enabled("AS_REPEAT_LAYER_CACHE")) {
    throw std::runtime_error("explicit PP requires AS_REPEAT_LAYER_CACHE=0");
  }
  if (const char* value = std::getenv("AS_PP_NETWORK_ABLATION")) {
    const std::string mode(value);
    if (mode == "dp") {
      network_ablation_ = NetworkAblation::DP;
    } else if (mode == "pp") {
      network_ablation_ = NetworkAblation::PP;
    } else if (mode == "both") {
      network_ablation_ = NetworkAblation::Both;
    } else if (mode != "none") {
      throw std::runtime_error("AS_PP_NETWORK_ABLATION must be none, dp, pp, or both");
    }
    if (network_ablation_ != NetworkAblation::None) {
      if (workload->TOTAL_PASS != 1) {
        throw std::runtime_error("network ablation supports one explicit PP iteration");
      }
      if (workload->generator->id == 0) {
        std::cout << "[PP network ablation] ideal=" << mode << std::endl;
      }
    }
  }
  pipeline_expert_groups(workload->all_gpus, workload->model_parallel_npu_group,
                         workload->pipeline_model_parallelism,
                         workload->expert_parallel_npu_group);
  if (workload->pipeline_model_parallelism > 1 && workload->pp_commsize == 0) {
    throw std::runtime_error("explicit PP needs a nonzero per-rank pp_comm size");
  }
  std::istringstream input(ranges);
  std::string range;
  int previous_end = -1;
  while (std::getline(input, range, ',')) {
    const size_t separator = range.find('-');
    if (separator == std::string::npos) {
      throw std::runtime_error("pp_microbatch_ranges must use inclusive start-end pairs");
    }
    size_t n1 = 0, n2 = 0;
    const int first = std::stoi(range.substr(0, separator), &n1);
    const int last = std::stoi(range.substr(separator + 1), &n2);
    if (n1 != separator || n2 != range.size() - separator - 1 ||
        first < 0 || last < first || last >= workload->SIZE ||
        (previous_end >= 0 && first != previous_end + 1)) {
      throw std::runtime_error("invalid or non-contiguous PP microbatch ranges");
    }
    ranges_.emplace_back(first, last);
    previous_end = last;
  }
  if (ranges_.size() != static_cast<size_t>(workload->GA)) {
    throw std::runtime_error("PP microbatch range count must equal GA");
  }
  bytes_ = static_cast<uint64_t>(workload->pp_commsize * workload->generator->comm_scale);
  if (workload->pipeline_model_parallelism > 1 && bytes_ == 0) {
    throw std::runtime_error("comm_scale must not erase explicit PP payloads");
  }
  received_forward_.resize(workload->GA, rank_.previous == -1);
  received_backward_.resize(workload->GA, rank_.next == -1);
  pipeline_tag(workload->TOTAL_PASS - 1, workload->GA, workload->GA - 1, false);
  const char* stress_stages = std::getenv("AS_PP_DP_STRESS_STAGES");
  if (stress_stages != nullptr) {
    build_dp_stress_tasks(stress_stages);
  } else {
    build_tasks();
  }
}

void Pipeline::build_dp_stress_tasks(const char* stages) {
  if (workload_->TOTAL_PASS != 1 || workload_->expert_parallel_npu_group != 1 ||
      network_ablation_ != NetworkAblation::None) {
    throw std::runtime_error("DP stress requires one Dense iteration and the real network");
  }
  std::vector<bool> selected(workload_->pipeline_model_parallelism);
  std::istringstream input(stages);
  std::string token;
  bool any = false;
  while (std::getline(input, token, ',')) {
    size_t parsed = 0;
    const int stage = std::stoi(token, &parsed);
    if (parsed != token.size() || stage < 0 ||
        stage >= workload_->pipeline_model_parallelism || selected[stage]) {
      throw std::runtime_error("invalid DP stress stage list");
    }
    selected[stage] = true;
    any = true;
  }
  if (!any || std::string(stages).back() == ',') {
    throw std::runtime_error("DP stress needs a nonempty list of stages");
  }
  int rs = -1, ag = -1;
  for (int i = 0; i < ranges_.front().first; ++i) {
    const Layer* layer = workload_->layers[i];
    if (layer->weight_grad_group_type != MockNccl::GroupType::DP ||
        !has_network_communication({i, 2, -1, false, false})) continue;
    if (layer->id == "grad_param_comm" && layer->weight_grad_comm_type == ComType::Reduce_Scatter) {
      rs = i;
    } else if (layer->id == "grad_gather" && layer->weight_grad_comm_type == ComType::All_Gather) {
      ag = i;
    }
  }
  if (rs < 0 || ag < 0) {
    throw std::runtime_error("DP stress needs the Dense DP ReduceScatter and AllGather rows");
  }
  dp_stress_ = true;
  if (selected[rank_.stage]) {
    tasks_.push_back({rs, 2, -1, false, false});
    tasks_.push_back({ag, 2, -1, false, false});
  }
  if (workload_->generator->id == 0) {
    std::cout << "[DP stress] stages=" << stages << " rs_layer=" << rs
              << " ag_layer=" << ag << std::endl;
  }
}

void Pipeline::rendezvous_dp_stress_ag() {
  const int tp = workload_->model_parallel_npu_group;
  const int dp = workload_->all_gpus / (tp * workload_->pipeline_model_parallelism);
  const int group = rank_.stage * tp + rank_.tensor_rank;
  // Workload events run on the public LP. This barrier is per DP group only.
  static std::map<int, std::vector<Pipeline*>> ready;
  auto& members = ready[group];
  members.push_back(this);
  if (members.size() != static_cast<size_t>(dp)) return;
  for (auto* member : members) {
    member->dp_stress_ag_ready_ = true;
    member->wake();
  }
  ready.erase(group);
}

void Pipeline::build_tasks() {
  auto append = [&](int first, int last, bool forward, int action) {
    const size_t begin = tasks_.size();
    if (forward) {
      for (int layer = first; layer <= last; ++layer) {
        tasks_.push_back({layer, 0, action, false, false});
      }
    } else {
      for (int layer = last; layer >= first; --layer) {
        tasks_.push_back({layer, 1, action, false, false});
        tasks_.push_back({layer, 2, action, false, false});
      }
    }
    if (action >= 0 && tasks_.size() > begin) {
      tasks_[begin].action_begin = true;
      tasks_.back().action_end = true;
    }
  };
  // Preserve every existing per-iteration row once. Only microbatch bodies
  // are interleaved; the legacy postamble is kept as a distinct drain phase.
  append(0, ranges_.front().first - 1, true, -1);
  for (size_t action = 0; action < actions_.size(); ++action) {
    const auto& span = ranges_[actions_[action].microbatch];
    append(span.first, span.second, actions_[action].forward, action);
  }
  append(ranges_.back().second + 1, workload_->SIZE - 1, true, -1);
  append(ranges_.back().second + 1, workload_->SIZE - 1, false, -1);
  append(0, ranges_.front().first - 1, false, -1);
}

void Pipeline::trace(const char* event, int action, int layer, int peer) {
  if (!trace_opened_) {
    trace_opened_ = true;
    if (enabled("AS_PP_TRACE")) {
      trace_.open(workload_->path + "/pp_trace_rank" +
                  std::to_string(workload_->generator->id) + ".csv");
      if (!trace_) throw std::runtime_error("cannot open PP event trace");
      trace_ << "tick,rank,stage,replica,tp_rank,pass,event,microbatch,direction,layer,peer,bytes\n";
    }
  }
  if (!trace_.is_open()) return;
  const PipelineAction operation = action < 0 ? PipelineAction{true, -1} : actions_.at(action);
  trace_ << Sys::boostedTick() << ',' << workload_->generator->id << ','
         << rank_.stage << ',' << rank_.replica << ',' << rank_.tensor_rank << ','
         << workload_->pass_counter << ',' << event << ',' << operation.microbatch << ','
         << (action < 0 ? "tail" : operation.forward ? "forward" : "backward") << ','
         << layer << ',' << peer << ',' << (peer < 0 ? 0 : bytes_) << '\n';
  trace_.flush();
}

void Pipeline::post_receives() {
  Sys* sys = workload_->generator;
  for (int mb = 0; mb < workload_->GA; ++mb) {
    for (bool forward : {true, false}) {
      const int peer = forward ? rank_.previous : rank_.next;
      if (peer < 0) continue;
      ++pending_receives_;
      if (ideal_pp_network()) continue;
      const int tag = pipeline_tag(workload_->pass_counter, workload_->GA, mb, forward);
      sim_request request{};
      request.srcRank = peer;
      request.dstRank = sys->id;
      request.tag = tag;
      request.reqCount = bytes_;
      request.reqType = UINT8;
      request.flowTag.sender_node = peer + sys->npu_offset;
      request.flowTag.receiver_node = sys->id + sys->npu_offset;
      request.flowTag.flow_size = bytes_;
      request.flowTag.channel_id = 0;
      request.flowTag.chunk_id = mb;
      request.flowTag.tag_id = tag;
      auto* context = new PipelineReceive(sys, request.flowTag, this, forward, mb, peer);
      sys->NI->sim_recv(nullptr, bytes_, UINT8, peer, tag, &request, received, context);
    }
  }
}

void Pipeline::send(const PipelineAction& action) {
  const int peer = action.forward ? rank_.next : rank_.previous;
  if (peer < 0) return;
  Sys* sys = workload_->generator;
  const int tag = pipeline_tag(workload_->pass_counter, workload_->GA,
                               action.microbatch, action.forward);
  sim_request request{};
  request.srcRank = sys->id;
  request.dstRank = peer;
  request.tag = tag;
  request.reqCount = bytes_;
  request.reqType = UINT8;
  request.layerNum = tasks_[task_].layer;
  request.flowTag.sender_node = sys->id + sys->npu_offset;
  request.flowTag.receiver_node = peer + sys->npu_offset;
  request.flowTag.flow_size = bytes_;
  request.flowTag.channel_id = 0;
  request.flowTag.chunk_id = action.microbatch;
  request.flowTag.tag_id = tag;
  request.flowTag.current_flow_id = tag;
  auto* context = new PipelineSend(sys, peer, tag, this, action.forward, action.microbatch);
  context->flowTag = request.flowTag;
  ++pending_sends_;
  ++sent_messages_;
  trace("send", tasks_[task_].action, -1, peer);
  if (ideal_pp_network()) {
    Sys* receiver = Sys::all_generators.at(peer + sys->npu_offset);
    auto* arrival = new PipelineReceive(receiver, request.flowTag,
        receiver->workload->pipeline, action.forward, action.microbatch, sys->id);
    // Maintain the matching send/receive events without injecting a packet.
    sys->NI->sim_schedule_workload({NS, 0}, apply_received, arrival);
    sys->NI->sim_schedule_workload({NS, 0}, apply_sent, context);
    return;
  }
  sys->NI->sim_send(nullptr, bytes_, UINT8, peer, tag, &request, sent, context);
}

void Pipeline::receive_finished(bool forward, int microbatch, int peer) {
  auto& arrivals = forward ? received_forward_ : received_backward_;
  if (arrivals.at(microbatch) || pending_receives_ == 0) {
    throw std::runtime_error("duplicate PP receive completion");
  }
  arrivals[microbatch] = true;
  --pending_receives_;
  ++received_messages_;
  for (size_t i = 0; i < actions_.size(); ++i) {
    if (actions_[i].forward == forward && actions_[i].microbatch == microbatch) {
      trace("receive", i, -1, peer);
      break;
    }
  }
  advance();
}

void Pipeline::send_finished(bool forward, int microbatch, int peer) {
  if (pending_sends_ == 0) throw std::runtime_error("duplicate PP send completion");
  --pending_sends_;
  for (size_t i = 0; i < actions_.size(); ++i) {
    if (actions_[i].forward == forward && actions_[i].microbatch == microbatch) {
      trace("send_complete", i, -1, peer);
      break;
    }
  }
  // Network callbacks can run in a different context from the compute wakeup.
  wake();
}

bool Pipeline::communication_finished(const Task& task) const {
  const Layer* layer = workload_->layers[task.layer];
  if (task.phase == 0) return layer->fwd_pass_datasets.empty();
  if (task.phase == 1) return layer->input_grad_datasets.empty();
  return true;  // Keep the original asynchronous DP/weight-gradient semantics.
}

void Pipeline::trace_dp_tail(const char* event, int layer) {
  if (layer < ranges_.front().first || layer > ranges_.back().second) {
    trace(event, -1, layer);
  }
}

bool Pipeline::has_network_communication(const Task& task) const {
  const Layer* layer = workload_->layers[task.layer];
  const uint64_t size = task.phase == 0 ? layer->fwd_pass_comm_size
                        : task.phase == 1 ? layer->input_grad_comm_size
                                          : layer->weight_grad_comm_size;
  const ComType type = task.phase == 0 ? layer->fwd_pass_comm_type
                       : task.phase == 1 ? layer->input_grad_comm_type
                                         : layer->weight_grad_comm_type;
  if (size == 0 || type == ComType::None) return false;
  const auto group = task.phase == 0 ? layer->fwd_pass_group_type
                     : task.phase == 1 ? layer->input_grad_group_type
                                       : layer->weight_grad_group_type;
  const int tp = workload_->model_parallel_npu_group;
  const int pp = workload_->pipeline_model_parallelism;
  const int ep = workload_->expert_parallel_npu_group;
  const int dp = workload_->all_gpus / (tp * pp);
  // Singleton groups have no MockNccl communicator and perform no network IO.
  // Their local computation still runs, but neither a gate nor a stream is needed.
  switch (group) {
    case MockNccl::GroupType::TP: return tp > 1;
    case MockNccl::GroupType::DP: return dp > 1;
    case MockNccl::GroupType::EP: return ep > 1;
    case MockNccl::GroupType::DP_EP:
      return (ep > dp ? workload_->all_gpus / (pp * ep) : dp / ep) > 1;
    default: throw std::runtime_error("unsupported explicit PP collective group");
  }
}

void Pipeline::issue(const Task& task) {
  Layer* layer = workload_->layers[task.layer];
  if (task.phase == 0) {
    if (layer->fwd_pass_comm_size > 0 && layer->fwd_pass_comm_size < 4096) {
      layer->fwd_pass_comm_size = 4096;
    }
    layer->issue_forward_pass_comm(SchedulingPolicy::None, CollectiveBarrier::Blocking);
  } else if (task.phase == 1) {
    layer->issue_input_grad_comm(SchedulingPolicy::LIFO, CollectiveBarrier::Blocking);
  } else {
    if (layer->weight_grad_group_type == MockNccl::GroupType::DP) {
      trace_dp_tail("dp_collective_issue", task.layer);
    }
    layer->issue_weight_grad_comm(SchedulingPolicy::FIFO, CollectiveBarrier::Non_Blocking);
  }
}

void Pipeline::call(EventType, CallData*) { wake(); }

void Pipeline::wake() {
  workload_->generator->NI->sim_schedule_workload({NS, 0}, wake_pipeline, this);
}

void Pipeline::advance() {
  if (advancing_) {
    resume_ = true;
    return;
  }
  advancing_ = true;
  do {
    resume_ = false;
    step();
  } while (resume_);
  advancing_ = false;
}

void Pipeline::step() {
  Sys* sys = workload_->generator;
  if (workload_->completion_recorded) return;
  if (!started_) {
    started_ = true;
    trace("iteration_start", -1);
    if (!dp_stress_) post_receives();
  }
  if (Sys::boostedTick() < compute_until_) return;
  if (task_ == tasks_.size()) {
    if (pending_receives_ != 0 || pending_sends_ != 0) return;
    if (sys->streams_finished != sys->streams_injected) {
      if (!workload_->registered_for_finished_streams) {
        sys->register_for_finished_stream(this);
        workload_->registered_for_finished_streams = true;
      }
      return;
    }
    trace("iteration_end", -1);
    ++workload_->pass_counter;
    if (workload_->pass_counter == workload_->TOTAL_PASS) {
      workload_->check_for_sim_end();
      return;
    }
    task_ = 0;
    step_ = 0;
    active_action_ = -1;
    started_ = false;
    workload_->registered_for_finished_streams = false;
    std::fill(received_forward_.begin(), received_forward_.end(), rank_.previous == -1);
    std::fill(received_backward_.begin(), received_backward_.end(), rank_.next == -1);
    resume_ = true;
    return;
  }
  const Task task = tasks_[task_];
  Layer* layer = workload_->layers[task.layer];
  workload_->index = task.layer;
  // MockNccl keys flow graphs by both layer and execution phase. Without this
  // update a backward collective can reuse already-completed forward flows.
  workload_->current_state = task.phase == 0 ? Workload::LoopState::Forward_Pass
                             : task.phase == 1 ? Workload::LoopState::Input_Gradient
                                               : Workload::LoopState::Weight_Gradient;
  if (task.action_begin && active_action_ != task.action) {
    const auto& action = actions_[task.action];
    const bool ready = action.forward ? received_forward_[action.microbatch]
                                      : received_backward_[action.microbatch];
    if (!ready) {
      if (!waiting_receive_) {
        waiting_receive_ = true;
        receive_wait_start_ = Sys::boostedTick();
        trace("wait_receive", task.action);
      }
      return;
    }
    if (waiting_receive_) {
      receive_wait_ticks_ += Sys::boostedTick() - receive_wait_start_;
      waiting_receive_ = false;
    }
    active_action_ = task.action;
    trace("action_start", task.action);
  }
  if (step_ == 0) {
    trace("compute_start", task.action, task.layer);
    Tick delay = task.phase == 0 ? layer->get_fwd_pass_compute()
                 : task.phase == 1 ? layer->get_input_grad_compute()
                                   : layer->get_weight_grad_compute();
    compute_ticks_ += delay;
    compute_until_ = Sys::boostedTick() + delay;
    step_ = 1;
    if (delay > 0) {
      sys->NI->sim_schedule_workload(
          {NS, static_cast<double>(delay) * CLOCK_PERIOD}, wake_pipeline, this);
      return;
    }
  }
  if (step_ == 1) {
    trace("compute_end", task.action, task.layer);
    step_ = 2;
  }
  if (step_ == 2) {
    if (has_network_communication(task)) {
      const bool acquired = task.phase == 0 ? layer->try_acquire_fwd_communicator()
                            : task.phase == 1 ? layer->try_acquire_input_grad_communicator()
                                              : layer->try_acquire_weight_grad_communicator();
      if (!acquired) return;
      if (dp_stress_ && task_ == 1) {
        step_ = 4;  // The local RS has released the gate; wait for the other ranks' RS.
        rendezvous_dp_stress_ag();
        return;
      }
      step_ = 3;
      issue(task);
      // Even synchronous no-op collectives must not re-enter this task.
      resume_ = true;
      return;
    }
    step_ = 3;
  }
  if (step_ == 4) {
    if (!dp_stress_ag_ready_) return;
    step_ = 3;
    issue(task);
    resume_ = true;
    return;
  }
  if (!communication_finished(task)) return;
  if (task.action_end) {
    trace("action_end", task.action);
    send(actions_[task.action]);
  }
  ++task_;
  step_ = 0;
  resume_ = true;
}

void Pipeline::report() {
  if (rank_reported_) return;
  rank_reported_ = true;
  if (trace_.is_open()) trace_.flush();
  std::cout << "[PP summary] rank=" << workload_->generator->id
            << " stage=" << rank_.stage << " replica=" << rank_.replica
            << " tp_rank=" << rank_.tensor_rank << " schedule=" << schedule_
            << " sent=" << sent_messages_ << " received=" << received_messages_
            << " sent_bytes=" << sent_messages_ * bytes_
            << " received_bytes=" << received_messages_ * bytes_
            << " pending_sends=" << pending_sends_
            << " pending_receives=" << pending_receives_
            << " receive_wait_ticks=" << receive_wait_ticks_
            << " compute_ticks=" << compute_ticks_ << std::endl;
}
}  // namespace AstraSim
