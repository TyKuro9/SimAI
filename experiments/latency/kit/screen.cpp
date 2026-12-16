// Separate bandwidth/propagation screening backend; not a packet simulator.
// Replicas in a stage advance as one cohort. Each burst uses an independent
// directed-link budget; reservations are released in event-time order.
#include <algorithm>
#include <array>
#include <cstdint>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <queue>
#include <stdexcept>
#include <tuple>
#include <vector>
#ifdef AIDC_REPLAY_HASH
#include <string>
extern "C" unsigned char* SHA256(const unsigned char*,size_t,unsigned char*);
#endif
using namespace std;
using U = uint64_t;
#ifdef AIDC_REPLAY_HASH
// Match the packet driver's stable message IDs, including the DP pass and
// the forward/backward microbatch position. The original screen keeps SplitMix.
U draw(const string& text) {
    unsigned char digest[32];
    SHA256(reinterpret_cast<const unsigned char*>(text.data()),text.size(),digest);
    U x=0;
    for(int i=0;i<8;i++)x=x*256+digest[i];
    return x;
}
#endif
void require(bool ok) { if(!ok) throw runtime_error("invalid screening input or schedule"); }
U hash64(U v) {
    v+=0x9e3779b97f4a7c15ULL;
    v=(v^(v>>30))*0xbf58476d1ce4e5b9ULL;
    v=(v^(v>>27))*0x94d049bb133111ebULL;
    return v^(v>>31);
}
// At each join, keep the time decomposition of just the last predecessor.
// Ties prefer local readiness, then the first encountered physical edge.
enum Component { COMPUTE,TP,PP,EP,DP,UPDATE,EXPERT_DP,NUM_COMPONENTS };
using Chain=array<double,NUM_COMPONENTS>;
struct Edge { int gbps; double free=0; U pending=0; Chain cause{}; };
struct Path { int hops=0; int e[4]; };
using Lane=vector<Path>;
struct Fabric {
    int size, width; U seed;
    vector<Edge> links;
    vector<vector<Lane>> routes;
    vector<int> busy;
    U bytes=0;
    int hops=0;
#ifdef AIDC_REPLAY_HASH
    string label;
    array<U,5> hopBytes{};
    void operation(const string& kind,int iter,int stage,int pos,int sub=-1) {
        label=kind+":"+to_string(iter)+":"+to_string(stage)+":"+to_string(pos);
        if(sub>=0)label+=":"+to_string(sub);
    }
#endif
    Fabric(const char* filename,int s,int q,U salt):size(s),width(q),seed(salt),routes(s*s) {
        ifstream f(filename);
        int n,m;
        require(bool(f>>n>>m));
        vector<int> id(n*n,-1);
        for (int i=0;i<m;i++) {
            int a,b,c;
            require(bool(f>>a>>b>>c));
            id[a*n+b]=links.size(); links.push_back({c});
            id[b*n+a]=links.size(); links.push_back({c});
        }
        int a,b,count;
        while (f>>a>>b>>count) {
            auto& lanes=routes[a*size+b];
            for (int j=0;j<count;j++) {
                int k; f>>k;
                lanes.emplace_back(k);
                for (auto& path:lanes.back()) {
                    int length,u=a;
                    f>>length;
                    require(length>0 && length<=3);
                    for (int h=0;h<=length;h++) {
                        int v=b;
                        if(h<length)f>>v;
                        int link=id[u*n+v];
                        require(link>=0);
                        path.e[path.hops++]=link;
                        u=v;
                    }
                }
            }
        }
    }
    void send(int a,int b,U num,U tag) {
        require(a/8!=b/8 && a%8==b%8 && num>0);
        auto& lanes=routes[a*size+b];
        require(!lanes.empty());
#ifdef AIDC_REPLAY_HASH
        (void)tag;
        const string id=label+":"+to_string(a)+":"+to_string(b);
        const U half=lanes.size()==1?0:draw(to_string(seed)+"|lane|"+id)%2;
#else
        const U key=hash64(hash64(seed) ^ tag ^ (U(a)<<12) ^ U(b));
        const U half=key&1;
#endif
        for (int j=0;j<width;j++) {
            U v=num/width+(U(j)<num%width);
            if(!v)continue;
            const auto& lane=lanes.size()==1 ? lanes[0] : lanes[(half+j)&1];
#ifdef AIDC_REPLAY_HASH
            const auto& route=lane.size()==1 ? lane[0] : lane[draw(to_string(seed)+"|ecmp|"+id+"|"+to_string(j))%lane.size()];
            hopBytes.at(route.hops)+=v;
#else
            const auto& route=lane.size()==1 ? lane[0] : lane[hash64(key+j+1)%lane.size()];
#endif
            hops=max(hops,route.hops);
            for(int h=0;h<route.hops;h++) {
                int id=route.e[h];
                if(!links[id].pending)busy.push_back(id);
                links[id].pending+=v;
            }
        }
        bytes+=num;
    }
    double reserve(double t,Chain& cause,Component op) {
        double end=t;
        Chain winner=cause;
        for(int idx:busy) {
            auto& e=links[idx];
            if(t>=e.free)e.cause=cause;
            const double tx=8.*e.pending/e.gbps;
            e.cause[op]+=tx;
            e.free=max(t,e.free)+tx;
            if(e.free>end) {
                end=e.free;
                winner=e.cause;
            }
            e.pending=0;
        }
        busy.clear();
        end+=hops*1000;
        winner[op]+=hops*1000;
        cause=winner;
        hops=0;
        return end-t;
    }
};
struct Segment { double compute,tp; U tp_bytes; };
struct Action { int mb,back; vector<Segment> parts; };
struct Stage {
    int k=0,part=0;
    double end=0,compute=0,tp=0,ep=0,dp=0,wait=0,update=0;
    bool active=false;
    Chain cause{};
};
enum Kind { BEGIN, AFTER_LOCAL, INBOUND, DP_ROUND };
struct Event {
    double at;
    Kind type;
    int stage, key=0, pass=0;
    Chain cause{};
    bool operator<(const Event& v) const {
        return tie(at,stage,type,key,pass)>tie(v.at,v.stage,v.type,v.key,v.pass);
    }
};
int main(int argc,char**argv) {
    require(argc==7);
    ifstream file(argv[1]);
    int S,D,P,E,GA,L,warm,steps,factor;
    U pp,grad,expert,update;
    require(bool(file>>S>>D>>P>>E>>GA>>L>>pp>>grad>>expert>>update>>warm>>steps>>factor));
    require(factor>0 && 1024%factor==0 && grad%2==0 && expert%2==0);
    Fabric net(argv[2],S,stoi(argv[4]),stoull(argv[5]));
    vector<vector<Action>> orders(P,vector<Action>(2*GA));
    for(auto& row:orders)for(auto& a:row) {
        int k;
        require(bool(file>>a.mb>>a.back>>k));
        a.parts.resize(k);
        for(auto& x:a.parts) {
            require(bool(file>>x.compute>>x.tp>>x.tp_bytes));
#ifdef AIDC_REPLAY_HASH
            x.tp=double(U(x.tp+.5));
#endif
        }
    }
    vector<uint16_t> tokens;
    if(E>1) {
        ifstream source(argv[3],ios::binary);
        tokens.resize((warm+steps)*P*GA*L*D*E);
        require(bool(source.read(reinterpret_cast<char*>(tokens.data()),tokens.size()*2)));
    }
    ofstream out(argv[6]);
    out<<"step,elapsed_ms,last_stage,compute_ms,tp_ms,ep_ms,dp_ms,upstream_wait_ms,update_proxy_ms,pp_bytes,dp_bytes,ep_bytes,tp_logical_bytes,"
         "critical_compute_ms,critical_tp_ms,critical_pp_ms,critical_ep_ms,critical_dp_ms,critical_update_ms";
#ifdef AIDC_REPLAY_HASH
    out<<",hop2,hop3,hop4,critical_expert_dp_ms";
#endif
    out<<'\n';
    out<<fixed<<setprecision(9);
    for(int iteration=0;iteration<warm+steps;iteration++) {
        // The preceding iteration completed every stage, including the DP
        // tail. Rebase each drained link on the new iteration's local clock.
        for(auto& edge:net.links) {
            require(edge.pending==0);
            edge.free=0;
        }
        vector<Stage> state(P);
        vector<vector<bool>> arrived(P,vector<bool>(2*GA,false));
        priority_queue<Event> todo;
        U totals[4]={};
        auto gpu=[&](int p,int d,int t){return (d*P+p)*8+t;};
        auto ready=[&](int p,double t,const Event* incoming){
            auto& st=state[p];
            if(st.active || st.k==2*GA)return;
            auto& action=orders[p][st.k];
            if((action.back?p==P-1:p==0) || arrived[p][action.mb+GA*action.back]) {
                if(t>st.end) {
                    require(incoming && incoming->key==action.mb+GA*action.back);
                    st.cause=incoming->cause;
                }
                st.wait+=t-st.end;
                st.active=true;
                todo.push({t,BEGIN,p});
            }
        };
        ready(0,0,nullptr);
        while(!todo.empty()) {
            auto ev=todo.top();todo.pop();
            const double t=ev.at;
            const int j=ev.stage;
            auto& st=state[j];
            const U epoch=(U(iteration)<<56)|(U(j)<<48)|(U(st.k)<<36);
            if(ev.type==INBOUND) {
                require(!arrived[j][ev.key]);
                arrived[j][ev.key]=true;
                ready(j,t,&ev);
                continue;
            }
            if(ev.type==DP_ROUND) {
                // Separate shared and expert gradients. The expert ring
                // connects ranks holding the same experts, stride E.
                const int stride=ev.pass?E:1;
                const int group=D/stride;
                const int k=ev.key;
                const U elements=(ev.pass?expert:grad)/2;
                if(k==2*(group-1)) {
                    if(!ev.pass && expert) todo.push({t,DP_ROUND,j,0,1});
                    else { st.update=update; st.end=t+update; st.cause[UPDATE]+=update; }
                    continue;
                }
                // D=256 has 510 rounds. Do not alias k and k+256 in the op ID.
                const U tag=epoch|(U(1+ev.pass)<<32)|(U(k%256)<<24)|(U(k/256)<<34);
#ifdef AIDC_REPLAY_HASH
                net.operation("DP",iteration,j,ev.pass,k);
#endif
                U before=net.bytes;
                for(int d=0;d<D;d++) {
                    int block=(d/stride-k+2*group)%group;
                    U amount=2*(elements/group+(U(block)<elements%group));
                    for(int lane=0;lane<8;lane++)
                        net.send(gpu(j,d,lane),gpu(j,(d+stride)%D,lane),amount,tag);
                }
                totals[1]+=net.bytes-before;
                double delay=net.reserve(t,st.cause,ev.pass ? EXPERT_DP : DP);
                st.dp+=delay;
                todo.push({t+delay,DP_ROUND,j,k+1,ev.pass});
                continue;
            }
            auto& act=orders.at(j).at(st.k);
            if(ev.type==BEGIN) {
                auto seg=act.parts.at(st.part);
                st.compute+=seg.compute; st.tp+=seg.tp;
                st.cause[COMPUTE]+=seg.compute;
                st.cause[TP]+=seg.tp;
                totals[3]+=seg.tp_bytes*8*D;
                todo.push({t+seg.compute+seg.tp,AFTER_LOCAL,j});
                continue;
            }
            if(st.part+1<int(act.parts.size())) {
                const int layer=act.back ? L-1-st.part/2 : st.part/2;
                const auto* data=tokens.data()+(((iteration*P+j)*GA+act.mb)*L+layer)*D*E;
                const U tag=epoch|(U(3)<<32)|(U(st.part)<<24);
#ifdef AIDC_REPLAY_HASH
                net.operation("EP",iteration,j,act.mb+GA*act.back,st.part);
#endif
                U before=net.bytes;
                for(int d=0;d<D;d++) {
                    int cnt=0;
                    for(int e=0;e<E;e++) {
                        int dest=d/E*E+e;
                        int num=data[d*E+e];
                        cnt+=num;
                        if(d==dest || num==0) continue;
                        int from=d,to=dest;
                        if(st.part%2)swap(from,to);
                        // BF16 / TP8 gives 1024 bytes per expert assignment.
                        for(int lane=0;lane<8;lane++)
                            net.send(gpu(j,from,lane),gpu(j,to,lane),num*(1024/factor),tag);
                    }
                    require(cnt==4096);
                }
                totals[2]+=net.bytes-before;
                double delay=net.reserve(t,st.cause,EP);
                st.ep+=delay;
                st.part++;
                todo.push({t+delay,BEGIN,j});
                continue;
            }
            const int peer=j+(act.back?-1:1);
            if(peer>=0 && peer<P) {
#ifdef AIDC_REPLAY_HASH
                net.operation("PP",iteration,j,act.mb+GA*act.back);
#endif
                U before=net.bytes;
                for(int d=0;d<D;d++)for(int lane=0;lane<8;lane++)
                    net.send(gpu(j,d,lane),gpu(peer,d,lane),pp,epoch);
                totals[0]+=net.bytes-before;
                Chain remote=st.cause;
                const double delay=net.reserve(t,remote,PP);
                todo.push({t+delay,INBOUND,peer,act.mb+GA*act.back,0,remote});
            }
            st.end=t;st.k++;st.part=0;st.active=false;
            if(st.k==2*GA)todo.push({t,DP_ROUND,j});
            else ready(j,t,nullptr);
        }
        int last=0;
        for(int j=0;j<P;j++) {
            auto& st=state[j];
            require(st.k==2*GA && st.update>0);
            require(abs(st.end-st.compute-st.tp-st.ep-st.dp-st.wait-st.update)<1.);
            double path=0;
            for(double v:st.cause)path+=v;
            require(abs(st.end-path)<1.);
            if(st.end>state[last].end)last=j;
        }
        require(totals[0]==2*(P-1)*GA*8*D*pp);
        require(totals[1]==U(2)*8*P*((D-1)*grad+(D/E-1)*expert*E));
        auto& st=state[last];
        out<<iteration<<','<<st.end/1e6<<','<<last<<','<<st.compute/1e6<<','<<st.tp/1e6<<','
           <<st.ep/1e6<<','<<st.dp/1e6<<','<<st.wait/1e6<<','<<st.update/1e6;
        for(auto v:totals)out<<','<<v;
        // Preserve the total DP column for historical comparisons.
        for(int op=0;op<=UPDATE;op++)
            out<<','<<(st.cause[op]+(op==DP?st.cause[EXPERT_DP]:0))/1e6;
#ifdef AIDC_REPLAY_HASH
        require(net.hopBytes[2]+net.hopBytes[3]+net.hopBytes[4]==totals[0]+totals[1]+totals[2]);
        for(int k=2;k<=4;k++)out<<','<<net.hopBytes[k];
        out<<','<<st.cause[EXPERT_DP]/1e6;
        net.hopBytes.fill(0);
#endif
        out<<'\n';
    }
}
