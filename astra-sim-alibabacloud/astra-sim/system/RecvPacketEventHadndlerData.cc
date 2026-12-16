/******************************************************************************
This source code is licensed under the MIT license found in the
LICENSE file in the root directory of this source tree.
*******************************************************************************/

#include "RecvPacketEventHadndlerData.hh"
namespace AstraSim {
RecvPacketEventHadndlerData::RecvPacketEventHadndlerData(
    Sys* node, const AstraSim::ncclFlowTag& tag)
    : BasicEventHandlerData(node, EventType::General),
      owner(nullptr), phase_owner(nullptr), phase_generation(0),
      vnet(0), stream_num(-1), message_end(true), ready_time(Sys::boostedTick()),
      flow_id(-1), channel_id(tag.channel_id), child_flow_id(-1), flowTag(tag) {}

RecvPacketEventHadndlerData::RecvPacketEventHadndlerData(
    BaseStream* owner,
    int nodeId,
    EventType event,
    int vnet,
    int stream_num)
    : BasicEventHandlerData(owner->owner, event) {
  this->owner = owner;
  this->phase_owner = owner->my_current_phase.algorithm;
  this->phase_generation =
      owner->phase_generation.load(std::memory_order_acquire);
  this->vnet = vnet;
  this->stream_num = stream_num;
  this->message_end = true;
  ready_time = Sys::boostedTick();
  flow_id = -2;
  child_flow_id = -1;
}
RecvPacketEventHadndlerData::RecvPacketEventHadndlerData(
    BaseStream* owner,
    EventType event,
    AstraSim::ncclFlowTag _flowTag)
    : BasicEventHandlerData(owner->owner, event) {
  this->owner = owner;
  this->phase_owner = owner->my_current_phase.algorithm;
  this->phase_generation =
      owner->phase_generation.load(std::memory_order_acquire);
  this->flowTag = _flowTag;
}

} // namespace AstraSim
