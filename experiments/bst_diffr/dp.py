"""Only DP16, 30 steps, 4 QPs per send. See README for independent audit."""
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
import hashlib
import json
import os
import subprocess
import sys
from itertools import product

from micro import MIN, LOCAL, REMOTE, ROOT as MICRO, EXE, HERE, runner
from verify import graph, read, check

STUDY=HERE.parent/"pp_modeling/mixed256_dp16_pp2_rank_order/radix16/placement_study"
BASE=STUDY/"inputs"
CAP=STUDY/"qp_sensitivity/capacity_precheck"
WL=BASE/"dp64.txt"
ROOT=HERE/"dp"
CASES={"M2_R2_C":(CAP/"M2_R2_C.topo",2,4),"M1_R4_C":(CAP/"M1_R4_C.topo",6,4),
       "Mix256_A":(BASE/"A.topo",8,1)}
SEEDS=(1804011,1804051,1804099)
JOBS=list(product(CASES,(MIN,LOCAL,REMOTE),SEEDS))
POL="spray_switch_dlb"
DEMAND={(g,(g+16)%256):120*2**20 for g in range(256)}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate():
    check((MICRO/"binary.json").read_bytes()==(EXE.parent/"hashes.json").read_bytes(),"run micro.py first")
    from pathlib import Path
    for path,signature in json.loads((MICRO/"binary.json").read_text()).items():
        check(sha(Path(path))==signature,"binary or audited source changed: "+path)
    for case,(topo,g,q) in CASES.items():
        c,=[r for r in read(CAP/"intact_qp_bounds.csv") if r["width"]=="4" and
            r["fabric"]+"_"+r["placement"]==case]
        check(sha(topo)==c["topology_sha"],"historical placement changed")
        gpu,port=graph(topo)
        check(all(len({x%8 for x in gpu if gpu[x]==l})==1 for l in set(gpu.values())),"rail aligned")
        counts=Counter((gpu[a],gpu[b]) for a,b in DEMAND if gpu[a]!=gpu[b])
        check(set(counts.values())=={q} and {len(port[u]&port[v]) for u,v in counts}=={g},"g/q mismatch")
        print(case,len(counts),g,q,flush=True)
    check(WL.read_text().splitlines()[-1].split()[9:11]==["ALLREDUCE","67108864"],"DP operand")


def folder(case,mode,seed):
    return ROOT/case/mode/str(seed)


def cell(case,mode,seed):
    topo,g,q=CASES[case]
    out=folder(case,mode,seed)
    flags=["--binary",str(EXE),"--workload",str(WL),"--topologies","MixStudy",
           "--output-dir",str(out),"--policies",POL,"--threads","1","--spray-width","4",
           "--switch-dlb-lane-workers","4","--switch-dlb-lane-chunks","4",
           "--switch-dlb-lane-worker-min-mib","0","--pxn-policy","off","--buffer-size-mib","128",
           "--timeout","7200","--fct-only","--fct-idle-grace-seconds","180"]
    for k in list(os.environ):
        if k.startswith(("AS_","MIX_COLLISION_")):os.environ.pop(k)
    runner.TOPOLOGIES["MixStudy"]=topo
    args=runner.build_parser().parse_args(flags)
    args.extra_env=dict(AS_PP_PROBE_SWITCH_SALT=str(seed),AS_REPEAT_LAYER_CACHE="0",AS_PP_NETWORK_ABLATION="none",
        AS_PP_TRACE="0",AS_NS3_STATIC_ENDPOINT_HASH="0",AS_NS3_ROUTING_HASH_SEED="1",AS_NS3_ROUTING_AUDIT="0",
        AS_DIFFR_MODE=mode,AS_DIFFR_DIR=str(out),AS_DIFFR_SEED=str(seed),AS_DIFFR_TQ="800000",
        AS_DIFFR_LOW="400000",AS_DIFFR_SAMPLE_NS="5000",AS_DIFFR_SCOPE="all_legal",AS_DIFFR_QUEUE="sum",
        AS_DIFFR_VL1="3",AS_DIFFR_VL2="4",AS_DIFFR_CTRL_BYTES="64",AS_DIFFR_RECOVERY_NS="1000",
        AS_DIFFR_REFRESH_NS="10000",AS_DIFFR_TTL_NS="40000")
    config=dict(case=case,g=g,q=q,flags=flags,env=args.extra_env,topology=sha(topo),workload=sha(WL),
                build=sha(EXE.parent/"hashes.json"))
    conf=out/"config.json"
    if conf.exists():
        check(json.loads(conf.read_text())==config and (out/"done.json").exists(),"drift or partial; inspect before retry")
        return
    conf.write_text(json.dumps(config,indent=2))
    row=runner.run_one(args,"MixStudy",POL)
    (out/"runner.json").write_text(json.dumps(row,indent=2))
    check(row["status"]=="success" and (out/"counters.csv").is_file(),str(row))
    (out/"done.json").write_text(json.dumps({"status":"complete","mode":mode}))


def launch(job):
    out=folder(*job)
    out.mkdir(parents=True,exist_ok=True)
    with (out/"driver.log").open("a") as f:
        proc=subprocess.run([sys.executable,"-B",__file__,*map(str,job)],stdout=f,stderr=subprocess.STDOUT)
    print(job,proc.returncode,flush=True)
    return proc.returncode


if __name__=="__main__":
    if len(sys.argv)==4:
        job=(*sys.argv[1:3],int(sys.argv[3]))
        check(job in JOBS,"unknown job")
        cell(*job)
    else:
        validate()
        if sys.argv[1:]==["check"]:sys.exit()
        with ThreadPoolExecutor(int(os.getenv("DIFFR_JOBS","27"))) as pool:
            results=list(pool.map(launch,JOBS))
        check(not any(results),"inspect driver.log")
        from results import report
        report()
