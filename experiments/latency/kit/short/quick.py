"""Compare matched 1F1B schedules. Capacity estimates stay separate from ns-3."""
from design import *
from concurrent.futures import ThreadPoolExecutor
import subprocess
import pandas as pd

OUT=BASE/"quick"
COMPONENTS=["compute","tp","dp","pp","ep","update"]
def simulate(job):
    s,m,n,r,seed=job
    cfg=PROFILES/f"{s}_{m}.schedule"
    path=OUT/f"{s}_{m}_P0_{r}_{seed}_{n}.csv"
    subprocess.run([BASE/"build/native_screen",cfg,PROFILES/f"{s}_{n}.graph",PROFILES/f"{s}.tokens",
                    r[1:],str(seed),path],check=True,timeout=600)
    events=read(path)
    volumes=[row for row in read(BASE/"traffic.csv") if int(row["size"])==s and row["model"]==m]
    check(len(events)==len(volumes)==7,"step count")
    for i,(row,expected) in enumerate(zip(events,volumes)):
        check(i==int(row["step"])==int(expected["step"]),"step order")
        for k in ("dp_bytes","pp_bytes","ep_bytes"):check(int(row[k])==int(expected[k]),k)
        check(sum(int(row["hop"+str(h)]) for h in (2,3,4))==int(expected["total_bytes"]),"physical volume")
        total=sum(float(row[f"critical_{k}_ms"]) for k in COMPONENTS)
        check(abs(total-float(row["elapsed_ms"]))<1e-6,"critical path")
    def avg(field):return sum(float(row[field]) for row in events[2:])/5
    expert=avg("critical_expert_dp_ms")
    return dict(size=s,model=m,topology=n,route=r,seed=seed,placement="P0",trace=sha(cfg),
                expert_dp_ms=expert,shared_dp_ms=avg("critical_dp_ms")-expert,
                estimated_5step_ms=5*avg("elapsed_ms"),estimated_step_ms=avg("elapsed_ms"),
                step0_ms=float(events[0]["elapsed_ms"]),
                **{role+"_ms":avg("critical_"+role+"_ms") for role in COMPONENTS})

def summarize(rows):
    df=pd.DataFrame(rows)
    keys=["size","model","route","seed","placement","trace"]
    baseline=df.loc[df.topology=="ROFT",keys+["estimated_5step_ms"]].rename(columns={"estimated_5step_ms":"ref"})
    paired=df.merge(baseline,on=keys,how="left",validate="m:1")
    check(len(paired)==220 and paired.ref.notna().all(),"missing pairs")
    paired["norm"]=paired.estimated_5step_ms/paired.ref
    paired.to_csv(BASE/"estimates.csv",index=False)
    keys=["size","model","route","topology"]
    g=paired.groupby(keys)
    check(all(len(part)==5 and set(part.seed)==set(SEEDS) for _,part in g),"unpaired seeds")
    tab=g[["estimated_5step_ms","estimated_step_ms","dp_ms","shared_dp_ms","expert_dp_ms","pp_ms","ep_ms","tp_ms","compute_ms","update_ms","norm"]].median()
    tab["min_norm"]=g.norm.min()
    tab["max_norm"]=g.norm.max()
    tab["min_ms"]=g.estimated_step_ms.min()
    tab["max_ms"]=g.estimated_step_ms.max()
    tab=tab.reset_index().sort_values(["size","model","route","estimated_step_ms","topology"])
    tab.to_csv(BASE/"summary.csv",index=False)
    print(tab[["size","model","route","topology","estimated_step_ms","dp_ms","pp_ms","ep_ms","norm","min_norm","max_norm"]].round(6).to_string(index=False))

if __name__=="__main__":
    OUT.mkdir(exist_ok=True)
    jobs=[(s,m,n,r,seed) for s in SIZES for n in NETWORKS[s] for m,r,seed in product(MODELS,("E1","E4"),SEEDS)]
    with ThreadPoolExecutor(12) as pool:summarize(list(pool.map(simulate,jobs)))
