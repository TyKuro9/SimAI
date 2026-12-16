"""Check actual paths, original payload, paired input, and stage dependencies."""
from collections import Counter
from run_routes import *
from network import audit as audit_ecmp

def verify_diff(d,cap,step,packets):
    checks=read(d/"counters.csv")
    check(len(checks)==1,"DiffR counters")
    c={k:int(v) for k,v in checks[0].items()}
    check(c["sent"]==c["received"]==packets,"DiffR packet count")
    for key in ("illegal","repeated","physical_overlap","retransmissions"):
        check(not c[key],key)
    # Compare ingress accounting with packet tags at the last GPU, by directed Leaf pair.
    received=Counter()
    via=Counter()
    n6=0
    for row in read(d/"paths.csv"):
        route=tuple(int(v) for v in row["route"].rstrip(":").split(":"))
        if len(route)==1:continue
        check(len(route) in (3,5) and len(set(route))==len(route),"illegal route")
        k=route[0],route[-1]
        received[k]+=int(row["bytes"])
        if len(route)==5:
            via[k]+=int(row["bytes"])
            n6+=int(row["packets"])
    budgets=read(d/"detour_budget.csv")
    check(len(budgets)==len(received)>0,"missing budgets")
    limits=0
    for row in budgets:
        k=int(row["src"]),int(row["dst"])
        check(int(row["cap_pct"])==cap and received.pop(k)==int(row["payload"]) and
              via[k]==int(row["via_bytes"]) and via[k]*100<=cap*int(row["payload"]),"pair budget")
        limits+=int(row["limited_packets"])
    check(not received and sum(via.values())==step["hop6"]>0 and n6==c["vl_changes"],"via totals")
    check((limits>0)==(cap==50),"cap not exercised")
    return dict(ooo_pct=100*c["ooo"]/packets,notifications=c["notifications"],delivered=c["delivered"],
                skipped=c["skipped"],ecn=c["ecn_marked"],limited=limits)

def audit(parent,job,smoke):
    s,m,r,*topo=job
    n=topo[0] if topo else "Mix"
    d=cell(parent,job)
    ref=reference(s,m,n)
    info=json.loads((d/"inputs.json").read_text())
    baseline=json.loads((ref/"inputs.json").read_text())
    check(baseline["job"]==[s,n,m,"E4",17],"baseline mismatch")
    if topo:
        check(r=="A4" and info["observer"]==sha(PAIRED_MANIFEST) and
              info["legal"]==sha(d/"legal.txt"),"observer mismatch")
    check(info["job"]==list(job) and info["smoke"]==smoke and info["env"]==env_for(r,smoke)
          and info["build"]==sha(MANIFEST) and info["reference"]==sha(ref/"inputs.json"),"wrong variant")
    check(sha(d/"step.schedule")==info["schedule"] and (smoke or info["schedule"]==baseline["schedule"])
          and sha(d/"network.topo")==baseline["topology"] and sha(d/"options.txt")==baseline["routes"]
          and (d/"ns3.conf").read_text().replace(str(d),"<cell>")==(ROOT/"transport.conf").read_text()
          and (m=="Dense" or sha(d/"experts.tokens")==baseline["experts"]),"input changed")
    size,D,P,E,ga,L,pp,grad,expert,update,warm,timed,div=map(int,(d/"step.schedule").read_text().splitlines()[0].split())
    check((size,ga,L,warm,timed,div)==(s,8,1,0,1,1024 if smoke else 1),"workload header")
    results=read(d/"steps.csv")
    check(len(results)==1,"step count")
    x={k:int(v) for k,v in results[0].items()}
    check(x["start_ns"]==1000 and x["step"]==0 and (n=="ZCube" or x["hop3"]==0),"start/hops")
    expected=next(row for row in read(BASE/"traffic.csv") if (row["size"],row["model"],row["step"])==(str(s),m,"0"))
    actual={row["kind"]:{k:int(v) for k,v in row.items() if k!="kind"} for row in read(d/"actual.csv")}
    probe=[row for row in read(BASE/"paths.csv") if (row["size"],row["model"],row["topology"])==(str(s),m,n)]
    check(set(actual)=={row["role"] for row in probe},"wrong message classes")
    hops=("hop2","hop3","hop4","hop6")
    if smoke and topo and n!="ZCube":
        # Divide the bucket before splitting its BF16 elements into Ring blocks.
        # In particular DP36 and EDP9 need not divide those buckets evenly.
        from check_routes import demands, Paths
        fabric=Paths(s,n)
        local=Counter()
        for role,_,src,dst,amount in demands(s,m,div):
            if fabric.ports[src]==fabric.ports[dst]:
                local[role]+=amount
    for row in probe:
        a=actual[row["role"]]
        volume=sum(a.get(h,0) for h in hops)
        check(volume*div==int(row["bytes"]),"communication volume")
        # ZCube can choose a different hop length per QP. ECMP counts are not
        # the ground truth for adaptive paths; paired.cc checks each egress.
        if n!="ZCube":
            expected_local=local[row["role"]]*div if smoke and topo else int(row["hop2"])
            check(a["hop2"]*div==expected_local and
                  (a["hop4"]+a["hop6"])*div==int(row["bytes"])-expected_local,"changed endpoints")
        if topo:
            check(a["tx0"]+a["tx1"]==a["rx0"]+a["rx1"]==volume,"port accounting")
            if n not in ("HPN","ZCube"):check(a["tx1"]==a["rx1"]==0,"unexpected second port")
    for hop in hops:
        check(sum(row.get(hop,0) for row in actual.values())==x[hop],"hop totals")
    check(sum(x[h] for h in hops)*div==int(expected["total_bytes"]),"byte count")
    for role in ("dp","pp","ep"):
        check(x[role+"_bytes"]*div==int(expected[role+"_bytes"]),"class mismatch")
        check(x[role+"_qps"]==sum(row["qps"] for name,row in actual.items() if
              (name=="EDP" and role=="dp") or name==role.upper()),"class QPs")
    check(x["pp_qps"]==4*2*ga*(P-1)*8*D and actual["DP"]["qps"]==4*s*2*(D-1),"QP count")
    if expert:check(actual["EDP"]["qps"]==4*s*2*(D//E-1),"expert QPs")
    check(4*x["messages"]==sum(row["qps"] for row in actual.values()),"QP width")
    if not smoke:
        end=read(d/"progress.csv")[-1]
        check(end["active_qps"]=="0" and all(int(end[k+"_ack_bytes"])==x[k+"_bytes"]
              for k in ("dp","ep","pp")),"acknowledged bytes")
    events=read(d/"actions.csv")
    rounds=read(d/"rounds.csv")
    check(len(events)==P*ga*2 and len(rounds)*s//P*4==x["dp_qps"],"action counts")
    for stage in range(P):
        actions=[row for row in events if int(row["stage"])==stage]
        order=action_order(stage,P,ga,"1f1b")
        check(len(actions)==len(order),"action coverage")
        for i,(direction,mb) in enumerate(order):
            row=actions[i]
            check((int(row["index"]),int(row["mb"]),int(row["back"]))==(i,mb,int(direction=="backward")) and
                  int(row["start"])==max(int(row["local"]),int(row["arrival"])),"1F1B")
        observed=[(int(row["expert"]),int(row["round"])) for row in rounds if int(row["stage"])==stage]
        check(observed==[(p,i) for p,n in [(0,D),(1,D//E if expert else 1)] for i in range(2*(n-1))],"ring order")
    last=[row for row in rounds if int(row["stage"])==x["last_stage"]]
    edt=sum(int(row["end_ns"])-int(row["start_ns"]) for row in last if row["expert"]=="1")
    check(int(last[-1]["end_ns"])-int(last[0]["start_ns"])==x["dp_ns"] and
          int(last[-1]["end_ns"])+update==x["end_ns"],"critical DP span")
    duration=x["end_ns"]-x["start_ns"]
    check(sum(x[k+"_ns"] for k in ("compute","tp","pp","ep","dp","update"))==duration,"critical path")
    packets=sum(row["packets"] for row in actual.values())
    stats=dict(ooo_pct="",notifications="",delivered="",skipped="",ecn="",limited="")
    if r=="A4":
        samples=read(d/"draws.csv")
        check(x["hop6"]==0 and samples and all(int(a["adaptive_path"])>=0 for a in samples),"adaptive binding")
    else:stats=verify_diff(d,POLICIES[r],x,packets)
    return dict(size=s,model=m,route=r,step_ms=duration/1e6,last_stage=x["last_stage"],dp_ms=x["dp_ns"]/1e6,
                expert_dp_ms=edt/1e6,pp_ms=x["pp_ns"]/1e6,ep_ms=x["ep_ns"]/1e6,packets=packets,
                detour_pct=100*x["hop6"]/max(1,x["hop4"]+x["hop6"]),**stats)

def preflight(parent):
    verify_build()
    rows=[audit(parent,j,True) for j in JOBS]
    write_csv(parent/"checks.csv",rows)
    print("verified",len(rows),"smoke cells",flush=True)

def compare(parent,rows):
    table=[]
    refs={}
    for row in rows:
        s,m=row["size"],row["model"]
        if (reference(s,m)/"success.json").exists() and not (reference(s,m)/"failure.log").exists():
            if (s,m) not in refs:
                refs[s,m]=audit_ecmp((s,"Mix",m,"E4",17))["step_ms"]
        ref=refs.get((s,m))
        table.append(dict(row,ecmp_ms=ref,improvement_pct=100*(1-row["step_ms"]/ref) if ref else None))
    if table:write_csv(parent/"comparison.csv",table)

if __name__=="__main__":
    if len(sys.argv)>1:preflight(HOME/sys.argv[1])
    else:
        rows=[audit(HOME/"full",j,False) for j in JOBS if (cell(HOME/"full",j)/"elapsed.json").exists()]
        compare(HOME/"full",rows)
        for row in rows:print(row)
