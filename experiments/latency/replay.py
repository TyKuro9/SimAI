"""A2A/variable row replay with explicit receiver-triggered PXN forwarding."""
from collections import Counter,defaultdict
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from pathlib import Path
from statistics import mean
import csv,json,os,subprocess,sys,time
from fabric import base,check,NAMES,ROOT,sha,SEEDS,MIB,write_csv,load
from batch import runner,POLICIES

BIN=ROOT/"build/a2a"
def run(j):
    s,n,pat,route,seed,order=j
    pxn=pat=="pxn"
    width=int(route[1:])
    topo=base(s)/(n+".topo")
    pairs=base(s)/f"{'cross' if pxn else pat}_{order}.pairs"
    out=ROOT/"runs"/str(s)/"a2a"/order/pat/route/str(seed)/n
    out.mkdir(exist_ok=True,parents=True)
    inputs=[tuple(map(int,l.split())) for l in pairs.read_text().splitlines()]
    check(len(inputs)==7*s and len({(a,b) for a,b,_ in inputs})==7*s,"pairs")
    config=dict(size=s,name=n,pattern=pat,route=route,seed=seed,placement=order,topo=sha(topo),
                workload=sha(pairs),binary=sha(BIN))
    meta=out/"meta.json"
    if meta.exists():
        check(json.loads(meta.read_text())==config and (out/"verified.json").exists(),"check partial "+str(out))
        return json.loads((out/"verified.json").read_text())
    with meta.open("x") as f:json.dump(config,f,indent=2)
    row=dict(size=s,topology=n,pattern=pat,route=route,seed=seed,placement=order,requested=len(inputs),
             status="infeasible",time_ms=None,local_MiB=0,remote_MiB=0,remote_qps=0,local_qps=0,mean_local_us=None)
    if n=="RO" and pat in ("cross","hot"):
        adj=load(s,n)
        check(all(a%8!=b%8 and not adj[next(iter(adj[a]))].keys()&adj[next(iter(adj[b]))].keys()
                  for a,b,_ in inputs),"unexpected reachable RO pair")
    else:
        runner.write_config(out,buffer_size_mib=128)
        env={k:v for k,v in os.environ.items() if not k.startswith(("AS_","MIX_COLLISION_"))}
        check(route.startswith("E") and width in (1,2,4,8,16,32),"expected ECMP QP split")
        env.update(AS_PP_PROBE_SWITCH_SALT=str(seed),AS_NS3_ROUTING_POLICY="ecmp" if width==1 else "spray",
                   AS_NS3_ROUTING_STATS="1",AS_NS3_ROUTING_AUDIT="1",AS_NS3_SPRAY_WIDTH=str(width),
                   AS_NS3_ROUTE_CHOICE_FILE=str(out/"route_choices.csv"),AS_NS3_ROUTE_CHOICE_DUMP_INTERVAL_MS="0")
        (out/"env.json").write_text(json.dumps({k:v for k,v in env.items() if k.startswith("AS_")}))
        with (out/"run.log").open("w") as f:
            subprocess.run([BIN,topo,"ns3.conf",pairs,str(width),str(int(pxn))],cwd=out,env=env,
                           stdout=f,stderr=subprocess.STDOUT,check=True,timeout=7200)
        check(f"salt={seed} scaleout=" in (out/"run.log").read_text(),"salt")
        legs=defaultdict(list)
        with (out/"arrivals.csv").open() as f:
            for rec in csv.DictReader(f):
                k,local,a,b,p,v,t,e=map(int,rec.values())
                src,dst,num=inputs[k]
                mid=src//8*8+dst%8 if pxn else src
                check((a,b)==((src,mid) if local else (mid,dst)) and 1000<=t<e,"leg mismatch")
                legs[k,local].append((p,v,t,e))
        finish=0
        waits=[]
        local_volume=remote_volume=0
        for i,(a,b,num) in enumerate(inputs):
            remote=legs.pop((i,0))
            check(len(remote)==width==len({p for p,v,t,e in remote})
                  and sum(v for p,v,t,e in remote)==num and all(abs(v-num/width)<1 for p,v,t,e in remote),"fanout")
            ready=1000
            if pxn:
                ((_,v,t,ready),)=legs.pop((i,1))
                check(v==num and t==1000,"NV bytes")
                local_volume+=v
                waits.append(ready-t)
            check(all(t==ready for p,v,t,e in remote),"dependency")
            remote_volume+=num
            finish=max(finish,max(e for p,v,t,e in remote))
        check(not legs and remote_volume==s*56*MIB,"missing demand")
        row.update(status="verified",time_ms=(finish-1000)/1e6,remote_MiB=remote_volume/MIB,
                   local_MiB=local_volume/MIB,remote_qps=len(inputs)*width,local_qps=len(waits),
                   mean_local_us=mean(waits)/1000 if waits else 0)
    (out/"verified.json").write_text(json.dumps(row,indent=2))
    print(j,row["status"],row["time_ms"],flush=True)
    return row

if __name__=="__main__":
    for p,digest in json.loads((BIN.parent/"matrix_hashes.json").read_text()).items():
        check(sha(Path(p))==digest,"source changed")
    jobs=list(product((256,),NAMES,("same","cross","pxn"),("E1","E4"),SEEDS[:1],("PP-first",)))
    mode=sys.argv[1] if len(sys.argv)>1 else "all"
    probes=[j for j in jobs if j[1:4] in (("RO","pxn","E4"),("Mix","cross","E1"))]
    if mode=="probe": jobs=probes
    elif mode=="rest": jobs=[j for j in jobs if j not in probes]
    elif mode=="module":
        jobs=list(product((576,),("Mix","MixFull","ROFT"),("same","cross","pxn"),("E1","E4"),SEEDS[:1],("PP-first",)))
    elif mode=="hot": jobs=list(product((256,),NAMES,("hot",),("E1","E4"),SEEDS[:1],("PP-first",)))
    elif mode=="qp": jobs=list(product((256,),("Mix",),("cross",),("E1","E2","E4","E8","E16","E32"),SEEDS,("PP-first",)))
    elif mode!="all": raise SystemExit("replay.py: all | probe | rest | hot | qp | module")
    with ThreadPoolExecutor(int(os.getenv("LAT_JOBS",12))) as pool:
        results=list(pool.map(run,jobs))
    write_csv(ROOT/("a2a_256.csv" if mode=="all" else mode+".csv"),results)
