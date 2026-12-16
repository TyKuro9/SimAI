#ifndef ASTRA_SIM_PIPELINE_HH
#define ASTRA_SIM_PIPELINE_HH

#include <fstream>
#include <string>
#include <utility>
#include <vector>
#include "PipelinePlan.hh"
#include "astra-sim/system/Callable.hh"
#include "astra-sim/system/Common.hh"

namespace AstraSim {
class Workload;
class Layer;

class Pipeline : public Callable {
 public:
  Pipeline(Workload* workload, const std::string& schedule,
           const std::string& ranges);
  void advance();
  void wake();
  void call(EventType event, CallData* data) override;
  void receive_finished(bool forward, int microbatch, int peer);
  void send_finished(bool forward, int microbatch, int peer);
  void trace_dp_tail(const char* event, int layer);
  void report();
  bool ideal_dp_network() const {
    return network_ablation_ == NetworkAblation::DP ||
           network_ablation_ == NetworkAblation::Both;
  }
  Tick receive_wait_ticks() const { return receive_wait_ticks_; }

 private:
  enum class NetworkAblation { None, DP, PP, Both };
  bool ideal_pp_network() const {
    return network_ablation_ == NetworkAblation::PP ||
           network_ablation_ == NetworkAblation::Both;
  }
  struct Task {
    int layer;
    int phase;  // 0: forward, 1: input gradient, 2: weight gradient
    int action;
    bool action_begin;
    bool action_end;
  };
  Workload* workload_;
  PipelineRank rank_;
  std::string schedule_;
  std::vector<std::pair<int, int>> ranges_;
  std::vector<PipelineAction> actions_;
  std::vector<Task> tasks_;
  std::vector<bool> received_forward_;
  std::vector<bool> received_backward_;
  NetworkAblation network_ablation_ = NetworkAblation::None;
  bool dp_stress_ = false;
  bool dp_stress_ag_ready_ = false;
  size_t task_ = 0;
  int step_ = 0;
  int active_action_ = -1;
  bool started_ = false;
  bool advancing_ = false;
  bool resume_ = false;
  bool waiting_receive_ = false;
  Tick receive_wait_start_ = 0;
  Tick receive_wait_ticks_ = 0;
  Tick compute_until_ = 0;
  uint64_t pending_sends_ = 0;
  uint64_t pending_receives_ = 0;
  uint64_t sent_messages_ = 0;
  uint64_t received_messages_ = 0;
  uint64_t bytes_ = 0;
  uint64_t compute_ticks_ = 0;
  std::ofstream trace_;
  bool trace_opened_ = false;
  bool rank_reported_ = false;

  void build_tasks();
  void build_dp_stress_tasks(const char* stages);
  void rendezvous_dp_stress_ag();
  void post_receives();
  void send(const PipelineAction& action);
  void trace(const char* event, int action, int layer = -1, int peer = -1);
  void step();
  bool communication_finished(const Task& task) const;
  bool has_network_communication(const Task& task) const;
  void issue(const Task& task);
};
}  // namespace AstraSim
#endif
