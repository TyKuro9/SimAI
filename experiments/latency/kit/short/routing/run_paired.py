"""Compare each fabric with the same native 4-QP Adaptive Spray policy."""
from run_routes import (HOME, BASE, PAIRED_MANIFEST, SIZES, MODELS, product, read, write_csv,
                        verify_build, launch, cell, reference, check, sha)
from validate_routes import audit, audit_ecmp
from design import NETWORKS
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import sys
import traceback

SMALL=HOME/"paired_smoke"
FULL=HOME/"paired_full"
ALL=[(s,m,"A4",n) for s in SIZES for m,n in product(MODELS,NETWORKS[s])]
NEW=[j for j in ALL if j[-1]!="Mix"]
KEYS=("step_ms","dp_ms","pp_ms","ep_ms")

def location(job):
    return cell(HOME/"full",job[:3]) if job[-1]=="Mix" else cell(FULL,job)

def preflight():
    verify_build()
    verify_build(PAIRED_MANIFEST)
    summary=[]
    for job in ALL:
        s,m,r,n=job
        d=cell(SMALL,job)
        measured=audit(SMALL,job,True)
        if n=="Mix":
            old=cell(HOME/"smoke01",job[:3])
            audit(HOME/"smoke01",job[:3],True)
            for file in ("steps.csv","actions.csv","rounds.csv"):
                check(sha(d/file)==sha(old/file),"Mix regression: "+file)
        summary.append(dict(topology=n,**measured))
    write_csv(SMALL/"checks.csv",summary)
    print("Smoke checks passed:",len(summary),flush=True)

def baseline():
    refs={}
    for s,m,r,n in ALL:
        key=s,m,n
        ref=audit_ecmp((s,n,m,"E4",17))
        refs[key]=ref
    check(len(refs)==len(ALL),"incomplete ECMP")
    return refs

def validate(job):
    s,m,r,n=job
    d=location(job)
    row=audit(HOME/"full",job[:3],False) if n=="Mix" else audit(FULL,job,False)
    steps=read(d/"steps.csv")[0]
    ecmp=read(reference(s,m,n)/"steps.csv")[0]
    for key in ("messages","dp_qps","ep_qps","pp_qps","dp_bytes","ep_bytes","pp_bytes"):
        check(steps[key]==ecmp[key],"different demand: "+key)
    role=read(d/"actual.csv")
    total=sum(int(steps[k+"_bytes"]) for k in ("dp","ep","pp"))
    def pct(field):return 100*sum(int(x.get(field,0)) for x in role)/total
    if n in ("ZCube","HPN"):
        check(all(0<pct(k)<100 for k in ("tx1","rx1")),"second port idle throughout step")
    if n=="ZCube":
        # The shared replay's sample header predates 3-hop paths. Complete the
        # samples from the recorded length; full counts come from actual.csv.
        draws=read(d/"draws.csv")
        for v in draws:
            length=int(v["bytes"])
            hop3=length-sum(int(v[h]) for h in ("hop2","hop4","hop6"))
            check(hop3 in (0,length),"unexpected mixed path")
            v["hop3"]=hop3
        write_csv(d/"paired_draws.csv",draws)
    return dict(topology=n,**row,hop2_pct=pct("hop2"),hop3_pct=pct("hop3"),hop4_pct=pct("hop4"),
                tx1_pct=pct("tx1"),rx1_pct=pct("rx1"))

def save(path,rows):
    tmp=path.with_suffix(".tmp")
    write_csv(tmp,rows)
    tmp.replace(path)

def export(refs,results):
    # No ranking until the corresponding workload and policy have every topology.
    table=[]
    text=["# 同路由拓扑对比：ns-3 单步","",
          "单位 ms，越小越好。P0 放置，GA=8，种子 17，4 QP，不启用 PXN。每列只在同一策略内比较。",
          "每组只跑一个训练步，不代表多种子均值。未完成的组不参与排名。",""]
    for name,data in [("Adaptive Spray",results),("ECMP",refs)]:
        text+=["## "+name,"","| 拓扑 | 256 Dense | 256 MoE | 576 Dense | 576 MoE |",
               "|---|---:|---:|---:|---:|"]
        for n in NETWORKS[576]:
            values=[]
            for s,m in product(SIZES,MODELS):
                key=s,m,n
                if n not in NETWORKS[s]:values.append("未设置")
                elif key not in data:values.append("待验收")
                else:values.append(f"{data[key]['step_ms']:.3f}")
            text.append("| "+" | ".join([n,*values])+" |")
        text.append("")
        for s,m in product(SIZES,MODELS):
            keys=[(s,m,n) for n in NETWORKS[s]]
            if all(k in data for k in keys):
                order=sorted(keys,key=lambda k:data[k]["step_ms"])
                text.append(f"- {s} {m}（从快到慢）："+" < ".join(k[2] for k in order))
        text.append("")
    for s,m,_,n in ALL:
        key=s,m,n
        a=results.get(key)
        e=refs[key]
        table.append(dict(size=s,model=m,topology=n,seed=17,
            **{"ecmp_"+k:e[k] for k in KEYS},
            **{"adaptive_"+k:a[k] if a else None for k in KEYS},
            saved_pct=100*(1-a["step_ms"]/e["step_ms"]) if a else None))
    save(FULL/"results.csv",[results[k] for k in sorted(results)])
    save(FULL/"paired.csv",table)
    tmp=FULL/"summary.tmp"
    tmp.write_text("\n".join(text))
    tmp.replace(FULL/"summary.md")

def start():
    preflight()
    refs=baseline()
    rows={(s,m,n):validate((s,m,r,n)) for s,m,r,n in ALL if n=="Mix"}
    FULL.mkdir(exist_ok=False)
    export(refs,rows)
    with (FULL/"batch.log").open("w",buffering=1) as log:
        def note(*args):print(datetime.now().isoformat(timespec="seconds"),*args,file=log,flush=True)
        note("START",len(NEW),"REUSED",len(rows))
        with ThreadPoolExecutor(18) as pool:
            pending={pool.submit(launch,FULL,j,False):j for j in NEW}
            for finished in as_completed(pending):
                job=pending[finished]
                s,m,_,n=job
                try:
                    finished.result()
                    row=validate(job)
                    rows[s,m,n]=row
                    export(refs,rows)
                    note("VERIFIED",job,row["step_ms"])
                except Exception:
                    (location(job)/"failure.log").write_text(traceback.format_exc())
                    note("FAIL",job)
        note("END",len(rows),len(ALL))
        check(len(rows)==len(ALL),"see failures")

def status():
    verified={(int(x["size"]),x["model"],x["topology"]):float(x["step_ms"]) for x in read(FULL/"results.csv")}
    targets={(int(v["size"]),v["model"]):int(v["total_bytes"]) for v in read(BASE/"traffic.csv") if v["step"]=="0"}
    print(datetime.now().isoformat(timespec="seconds"),"verified",len(verified),"/",len(ALL))
    for job in ALL:
        s,m,_,n=job
        d=location(job)
        meter=d/"progress.csv"
        if (d/"failure.log").exists():state="ERROR"
        elif (s,m,n) in verified:state=f"{verified[s,m,n]:.3f} ms"
        elif meter.exists() and (v:=read(meter)):
            qty=sum(int(v[-1][role+"_ack_bytes"]) for role in ("dp","pp","ep"))
            state=f"{100*qty/targets[s,m]:.4f}%"
        else:state="pending"
        print(s,m,n,state)

if __name__=="__main__":
    if sys.argv[1:]==["start"]:start()
    elif sys.argv[1:]==["check"]:preflight()
    elif sys.argv[1:]==["status"]:status()
    elif sys.argv[1:]==["smoke"]:
        SMALL.mkdir(exist_ok=False)
        with ThreadPoolExecutor(18) as pool:
            list(pool.map(lambda job:launch(SMALL,job,True),ALL))
        preflight()
    else:raise SystemExit("smoke | check | start | status")
