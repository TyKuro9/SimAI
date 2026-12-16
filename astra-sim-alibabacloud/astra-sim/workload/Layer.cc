/******************************************************************************
This source code is licensed under the MIT license found in the
LICENSE file in the root directory of this source tree.
*******************************************************************************/

#include "Layer.hh"
#include "Pipeline.hh"
#include "astra-sim/system/DataSet.hh"
#include "astra-sim/system/IntData.hh"
#include "astra-sim/system/MockNcclLog.h"
#include "astra-sim/system/AstraParamParse.hh"
// #ifdef ANALYTI
#include "astra-sim/system/calbusbw.h"
// #endif
#include <atomic>
#include <cstdlib>
#include <mutex>
#include <sstream>
#include <unordered_map>
#include <vector>

#ifdef NS3_MPI
#include "ns3/mpi-interface.h"
#include <mpi.h>
using namespace ns3;
#endif

extern MockNccl::MockNcclGroup* GlobalGroup;



namespace AstraSim {
namespace {

constexpr int kCommunicatorInstanceStride = 16;

int communicator_gate_key(
    MockNccl::GroupType group_type,
    int communicator_instance) {
  return static_cast<int>(group_type) +
      communicator_instance * kCommunicatorInstanceStride;
}

void finish_ideal_collective(void* opaque) {
  static_cast<DataSet*>(opaque)->notify_stream_finished(nullptr);
}

void rendezvous_ideal_dp(const Layer& layer, DataSet* dataset) {
  // The explicit PP scheduler owns these events on the public workload LP.
  // A zero-time collective still cannot complete before every member submits.
  static std::map<std::tuple<int, int, int>, std::map<int, DataSet*>> pending;
  const int rank = layer.generator->id;
  const int group = GlobalGroup->GroupIndex.at({rank, MockNccl::GroupType::DP});
  const auto key = std::make_tuple(group, layer.layer_num, layer.workload->pass_counter);
  auto& arrivals = pending[key];
  if (!arrivals.emplace(rank, dataset).second) {
    throw std::runtime_error("duplicate ideal DP collective submission");
  }
  if (arrivals.size() != GlobalGroup->AllGroups.at(group).Ranks.size()) return;
  for (const auto& arrival : arrivals) {
    layer.generator->NI->sim_schedule_workload({NS, 0}, finish_ideal_collective,
                                              arrival.second);
  }
  pending.erase(key);
}

struct RepeatLayerWaiter {
  Layer* layer;
  std::map<int, DataSet*>* datasets;
  std::map<int, std::string>* cache_keys;
  EventType finished_event;
};

struct RepeatLayerState {
  int expected_ranks = 0;
  bool ready = false;
  uint64_t next_replay_occurrence = 1;
  std::unordered_map<int, uint64_t> next_occurrence_by_rank;
  std::unordered_map<int, Tick> durations;
  std::map<uint64_t, std::vector<RepeatLayerWaiter>> replay_generations;
};

struct RepeatLayerReplay {
  RepeatLayerWaiter waiter;
  Tick duration;
};

std::unordered_map<std::string, RepeatLayerState> repeat_layer_states;
std::mutex repeat_layer_states_mutex;
std::atomic<uint64_t> repeat_layer_cache_hits{0};
std::atomic<uint64_t> repeat_layer_rank_zero_hits{0};

bool repeat_layer_cache_enabled() {
  static const bool enabled = []() {
    const char* value = std::getenv("AS_REPEAT_LAYER_CACHE");
    return value != nullptr && std::string(value) != "0";
  }();
  return enabled;
}

void append_dimensions(
    std::ostringstream& key,
    const std::vector<bool>& dimensions) {
  for (bool involved : dimensions) {
    key << (involved ? '1' : '0');
  }
}

std::string repeat_layer_key(
    const Layer& layer,
    const char* phase,
    int group_index,
    SchedulingPolicy scheduling,
    CollectiveBarrier barrier) {
  std::ostringstream key;
  key << "phase=" << phase
      << "|group=" << group_index
      << "|sched=" << static_cast<int>(scheduling)
      << "|barrier=" << static_cast<int>(barrier)
      << "|policy=" << static_cast<int>(layer.specific_parallellism)
      << "|fwd_compute=" << layer.fwd_pass_compute_time
      << "|fwd_type=" << static_cast<int>(layer.fwd_pass_comm_type)
      << "|fwd_group=" << static_cast<int>(layer.fwd_pass_group_type)
      << "|fwd_size=" << layer.fwd_pass_comm_size
      << "|fwd_dims=";
  append_dimensions(key, layer.fwd_pass_comm_involved_dimensions);
  key << "|ig_compute=" << layer.input_grad_compute_time
      << "|ig_type=" << static_cast<int>(layer.input_grad_comm_type)
      << "|ig_group=" << static_cast<int>(layer.input_grad_group_type)
      << "|ig_size=" << layer.input_grad_comm_size
      << "|ig_dims=";
  append_dimensions(key, layer.input_grad_comm_involved_dimensions);
  key << "|wg_compute=" << layer.weight_grad_compute_time
      << "|wg_type=" << static_cast<int>(layer.weight_grad_comm_type)
      << "|wg_group=" << static_cast<int>(layer.weight_grad_group_type)
      << "|wg_size=" << layer.weight_grad_comm_size
      << "|wg_dims=";
  append_dimensions(key, layer.weight_grad_comm_involved_dimensions);
  key << "|fwd_update=" << layer.fwd_update_time
      << "|ig_update=" << layer.input_grad_update_time
      << "|wg_update=" << layer.weight_grad_update_time;
  return key.str();
}

struct RepeatLayerScope {
  int group_index = -1;
  int rank_count = 0;
};

RepeatLayerScope repeat_layer_scope(
    const Layer& layer,
    MockNccl::GroupType group_type) {
  if (GlobalGroup == nullptr) {
    return {};
  }
  auto group = GlobalGroup->GroupIndex.find(
      std::make_pair(layer.generator->id, group_type));
  if (group == GlobalGroup->GroupIndex.end()) {
    return {};
  }
  auto info = GlobalGroup->AllGroups.find(group->second);
  if (info == GlobalGroup->AllGroups.end() || info->second.nRanks <= 0) {
    return {};
  }
  return {group->second, info->second.nRanks};
}

void schedule_repeat_replay(
    const RepeatLayerWaiter& waiter,
    const std::string& key,
    Tick duration) {
  DataSet* replay = new DataSet(0);
  replay->finish_tick = replay->creation_tick + duration;
  (*waiter.datasets)[replay->my_id] = replay;
  (*waiter.cache_keys)[replay->my_id] = key;

  waiter.layer->generator->try_register_event(
      waiter.layer,
      waiter.finished_event,
      new IntData(replay->my_id),
      duration);

  uint64_t hits = ++repeat_layer_cache_hits;
  if (waiter.layer->generator->id == 0) {
    uint64_t rank_zero_hits = ++repeat_layer_rank_zero_hits;
    if (rank_zero_hits <= 5 || rank_zero_hits % 100 == 0) {
      std::cout << "[RepeatLayerCache] replayed collective for layer "
                << waiter.layer->id << " after " << duration
                << " cycles (rank-0 hit " << rank_zero_hits
                << ", global hit " << hits << ")" << std::endl;
    }
  }
}

uint64_t collect_ready_repeat_generation(
    RepeatLayerState& state,
    std::vector<RepeatLayerReplay>& replays) {
  if (!state.ready) {
    return 0;
  }
  auto generation =
      state.replay_generations.find(state.next_replay_occurrence);
  if (generation == state.replay_generations.end() ||
      static_cast<int>(generation->second.size()) < state.expected_ranks) {
    return 0;
  }

  const uint64_t occurrence = generation->first;
  replays.reserve(replays.size() + generation->second.size());
  for (const RepeatLayerWaiter& waiter : generation->second) {
    auto rank_duration =
        state.durations.find(waiter.layer->generator->id);
    if (rank_duration != state.durations.end()) {
      replays.push_back({waiter, rank_duration->second});
    }
  }
  state.replay_generations.erase(generation);
  ++state.next_replay_occurrence;
  return occurrence;
}

void finish_repeat_representative(
    Layer* layer,
    const std::string& key,
    Tick duration) {
  if (!repeat_layer_cache_enabled() || key.empty()) {
    return;
  }

  std::vector<RepeatLayerReplay> replays;
  int expected_ranks = 0;
  uint64_t released_occurrence = 0;
  {
    std::lock_guard<std::mutex> lock(repeat_layer_states_mutex);
    auto state_it = repeat_layer_states.find(key);
    if (state_it == repeat_layer_states.end() ||
        state_it->second.expected_ranks <= 0 ||
        state_it->second.ready) {
      return;
    }
    RepeatLayerState& state = state_it->second;
    state.durations.emplace(layer->generator->id, duration);
    if (static_cast<int>(state.durations.size()) < state.expected_ranks) {
      return;
    }

    state.ready = true;
    expected_ranks = state.expected_ranks;
    released_occurrence =
        collect_ready_repeat_generation(state, replays);
  }

  std::cout << "[RepeatLayerCache] representative ready across "
            << expected_ranks << " ranks; releasing " << replays.size()
            << " waiting collectives";
  if (released_occurrence != 0) {
    std::cout << " for occurrence " << released_occurrence;
  }
  std::cout << std::endl;
  for (const RepeatLayerReplay& replay : replays) {
    schedule_repeat_replay(replay.waiter, key, replay.duration);
  }
}

bool replay_cached_collective(
    Layer* layer,
    const std::string& key,
    std::map<int, DataSet*>& datasets,
    std::map<int, std::string>& cache_keys,
    EventType finished_event,
    int expected_ranks) {
  if (!repeat_layer_cache_enabled() || key.empty() || expected_ranks <= 0) {
    return false;
  }

  RepeatLayerWaiter waiter{
      layer, &datasets, &cache_keys, finished_event};
  std::vector<RepeatLayerReplay> replays;
  {
    std::lock_guard<std::mutex> lock(repeat_layer_states_mutex);
    auto& state = repeat_layer_states[key];
    if (state.expected_ranks == 0) {
      state.expected_ranks = expected_ranks;
    } else if (state.expected_ranks != expected_ranks) {
      return false;
    }

    uint64_t& next_occurrence =
        state.next_occurrence_by_rank[layer->generator->id];
    const uint64_t occurrence = next_occurrence++;
    if (occurrence == 0) {
      return false;
    }
    state.replay_generations[occurrence].push_back(waiter);
    collect_ready_repeat_generation(state, replays);
  }

  for (const RepeatLayerReplay& replay : replays) {
    schedule_repeat_replay(replay.waiter, key, replay.duration);
  }
  return true;
}

void record_collective_duration(
    Layer* layer,
    int dataset_id,
    const std::map<int, DataSet*>& datasets,
    std::map<int, std::string>& cache_keys) {
  auto dataset = datasets.find(dataset_id);
  auto key = cache_keys.find(dataset_id);
  if (dataset == datasets.end() || key == cache_keys.end()) {
    return;
  }
  finish_repeat_representative(
      layer,
      key->second,
      Sys::boostedTick() - dataset->second->creation_tick);
  cache_keys.erase(key);
}

} // namespace

Layer::Layer(
    std::string id,
    int layer_num,
    Sys* generator,
    Workload* workload,
    Tick fwd_pass_compute_time,
    ComType fwd_pass_comm_type,
    MockNccl::GroupType fwd_pass_group_type,
    uint64_t fwd_pass_comm_size,
    std::vector<bool> fwd_pass_comm_involved_dimensions,
    Tick input_grad_compute_time,
    ComType input_grad_comm_type,
    MockNccl::GroupType input_grad_group_type,
    uint64_t input_grad_comm_size,
    std::vector<bool> input_grad_comm_involved_dimensions,
    Tick weight_grad_compute_time,
    ComType weight_grad_comm_type,
    MockNccl::GroupType weight_grad_group_type,
    uint64_t weight_grad_comm_size,
    std::vector<bool> weight_grad_comm_involved_dimensions,
    Tick weight_grad_update_time,
    ParallelismPolicy specific_policy) {
  this->id = id;
  this->layer_num = layer_num;
  this->generator = generator;
  this->workload = workload;
  this->fwd_pass_compute_time = fwd_pass_compute_time;
  this->fwd_pass_comm_type = fwd_pass_comm_type;
  this->fwd_pass_group_type = fwd_pass_group_type;
  this->fwd_pass_comm_size = fwd_pass_comm_size;
  this->fwd_pass_comm_involved_dimensions = fwd_pass_comm_involved_dimensions;
  this->input_grad_compute_time = input_grad_compute_time;
  this->input_grad_comm_type = input_grad_comm_type;
  this->input_grad_group_type = input_grad_group_type;
  this->input_grad_comm_size = input_grad_comm_size;
  this->input_grad_comm_involved_dimensions =
      input_grad_comm_involved_dimensions;
  this->weight_grad_compute_time = weight_grad_compute_time;
  this->weight_grad_comm_type = weight_grad_comm_type;
  this->weight_grad_group_type = weight_grad_group_type;
  this->weight_grad_comm_size = weight_grad_comm_size;
  this->weight_grad_comm_involved_dimensions =
      weight_grad_comm_involved_dimensions;
  this->collective_counter = 0;

  this->weight_grad_update_time = weight_grad_update_time;
  this->fwd_update_time = weight_grad_update_time;
  this->input_grad_update_time = weight_grad_update_time;

  this->total_forward_pass_compute = 0;
  this->total_input_grad_compute = 0;
  this->total_weight_grad_compute = 0;
  this->total_weight_grad_comm = 0;
  this->total_input_grad_comm = 0;
  this->total_fwd_comm = 0;
  this->total_waiting_for_wg_comm = 0;
  this->total_waiting_for_ig_comm = 0;
  this->total_waiting_for_fwd_comm = 0;
  this->last_fwd_finished = 0;
  this->last_ig_finished = 0;
  this->last_wg_finished = 0;
  this->fwd_communicator_acquired = false;
  this->input_grad_communicator_acquired = false;
  this->weight_grad_communicator_acquired = false;
  this->fwd_communicator_instance = 0;
  this->input_grad_communicator_instance = 0;
  this->weight_grad_communicator_instance = 0;
  this->needs_fwd_in_bckwd_initiation = false;
  this->is_checkpoint = false;
  this->specific_parallellism = specific_policy;
  assert(generator != NULL);
}

bool Layer::try_acquire_fwd_communicator() {
  if (fwd_pass_comm_type == ComType::None || fwd_pass_comm_size == 0) {
    return true;
  }
  if (!workload->try_acquire_communicator(
          communicator_gate_key(
              fwd_pass_group_type, fwd_communicator_instance),
          layer_num,
          "forward")) {
    return false;
  }
  fwd_communicator_acquired = true;
  return true;
}

bool Layer::try_acquire_input_grad_communicator() {
  if (input_grad_comm_type == ComType::None || input_grad_comm_size == 0) {
    return true;
  }
  if (!workload->try_acquire_communicator(
          communicator_gate_key(
              input_grad_group_type, input_grad_communicator_instance),
          layer_num,
          "input_grad")) {
    return false;
  }
  input_grad_communicator_acquired = true;
  return true;
}

bool Layer::try_acquire_weight_grad_communicator() {
  if (weight_grad_comm_type == ComType::None || weight_grad_comm_size == 0) {
    return true;
  }
  if (!workload->try_acquire_communicator(
          communicator_gate_key(
              weight_grad_group_type, weight_grad_communicator_instance),
          layer_num,
          "weight_grad")) {
    return false;
  }
  weight_grad_communicator_acquired = true;
  return true;
}

void Layer::release_fwd_communicator() {
  if (!fwd_communicator_acquired) {
    return;
  }
  fwd_communicator_acquired = false;
  workload->release_communicator(
      communicator_gate_key(fwd_pass_group_type, fwd_communicator_instance));
}

void Layer::release_input_grad_communicator() {
  if (!input_grad_communicator_acquired) {
    return;
  }
  input_grad_communicator_acquired = false;
  workload->release_communicator(communicator_gate_key(
      input_grad_group_type, input_grad_communicator_instance));
}

void Layer::release_weight_grad_communicator() {
  if (!weight_grad_communicator_acquired) {
    return;
  }
  weight_grad_communicator_acquired = false;
  workload->release_communicator(communicator_gate_key(
      weight_grad_group_type, weight_grad_communicator_instance));
}

void Layer::call(EventType event, CallData* mdata) {
  if (event == EventType::Wight_Grad_Comm_Finished) {
    if (workload->pipeline != nullptr && weight_grad_group_type == MockNccl::GroupType::DP) {
      workload->pipeline->trace_dp_tail("dp_collective_complete", layer_num);
    }
    release_weight_grad_communicator();
    int dataset_id = ((IntData*)mdata)->data;
    record_collective_duration(
        this,
        dataset_id,
        weight_grad_datasets,
        weight_grad_repeat_cache_keys);
    last_wg_finished = Sys::boostedTick();
    generator->register_event(
        this,
        EventType::Wight_Grad_Comm_Finished_After_Delay,
        mdata,
        weight_grad_update_time);
    return;
  } else if (event == EventType::Input_Grad_Comm_Finished) {
    release_input_grad_communicator();
    int dataset_id = ((IntData*)mdata)->data;
    record_collective_duration(
        this,
        dataset_id,
        input_grad_datasets,
        input_grad_repeat_cache_keys);
    last_ig_finished = Sys::boostedTick();
    generator->register_event(
        this,
        EventType::Input_Grad_Comm_Finished_After_Delay,
        mdata,
        input_grad_update_time);
    return;
  } else if (event == EventType::Fwd_Comm_Finished) {
    release_fwd_communicator();
    int dataset_id = ((IntData*)mdata)->data;
    record_collective_duration(
        this,
        dataset_id,
        fwd_pass_datasets,
        fwd_repeat_cache_keys);
    last_fwd_finished = Sys::boostedTick();
    generator->register_event(
        this, EventType::Fwd_Comm_Finished_After_Delay, mdata, fwd_update_time);
    return;
  }
  int data = ((IntData*)mdata)->data;
  IntData* intData = ((IntData*)mdata);
  if (event == EventType::Wight_Grad_Comm_Finished_After_Delay) {
    #ifndef PHY_MTP
    if (generator->id == 0) {
      std::cout << "***** info: weight gradient collective for layer: " << id
                << " is finished************" << std::endl;
    }
    weight_grad_datasets[data]->finish_tick += weight_grad_update_time;
    total_weight_grad_comm += weight_grad_datasets[data]->finish_tick -
        weight_grad_datasets[data]->creation_tick;

    if (weight_grad_datasets.size() == 1 &&
        wg_barrier == CollectiveBarrier::Blocking) { 
      total_waiting_for_wg_comm += weight_grad_datasets[data]->finish_tick -
          weight_grad_datasets[data]->creation_tick;
      update_stream_stats(weight_grad_datasets[data]);
      int dataset_streams = weight_grad_datasets[data]->total_streams;
      delete weight_grad_datasets[data];
      weight_grad_datasets.erase(data);
      workload->call(EventType::General, NULL);
      generator->increase_finished_streams(dataset_streams);
      delete intData;
      return;
    } else if (started_waiting_for_weight_grad.size() > 0) {  
      total_waiting_for_wg_comm += weight_grad_datasets[data]->finish_tick -
          started_waiting_for_weight_grad.front();
      started_waiting_for_weight_grad.pop_front();
      update_stream_stats(weight_grad_datasets[data]);
      int dataset_streams = weight_grad_datasets[data]->total_streams;
      delete weight_grad_datasets[data];
      weight_grad_datasets.erase(data);
      workload->call(EventType::General, NULL);
      generator->increase_finished_streams(dataset_streams);
      delete intData;
      return;
    }
    update_stream_stats(weight_grad_datasets[data]);
    int dataset_streams = weight_grad_datasets[data]->total_streams;
    delete weight_grad_datasets[data];
    weight_grad_datasets.erase(data);
    generator->increase_finished_streams(dataset_streams);
    delete intData;
    #else
    workload->call(EventType::General, NULL);
    generator->increase_finished_streams(1);
    #endif
    return;
  } else if (event == EventType::Input_Grad_Comm_Finished_After_Delay) {
    #ifndef PHY_MTP
    if (generator->id == 0) {
      std::cout << "***** info: input gradient collective for layer: " << id
                << " is finished************" << std::endl;
    }
    input_grad_datasets[data]->finish_tick += input_grad_update_time;
    total_input_grad_comm += input_grad_datasets[data]->finish_tick -
        input_grad_datasets[data]->creation_tick;
    if (input_grad_datasets.size() == 1 &&
        ig_barrier == CollectiveBarrier::Blocking) {
      total_waiting_for_ig_comm += input_grad_datasets[data]->finish_tick -
          input_grad_datasets[data]->creation_tick;
      update_stream_stats(input_grad_datasets[data]);
      int dataset_streams = input_grad_datasets[data]->total_streams;
      delete input_grad_datasets[data];
      input_grad_datasets.erase(data);
      workload->call(EventType::General, NULL);
      generator->increase_finished_streams(dataset_streams);
      delete intData;
      return;
    } else if (started_waiting_for_input_grad.size() > 0) {
      total_waiting_for_ig_comm += input_grad_datasets[data]->finish_tick -
          started_waiting_for_input_grad.front();
      started_waiting_for_input_grad.pop_front();
      update_stream_stats(input_grad_datasets[data]);
      int dataset_streams = input_grad_datasets[data]->total_streams;
      delete input_grad_datasets[data];
      input_grad_datasets.erase(data);
      workload->call(EventType::General, NULL);
      generator->increase_finished_streams(dataset_streams);
      delete intData;
      return;
    }
    update_stream_stats(input_grad_datasets[data]);
    int dataset_streams = input_grad_datasets[data]->total_streams;
    delete input_grad_datasets[data];
    input_grad_datasets.erase(data);
    generator->increase_finished_streams(dataset_streams);
    delete intData;
    #else
    workload->call(EventType::General, NULL);
    generator->increase_finished_streams(1);
    #endif
    return;
  } else if (event == EventType::Fwd_Comm_Finished_After_Delay) {
    #ifndef PHY_MTP
    if (generator->id == 0) {
      std::cout << "***** info: fwd pass comm collective for layer: " << id
                << " is finished************" << std::endl;
    }
    fwd_pass_datasets[data]->finish_tick += fwd_update_time;
    total_fwd_comm += fwd_pass_datasets[data]->finish_tick -
        fwd_pass_datasets[data]->creation_tick;
    if (fwd_pass_datasets.size() == 1 &&
        fwd_barrier == CollectiveBarrier::Blocking) {
      total_waiting_for_fwd_comm += fwd_pass_datasets[data]->finish_tick -
          fwd_pass_datasets[data]->creation_tick;
      update_stream_stats(fwd_pass_datasets[data]);
      int dataset_streams = fwd_pass_datasets[data]->total_streams;
      delete fwd_pass_datasets[data];
      fwd_pass_datasets.erase(data);
      workload->call(EventType::General, NULL);
      generator->increase_finished_streams(dataset_streams);
      delete intData;
      return;
    } else if (started_waiting_for_fwd_pass.size() > 0) {
      total_waiting_for_fwd_comm += fwd_pass_datasets[data]->finish_tick -
          started_waiting_for_fwd_pass.front();
      started_waiting_for_fwd_pass.pop_front();
      update_stream_stats(fwd_pass_datasets[data]);
      int dataset_streams = fwd_pass_datasets[data]->total_streams;
      delete fwd_pass_datasets[data];
      fwd_pass_datasets.erase(data);
      workload->call(EventType::General, NULL);
      generator->increase_finished_streams(dataset_streams);
      delete intData;
      return;
    }
    update_stream_stats(fwd_pass_datasets[data]);
    int dataset_streams = fwd_pass_datasets[data]->total_streams;
    delete fwd_pass_datasets[data];
    fwd_pass_datasets.erase(data);
    generator->increase_finished_streams(dataset_streams);
    delete intData;
    #else
    workload->call(EventType::General, NULL);
    generator->increase_finished_streams(1);
    #endif
    return;
  }
}

Tick Layer::get_fwd_pass_compute() {
  total_forward_pass_compute += fwd_pass_compute_time;
  return fwd_pass_compute_time;
}
Tick Layer::get_input_grad_compute() {
  total_input_grad_compute += input_grad_compute_time;
  return input_grad_compute_time;
}
Tick Layer::get_weight_grad_compute() {
  total_weight_grad_compute += weight_grad_compute_time;
  return weight_grad_compute_time;
}
void Layer::increment_waiting_for_wg() {
  total_waiting_for_wg_comm++;
}
void Layer::increment_waiting_for_ig() {
  total_waiting_for_ig_comm++;
}
void Layer::increment_waiting_for_fwd() {
  total_waiting_for_fwd_comm++;
}
bool Layer::is_fwd_pass_comm_finished() {
  if (fwd_pass_datasets.size() ==
      0) { 
    return true;
  }
  return false;
}
bool Layer::is_fwd_pass_comm_finished_blocking() {
  if (fwd_pass_datasets.size() == 0) {
    return true;
  }
  if (started_waiting_for_fwd_pass.size() == 0) {
    started_waiting_for_fwd_pass.push_back(Sys::boostedTick());
  }
  return false;
}
bool Layer::is_input_grad_comm_finished() {
  if (input_grad_datasets.size() ==
      0) { 
    return true;
  }
  return false;
}
bool Layer::is_input_grad_comm_finished_blocking() {
  if (input_grad_datasets.size() ==
      0) { 
    return true;
  }
  if (started_waiting_for_input_grad.size() == 0) {
    started_waiting_for_input_grad.push_back(Sys::boostedTick());
  }
  return false;
}
bool Layer::is_weight_grad_comm_finished() {
  if (weight_grad_datasets.size() ==
      0) { 
    return true;
  }
  return false;
}
bool Layer::is_weight_grad_comm_finished_blocking() {
  if (weight_grad_datasets.size() == 0) {
    return true;
  }
  if (started_waiting_for_weight_grad.size() == 0) {
    this->started_waiting_for_weight_grad.push_back(Sys::boostedTick());
  }
  return false;
}
void Layer::print_involved_dimensions(std::vector<bool>& involved_dimensions) {
  std::cout << " involved dimensions: ";
  for (int i = 0; i < involved_dimensions.size(); i++) {
    if (involved_dimensions[i] == true) {
      std::cout << " 1,";
    } else {
      std::cout << " 0,";
    }
  }
  std::cout << std::endl;
}
LayerData Layer::report(
    std::string run_name,
    int layer_num,
    int total_rows,
    int stat_row,
    CSVWriter* detailed,
    CSVWriter* EndToEnd,
    double& total_compute,
    double& total_exposed,
    bool seprate_log,
    vector<double>& total_fwd_time,
    vector<double>& total_wg_time,
    vector<double>& total_ig_time,
    double& pre_bubble_time,
    double& DP_comm,
    double& DP_EP_comm,
    double& Expose_TP_comm,
    double& Expose_EP_comm) {
  LayerData layerData;
  take_stream_stats_average();
  int TP_size = workload->model_parallel_npu_group;
  int PP_size = workload->pipeline_model_parallelism;
  int DP_size = workload->all_gpus / (TP_size * PP_size);
  int EP_size = workload->expert_parallel_npu_group;
  int vpp = workload->vpp;
  uint32_t pp_commsize = workload->pp_commsize;
  int GA = workload->GA;
  UserParam* param = UserParam::getInstance();
  int input_grad_group_size =
      input_grad_group_type == MockNccl::GroupType::EP ? EP_size : TP_size;
  int fwd_pass_group_size =
      fwd_pass_group_type == MockNccl::GroupType::EP ? EP_size : TP_size;
  const int expert_dp_size = workload->pipeline != nullptr && EP_size > DP_size
                                 ? workload->all_gpus / (PP_size * EP_size)
                                 : DP_size / EP_size;
  int weight_grad_group_size =
      weight_grad_group_type == MockNccl::GroupType::DP_EP ? expert_dp_size
                                                           : DP_size;
  if (id != "embedding_layer"){
      pre_bubble_time += ((total_waiting_for_fwd_comm + total_forward_pass_compute + total_weight_grad_compute + total_input_grad_compute + total_waiting_for_ig_comm) / FREQ);
    }
  if(weight_grad_group_type == MockNccl::GroupType::DP_EP){
    DP_EP_comm += (total_waiting_for_wg_comm / FREQ);
  }
  else{
    DP_comm += (total_waiting_for_wg_comm / FREQ);
  }
  if(fwd_pass_group_type == MockNccl::GroupType::EP){
    Expose_EP_comm += ((total_waiting_for_fwd_comm + total_waiting_for_ig_comm) / FREQ);
  }
  else{
    Expose_TP_comm += ((total_waiting_for_fwd_comm + total_waiting_for_ig_comm) / FREQ);
  }
  total_compute += (total_forward_pass_compute / FREQ);
  total_compute += (total_weight_grad_compute / FREQ);
  total_compute += (total_input_grad_compute / FREQ);
  total_exposed += (total_waiting_for_fwd_comm / FREQ);
  total_exposed += (total_waiting_for_wg_comm / FREQ);
  total_exposed += (total_waiting_for_ig_comm / FREQ);
  layerData.layer_name = id;
  layerData.total_forward_pass_compute = total_forward_pass_compute / FREQ;
  layerData.total_weight_grad_compute = total_weight_grad_compute / FREQ;
  layerData.total_input_grad_compute = total_input_grad_compute / FREQ;
  layerData.total_waiting_for_fwd_comm = total_waiting_for_fwd_comm / FREQ;
  layerData.total_waiting_for_wg_comm = total_waiting_for_wg_comm / FREQ;
  layerData.total_waiting_for_ig_comm = total_waiting_for_ig_comm / FREQ;
  layerData.total_fwd_comm = total_fwd_comm / FREQ;
  layerData.total_weight_grad_comm = total_weight_grad_comm / FREQ;
  layerData.total_input_grad_comm = total_input_grad_comm / FREQ;
  total_fwd_time[0] +=total_forward_pass_compute / FREQ;
  total_fwd_time[1] +=total_waiting_for_fwd_comm / FREQ;
  total_fwd_time[2] +=total_fwd_comm / FREQ;
  total_wg_time[0] +=total_weight_grad_compute / FREQ;
  total_wg_time[1] +=total_waiting_for_wg_comm / FREQ;
  total_wg_time[2] +=total_weight_grad_comm / FREQ;
  total_ig_time[0] +=total_input_grad_compute / FREQ;
  total_ig_time[1] +=total_waiting_for_ig_comm / FREQ;
  total_ig_time[2] +=total_input_grad_comm / FREQ;
  int i = 0;
  for (auto& qd : queuing_delay) {
    layerData.avg_queuing_delay.push_back(std::make_pair(i, qd / FREQ));
  }
  i = 1;
  for (auto& ml : net_message_latency) {
    layerData.avg_network_message_dealy.push_back(std::make_pair(i, ml / FREQ));
  }
  if (seprate_log)
  {
    std::string data;
    std::pair<float, float> total_bw;
    std::cout << "*******************" << std::endl;
    std::cout << "Layer id: " << id << std::endl;
    std::cout << "Total collectives issued for this layer: "
              << collective_counter << std::endl;
    std::cout << "*************************  Workload stats  "
                 "************************* "
              << id << std::endl;
    if(stat_row == 0 && layer_num == 0) {
      data = "layer_name,"+run_name+",fwd compute,wg compute,ig compute,fwd exposed comm,wg exposed comm,ig exposed comm,fwd total comm,algbw,busbw,wg total comm,algbw,busbw,ig total comm,algbw,busbw,workload finished at";
      EndToEnd->write_line(data);
    }
    data = "";
    if(stat_row == 0){
      data += id;
    }
    data = data + "," + run_name;

    std::cout << "id: " << id << " ,Total cycles spent on fwd pass compute: "
              << total_forward_pass_compute << std::endl;
    data = data + "," + std::to_string(total_forward_pass_compute/FREQ);

    std::cout << "id: " << id << " ,Total cycles spent on weight grad compute: "
              << total_weight_grad_compute << std::endl;
    data = data + "," + to_string(total_weight_grad_compute/FREQ);

    std::cout << "id: " << id << " ,Total cycles spent on input grad compute: "
              << total_input_grad_compute << std::endl;
    data = data + "," + to_string(total_input_grad_compute/FREQ);

    std::cout << "id: " << id
              << " ,Total cycles spent idle waiting for fwd finish: "
              << total_waiting_for_fwd_comm << std::endl;
    data = data + "," + to_string(total_waiting_for_fwd_comm/FREQ);

    std::cout << "id: " << id
              << " ,Total cycles spent idle waiting for weight grad finish: "
              << total_waiting_for_wg_comm << std::endl;
    data = data + "," + to_string(total_waiting_for_wg_comm / FREQ);

    std::cout << "id: " << id
              << " ,Total cycles spent idle waiting for input grad finish: "
              << total_waiting_for_ig_comm << std::endl;
    data = data + "," + to_string(total_waiting_for_ig_comm / FREQ);

    std::cout << "id: " << id
              << " ,Total cycles spent on fwd pass comm: " << total_fwd_comm
              << std::endl;
 
    total_bw = compute_busbw(fwd_pass_comm_type, fwd_pass_group_size, fwd_pass_comm_size, total_fwd_comm);
    data = data + "," + to_string(total_fwd_comm / FREQ);
    data = data + "," + to_string(total_bw.first);
    data = data + "," + to_string(total_bw.second);

    std::cout << "id: " << id << " ,Total cycles spent on weight grad comm: "
              << total_weight_grad_comm << std::endl;

    total_bw = compute_busbw(weight_grad_comm_type,weight_grad_group_size,weight_grad_comm_size,total_weight_grad_comm);
    data = data + "," + to_string(total_weight_grad_comm / FREQ);
    data = data + "," + to_string(total_bw.first);
    data = data + "," + to_string(total_bw.second);

    std::cout << "id: " << id << " ,Total cycles spent on input grad comm: "
              << total_input_grad_comm << std::endl;
    
    total_bw = compute_busbw(input_grad_comm_type,input_grad_group_size,input_grad_comm_size,total_input_grad_comm);
    data = data + "," + to_string(total_input_grad_comm / FREQ);
    data = data + "," + to_string(total_bw.first);
    data = data + "," + to_string(total_bw.second);
    data = data + "," + to_string(((double)Sys::boostedTick()) / FREQ);
    EndToEnd->write_line(data);

    data = "layer_name,"+run_name+",fwd compute,wg compute,ig compute,fwd exposed comm,wg exposed comm,ig exposed comm,fwd total comm,algbw,busbw,wg total comm,algbw,busbw,ig total comm,algbw,busbw,workload finished at";
    if (layer_num == workload->SIZE - 1) {
      total_exposed = (((double)Sys::boostedTick()) / FREQ) - total_compute;
      data = "SUM," + run_name + "," + to_string(total_fwd_time[0]) + "," + to_string(total_wg_time[0]) + "," + to_string(total_ig_time[0]) + "," + to_string(total_fwd_time[1]) + "," + to_string(total_wg_time[1]) + "," + to_string(total_ig_time[1]) + "," + to_string(total_fwd_time[2]) + ",NONE,NONE," + to_string(total_wg_time[2]) + ",NONE,NONE," + to_string(total_ig_time[2]) + ",NONE,NONE";
      EndToEnd->write_line(data);
      double total_time = total_compute + total_exposed;
      data = "total exposed comm," + to_string(total_exposed) + ",total comp," + to_string(total_compute) + ",total time," + to_string(total_time);
      EndToEnd->write_line(data);

      Tick Expose_PP_time = 0;
      if (workload->pipeline != nullptr) {
        Expose_PP_time = workload->pipeline->receive_wait_ticks() / FREQ;
      } else {
        Expose_PP_time = (2 * vpp * GA * (pp_commsize * GBps / (param->net_work_param.pp_overlap_ratio) * 1e9) / FREQ);
        Expose_PP_time *= (1-param->net_work_param.pp_overlap_ratio);
      }
      //pp bubble time
      pre_bubble_time *= static_cast<double>(PP_size - 1) / (GA * vpp);
      if (workload->pipeline != nullptr) pre_bubble_time = 0;
      auto format_value = [](double value) {
        std::ostringstream stream;
       if (std::isfinite(value)) {
           stream << std::fixed << std::setprecision(0) << value;
       } else {
           stream << "NaN or Inf";
       }
        return stream.str();
      };
      auto format_percentage = [&](double value) {
        double percentage = (value / total_time) * 100;
        std::ostringstream stream;
        stream << std::fixed << std::setprecision(2) << percentage;
        return stream.str() + "%";
        };
      std::string keys = workload->pipeline != nullptr
          ? "File name, Expose DP comm, Expose DP_EP comm, Expose TP comm, Expose_EP_comm, Rank PP dependency wait, Formula bubble disabled, total comp, total exposed comm, Total time"
          : "File name, Expose DP comm, Expose DP_EP comm, Expose TP comm, Expose_EP_comm, Expose_PP_comm, bubble time, total comp, total exposed comm, Total time";
      std::string values = run_name + ", " +
                          format_value(DP_comm) + " (" + format_percentage(DP_comm) + "), " +
                          format_value(DP_EP_comm) + " (" + format_percentage(DP_EP_comm) + "), " +
                          format_value(Expose_TP_comm) + " (" + format_percentage(Expose_TP_comm) + "), " +
                          format_value(Expose_EP_comm) + " (" + format_percentage(Expose_EP_comm) + "), " +
                          format_value(Expose_PP_time) + " (" + format_percentage(Expose_PP_time) + "), " +
                          format_value(pre_bubble_time) + " (" + format_percentage(pre_bubble_time) + "), " +
                          format_value(total_compute) + " (" + format_percentage(total_compute) + "), " +
                          format_value(total_exposed) + " (" + format_percentage(total_exposed) + "), " +
                          format_value(total_time);
      data = keys + "\n" + values;
      EndToEnd->write_res(data);
    }
  }
  return layerData;
}
std::string getFileName(const std::string& path) {
    size_t pos = path.find_last_of("/"); 
    if (pos != std::string::npos) {

        return path.substr(pos + 1, path.length() - pos - 1);
    }
    return path; 
}
LayerData Layer::report(
    std::string run_name,
    int layer_num,
    int total_rows,
    int stat_row,
    CSVWriter* detailed,
    CSVWriter* EndToEnd,
    double& total_compute,
    double& total_exposed,
    double& pre_bubble_time,
    double& DP_comm,
    double& DP_EP_comm,
    double& Expose_TP_comm,
    double& Expose_EP_comm,
    bool seprate_log) {
  LayerData layerData;
  take_stream_stats_average();
  int TP_size = workload->model_parallel_npu_group;
  int PP_size = workload->pipeline_model_parallelism;
  int vpp = workload->vpp;
  uint32_t pp_commsize = workload->pp_commsize;
  int DP_size = generator->all_gpus[0] / (TP_size * PP_size);
  int GA = workload->GA;
  int EP_size = workload->expert_parallel_npu_group;
  int fwd_pass_group_size ;
  int weight_grad_group_size ;
  int input_grad_group_size ;
  UserParam* param = UserParam::getInstance();
  input_grad_group_size =
        input_grad_group_type == MockNccl::GroupType::EP ? EP_size : TP_size;
    fwd_pass_group_size =
        fwd_pass_group_type == MockNccl::GroupType::EP ? EP_size : TP_size;
    weight_grad_group_size =
        weight_grad_group_type == MockNccl::GroupType::DP_EP ? DP_size / EP_size
                                                             : DP_size;
  if(param->mode == ModeType::ANALYTICAL){
    
    total_fwd_comm = compute_time(fwd_pass_comm_type,TP_size,fwd_pass_group_size,fwd_pass_comm_size,fwd_pass_group_type,generator->all_gpus[0],EP_size);
    total_weight_grad_comm = compute_time(weight_grad_comm_type,TP_size,weight_grad_group_size,weight_grad_comm_size,weight_grad_group_type,generator->all_gpus[0],EP_size);
    total_input_grad_comm = compute_time(input_grad_comm_type,TP_size,input_grad_group_size,input_grad_comm_size,input_grad_group_type,generator->all_gpus[0],EP_size);
    total_waiting_for_fwd_comm = total_fwd_comm; //tp forward
    total_waiting_for_ig_comm = total_input_grad_comm;  //tp backward
    total_waiting_for_wg_comm = total_weight_grad_comm;
    

  }
  if (id != "embedding_layer"){
      pre_bubble_time += ((total_waiting_for_fwd_comm + total_forward_pass_compute + total_weight_grad_compute + total_input_grad_compute + total_waiting_for_ig_comm) / FREQ);
    }
  if(weight_grad_group_type == MockNccl::GroupType::DP_EP){
    total_waiting_for_wg_comm *= (1-param->net_work_param.dp_overlap_ratio);
    DP_EP_comm += (total_waiting_for_wg_comm / FREQ);
  }
  else{
    total_waiting_for_wg_comm *= (1-param->net_work_param.dp_overlap_ratio);
    DP_comm += (total_waiting_for_wg_comm / FREQ);
  }
  if(fwd_pass_group_type == MockNccl::GroupType::EP){
    total_waiting_for_fwd_comm *= (1-param->net_work_param.ep_overlap_ratio);
    total_waiting_for_ig_comm *= (1-param->net_work_param.ep_overlap_ratio);
    Expose_EP_comm += ((total_waiting_for_fwd_comm + total_waiting_for_ig_comm) / FREQ);
  }
  else{
    total_waiting_for_fwd_comm *= (1-param->net_work_param.tp_overlap_ratio);
    total_waiting_for_ig_comm *= (1-param->net_work_param.tp_overlap_ratio);
    Expose_TP_comm += ((total_waiting_for_fwd_comm + total_waiting_for_ig_comm) / FREQ);
  }

  total_compute += (total_forward_pass_compute / FREQ);
  total_compute += (total_weight_grad_compute / FREQ);
  total_compute += (total_input_grad_compute / FREQ);
  total_exposed += (total_waiting_for_fwd_comm / FREQ);
  total_exposed += (total_waiting_for_wg_comm / FREQ);
  total_exposed += (total_waiting_for_ig_comm / FREQ);
  layerData.layer_name = id;
  layerData.total_forward_pass_compute = total_forward_pass_compute / FREQ;
  layerData.total_weight_grad_compute = total_weight_grad_compute / FREQ;
  layerData.total_input_grad_compute = total_input_grad_compute / FREQ;
  layerData.total_waiting_for_fwd_comm = total_waiting_for_fwd_comm / FREQ;
  layerData.total_waiting_for_wg_comm = total_waiting_for_wg_comm / FREQ;
  layerData.total_waiting_for_ig_comm = total_waiting_for_ig_comm / FREQ;
  layerData.total_fwd_comm = total_fwd_comm / FREQ;
  layerData.total_weight_grad_comm = total_weight_grad_comm / FREQ;
  layerData.total_input_grad_comm = total_input_grad_comm / FREQ;
  int i = 0;
  for (auto& qd : queuing_delay) {
    layerData.avg_queuing_delay.push_back(std::make_pair(i, qd / FREQ));
  }
  i = 1;
  for (auto& ml : net_message_latency) {
    layerData.avg_network_message_dealy.push_back(std::make_pair(i, ml / FREQ));
   }
  #ifdef NS3_MPI
  if (seprate_log)
  #else
  if (seprate_log) 
  #endif
  {
    std::string data;
    std::pair<float, float> total_bw;
    std::cout << "*******************" << std::endl;
    std::cout << "Layer id: " << id << std::endl;
    std::cout << "Total collectives issued for this layer: " << collective_counter << std::endl;
    std::cout << "*************************  Workload stats  ************************* " << id << std::endl;

    if (stat_row == 0 && layer_num == 0) {
        data = "layer_name," + run_name + ",fwd compute,wg compute,ig compute,fwd exposed comm,wg exposed comm,ig exposed comm,fwd total comm,algbw,busbw,wg total comm,algbw,busbw,ig total comm,algbw,busbw";
        EndToEnd->write_line(data);
    }
    data = "";
    if (stat_row == 0) {
        data += id;
    }
    data = data + "," + run_name;

    auto format_value = [](double value) {
        std::ostringstream stream;
       if (std::isfinite(value)) {
           stream << std::fixed << std::setprecision(0) << value;
       } else {
           stream << "NaN or Inf";
       }
        return stream.str();
    };
    auto format_value_bs = [](double value) {
        std::ostringstream stream;
        stream << std::fixed << std::setprecision(2) << value;
        return stream.str();
    };

    std::cout << "id: " << id << " ,Total cycles spent on fwd pass compute: "
              << format_value(total_forward_pass_compute / FREQ ) << std::endl;
    data = data + "," + format_value(total_forward_pass_compute / FREQ );

    std::cout << "id: " << id << " ,Total cycles spent on weight grad compute: "
              << format_value(total_weight_grad_compute / FREQ ) << std::endl;
    data = data + "," + format_value(total_weight_grad_compute / FREQ );

    std::cout << "id: " << id << " ,Total cycles spent on input grad compute: "
              << format_value(total_input_grad_compute / FREQ ) << std::endl;
    data = data + "," + format_value(total_input_grad_compute / FREQ );

    std::cout << "id: " << id
              << " ,Total cycles spent idle waiting for fwd finish: "
              << format_value(total_waiting_for_fwd_comm / FREQ ) << std::endl;
    data = data + "," + format_value(total_waiting_for_fwd_comm / FREQ );

    std::cout << "id: " << id
              << " ,Total cycles spent idle waiting for weight grad finish: "
              << format_value(total_waiting_for_wg_comm / FREQ ) << std::endl;
    data = data + "," + format_value(total_waiting_for_wg_comm / FREQ );

    std::cout << "id: " << id
              << " ,Total cycles spent idle waiting for input grad finish: "
              << format_value(total_waiting_for_ig_comm / FREQ ) << std::endl;
    data = data + "," + format_value(total_waiting_for_ig_comm / FREQ );

    std::cout << "id: " << id
              << " ,Total cycles spent on fwd pass comm: " << format_value(total_fwd_comm / FREQ ) << std::endl;
    total_bw = compute_busbw(fwd_pass_comm_type, fwd_pass_group_size, fwd_pass_comm_size, total_fwd_comm);
    data = data + "," + format_value(total_fwd_comm / FREQ );
    data = data + "," + format_value_bs(total_bw.first);
    data = data + "," + format_value_bs(total_bw.second);

    std::cout << "id: " << id << " ,Total cycles spent on weight grad comm: "
              << format_value(total_weight_grad_comm / FREQ ) << std::endl;
    total_bw = compute_busbw(weight_grad_comm_type, weight_grad_group_size, weight_grad_comm_size, total_weight_grad_comm);
    data = data + "," + format_value(total_weight_grad_comm / FREQ );
    data = data + "," + format_value_bs(total_bw.first);
    data = data + "," + format_value_bs(total_bw.second);

    std::cout << "id: " << id << " ,Total cycles spent on input grad comm: "
              << format_value(total_input_grad_comm / FREQ ) << std::endl;
    total_bw = compute_busbw(input_grad_comm_type, input_grad_group_size, input_grad_comm_size, total_input_grad_comm);
    data = data + "," + format_value(total_input_grad_comm / FREQ );
    data = data + "," + format_value_bs(total_bw.first);
    data = data + "," + format_value_bs(total_bw.second);

    // data = data + "," + format_value(((double)Sys::boostedTick()) / FREQ );
    EndToEnd->write_line(data);

    if (layer_num == workload->SIZE - 1) {
        if (param->mode != ModeType::ANALYTICAL) {
            total_exposed = (((double)Sys::boostedTick()) / FREQ ) - total_compute;
        }
        //pp commtime
        Tick Expose_PP_time = (2 * vpp * GA * (pp_commsize * GBps / (param->net_work_param.pp_overlap_ratio) * 1e9) / FREQ );
        Expose_PP_time *= (1-param->net_work_param.pp_overlap_ratio) ;
        //pp bubble time
        pre_bubble_time *= static_cast<double>(PP_size - 1) / (GA * vpp);
        //total time
        double total_time = total_compute + total_exposed + pre_bubble_time + Expose_PP_time;
        auto format_percentage = [&](double value) {
        double percentage = (value / total_time) * 100;
        std::ostringstream stream;
        stream << std::fixed << std::setprecision(2) << percentage;
        return stream.str() + "%";
        };
      std::string file_name = param->res;
      size_t last_slash_pos = param->res.find_last_of('/');
      std::string result;
      if (last_slash_pos != std::string::npos) {
          file_name = param->res.substr(last_slash_pos + 1); // 取 '/' 后面的部分
      }
      std::string keys = "File name, Expose DP comm, Expose DP_EP comm, Expose TP comm, Expose_EP_comm, Expose_PP_comm, bubble time, total comp, total exposed comm, Total time";
      std::string values = file_name + ", " +
                          format_value(DP_comm) + " (" + format_percentage(DP_comm) + "), " +
                          format_value(DP_EP_comm) + " (" + format_percentage(DP_EP_comm) + "), " +
                          format_value(Expose_TP_comm) + " (" + format_percentage(Expose_TP_comm) + "), " +
                          format_value(Expose_EP_comm) + " (" + format_percentage(Expose_EP_comm) + "), " +
                          format_value(Expose_PP_time) + " (" + format_percentage(Expose_PP_time) + "), " +
                          format_value(pre_bubble_time) + " (" + format_percentage(pre_bubble_time) + "), " +
                          format_value(total_compute) + " (" + format_percentage(total_compute) + "), " +
                          format_value(total_exposed) + " (" + format_percentage(total_exposed) + "), " +
                          format_value(total_time);

      data = keys + "\n" + values;
      EndToEnd->write_res(data);
    if(param->net_work_param.visual){
      std::string lang = UserParam::getInstance()->lang;
      std::map<std::string, std::map<std::string, std::string>> translations;

      translations["en"]["Total Time"] = "Total Time: ";
      translations["ja"]["Total Time"] = "合計時間: ";
      translations["en"]["model"] = "model: ";
      translations["ja"]["model"] = "モデル: ";
      translations["en"]["Expose DP comm"] = "Expose DP comm";
      translations["ja"]["Expose DP comm"] = "DP通信（露出）";
      translations["en"]["Expose DP_EP comm"] = "Expose DP_EP comm";
      translations["ja"]["Expose DP_EP comm"] = "DP/EP通信（露出）";
      translations["en"]["Expose TP comm"] = "Expose TP comm";
      translations["ja"]["Expose TP comm"] = "TP通信（露出）";
      translations["en"]["Expose_EP_comm"] = "Expose_EP_comm";
      translations["ja"]["Expose_EP_comm"] = "EP通信（露出）";
      translations["en"]["Total compute"] = "Total compute";
      translations["ja"]["Total compute"] = "合計計算時間";
      translations["en"]["PP Bubble time"] = "PP Bubble time";
      translations["ja"]["PP Bubble time"] = "PPバブル時間";
      translations["en"]["Expose PP comm"] = "Expose PP comm";
      translations["ja"]["Expose PP comm"] = "PP通信（露出）";

      std::string chart_path = EndToEnd->path;
      std::ofstream htmlFile(chart_path + "chart.html");
      std::string file_name = getFileName(chart_path); 
      htmlFile << "<!DOCTYPE html>\n";
      htmlFile << "<html>\n<head>\n";
      htmlFile << "<script src=\"https://cdn.jsdelivr.net/npm/chart.js\"></script>\n";
      htmlFile << "<style>\n";
      htmlFile << "body { display: flex; flex-direction: column; justify-content: center; align-items: center; height: 50vh; margin: 0; padding-top: 10%; }\n";
      htmlFile << "canvas { width: 50%; max-width: 400px; height: auto; }\n"; 
      htmlFile << "h2 { margin: 5px 0; }\n"; 
      htmlFile << "</style>\n";
      htmlFile << "</head>\n<body>\n";
      htmlFile << "<canvas id=\"myPieChart\"></canvas>\n";
      htmlFile << "<h2>" << translations[lang]["Total Time"] << to_string(total_time) << " ns</h2>\n";
      htmlFile << "<h2>" << translations[lang]["model"] << file_name << " </h2>\n";
      htmlFile << "<script>\n";
      htmlFile << "var ctx = document.getElementById('myPieChart').getContext('2d');\n";
      htmlFile << "var myPieChart = new Chart(ctx, {\n";
      htmlFile << "    type: 'pie',\n";
      htmlFile << "    data: {\n";
      htmlFile << "        labels: ['" << translations[lang]["Expose DP comm"] << "', '" << translations[lang]["Expose DP_EP comm"] << "','" << translations[lang]["Expose TP comm"] << "', '" << translations[lang]["Expose_EP_comm"] << "','" << translations[lang]["Total compute"] << "', '" << translations[lang]["PP Bubble time"] << "', '" << translations[lang]["Expose PP comm"] << "'],\n";
      htmlFile << "        datasets: [{\n";
      htmlFile << "            data: [" 
              << DP_comm << ", " 
              << DP_EP_comm << ", "
              << Expose_TP_comm << ", " 
              << Expose_EP_comm << ", " 
              << total_compute << ", " 
              << pre_bubble_time << ", " 
              << Expose_PP_time << "],\n";
      htmlFile << "            backgroundColor: ['#FF6384', '#36A2EB', '#FFCE56', '#4BC0C0', '#9966FF', '#FF9F40','#FF5733'],\n";
      htmlFile << "        }]\n";
      htmlFile << "    },\n";
      htmlFile << "    options: {\n";
      htmlFile << "        responsive: true,\n";
      htmlFile << "        maintainAspectRatio: true,\n";
      htmlFile << "        plugins: {\n";
      htmlFile << "            tooltip: {\n";
      htmlFile << "                callbacks: {\n";
      htmlFile << "                    label: function(context) {\n";
      htmlFile << "                        var label = context.label || '';\n";
      htmlFile << "                        if (label) {\n";
      htmlFile << "                            label += ': ';\n";
      htmlFile << "                        }\n";
      htmlFile << "                        if (context.parsed !== null) {\n";
      htmlFile << "                            label += context.parsed + ' ns';\n";
      htmlFile << "                        }\n";
      htmlFile << "                        return label;\n";
      htmlFile << "                    }\n";
      htmlFile << "                }\n";
      htmlFile << "            }\n";
      htmlFile << "        }\n";
      htmlFile << "    }\n";
      htmlFile << "});\n";
      htmlFile << "</script>\n";
      htmlFile << "</body>\n</html>";

      htmlFile.close();
      std::cout << "HTML file created" << std::endl;
    }

      
    }
  } 

  return layerData;
}
static std::pair<int, int> binarySearch(const std::vector<long>& arr, long target) {
    int low = 0;
    int high = arr.size() - 1;
    int leftIndex = -1, rightIndex = -1;

    while (low <= high) {
        int mid = low + (high - low) / 2;

        if (arr[mid] < target) {
            low = mid + 1;
            leftIndex = mid; 
        } else if (arr[mid] > target) {
            high = mid - 1;
            rightIndex = mid; 
        } else {
            leftIndex = mid; 
            rightIndex = mid;
            break;
        }
    }
    return std::make_pair(leftIndex, rightIndex);
}

char* comtype_to_coll(ComType comtype) {
    switch (comtype) {
        case ComType::None:
            return "none";
        case ComType::Reduce_Scatter:
            return "reducescatter";
        case ComType::All_Gather:
            return "allgather";
        case ComType::All_Reduce:
            return "allreduce";
        case ComType::All_to_All:
            return "alltoall";
        case ComType::All_Reduce_All_to_All:
            return "all_reduce_all_to_all";
        case ComType::All_Reduce_NVLS:
            return "all_reduce_nvls";
        default:
            return "unknown";
    }
}
float Layer::cal_ratio(
    uint64_t data_size,
    int nranks,
    int tp_size,
    uint32_t gpus_per_server,
    MockNccl::GroupType group_type,
    char* coll_type,
    bool is_nvlink){
    UserParam* param = UserParam::getInstance();
    auto nic_ratio_data = generator->nic_ratio_data;
    auto nvlink_ratio_data = generator->nvlink_ratio_data;
    auto ata_ratio_data = generator->ata_ratio_data;
    if ((strcmp(coll_type, "allgather") == 0 || strcmp(coll_type, "reducescatter") == 0 ) && group_type == MockNccl::GroupType::TP){
        auto data = is_nvlink ? nvlink_ratio_data : nic_ratio_data;
        int _temp_nnode = (tp_size < gpus_per_server) ? 1 : tp_size / gpus_per_server ;
        return getValue(data_size, _temp_nnode, data);
    } else if (strcmp(coll_type, "alltoall") == 0 && group_type == MockNccl::GroupType::EP){
        auto data = ata_ratio_data;
        if(tp_size * nranks <= gpus_per_server){
            return getValue(data_size, 1, data);
        }else if(tp_size >= gpus_per_server){    //multi
            return getValue(data_size, 9, data);
        } else {
            int _temp_nnode = (tp_size * nranks) / gpus_per_server;
            return getValue(data_size, _temp_nnode, data);
        }
    } else if (strcmp(coll_type, "alltoall") == 0 && group_type == MockNccl::GroupType::TP){
        auto data = ata_ratio_data;
        if (tp_size <= gpus_per_server){
            return getValue(data_size, 1, data);
        } else {
            int _temp_nnode = tp_size / gpus_per_server;
            return getValue(data_size, _temp_nnode, data);
        }
    }
    else if(group_type == MockNccl::GroupType::DP || group_type == MockNccl::GroupType::DP_EP){
        return 1; 
    }else{
        return 1;
    }
}
Tick Layer::compute_time(
    ComType comtype,
    int tp_size,
    int nranks,
    uint64_t data_size,
    MockNccl::GroupType group_type,
    int all_gpus,
    int ep_size) {
  UserParam* param = UserParam::getInstance();
  Tick comp_time = 0;
  if (comtype == ComType::None) {
    return 0;
  }


    int n_ranks;
    int nnics;
    uint32_t  gpus_per_server = param->net_work_param.gpus_per_server;
    GPUType gpu_type = param->net_work_param.gpu_type;
    float nvlink_bw = param->net_work_param.nvlink_bw;
    float bw_per_nic = param->net_work_param.bw_per_nic;
    uint32_t nics_per_server = param->net_work_param.nics_per_server;
    char* nic_type =  param->net_work_param.nic_type;
    char* coll_type = comtype_to_coll(comtype);
    float bw_ratio = 1.0;
    BusBwResult result;

    if (1 < data_size && data_size < 1048576){
      if(nranks == 2) comp_time = 10000;
      if(nranks == 4) comp_time = 12000;
      if(nranks == 8) comp_time = 15000;
      if(nranks == 16) comp_time = 66000;
      if(nranks == 32) comp_time = 135000;
      if(nranks == 64) comp_time = 200000;
      if(nranks == 128) comp_time = 320000;
      return comp_time;
    }
  if (group_type == MockNccl::GroupType::TP ){
      //TP_comm_inside
      if(tp_size <= gpus_per_server){
      result = cal_busbw(gpu_type,nvlink_bw,bw_per_nic,nics_per_server,1,coll_type,tp_size,nic_type);
      }else{
        int _node_count = tp_size / gpus_per_server;
        result = cal_busbw(gpu_type,nvlink_bw,bw_per_nic,nics_per_server,_node_count,coll_type,gpus_per_server,nic_type);
      }
    }else if (group_type == MockNccl::GroupType::EP && nranks > 1)
    {
     if(tp_size * nranks <= gpus_per_server){
      uint32_t _temp_gpus_per_server = gpus_per_server / tp_size;
      result = cal_busbw(gpu_type,nvlink_bw,bw_per_nic,nics_per_server,1,coll_type,_temp_gpus_per_server,nic_type);

     }else{
      int _node_count = (tp_size * nranks) / gpus_per_server;
      uint32_t _temp_gpus_per_server = (gpus_per_server / tp_size > 1) ? (gpus_per_server / tp_size) : 1;
      float _temp_nics_per_server = (tp_size > gpus_per_server) ? (nics_per_server / gpus_per_server) : (nics_per_server / tp_size);
      result = cal_busbw(gpu_type,nvlink_bw,bw_per_nic,_temp_nics_per_server,_node_count,coll_type,_temp_gpus_per_server,nic_type);
     }
    }else if(group_type == MockNccl::GroupType::DP && nranks > 1){
      if(tp_size <= gpus_per_server){
        uint32_t _temp_gpus_per_server = gpus_per_server / tp_size;
        float _temp_nics_per_server = nics_per_server / tp_size;
        result = cal_busbw(gpu_type,nvlink_bw,bw_per_nic,_temp_nics_per_server,nranks,coll_type,_temp_gpus_per_server,nic_type);
      }else{
        float _temp_nics_per_server = nics_per_server / gpus_per_server;
        result = cal_busbw(gpu_type,nvlink_bw,bw_per_nic,_temp_nics_per_server,nranks,coll_type,1,nic_type);
      }
    }else if(group_type == MockNccl::GroupType::DP_EP && nranks > 1){
      if(tp_size * ep_size <= gpus_per_server){
        float _temp_nics_per_server = nics_per_server / (tp_size * ep_size);
        uint32_t _temp_gpus_per_server = gpus_per_server / (tp_size * ep_size);
        result = cal_busbw(gpu_type,nvlink_bw,bw_per_nic,_temp_nics_per_server,nranks,coll_type,_temp_gpus_per_server,nic_type);
       
      }else{
        float _temp_nics_per_server = nics_per_server / gpus_per_server;
        result = cal_busbw(gpu_type,nvlink_bw,bw_per_nic,_temp_nics_per_server,nranks,coll_type,1,nic_type);
      }
    }else{
      
      comp_time = 0;
      return comp_time;
    }
    
    bw_ratio = cal_ratio(data_size,nranks,tp_size,gpus_per_server,group_type,coll_type,result.is_nvlink);
    cout<<"Communication Type: "<<coll_type<<"Communication Group: "<<group_type<<"Group Size: "<< nranks<<"Data Size: "<<data_size<<"Ratio: "<<bw_ratio<<"Bottleneck is nvlink: "<<result.is_nvlink<<endl;
    if(comtype == ComType::All_Reduce){
      comp_time = data_size * GBps / (bw_ratio * result.busbw) * 1e9 * 2 * 
            (nranks - 1) / (nranks / 1.0);
            
    } else {
      comp_time = data_size * GBps / (bw_ratio * result.busbw) * 1e9  * 
            (nranks - 1) / (nranks / 1.0);
             
    }
    
  return comp_time;
}

std::pair<float,float> Layer::compute_busbw(ComType comtype, int nranks, uint64_t data_size,Tick total_comm){
  float algbw = data_size / (total_comm / FREQ) * 1000000 * GBps;
  float busbw = 0.0;
  if (comtype == ComType::All_Reduce) {
    busbw = algbw * 2 * (nranks - 1) / (nranks / 1.0);
  } else if (
      comtype == ComType::All_Gather || comtype == ComType::Reduce_Scatter ||
      comtype == ComType::All_to_All) {
    busbw = algbw * (nranks - 1) / (nranks / 1.0);
  } else {
    busbw = 0.0;
  }

  return std::make_pair(algbw,busbw);
}
void Layer::issue_forward_pass_comm(
    SchedulingPolicy pref_scheduling,
    CollectiveBarrier barrier) {
  MockNcclLog* NcclLog = MockNcclLog::getInstance();
  #ifdef ANALYTI
    fwd_barrier = barrier;
    if (generator->id == 0){
      NcclLog->writeLog(
          NcclLogLevel::DEBUG,
          "forward pass for layer %s is analytical ",
          id.c_str());
      NcclLog->writeLog(
          NcclLogLevel::DEBUG,
          "forward pass for layer-id %d is analytical ",
          layer_num);
    }
    release_fwd_communicator();
    if (barrier == CollectiveBarrier::Blocking) {
      workload->call(EventType::General, NULL);
    }
    return;
  #endif
  DataSet* fp = NULL;
  fwd_barrier = barrier;
  collective_counter++;
  RepeatLayerScope cache_scope =
      repeat_layer_scope(*this, fwd_pass_group_type);
  std::string cache_key =
      repeat_layer_key(
          *this,
          "forward",
          cache_scope.group_index,
          pref_scheduling,
          barrier);
  if (fwd_pass_comm_type != ComType::None && fwd_pass_comm_size > 0 &&
      replay_cached_collective(
          this,
          cache_key,
          fwd_pass_datasets,
          fwd_repeat_cache_keys,
          EventType::Fwd_Comm_Finished,
          cache_scope.rank_count)) {
    return;
  }
  if (fwd_pass_comm_type == ComType::All_Reduce) {
    #ifdef PHY_MTP
    fp = generator->generate_all_reduce(
        fwd_pass_comm_size,
        fwd_pass_comm_involved_dimensions,
        pref_scheduling,
        layer_num,
        EventType::Fwd_Comm_Finished,
        this);
    #else
    fp = generator->generate_all_reduce(
        fwd_pass_comm_size,
        fwd_pass_comm_involved_dimensions,
        pref_scheduling,
        layer_num);
    #endif
    if (!fp->active) {
      finish_repeat_representative(this, cache_key, 0);
      if (generator->id == 0) {
        std::cout
            << "info: all dims disabled, no forward pass collective for layer: "
            << id << std::endl;
      }
      collective_counter--;
      delete fp;
      release_fwd_communicator();
      if (barrier == CollectiveBarrier::Blocking) {
        workload->call(EventType::General, NULL);
      }
      return;
    }
    if (generator->id == 0) {
      std::cout << "info: all-reduce forward pass collective issued for layer: "
                << id << ",";
      print_involved_dimensions(fwd_pass_comm_involved_dimensions);
    }
  } else if (fwd_pass_comm_type == ComType::All_to_All) {
    #ifdef PHY_MTP
    fp = generator->generate_all_to_all(
        fwd_pass_comm_size,
        fwd_pass_comm_involved_dimensions,
        pref_scheduling,
        layer_num,
        EventType::Fwd_Comm_Finished,
        this);
    #else
    fp = generator->generate_all_to_all(
        fwd_pass_comm_size,
        fwd_pass_comm_involved_dimensions,
        pref_scheduling,
        layer_num);
    #endif
    if (!fp->active) {
      finish_repeat_representative(this, cache_key, 0);
      if (generator->id == 0) {
        std::cout
            << "info: all dims disabled, no forward pass collective for layer: "
            << id << std::endl;
      }
      collective_counter--;
      delete fp;
      release_fwd_communicator();
      if (barrier == CollectiveBarrier::Blocking) {
        workload->call(EventType::General, NULL);
      }
      return;
    }
    if (generator->id == 0) {
      std::cout << "info: all-to-all forward pass collective issued for layer: "
                << id << ",";
      print_involved_dimensions(fwd_pass_comm_involved_dimensions);
    }
  } else if (fwd_pass_comm_type == ComType::All_Gather) {
    #ifdef PHY_MTP
    fp = generator->generate_all_gather(
        fwd_pass_comm_size,
        fwd_pass_comm_involved_dimensions,
        pref_scheduling,
        layer_num,
        EventType::Fwd_Comm_Finished,
        this);
    #else
    fp = generator->generate_all_gather(
        fwd_pass_comm_size,
        fwd_pass_comm_involved_dimensions,
        pref_scheduling,
        layer_num);
    #endif
    if (!fp->active) {
      finish_repeat_representative(this, cache_key, 0);
      if (generator->id == 0) {
        std::cout
            << "info: all dims disabled, no forward pass collective for layer: "
            << id << std::endl;
      }
      collective_counter--;
      delete fp;
      release_fwd_communicator();
      if (barrier == CollectiveBarrier::Blocking) {
        workload->call(EventType::General, NULL);
      }
      return;
    }
    if (generator->id == 0) {
      std::cout << "info: all-gather forward pass collective issued for layer: "
                << id << ",";
      print_involved_dimensions(fwd_pass_comm_involved_dimensions);
    }
  } else if (fwd_pass_comm_type == ComType::Reduce_Scatter) {
    #ifdef PHY_MTP
    fp = generator->generate_reduce_scatter(
        fwd_pass_comm_size,
        fwd_pass_comm_involved_dimensions,
        pref_scheduling,
        layer_num,
        EventType::Fwd_Comm_Finished,
        this);
    #else
    fp = generator->generate_reduce_scatter(
        fwd_pass_comm_size,
        fwd_pass_comm_involved_dimensions,
        pref_scheduling,
        layer_num);
    #endif
    if (!fp->active) {
      finish_repeat_representative(this, cache_key, 0);
      if (generator->id == 0) {
        std::cout
            << "info: all dims disabled, no forward pass collective for layer: "
            << id << std::endl;
      }
      collective_counter--;
      delete fp;
      release_fwd_communicator();
      if (barrier == CollectiveBarrier::Blocking) {
        workload->call(EventType::General, NULL);
      }
      return;
    }
    if (generator->id == 0) {
      std::cout
          << "info: reduce-scatter forward pass collective issued for layer: "
          << id << ",";
      print_involved_dimensions(fwd_pass_comm_involved_dimensions);
    }
  } else if (fwd_pass_comm_type == ComType::None) {
    collective_counter--;
    if (generator->id == 0) {
      std::cout << "info: no forward pass collective for layer: " << id
                << std::endl;
    }
    if (barrier == CollectiveBarrier::Blocking) {
      workload->call(EventType::General, NULL);
    }
    return;
  } else {
    Sys::sys_panic("no known collective operation! ");
  }
  #ifndef PHY_MTP
  fwd_pass_datasets[fp->my_id] = fp;
  fwd_repeat_cache_keys[fp->my_id] = cache_key;
  fp->set_notifier(this, EventType::Fwd_Comm_Finished);
  #endif
  NcclLog->writeLog(NcclLogLevel::DEBUG,"Fwd_Comm_Finished set_notifier success");
}
void Layer::issue_input_grad_comm(
    SchedulingPolicy pref_scheduling,
    CollectiveBarrier barrier) {
  MockNcclLog* NcclLog = MockNcclLog::getInstance();  
  #ifdef ANALYTI
  ig_barrier = barrier;
  if (generator->id == 0){
    NcclLog->writeLog(
        NcclLogLevel::DEBUG,
        "input grad collective for layer %s is analytical ",
        id.c_str());
    NcclLog->writeLog(
        NcclLogLevel::DEBUG,
        "input grad collective for layer-id %d is analytical ",
        layer_num);
  }
    
  release_input_grad_communicator();
  if (barrier == CollectiveBarrier::Blocking) {
    workload->call(EventType::General, NULL);
  }
  return;
  #endif
  DataSet* ig = NULL;
  ig_barrier = barrier;
  collective_counter++;
  RepeatLayerScope cache_scope =
      repeat_layer_scope(*this, input_grad_group_type);
  std::string cache_key =
      repeat_layer_key(
          *this,
          "input_grad",
          cache_scope.group_index,
          pref_scheduling,
          barrier);
  if (input_grad_comm_type != ComType::None && input_grad_comm_size > 0 &&
      replay_cached_collective(
          this,
          cache_key,
          input_grad_datasets,
          input_grad_repeat_cache_keys,
          EventType::Input_Grad_Comm_Finished,
          cache_scope.rank_count)) {
    return;
  }
  if (input_grad_comm_type == ComType::All_Reduce) {
    #ifdef PHY_MTP
        ig = generator->generate_all_reduce(
        input_grad_comm_size,
        input_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num,
        EventType::Input_Grad_Comm_Finished,
        this);
    #else
    ig = generator->generate_all_reduce(
        input_grad_comm_size,
        input_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num);
    #endif
    if (!ig->active) {
      finish_repeat_representative(this, cache_key, 0);
      if (generator->id == 0) {
        std::cout
            << "info: all dims disabled, no input grad collective for layer: "
            << id << std::endl;
      }
      collective_counter--;
      delete ig;
      release_input_grad_communicator();
      if (barrier == CollectiveBarrier::Blocking) {
        workload->call(EventType::General, NULL);
      }
      return;
    }
    if (generator->id == 0) {
      std::cout << "info: all-reduce input grad collective issued for layer: "
                << id << ",";
      print_involved_dimensions(input_grad_comm_involved_dimensions);
    }
  } else if (input_grad_comm_type == ComType::All_to_All) {
    #ifdef PHY_MTP
    ig = generator->generate_all_to_all(
        input_grad_comm_size,
        input_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num,
        EventType::Input_Grad_Comm_Finished,
        this);
    #else
    ig = generator->generate_all_to_all(
        input_grad_comm_size,
        input_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num);
    #endif
    if (!ig->active) {
      finish_repeat_representative(this, cache_key, 0);
      if (generator->id == 0) {
        std::cout
            << "info: all dims disabled, no input grad collective for layer: "
            << id << std::endl;
      }
      collective_counter--;
      delete ig;
      release_input_grad_communicator();
      if (barrier == CollectiveBarrier::Blocking) {
        workload->call(EventType::General, NULL);
      }
      return;
    }
    if (generator->id == 0) {
      std::cout << "info: all-to-all input grad collective issued for layer: "
                << id << ",";
      print_involved_dimensions(input_grad_comm_involved_dimensions);
    }
  } else if (input_grad_comm_type == ComType::All_Gather) {
    #ifdef PHY_MTP
    ig = generator->generate_all_gather(
        input_grad_comm_size,
        input_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num,
        EventType::Input_Grad_Comm_Finished,
        this);
    #else
    ig = generator->generate_all_gather(
        input_grad_comm_size,
        input_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num);
    #endif
    if (!ig->active) {
      finish_repeat_representative(this, cache_key, 0);
      if (generator->id == 0) {
        std::cout
            << "info: all dims disabled, no input grad collective for layer: "
            << id << std::endl;
      }
      collective_counter--;
      delete ig;
      release_input_grad_communicator();
      if (barrier == CollectiveBarrier::Blocking) {
        workload->call(EventType::General, NULL);
      }
      return;
    }
    if (generator->id == 0) {
      std::cout << "info: all-gather input grad collective issued for layer: "
                << id << ",";
      print_involved_dimensions(input_grad_comm_involved_dimensions);
    }
  } else if (input_grad_comm_type == ComType::Reduce_Scatter) {
    #ifdef PHY_MTP
    ig = generator->generate_reduce_scatter(
        input_grad_comm_size,
        input_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num,
        EventType::Input_Grad_Comm_Finished,
        this);
    #else
    ig = generator->generate_reduce_scatter(
        input_grad_comm_size,
        input_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num);
    #endif
    if (!ig->active) {
      finish_repeat_representative(this, cache_key, 0);
      if (generator->id == 0) {
        std::cout
            << "info: all dims disabled, no input grad collective for layer: "
            << id << std::endl;
      }
      collective_counter--;
      delete ig;
      release_input_grad_communicator();
      if (barrier == CollectiveBarrier::Blocking) {
        workload->call(EventType::General, NULL);
      }
      return;
    }
    if (generator->id == 0) {
      std::cout
          << "info: reduce-scatter input grad collective issued for layer: "
          << id << ",";
      print_involved_dimensions(input_grad_comm_involved_dimensions);
    }
  } else if (input_grad_comm_type == ComType::None) {
    collective_counter--;
    if (generator->id == 0) {
      std::cout << "info: no input grad collective for layer: " << id
                << std::endl;
    }
    if (barrier == CollectiveBarrier::Blocking) {
      workload->call(EventType::General, NULL);
    }
    return;
  } else {
    std::cout << "no known collective operation! for layer: " << id
              << std::endl;
    Sys::sys_panic("no known collective operation! ");
  }
  #ifndef PHY_MTP
  input_grad_datasets[ig->my_id] = ig;
  input_grad_repeat_cache_keys[ig->my_id] = cache_key;
  ig->set_notifier(this, EventType::Input_Grad_Comm_Finished);
  #endif
}
void Layer::issue_weight_grad_comm(
    SchedulingPolicy pref_scheduling,
    CollectiveBarrier barrier) {
  MockNcclLog* NcclLog = MockNcclLog::getInstance();
  #ifdef ANALYTI
  wg_barrier = barrier;
  if (generator->id == 0){
    NcclLog->writeLog(
        NcclLogLevel::DEBUG,
        "weight grad collective for layer %s is analytical ",
        id.c_str());
    NcclLog->writeLog(
        NcclLogLevel::DEBUG,
        "weight grad collective for layer-id %d is analytical ",
        layer_num);
  }
    
  release_weight_grad_communicator();
  if (barrier == CollectiveBarrier::Blocking) {
    workload->call(EventType::General, NULL);
  }
  return;
  #endif
  DataSet* wg = NULL;
  wg_barrier = barrier;
  collective_counter++;
  if (workload->pipeline != nullptr && workload->pipeline->ideal_dp_network() &&
      weight_grad_group_type == MockNccl::GroupType::DP &&
      weight_grad_comm_type != ComType::None && weight_grad_comm_size != 0) {
    // Account for the logical stream so the normal finish/update drain waits for it.
    wg = new DataSet(1);
    weight_grad_datasets[wg->my_id] = wg;
    wg->set_notifier(this, EventType::Wight_Grad_Comm_Finished);
    ++generator->streams_injected;
    rendezvous_ideal_dp(*this, wg);
    return;
  }
  RepeatLayerScope cache_scope =
      repeat_layer_scope(*this, weight_grad_group_type);
  std::string cache_key =
      repeat_layer_key(
          *this,
          "weight_grad",
          cache_scope.group_index,
          pref_scheduling,
          barrier);
  if (weight_grad_comm_type != ComType::None && weight_grad_comm_size > 0 &&
      replay_cached_collective(
          this,
          cache_key,
          weight_grad_datasets,
          weight_grad_repeat_cache_keys,
          EventType::Wight_Grad_Comm_Finished,
          cache_scope.rank_count)) {
    return;
  }
  if (weight_grad_comm_type == ComType::All_Reduce) {
    #ifdef PHY_MTP
    wg = generator->generate_all_reduce(
        weight_grad_comm_size,
        weight_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num,
        EventType::Wight_Grad_Comm_Finished,
        this);
    #else
    wg = generator->generate_all_reduce(
        weight_grad_comm_size,
        weight_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num);
    #endif
    if (!wg->active) {
      finish_repeat_representative(this, cache_key, 0);
      if (generator->id == 0) {
        std::cout
            << "info: all dims disabled, no weight grad collective for layer: "
            << id << std::endl;
      }
      collective_counter--;
      delete wg;
      release_weight_grad_communicator();
      if (barrier == CollectiveBarrier::Blocking) {
        workload->call(EventType::General, NULL);
      }
      return;
    }
    if (generator->id == 0) {
      std::cout << "info: all-reduce weight grad collective issued for layer: "
                << id << " with size: " << weight_grad_comm_size << ",";
      print_involved_dimensions(weight_grad_comm_involved_dimensions);
    }
  } else if (weight_grad_comm_type == ComType::All_to_All) {
    #ifdef PHY_MTP
    wg = generator->generate_all_to_all(
        weight_grad_comm_size,
        weight_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num,
        EventType::Wight_Grad_Comm_Finished,
        this);
    #else
    wg = generator->generate_all_to_all(
        weight_grad_comm_size,
        weight_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num);
    #endif
    if (!wg->active) {
      finish_repeat_representative(this, cache_key, 0);
      if (generator->id == 0) {
        std::cout
            << "info: all dims disabled, no weight grad collective for layer: "
            << id << std::endl;
      }
      collective_counter--;
      delete wg;
      release_weight_grad_communicator();
      if (barrier == CollectiveBarrier::Blocking) {
        workload->call(EventType::General, NULL);
      }
      return;
    }
    if (generator->id == 0) {
      std::cout << "info: all-to-all weight grad collective issued for layer: "
                << id << " with size: " << weight_grad_comm_size << ",";
      print_involved_dimensions(weight_grad_comm_involved_dimensions);
    }
  } else if (weight_grad_comm_type == ComType::All_Gather) {
    if(generator->id == 0) std::cout << "Layer issue wg all gather at tick: " << Sys::boostedTick() << std::endl;
    #ifdef PHY_MTP
    wg = generator->generate_all_gather(
        weight_grad_comm_size,
        weight_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num,
        EventType::Wight_Grad_Comm_Finished,
        this);
    #else
    wg = generator->generate_all_gather(
        weight_grad_comm_size,
        weight_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num);
    #endif
    if (!wg->active) {
      finish_repeat_representative(this, cache_key, 0);
      if (generator->id == 0) {
        std::cout
            << "info: all dims disabled, no weight grad collective for layer: "
            << id << std::endl;
      }
      collective_counter--;
      delete wg;
      release_weight_grad_communicator();
      if (barrier == CollectiveBarrier::Blocking) {
        workload->call(EventType::General, NULL);
      }
      return;
    }
    if (generator->id == 0) {
      std::cout << "info: all-gather weight grad collective issued for layer: "
                << id << ",";
      print_involved_dimensions(weight_grad_comm_involved_dimensions);
    }
  } else if (weight_grad_comm_type == ComType::Reduce_Scatter) {
    #ifdef PHY_MTP
    wg = generator->generate_reduce_scatter(
        weight_grad_comm_size,
        weight_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num,
        EventType::Wight_Grad_Comm_Finished,
        this);
    #else
    wg = generator->generate_reduce_scatter(
        weight_grad_comm_size,
        weight_grad_comm_involved_dimensions,
        pref_scheduling,
        layer_num);
    #endif
    if (!wg->active) {
      finish_repeat_representative(this, cache_key, 0);
      if (generator->id == 0) {
        std::cout
            << "info: all dims disabled, no weight grad collective for layer: "
            << id << std::endl;
      }
      collective_counter--;
      delete wg;
      release_weight_grad_communicator();
      if (barrier == CollectiveBarrier::Blocking) {
        workload->call(EventType::General, NULL);
      }
      return;
    }
    if (generator->id == 0) {
      std::cout
          << "info: reduce-scatter weight grad collective issued for layer: "
          << id << ",";
      print_involved_dimensions(weight_grad_comm_involved_dimensions);
    }
  } else if (weight_grad_comm_type == ComType::None) {
    collective_counter--;
    if (generator->id == 0) {
      std::cout << "info: no weight grad collective for layer: " << id
                << std::endl;
    }
    if (barrier == CollectiveBarrier::Blocking) {
      workload->call(EventType::General, NULL);
    }
    return;
  } else {
    Sys::sys_panic("no known collective operation! ");
  }
  #ifndef PHY_MTP
  weight_grad_datasets[wg->my_id] = wg;
  weight_grad_repeat_cache_keys[wg->my_id] = cache_key;
  wg->set_notifier(this, EventType::Wight_Grad_Comm_Finished);
  #endif
}
} // namespace AstraSim
