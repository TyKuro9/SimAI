"""Join validated records by the complete (size, pattern, strategy, seed) key."""
import json
import pandas as pd
from matrix import ROOT,JOBS,MODES,SEEDS,folder,check
from run import data_dir,config

KEYS=["size","name"]
SHORT=dict(zip(MODES,("short","diffr","aware")))


def data():
    records=[]
    configs=set()
    cases=pd.read_csv(ROOT/"cases.csv")
    bounds=pd.read_csv(ROOT/"bounds.csv")
    check(len(bounds)==len(cases)==len(JOBS)//(len(MODES)*len(SEEDS)),"incomplete LP")
    for job in JOBS:
        out=folder(*job)
        rd=data_dir(job)
        check(json.loads((out/"config.json").read_text())==config(job),"drift")
        configs.add((rd/"ns3.conf").read_text().replace(str(rd),"<dir>"))
        row=json.loads((out/"verified.json").read_text())
        check(tuple(row[k] for k in ("size","name","mode","seed"))==job,"job key")
        row.update(strategy=SHORT[row["mode"]],wall_seconds=json.loads((out/"done.json").read_text())["seconds"])
        records.append(row)
    check(len(configs)==1,"transport config mismatch")
    raw=pd.DataFrame(records).merge(cases,on=KEYS,validate="many_to_one").merge(bounds,on=KEYS,validate="many_to_one")
    check(len(raw)==len(JOBS) and raw.payload.eq(raw.total_bytes).all(),"missing runs/bytes")
    raw["lower_ms"]=raw.min_ms.where(raw.strategy=="short",raw.via_ms)
    check((raw.ms>=raw.lower_ms-1e-6).all(),"CCT below lower bound")
    raw["ecn_pct"]=100*raw.ecn_marked/raw.received
    raw["pfc_wire_pct"]=100*raw.pfc/raw.wire
    raw["feedback_wire_pct"]=100*raw.feedback/raw.wire
    raw["queue_KiB"]=raw.peak/1024
    raw["detour_pct"]=100*raw.detour_fraction
    raw["ooo_pct"]=100*raw.reorder_fraction
    raw["hotlink_over_nic"]=raw.peak_LS_SL_MiB*2**20/50e6/raw.nic_ms
    return raw


def summarize(raw):
    pairs=raw.pivot(index=KEYS+["seed"],columns="strategy",values="ms").reset_index()
    check(len(pairs)*len(MODES)==len(raw) and pairs.notna().all().all(),"unpaired")
    comparisons=[("short","diffr"),("short","aware"),("diffr","aware")]
    for base,new in comparisons:
        pairs[f"{new}_vs_{base}_pct"]=100*(1-pairs[new]/pairs[base])
    rows=[]
    for (s,w),p in pairs.groupby(KEYS):
        check(set(p.seed)==set(SEEDS),"missing seeds")
        row=dict(size=s,name=w)
        for m in SHORT.values():
            row[m+"_ms"]=p[m].mean()
            row[m+"_min_ms"]=p[m].min()
            row[m+"_max_ms"]=p[m].max()
        for base,new in comparisons:
            var=f"{new}_vs_{base}"
            gains=p[var+"_pct"]
            row[var+"_pct"]=100*(1-p[new].mean()/p[base].mean())
            row[var+"_best_pct"]=gains.max()
            row[var+"_worst_pct"]=gains.min()
            row[var+"_wins"]=int((gains>0).sum())
            row[var+"_consistent_2pct"]="faster" if gains.min()>2 else "slower" if gains.max()<-2 else "mixed_or_small"
        rows.append(row)
    cols=["ms","goodput_gbps","ring_tail","send_p50_us","send_p99_us","send_max_us","detour_pct",
          "fabric_byte_amplification","ooo_pct","queue_KiB","peak_LS_SL_MiB","hotlink_over_nic","ecn_pct",
          "fraction_rate_below_400","pfc","feedback","feedback_wire_pct","notifications","prefer",
          "deficit","pressure","predecessor_mean_us","predecessor_max_us","min_rate_gbps","cnp_acks","max_gap"]
    stats=raw.groupby(KEYS+["strategy"],as_index=False)[cols].mean()
    metadata=raw[KEYS+["fabric","MiB","senders","g_min","g_max","r_min","r_max","min_k","via_k",
                       "min_ms","via_ms"]].drop_duplicates()
    table=metadata.merge(pd.DataFrame(rows),on=KEYS,validate="one_to_one")
    return table,pairs,stats


if __name__=="__main__":
    raw=data()
    table,pairs,stats=summarize(raw)
    for name,df in [("raw",raw),("paired",pairs),("summary",table),("metrics",stats)]:
        df.to_csv(ROOT/f"{name}.csv",index=False)
    print(table[KEYS+["short_ms","diffr_ms","aware_ms","aware_vs_short_pct","aware_vs_diffr_pct"]].round(4).to_string(index=False))
    print("validated",len(raw),"runs",raw.sent.sum(),"packets")
