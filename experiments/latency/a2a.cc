// Replay a complete A2A traffic matrix on the same ns-3 devices as the DP run.
#define main simai_main
#include "seeded_network.cc"
#undef main

namespace {
struct Demand {
  unsigned src, dst, bytes;
};
struct Leg {
  unsigned id;
  bool local;
};
std::vector<Demand> demands;
std::map<std::tuple<unsigned,unsigned,unsigned>,Leg> active;
std::map<std::pair<unsigned,unsigned>,unsigned> nextPort;
std::ofstream trace;
unsigned width, pending;
bool pxn;

void startLeg(unsigned id, bool local) {
  auto d = demands.at(id);
  const unsigned proxy = (d.src/8)*8 + d.dst%8;
  const unsigned a = (pxn && !local) ? proxy : d.src;
  const unsigned b = local ? proxy : d.dst;
  if (!pairBw[a][b] || a==b) throw std::runtime_error("missing route");
  const unsigned count = local ? 1 : width;
  for (unsigned k=0;k<count;k++) {
    unsigned bytes=d.bytes/count + (k<d.bytes%count);
    unsigned port=10000+nextPort[{a,b}]++;
    if (port>=65536 || !active.emplace(std::make_tuple(a,b,port),Leg{id,local}).second)
      throw std::runtime_error("invalid QP identity");
    RdmaClientHelper client(3, serverAddress.at(a),serverAddress.at(b),port,100,
        bytes,pairBdp[n.Get(a)][n.Get(b)],pairRtt[a][b],nullptr,nullptr,0,a,b);
    client.Install(n.Get(a)).Start(NanoSeconds(0));
    ++pending;
  }
}

void arrived(FILE*,Ptr<RdmaQueuePair> qp) {
  const unsigned a=ip_to_node_id(qp->sip),b=ip_to_node_id(qp->dip);
  auto it=active.find(std::make_tuple(a,b,qp->sport));
  if (it==active.end()) throw std::runtime_error("unmatched QP");
  const Leg leg=it->second;
  active.erase(it);
  trace<<leg.id<<','<<leg.local<<','<<a<<','<<b<<','<<qp->sport<<','<<qp->GetInitialSize()
       <<','<<qp->startTime.GetNanoSeconds()<<','<<Simulator::Now().GetNanoSeconds()<<'\n';
  // The proxy cannot start the network step until the entire NV leg arrives.
  if (leg.local) startLeg(leg.id,false);
  if (--pending==0) Simulator::Stop(MicroSeconds(100));
}
}

int main(int argc,char** argv) {
  if (argc!=6) return 1;
#ifdef NS3_MTP
  MtpInterface::Enable(1);
#endif
  if (!ReadConf(argv[1],argv[2])) return 2;
  SetConfig();
  SetupWithProbeSalt(arrived,[](FILE*,Ptr<RdmaQueuePair>){});
  width=std::stoul(argv[4]);
  pxn=std::stoi(argv[5])!=0;
  std::ifstream input(argv[3]);
  Demand d{};
  while(input>>d.src>>d.dst>>d.bytes) {
    if (d.src/8==d.dst/8 || (pxn && d.src%8==d.dst%8) || width<1 || width>d.bytes) return 3;
    demands.push_back(d);
  }
  if (!input.eof() || demands.empty()) return 4;
  trace.open("arrivals.csv");
  trace<<"id,local,src,dst,port,bytes,start,finish\n";
  for (unsigned i=0;i<demands.size();++i)
    Simulator::Schedule(NanoSeconds(1000),&startLeg,i,pxn);
  Simulator::Stop(Seconds(1));
  Simulator::Run();
  trace.close();
  SwitchNode::DumpRouteChoiceStats("route_choices.csv");
  SwitchNode::PrintFlowletRoutingSummary();
  Simulator::Destroy();
  return pending==0 && active.empty() ? 0 : 5;
}
