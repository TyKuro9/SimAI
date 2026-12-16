"""Import the user-supplied kit. Do not reuse the preliminary run IDs."""
import csv, hashlib, json, os, sys, subprocess
from collections import defaultdict,Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from pathlib import Path
HERE=Path(__file__).resolve().parent
SRC=HERE/"source"
sys.path.insert(0,str(HERE.parent))
from fabric import check,sha,write_csv,ROOT,REPO,MIB,load
from batch import runner
check(sha(SRC/"paths.py")=="bd7c21beacf264481b76d9bdcc808710619f1c26aa95907957cdcb10a2f77155","unreviewed paths")
from source.paths import Paths,choose,proxy

def read(p):
    with p.open() as f: return list(csv.DictReader(f))

def digest(x):
    return hashlib.sha256(json.dumps(x,sort_keys=True,separators=(",",":")).encode()).hexdigest()

def wiring(s,n):
    rec=next(x for x in read(SRC/"topologies/summary.csv") if int(x["gpu"])==s and x["topology"]==n)
    a=s+s//8
    b=a+int(rec["leaf_A"])
    end=b+int(rec["spine_B"])
    ids={"G":0,"L":a,"A":a,"B":b,"S":b}
    def number(x): return ids[x[0]]+int(x[1:])
    edges=[(number(x["src"]),number(x["dst"]),int(x["Gbps"])) for x in read(SRC/f"topologies/{s}_{n}.csv")]
    check(len(set(edges))==len(edges)==int(rec["GL"])+int(rec["LS"]),"edge count")
    return rec,a,b,end,edges,number

def render(s,n,file,physical=None):
    rec,a,b,end,edges,number=wiring(s,n)
    physical=physical if physical is not None else list(range(s))
    check(sorted(physical)==list(range(s)),"permutation")
    inverse={v:i for i,v in enumerate(physical)}
    rows=[f"{end} 8 {s//8} {end-a} {s+len(edges)} H100"," ".join(map(str,range(s,end)))]
    rows.extend(f"{u} {s+u//8} 1600Gbps 25ns 0" for u in range(s))
    rows.extend(f"{inverse.get(u,u)} {v} {c}Gbps 1us 0" for u,v,c in edges)
    file.write_text("\n".join(rows)+"\n")
    peers=defaultdict(lambda:[-1])
    for l in rows[2:]:
        u,v=map(int,l.split()[:2])
        peers[u].append(v)
        peers[v].append(u)
    return number,peers

def verify():
    for line in (SRC/"checksums.sha256").read_text().splitlines():
        h,f=line.split()
        check(sha(SRC/f)==h,"kit checksum: "+f)
    runs=read(SRC/"runs.csv")
    ids={x["run_id"]:x for x in runs}
    check(len(runs)==len(ids)==5415 and all(x["reference_id"] in ids for x in runs),"matrix")
    for f,count in [("quick10",10),("pilot",68)]:
        subset=read(SRC/f"{f}.csv")
        check(len(subset)==count and all(ids[r["run_id"]]==r for r in subset),"bad subset")
    check(set(x["seed"] for x in runs)=={"17","37","59","83","109"},"seeds")
    out=HERE/"topologies"
    out.mkdir(exist_ok=True)
    stats=[]
    for rec in read(SRC/"topologies/summary.csv"):
        s,n=int(rec["gpu"]),rec["topology"]
        _,a,b,end,edges,number=wiring(s,n)
        path=out/f"{s}_{n}.topo"
        render(s,n,path)
        ga=defaultdict(dict)
        for l in path.read_text().splitlines()[2+s:]:
            u,v,c,*_=l.split()
            u,v=int(u),int(v)
            check(v not in ga[u],"parallel link")
            ga[u][v]=ga[v][u]=int(c[:-4])
        check(all(sum(ga[g].values())==400 for g in range(s)),"NIC")
        for u in range(a,end):
            cap=int(rec["leaf_A_cap_Gbps" if u<b else "spine_B_cap_Gbps"])
            down=sum(c for v,c in ga[u].items() if v<s)
            used=sum(ga[u].values())
            check(0<used<=cap and (2*down==used if u<b or n=="ZCube" else down==0),"switch capacity")
        old=load(s,n)
        def renumber(u):
            if n=="HPN" and a<=u<b:
                q,k=divmod(u-a,16)
                return a+16*q+k//2+8*(k%2)
            return u
        delta=sum(old[renumber(u)].get(renumber(v))!=c for u,v,c in edges)
        stats.append(dict(gpu=s,name=n,previous_edges_differ_after_hpn_relabel=delta,
                          edge_hash=sha(SRC/f"topologies/{s}_{n}.csv"),topo_hash=sha(path)))
    write_csv(HERE/"topology_check.csv",stats)
    print(Counter(r["stage"] for r in runs), "wiring differences",[(r["gpu"],r["name"],r["previous_edges_differ_after_hpn_relabel"]) for r in stats if r["previous_edges_differ_after_hpn_relabel"]])

def spec(r):
    s=int(r["gpu"])
    return s,r["topology"],r["workload"],json.loads((SRC/r["profile_file"]).read_text())[r["workload"]],json.loads((SRC/r["mapping_file"]).read_text())

def cell_dir(r):
    return HERE/("scale_checks" if "divisor" in r else "cells")/r["run_id"]

def payload(r,p,field):
    n,rem=divmod(p[field]*MIB,r.get("divisor",1))
    check(n>0 and not rem,"nonintegral payload")
    if "divisor" in r:
        p["scaled_bytes"]=n
    return n

def dp_jobs(r):
    s,n,w,p,groups=spec(r)
    width=int(r["route"][1:])
    size=payload(r,p,"input_MiB_per_gpu")
    check(size%(2*p["group_size"])==0,"needs remainder-aware BF16 driver")
    for gi,team in enumerate(groups):
        for i,u in enumerate(team):
            check(u==gi+16*i,"non-native mapping")
            for k in range(p["steps"]):
                yield u,team[(i+1)%len(team)],10000+width*k,f"{w}:0:{gi}:{k}:{i}",size//len(team),gi

def prepare(r,work,physical=None,*,backend=HERE):
    s,n,w,p,groups=spec(r)
    d=backend/cell_dir(r).relative_to(HERE)
    d.mkdir(exist_ok=True,parents=True)
    number,peers=render(s,n,d/"network.topo",physical)
    inverse={v:i for i,v in enumerate(physical or range(s))}
    ps=Paths(s,n)
    width=int(r["route"][1:])
    check(r["route"].startswith("E"),"fixed routing only")
    with (d/"ports.txt").open("w") as f:
        for a,b,first,msg,num,gi in work:
            bundles=ps.bundles(a,b)
            check(bundles and num>=width,"unreachable or empty QP")
            tx,rx=Counter(),Counter()
            u,v=inverse[a],inverse[b]
            for i in range(width):
                via=choose(bundles,r["route"],int(r["seed"]),msg,i)
                tx[via[0]]+=1
                rx[via[-1]]+=1
                path=[u,*map(number,via),v]
                for x,y in zip(path,path[1:]):
                    f.write(f"{u} {v} {first+i} {x} {peers[x].index(y)}\n")
            if len(bundles)==2 and width>1:
                check(sorted(tx.values())==sorted(rx.values())==[width//2]*2,"unbalanced ports")
    ps.segment.cache_clear()
    (d/"plan.json").write_text(json.dumps(r,indent=2))
    return d

def launch(r,d,workload,*,backend=HERE,environment=None):
    name,route=r["topology"],r["route"]
    policy="ecmp" if route=="E1" else "spray"
    for key in list(os.environ):
        if key.startswith(("AS_","MIX_COLLISION_")):del os.environ[key]
    runner.TOPOLOGIES[name]=d/"network.topo"
    out=d/"real"
    args=runner.build_parser().parse_args(["--binary",str(backend/"build/bst"),"--workload",str(workload),
        "--threads","1","--output-dir",str(out),"--policies",policy,"--spray-width",route[1:],
        "--pxn-policy","off","--buffer-size-mib","128","--timeout","7200"])
    args.extra_env=dict(AS_AIDC_ROUTES=str(d/"ports.txt"),AS_PP_PROBE_SWITCH_SALT=r["seed"],
                        AS_NS3_ROUTING_AUDIT="1",AS_REPEAT_LAYER_CACHE="0",AS_PP_TRACE="1")
    args.extra_env.update(environment or {})
    result=runner.run_one(args,name,policy)
    (out/"runner.json").write_text(json.dumps(result,indent=2))
    check(result["status"]=="success",str(result["status"]))
    return out/name/policy

def run(r):
    d=HERE/"cells"/r["run_id"]
    check(not (d/"real").exists(),"occupied")
    d=prepare(r,dp_jobs(r))
    launch(r,d,ROOT/f'inputs/{r["gpu"]}/{r["workload"].lower()}.txt')

def worker(r):
    d=HERE/"cells"/r["run_id"]
    d.mkdir(parents=True,exist_ok=True)
    with (d/"driver.log").open("a") as f:
        rc=subprocess.call([sys.executable,"-B",__file__,"one",r["run_id"]],stdout=f,stderr=subprocess.STDOUT)
    print(r["run_id"],rc,flush=True)
    return rc

def execute(jobs):
    for k,h in json.loads((HERE/"build/hashes.json").read_text()).items():
        check(sha(Path(k))==h,"stale build: "+k)
    with ThreadPoolExecutor(int(os.environ.get("LAT_JOBS",10))) as pool:
        check(not any(list(pool.map(worker,jobs))),"inspect driver.log")

def dp_panel():
    return [r for r in read(SRC/"runs.csv") if r["gpu"]=="256" and r["workload"]=="DP64"
            and r["placement"]=="P0" and r["route"] in ("E1","E4")]

if __name__=="__main__":
    if sys.argv[1:]==["verify"]: verify()
    elif sys.argv[1:]==["quick"]: execute(read(SRC/"quick10.csv"))
    elif sys.argv[1:]==["paired"]:
        check(all((HERE/"cells"/r["run_id"]/"metrics.json").exists() for r in read(SRC/"quick10.csv")),"quick10")
        execute([r for r in dp_panel() if r["seed"]!="17"])
    elif sys.argv[1:2]==["one"]: run(next(r for r in read(SRC/"runs.csv") if r["run_id"]==sys.argv[2]))
    else: raise SystemExit("verify | quick | paired | one RUN_ID")
