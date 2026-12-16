// 1F1B replay: external messages run on ns-3. Local compute and TP retain the
// schedule used for capacity screening. Only replicas in one stage synchronize.
#define main simai_main
#include "seeded_network.cc"
#undef main
#include "aidc-route.h"
#include <iomanip>
#include <memory>
#include <functional>
#include <cmath>
extern "C" unsigned char* SHA256(const unsigned char*,size_t,unsigned char*);

namespace replay {
using U=uint64_t;
using std::vector;
using std::string;
using std::to_string;
#define ensure(check) do { if(!(check)) throw std::runtime_error("replay: " #check); } while(0)
U now(){return Simulator::Now().GetNanoSeconds();}
int S,D,P,E,GA,L,warm,steps,scale,width,iter=0;
U pp,grad,expert,update,baseTime;
string seed;
enum Op {CPU,TP,PP,EP,DP,UPDATE,COUNT};
using Chain=std::array<U,COUNT>;
struct Local { U compute,tp; };
struct Action { int mb,back; vector<Local> parts; };
vector<vector<Action>> actions;
vector<uint16_t> tokens;
struct Stage {
    int k=0,part=0;
    bool busy=false;
    U end=0;
    Chain chain{};
    vector<U> received;
    vector<Chain> inbound;
};
vector<Stage> stages;
struct Burst {
    int pending=0;
    Op op;
    U start=now();
    std::function<void(U)> done;
    Burst(Op kind,std::function<void(U)> fn):op(kind),done(fn){}
};
using Job=std::shared_ptr<Burst>;
struct Ticket { Job job; unsigned bytes; const char* kind=nullptr; };
std::unordered_map<U,Ticket> tickets;
struct Pair {
    vector<vector<aidc::Route>> paths;
    unsigned count=0;
};
std::unordered_map<unsigned,Pair> pairs;
std::ofstream summary, sample, eventLog, progressLog;
U sent[COUNT],qps[COUNT],received[COUNT],hops[7],messages,nextProgress;
void logProgress(bool force) {
    if(scale!=1)return;
    const U total=received[PP]+received[DP]+received[EP];
    if(!force && total<nextProgress)return;
    nextProgress=total+(1ULL<<30);
    progressLog<<iter<<','<<now()<<','<<received[PP]<<','<<received[DP]<<','<<received[EP]
               <<','<<messages<<','<<tickets.size()<<std::endl;
}
U draw(const string& text) {
    unsigned char digest[32];
    SHA256(reinterpret_cast<const unsigned char*>(text.data()),text.size(),digest);
    U x=0;
    for(int j=0;j<8;j++) x=x*256+digest[j];
    return x;
}
void arrived(FILE*,Ptr<RdmaQueuePair> qp) {
    unsigned a=ip_to_node_id(qp->sip),b=ip_to_node_id(qp->dip);
    const U key=aidc::route_key(a,b,qp->sport);
    const auto ticket=tickets.at(key);
    auto job=ticket.job;
#ifdef AS_AIDC_STUDY
    ensure(ticket.bytes==qp->GetInitialSize() && job->pending>0);
    study::account(key,pairs.at(a*S+b).paths,ticket.bytes,ticket.kind,hops,sample,a,b,qp->sport);
#else
    auto& path=aidc::live().at(key);
    ensure(ticket.bytes==qp->GetInitialSize() && path.hits[0]>0 && job->pending>0);
    // Validate every data egress, not just a chosen candidate at injection.
    for(unsigned h=1;h<path.hops;h++)if(path.hits[h]!=(ticket.bytes+8999)/9000) {
        std::cerr<<"unexpected switch packet count "<<a<<" "<<b<<" "<<qp->sport<<" "
                 <<ticket.bytes<<" node "<<path.node[h]<<" hits "<<path.hits[h]<<std::endl;
        throw std::runtime_error("data forwarding");
    }
    hops[path.hops]+=ticket.bytes;
    aidc::live().erase(key);
#endif
    received[job->op]+=ticket.bytes;
    tickets.erase(key);
    logProgress(false);
    n.Get(b)->GetObject<RdmaDriver>()->m_rdma->DeleteRxQp(qp->sip.Get(),qp->m_pg,qp->sport);
    if(--job->pending==0)Simulator::ScheduleNow([job](){job->done(now()-job->start);});
}
void send(const Job& job,unsigned a,unsigned b,unsigned num,const string& tag,bool expertPass=false) {
    ensure(a!=b && a%8==b%8 && a/8!=b/8 && num>=unsigned(width));
    auto& pair=pairs.at(a*S+b);
#ifndef AS_AIDC_STUDY
    const auto id=tag+":"+to_string(a)+":"+to_string(b);
    const auto lane=pair.paths.size()==1?0:draw(seed+"|lane|"+id)%2;
#endif
    ++messages;
    sent[job->op]+=num;
    for(int j=0;j<width;j++) {
        unsigned port=10000+pair.count++;
        const unsigned bytes=num/width+(unsigned(j)<num%width);
        const auto key=aidc::route_key(a,b,port);
#ifdef AS_AIDC_STUDY
        ensure(study::live().try_emplace(key).second);
        const char* kind=job->op==PP?"PP":job->op==EP?"EP":expertPass?"EDP":"DP";
        ensure(tickets.emplace(key,Ticket{job,bytes,kind}).second);
#else
        const auto& options=pair.paths[(lane+j)%pair.paths.size()];
        const auto idx=options.size()==1?0:draw(seed+"|ecmp|"+id+"|"+to_string(j))%options.size();
        ensure(aidc::live().emplace(key,options[idx]).second);
        ensure(tickets.emplace(key,Ticket{job,bytes}).second);
#endif
        ++job->pending;
        ++qps[job->op];
#ifndef AS_AIDC_STUDY
        if(qps[job->op]<=32 || messages%8191==0)
            sample<<iter<<','<<id<<','<<j<<','<<a<<','<<b<<','<<port<<','<<bytes<<','<<(lane+j)%pair.paths.size()<<','<<idx<<'\n';
#endif
        const unsigned win=pairBdp[n.Get(a)][n.Get(b)];
        Ns3DirectQpLaunch request{a,b,0,bytes,3,serverAddress.at(a),serverAddress.at(b),
            uint16_t(port),100,win,pairRtt[a][b],std::numeric_limits<uint32_t>::max(),1,false};
        ns3_start_direct_qp(request);
    }
}
int gpu(int p,int d,int t){return (d*P+p)*8+t;}
void ready(int p);
void progress(int p);
void begin();
void finish();
int outstanding;
void dp(int p,int pass,int k) {
    auto& st=stages[p];
    const int stride=pass?E:1;
    const int group=D/stride;
    if(k==2*(group-1)) {
        if(!pass && expert) {dp(p,1,0);return;}
        st.chain[UPDATE]+=update;
        Simulator::Schedule(NanoSeconds(update),[p](){
            stages[p].end=now();
            if(--outstanding==0)finish();
        });
        return;
    }
    auto job=std::make_shared<Burst>(DP,[p,pass,k](U delta){
#ifdef AS_AIDC_STUDY
        study::rounds<<p<<','<<pass<<','<<k<<','<<now()-delta<<','<<now()<<std::endl;
#endif
        stages[p].chain[DP]+=delta;
        dp(p,pass,k+1);
    });
    const U count=(pass?expert:grad)/2;
    const string label="DP:"+to_string(iter)+":"+to_string(p)+":"+to_string(pass)+":"+to_string(k);
    for(int d=0;d<D;d++) {
        int block=(d/stride-k+2*group)%group;
        unsigned amount=2*(count/group+(U(block)<count%group));
        for(int t=0;t<8;t++)send(job,gpu(p,d,t),gpu(p,(d+stride)%D,t),amount,label,pass);
    }
}
void after(int p) {
    auto& st=stages[p];
    auto& a=actions[p][st.k];
    const int pos=a.mb+GA*a.back;
    const string tag=to_string(iter)+":"+to_string(p)+":"+to_string(pos);
    if(st.part+1<int(a.parts.size())) {
        const int layer=a.back?L-1-st.part/2:st.part/2;
        const auto* use=tokens.data()+(((iter*P+p)*GA+a.mb)*L+layer)*D*E;
        const string label="EP:"+tag+":"+to_string(st.part);
        auto job=std::make_shared<Burst>(EP,[p](U delta){
            stages[p].chain[EP]+=delta;
            stages[p].part++;
            progress(p);
        });
        for(int d=0;d<D;d++) {
            int sum=0;
            for(int e=0;e<E;e++) {
                int count=use[d*E+e],x=d,y=d/E*E+e;
                sum+=count;
                if(!count || x==y)continue;
                if(st.part%2)std::swap(x,y);
                for(int t=0;t<8;t++)send(job,gpu(p,x,t),gpu(p,y,t),count*(1024/scale),label);
            }
            ensure(sum==4096);
        }
        ensure(job->pending>0);
        return;
    }
    const int peer=p+(a.back?-1:1);
    if(peer>=0 && peer<P) {
        const auto chain=st.chain;
        auto job=std::make_shared<Burst>(PP,[peer,pos,chain](U delta){
            auto& dst=stages[peer];
            ensure(!dst.received.at(pos));
            dst.received[pos]=now();
            dst.inbound[pos]=chain;
            dst.inbound[pos][PP]+=delta;
            ready(peer);
        });
        for(int d=0;d<D;d++)for(int t=0;t<8;t++)
            send(job,gpu(p,d,t),gpu(peer,d,t),pp,"PP:"+tag);
    }
    st.end=now(); st.part=0; st.k++; st.busy=false;
    if(st.k==2*GA)dp(p,0,0);
    else ready(p);
}
void progress(int p) {
    auto& st=stages[p];
    auto seg=actions[p][st.k].parts[st.part];
    st.chain[CPU]+=seg.compute;
    st.chain[TP]+=seg.tp;
    Simulator::Schedule(NanoSeconds(seg.compute+seg.tp),&after,p);
}
void ready(int p) {
    auto& st=stages[p];
    if(st.busy || st.k==2*GA)return;
    auto& a=actions[p][st.k];
    const int pos=a.mb+GA*a.back;
    if((a.back?p!=P-1:p!=0) && !st.received.at(pos))return;
    U arrival=st.received[pos];
    ensure(now()==std::max(st.end,arrival));
    if(arrival>st.end)st.chain=st.inbound[pos];
    eventLog<<iter<<','<<p<<','<<st.k<<','<<a.mb<<','<<a.back<<','<<st.end<<','<<arrival<<','<<now()<<'\n';
    st.busy=true;
    progress(p);
}
void finish() {
    ensure(tickets.empty() && aidc::live().empty());
    logProgress(true);
    int last=0;
    for(int p=0;p<P;p++) {
        auto& st=stages[p];
        U total=0;
        for(U v:st.chain)total+=v;
        ensure(st.k==2*GA && total+baseTime==st.end);
        if(st.end>stages[last].end)last=p;
    }
    ensure(sent[PP]==2*(P-1)*GA*8*D*pp && sent[DP]==16*P*((D-1)*grad+(D/E-1)*expert*E));
    ensure(now()==stages[last].end);
    summary<<iter<<','<<baseTime<<','<<now()<<','<<last<<','<<messages;
    for(int op:{PP,DP,EP}) {
        ensure(received[op]==sent[op]);
        summary<<','<<sent[op]<<','<<qps[op];
    }
    for(int i=2;i<=4;i++)summary<<','<<hops[i];
#ifdef AS_AIDC_STUDY
    summary<<','<<hops[6];
    study::finish();
#endif
    for(U x:stages[last].chain)summary<<','<<x;
    summary<<std::endl;
    if(++iter<warm+steps)begin();
    else Simulator::Stop();
}
void begin() {
    baseTime=now();
    outstanding=P;
    messages=0;
    for(auto table:{sent,received,qps})std::fill_n(table,COUNT,0);
    std::fill_n(hops,7,0);
    stages.assign(P,Stage{});
    for(auto& st:stages) {
        st.received.resize(2*GA); st.inbound.resize(2*GA);
        st.end=baseTime;
    }
    ready(0);
}
void loadFiles(char** argv) {
    std::ifstream f(argv[3]);
    ensure(bool(f>>S>>D>>P>>E>>GA>>L>>pp>>grad>>expert>>update>>warm>>steps>>scale));
    const bool reduced=steps==5 && warm==2 && scale==1024;
    const bool shortRun=steps==1 && warm==0 && scale==1 && GA==8 && L==1;
#ifdef AS_AIDC_STUDY
    const bool smoke=std::getenv("AS_STUDY_SMOKE")!=nullptr;
    ensure(S==8*D*P && D%E==0 && steps==1 && warm==0 && GA==8 && L==1 &&
        (smoke ? scale==1024 : shortRun));
#else
    ensure(S==8*D*P && D%E==0 && (reduced || shortRun));
#endif
    actions.resize(P,vector<Action>(2*GA));
    for(auto& row:actions)for(auto& a:row) {
        int length;
        ensure(bool(f>>a.mb>>a.back>>length) && length==1+2*L*(E>1));
        for(int i=0;i<length;i++) {
            U c,v; double tp;
            ensure(bool(f>>c>>tp>>v));
            a.parts.push_back({c,U(std::llround(tp))});
        }
    }
    if(E>1) {
        std::ifstream ids(argv[4],std::ios::binary);
        tokens.resize((warm+steps)*P*GA*L*D*E);
        ensure(bool(ids.read(reinterpret_cast<char*>(tokens.data()),tokens.size()*2)));
    }
    std::ifstream g(argv[5]);
    int a,b,count;
    while(g>>a>>b>>count) {
        auto& pair=pairs[a*S+b];
        ensure(pair.paths.empty() && (count==1 || count==2));
        pair.paths.resize(count);
        for(auto& paths:pair.paths) {
            int npaths;
            ensure(bool(g>>npaths) && npaths>0);
            paths.resize(npaths);
            for(auto& path:paths) {
                ensure(bool(g>>path.hops) && path.hops>=2 && path.hops<=4);
                for(unsigned h=0;h<path.hops;h++)
                    ensure(bool(g>>path.node[h]>>path.port[h]) && path.port[h]>0);
            }
        }
    }
    ensure(g.eof() && !pairs.empty());
    width=std::stoi(argv[6]); seed=argv[7];
#ifdef AS_AIDC_STUDY
    ensure(width==4 && (diffr::Enabled()?SwitchNode::SwitchPacketDlbRoutingEnabled():
        (SwitchNode::AdaptiveZcubeRoutingEnabled() && !SwitchNode::PacketDlbRoutingEnabled())));
#endif
    ensure(width==1 || width==4);
}
int run(char** argv) {
    loadFiles(argv);
    // One thread in MTP still partitions the timeline. Our stage barriers span
    // many receivers, so callbacks must execute in one global timestamp order.
    GlobalValue::Bind("SimulatorImplementationType",StringValue("ns3::DefaultSimulatorImpl"));
    if(!ReadConf(argv[1],argv[2]))return 2;
    SetConfig();
    SetupWithProbeSalt(arrived,[](FILE*,Ptr<RdmaQueuePair>){});
    if(scale==1) {
        progressLog.open("progress.csv");
        progressLog<<"step,tick_ns,pp_ack_bytes,dp_ack_bytes,ep_ack_bytes,messages,active_qps"<<std::endl;
    }
    summary.open("steps.csv");
    summary<<"step,start_ns,end_ns,last_stage,messages,pp_bytes,pp_qps,dp_bytes,dp_qps,ep_bytes,ep_qps,hop2,hop3,hop4,";
#ifdef AS_AIDC_STUDY
    summary<<"hop6,";
    study::rounds.open("rounds.csv");
    study::rounds<<"stage,expert,round,start_ns,end_ns\n";
#endif
    summary<<"compute_ns,tp_ns,pp_ns,ep_ns,dp_ns,update_ns\n";
    eventLog.open("actions.csv");
    eventLog<<"step,stage,index,mb,back,local,arrival,start\n";
    sample.open("draws.csv");
#ifdef AS_AIDC_STUDY
    sample<<"kind,a,b,port,bytes,adaptive_path,hop2,hop4,hop6\n";
#else
    sample<<"step,id,qp,a,b,port,bytes,lane,idx\n";
#endif
    Simulator::Schedule(NanoSeconds(1000),&begin);
    Simulator::Stop(Seconds(300));
    Simulator::Run();
    Simulator::Destroy();
    return iter==warm+steps?0:3;
}
}
int main(int argc,char** argv) {return argc==8?replay::run(argv):1;}
