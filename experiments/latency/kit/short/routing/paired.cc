// Same native Adaptive Spray library and replay as native.cc. The paths passed
// into this observer enumerate legal physical exits, not forwarding decisions.
#define AS_AIDC_STUDY
#include "study-watch.h"
#include "diffr.h"
#include <fstream>
#include <map>
#include <string>

namespace study {
struct Totals {
    unsigned qps=0;
    U packets=0, bytes[5]{}, tx[2]{}, rx[2]{};
};
std::map<std::string,Totals> totals;
std::ofstream rounds;

template<class Lanes>
void account(U key,const Lanes& lanes,unsigned bytes,const std::string& kind,
        U* hops,std::ofstream& sample,unsigned a,unsigned b,unsigned sport) {
    if(ns3::diffr::Enabled())throw std::runtime_error("not adaptive");
    const auto& obs=live().at(key);
    const unsigned pkts=(bytes+8999)/9000;
    const unsigned length=obs.count+1;
    if(length<2 || length>4)throw std::runtime_error("unexpected hop count");
    int path=-1,src=-1,dst=-1;
    for(unsigned l=0;l<lanes.size();++l) {
        const auto& lane=lanes[l];
        for(unsigned k=0;k<lane.size();++k) {
            const auto& route=lane[k];
            if(length!=route.hops)continue;
            bool match=true;
            for(unsigned i=0;i<obs.count;i++)
                match &= obs.node[i]==route.node[i+1] && obs.port[i]==route.port[i+1] && obs.hits[i]==pkts;
            if(match) {
                if(path>=0)throw std::runtime_error("ambiguous physical route");
                src=l;
                path=k;
            }
        }
        // For dual NICs the first option in each lane uses the corresponding
        // destination port. The native policy can also select a cross pairing.
        const auto& aligned=lane.front();
        if(obs.node[obs.count-1]==aligned.node[aligned.hops-1])dst=l;
    }
    if(path<0 || dst<0)throw std::runtime_error("adaptive switch egress mismatch");
    auto& t=totals[kind];
    if(++t.qps<=128 || t.qps%4096==0)
        sample<<kind<<','<<a<<','<<b<<','<<sport<<','<<bytes<<','<<path<<','
              <<(length==2?bytes:0)<<','<<(length==4?bytes:0)<<",0\n";
    t.packets+=pkts;
    t.bytes[length]+=bytes;
    t.tx[src]+=bytes;
    t.rx[dst]+=bytes;
    hops[length]+=bytes;
    live().erase(key);
}
void finish() {
    if(!live().empty())throw std::runtime_error("incomplete QPs");
    std::ofstream out("actual.csv");
    out<<"kind,qps,packets,hop2,hop3,hop4,hop6,tx0,tx1,rx0,rx1\n";
    for(const auto& [name,t]:totals)
        out<<name<<','<<t.qps<<','<<t.packets<<','<<t.bytes[2]<<','<<t.bytes[3]<<','<<t.bytes[4]
           <<",0,"<<t.tx[0]<<','<<t.tx[1]<<','<<t.rx[0]<<','<<t.rx[1]<<'\n';
}
}
#include "../../packet/replay.cc"
