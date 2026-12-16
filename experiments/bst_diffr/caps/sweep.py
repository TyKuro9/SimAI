"""Reuse the exact M2 / DP8 inputs and all three switch salts from scale/."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from pathlib import Path
import subprocess
import sys

from test_cap import AWARE,CAPS,EXE,ROOT
import run
from matrix import SEEDS,folder,paths,sha,graph
from verify import check

FINE=os.getenv("DIFFR_FINE")=="1"
if FINE:
    # Keep the original shortest and uncapped controls for paired comparisons.
    CAPS=(0,*range(35,66,5),100)
OUT=ROOT/"fine" if FINE else ROOT
JOBS=list(product((1024,256),CAPS,SEEDS))


def original(size,cap,seed):
    return size,"dp8",AWARE,seed


def directory(size,cap,seed):
    return ROOT/"runs"/str(size)/("uncapped" if cap==100 else f"cap{cap}")/str(seed)


def validate():
    run.build_id(EXE)
    for path,signature in json.loads((EXE.parent/"hashes.json").read_text()).items():
        check(sha(Path(path))==signature,"stale build: "+path)
    for s in (1024,256):
        topo,wl,hints=paths(s,"dp8")
        gpu,adj=graph(topo)
        check(len(gpu)==s and wl.read_text().splitlines()[-1].split()[9:11]==["ALLREDUCE","8388608"],"workload")
        for line in hints.read_text().splitlines():
            a,b,num,den=map(int,line.split())
            check(len(adj[a]&adj[b])*2*den==num,"expected R=0.5")
        for seed in SEEDS:
            old=json.loads((folder(s,"dp8",AWARE,seed)/"config.json").read_text())
            cfg=run.config((s,"dp8",AWARE,seed),EXE)
            check(all(old[k]==v for k,v in cfg.items() if k!="build"),"mismatch with previous DP8")
        print(s,sha(topo),sha(wl),flush=True)


def launch(job):
    out=directory(*job)
    if (out/"done.json").exists():
        check(json.loads((out/"config.json").read_text())==run.config(original(*job),EXE,job[1]),
              "changed configuration: "+str(job))
        print("reuse",job,flush=True)
        return 0
    out.mkdir(parents=True,exist_ok=True)
    with (out/"driver.log").open("a") as f:
        rc=subprocess.call([sys.executable,"-B",__file__,str(JOBS.index(job))],stdout=f,stderr=subprocess.STDOUT)
    print(job,rc,flush=True)
    return rc


if __name__=="__main__":
    if len(sys.argv)==2:
        job=JOBS[int(sys.argv[1])]
        run.cell(original(*job),out=directory(*job),exe=EXE,cap=job[1])
    else:
        validate()
        with ThreadPoolExecutor(int(os.getenv("DIFFR_JOBS","8"))) as pool:
            results=list(pool.map(launch,JOBS))
        check(not any(results),"failed job; see per-cell driver.log")
