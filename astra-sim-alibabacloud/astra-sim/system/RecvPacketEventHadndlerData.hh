/******************************************************************************
This source code is licensed under the MIT license found in the
LICENSE file in the root directory of this source tree.
*******************************************************************************/

#ifndef __RECVPACKETEVENTHADNDLERDATA_HH__
#define __RECVPACKETEVENTHADNDLERDATA_HH__

#include <assert.h>
#include <math.h>
#include <algorithm>
#include <chrono>
#include <cstdint>
#include <ctime>
#include <fstream>
#include <list>
#include <map>
#include <sstream>
#include <tuple>
#include <vector>
#include "BaseStream.hh"
#include "BasicEventHandlerData.hh"

namespace AstraSim {
class RecvPacketEventHadndlerData : public BasicEventHandlerData,
                                    public MetaData {
 public:
  BaseStream* owner;
  const void* phase_owner;
  uint64_t phase_generation;
  int vnet;
  int stream_num;
  bool message_end;
  Tick ready_time;
  // flow model
  int flow_id;
  int channel_id;
  int child_flow_id;
  AstraSim::ncclFlowTag flowTag;
  RecvPacketEventHadndlerData(
      BaseStream* owner,
      int nodeId,
      EventType event,
      int vnet,
      int stream_num);
  RecvPacketEventHadndlerData(BaseStream*owner,EventType _event,AstraSim::ncclFlowTag _flowTag);
  // Point-to-point workload traffic has no collective stream owner.
  RecvPacketEventHadndlerData(Sys* node, const AstraSim::ncclFlowTag& tag);
};
} // namespace AstraSim
#endif
