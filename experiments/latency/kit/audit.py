"""Verify every delivered byte and actual kit port. Output only reconciled results."""
from protocol import *
import math, statistics, re
from concurrent.futures import ProcessPoolExecutor
from dp_audit import records,node

def ports(d):
    table={}
    with (d/"ports.txt").open() as f:
        for l in f:
            a,b,p,u,dev=map(int,l.split())
            check((a,b,p,u) not in table,"duplicate binding")
            table[a,b,p,u]=dev
    return table

def p99(v):
    return sorted(v)[math.ceil(len(v)*.99)-1]

def verify_route(d,path,qp,size):
    expected=ports(d)
    adj=defaultdict(lambda:[-1])
    for line in (d/"network.topo").read_text().splitlines()[2:]:
        u,v=map(int,line.split()[:2])
        adj[u].append(v)
        adj[v].append(u)
    usage=Counter()
    by_hops=Counter()
    route={}
    for row in records(path/"route_choices.csv"):
        a,b,p=node(row["sip_hex"]),node(row["dip_hex"]),int(row["sport"])
        u,v=int(row["sw_id"]),int(row["out_dev"])
        if a//8==b//8:continue
        check(expected.pop((a,b,p,u))==v and int(row["packets"])>0,"incorrect egress")
        route[a,b,p,u]=adj[u][v]
    check(not expected,"route trace incomplete")
    lanes=defaultdict(Counter)
    paths=defaultdict(Counter)
    for (a,b,p),(num,msg) in qp.items():
        u=a
        seq=[a]
        while u!=b:
            v=route.pop((a,b,p,u))
            check(v not in seq,"loop")
            seq.append(v)
            usage[u,v]+=num
            u=v
        by_hops[len(seq)-1]+=num
        lanes[msg][seq[1],seq[-2]]+=1
        paths[msg][tuple(seq)]+=num
    check(not route and set(by_hops)<={2,3,4},"route completeness")
    write_csv(d/"link_bytes.csv",[dict(u=u,v=v,bytes=z) for (u,v),z in sorted(usage.items())])
    return dict(hop2=by_hops[2],hop3=by_hops[3],hop4=by_hops[4],
         dual_messages=sum(len(x)==2 for x in lanes.values()),
         effective_paths=statistics.mean(sum(q.values())**2/sum(x*x for x in q.values()) for q in paths.values()),
         max_ls_bytes=max((v for (u,w),v in usage.items() if min(u,w)>=size),default=0),
         max_gpu_tx_bytes=max(sum(usage[g,k] for k in adj[g]) for g in range(size)))

def finish(r,d,path,times,meta,trace,*,backend=HERE):
    s,n,w,p,groups=spec(r)
    check((path/"ns3.conf").read_text().replace(str(path),"<cell>")==(ROOT/"transport.conf").read_text(),"transport changed")
    metric=r["primary_ms"]+"_ms"
    value=meta[metric]
    check(value>0,"bad duration")
    if n in ("HPN","ZCube"):
        check(meta["dual_messages"]==(len(times) if r["route"]!="E1" else 0),"lane usage")
    summary=dict(run_id=r["run_id"],status="OK",backend="SimAI-ns3-kit",calibration_id=sha(backend/"transport.json"),
                 trace_hash=digest(trace),placement_hash=sha(SRC/r["mapping_file"]),
                 msg_p99_ms=p99(times)/1e6,note="synthetic microbenchmark; uncalibrated for real hardware",**meta)
    summary.update(edge_hash=sha(SRC/r["edge_file"]),messages=len(times),max_msg_ms=max(times)/1e6,
                   port_plan_hash=sha(d/"ports.txt"))
    (d/"metrics.json").write_text(json.dumps(summary,indent=2))
    return summary

def dp(r,*,backend=HERE,verifier=verify_route,logical=None,run_dir=None):
    s,n,w,p,groups=spec(r)
    d=run_dir or backend/cell_dir(r).relative_to(HERE)
    if logical is not None:
        # The instantiated graph uses logical rank IDs and remapped GL edges.
        # The original r is still the authority for physical placement hashes.
        groups=spec(logical)[4]
    path=d/"real"/n/("ecmp" if r["route"]=="E1" else "spray")
    check(json.loads((d/"real/runner.json").read_text())["status"]=="success","not completed")
    log=(path/"run.log").read_text()
    check("Drop: queue" not in log and "pending_recv_callbacks=0" in log,"unreconciled")
    width=int(r["route"][1:])
    expected={}
    qp={}
    for a,b,port,msg,num,g in dp_jobs(logical or r):
        step=(port-10000)//width
        for i in range(width):
            expected[a,b,port+i]=(num//width+int(i<num%width),step,g)
    times=defaultdict(list)
    with (path/"fct.txt").open() as f:
        for line in f:
            sip,dip,sport,_,num,t,dt,_,u,v,kind,*_=line.split()
            a,b,port,t,dt=map(int,(u,v,sport,t,dt))
            length,k,g=expected.pop((a,b,port))
            check(length==int(num) and node(sip)==a and node(dip)==b and kind=="none" and dt>0,"DP stripe")
            times[a,k].append((t,t+dt))
            qp[a,b,port]=(length,(a,k))
    check(not expected and len(times)==s*p["steps"],"missing QPs")
    start={key:min(x for x,y in records) for key,records in times.items()}
    end={key:max(y for x,y in records) for key,records in times.items()}
    spans=[]
    for i,group in enumerate(groups):
        for j,a in enumerate(group):
            for k in range(1,p["steps"]):
                check(start[a,k]>=end[group[j-1],k-1],"broken dependency")
        t=min(start[u,0] for u in group)
        final=max(end[u,p["steps"]-1] for u in group)
        spans.append(dict(group=i,start_ns=t,finish_ns=final,span_ns=final-t))
    write_csv(d/"rings.csv",spans)
    check(len(set(x["start_ns"] for x in spans))==1,"non-synchronous start")
    ms=(max(end.values())-min(start.values()))/1e6
    size=payload(r,p,"input_MiB_per_gpu")
    lower=size*8*p["steps"]/p["group_size"]/400/1e6
    stats=verifier(d,path,qp,s)
    check(stats["max_gpu_tx_bytes"]==size*p["steps"]//p["group_size"] and ms>=lower,"NIC bound")
    last=max(spans,key=lambda item:item["finish_ns"])
    stats.update(CCT_ms=ms,critical_group=last["group"],ring_tail=last["span_ns"]/statistics.median(x["span_ns"] for x in spans),
                 bound_ms=lower,qps=len(qp))
    return finish(r,d,path,[end[k]-start[k] for k in end],stats,dict(profile=p,order="inc cyclic",dependency="receive predecessor before next step"),backend=backend)

def export():
    rows=[json.loads(f.read_text()) for f in sorted((HERE/"cells").glob("*/metrics.json"))]
    with (SRC/"results_template.csv").open() as f: cols=next(csv.reader(f))
    write_csv(HERE/"measured.csv",[{c:x.get(c,"") for c in cols} for x in rows])
    fields=list(dict.fromkeys(c for r in rows for c in r))
    write_csv(HERE/"details.csv",[{c:x.get(c,"") for c in fields} for x in rows])
    check(sha(SRC/"paired.py")=="43939c46d927fc415bbeee703ed0b9a86618102a340e6c8c1c18ca1765f15265","unrecognized aggregator")
    with (HERE/"comparison.csv").open("w") as f:
        subprocess.run([sys.executable,"-B",SRC/"paired.py",HERE/"measured.csv"],stdout=f,check=True)

def calibrate():
    cfg=json.loads((SRC/"calibration_template.json").read_text())
    cfg.update(status="SIMULATOR_ONLY",backend_and_commit="SimAI ns3 "+subprocess.check_output(["git","rev-parse","HEAD"],cwd=REPO,text=True).strip(),
        intra_server_topology_and_rates="1 NVSwitch, 1600Gbps per GPU",intra_server_delay_ns=25,
        link_propagation_ns_by_role={"GL":1000,"LS":1000},switch_processing_ns="native ns3 channel and forwarding",
        MTU_bytes="9000 payload",header_bytes="52 data",queue_model_and_buffer_bytes="ns3 dynamic PFC 128 MiB buffer",
        congestion_control_and_PFC="CC_MODE 1; see transport.conf",window_ack_and_retry="HAS_WIN=1, VAR_WIN=1, ACK interval 1",
        receive_reorder="native fixed QP; no out-of-order completion",transport_sha=sha(ROOT/"transport.conf"),
        sources={Path(k).name:v for k,v in json.loads((HERE/"build/hashes.json").read_text()).items()})
    (HERE/"transport.json").write_text(json.dumps(cfg,indent=2,sort_keys=True))

if __name__=="__main__":
    calibrate()
    with ProcessPoolExecutor(5) as pool:
        for x in pool.map(dp,dp_panel() if "paired" in sys.argv else read(SRC/"quick10.csv")):
            print(x["run_id"],x["CCT_ms"],x["dual_messages"],x["effective_paths"])
    export()
