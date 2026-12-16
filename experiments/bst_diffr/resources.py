"""Check instantaneous wire-time and aggregate resource budgets per physical port."""
import json
from statistics import mean
import pandas as pd
from verify import check, read, save


def audit(out, period=5000, config_path=None):
    links=pd.read_csv(out/"links.csv").set_index(["src","dst"])
    w=pd.read_csv(out/"windows.csv")
    check(not w.duplicated(["src","dst","window"]).any(),"non-unique wire window")
    check(w.busy_ns.between(0,period).all(),"line-time overcommit")
    sums=w.groupby(["src","dst"])[["busy_ns","bytes"]].sum().reindex(links.index,fill_value=0)
    check((sums.busy_ns==links.busy_ns).all() and (sums.bytes==links.wire).all(),"wire windows")
    b=pd.read_csv(out/"buffers.csv")
    check((b.total==128*2**20).all() and (b.reserve==0).all(),"VL reservation")
    check(((b.total-b.shared)==b.groupby("node").headroom.transform("sum")).all(),"duplicated headroom")
    gpu=links[links.type=="GL"].reset_index()
    check(gpu.src.is_unique,"one physical NIC per GPU")
    peak=w.groupby("src").busy_ns.max()
    gpu["peak_window_gbps"]=gpu.src.map(peak).fillna(0)*400/period
    gpu["payload_MiB"]=gpu.payload/2**20
    gpu.to_csv(out/"nics.csv",index=False)
    r=pd.read_csv(out/"rates.csv")
    check(r.rate_bps.max()<=400_000_000_000,"per-QP rate")
    q=links[links.type.isin(["LS","SL"])]
    notices=list(read(out/"feedback.csv"))
    emitted=[int(n["stage"]) for n in notices if n["event"] in ("generate","refresh","clear")]
    arrivals=[int(n["age"]) for n in notices if n["event"] in ("block","open","test_loss")]
    costs=int(links.feedback.sum())
    config=json.loads((config_path or out/"config.json").read_text())
    control_size=int(config.get("env",{}).get("AS_DIFFR_CTRL_BYTES",64))
    check(all(t>0 for t in arrivals) and costs<=sum(emitted)*control_size,"control timing")
    check(not emitted or costs==sum(emitted)*control_size,"incomplete feedback serialization")
    stats=dict(max_wire_gbps=float(gpu.peak_window_gbps.max()),peak_LS_SL_MiB=q.payload.max()/2**20,
               max_vl1=int(w.q1.max()),max_vl2=int(w.q2.max()),
               fraction_rate_below_400=float((r.rate_bps<400_000_000_000).mean()),
               min_rate_gbps=r.rate_bps.min()/1e9,max_pending=int(r.pending.max()),max_inflight=int(r.inflight.max()),
               min_win=int(r.win.min()),max_win=int(r.win.max()),feedback_delay_ns=mean(arrivals) if arrivals else 0,
               feedback_wire=costs,emitted=len(emitted),received_notices=len(arrivals))
    if (out/"steps.csv").exists():
        steps=pd.read_csv(out/"steps.csv")
        # Only the gap since this sender's previous completion can be split
        # into exposed waiting and the remaining launch delay.
        prev=steps.groupby("src").finish.shift(1)
        gap=(steps.predecessor_finish-prev).clip(lower=0)
        steps["predecessor_wait_ns"]=gap.fillna(0).astype(int)
        steps.to_csv(out/"steps.csv",index=False)
        stats.update(predecessor_max_us=gap.max()/1000,predecessor_mean_us=gap.mean()/1000,
                     max_extra_launch_ns=int(steps.launch_minus_predecessor_ns.max()),
                     min_extra_launch_ns=int(steps.launch_minus_predecessor_ns.min()))
    (out/"resources.json").write_text(json.dumps(stats,indent=2))
    return stats


def report():
    from dp import ROOT,JOBS,folder
    rows=[]
    for j in JOBS:
        rows.append(dict(case=j[0],mode=j[1],seed=j[2],**audit(folder(*j))))
    save(ROOT/"resources.csv",rows)


if __name__=="__main__":
    report()
