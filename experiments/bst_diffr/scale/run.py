"""Independent, single-thread ns-3 jobs. The prepared matrices never use run outputs."""
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import os
import sys
import time
import fcntl
from contextlib import contextmanager
from pathlib import Path
from matrix import ROOT, JOBS, paths, folder, is_dp, prepare, sha, check, AWARE
from precheck import EXE
from micro import runner


def build_id(exe=EXE):
    record=exe.parent/"hashes.json"
    check((exe.parent.parent/"micro/verified.json").read_bytes()==record.read_bytes(),"precheck required")
    return sha(record)


def config(job,exe=EXE,cap=None):
    size,name,mode,seed=job
    topo,wl,hints=paths(size,name)
    c=dict(size=size,name=name,mode=mode,seed=seed,topology=sha(topo),
           workload=sha(wl),matrix=sha(hints),build=build_id(exe),qps=4,tq=800000,low=400000,buffer_mib=128)
    if cap is not None:
        check(is_dp(name) and mode==AWARE and 0<=cap<=100,"expected a capped DP run")
        c["detour_cap_pct"]=cap
    return c


def data_dir(job,out=None):
    size,name,mode,seed=job
    out=out or folder(*job)
    return out/"Fabric"/mode if is_dp(name) else out


@contextmanager
def slot(size):
    # The per-process all-pairs routing tables grow quickly at 1024 GPUs.
    slots={1024:9,512:18,256:32,128:40}
    while True:
        available=next(int(s.split()[1]) for s in Path("/proc/meminfo").read_text().splitlines()
                       if s.startswith("MemAvailable:"))
        if available>(90 if size>=512 else 60)*2**20:
            for i in range(slots[size]):
                with (ROOT/"build"/f"{size}-{i}.lock").open("a") as lock:
                    try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    except BlockingIOError: continue
                    yield
                    return
        time.sleep(2)


def cell(job,*,out=None,exe=EXE,cap=None):
    size,name,mode,seed=job
    out=out or folder(*job)
    run=data_dir(job,out)
    topo,wl,hints=paths(size,name)
    c=config(job,exe,cap)
    if (out/"config.json").exists():
        check(json.loads((out/"config.json").read_text())==c and (out/"done.json").exists(),"partial or changed")
        return
    for key in list(os.environ):
        if key.startswith(("AS_","MIX_COLLISION_")): del os.environ[key]
    (out/"config.json").write_text(json.dumps(c,indent=2))
    start=time.monotonic()
    if is_dp(name):
        flags=["--binary",str(exe),"--workload",str(wl),"--topologies","MixStudy",
               "--output-dir",str(out),"--policies",mode,"--threads","1","--spray-width","4",
               "--switch-dlb-lane-workers","4","--switch-dlb-lane-chunks","4",
               "--switch-dlb-lane-worker-min-mib","0","--pxn-policy","off","--buffer-size-mib","128",
               "--timeout","7200","--fct-only","--fct-idle-grace-seconds","360",
               "--diffr-tq",str(c["tq"]),"--diffr-seed",str(seed),"--diffr-demand",str(hints)]
        if cap is not None:
            flags.extend(["--diffr-detour-cap-pct",str(cap)])
        runner.TOPOLOGIES["MixStudy"]=runner.TOPOLOGIES["Fabric"]=topo
        args=runner.build_parser().parse_args(flags)
        args.extra_env=dict(AS_PP_PROBE_SWITCH_SALT=str(seed),AS_REPEAT_LAYER_CACHE="0",AS_PP_NETWORK_ABLATION="none",
            AS_PP_TRACE="0",AS_NS3_STATIC_ENDPOINT_HASH="0",AS_NS3_ROUTING_HASH_SEED="1",AS_NS3_ROUTING_AUDIT="0")
        (out/"args.json").write_text(json.dumps(dict(flags=flags,env=args.extra_env),indent=2))
        row=runner.run_one(args,"Fabric",mode)
        (out/"runner.json").write_text(json.dumps(row,indent=2))
        check(row["status"]=="success",str(row))
    else:
        runner.write_config(run,buffer_size_mib=128)
        opts=dict(AS_NS3_ROUTING_POLICY="spray_switch_dlb",AS_PXN_POLICY="off",
            AS_PP_PROBE_SWITCH_SALT=str(seed),AS_NS3_PACKET_DLB_SELECTIVE_CREDIT="1",
            AS_NS3_SWITCH_DLB_LANE_WORKERS="4",AS_NS3_SWITCH_DLB_LANE_CHUNKS="4",
            AS_NS3_ROUTING_HASH_SEED="1",AS_NS3_ROUTING_STATS="1",
            AS_DIFFR_MODE=mode,AS_DIFFR_DIR=str(run),AS_DIFFR_SEED=str(seed),AS_DIFFR_TQ=str(c["tq"]),
            AS_DIFFR_LOW=str(c["low"]),AS_DIFFR_RAILS="8")
        if mode==AWARE: opts["AS_DIFFR_DEMAND"]=str(hints)
        cmd=[str(exe),"micro",str(topo),"ns3.conf",str(wl)]
        (out/"args.json").write_text(json.dumps(dict(command=cmd,env=opts),indent=2))
        with (run/"run.log").open("w") as log:
            subprocess.run(cmd,cwd=run,env={**os.environ,**opts},stdout=log,stderr=subprocess.STDOUT,
                           check=True,timeout=3600)
    check((run/"counters.csv").stat().st_size>0,"missing instrumentation")
    (out/"done.json").write_text(json.dumps(dict(seconds=time.monotonic()-start)))


def launch(job):
    out=folder(*job)
    out.mkdir(parents=True,exist_ok=True)
    with (out/"driver.log").open("a") as log:
        rc=subprocess.call([sys.executable,"-B",__file__,"cell",str(JOBS.index(job))],stdout=log,stderr=subprocess.STDOUT)
    print(job,rc,flush=True)
    return rc


if __name__=="__main__":
    if sys.argv[1:2]==["cell"]:
        job=JOBS[int(sys.argv[2])]
        with slot(job[0]):
            cell(job)
    else:
        prepare()
        build_id()
        for path,digest in json.loads((EXE.parent/"hashes.json").read_text()).items():
            check(sha(Path(path))==digest,"build drift "+path)
        jobs=sorted(JOBS,key=lambda j: -j[0]*int(j[1].lstrip("dp")) if j[1].startswith("dp") else
                    (-j[0]*8 if is_dp(j[1]) else -j[0]*2))
        if sys.argv[1:2]==["pilot"]:
            jobs=[j for j in JOBS if j[2]==AWARE and j[3]==1804011 and
                  ((j[0] in (128,256) and j[1] in ("dp2","ep_skew","pp_equal")) or
                   (j[0]==1024 and j[1]=="pp_equal"))]
        with ThreadPoolExecutor(int(os.getenv("DIFFR_JOBS","40"))) as pool:
            status=list(pool.map(launch,jobs))
        check(not any(status),"inspect failed driver.log files")
