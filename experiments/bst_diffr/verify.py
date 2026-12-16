"""Independent checks from physical links, packet arrivals and QP completions."""
import csv
import json
import re
from collections import Counter, defaultdict
from graphlib import TopologicalSorter
from itertools import pairwise
from pathlib import Path


def check(cond, msg):
    if not cond:
        raise ValueError(msg)


def read(path):
    with path.open() as f:
        yield from csv.DictReader(f)


def save(path, rows):
    with path.open("w") as f:
        writer=csv.DictWriter(f,fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)


def graph(topo):
    header, nodes, *lines=topo.read_text().splitlines()
    n,g,ns,sw,nlinks=map(int,header.split()[:5])
    switch=set(map(int,nodes.split()[ns:]))
    check(len(switch)==sw and len(lines)==nlinks,"topology size")
    gpu,ports={},defaultdict(set)
    for line in lines:
        a,b,rate,delay,err=line.split()
        a,b=int(a),int(b)
        if not {a,b}&switch:
            continue
        check(rate in ("400Gbps","400000Mbps") and not float(err),"400G link")
        if a not in switch:
            check(a not in gpu,"second NIC")
            gpu[a]=b
        ports[a].add(b)
        ports[b].add(a)
    check(set(gpu)==set(range(n-ns-sw)),"GPU mapping")
    return gpu,ports


def paths_for(a,b,leafs,ports,same_rail=None):
    if a==b:
        yield (a,)
        return
    direct=ports[a]&ports[b]
    check(direct,"outside DiffR scope: missing minimal route")
    for s in sorted(direct):
        yield (a,s,b)
    for c in leafs-{a,b}:
        if same_rail and same_rail[c]!=same_rail[a]:
            continue
        for s in ports[a]&ports[c]:
            for t in ports[b]&ports[c]:
                if s!=t:
                    yield (a,s,c,t,b)


def dependency(topo, demands, same=False):
    gpu,ports=graph(topo)
    leaves=set(gpu.values())
    width=int(topo.read_text().split()[1])
    rail={leaf:a%width for a,leaf in gpu.items()} if same else None
    graph_cdg=TopologicalSorter()
    count=0
    cache={}
    ends={}
    # The internal channel dependencies of a Leaf pair are independent
    # of the particular sending and receiving GPUs. Add them only once.
    for a,b in demands:
        pair=gpu[a],gpu[b]
        if pair not in cache:
            cache[pair]=set(paths_for(*pair,leaves,ports,rail))
            first,last=set(),set()
            for path in cache[pair]:
                seq=[(u,v,3 if i<2 else 4) for i,(u,v) in enumerate(pairwise(path))]
                if seq:
                    first.add(seq[0])
                    last.add(seq[-1])
                for x,y in pairwise(seq):
                    graph_cdg.add(y,x)
            ends[pair]=first,last
        count+=len(cache[pair])
        src=(a,gpu[a],3)
        if gpu[a]==gpu[b]:
            graph_cdg.add((gpu[b],b,3),src)
        for ch in ends[pair][0]:
            graph_cdg.add(ch,src)
        for ch in ends[pair][1]:
            graph_cdg.add((gpu[b],b,ch[2]),ch)
    order=list(graph_cdg.static_order())
    return dict(channels=len(order),paths=count,acyclic=True),cache


def fabric_cdg(topo):
    # Cover every eligible ordered Leaf pair, not only the experiment's senders.
    # GL can only be a source; LG can only be a sink. Include reverse ACK
    # routes as shortest paths in PG3. Notification Q0 has no PFC dependency.
    gpu,ports=graph(topo)
    leaves=set(gpu.values())
    dag=TopologicalSorter()
    routes=0
    edges=set()
    for a in sorted(leaves):
        for b in sorted(leaves-{a}):
            if not ports[a]&ports[b]:
                continue
            for path in paths_for(a,b,leaves,ports):
                channels=[(u,v,3 if i<2 else 4) for i,(u,v) in enumerate(pairwise(path))]
                edges.update(pairwise(channels))
                routes+=1
    for x,y in edges:
        dag.add(y,x)
    order=list(dag.static_order())
    return dict(routes=routes,channels=len(order),dependencies=len(edges),acyclic=True)


def counters(out):
    return {k:int(v) for k,v in next(read(out/"counters.csv")).items()}


def audit(out,topo,demand,log,scope="all_legal"):
    gpu,ports=graph(topo)
    cdg,cache=dependency(topo,demand,scope=="same_rail")
    info=counters(out)
    check(not any(info[k] for k in ("illegal","repeated","physical_overlap","retransmissions")),info)
    check(info["sent"]==info["received"],"packet drain")
    edge=Counter()
    expected=sum(demand.values())
    for (a,b),size in demand.items():
        edge[a,gpu[a]]+=size
        edge[gpu[b],b]+=size
    bypair=Counter()
    relays=Counter()
    width=int(topo.read_text().split()[1])
    rails={v:a%width for a,v in gpu.items()}
    seen=set()
    hops=Counter()
    packets=Counter()
    cross=0
    for r in read(out/"paths.csv"):
        p=tuple(map(int,r["route"].strip(":").split(":")))
        pair=p[0],p[-1]
        check(p not in seen and p in cache[pair],"duplicate or illegal path")
        seen.add(p)
        size=int(r["bytes"])
        bypair[pair]+=size
        hops[len(p)+1]+=size
        packets[len(p)+1]+=int(r["packets"])
        cross+=int(r["cross_rail"])*size
        if len(p)==5:
            check(int(r["cross_rail"])==int(rails[p[0]]!=rails[p[2]]),"relay rail")
            relays[p[0],p[2],p[-1]]+=size
        for u,v in pairwise(p):
            edge[u,v]+=size
    check(len(seen)==sum(map(len,cache.values())),"candidate enumeration incomplete")
    if relays:
        save(out/"relays.csv",[dict(src=u,relay=c,dst=v,src_rail=rails[u],relay_rail=rails[c],
                                     dst_rail=rails[v],payload=n) for (u,c,v),n in sorted(relays.items())])
    wanted=Counter()
    for (a,b),size in demand.items():
        wanted[gpu[a],gpu[b]]+=size
    check(wanted==bypair and sum(hops.values())==expected,"payload per leaf-pair")
    check(sum(packets.values())==info["received"] and packets[6]==info["vl_changes"] and
          sum((h-1)*v for h,v in packets.items())==info["switch_hops"],"VL/forwarding count")
    wire=Counter()
    used=Counter()
    load=Counter()
    for r in read(out/"links.csv"):
        a,b=int(r["src"]),int(r["dst"])
        check(b in ports[a] and (a,b) not in used,"physical edge")
        used[a,b]=int(r["payload"])
        check(int(r["wire"])==sum(int(r[k]) for k in ("data_wire","ack","nack","cnp","pfc","feedback")),"wire conservation")
        for k in ("wire","data_wire","ack","nack","cnp","pfc","feedback"):
            wire[k]+=int(r[k])
        load[r["type"]]+=int(r["payload"])
    check(len(used)==sum(map(len,ports.values())) and used==edge,"directed payload mismatch")
    check(load["GL"]==load["LG"]==expected and load["LS"]==load["SL"]==hops[4]+2*hops[6],"amplification")
    check(wire["data_wire"]-sum(used.values())==52*(info["sent"]+info["switch_hops"]),"wire header")
    dlb=next(l for l in log.splitlines() if l.startswith("[NS3 PACKET DLB SUMMARY]"))
    transport={k:int(v) for k,v in re.findall(r"(\w+)=(\d+)",dlb)}
    check(transport["selective_credit_bytes"]==expected and transport["reordered_packets"]==info["ooo"] and
          transport["reorder_drained_bytes"]==transport["reordered_bytes"] and
          not (transport["duplicate_packets"] or transport["reorder_nacks"]),"credit/reorder accounting")
    cross_bytes=hops[4]+hops[6]
    metrics=dict(payload=expected,hop2=hops[2],hop4=hops[4],hop6=hops[6],cross_rail_bytes=cross,
                 detour_fraction=hops[6]/cross_bytes if cross_bytes else 0,
                 fabric_byte_amplification=(load["LS"]+load["SL"])/cross_bytes if cross_bytes else None,
                 reorder_fraction=info["ooo"]/info["received"],reorder_peak=transport["reorder_peak_bytes"],
                 **wire, **info)
    (out/"audit.json").write_text(json.dumps(dict(metrics=metrics,cdg=cdg),indent=2))
    return metrics


def micro(out,job):
    name,mode,flows,options=job
    demand={(a,b):n for a,b,n,t in flows}
    metrics=audit(out,out/"micro.topo",demand,(out/"run.log").read_text())
    rows=list(read(out/"fct.csv"))
    check(len(rows)==4*len(demand),"4 QP")
    fcts=[]
    for (a,b),length in demand.items():
        matches=[r for r in rows if (int(r["src"]),int(r["dst"]))==(a,b)]
        check(len(matches)==4 and all(int(r["bytes"])==length//4 for r in matches),"QP length")
        ns=max(int(r["end_ns"]) for r in matches)-min(int(r["start_ns"]) for r in matches)
        check(0<length*8/ns<=400,"injection limit")
        fcts.append(dict(src=a,dst=b,bytes=length,fct_us=ns/1000,gbps=8*length/ns))
    save(out/"flows.csv",fcts)
    ns=max(int(r["end_ns"]) for r in rows)-min(int(r["start_ns"]) for r in rows)
    paths={r["id"]:tuple(map(int,r["route"].strip(":").split(":"))) for r in read(out/"paths.csv")}
    qp=defaultdict(set)
    pieces=defaultdict(list)
    for r in read(out/"hops.csv"):
        pieces[r["uid"]].append(r)
    check(len(pieces)==metrics["received"],"all packet UIDs")
    for rows in pieces.values():
        p=paths[rows[0]["path"]]
        check(tuple(int(r["switch"]) for r in rows)==p and
              tuple(int(r["next"]) for r in rows)==(*p[1:],int(rows[0]["dst"])),"physical hops")
        for i,r in enumerate(rows):
            check((int(r["in_vl"]),int(r["out_vl"]))==
                  (3+int(len(p)==5 and i>2),3+int(len(p)==5 and i>=2)),"VL")
        qp[rows[0]["sport"]].add(p)
    if name=="single" and mode!="min_packet":
        check(max(map(len,qp.values()))==3,"same QP must spray")
    if name=="incast" and mode!="min_packet":
        check(all(int(r["bytes"])==sum(demand.values())//3 for r in read(out/"paths.csv")),
              "K4 equal path capacity")
    if name in ("direct","relay","same"):
        check(metrics["hop"+dict(direct="4",relay="6",same="2")[name]]==metrics["payload"],"specified route")
    if name=="pressure" and mode=="diffr_local_remote_packet":
        events=list(read(out/"feedback.csv"))
        first=lambda k:next(int(r["time"]) for r in events if r["event"]==k)
        gen,block,clear,reopen=map(first,("generate","block","clear","open"))
        check(gen<block<clear<reopen and any(r["event"]=="refresh" for r in events),"causality")
        check(all(int(r["age"])>=2000 for r in events if r["event"] in ("block","open")),"transit time")
        def sent(prefix,x,y):
            return sum(paths[g[0]["path"]]==prefix and x<=int(g[0]["time"])<y for g in pieces.values())
        relay=(12,17,14,19,13)
        check(sent(relay,gen,block)>0 and sent(relay,block,reopen)==0 and sent(relay,reopen,10**9)>0,"feedback gating")
        check(sent((12,17,14,21,15),block,reopen)>0 and sent((12,16,13),block,reopen)>0 and
              sent((12,18,15,20,13),block,reopen)>0,"collateral suppression")
        check(any(paths[g[0]["path"]]==relay and int(g[0]["time"])<block<int(g[-1]["time"])
                  for g in pieces.values()),"committed transit")
        check(metrics["feedback"]==metrics["notifications"]*2*64,"wire control cost")
    if name=="loss":check(metrics["expired"]>0,"expiry")
    if name=="stale":check(metrics["stale"]>0,"old notification")
    if name=="branch":
        events=list(read(out/"feedback.csv"))
        windows={}
        for event in events:
            path=paths[event["path"]]
            if event["event"]=="block":
                windows.setdefault(path,[int(event["time"]),None])
            if event["event"]=="open":
                windows[path][1]=int(event["time"])
        check({p[3] for p in windows}=={19,22} and all(p[2]==14 and p[4]==13 for p in windows),"C-B branches")
        other_forwarded=False
        for path,(start,end) in windows.items():
            for g in pieces.values():
                p=paths[g[0]["path"]]
                if start<int(g[0]["time"])<end:
                    check(p!=path,"blocked alternate used")
                    other_forwarded |= p in windows
        check(other_forwarded,"healthy sibling not demonstrated")
    return dict(case=name,mode=mode,cct_us=ns/1000,gbps=8*sum(demand.values())/ns,**metrics)
