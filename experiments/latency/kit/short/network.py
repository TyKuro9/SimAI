"""Run one 4-QP, seed-17 training step, collecting only completed, audited rows."""
from design import *
from packet.run import case,launch
from protocol import Paths,choose
from validate_pp_trace import action_order
from concurrent.futures import ThreadPoolExecutor,as_completed
from datetime import datetime
import traceback
import os

BACKEND=BASE/"verified"
JOBS=[(s,n,m,"E4",17) for s in SIZES for n in NETWORKS[s] for m in MODELS]
def folder(job):
    return BACKEND/"serial"/case(*job).name

def audit(job):
    s,n,m,r,seed=job
    dest=folder(job)
    done=json.loads((dest/"success.json").read_text())
    for name in ("steps","actions","draws","inputs"):
        check(sha(dest/(name+(".json" if name=="inputs" else ".csv")))==done[name],"output changed")
    info=json.loads((dest/"inputs.json").read_text())
    check(info["job"]==list(job) and info["build"]==sha(BACKEND/"build/versions.json"),"build")
    check(info["schedule"]==sha(PACKET/f"{s}_{m}.schedule") and
          info["placement"]==sha(SRC/f"maps/{s}_{m}_P0.csv"),"mapping or trace changed")
    check(info["routes"]==sha(dest/"options.txt") and info["topology"]==sha(HERE/f"topologies/{s}_{n}.topo"),"fabric changed")
    check((dest/"ns3.conf").read_text().replace(str(dest),"<cell>")==(ROOT/"transport.conf").read_text(),"transport")
    if m=="MoE":check(info["experts"]==sha(PACKET/f"{s}.tokens"),"expert input")
    cfg=json.loads((PROFILES/f"{s}_{m}.json").read_text())
    p,d,e=[cfg[x] for x in ("PP","DP_total","EP")]
    rows=read(dest/"steps.csv")
    check(len(rows)==1,"step count")
    x={k:int(v) for k,v in rows[0].items()}
    expect=next(v for v in read(BASE/"traffic.csv") if int(v["size"])==s and v["model"]==m and v["step"]=="0")
    total=int(expect["total_bytes"])
    check(x["step"]==0 and x["start_ns"]==1000,"step start")
    check(sum(x["hop"+str(i)] for i in (2,3,4))==total,"hop conservation")
    counterpart=read(BASE/"quick"/(dest.name+".csv"))[0]
    check(all(x[k]==int(counterpart[k]) for k in ("hop2","hop3","hop4")),"route volume vs matched step")
    check(x["messages"]*4==sum(x[q+"_qps"] for q in ("pp","dp","ep")),"qp count")
    check(x["pp_qps"]==4*2*GA*(p-1)*8*d,"pp count")
    check(x["dp_qps"]==4*s*2*(d-1+(d//e-1 if m=="MoE" else 0)),"ring count")
    end=read(dest/"progress.csv")[-1]
    check(end["active_qps"]=="0","QP still active")
    for role in ("pp","dp","ep"):
        check(x[role+"_bytes"]==int(expect[role+"_bytes"])==int(end[role+"_ack_bytes"]),"delivery")
    times={key+"_ms":x[key+"_ns"]/1e6 for key in ("compute","tp","pp","ep","dp","update")}
    duration=x["end_ns"]-x["start_ns"]
    check(abs(sum(times.values())-duration/1e6)<1e-6,"critical path")
    events=read(dest/"actions.csv")
    check(len(events)==2*GA*p,"actions")
    for stage in range(p):
        order=action_order(stage,p,GA,"1f1b")
        obs=[row for row in events if int(row["stage"])==stage]
        check(len(obs)==len(order),"stage coverage")
        for i,(row,(direction,mb)) in enumerate(zip(obs,order)):
            check((int(row["index"]),int(row["mb"]),int(row["back"]))==(i,mb,int(direction=="backward")),"wrong action order")
            check(int(row["start"])==max(int(row["local"]),int(row["arrival"])),"premature stage")
    paths=Paths(s,n)
    samples=read(dest/"draws.csv")
    check(samples,"empty sample")
    for rec in samples:
        opts=paths.bundles(int(rec["a"]),int(rec["b"]))
        check(choose(opts,r,seed,rec["id"],int(rec["qp"]))==opts[int(rec["lane"])][int(rec["idx"])],"hash mismatch")
    paths.segment.cache_clear()
    estimate=float(counterpart["elapsed_ms"])
    return dict(size=s,model=m,topology=n,route=r,seed=seed,step_ms=duration/1e6,
                matched_estimate_ms=estimate,ratio_to_estimate=duration/1e6/estimate,
                **times,wall_s=done["wall_s"],payload_bytes=total,trace=info["schedule"])

def worker(job):
    try:
        launch(job,backend=BACKEND,source=PACKET,one_step=True,timeout=48*3600)
        return audit(job)
    except Exception:
        (folder(job)/"failure.log").write_text(traceback.format_exc())
        raise

def report():
    all_rows=[]
    targets={(x["size"],x["model"]):int(x["total_bytes"]) for x in read(BASE/"traffic.csv") if x["step"]=="0"}
    for job in JOBS:
        d=folder(job)
        f=d/"progress.csv"
        rows=read(f) if f.exists() else []
        amount=sum(int(rows[-1][k+"_ack_bytes"]) for k in ("dp","pp","ep")) if rows else 0
        state="ACTIVE" if f.exists() else "PENDING"
        if (d/"failure.log").exists():state="ERROR"
        elif (d/"success.json").exists():
            all_rows.append(audit(job))
            state="VERIFIED"
        print(d.name,state,round(100*amount/targets[str(job[0]),job[2]],3),"%")
    return all_rows

def save(rows):
    if not rows:return
    ordered=sorted(rows,key=lambda x:(x["size"],x["model"],x["topology"]))
    target=BASE/"packet.csv"
    tmp=target.with_suffix(".tmp")
    write_csv(tmp,ordered)
    tmp.replace(target)

if __name__=="__main__":
    if sys.argv[1:]==["status"]:report()
    elif sys.argv[1:]==["collect"]:save(report())
    elif sys.argv[1:]==["start"]:
        ok=[]
        with (BACKEND/"batch.log").open("a",buffering=1) as log:
            def record(*args):print(datetime.now().isoformat(timespec="seconds"),*args,file=log,flush=True)
            record("START",len(JOBS))
            with ThreadPoolExecutor(int(os.getenv("LAT_JOBS","22"))) as pool:
                active={pool.submit(worker,j):j for j in JOBS}
                for f in as_completed(active):
                    try:
                        ok.append(f.result())
                    except Exception as exc:
                        record("FAIL",active[f],str(exc))
                    else:
                        save(ok)
                        record("OK",active[f],ok[-1]["step_ms"])
            record("END",len(ok),len(JOBS))
            check(len(ok)==len(JOBS),"see batch.log")
    else:raise SystemExit("start | status | collect")
