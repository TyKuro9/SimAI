"""Kit PP8 (including the paired no-network reference), Same, Native, PXN and Hot."""
from audit import *
from validate_pp_trace import validate,action_order

def zero_pp(stages,ga,fw,bw):
    # Replay the exact non-interleaved action order with instantaneous delivery.
    from functools import lru_cache
    orders=[action_order(i,stages,ga,"1f1b") for i in range(stages)]
    @lru_cache(None)
    def finish_stage(i,k):
        if k<0:return 0
        direction,mb=orders[i][k]
        previous=i-1 if direction=="forward" else i+1
        remote=0
        if 0<=previous<stages:
            remote=finish_stage(previous,orders[previous].index((direction,mb)))
        return max(finish_stage(i,k-1),remote)+(fw if direction=="forward" else bw)
    return max(finish_stage(i,2*ga-1) for i in range(stages))/1e6

def pp(r):
    s,n,w,p,groups=spec(r)
    width=int(r["route"][1:])
    ga,stages,num=p["microbatches"],p["PP"],payload(r,p,"MiB_per_direction_per_rank")
    physical=[-1]*s
    work=[]
    for gi,team in enumerate(groups):
        for j,a in enumerate(team):
            logical=(gi//8*stages+j)*8+gi%8
            physical[logical]=a
            for v in (j-1,j+1):
                if 0<=v<stages:
                    for mb in range(ga):
                        work.append((a,team[v],10000+mb*width,f"{w}:0:{gi}:{mb}:{j}:{v}",num,gi))
    check(len(work)==2*ga*(stages-1)*s//8 and all(g%8==i%8 for i,g in enumerate(physical)),"PP schedule")
    d=prepare(r,work,physical)
    fw,bw=p["compute_us_per_stage_forward"]*1000,p["compute_us_per_stage_backward"]*1000
    spans=",".join(f"{2*i}-{2*i+1}" for i in range(ga))
    lines=[f"HYBRID_TRANSFORMER_FWD_IN_BCKWD model_parallel_NPU_group: 8 ep: 1 pp: {stages} vpp: 1 ga: {ga} all_gpus: {s} checkpoints: 0 checkpoint_initiates: 0 pp_comm: {num} pp_schedule: 1f1b pp_microbatch_ranges: {spans}",str(2*ga)]
    lines+=[f"embedding_layer -1 {fw} NONE 0 {bw} NONE 0 0 NONE 0 100","final_column -1 0 NONE 0 0 NONE 0 0 NONE 0 100"]*ga
    prof=d/"pp.txt"
    prof.write_text("\n".join(lines)+"\n")
    def schedule():
        where=d/"real"
        # Early diagnostic: the old linked library ignored the ablation flag.
        # Its real packet trace can only be used after all normal audits pass.
        probe=d/"ideal"/n/("ecmp" if width==1 else "spray")
        if (probe/"fct.txt").exists() and (probe/"fct.txt").stat().st_size:
            check((d/"ideal/runner.json").exists(),"probe still running")
            where=d/"ideal"
        path=where/n/("ecmp" if width==1 else "spray")
        if not (where/"runner.json").exists(): path=launch(r,d,prof)
        check(json.loads((where/"runner.json").read_text())["status"]=="success","PP incomplete")
        trace=validate(path,s,8,stages,ga,num,profile=prof)
        check(trace["messages"]==len(work) and trace["min_rank_compute_ticks"]==trace["max_rank_compute_ticks"]==ga*(fw+bw),"PP iteration")
        back=[]
        sent={}
        received={}
        ranges=[]
        waits=[]
        for f in path.glob("pp_trace_rank*.csv"):
            wait=None
            for rec in records(f):
                t=int(rec["tick"])
                ev=rec["event"]
                rank,peer,mb=map(int,[rec["rank"],rec["peer"],rec["microbatch"]])
                if ev=="wait_receive":wait=t
                if ev=="action_start":
                    if wait is not None: waits.append(t-wait)
                    wait=None
                    if rec["direction"]=="forward": ranges.append(t)
                if ev=="action_end" and rec["direction"]=="backward":back.append((t,rank))
                if ev=="send":sent[rank,peer,mb]=t
                if ev=="receive":received[peer,rank,mb]=t
        check(len(sent)==len(work) and sent.keys()==received.keys(),"PP coverage")
        end,rank=max(back)
        return path,(end-min(ranges))/1e6,rank,max(waits,default=0),{k:received[k]-t for k,t in sent.items()}
    zero=zero_pp(stages,ga,fw,bw)
    path,elapsed,rank,wait,spans=schedule()
    check(min(spans.values())>0,"real transfer missing")
    qps={}
    with (path/"fct.txt").open() as f:
        for line in f:
            _,_,port,_,v,_,_,_,a,b,*_=line.split()
            a,b,port,v=map(int,(a,b,port,v))
            msg=a,b,(port-10000)//width
            check(v==num//width and msg in spans and (a,b,port) not in qps,"PP QP")
            qps[a,b,port]=v,msg
    check(len(qps)==len(work)*width and elapsed>=zero,"PP timing")
    z=verify_route(d,path,qps,s)
    z.update(PP_span_ms=elapsed,PP_wait_ms=elapsed-zero,zero_ms=zero,critical_group=rank,
             max_wait_ms=wait/1e6,qps=len(qps))
    boundaries=defaultdict(list)
    for (a,b,mb),t in spans.items():boundaries[(a//8%stages,b//8%stages)].append(t)
    write_csv(d/"boundaries.csv",[dict(src_stage=i,dst_stage=j,p99_ms=p99(x)/1e6,max_ms=max(x)/1e6) for (i,j),x in sorted(boundaries.items())])
    return finish(r,d,path,list(spans.values()),z,dict(profile=p,order="noninterleaved-1f1b"))

def matrix(r,*,backend=HERE,environment=None):
    s,n,w,p,groups=spec(r)
    width=int(r["route"][1:])
    pxn=w=="PXN"
    work,inputs=[],[]
    for gi,team in enumerate(groups):
        for i,u in enumerate(team):
            for j,v in enumerate(team):
                if i==j:continue
                num=(8 if w!="Hot" or i==0 else (32 if j==0 else 4))*MIB
                a=proxy(u,v) if pxn else u
                inputs.append((u,v,num))
                work.append((a,v,10000,f"{w}:0:{gi}:{i}:{j}",num,gi))
    check(len(inputs)==s*7 and len(set((a,b) for a,b,*_ in work))==len(inputs),"duplicate demands")
    d=prepare(r,work,backend=backend)
    path=d/"real"
    file=d/"pairs.txt"
    file.write_text("".join(f"{a} {b} {num}\n" for a,b,num in inputs))
    if not (path/"done").exists():
        path.mkdir(exist_ok=False)
        runner.write_config(path,buffer_size_mib=128)
        env={k:v for k,v in os.environ.items() if not k.startswith(("AS_","MIX_COLLISION_"))}
        env.update(AS_AIDC_ROUTES=str(d/"ports.txt"),AS_PP_PROBE_SWITCH_SALT=r["seed"],
                AS_NS3_ROUTING_POLICY="ecmp" if width==1 else "spray",AS_NS3_ROUTING_STATS="1",
                AS_NS3_ROUTING_AUDIT="1",AS_NS3_SPRAY_WIDTH=str(width),AS_NS3_ROUTE_CHOICE_FILE=str(path/"route_choices.csv"),
                AS_NS3_ROUTE_CHOICE_DUMP_INTERVAL_MS="7200000")
        env.update(environment or {})
        with (path/"run.log").open("w") as f:
            subprocess.run([backend/"build/a2a",d/"network.topo","ns3.conf",file,str(width),str(int(pxn))],
                 env=env,cwd=path,stdout=f,stderr=subprocess.STDOUT,check=True,timeout=7200)
        (path/"done").touch()
    qps={}
    release={}
    times=defaultdict(list)
    for rec in records(path/"arrivals.csv"):
        i,local,a,b,port,num,t,end=map(int,rec.values())
        u,v,total=inputs[i]
        mid=work[i][0]
        if local:
            check(pxn and (a,b)==(u,mid) and num==total and t==1000 and i not in release,"proxy receipt")
            release[i]=end
        else:
            check((a,b)==(mid,v) and num*width==total and (a,b,port) not in qps and
                  t==(release[i] if pxn else 1000) and end>t,"remote leg")
            times[i].append(end-1000)
            qps[a,b,port]=num,i
    check(len(times)==s*7 and all(len(v)==width for v in times.values()),"missing remote legs")
    last={i:max(v) for i,v in times.items()}
    z=verify_route(d,path,qps,s)
    peak=224 if w=="Hot" else 56
    check(max(last.values())>=peak*MIB*8/400 and z["max_gpu_tx_bytes"]==56*MIB,"bandwidth")
    z.update(CCT_ms=max(last.values())/1e6,critical_group=work[max(last,key=last.get)][5],
             nv_qps=len(release),qps=len(qps))
    return finish(r,d,path,list(last.values()),z,dict(profile=p,groups=len(groups),operation=w),backend=backend)

def one(r):
    return pp(r) if r["workload"].startswith("PP") else matrix(r)

def worker(r):
    d=HERE/"cells"/r["run_id"]
    d.mkdir(parents=True,exist_ok=True)
    if (d/"metrics.json").exists(): return 0
    with (d/"driver.log").open("a") as f:
        rc=subprocess.call([sys.executable,"-B",__file__,"one",r["run_id"]],stdout=f,stderr=subprocess.STDOUT)
    print(r["run_id"],rc,flush=True)
    return rc

if __name__=="__main__":
    if sys.argv[1]=="one":
        one(next(x for x in read(SRC/"runs.csv") if x["run_id"]==sys.argv[2]))
    else:
        jobs=[r for r in read(SRC/"pilot.csv") if r["workload"] in ("PP8","Native","Same","PXN")]
        if sys.argv[1]=="probe":jobs=[r for r in jobs if r["topology"]=="ZCube" and r["workload"]=="PP8" and r["route"]=="E4"]
        elif sys.argv[1]=="module":
            jobs=[r for r in read(SRC/"runs.csv") if r["gpu"]=="576" and r["route"]=="E4" and
                  r["topology"] in ("Mix","MixFull","ROFT") and r["workload"] in ("Same","Native")
                  and r["placement"]=="PR" and r["seed"]=="17"]
            check(len(jobs)==6,"module comparison")
        elif sys.argv[1]=="pilot":
            check(all((HERE/"cells"/r["run_id"]/"metrics.json").exists() for r in read(SRC/"quick10.csv")),"quick10 not verified")
        else: raise SystemExit("probe | pilot | module")
        with ThreadPoolExecutor(int(os.getenv("LAT_JOBS","12"))) as pool:
            check(not any(list(pool.map(worker,jobs))),"see driver logs")
        export()
