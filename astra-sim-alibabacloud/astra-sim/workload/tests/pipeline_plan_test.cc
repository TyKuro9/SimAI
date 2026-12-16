#include "astra-sim/workload/PipelinePlan.hh"
#include <cassert>
#include <iostream>
#include <set>

using namespace AstraSim;

int main() {
  std::set<std::pair<int, int>> edges;
  for (int rank = 0; rank < 256; ++rank) {
    const auto mesh = pipeline_rank(rank, 256, 8, 8);
    assert(mesh.stage == (rank / 8) % 8);
    assert(mesh.replica == rank / 64);
    if (mesh.next >= 0) {
      assert(pipeline_rank(mesh.next, 256, 8, 8).previous == rank);
      edges.emplace(rank, mesh.next);
    }
  }
  assert(edges.size() == 32 * 7);
  for (int ep : {1, 2, 4, 8, 16, 32}) {
    const auto groups = pipeline_expert_groups(256, 8, 8, ep);
    for (const auto& mesh : {groups.expert, groups.expert_data}) {
      std::set<int> members;
      for (const auto& group : mesh) {
        assert(!group.empty());
        const int stage = pipeline_rank(group.front(), 256, 8, 8).stage;
        for (int rank : group) {
          assert(pipeline_rank(rank, 256, 8, 8).stage == stage);
          assert(members.insert(rank).second);
        }
      }
      assert(members.size() == 256);
    }
    for (const auto& group : groups.expert) assert(group.size() == size_t(ep));
  }
  assert(pipeline_expert_groups(256, 8, 8, 4).expert.front() ==
         std::vector<int>({0, 64, 128, 192}));
  for (const std::string schedule : {"1f1b", "gpipe"}) {
    for (int stages : {1, 2, 4, 8}) {
      for (int microbatches : {1, 3, 6, 12}) {
        std::vector<std::vector<PipelineAction>> plans;
        std::vector<size_t> cursor(stages);
        std::vector<std::vector<bool>> forward(stages, std::vector<bool>(microbatches));
        auto backward = forward;
        for (int stage = 0; stage < stages; ++stage) {
          plans.push_back(pipeline_actions(stages, stage, microbatches, schedule));
          assert(plans.back().size() == size_t(2 * microbatches));
        }
        int done = 0;
        while (done < 2 * stages * microbatches) {
          bool progress = false;
          for (int stage = 0; stage < stages; ++stage) {
            if (cursor[stage] == plans[stage].size()) continue;
            const auto action = plans[stage][cursor[stage]];
            const int mb = action.microbatch;
            if (action.forward && stage > 0 && !forward[stage - 1][mb]) continue;
            if (!action.forward && (!forward[stage][mb] ||
                (stage + 1 < stages && !backward[stage + 1][mb]))) continue;
            auto& flags = action.forward ? forward[stage] : backward[stage];
            assert(!flags[mb]);
            flags[mb] = true;
            ++cursor[stage];
            ++done;
            progress = true;
          }
          assert(progress);  // No stage can wait cyclically on another stage.
        }
      }
    }
  }
  const auto plan = pipeline_actions(4, 0, 6, "1f1b");
  assert(plan[0].forward && plan[0].microbatch == 0);
  assert(plan[3].forward && plan[3].microbatch == 3);
  assert(!plan[4].forward && plan[4].microbatch == 0);
  std::set<int> tags;
  for (int pass = 0; pass < 3; ++pass)
    for (int mb = 0; mb < 12; ++mb)
      for (bool forward : {false, true})
        assert(tags.insert(pipeline_tag(pass, 12, mb, forward)).second);
  bool rejected = false;
  try { pipeline_rank(0, 256, 7, 8); }
  catch (const std::invalid_argument&) { rejected = true; }
  assert(rejected);
  rejected = false;
  try { pipeline_expert_groups(256, 8, 8, 64); }
  catch (const std::invalid_argument&) { rejected = true; }
  assert(rejected);
  assert(pipeline_tag(0, 6, 0, true) < (1 << 30));
  rejected = false;
  try { pipeline_actions(4, 0, 0, "1f1b"); }
  catch (const std::invalid_argument&) { rejected = true; }
  assert(rejected);
  std::cout << "pipeline plan: 32 PP groups, 32 schedule cases, tags and validation passed\n";
}
