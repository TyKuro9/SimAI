"""Launch one single-thread SimAI process per cell; never reuse mismatched inputs."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
from pathlib import Path
from itertools import product
from fabric import ROOT,REPO,NAMES,SEEDS,sha,base,check,audit

sys.path.insert(0,str(REPO/"scripts"))
import run_ns3_ecmp_spray_256 as runner

EXE=ROOT/"build/bst"
# "spray" splits into QPs only. Switches and source NIC still use ECMP.
POLICIES={"E1":"ecmp","E4":"spray","A4":"spray_path","D4":"spray_switch_dlb","X1":"ecmp","X4":"spray"}
def target(size,name,work,route,seed):
    return ROOT/"runs"/str(size)/work/route/str(seed)/name/POLICIES[route]

def launch(size,name,work,route,seed):
    for key in list(os.environ):
        if key.startswith(("AS_","MIX_COLLISION_")): del os.environ[key]
    workload,_,placement=work.partition("_")
    topo=base(size)/(name+("_"+placement if placement else "")+".topo")
    wl=base(size)/(workload+".txt")
    policy=POLICIES[route]
    out=target(size,name,work,route,seed)
    wp=1 if route in ("E1","X1") else 4
    flags=["--binary",str(EXE),"--workload",str(wl),"--threads","1","--output-dir",str(out.parents[1]),
           "--policies",policy,"--spray-width",str(wp),"--switch-dlb-lane-workers",str(wp),
           "--switch-dlb-lane-chunks",str(wp),"--switch-dlb-lane-worker-min-mib","0",
           "--pxn-policy","off","--buffer-size-mib","128","--timeout","14400"]
    args=runner.build_parser().parse_args(flags)
    args.extra_env=dict(AS_PP_PROBE_SWITCH_SALT=str(seed),AS_REPEAT_LAYER_CACHE="0",AS_PP_NETWORK_ABLATION="none",
                        AS_NS3_ROUTING_AUDIT="1",AS_NS3_STATIC_ENDPOINT_HASH="0")
    if work.startswith("pp"):
        args.extra_env["AS_PP_TRACE"]="1"
    if route.startswith("X"):
        check(name=="ZCube","cross route requires ZCube")
        args.extra_env.update(AS_NS3_ZCUBE_CROSS_ECMP="1",AS_NS3_ROUTING_HASH_SEED=str(seed))
    runner.TOPOLOGIES[name]=topo
    cfg=dict(size=size,name=name,work=work,route=route,seed=seed,flags=flags,env=args.extra_env,
             topology=sha(topo),workload=sha(wl),binary=sha(EXE))
    meta=out.parent/"config.json"
    out.parent.mkdir(exist_ok=True,parents=True)
    if meta.exists():
        saved=json.loads(meta.read_text())
        # The initial native pilot predates the opt-in ZCube endpoint tag.
        if size==256 and work=="dp64" and route in ("E1","E4") and seed==SEEDS[0] and saved["binary"]!=cfg["binary"]:
            old=ROOT.parent/"bst_diffr/caps/build/bst"
            check(saved["binary"]==sha(old),"unknown pilot build")
            cfg["binary"]=saved["binary"]
            cfg["flags"][1]=str(old)
        check(saved==cfg and (out.parent/"ok.json").exists(),"incomplete or changed "+str(out))
        return
    with meta.open("x") as f: json.dump(cfg,f,indent=2)
    result=runner.run_one(args,name,policy)
    (out.parent/"runner.json").write_text(json.dumps(result,indent=2))
    check(result["status"]=="success",str(result))
    (out.parent/"ok.json").write_text(json.dumps(dict(time=result["jct"])))

def worker(j):
    d=target(*j)
    d.parent.mkdir(parents=True,exist_ok=True)
    with (d.parent/"driver.log").open("a") as f:
        rc=subprocess.call([sys.executable,"-B",__file__,"cell",*map(str,j)],stdout=f,stderr=subprocess.STDOUT)
    print(j,rc,flush=True)
    return rc

def execute(jobs):
    for file,digest in json.loads((EXE.parent/"hashes.json").read_text()).items():
        check(sha(Path(file))==digest,"build drift: "+file)
    for s,n in {(j[0],j[1]) for j in jobs}: audit(s,n)
    with ThreadPoolExecutor(int(os.getenv("LAT_JOBS",10))) as pool:
        rc=list(pool.map(worker,jobs))
    check(not any(rc),"inspect driver.log")

if __name__=="__main__":
    if sys.argv[1:2]==["cell"]:
        _,_,size,name,work,route,seed=sys.argv
        launch(int(size),name,work,route,int(seed))
    elif sys.argv[1:]==["pilot"]:
        execute(list(product((256,),NAMES,("dp64",),("E1","E4"),SEEDS[:1])))
    elif sys.argv[1:]==["cross"]:
        execute(list(product((256,),("ZCube",),("dp64",),("X1","X4"),SEEDS[:1])))
    elif sys.argv[1:]==["pp"]:
        execute(list(product((256,),NAMES,("pp8",),("E1","E4"),SEEDS[:1])))
    elif sys.argv[1:]==["576"]:
        execute(list(product((576,),("Mix","MixFull","ROFT","HPN","RO","ZCube"),("dp64",),("E1","E4"),SEEDS[:1]))+
                list(product((576,),("ZCube",),("dp64",),("X1","X4"),SEEDS[:1])))
    else:
        raise SystemExit("use: batch.py pilot | cross | pp | 576")
