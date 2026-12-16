// Same seeded frontend and NIC stack for native DP and synthetic P2P demands.
#define main simai_main
#include "seeded_network.cc"
#undef main
#include "diffr.h"

static unsigned expected, completed;
static std::ofstream arrivals;

static void finished(FILE*, Ptr<RdmaQueuePair> q) {
  arrivals << ip_to_node_id(q->sip) << ',' << ip_to_node_id(q->dip) << ','
           << q->sport << ',' << q->GetInitialSize() << ','
           << q->startTime.GetNanoSeconds() << ',' << Simulator::Now().GetNanoSeconds() << '\n';
  if (++completed == expected) Simulator::Stop(MicroSeconds(100));
}

static int run_micro(char** argv) {
#ifdef NS3_MTP
  MtpInterface::Enable(1);
#endif
  if (!ReadConf(argv[2], argv[3])) return 2;
  SetConfig();
  SetupWithProbeSalt(finished, [](FILE*, Ptr<RdmaQueuePair>) {});
  arrivals.open("fct.csv");
  arrivals << "src,dst,port,bytes,start_ns,end_ns\n";
  std::ifstream demand(argv[4]);
  uint32_t a,b;
  uint64_t bytes, at;
  while (demand >> a >> b >> bytes >> at) {
    if (!pairBw[a][b] || a==b || bytes%4) throw std::runtime_error("invalid demand");
    for (unsigned stripe=0; stripe<4; ++stripe) {
      RdmaClientHelper client(3,serverAddress.at(a),serverAddress.at(b),10000+expected,100,
        bytes/4,pairBdp[n.Get(a)][n.Get(b)],pairRtt[a][b],nullptr,nullptr,0,a,b);
      client.SetAttribute("SourceNicOrdinalHint",UintegerValue(stripe));
      client.SetAttribute("SourcePathParallelism",UintegerValue(4));
      client.Install(n.Get(a)).Start(NanoSeconds(at));
      ++expected;
    }
  }
  Simulator::Stop(MilliSeconds(50));
  Simulator::Run();
  SwitchNode::PrintFlowletRoutingSummary();
  Simulator::Destroy();
  return completed && completed==expected ? 0 : 3;
}

int main(int argc, char** argv) {
  int rc = argc==5 && std::string(argv[1])=="micro" ? run_micro(argv) : simai_main(argc,argv);
  ns3::diffr::Finish();
  return rc;
}
