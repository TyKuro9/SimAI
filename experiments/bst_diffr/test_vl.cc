// Exercise real pause eligibility and MMU accounting, not just route tags.
#include "ns3/switch-mmu.h"
#include "ns3/broadcom-egress-queue.h"
#include "ns3/simulator.h"
#include <stdexcept>
using namespace ns3;

void require(bool ok) {
  if (!ok) throw std::runtime_error("VL resource test failed");
}

int main() {
  setenv("AS_DIFFR_MODE","min_packet",1);
  for (unsigned lane : {3U,4U}) {
    auto q=CreateObject<BEgressQueue>();
    auto mmu=CreateObject<SwitchMmu>();
    mmu->node_id=0;
    mmu->ConfigHdrm(1,150000);
    mmu->pfc_a_shift[1]=3;
    mmu->ConfigNPort(1);
    mmu->ConfigBufferSize(128*1024*1024);
    require(mmu->total_hdrm==150000 && mmu->total_rsrv==0);
    unsigned other=7-lane, bytes=9052, count=0;
    while (!mmu->CheckShouldPause(1,lane)) {
      require(mmu->CheckIngressAdmission(1,lane,bytes));
      mmu->UpdateIngressAdmission(1,lane,bytes);
      ++count;
    }
    mmu->SetPause(1,lane);
    require(!mmu->CheckShouldPause(1,other));
    bool paused[8]={};
    paused[lane]=true;
    q->Enqueue(Create<Packet>(bytes),lane);
    q->Enqueue(Create<Packet>(bytes),other);
    require(q->DequeueRR(paused) && q->GetLastQueue()==other);
    require(!q->DequeueRR(paused));
    for(unsigned i=0;i<count;i++) mmu->RemoveFromIngressAdmission(1,lane,bytes);
    require(mmu->CheckShouldResume(1,lane));
    mmu->SetResume(1,lane);
    paused[lane]=false;
    require(q->DequeueRR(paused) && q->GetLastQueue()==lane);
    require(mmu->shared_used_bytes==0 && !mmu->hdrm_bytes[1][lane]);
    std::cout<<"PG "<<lane<<" XOFF at "<<count*bytes
             <<" ingress bytes, sibling PG "<<other<<" served; XON & drain OK\n";
  }
  Simulator::Destroy();
}
