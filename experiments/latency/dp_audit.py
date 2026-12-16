"""Verify every ECMP QP using switch records, independent of hash selection."""
import csv,json,re,sys
from collections import Counter,defaultdict
from statistics import mean,median
from itertools import product
from batch import target,POLICIES
from fabric import ROOT,base,SEEDS,NAMES,load,check,sha,MIB,write_csv

def records(file):
    with file.open() as f: yield from csv.DictReader(f)

def node(h):
    return int(h,16)>>8&65535

def measured(j):
    s,n,w,r,seed=j
    d=target(*j)
    meta=json.loads((d.parent/"config.json").read_text())
    log=(d/"run.log").read_text()
    task,_,placement=w.partition("_")
    physical=n+("_"+placement if placement else "")
    topo=base(s)/(physical+".topo")
    check(meta["topology"]==sha(topo) and meta["workload"]==sha(base(s)/(task+".txt")),"input drift")
    check((d.parent/"ok.json").exists() and f"salt={seed} scaleout=" in log and
          "[PXN SUMMARY] policy=off split=0" in log,"not a completed direct run")
    D=s//16
    tensor=int(task[2:])*MIB
    qps=int(r[1:])
    steps=2*(D-1)
    nflows=s*steps
    begin=int(re.search(r"pass: 0 finished at time: (\d+)",log)[1])
    end=int(re.search(rf"global workload completion\] ranks={s} min_tick=\d+ max_tick=(\d+)",log)[1])
    footer=" ".join(line for line in log.splitlines() if line.startswith(("[NS3 flow accounting]","[NS3 ROUTING SUMMARY]")))
    ct={k:int(v) for k,v in re.findall(r"(\w+)=(\d+)",footer)}
    check(all(ct[k]==nflows for k in ["receiver_notifications","sender_callbacks","receiver_callbacks","fabric_legs"])
          and ct["subflows"]==nflows*qps and "Drop: queue" not in log,"accounting")
    check(all(ct[k]==0 for k in ("sender_active","receiver_active","receiver_waiting","recv_pending",
            "expected_pending","pending_contexts","pending_dynamic_plans","pending_send_callbacks","pending_recv_callbacks")),"drain")
    qp={}
    groups=defaultdict(list)
    for row in records(d/"spray_subflows.csv"):
        a,b,p,fid,num=(int(row[k]) for k in ("orig_src","orig_dst","sport","flow_id","bytes"))
        check(0<=a<s and b==(a+16)%s and a==node(row["sip_hex"]) and b==node(row["dip_hex"])
              and row["leg_kind"]=="none" and row["channel_id"]=="0" and int(row["stripe_count"])==qps,"ring")
        i,k=divmod(p-10000,qps)
        check(0<=i<steps and k==int(row["stripe_index"]) and (a,p) not in qp,"QP identity")
        qp[a,p]=(b,fid,num)
        groups[a,i].append((p,num,fid))
    check(len(qp)==qps*nflows and len(groups)==nflows and sum(x[2] for x in qp.values())==ct["fabric_bytes"],"missing QP")
    for arr in groups.values():
        check(len(arr)==qps and len({x[2] for x in arr})==1 and max(x[1] for x in arr)-min(x[1] for x in arr)<=1,"unequal stripes")
        check(abs(sum(x[1] for x in arr)-tensor/D)<=1,"unexpected ring message size")
    times={}
    with (d/"fct.txt").open() as f:
        for line in f:
            sip,dip,p,_,num,t,dur,_,a,b,kind,leg,count,fid=line.split()
            a,b,p,t,dur=map(int,(a,b,p,t,dur))
            check((a,p) not in times and qp[a,p]==(b,int(fid),int(num)) and node(sip)==a and node(dip)==b
                  and begin<=t<t+dur<=end and kind=="none","FCT mismatch")
            times[a,p]=(t,t+dur)
    check(times.keys()==qp.keys(),"FCT coverage")
    ring=defaultdict(list)
    for (src,k),arr in groups.items():
        start=min(times[src,p][0] for p,_,_ in arr)
        finish=max(times[src,p][1] for p,_,_ in arr)
        if k:
            prev=(src-16)%s
            check(start>=max(times[prev,p][1] for p,_,_ in groups[prev,k-1]),"predecessor not finished")
        ring[src%16].append((start,finish))
    ring_rows=[dict(ring=i,start_ns=min(x for x,y in ring[i]),end_ns=max(y for x,y in ring[i]),
                    ms=(max(y for x,y in ring[i])-min(x for x,y in ring[i]))/1e6) for i in range(16)]
    write_csv(d/"rings.csv",ring_rows)
    adj=load(s,physical)
    # SimAI assigns device ordinals in file order (index 0 is loopback).
    peers=defaultdict(list)
    for row in topo.read_text().splitlines()[2:]:
        x,y=map(int,row.split()[:2])
        peers[x].append(y)
        peers[y].append(x)
    def peer(u,port):
        check(1<=port<=len(peers[u]),"unknown interface")
        return peers[u][port-1]
    trace=defaultdict(dict)
    packet_edges=defaultdict(Counter)
    for row in records(d/"route_choices.csv"):
        a,b=node(row["sip_hex"]),node(row["dip_hex"])
        key=(a,int(row["sport"]))
        u=int(row["sw_id"])
        if r=="D4":
            check(n=="Mix" and qp[key][0]==b,"expected single-homed Mix")
            if u==a: check(row["routing_mode"]=="switch_packet_dlb","not packet mode")
            v=peer(u,int(row["out_dev"]))
            check(v in adj[u] and (u==a or peer(u,int(row["in_dev"])) in adj[u]),"packet path")
            # The native route dump counts 52 header bytes per data packet.
            packet_edges[key][u,v]+=int(row["bytes"])-52*int(row["packets"])
            continue
        expected="path_aware_qp" if r=="A4" and a==u else "ecmp_hash"
        check(qp[key][0]==b and u not in trace[key] and row["routing_mode"]==expected,"not a fixed QP")
        trace[key][u]=(peer(u,int(row["out_dev"])),int(row["in_dev"]),int(row["packets"]))
    check((packet_edges if r=="D4" else trace).keys()==qp.keys(),"missing route records")
    usage=Counter()
    paths=defaultdict(Counter)
    hop=Counter()
    tx=defaultdict(Counter)
    rx=defaultdict(Counter)
    for (a,p),(b,fid,num) in qp.items():
        if r=="D4":
            x,y=next(iter(adj[a])),next(iter(adj[b]))
            edges=packet_edges[a,p]
            check(edges[a,x]==edges[y,b]==num,"packet payload conservation")
            tx[a][x]+=num
            rx[b][y]+=num
            usage.update(edges)
            if x==y:
                check(len(edges)==2,"unexpected local hops")
                paths[a,(p-10000)//qps][a,x,b]+=num
                hop[2]+=num
            else:
                via=[v for u,v in edges if u==x]
                check(sum(edges[x,k] for k in via)==num and len(edges)==2*len(via)+2,"LS split")
                for spine in via:
                    check(edges[x,spine]==edges[spine,y]>0,"relay conservation")
                    paths[a,(p-10000)//qps][a,x,spine,y,b]+=edges[x,spine]
                hop[4]+=num
            continue
        hops=trace[a,p]
        route=[a]
        while route[-1]!=b:
            u=route[-1]
            v,ingress,packets=hops[u]
            check(packets>0 and v not in route and v in adj[u] and (u==a or peer(u,ingress)==route[-2]),"broken path")
            usage[u,v]+=num
            route.append(v)
        check(len(hops)==len(route)-1 and 3<=len(route)<=5,"trace not contiguous")
        if r.startswith("X"):
            check(len(route)==4 and (route[1] in set(range(s+s//8,s+s//8+int(s**.5))))!=
                  (route[2] in set(range(s+s//8,s+s//8+int(s**.5)))),"non-crossing path")
        tx[a][route[1]]+=num
        rx[b][route[-2]]+=num
        paths[a,(p-10000)//qps][tuple(route)]+=num
        hop[len(route)-1]+=num
    check(len(tx)==len(rx)==s and sum(hop.values())==ct["fabric_bytes"],"incomplete paths")
    check(all(sum(tx[a].values())==sum(rx[a].values()) for a in range(s)),"DP byte imbalance")
    if n=="HPN" or r.startswith("X"):
        check(all(len(counts)==2 for side in (tx,rx) for counts in side.values()),"one endpoint not used")
    links=[dict(src=a,dst=b,gbps=adj[a][b],bytes=vol,time_ms=8*vol/adj[a][b]/1e6)
           for (a,b),vol in sorted(usage.items())]
    write_csv(d/"directed_links.csv",links)
    middle=[x for x in links if min(x["src"],x["dst"])>=s]
    ms=(end-begin)/1e6
    lower=8*tensor*steps/D/400/1e6
    peak=max(x["time_ms"] for x in links)
    check(ms>=peak and ms>=lower,"capacity lower bound")
    rings=[x["ms"] for x in ring_rows]
    ncross=sum(x for k,x in hop.items() if k>2)
    return dict(size=s,topology=n,work=w,placement=placement or "PP-first",route=r,seed=seed,dp_ms=ms,slowest_ring_ms=max(rings),
        median_ring_ms=median(rings),tail=max(rings)/median(rings),nic_bound_ms=lower,
        bound_ratio=ms/lower,realized_link_bound_ms=peak,peak_inter_MiB=max((x["bytes"] for x in middle),default=0)/MIB,
        mean_paths=mean(len(x) for x in paths.values()),
        effective_paths=mean(sum(x.values())**2/sum(a*a for a in x.values()) for x in paths.values()),
        xi_cross=ncross/sum(hop.values()),hop2_MiB=hop[2]/MIB,hop3_MiB=hop[3]/MIB,hop4_MiB=hop[4]/MIB,
        tx_dual=sum(len(x)==2 for x in tx.values()),rx_dual=sum(len(x)==2 for x in rx.values()),
        QPs=len(qp),bytes=ct["fabric_bytes"],duration_s=json.loads((d.parent/"runner.json").read_text())["wall_seconds"])

def report(size,seed,vol=64):
    out=ROOT/f"dp{vol}_{size}_{seed}.csv"
    jobs=list(product((size,),NAMES+(("MixFull",) if size==576 else ()),(f"dp{vol}",),("E1","E4"),(seed,)))
    jobs.extend((size,"ZCube",f"dp{vol}",r,seed) for r in ("X1","X4"))
    rows=[]
    for j in jobs:
        d=target(*j)
        if not (d.parent/"ok.json").exists(): continue
        row=measured(j)
        print(j,row["dp_ms"],row["tx_dual"],row["rx_dual"],flush=True)
        rows.append(row)
    if rows: write_csv(out,rows)
    print(len(rows),"validated of",len(jobs))

if __name__=="__main__":
    report(int(sys.argv[1]),SEEDS[0])
