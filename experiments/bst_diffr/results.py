"""Audit all jobs before producing paired results; never treat a partial job as a sample."""
from collections import Counter, defaultdict
from statistics import mean,median
import json
import re

from capacity import bounds
from dp import CASES, DEMAND, EXE, JOBS, MIN, POL, ROOT, STUDY, WL, SEEDS, folder, sha, validate
from verify import audit, check, read, save, fabric_cdg


def fct(out,rd,log,demand=DEMAND):
    size=len(demand)
    stride=size//16
    check(size%16==0 and set(demand)=={(a,(a+stride)%size) for a in range(size)},"DP16 ring mapping")
    issue=int(re.search(r"pass: 0 finished at time: (\d+)",log)[1])
    end=int(re.search(rf"global workload completion\] ranks={size} min_tick=\d+ max_tick=(\d+)",log)[1])
    groups=defaultdict(list)
    keys=set()
    with (rd/"fct.txt").open() as f:
        for line in f:
            sip,dip,port,dport,n,start,fct,solo,a,b,kind,leg,count,fid=line.split()
            a,b,p,t,d=int(a),int(b),int(port)-10000,int(start),int(fct)
            check((a,b) in demand and (int(sip,16)>>8)&65535==a and (int(dip,16)>>8)&65535==b,
                  "ring changed")
            check(0<=p<120 and int(n)*120==demand[a,b] and kind=="none" and int(count)==1 and
                  (a,p) not in keys and issue<=t<t+d<=end,"QP identity and span")
            groups[a,p//4].append((t,t+d,fid))
            keys.add((a,p))
    check(len(keys)==size*120,"incomplete")
    ring_times=defaultdict(list)
    steps=[]
    for (a,k),records in sorted(groups.items()):
        check(len(records)==4 and len({t[2] for t in records})==1,"logical send")
        begin=min(t[0] for t in records)
        done=max(t[1] for t in records)
        prev=(a-stride)%size
        pred=max(t[1] for t in groups[prev,k-1]) if k else issue
        ring_times[a%stride].extend([begin,done])
        steps.append(dict(ring=a%stride,src=a,step=k,start=begin,finish=done,
                          predecessor_finish=pred,launch_minus_predecessor_ns=begin-pred,
                          duration_ns=done-begin,qp_tail_ns=done-min(t[1] for t in records)))
    save(out/"steps.csv",steps)
    rings=[dict(ring=r,start_ns=min(ts),finish_ns=max(ts),ms=(max(ts)-min(ts))/1e6)
           for r,ts in sorted(ring_times.items())]
    save(out/"rings.csv",rings)
    check(len(rings)==stride,"ring count")
    v=[r["ms"] for r in rings]
    return dict(dp_ms=(end-issue)/1e6,issue_ns=issue,final_ns=end,tail=max(v)/median(v),
                median_ring_ms=median(v),slowest_ring_ms=max(v),step_max_us=max(s["duration_ns"] for s in steps)/1000,
                qp_tail_us=max(s["qp_tail_ns"] for s in steps)/1000)


def result(job):
    case,mode,seed=job
    topo,g,q=CASES[case]
    out=folder(*job)
    rd=out/"MixStudy"/POL
    data=json.loads((out/"config.json").read_text())
    check((out/"done.json").exists() and data["topology"]==sha(topo) and data["workload"]==sha(WL)
          and data["build"]==sha(EXE.parent/"hashes.json"),"input drift")
    log=(rd/"run.log").read_text()
    accounting=next(l for l in log.splitlines() if l.startswith("[NS3 flow accounting]"))
    callbacks={k:int(v) for k,v in re.findall(r"(\w+)=(\d+)",accounting)}
    check(all(callbacks[k]==7680 for k in ("receiver_notifications","receiver_callbacks","sender_callbacks"))
          and all(callbacks[k]==0 for k in ("sender_active","receiver_active","receiver_waiting",
                       "recv_pending","expected_pending")),"logical completion/drain")
    check(f"salt={seed} scaleout={topo.read_text().split()[3]}" in log and
          "[PXN SUMMARY] policy=off split=0" in log and "fabric_legs=7680" in log and
          "subflows=30720" in log and "fabric_bytes=32212254720" in log,"routing footer")
    check(not re.search(r"pending_\w+=[1-9]|Drop: queue",log),"undrained")
    clocks=fct(out,rd,log)
    x=audit(out,topo,DEMAND,log)
    if mode==MIN:
        check(not x["hop6"],"detour in minimal")
    else:
        check(x["hop6"]>0,"no admitted detour")
    hist=STUDY/"qp_sensitivity/extensions/packet_review/cells"/case.rsplit("_",1)[0]/case[-1]/"m64_w4"/str(seed)
    prior=json.loads((hist/"verified.json").read_text())
    check(prior["common_spines"]==g and prior["concurrent_senders"]==q and prior["workers"]==4 and
          prior["salt"]==seed and prior["valid_footer"],"unmatched historical baseline")
    def normalize(path):
        return path.read_text().replace(str(path.parent),"<run>")
    check(normalize(rd/"ns3.conf")==normalize(hist/"MixStudy"/POL/"ns3.conf"),"transport configuration drift")
    sample=defaultdict(set)
    steps=defaultdict(list)
    for r in read(out/"hops.csv"):
        sample[int(r["src"]),int(r["sport"])].add(int(r["path"]))
        steps[r["uid"]].append((int(r["switch"]),int(r["next"]),int(r["in_vl"]),int(r["out_vl"])))
    check(len(steps)==256*16,"sample size")
    for hops in steps.values():
        check(len(hops) in (1,3,5) and all(a[1]==b[0] for a,b in zip(hops,hops[1:])),"trace continuity")
        check(all((u,v)==(3+int(i>2 and len(hops)==5),3+int(i>=2 and len(hops)==5))
                  for i,(_,_,u,v) in enumerate(hops)),"sample VL")
    multi=sum(len(v)>1 for v in sample.values())
    if mode==MIN:
        # An aggregate RR can phase-lock with the arrivals of multiple QPs.
        # Verify every physical shortest port, plus the exact first-QP sample.
        balances=defaultdict(list)
        for port in read(out/"ports.csv"):
            if int(port["shortest"]):
                balances[port["src"],port["dst"]].append(int(port["shortest"]))
        check(len(balances)==32 and all(len(v)==g and max(v)-min(v)<=1
                                      for v in balances.values()),"uneven shortest RR")
    else:
        check(multi>0,"no within-QP DiffR spray")
    return dict(case=case,mode=mode,seed=seed,**clocks,g=g,q=q,old_dlb_ms=prior["dp_ms"],
                sample_multi=multi,**x)


def report():
    validate()
    save(ROOT/"dependencies.csv",[dict(case=k,**fabric_cdg(t)) for k,(t,_,_) in CASES.items()])
    slots=bounds()
    cap={(r["case"],r["paths_allowed"]):r["ms"] for r in slots}
    rows=[]
    for job in JOBS:
        x=result(job)
        x["bound_ms"]=cap[x["case"],"minimal" if x["mode"]==MIN else "one_relay"]
        check(x["dp_ms"]>=x["bound_ms"]*0.999,"impossible DP throughput")
        rows.append(x)
        print(job,x["dp_ms"],flush=True)
    for case in CASES:
        check(len({sha(folder(*j)/"buffers.csv") for j in JOBS if j[0]==case})==1,"different VL pools")
    mini={(x["case"],x["seed"]):x["dp_ms"] for x in rows if x["mode"]==MIN}
    for r in rows:
        r["change_pct"]=100*(r["dp_ms"]/mini[r["case"],r["seed"]]-1)
    save(ROOT/"paired.csv",rows)
    summary=[]
    for c,m in dict.fromkeys((c,m) for c,m,_ in JOBS):
        match=[r for r in rows if r["case"]==c and r["mode"]==m]
        check({r["seed"] for r in match}==set(SEEDS),"unpaired")
        summary.append(dict(case=c,mode=m,**{k:mean(x[k] for x in match)
                       for k in rows[0] if k not in {"case","mode","seed"}}))
    save(ROOT/"summary.csv",summary)
    import resources
    resources.report()


if __name__=="__main__":
    report()
