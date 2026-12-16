"""Validate the critical path and keep estimated and packet timings separate."""
from protocol import *
import pandas as pd
import numpy as np

DIR=HERE/"critical"
STAGES=["compute","tp","pp","ep","dp","update"]
COMPONENTS=["critical_"+name+"_ms" for name in STAGES]

def validate():
    data=pd.read_csv(DIR/"estimated.csv")
    configs=pd.read_csv(DIR/"profiles.csv").set_index(["size","model"])
    check(len(data)==420 and data.experiment.is_unique and len(configs)==8,"training cells")
    previous=pd.read_csv(HERE/"screen_16/estimated.csv")
    baseline=previous.merge(data,on=["experiment","trace"],validate="1:1",suffixes=("_old","_new"))
    check(len(baseline)==220,"earlier coverage")
    for col in ["estimated_5step_ms","estimated_iter_ms","synthetic_tokens_s","compute_ms","tp_ms","dp_ms","ep_ms","upstream_wait_ms"]:
        check(np.allclose(baseline[col+"_old"],baseline[col+"_new"],rtol=0,atol=1e-6),"time drift: "+col)
    for s in (256,576):
        check(sha(DIR/f"{s}.tokens")==sha(HERE/f"screen_16/{s}.tokens"),"token drift")
    traffic={}
    for r in data.itertuples():
        p=configs.loc[(r.size,r.model)]
        scope=json.loads((SRC/f"profiles/{r.size}.json").read_text())[r.model]
        check(r.trace==p.trace and (p.dp,p.pp,p.ep,p.ga)==tuple(scope[x] for x in ("DP_total","PP","EP","microbatches")),"mesh drift")
        check(p.scale_divisor==16 and p.warmup==2 and p.timed==5,"protocol")
        D,P,E=map(int,(p.dp,p.pp,p.ep))
        pp=2*(P-1)*int(p.ga)*8*D*int(p.pp_B)
        dp=2*8*P*((D-1)*int(p.dp_B)+(D//E-1)*E*int(p.expert_dp_B))
        samples=read(DIR/(r.experiment+".csv"))
        check([int(step["step"]) for step in samples]==list(range(7)),"steps")
        timed=0
        for i,x in enumerate(samples):
            measurements=[float(x[c]) for c in COMPONENTS]
            total=float(x["elapsed_ms"])
            check(min(measurements)>=0 and abs(sum(measurements)-total)<1e-6,"causal accounting")
            check(measurements[2]>0 and measurements[4]>0 and (measurements[3]>0)==(E>1),"component presence")
            if i>=2:timed+=total
            amounts=tuple(int(x[key]) for key in ("pp_bytes","dp_bytes","ep_bytes","tp_logical_bytes"))
            check(amounts[:2]==(pp,dp) and (amounts[2]>0)==(E>1),"wrong workload")
            check(traffic.setdefault((r.size,r.model,i),amounts)==amounts,"workload changed")
        check(abs(timed-r.estimated_5step_ms)<1e-6 and abs(timed/5-r.estimated_iter_ms)<1e-6,"timed steps")
        check(abs(5*scope["GBS"]*scope["seq"]*1000/timed-r.synthetic_tokens_s)<1e-6,"throughput")
    check(len(traffic)==56,"step coverage")
    return data

def summarize(df):
    ref_keys=["size","model","route","seed","trace"]
    ref=df[df.topology=="ROFT"][ref_keys+["estimated_5step_ms"]].rename(columns={"estimated_5step_ms":"ref"})
    z=df.merge(ref,on=ref_keys,how="left",validate="m:1")
    check(np.allclose(z.estimated_5step_ms/z.ref,z.ratio_vs_ROFT),"reference ratio")
    z["network_percent"]=100*z[COMPONENTS[1:5]].sum(axis=1)/z.estimated_iter_ms
    z["external_percent"]=100*z[COMPONENTS[2:5]].sum(axis=1)/z.estimated_iter_ms
    by=["size","model","route","topology"]
    groups=z.groupby(by)
    check(groups.ngroups==84 and all(set(v.seed)=={17,37,59,83,109} for _,v in groups),"paired panel")
    measures=["estimated_5step_ms","estimated_iter_ms","synthetic_tokens_s","ratio_vs_ROFT",
              "network_percent","external_percent","upstream_wait_ms"]+COMPONENTS
    table=groups[measures].median()
    table["min_ratio"]=groups.ratio_vs_ROFT.min()
    table["max_ratio"]=groups.ratio_vs_ROFT.max()
    table.to_csv(DIR/"medians.csv")
    ranges=table.groupby(level=by[:3]).estimated_5step_ms.agg(["min","max"])
    ranges["gap_percent"]=100*(ranges["max"]/ranges["min"]-1)
    ranges.to_csv(DIR/"ranges.csv")
    print("420 audited estimates, 2940 steps; 220 match earlier timings.")
    print(ranges.round(5).to_string())
    print(table.xs(("E4","Mix"),level=("route","topology"))[["estimated_iter_ms","upstream_wait_ms","external_percent"]+COMPONENTS].round(4).to_string())

if __name__=="__main__":
    summarize(validate())
