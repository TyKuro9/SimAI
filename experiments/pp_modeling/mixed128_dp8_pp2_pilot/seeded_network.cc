// Diagnostic frontend only: all libraries and native network logic are shared.
#include "astra-sim/system/Sys.hh"
#include "astra-sim/system/Common.hh"
#include "ns3/internet-module.h"
#include "common.h"
#include <charconv>
#include <cstring>
#include <stdexcept>

static void SetupWithProbeSalt(void (*finish)(FILE*, ns3::Ptr<ns3::RdmaQueuePair>),
                               void (*sent)(FILE*, ns3::Ptr<ns3::RdmaQueuePair>)) {
  SetupNetwork(finish, sent);
  const char* text = std::getenv("AS_PP_PROBE_SWITCH_SALT");
  if (!text) return;
  uint32_t salt = 0;
  const char* end = text + std::strlen(text);
  auto parsed = std::from_chars(text, end, salt);
  if (parsed.ec != std::errc() || parsed.ptr != end)
    throw std::invalid_argument("expected uint32 switch salt");
  unsigned switches = 0;
  for (uint32_t i = 0; i < n.GetN(); ++i) {
    auto sw = ns3::DynamicCast<ns3::SwitchNode>(n.Get(i));
    if (sw && n.Get(i)->GetNodeType() == 1) {
      // The native constructor uses the switch node ID when no salt is applied.
      if (salt) sw->SetEcmpSeed(sw->GetId() ^ salt);
      ++switches;
    }
  }
  std::fprintf(stderr, "[PP seed probe] salt=%u scaleout=%u\n", salt, switches);
}

#define SetupNetwork SetupWithProbeSalt
#include "AstraSimNetwork.cc"
#undef SetupNetwork
