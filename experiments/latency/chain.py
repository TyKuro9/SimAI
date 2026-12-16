"""Follow the receive-to-forward chain of the final DP send (stride 16 at both sizes)."""
import pandas as pd
from fabric import ROOT, SEEDS, check, load
from batch import target

def trace(row):
    size, topo, policy = row["size"], row.topology, row.route
    path = target(size,topo,"dp64",policy,row.seed)
    qps = int(policy[1:])
    f = pd.read_csv(path/"stripe_metrics.csv",usecols=["orig_src","sport","source_nic","start_ns","finish_ns","cnp_count"])
    check(len(f)==row.QPs, "missing stripes")
    f["step"] = (f.sport-10000)//qps
    step = f.groupby(["orig_src","step"]).agg(t=("start_ns","min"),end=("finish_ns","max"),
                         first=("finish_ns","min"),nics=("source_nic","nunique"),cnps=("cnp_count","sum"))
    adj = load(size,topo)
    remote = {g:policy.startswith("X") or not adj[g].keys() & adj[(g+16)%size].keys() for g in range(size)}
    step["remote"] = step.index.get_level_values("orig_src").map(remote)
    step["us"] = (step.end-step.t)/1e3
    last,k = step.end.idxmax()
    check(k==2*(size//16-1)-1,"not the last step")
    keys = [((last-16*(k-j))%size,j) for j in range(k+1)]
    chain = step.loc[keys].reset_index()
    chain["gap_ns"] = chain.t-chain.end.shift(1,fill_value=step.t.min())
    total_ns = round(row.dp_ms*1e6)
    other = total_ns - (chain.end.iloc[-1]-step.t.min())
    check(chain.gap_ns.min()>=0 and other>=0 and
          other+chain.gap_ns.sum()+(chain.end-chain.t).sum()==total_ns, "inconsistent chain")
    chain.to_csv(path/"last_chain.csv",index=False)
    return dict(size=size,topology=topo,route=policy,seed=row.seed,ms=row.dp_ms,ring=last%16,
                local_steps=(~chain.remote).sum(),local_ms=chain.loc[~chain.remote,"us"].sum()/1e3,
                remote_steps=chain.remote.sum(),remote_ms=chain.loc[chain.remote,"us"].sum()/1e3,
                gaps_ms=chain.gap_ns.sum()/1e6,other_ms=other/1e6,
                step_p99_us=step.us.quantile(.99),tx_dual_send_fraction=step.nics.eq(2).mean(),
                observed_cnps=step.cnps.sum())

if __name__=="__main__":
    tables=[pd.read_csv(ROOT/f"dp64_{s}_{SEEDS[0]}.csv") for s in (256,576)]
    data=pd.DataFrame([trace(row) for _,row in pd.concat(tables).iterrows()])
    data.to_csv(ROOT/"last_chains.csv",index=False)
    print(data.round(4).to_string(index=False))
