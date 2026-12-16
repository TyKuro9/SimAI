"""Join measured cells to the kit and audit PP stalls without attributing them all to the network."""
from audit import *
import pandas as pd

def waits(r):
    d=cell_dir(r)
    files=sorted(d.glob("*/*/*/pp_trace_rank*.csv"))
    check(len(files)==int(r["gpu"]),"PP trace count")
    stats=defaultdict(list)
    for f in files:
        pending={}
        for x in records(f):
            ev=x["event"]
            if ev not in ("wait_receive","action_start"):continue
            k=(x["stage"],x["direction"],x["microbatch"])
            t=int(x["tick"])
            if ev=="wait_receive":
                check(k not in pending,"duplicate stall")
                pending[k]=t
            else:
                v=t-pending.pop(k,t)
                check(v>=0,"negative wait")
                stats[k[:2]].append(v)
        check(not pending,"unclosed wait")
    check(len(stats)==16 and all(len(v)==512 for v in stats.values()),"incomplete per-stage waits")
    for (stage,direction),v in sorted(stats.items()):
        yield dict(run_id=r["run_id"],stage=stage,direction=direction,actions=len(v),
             blocked=sum(x>0 for x in v),p99_all_actions_ms=p99(v)/1e6,max_ms=max(v)/1e6,
             mean_ms_per_rank=sum(v)/32/1e6)

def paired():
    export()
    planned=read(SRC/"runs.csv")
    by_id={r["run_id"]:r for r in planned}
    records=read(HERE/"details.csv")
    seen={x["run_id"] for x in records}
    check(len(records)==len(seen)==94 and seen<=set(by_id),"unexpected measurement set")
    check(sum(int(x["paired_n"]) for x in read(HERE/"comparison.csv"))==len(seen),"unpaired")
    for x in records:
        r=by_id[x["run_id"]]
        check(x["status"]=="OK" and x["calibration_id"]==sha(HERE/"transport.json"),"transport")
        check(x["edge_hash"]==sha(SRC/r["edge_file"]) and x["placement_hash"]==sha(SRC/r["mapping_file"]),"stale inputs")
        d=cell_dir(r)
        check(x["port_plan_hash"]==sha(d/"ports.txt") and json.loads((d/"plan.json").read_text())==r,"stale routing")
        check(int(x["qps"])==int(r["route"][1:])*int(x["messages"]),"QP count")
    def status(r):
        if r["run_id"] in seen:return "OK"
        if r["route"] in ("A4","D4"):return "UNSUPPORTED_FIXED_QP_BACKEND"
        if r["primary_ms"]=="JCT5":return "NO_PACKET_JCT5"
        return "NOT_RUN"
    write_csv(HERE/"study_status.csv",[dict(run_id=r["run_id"],stage=r["stage"],status=status(r)) for r in planned])
    print(Counter(status(r) for r in planned))
    pilot=read(SRC/"pilot.csv")
    check(all((r["run_id"] in seen)==(r["primary_ms"]!="JCT5") for r in pilot),"pilot coverage")
    write_csv(HERE/"pp_stage_wait.csv",[row for r in pilot if r["workload"]=="PP8" for row in waits(r)])
    frame=pd.DataFrame(records).merge(pd.DataFrame(planned)[["run_id","gpu","workload","topology","route","seed"]])
    df=frame[frame.workload=="DP64"].copy()
    df["peak_MiB"]=df.max_ls_bytes.astype(float)/MIB
    df["two_hop_fraction"]=df.hop2.astype(float)/(df.hop2.astype(float)+df.hop4.astype(float))
    fields=["CCT_ms","ring_tail","peak_MiB","msg_p99_ms","effective_paths","two_hop_fraction"]
    df[fields]=df[fields].astype(float)
    table=df.groupby(["topology","route"])[fields].median()
    table.to_csv(HERE/"dp_diagnostics.csv")

def reduced():
    df=pd.read_csv(HERE/"scale_checks.csv")
    check(len(df)==60 and df.run_id.is_unique,"scale checks")
    df["baseline"]=df.full_ms-69*(df.workload=="PP8")
    df["scaled"]=df.reduced_ms-69*(df.workload=="PP8")
    check(df.scaled.gt(0).all(),"negative overhead")
    info=[]
    for (w,n),part in df.groupby(["workload","topology"]):
        records=part.pivot(index="seed",columns="divisor",values="scaled")
        records[1]=part.drop_duplicates("seed").set_index("seed").baseline
        check(not records.isna().any().any() and len(records)==(5 if w=="DP64" else 1),"scale seeds")
        for factor in (1,16,1024):
            times=records[factor]
            info.append(dict(workload=w,topology=n,metric="PP_wait" if w=="PP8" else "CCT",divisor=factor,
                             n=len(times),median_ms=times.median(),min_ms=times.min(),max_ms=times.max(),
                             median_ratio_to_full=(times/records[1]).median()))
    write_csv(HERE/"scale_summary.csv",info)
    print(pd.DataFrame(info).pivot(index=["workload","topology"],columns="divisor",values="median_ms"))
    for factor in (16,1024):
        paired=df[(df.workload=="DP64")&(df.divisor==factor)].pivot(index="seed",columns="topology",values="scaled")
        print(factor,paired.to_string())

if __name__=="__main__":
    if "reduced" not in sys.argv: paired()
    if "packet" not in sys.argv: reduced()
