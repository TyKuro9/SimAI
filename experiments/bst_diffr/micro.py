"""Four leaves, one private spine per unordered pair. No PP, NVLS, PXN or TP."""
import csv
from itertools import combinations
import json
import os
from pathlib import Path
import subprocess
import sys
from build import EXE, HERE, build

sys.path.insert(0,str(HERE.parents[1]/"scripts"))
import run_ns3_ecmp_spray_256 as runner

MIN, STATIC, LOCAL, REMOTE = "min_packet","detour_static","diffr_local_packet","diffr_local_remote_packet"
MIB=2**20
ROOT=HERE/"micro"
SEED=1804011


def topology(branch=False):
    edges=[(i,12+i//3) for i in range(12)]
    for s,pair in enumerate(combinations(range(12,16),2),16):
        edges.extend((leaf,s) for leaf in pair)
    if branch:
        edges.extend([(13,22),(14,22)])
    nodes=22+int(branch)
    return f"{nodes} 1 0 {nodes-12} {len(edges)} H100\n"+" ".join(map(str,range(12,nodes)))+"\n"+"".join(
        f"{a} {b} 400Gbps 1000ns 0\n" for a,b in edges)


def jobs():
    a=[(0,3,4*MIB,1000)]
    q=[(i,3+i,8*MIB,1000) for i in range(3)]
    uniform=[(3*i+k-1,3*((i+k)%4)+k-1,4*MIB,1000) for i in range(4) for k in (1,2,3)]
    remote=[(0,5,16*MIB,1000),(6,3,3*MIB,20000),(7,4,3*MIB,20000),(1,9,16*MIB,1000)]
    yield "direct",STATIC,a,{"FIXED_RELAY":0}
    yield "relay",STATIC,a,{"FIXED_RELAY":14}
    yield "same",REMOTE,[(0,1,MIB,1000)],{}
    yield "zero",REMOTE,q,{"TQ":0}
    for mode in (MIN,STATIC,LOCAL,REMOTE):
        yield "incast",mode,q,{}
        if mode!=STATIC:
            yield "single",mode,a,{}
            yield "uniform",mode,uniform,{}
    for mode in (LOCAL,REMOTE):
        yield "pressure",mode,remote,{"TQ":36000,"LOW":9000,"BACKGROUND":14}
    yield "branch",REMOTE,remote,{"TQ":36000,"LOW":9000,"BACKGROUND":14}
    for i,case in enumerate(("stale","loss"),1):
        yield case,REMOTE,remote,{"TQ":36000,"LOW":9000,"BACKGROUND":14,"TEST_NOTICE":i}
    yield "duplex",REMOTE,q+[(b,a,n,t) for a,b,n,t in q],{}


def run(job):
    name,mode,flows,options=job
    out=ROOT/name/mode
    out.mkdir(exist_ok=True,parents=True)
    (out/"micro.topo").write_text(topology(name=="branch"))
    (out/"flows").write_text("".join("%d %d %d %d\n"%f for f in flows))
    runner.write_config(out,buffer_size_mib=128)
    cfg=dict(MODE=mode,RAILS=1,SEED=SEED,DIR=out,TQ=800000,LOW=400000)
    cfg.update(options)
    env={k:v for k,v in os.environ.items() if not k.startswith(("AS_","MIX_COLLISION"))}
    env.update(AS_NS3_ROUTING_POLICY="spray_switch_dlb",AS_PXN_POLICY="off",
        AS_PP_PROBE_SWITCH_SALT=str(SEED),AS_NS3_PACKET_DLB_SELECTIVE_CREDIT="1",
        AS_NS3_SWITCH_DLB_LANE_WORKERS="4",AS_NS3_SWITCH_DLB_LANE_CHUNKS="4",
        AS_NS3_ROUTING_HASH_SEED="1",AS_NS3_ROUTING_STATS="1")
    env.update({"AS_DIFFR_"+k:str(v) for k,v in cfg.items()})
    (out/"config.json").write_text(json.dumps({k:v for k,v in env.items() if k.startswith("AS_")},indent=2))
    with (out/"run.log").open("w") as log:
        subprocess.run([EXE,"micro","micro.topo","ns3.conf","flows"],env=env,cwd=out,
                       stdout=log,stderr=subprocess.STDOUT,check=True,timeout=120)
    print(name,mode,(out/"counters.csv").read_text().splitlines()[-1],flush=True)


def verify_all():
    from verify import micro, save, check, fabric_cdg
    from vl_test import test
    test()
    rows=[micro(ROOT/j[0]/j[1],j) for j in jobs()]
    a,b=ROOT/"zero"/REMOTE,ROOT/"incast"/MIN
    for name in ("fct","links","paths","buffers","windows","counters"):
        check((a/(name+".csv")).read_bytes()==(b/(name+".csv")).read_bytes(),"tq=0 "+name)
    def gbps(mode):
        return next(r["gbps"] for r in rows if r["case"]=="incast" and r["mode"]==mode)
    check(gbps(MIN)<=400 and 900<gbps(STATIC)<=1200,"independent capacity")
    save(ROOT/"summary.csv",rows)
    from resources import audit
    save(ROOT/"resources.csv",[dict(case=j[0],mode=j[1],**audit(ROOT/j[0]/j[1])) for j in jobs()])
    save(ROOT/"dependencies.csv",[dict(case=name,**fabric_cdg(ROOT/name/REMOTE/"micro.topo"))
                                  for name in ("pressure","branch")])
    (ROOT/"binary.json").write_bytes((EXE.parent/"hashes.json").read_bytes())
    print("Verified",len(rows),"cases")


if __name__=="__main__":
    build()
    for j in jobs():
        if len(sys.argv)==1 or j[0] in sys.argv[1:]:
            run(j)
    if len(sys.argv)==1:
        verify_all()
