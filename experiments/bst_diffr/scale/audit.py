"""Reconcile every QP/flow, physical edge, and the routing gate independently."""
from collections import Counter, defaultdict
from fractions import Fraction
from concurrent.futures import ProcessPoolExecutor
import json
import re
import sys
import time
import numpy as np

from run import config, data_dir, EXE
from matrix import ROOT, JOBS, paths, folder, is_dp, AWARE, MIN, graph, demands
from verify import audit, check, read, save
from results import fct
import resources


def replay(run,d):
    bypair=defaultdict(list)
    ports=set()
    for row in read(run/"fct.csv"):
        a,b,p,n,start,end=map(int,row.values())
        check(p not in ports and d[a,b]==n*4 and start==1000 and start<end,"replay QP")
        ports.add(p)
        bypair[a,b].append(end-start)
    check(set(bypair)==set(d) and all(len(v)==4 for v in bypair.values()),"missing or duplicate flows")
    rows=[dict(src=a,dst=b,bytes=d[a,b],fct_us=max(xs)/1000) for (a,b),xs in sorted(bypair.items())]
    save(run/"flows.csv",rows)
    return [v["fct_us"] for v in rows]


def timing(job,run,d,log):
    size,name,mode,seed=job
    if is_dp(name):
        accounting,=[l for l in log.splitlines() if l.startswith("[NS3 flow accounting]")]
        routing,=[l for l in log.splitlines() if l.startswith("[NS3 ROUTING SUMMARY]")]
        end={k:int(v) for k,v in re.findall(r"(\w+)=(\d+)",accounting+" "+routing)}
        for key in ("receiver_notifications","sender_callbacks","receiver_callbacks","fabric_legs"):
            check(end[key]==size*30,key)
        check(all(end[k]==0 for k in ("sender_active","receiver_active","receiver_waiting","recv_pending",
              "expected_pending","pending_contexts","pending_dynamic_plans","pending_send_callbacks",
              "pending_recv_callbacks")),"drain")
        check("[PXN SUMMARY] policy=off split=0" in log and end["fabric_bytes"]==sum(d.values())
              and end["subflows"]==size*120,"PXN/bytes")
        stats=fct(run,run,log,d)
        dur=[int(v["duration_ns"])/1000 for v in read(run/"steps.csv")]
        cct=stats["dp_ms"]
        tail=stats["tail"]
    else:
        dur=replay(run,d)
        cct=max(dur)/1000
        tail=None
    tx=Counter()
    for (a,b),v in d.items(): tx[a]+=v
    rate=8*max(tx.values())/1e6/cct
    check(rate<=400,"NIC useful rate")
    return dict(ms=cct,ring_tail=tail,send_p50_us=float(np.median(dur)),send_p99_us=float(np.percentile(dur,99)),
                send_max_us=max(dur),goodput_gbps=rate,qp_count=4*len(dur))


def gates(run,d,topo,x,mode):
    prefer=pressure=deficit=0
    if mode==MIN: check(not x["hop6"],"unexpected detour")
    if mode==AWARE:
        gpu,ports=graph(topo)
        vol=Counter()
        total=Counter()
        for (a,b),v in d.items(): total[a]+=v
        for (a,b),v in d.items():
            if gpu[a]!=gpu[b]: vol[gpu[a],gpu[b]]+=Fraction(v,total[a])
        usage=Counter()
        via=Counter()
        for r in read(run/"paths.csv"):
            p=tuple(map(int,r["route"].strip(":").split(":")))
            if len(p)>1: usage[p[0],p[-1]]+=int(r["packets"])
            if len(p)==5: via[p[0],p[-1]]+=int(r["packets"])
        for r in read(run/"gates.csv"):
            a,b,g,num,den,n,c,h=map(int,r.values())
            q=vol.pop((a,b))
            check(Fraction(num,den)==q and g==len(ports[a]&ports[b]),"gate inputs")
            check(n+c+h==usage[a,b] and (n+c==0 if q>g else h==0) and via[a,b]<=c+h,"gate accounting")
            prefer+=n
            pressure+=c
            deficit+=h
        check(not vol,"missing gate")
    return dict(prefer=prefer,pressure=pressure,deficit=deficit)


def analyze(job,*,out=None,exe=EXE,cap=None):
    out=out or folder(*job)
    run=data_dir(job,out)
    size,name,mode,seed=job
    check((out/"done.json").exists() and json.loads((out/"config.json").read_text())==config(job,exe,cap),"config drift")
    topo,wl,hints=paths(size,name)
    d=demands(size,name)
    log=(run/"run.log").read_text()
    check(f"salt={seed} scaleout={topo.read_text().split()[3]}" in log and "Drop: queue" not in log,"seed/drop")
    tm=timing(job,run,d,log)
    x=audit(run,topo,d,log)
    gate=gates(run,d,topo,x,mode)
    res=resources.audit(run,config_path=out/"config.json")
    stage=dict(size=size,name=name,mode=mode,seed=seed,**tm,**x,**gate,**res)
    if cap is not None: stage["detour_cap_pct"]=cap
    (out/"verified.json").write_text(json.dumps(stage,indent=2))
    return stage


def batch(watch,force):
    remaining=set(JOBS)
    with ProcessPoolExecutor(5) as pool:
        while remaining:
            ready=[j for j in JOBS if j in remaining and (folder(*j)/"done.json").exists()]
            todo=[j for j in ready if force or not (folder(*j)/"verified.json").exists()]
            for j,v in zip(todo,pool.map(analyze,todo)):
                print(j,round(v["ms"],6),flush=True)
            remaining.difference_update(ready)
            if not watch: break
            if remaining:
                check(not any((folder(*j)/"driver.log").exists() and "Traceback" in (folder(*j)/"driver.log").read_text()
                              for j in remaining),"a run failed")
                time.sleep(10)
    print(len(JOBS)-len(remaining),"verified",flush=True)

if __name__=="__main__":
    batch("watch" in sys.argv,"force" in sys.argv)
