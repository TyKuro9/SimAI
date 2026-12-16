#ifndef ASTRA_SIM_NS3_ROUTING_POLICY_H
#define ASTRA_SIM_NS3_ROUTING_POLICY_H

#include <algorithm>
#include <cctype>
#include <cstdint>
#include <stdexcept>
#include <string>
#include <vector>

namespace AstraSim {

enum class Ns3RoutingPolicy {
  Ecmp,
  Spray,
  SprayDynamic,
  SprayPathAware,
  SprayFlowlet,
  SprayDualTable,
  SprayAdaptive,
  SprayDynamicChunk,
  SprayDisjointChunk,
  SprayPacketDlb,
  SpraySwitchDlb,
  SprayMultiQpDlb,
};

inline std::string NormalizeNs3RoutingValue(const char* value) {
  std::string normalized = value ? value : "";
  std::transform(
      normalized.begin(), normalized.end(), normalized.begin(),
      [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
  return normalized;
}

inline Ns3RoutingPolicy ParseNs3RoutingPolicy(const char* value) {
  const std::string normalized = NormalizeNs3RoutingValue(value);
  if (normalized.empty() || normalized == "ecmp" ||
      normalized == "flow_ecmp" || normalized == "legacy") {
    return Ns3RoutingPolicy::Ecmp;
  }
  if (normalized == "spray" || normalized == "qp_spray" ||
      normalized == "flow_spray") {
    return Ns3RoutingPolicy::Spray;
  }
  if (normalized == "spray_dynamic" || normalized == "dynamic_spray" ||
      normalized == "qp_dynamic" || normalized == "dynamic_qp") {
    return Ns3RoutingPolicy::SprayDynamic;
  }
  if (normalized == "spray_path" || normalized == "spray_path_aware" ||
      normalized == "path_aware" || normalized == "qp_path") {
    return Ns3RoutingPolicy::SprayPathAware;
  }
  if (normalized == "spray_flowlet" || normalized == "flowlet_spray" ||
      normalized == "dynamic_flowlet" || normalized == "flowlet_dynamic") {
    return Ns3RoutingPolicy::SprayFlowlet;
  }
  if (normalized == "spray_dual_table" ||
      normalized == "dual_table_spray" ||
      normalized == "dual_table_flowlet" ||
      normalized == "zcube_dual_table") {
    return Ns3RoutingPolicy::SprayDualTable;
  }
  if (normalized == "spray_adaptive" ||
      normalized == "adaptive_spray" ||
      normalized == "zcube_adaptive" || normalized == "eta_spray") {
    return Ns3RoutingPolicy::SprayAdaptive;
  }
  if (normalized == "spray_dynamic_chunk" ||
      normalized == "dynamic_chunk_spray" ||
      normalized == "chunk_spray" || normalized == "chunk_adaptive") {
    return Ns3RoutingPolicy::SprayDynamicChunk;
  }
  if (normalized == "spray_disjoint_chunk" ||
      normalized == "disjoint_chunk_spray" ||
      normalized == "zcube_disjoint_chunk" ||
      normalized == "spray_dynamic_pair") {
    return Ns3RoutingPolicy::SprayDisjointChunk;
  }
  if (normalized == "spray_packet_dlb" ||
      normalized == "spray_packet_dlb_legacy" ||
      normalized == "packet_dlb" ||
      normalized == "packet_spray" || normalized == "dlb_spray") {
    return Ns3RoutingPolicy::SprayPacketDlb;
  }
  if (normalized == "spray_switch_dlb" ||
      normalized == "switch_packet_dlb" ||
      normalized == "hop_by_hop_dlb" ||
      normalized == "packet_dlb_hop_by_hop") {
    return Ns3RoutingPolicy::SpraySwitchDlb;
  }
  if (normalized == "spray_multi_qp_dlb" ||
      normalized == "multi_qp_packet_dlb" ||
      normalized == "packet_dlb_multi_qp" ||
      normalized == "realistic_packet_dlb") {
    return Ns3RoutingPolicy::SprayMultiQpDlb;
  }
  throw std::invalid_argument(
      "expected ecmp, spray/qp_spray, spray_dynamic/qp_dynamic, or "
      "spray_path/qp_path, spray_flowlet/dynamic_flowlet, or "
      "spray_dual_table/dual_table_flowlet, spray_adaptive/eta_spray, or "
      "spray_dynamic_chunk/chunk_spray, "
      "spray_disjoint_chunk/zcube_disjoint_chunk, "
      "spray_packet_dlb/spray_packet_dlb_legacy/packet_dlb, or "
      "spray_switch_dlb/switch_packet_dlb, or "
      "spray_multi_qp_dlb/multi_qp_packet_dlb");
}

inline bool IsNs3SprayPolicy(Ns3RoutingPolicy policy) {
  return policy == Ns3RoutingPolicy::Spray ||
         policy == Ns3RoutingPolicy::SprayDynamic ||
         policy == Ns3RoutingPolicy::SprayPathAware ||
         policy == Ns3RoutingPolicy::SprayFlowlet ||
         policy == Ns3RoutingPolicy::SprayDualTable ||
         policy == Ns3RoutingPolicy::SprayAdaptive ||
         policy == Ns3RoutingPolicy::SprayDynamicChunk ||
         policy == Ns3RoutingPolicy::SprayDisjointChunk;
}

inline bool IsNs3DynamicChunkPolicy(Ns3RoutingPolicy policy) {
  return policy == Ns3RoutingPolicy::SprayDynamicChunk ||
         policy == Ns3RoutingPolicy::SprayDisjointChunk;
}

inline bool IsNs3DisjointChunkPolicy(Ns3RoutingPolicy policy) {
  return policy == Ns3RoutingPolicy::SprayDisjointChunk;
}

inline bool IsNs3PacketDlbPolicy(Ns3RoutingPolicy policy) {
  return policy == Ns3RoutingPolicy::SprayPacketDlb ||
         policy == Ns3RoutingPolicy::SpraySwitchDlb;
}

inline bool IsNs3SwitchDlbPolicy(Ns3RoutingPolicy policy) {
  return policy == Ns3RoutingPolicy::SpraySwitchDlb;
}

inline bool IsNs3MultiQpDlbPolicy(Ns3RoutingPolicy policy) {
  return policy == Ns3RoutingPolicy::SprayMultiQpDlb;
}

inline uint32_t ParseNs3SprayWidth(const char* value) {
  const std::string normalized = NormalizeNs3RoutingValue(value);
  if (normalized.empty()) {
    return 4;
  }

  size_t consumed = 0;
  unsigned long parsed = 0;
  try {
    parsed = std::stoul(normalized, &consumed, 10);
  } catch (const std::exception&) {
    throw std::invalid_argument("spray width must be an integer from 1 to 16");
  }
  if (consumed != normalized.size() || parsed < 1 || parsed > 16) {
    throw std::invalid_argument("spray width must be an integer from 1 to 16");
  }
  return static_cast<uint32_t>(parsed);
}

inline uint32_t EffectiveNs3SprayWidth(
    uint64_t total_bytes,
    uint32_t configured_width) {
  if (total_bytes == 0) {
    return 1;
  }
  return static_cast<uint32_t>(
      std::min<uint64_t>(total_bytes, std::max<uint32_t>(1, configured_width)));
}

inline std::vector<uint64_t> SplitNs3SprayBytes(
    uint64_t total_bytes,
    uint32_t stripe_count) {
  stripe_count = EffectiveNs3SprayWidth(total_bytes, stripe_count);
  std::vector<uint64_t> stripes(stripe_count, total_bytes / stripe_count);
  const uint64_t remainder = total_bytes % stripe_count;
  for (uint32_t index = 0; index < remainder; ++index) {
    ++stripes[index];
  }
  return stripes;
}

inline std::vector<uint64_t> SplitNs3P2rLatencyCompensatedBytes(
    uint64_t total_bytes,
    uint32_t worker_count,
    uint64_t extra_long_path_latency_ns) {
  std::vector<uint64_t> stripes;
  if (worker_count == 3 && total_bytes >= 3) {
    const uint64_t long_bytes = (total_bytes + 1) / 2;
    const uint64_t short_bytes = total_bytes - long_bytes;
    stripes = {
        long_bytes,
        (short_bytes + 1) / 2,
        short_bytes / 2,
    };
  } else {
    stripes = SplitNs3SprayBytes(total_bytes, worker_count);
  }
  if ((stripes.size() != 3 && stripes.size() != 4) ||
      extra_long_path_latency_ns == 0) {
    return stripes;
  }

  // Three workers map one-to-one to P2R's 200G/100G/100G NICs. Four-worker
  // compatibility mode reduces the hint modulo three, so workers 0/3 share
  // the 200G NIC. Shift bytes until the projected lane tails match.
  const uint64_t requested_shift =
      extra_long_path_latency_ns > UINT64_MAX / 25
          ? UINT64_MAX
          : (extra_long_path_latency_ns * 25 + 1) / 2;
  const uint64_t removable_zero = stripes[0] > 1 ? stripes[0] - 1 : 0;
  const uint64_t removable_last =
      stripes.size() == 4 && stripes[3] > 1 ? stripes[3] - 1 : 0;
  const uint64_t shift = std::min(
      requested_shift, removable_zero + removable_last);
  const uint64_t shift_zero =
      stripes.size() == 3
          ? shift
          : std::min((shift + 1) / 2, removable_zero);
  const uint64_t shift_last = shift - shift_zero;

  stripes[0] -= shift_zero;
  if (stripes.size() == 4) {
    stripes[3] -= shift_last;
  }
  stripes[1] += (shift + 1) / 2;
  stripes[2] += shift / 2;
  return stripes;
}

inline uint32_t ParseNs3DynamicChunkCount(const char* value) {
  const std::string normalized = NormalizeNs3RoutingValue(value);
  if (normalized.empty()) {
    return 8;
  }

  size_t consumed = 0;
  unsigned long parsed = 0;
  try {
    parsed = std::stoul(normalized, &consumed, 10);
  } catch (const std::exception&) {
    throw std::invalid_argument(
        "dynamic chunk count must be an integer from 1 to 256");
  }
  if (consumed != normalized.size() || parsed < 1 || parsed > 256) {
    throw std::invalid_argument(
        "dynamic chunk count must be an integer from 1 to 256");
  }
  return static_cast<uint32_t>(parsed);
}

inline uint32_t ParseNs3MultiQpCount(const char* value) {
  const std::string normalized = NormalizeNs3RoutingValue(value);
  if (normalized.empty()) {
    return 4;
  }

  size_t consumed = 0;
  unsigned long parsed = 0;
  try {
    parsed = std::stoul(normalized, &consumed, 10);
  } catch (const std::exception&) {
    throw std::invalid_argument(
        "multi-QP count must be an integer from 1 to 16");
  }
  if (consumed != normalized.size() || parsed < 1 || parsed > 16) {
    throw std::invalid_argument(
        "multi-QP count must be an integer from 1 to 16");
  }
  return static_cast<uint32_t>(parsed);
}

}  // namespace AstraSim

#endif  // ASTRA_SIM_NS3_ROUTING_POLICY_H
