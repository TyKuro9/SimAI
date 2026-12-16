"""Join audited cells, preserving structural infeasibility, missing results and paired seeds."""
import json
from itertools import product
from concurrent.futures import ProcessPoolExecutor
import sys
import pandas as pd
from fabric import ROOT, NAMES, TARGET, SEEDS, check, base, sha, audit
from batch import target, POLICIES
from dp_audit import measured
from sensitivity import jobs as sensitivity_jobs

KEY = ["size", "topology", "task", "route", "seed", "placement"]
ROUTES = ("E1", "E4", "A4", "D4")
TASKS = ("dp64", "pp8", "same", "cross", "pxn", "dense", "moe")

def read(name):
    return pd.read_csv(ROOT/name)

def save(df, name):
    df.to_csv(ROOT/name,index=False)

def plan():
    coverage = read("coverage.csv")
    rows = []
    for size in TARGET:
        for name in NAMES + (("MixFull",) if size==576 else ()):
            hw = audit(size, name)
            for task, route, seed in product(TASKS, ROUTES, SEEDS):
                placement = "PP-first"
                if task in ("same","cross","pxn"):
                    pattern = "cross" if task=="pxn" else task
                    load = base(size)/f"{pattern}_{placement}.pairs"
                    kind = "same" if task=="pxn" else pattern
                    stamp, = coverage.loc[(coverage["size"]==size)&(coverage.topology==name)&
                                 (coverage.order==placement)&(coverage.kind==kind),"status"]
                    feasible = stamp == "reachable"
                else:
                    load = base(size)/f"{task}.txt"
                    feasible = True
                second = size == 256 and seed == SEEDS[0] and route in ("E1","E4") and feasible
                rows.append(dict(size=size,topology=name,task=task,route=route,seed=seed,placement=placement,
                                 stage1=second and task=="dp64",stage2=second,
                                 panel="module" if name=="MixFull" else "main",
                                 feasible=feasible,topology_sha256=hw["sha256"],workload_sha256=sha(load)))
    df = pd.DataFrame(rows)
    check(not df.duplicated(KEY).any(), "duplicate experiment key")
    check((df.stage1.sum(),df.stage2.sum())==(10,68), "stage definitions")
    check(df[df.feasible].groupby("panel").size().to_dict()=={"main":2720,"module":140},"matrix size")
    return df


def refresh_dp():
    with ProcessPoolExecutor(5) as pool:
        for s in (256,576):
            jobs = list(product((s,), NAMES+(("MixFull",) if s==576 else ()), ("dp64",), ("E1","E4"), SEEDS[:1]))
            jobs.extend((s,"ZCube","dp64",route,SEEDS[0]) for route in ("X1","X4"))
            save(pd.DataFrame(pool.map(measured,jobs)),f"dp64_{s}_{SEEDS[0]}.csv")
        save(pd.DataFrame(pool.map(measured,sensitivity_jobs())),"sensitivity.csv")


def collect():
    dp = pd.concat([read(f"dp64_{s}_{SEEDS[0]}.csv") for s in (256,576)] + [read("sensitivity.csv")])
    dp["task"] = dp.work.str.split("_").str[0]
    dp["ms"] = dp.dp_ms
    pp = read("pp8_256.csv").assign(task="pp8",placement="PP-first")
    check(pp.verified.all() and pp.compute_ticks.eq(0).all(),"PP verification")
    a2a = read("a2a_routes.csv").rename(columns={"pattern":"task","time_ms":"ms"})
    check(a2a.status.eq("verified").all(), "A2A verification")
    observed = pd.concat([x[KEY+["ms"]] for x in (dp,pp,a2a)],ignore_index=True)
    check(not observed.duplicated(KEY).any() and observed.ms.gt(0).all(), "duplicate or invalid measurement")
    configs = set()
    provenance = []
    for r in observed.itertuples(index=False):
        if r.task.startswith(("dp","pp")):
            work = r.task if r.placement=="PP-first" else f"{r.task}_{r.placement}"
            d = target(r.size,r.topology,work,r.route,r.seed)
            check((d.parent/"ok.json").exists(), "missing run")
            check((d/"rings.csv").exists() if work.startswith("dp") else (d/"fct.txt").exists(),"audit")
            meta = json.loads((d.parent/"config.json").read_text())
            topo = meta["topology"]
        else:
            d = ROOT/"runs"/str(r.size)/"a2a"/r.placement/r.task/r.route/str(r.seed)/r.topology
            check((d/"directed_links.csv").exists() and
                  abs(json.loads((d/"verified.json").read_text())["time_ms"]-r.ms)<1e-9,"A2A receipt")
            meta = json.loads((d/"meta.json").read_text())
            topo = meta["topo"]
        configs.add((d/"ns3.conf").read_text().replace(str(d),"<cell>"))
        provenance.append((topo,meta["workload"],meta["binary"],str(d.relative_to(ROOT))))
    check(len(configs)==1,"different transport parameters")
    (ROOT/"transport.conf").write_text(configs.pop())
    observed[["observed_topo","observed_work","binary_sha256","directory"]] = provenance
    records = sorted((ROOT/"runs").glob("*/a2a/*/*/*/*/*/verified.json"))
    omitted = pd.DataFrame([json.loads(f.read_text()) for f in records]).query('status == "infeasible"')
    save(omitted,"infeasible.csv")
    check(len(records)==len(a2a)+len(omitted),"refresh replay_audit.py")
    check(len(list((ROOT/"runs").glob("*/[dp]p*/*/*/*/ok.json")))==len(dp)+len(pp),"missing DP/PP audits")
    sensitivity = dp[dp.task=="dp16"]
    check(len(sensitivity)==len(sensitivity_jobs()), "incomplete DP sensitivity")
    t = sensitivity.groupby(["placement","route"]).agg(n=("seed","size"),cct_ms=("ms","mean"),
            min_ms=("ms","min"),max_ms=("ms","max"),tail=("tail","mean"),xi=("xi_cross","mean"),
            peak=("peak_inter_MiB","mean"),effective=("effective_paths","mean"),nic_bound_ms=("nic_bound_ms","mean"))
    check(t.n.eq(len(SEEDS)).all(),"incomplete paired experiment")
    save(t.reset_index(),"sensitivity_summary.csv")
    qp = a2a[(a2a.task=="cross")&(a2a.topology=="Mix")&(a2a["size"]==256)]
    q = qp.groupby("qps_per_send").agg(n=("seed","size"),mean_ms=("ms","mean"),min_ms=("ms","min"),
                max_ms=("ms","max"),mean_paths=("mean_paths","mean"),effective=("effective_paths","mean"),
                peak_MiB=("peak_inter_MiB","mean"),link_bound_ms=("link_bound_ms","mean")).reset_index()
    if (ROOT/"qp.csv").exists():
        check(q.qps_per_send.tolist()==[1,2,4,8,16,32] and all(set(x.seed)==set(SEEDS)
              for _,x in qp.groupby("qps_per_send")), "missing paired QPs")
    save(q,"qp_summary.csv")
    print(t.to_string(),q.to_string(),sep="\n")
    return observed


def index():
    grid = plan().merge(collect(),on=KEY,how="outer",validate="1:1")
    extra = grid.panel.isna()
    for target_col,source in [("topology_sha256","observed_topo"),("workload_sha256","observed_work")]:
        both = ~extra & grid.ms.notna()
        check(grid.loc[both,target_col].eq(grid.loc[both,source]).all(), "manifest mismatch")
        grid.loc[extra,target_col]=grid.loc[extra,source]
        del grid[source]
    check(grid.loc[grid.feasible==False,"ms"].isna().all(),"infeasible measured")
    grid.loc[extra,["panel","feasible","stage1","stage2"]]=["supplement",True,False,False]
    grid["status"] = "pending"
    grid.loc[grid.feasible==False,"status"]="infeasible"
    grid.loc[grid.ms.notna(),"status"]="verified"
    grid["metric"]="communication_ms"
    grid.loc[grid.task.isin(["dense","moe"]),"metric"]="training_jct_ms"
    for i, r in grid.loc[grid.metric=="training_jct_ms"].iterrows():
        d=target(r["size"],r.topology,r.task,r.route,r.seed)
        if not (d/"training.json").exists(): continue
        result=json.loads((d/"training.json").read_text())
        check(result["verified"] and result["profile_verified"] and result["steps"]==5 and
              result["topology_sha256"]==r.topology_sha256 and result["workload_sha256"]==r.workload_sha256, "training provenance")
        grid.loc[i,["status","ms","binary_sha256","directory","iteration_ms","tokens_s"]]=[
            "verified",result["JCT_ms"],result["binary_sha256"],str(d.relative_to(ROOT)),result["iteration_ms"],result["tokens_s"]]
    tr=grid.loc[(grid.metric=="training_jct_ms")&(grid.status=="verified")].copy()
    if len(tr):
        match=["size","task","route","seed","placement"]
        reference=tr.loc[tr.topology=="ROFT",match+["ms"]].rename(columns={"ms":"roft_ms"})
        tr=tr.merge(reference,on=match,how="left",validate="m:1")
        tr["norm_jct"]=tr.ms/tr.roft_ms
        save(tr,"training.csv")
    save(grid,"matrix.csv")
    save(grid[grid.ms.notna()][KEY+["panel","metric","ms","directory"]],"verified.csv")
    print(pd.crosstab(grid.panel,grid.status).to_string())
    for stage in ("stage1","stage2"):
        subset=grid[grid[stage]==True]
        print(stage,subset.ms.count(),"/",len(subset))
    print("Unique measured cells:",grid.ms.count())

if __name__=="__main__":
    if sys.argv[1:]==["--refresh-dp"]: refresh_dp()
    index()
