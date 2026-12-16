"""Paired replays, keeping the original ECMP input directories read-only."""
import json, os, shutil, subprocess, sys, time, traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
HOME=Path(__file__).resolve().parent
sys.path.insert(0,str(HOME.parent))
from design import BASE, PACKET, SRC, SIZES, MODELS, product, sha, check, read, write_csv
from protocol import ROOT, runner
from network import folder, action_order

POLICIES={"A4":None,"Diff50":50,"DiffFree":100}
JOBS=list(product(SIZES,MODELS,POLICIES))
MANIFEST=HOME/"build/versions.json"
PAIRED_MANIFEST=HOME/"build/paired_versions.json"

def reference(s,m,topology="Mix"):
    return folder((s,topology,m,"E4",17))

def observer_paths(s,n,d):
    """Enumerate admissible switch sequences for validation only, not selection."""
    if n not in ("HPN","ZCube"):
        shutil.copyfile(d/"options.txt",d/"legal.txt")
        return
    from protocol import Paths, render
    from scaled import required_pairs
    ps=Paths(s,n)
    rendered=d/"check.topo"
    number,peers=render(s,n,rendered)
    check(sha(rendered)==sha(d/"network.topo"),"port numbering")
    with (d/"legal.txt").open("w") as out:
        for a,neighbors in enumerate(required_pairs(s)):
            for b in sorted(neighbors):
                check(len(ps.ports[a])==len(ps.ports[b])==2,"port count")
                print(a,b,2,file=out)
                for i,x in enumerate(ps.ports[a]):
                    # Adaptive can use either reachable destination NIC, even if
                    # ECMP would have pinned the opposite NIC for this pair.
                    direct=ps.segment(x,ps.ports[b][i])
                    check(direct,"no aligned path")
                    paths=direct+ps.segment(x,ps.ports[b][1-i])
                    print(len(paths),file=out)
                    for path in paths:
                        nodes=[a,*map(number,path),b]
                        check(len(nodes)==len(set(nodes)) and 3<=len(nodes)<=5,"invalid route")
                        print(len(nodes)-1,*[v for u,w in zip(nodes,nodes[1:]) for v in (u,peers[u].index(w))],file=out)
    ps.segment.cache_clear()

def env_for(route,smoke):
    cap=POLICIES[route]
    env=dict(AS_PXN_POLICY="off",AS_PP_PROBE_SWITCH_SALT="17",AS_NS3_SPRAY_WIDTH="4",
             AS_NS3_ROUTING_AUDIT="0",AS_NS3_ROUTING_STATS="0",
             AS_NS3_ROUTING_POLICY="spray_adaptive" if cap is None else "spray_switch_dlb")
    if cap is not None:
        env.update(AS_DIFFR_MODE="diffr_local_remote_packet",AS_DIFFR_SEED="17",
                   AS_DIFFR_TQ="800000",AS_DIFFR_LOW="400000",AS_DIFFR_RAILS="8",
                   AS_DIFFR_SCOPE="all_legal",AS_DIFFR_QUEUE="sum",AS_DIFFR_DETOUR_CAP_PCT=str(cap),
                   AS_NS3_PACKET_DLB_SELECTIVE_CREDIT="1")
    if smoke:env["AS_STUDY_SMOKE"]="1"
    return env

def cell(parent,job):
    return parent/("_".join(map(str,job)))

def prepare(job,d,smoke):
    s,m,r,*topo=job
    n=topo[0] if topo else "Mix"
    check(not topo or (len(topo)==1 and r=="A4"),"only adaptive in paired runs")
    old=reference(s,m,n)
    prev=json.loads((old/"inputs.json").read_text())
    check(prev["job"]==[s,n,m,"E4",17],"reference")
    for name,field in [("network.topo","topology"),("options.txt","routes")]:
        shutil.copyfile(old/name,d/name)
        check(sha(d/name)==prev[field],name)
    runner.write_config(d,buffer_size_mib=128)
    check((d/"ns3.conf").read_text().replace(str(d),"<cell>")==
          (old/"ns3.conf").read_text().replace(str(old),"<cell>")== (ROOT/"transport.conf").read_text(),"transport")
    check(sha(SRC/f"maps/{s}_{m}_P0.csv")==prev["placement"],"P0")
    source=PACKET/f"{s}_{m}.schedule"
    tokens=PACKET/f"{s}.tokens"
    check(sha(source)==prev["schedule"] and (m=="Dense" or sha(tokens)==prev["experts"]),"workload")
    h,tail=source.read_text().split("\n",1)
    parts=h.split()
    check(parts[-3:]==["0","1","1"],"not the original 1-step payload")
    if smoke:
        for i in (6,7,8):
            check(int(parts[i])%1024==0,"non-integral smoke")
            parts[i]=str(int(parts[i])//1024)
        parts[-1]="1024"
    (d/"step.schedule").write_text(" ".join(parts)+"\n"+tail)
    if not smoke:check(sha(d/"step.schedule")==prev["schedule"],"schedule mismatch")
    if m=="MoE":shutil.copyfile(tokens,d/"experts.tokens")
    opts=env_for(r,smoke)
    info=dict(job=job,reference=sha(old/"inputs.json"),schedule=sha(d/"step.schedule"),
              build=sha(MANIFEST),env=opts,smoke=smoke)
    if topo:
        observer_paths(s,n,d)
        info.update(observer=sha(PAIRED_MANIFEST),legal=sha(d/"legal.txt"))
    (d/"inputs.json").write_text(json.dumps(info,indent=2))
    return opts

def launch(parent,job,smoke):
    d=cell(parent,job)
    d.mkdir(parents=True,exist_ok=False)
    try:
        start=time.monotonic()
        env={k:v for k,v in os.environ.items() if not k.startswith(("AS_","MIX_COLLISION_"))}
        env.update(prepare(job,d,smoke))
        exe,options=("paired","legal.txt") if len(job)==4 else ("native","options.txt")
        with (d/"run.log").open("w") as log:
            subprocess.run([HOME/"build"/exe,"network.topo","ns3.conf","step.schedule","experts.tokens",
                 options,"4","17"],cwd=d,env=env,stdout=log,stderr=subprocess.STDOUT,
                 check=True,timeout=900 if smoke else 48*3600)
        (d/"elapsed.json").write_text(json.dumps(dict(wall_s=round(time.monotonic()-start,2))))
        return d
    except Exception:
        (d/"failure.log").write_text(traceback.format_exc())
        raise

def verify_build(manifest=MANIFEST):
    for name,digest in json.loads(manifest.read_text()).items():
        check(sha(Path(name))==digest,"source drift: "+name)

def batch(parent,smoke):
    verify_build()
    parent.mkdir(exist_ok=False)
    with (parent/"batch.log").open("w",buffering=1) as f,ThreadPoolExecutor(12) as threads:
        def log(*args):
            print(datetime.now().isoformat(timespec="seconds"),*args,file=f,flush=True)
            print(*args,flush=True)
        log("START",len(JOBS))
        tasks={threads.submit(launch,parent,job,smoke):job for job in JOBS}
        done=[]
        for task in as_completed(tasks):
            job=tasks[task]
            try:
                d=task.result()
                if smoke:
                    log("REPLAY",job)
                else:
                    from validate_routes import audit,compare
                    row=audit(parent,job,smoke)
                    done.append(row)
                    write_csv(parent/"results.csv",done)
                    compare(parent,done)
                    log("VERIFIED",job,row["step_ms"])
            except Exception:
                (cell(parent,job)/"failure.log").write_text(traceback.format_exc())
                log("FAIL",job)
        log("END",len(list(parent.glob("*/elapsed.json"))),len(list(parent.glob("*/failure.log"))))
        check(not list(parent.glob("*/failure.log")),"check failed cells")

if __name__=="__main__":
    if sys.argv[1]=="smoke":
        batch(HOME/sys.argv[2],True)
    elif sys.argv[1]=="start":
        from validate_routes import preflight
        preflight(HOME/sys.argv[2])
        batch(HOME/"full",False)
    else:raise SystemExit("smoke NAME | start NAME")
