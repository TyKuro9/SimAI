#ifndef ASTRA_SIM_PIPELINE_PLAN_HH
#define ASTRA_SIM_PIPELINE_PLAN_HH

#include <algorithm>
#include <cstdint>
#include <limits>
#include <stdexcept>
#include <string>
#include <vector>

namespace AstraSim {

struct PipelineAction {
  bool forward;
  int microbatch;
};

struct PipelineRank {
  int stage;
  int replica;
  int tensor_rank;
  int previous;
  int next;
};

struct PipelineExpertGroups {
  std::vector<std::vector<int>> expert;
  std::vector<std::vector<int>> expert_data;
};

// Matches the existing [DP][PP][TP] rank layout; PP keeps DP and TP fixed.
inline PipelineRank pipeline_rank(int rank, int world, int tp, int pp) {
  if (world <= 0 || tp <= 0 || pp <= 0 ||
      int64_t(tp) * pp > world || world % (tp * pp) != 0 ||
      rank < 0 || rank >= world) {
    throw std::invalid_argument("invalid pipeline rank mesh");
  }
  const int stage = (rank / tp) % pp;
  return {stage, rank / (tp * pp), rank % tp,
          stage == 0 ? -1 : rank - tp,
          stage == pp - 1 ? -1 : rank + tp};
}

inline std::vector<PipelineAction> pipeline_actions(
    int stages, int stage, int microbatches, const std::string& schedule) {
  if (stages <= 0 || stage < 0 || stage >= stages || microbatches <= 0 ||
      (schedule != "1f1b" && schedule != "gpipe")) {
    throw std::invalid_argument("invalid pipeline schedule");
  }
  std::vector<PipelineAction> actions;
  const int warmup = schedule == "gpipe"
                         ? microbatches
                         : std::min(stages - stage - 1, microbatches);
  for (int mb = 0; mb < warmup; ++mb) actions.push_back({true, mb});
  for (int mb = 0; mb < microbatches - warmup; ++mb) {
    actions.push_back({true, mb + warmup});
    actions.push_back({false, mb});
  }
  for (int mb = microbatches - warmup; mb < microbatches; ++mb) {
    actions.push_back({false, mb});
  }
  return actions;
}

inline PipelineExpertGroups pipeline_expert_groups(int world, int tp, int pp, int ep) {
  pipeline_rank(0, world, tp, pp);
  const int dp = world / (tp * pp);
  const bool folded = ep > dp;
  const int mesh = folded ? world / pp : dp;
  if (ep <= 0 || mesh % ep != 0) {
    throw std::invalid_argument("EP must divide its stage-local expert mesh");
  }
  PipelineExpertGroups groups;
  for (int stage = 0; stage < pp; ++stage) {
    for (int lane = 0; lane < (folded ? 1 : tp); ++lane) {
      std::vector<int> order;
      for (int tensor = folded ? 0 : lane; tensor < (folded ? tp : lane + 1); ++tensor)
        for (int replica = 0; replica < dp; ++replica)
          order.push_back(replica * pp * tp + stage * tp + tensor);
      for (int first = 0; first < mesh; first += ep)
        groups.expert.emplace_back(order.begin() + first, order.begin() + first + ep);
      for (int offset = 0; offset < ep; ++offset) {
        std::vector<int> replicas;
        for (int first = 0; first < mesh; first += ep) replicas.push_back(order[first + offset]);
        groups.expert_data.push_back(replicas);
      }
    }
  }
  return groups;
}

inline int pipeline_tag(int pass, int microbatches, int mb, bool forward) {
  if (pass < 0 || microbatches <= 0 || mb < 0 || mb >= microbatches) {
    throw std::invalid_argument("invalid pipeline message identity");
  }
  // Ordinary API tags are small; NCCL edge tags occupy [2^30, 2^31).
  const int64_t tag = 0x20000000LL +
                      2 * (int64_t(pass) * microbatches + mb) + !forward;
  if (tag >= 0x40000000LL) {
    throw std::overflow_error("pipeline message tag space exhausted");
  }
  return static_cast<int>(tag);
}

}  // namespace AstraSim
#endif
