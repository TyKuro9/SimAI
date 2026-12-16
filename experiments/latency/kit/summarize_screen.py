"""Audit the two non-packet training panels and calculate paired medians."""
from protocol import *
import pandas as pd
import numpy as np

def summarize():
    frames=[]
    step_rows=[]
    for factor,sub in [(1024,"screen"),(16,"screen_16")]:
        d=HERE/sub
        df=pd.read_csv(d/"estimated.csv")
        check(len(df)==220 and df.experiment.is_unique,"incomplete panel")
        profiles=read(d/"profiles.csv")
        for r in df.itertuples(index=False):
            p=next(x for x in profiles if x["model"]==r.model and int(x["size"])==r.size)
            source=json.loads((SRC/f"profiles/{r.size}.json").read_text())[r.model]
            P,D,E=source["PP"],source["DP_total"],source["EP"]
            steps=pd.read_csv(d/(r.experiment+".csv"))
            check(p["trace"]==r.trace and steps.step.tolist()==list(range(7)),"trace mismatch")
            check(np.allclose(steps.elapsed_ms,steps[["compute_ms","tp_ms","ep_ms","dp_ms","upstream_wait_ms","update_proxy_ms"]].sum(axis=1),rtol=0,atol=1e-6),"rank accounting")
            pp=2*(P-1)*8*D*source["microbatches"]*int(p["pp_B"])
            dp=2*8*P*((D-1)*int(p["dp_B"])+(D//E-1)*int(p["expert_dp_B"])*E)
            check(steps.pp_bytes.eq(pp).all() and steps.dp_bytes.eq(dp).all(),"PP or gradient drift")
            check(steps.ep_bytes.gt(0).eq(E>1).all(),"EP presence")
            check(abs(steps.elapsed_ms.iloc[2:].sum()-r.estimated_5step_ms)<1e-6,"warmup leaked")
            steps["size"],steps["model"],steps["factor"]=r.size,r.model,factor
            step_rows.append(steps)
        frames.append(df.assign(factor=factor))
    steps=pd.concat(step_rows)
    volumes=["pp_bytes","dp_bytes","ep_bytes","tp_logical_bytes"]
    group=steps.groupby(["size","model","step","factor"])[volumes]
    check(group.nunique().eq(1).all().all(),"topology changed workload")
    samples=group.first().reset_index()
    samples.to_csv(HERE/"traffic_per_step.csv",index=False)
    for k in volumes[:3]:
        check((samples[k]*samples.factor).groupby([samples["size"],samples.model,samples.step]).nunique().eq(1).all(),k)
    for size in (256,576):
        check(sha(HERE/f"screen/{size}.tokens")==sha(HERE/f"screen_16/{size}.tokens"),"expert assignment drift")
    panel=pd.concat(frames)
    keys=["size","model","route","factor","seed","trace"]
    ref=panel[panel.topology=="ROFT"][keys+["estimated_5step_ms"]].rename(columns={"estimated_5step_ms":"reference_ms"})
    data=panel.merge(ref,on=keys,how="left",validate="m:1")
    check(np.allclose(data.estimated_5step_ms/data.reference_ms,data.ratio_vs_ROFT),"reference mismatch")
    key=["factor","size","model","route","topology"]
    agg=data.groupby(key)
    check(all(set(z.seed)=={17,37,59,83,109} for _,z in agg),"missing seed")
    stat=agg.agg(n=("seed","size"),median_estimate_ms=("estimated_5step_ms","median"),
            median_ratio=("ratio_vs_ROFT","median"),min_ratio=("ratio_vs_ROFT","min"),max_ratio=("ratio_vs_ROFT","max"),
            median_ep_ms=("ep_ms","median"),median_dp_ms=("dp_ms","median"),median_stage_wait_ms=("upstream_wait_ms","median")).reset_index()
    stat.to_csv(HERE/"scaled_summary.csv",index=False)
    table=stat.pivot(index=["factor","size","model","route"],columns="topology",values="median_estimate_ms")
    table["spread_percent"]=100*(table.max(axis=1)/table.min(axis=1)-1)
    table.to_csv(HERE/"scaled_table.csv")
    print("Audited",len(data),"cells,",len(steps),"steps")
    print(table.round(4).to_string())

if __name__=="__main__":summarize()
