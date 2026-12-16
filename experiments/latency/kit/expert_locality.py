"""Measure switched EP bytes independently of event timing for each placement."""
from placement import OUT,order
from protocol import *
import numpy as np
import pandas as pd

def assignments(s):
    p=json.loads((SRC/f"profiles/{s}.json").read_text())["MoE"]
    P,D,E,GA,L=p["PP"],p["DP_total"],p["EP"],p["microbatches"],p["layers"]//p["PP"]
    tokens=np.fromfile(HERE/f"critical/{s}.tokens",dtype="<u2").reshape((7,P,GA,L,D,E))
    check(np.all(tokens.sum(axis=-1)==2*p["seq"]),"lost token")
    # Communication in both directions is symmetric across the four legs,
    # counts differ per expert and per layer. Only timed iterations count.
    counts=tokens[2:].sum(axis=(0,2,3))
    demands=Counter()
    for j,d,e in product(range(P),range(D),range(E)):
        dest=d//E*E+e
        if d==dest:continue
        for t in range(8):
            a,b=8*(d*P+j)+t,8*(dest*P+j)+t
            volume=int(counts[j,d,e])*2*(p["hidden"]*2//8//16)
            demands[a,b]+=volume
            demands[b,a]+=volume
    return demands

def estimate(s,n,pl,demands):
    physical=order(s,"MoE",pl)
    ps=Paths(s,n)
    def crossing(a,b):
        bundle=ps.bundles(physical[a],physical[b])
        check(bundle,"unreachable EP demand")
        return sum(len(lane[0])>1 for lane in bundle)/len(bundle)
    cross_bytes=sum(v*crossing(a,b) for (a,b),v in demands.items())
    total=sum(demands.values())
    results=HERE/("critical" if pl=="P0" else "placement")
    for seed in (17,37,59,83,109):
        records=read(results/f"shrink16_{s}_MoE_{pl}_E4_{seed}_{n}.csv")
        check(total==sum(int(x["ep_bytes"]) for x in records[2:]),"token trace mismatch")
    teams=json.loads((SRC/f"groups/{s}_MoE_EDP_P0.json").read_text())
    edp=sum(crossing(a,b) for group in teams for a,b in zip(group,group[1:]+group[:1]))
    ps.segment.cache_clear()
    return dict(size=s,topology=n,placement=pl,ep_remote_B=total,ep_multi_switch_B=int(cross_bytes),
                ep_cross=cross_bytes/total,expert_dp_cross_pairs=edp/s)

if __name__=="__main__":
    panel=pd.read_csv(OUT/"medians.csv").query("model=='MoE'")
    stats=[]
    for s in (256,576):
        demands=assignments(s)
        for r in panel[panel["size"]==s].itertuples():
            stats.append(estimate(s,r.topology,r.placement,demands))
    merged=panel.merge(pd.DataFrame(stats),on=["size","topology","placement"],validate="1:1")
    check(len(merged)==33,"EP coverage")
    cols=["size","topology","placement","ep_remote_B","ep_multi_switch_B","ep_cross","expert_dp_cross_pairs",
          "dp_cross","pp_cross","critical_ep_ms","delta_critical_ep_ms","gain_pct"]
    merged[cols].to_csv(OUT/"expert.csv",index=False)
    print(merged[cols].query("topology=='Mix'").round(5).to_string(index=False))
