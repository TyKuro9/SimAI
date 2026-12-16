// Use the same 1F1B scheduler as the ECMP job. No route is installed by
// the replay: native ns-3 binds a QP (A4) or the ingress Leaf picks per packet.
#define AS_AIDC_STUDY
#include "study-watch.h"
#include "diffr.h"
#include <fstream>
#include <map>
#include <string>

namespace study {
struct Totals {
    unsigned qps=0;
    U packets=0,bytes[7]{};
};
std::map<std::string,Totals> totals;
std::ofstream rounds;

template<class Lanes>
void account(U key,const Lanes& lanes,unsigned bytes,const std::string& kind,
        U* hops,std::ofstream& sample,unsigned a,unsigned b,unsigned sport) {
    if(lanes.size()!=1)throw std::runtime_error("expected single NIC");
    auto& obs=live().at(key);
    auto& options=lanes[0];
    auto& bucket=totals[kind];
    unsigned pkts=(bytes+8999)/9000;
    int idx=-1;
    if(ns3::diffr::Enabled()) {
        if(obs.count || obs.packets!=pkts || obs.bytes[2]+obs.bytes[4]+obs.bytes[6]!=bytes ||
                ((options[0].hops==2)?obs.bytes[2]!=bytes:obs.bytes[2]!=0))
            throw std::runtime_error("DiffR per-QP delivery mismatch");
    } else {
        // All switch data egresses must match a single admissible path.
        for(unsigned k=0;k<options.size();k++) {
            const auto& route=options[k];
            if(obs.count+1!=route.hops)continue;
            bool match=true;
            for(unsigned i=0;i<obs.count;i++)
                match &= obs.node[i]==route.node[i+1] && obs.port[i]==route.port[i+1] && obs.hits[i]==pkts;
            if(match){idx=k;break;}
        }
        if(idx<0)throw std::runtime_error("adaptive switch egress mismatch");
        obs.bytes.at(obs.count+1)=bytes;
    }
    if(++bucket.qps<=128 || bucket.qps%4096==0)
        sample<<kind<<','<<a<<','<<b<<','<<sport<<','<<bytes<<','<<idx<<','
            <<obs.bytes[2]<<','<<obs.bytes[4]<<','<<obs.bytes[6]<<'\n';
    bucket.packets+=pkts;
    for(int i:{2,4,6}){
        hops[i]+=obs.bytes[i];
        bucket.bytes[i]+=obs.bytes[i];
    }
    live().erase(key);
}
void finish() {
    if(!live().empty())throw std::runtime_error("incomplete QPs");
    std::ofstream out("actual.csv");
    out<<"kind,qps,packets,hop2,hop4,hop6\n";
    for(const auto& [name,t]:totals)
        out<<name<<','<<t.qps<<','<<t.packets<<','<<t.bytes[2]<<','<<t.bytes[4]<<','<<t.bytes[6]<<'\n';
    ns3::diffr::Finish();
}
}
#include "../../packet/replay.cc"
