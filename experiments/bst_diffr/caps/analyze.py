"""Verify the byte cap against arrivals, not merely the source meter."""
from collections import Counter,defaultdict
from concurrent.futures import ProcessPoolExecutor
import json
import sys

from sweep import AWARE,CAPS,EXE,FINE,JOBS,OUT,SEEDS,directory,folder,original,run,validate
from matrix import MIN
from verify import read,check,save
import audit
import critical
import pandas as pd


def check_budget(rd,cap,stats):
    payload,via,packets=Counter(),Counter(),Counter()
    for row in read(rd/"paths.csv"):
        p=tuple(map(int,row["route"].strip(":").split(":")))
        if len(p)==1: continue
        key=p[0],p[-1]
        payload[key]+=int(row["bytes"])
        packets[key]+=int(row["packets"])
        if len(p)==5: via[key]+=int(row["bytes"])
    ports=defaultdict(Counter)
    for row in read(rd/"ports.csv"):
        k=int(row["src"]),int(row["dst"])
        ports[k][int(row["spine"])]+=int(row["shortest"])+int(row["admitted"])
    pairs=[]
    for r in read(rd/"detour_budget.csv"):
        a,b,p,total,relay,limited=map(int,r.values())
        k=a,b
        check(p==cap and payload.pop(k)==total and via[k]==relay and 100*relay<=cap*total,"cap/arrival mismatch")
        counts=list(ports[k].values())
        check(sum(counts)==packets[k] and 0<=limited<=packets[k],"port count mismatch")
        pairs.append(dict(src=a,dst=b,payload=total,via_bytes=relay,actual_pct=100*relay/total,
                          limited=limited,packets=packets[k],active_exits=sum(x>0 for x in counts),
                          max_exit_share=max(counts)/sum(counts)))
    check(len(pairs)==32 and not payload and sum(via.values())==stats["hop6"],"missing pair")
    limited=sum(x["limited"] for x in pairs)
    check(stats["deficit"]==sum(packets.values()) and not stats["pressure"] and not stats["prefer"],"not R=0.5")
    if cap==0: check(not stats["hop6"] and limited==stats["deficit"],"0% leak")
    if cap==100: check(not limited,"cap in uncapped reference")
    check(stats["notifications"]==stats["delivered"],"notifications not drained")
    save(rd/"cap_check.csv",pairs)
    return dict(min_pair_pct=min(x["actual_pct"] for x in pairs),max_pair_pct=max(x["actual_pct"] for x in pairs),
                limited_packets=limited,peak_exit_share_pct=max(x["max_exit_share"] for x in pairs)*100,
                min_active_exits=min(x["active_exits"] for x in pairs))


def verify_job(job):
    s,c,seed=job
    j=original(*job)
    out=directory(*job)
    rd=run.data_dir(j,out)
    stats=audit.analyze(j,out=out,exe=EXE,cap=c)
    r=json.loads((out/"runner.json").read_text())
    check(r["diffr_detour_cap_pct"]==c and r["status"]=="success","runner")
    stats.update(check_budget(rd,c,stats))
    chain,steps=critical.chain(j,out)
    stats.update({k:v for k,v in chain.items() if k not in stats})
    if c in (0,100):
        ref=folder(s,"dp8",MIN if c==0 else AWARE,seed)
        old=json.loads((ref/"verified.json").read_text())
        stats.update(previous_ms=old["ms"],previous_via=old["hop6"])
    stats.update(actual_pct=100*stats["detour_fraction"],ooo_pct=100*stats["reorder_fraction"],
                 ecn_pct=100*stats["ecn_marked"]/stats["sent"],peak_payload_ms=stats["peak_LS_SL_MiB"]*2**20/50e6)
    steps.to_csv(rd/"critical_steps.csv",index=False)
    pd.DataFrame([stats]).to_csv(out/"sample.csv",index=False)
    print(s,c,seed,stats["ms"],round(stats["actual_pct"],3),flush=True)


def summarize():
    check(len({(rd/"ns3.conf").read_text().replace(str(rd),"<dir>")
               for j in JOBS for rd in [run.data_dir(original(*j),directory(*j))]})==1,"transport config mismatch")
    raw=pd.concat([pd.read_csv(directory(*j)/"sample.csv") for j in JOBS],ignore_index=True)
    k="detour_cap_pct"
    check(set(raw[["size",k,"seed"]].itertuples(index=False,name=None))==set(JOBS) and len(raw)==len(JOBS),"matrix")
    check((raw.ms>=raw.peak_payload_ms).all(),"below directed link time")
    p=raw.pivot(index=["size","seed"],columns=k,values="ms")
    a=raw.groupby(["size",k])
    table=a[["ms","actual_pct","ooo_pct","peak_LS_SL_MiB","all_cross_p99_us","ring_tail",
             "local_us","remote_us","notifications","limited_packets","peak_exit_share_pct","ecn_pct"]].mean()
    table["min_ms"]=a.ms.min()
    table["max_ms"]=a.ms.max()
    table["min_pair_pct"]=a.min_pair_pct.min()
    table["max_pair_pct"]=a.max_pair_pct.max()
    controls=[(0,"shortest"),(100,"uncapped")]
    if FINE:
        grid=p[list(CAPS[1:-1])]
        wins=grid.eq(grid.min(axis=1),axis=0).groupby(level="size").sum()
        table["grid_wins"]=wins.stack()
        controls.append((50,"cap50"))
    for cap,base in controls:
        gains=100*(1-p[list(CAPS)].div(p[cap],axis=0))
        for c in CAPS:
            label="uncapped" if c==100 else f"cap{c}"
            p[f"gain_{label}_vs_{base}_pct"]=gains[c]
        for s,c in table.index:
            vals=gains.loc[s][c]
            table.loc[(s,c),f"vs_{base}_pct"]=100*(1-table.at[(s,c),"ms"]/table.at[(s,cap),"ms"])
            table.loc[(s,c),f"worst_vs_{base}_pct"]=vals.min()
            table.loc[(s,c),f"best_vs_{base}_pct"]=vals.max()
    OUT.mkdir(exist_ok=True)
    raw.to_csv(OUT/"raw.csv",index=False)
    p.rename(columns={c:f"cap{c}_ms" if c<100 else "uncapped_ms" for c in CAPS}).to_csv(OUT/"paired.csv")
    table.to_csv(OUT/"summary.csv")
    print(table.round(4).to_string())


if __name__=="__main__":
    validate()
    jobs=[j for j in JOBS if (directory(*j)/"done.json").exists()]
    with ProcessPoolExecutor(5) as pool:
        list(pool.map(verify_job,[j for j in jobs if "force" in sys.argv or not (directory(*j)/"sample.csv").exists()]))
    print("verified",len(jobs),"/",len(JOBS))
    if len(jobs)==len(JOBS): summarize()
