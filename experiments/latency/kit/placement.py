"""Fixed logical training graph; only the input rank-to-SN permutation changes."""
from scaled import *
import pandas as pd

OUT=HERE/"placement"

def order(s,kind,placement):
    original=read(SRC/f"maps/{s}_{kind}_P0.csv")
    altered=read(SRC/f"maps/{s}_{kind}_{placement}.csv")
    mapping=[-1]*s
    check(len(original)==len(altered)==s,"incomplete placement")
    for a,b in zip(original,altered):
        check(all(a[k]==b[k] for k in a if k not in ("sn","gpu")),"logical mesh changed")
        x,y=int(a["gpu"]),int(b["gpu"])
        check(x%8==y%8,"changed TP lane")
        mapping[x]=y
    check(sorted(mapping)==list(range(s)) and all(mapping[i]//8==mapping[i//8*8]//8 for i in range(s)),"SN mapping")
    patterns=["Dense_DP","PP"] if kind=="Dense" else ["MoE_DP","MoE_EDP","MoE_EP","MoE_PP"]
    for grouping in patterns:
        moved=[[mapping[g] for g in team] for team in read_group(s,grouping)]
        target=json.loads((SRC/f"groups/{s}_{grouping}_{placement}.json").read_text())
        check(sorted(moved)==sorted(target),"order mismatch: "+grouping)
    return mapping

def graph_path(item):
    s,k,n,pl=item
    return OUT/f"{s}_{k}_{n}_{pl}.graph"

def prepare(item):
    s,k,n,pl=item
    mapping=order(s,k,pl)
    graph=graph_path(item)
    paths(s,n,physical=mapping,output=graph)
    ps=Paths(s,n)
    def cross(group,ring):
        short=total=0
        for team in read_group(s,group):
            pairs=zip(team,team[1:]+team[:1]) if ring else zip(team,team[1:])
            for a,b in pairs:
                bundles=ps.bundles(mapping[a],mapping[b])
                total+=1
                short+=sum(len(lane[0])==1 for lane in bundles)/len(bundles)
        return 1-short/total
    f=cross(k+"_DP",True)
    g=cross("PP" if k=="Dense" else "MoE_PP",False)
    ps.segment.cache_clear()
    return dict(size=s,model=k,topology=n,placement=pl,dp_cross=f,pp_cross=g,
                mapping_sha=sha(SRC/f"maps/{s}_{k}_{pl}.csv"),graph_sha=sha(graph))

def simulate(job):
    item,seed=job
    s,k,n,pl=item
    return run((s,k,n,"E4",seed),placement=pl,out=OUT,graph=graph_path(item))

def analyze():
    data=pd.read_csv(OUT/"estimated.csv")
    base=pd.read_csv(FAST/"estimated.csv").query("size in (256,576) and route=='E4'")
    all_cells=pd.concat([data,base],ignore_index=True)
    check(len(all_cells)==330 and all_cells.experiment.is_unique,"panel coverage")
    for r in data.itertuples():
        original=FAST/(r.experiment.replace("_"+r.placement+"_","_P0_")+".csv")
        a=read(original)
        b=read(OUT/(r.experiment+".csv"))
        check(len(a)==len(b)==7,"step count")
        for u,v in zip(a,b):
            check(all(u[key]==v[key] for key in ("step","pp_bytes","dp_bytes","ep_bytes","tp_logical_bytes")),"volume drift")
            check(abs(sum(float(v[key]) for key in v if key.startswith("critical_"))-float(v["elapsed_ms"]))<1e-6,"chain sum")
    dims=["size","model","topology","trace","seed"]
    measures=["estimated_5step_ms","critical_compute_ms","critical_dp_ms","critical_ep_ms","critical_pp_ms","critical_tp_ms","critical_update_ms"]
    ref=base[dims+measures]
    merged=all_cells.merge(ref,on=dims,how="left",validate="m:1",suffixes=("","_P0"))
    check(not merged.estimated_5step_ms_P0.isna().any(),"unpaired")
    for m in measures:merged["delta_"+m]=merged[m]-merged[m+"_P0"]
    merged["gain_pct"]=100*(1-merged.estimated_5step_ms/merged.estimated_5step_ms_P0)
    baseline=all_cells[all_cells.topology=="ROFT"]
    ref_keys=["size","model","trace","placement","route","seed"]
    merged=merged.merge(baseline[ref_keys+["estimated_5step_ms"]].rename(columns={"estimated_5step_ms":"roft_ms"}),on=ref_keys,how="left",validate="m:1")
    merged["ratio_vs_ROFT"]=merged.estimated_5step_ms/merged.roft_ms
    check(merged.ratio_vs_ROFT.notna().all(),"unmatched ROFT")
    merged.to_csv(OUT/"paired.csv",index=False)
    keys=["size","model","topology","placement"]
    rows=merged.groupby(keys)
    check(rows.ngroups==66 and rows.seed.nunique().eq(5).all(),"seed coverage")
    table=rows[measures+["delta_"+m for m in measures]+["gain_pct","ratio_vs_ROFT"]].median().reset_index()
    table=table.merge(pd.read_csv(OUT/"mappings.csv"),on=keys,validate="1:1")
    check(len(table)==66,"mapping coverage")
    table.to_csv(OUT/"medians.csv",index=False)
    print(table[table.topology.isin(["Mix","MixFull","ROFT"])][keys+["dp_cross","pp_cross","gain_pct","delta_critical_dp_ms","delta_critical_pp_ms",
          "delta_critical_ep_ms"]].round(5).to_string(index=False))

if __name__=="__main__":
    check(CRITICAL and FACTOR==16,"use LAT_CRITICAL=1 LAT_SHRINK=16")
    OUT.mkdir(exist_ok=True)
    if sys.argv[1]=="run":
        items=[(s,k,n,pl) for s in (256,576) for k,n,pl in product(("Dense","MoE"),
               ("Mix","ROFT","HPN","RO","ZCube")+(("MixFull",) if s==576 else ()),("P0","P1","PR"))]
        with ProcessPoolExecutor(3) as pool:
            write_csv(OUT/"mappings.csv",list(pool.map(prepare,items)))
        jobs=product([item for item in items if item[-1]!="P0"],(17,37,59,83,109))
        with ThreadPoolExecutor(int(os.environ.get("LAT_JOBS",6))) as pool:
            write_csv(OUT/"estimated.csv",list(pool.map(simulate,jobs)))
    analyze()
