"""Independent checks on the reduced Dense training packet panel."""
from run import *
from statistics import mean
from source.paths import draw
from validate_pp_trace import action_order
import math

def dense_schedule(s):
    path=SC/f"{s}_Dense.schedule"
    lines=iter(path.read_text().splitlines())
    size,D,P,E,GA,L,pp,grad,expert,update,warm,steps,divisor=map(int,next(lines).split())
    check((size,P,E,GA,L,pp,expert,warm,steps,divisor)==(s,8,1,96,6,24576,0,2,5,1024),"dense template")
    check(8*D*P==s and grad%2==0 and update>0,"dense mesh")
    order={}
    for p in range(P):
        for index,(direction,mb) in enumerate(action_order(p,P,GA,"1f1b")):
            m,b,k=map(int,next(lines).split())
            check((m,b,k)==(mb,int(direction=="backward"),1),"1f1b order")
            c,t,v=next(lines).split()
            order[p,index]=(m,b,int(c),math.floor(float(t)+0.5))
    check(next(lines,None) is None,"extra events")
    return D,P,GA,pp,grad,update,order

def check_steps(s,n,route,seed,events,steps):
    D,P,GA,pp,grad,update,order=dense_schedule(s)
    check(len(steps)==7 and len(events)==7*len(order),"step or action count")
    width=int(route[1:])
    counters=Counter()
    arrivals={}
    finish={}
    chain={}
    previous=1000
    for row in events:
        step,p,index,m,b,ready,arrival,start=map(int,row.values())
        check(0<=step<7 and 0<=p<P and counters[step,p]==index,"stage action index")
        counters[step,p]+=1
        pm,pb,c,tp=order[p,index]
        check((m,b)==(pm,pb) and max(ready,arrival)==start,"local and remote readiness")
        local=finish.get((step,p,index-1),steps[step]["start_ns"])
        check(ready==local,"local compute continuity")
        incoming=p+(1 if b else -1)
        cpu,tc,pc=chain.get((step,p,index-1),(0,0,0))
        if 0<=incoming<P:
            pred=arrivals[step,incoming,m,b]
            check(finish[pred]<arrival,"PP was received before sender finished")
            if arrival>ready:
                cpu,tc,pc=chain[pred]
                pc+=arrival-finish[pred]
        else:check(arrival==0,"invalid remote edge")
        key=(step,p,index)
        arrivals[step,p,m,b]=key
        finish[key]=start+c+tp
        chain[key]=(cpu+c,tc+tp,pc)
        check(finish[key]==steps[step]["start_ns"]+sum(chain[key]),"path reconstruction")
    check(len(counters)==7*P and set(counters.values())=={2*GA},"stage coverage")
    for i,r in enumerate(steps):
        check(r["step"]==i and r["start_ns"]==previous,"step gap")
        previous=r["end_ns"]
        check(r["pp_bytes"]==2*(P-1)*GA*8*D*pp and r["dp_bytes"]==16*P*(D-1)*grad,"traffic totals")
        count=2*GA*(P-1)*8*D
        ring=2*(D-1)*s
        check(r["messages"]==count+ring and r["pp_qps"]==count*width and r["dp_qps"]==ring*width,"QP totals")
        check(r["ep_bytes"]==r["ep_qps"]==r["ep_ns"]==0 and r["update_ns"]==update,"unexpected EP or update")
        check(sum(r["hop"+str(j)] for j in range(2,5))==r["dp_bytes"]+r["pp_bytes"],"per-hop conservation")
        key=(i,r["last_stage"],2*GA-1)
        check(chain[key]==(r["compute_ns"],r["tp_ns"],r["pp_ns"]),"last predecessor attribution")
        check(r["end_ns"]==finish[key]+r["dp_ns"]+update,"last stage time")
        for p in range(P):
            check(r["end_ns"]>=finish[i,p,2*GA-1]+update+2*(D-1)*grad/D*8/400,"NIC lower bound")
    return sum(r["end_ns"]-r["start_ns"] for r in steps[2:])/1e6

def validate(job):
    s,n,kind,route,seed=job
    d=case(*job)
    done=json.loads((d/"success.json").read_text())
    for artifact in ("steps","actions","draws","inputs"):
        check(done[artifact]==sha(d/(artifact+(".json" if artifact=="inputs" else ".csv"))),"result drift")
    inputs=json.loads((d/"inputs.json").read_text())
    check(inputs["job"]==list(job) and inputs["build"]==sha(BASE/"build/versions.json"),"job mismatch")
    check(inputs["schedule"]==sha(SC/f"{s}_{kind}.schedule") and inputs["placement"]==sha(SRC/f"maps/{s}_{kind}_P0.csv"),"trace mismatch")
    check(inputs["routes"]==sha(d/"options.txt") and inputs["topology"]==sha(HERE/f"topologies/{s}_{n}.topo"),"wrong graph")
    conf=(d/"ns3.conf").read_text().replace(str(d),"<cell>")
    check(conf==(ROOT/"transport.conf").read_text(),"transport variation")
    ps=Paths(s,n)
    width=int(route[1:])
    samples=read(d/"draws.csv")
    check(len(samples)>0,"no route samples")
    for x in samples:
        a,b,j,lane,k=map(int,[x["a"],x["b"],x["qp"],x["lane"],x["idx"]])
        bundles=ps.bundles(a,b)
        check(lane==(draw(seed,"lane",x["id"])+j)%len(bundles),"wrong NIC")
        check(bundles[lane][k]==choose(bundles,route,seed,x["id"],j),"wrong path")
        check(0<=j<width and a%8==b%8 and int(x["bytes"])>0,"QP mismatch")
    ps.segment.cache_clear()
    steps=[{k:int(v) for k,v in x.items()} for x in read(d/"steps.csv")]
    measured=check_steps(s,n,route,seed,read(d/"actions.csv"),steps)
    cfg=json.loads((SRC/f"profiles/{s}.json").read_text())[kind]
    ref=read(SC/f"shrink1024_{d.name}.csv")
    check(all(r[t+"_bytes"]==int(x[t+"_bytes"]) for x,r in zip(ref,steps,strict=True) for t in ("pp","dp","ep")),"schedule byte mismatch")
    capacity=sum(float(x["elapsed_ms"]) for x in ref[2:])
    return dict(experiment="hybrid1024_"+d.name,size=s,model=kind,topology=n,route=route,seed=seed,
                hybrid_5step_ms=measured,hybrid_iter_ms=measured/5,synthetic_tokens_s=5000*cfg["GBS"]*cfg["seq"]/measured,
                **{k+"_ms":mean(x[k+"_ns"] for x in steps[2:])/1e6 for k in ("compute","tp","pp","dp","update")},
                sampled_qps=len(samples),capacity_5step_ms=capacity,delta_ms=measured-capacity,
                calibration=digest([inputs["build"],sha(ROOT/"transport.conf")]),trace=inputs["schedule"],
                placement=inputs["placement"],edge=inputs["topology"])

def collect(partial=False):
    jobs=[(s,n,"Dense",r,seed) for s in (256,576) for n in ("ROFT","Mix","HPN","RO","ZCube","MixFull")
          for r in ("E1","E4") if s==576 or n!="MixFull"
          for seed in ((17,37,59,83,109) if s==256 else (17,))]
    records=[validate(j) for j in jobs if not partial or (case(*j)/"success.json").exists()]
    if partial:
        print(len(records),"of",len(jobs),"verified")
        return
    check(len(records)==62,"missing job")
    for x in records:
        ref,=[y for y in records if y["topology"]=="ROFT" and
               all(y[k]==x[k] for k in ("size","model","route","seed","calibration","trace","placement"))]
        x["ratio_vs_ROFT"]=x["hybrid_5step_ms"]/ref["hybrid_5step_ms"]
        print(x["experiment"],*(round(x[k],6) for k in ("hybrid_5step_ms","pp_ms","dp_ms","delta_ms","ratio_vs_ROFT")))
    write_csv(BASE/"dense.csv",records)

if __name__=="__main__":collect("ready" in sys.argv)
