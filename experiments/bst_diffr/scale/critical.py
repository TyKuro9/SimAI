"""Trace the predecessor chain behind the last completed logical DP send."""
import json
import numpy as np
import pandas as pd
from matrix import ROOT,JOBS,folder,graph,paths,is_dp,check
from run import data_dir


def chain(job,out=None):
    size,name,mode,seed=job
    out=out or folder(*job)
    record=json.loads((out/"verified.json").read_text())
    gpu,_=graph(paths(size,name)[0])
    step=pd.read_csv(data_dir(job,out)/"steps.csv")
    step["dst"]=(step.src+size//16)%size
    step["local"]=step.src.map(gpu)==step.dst.map(gpu)
    step["src_leaf"]=step.src.map(gpu)
    step["dst_leaf"]=step.dst.map(gpu)
    step["next_launch_ns"]=step.groupby("src").start.shift(-1)
    step["overlaps_next"]=step.next_launch_ns<step.finish
    last=step.loc[step.finish.idxmax()]
    stride=size//16
    k=np.arange(30)
    src=(int(last.src)-(29-k)*stride)%size
    indices=pd.MultiIndex.from_arrays([src,k])
    key=step.set_index(["src","step"],drop=False).loc[indices].copy()
    check(last.step==29 and key.local.sum()==15 and
          (key.predecessor_finish.to_numpy()[1:]==key.finish.to_numpy()[:-1]).all(),"ring continuity")
    check(key.launch_minus_predecessor_ns.min()>=0,"overlapping predecessor")
    total_ns=round(record["ms"]*1e6)
    post=total_ns-(last.finish-key.predecessor_finish.iloc[0])
    check(post>=0 and post+key.launch_minus_predecessor_ns.sum()+key.duration_ns.sum()==total_ns,"chain timing")
    key.insert(0,"size",size)
    key.insert(1,"name",name)
    key.insert(2,"mode",mode)
    key.insert(3,"seed",seed)
    remote=key[~key.local]
    local=key[key.local]
    result=dict(size=size,name=name,mode=mode,seed=seed,cct_us=total_ns/1e3,
                local_us=local.duration_ns.sum()/1e3,remote_us=remote.duration_ns.sum()/1e3,
                local_overlaps=int(local.overlaps_next.sum()),
                local_max_us=local.duration_ns.max()/1e3,
                min_gap_ns=key.launch_minus_predecessor_ns.min(),max_gap_ns=key.launch_minus_predecessor_ns.max(),
                launch_us=key.launch_minus_predecessor_ns.sum()/1e3,post_us=post/1e3,
                cross_qp_tail_us=remote.qp_tail_ns.sum()/1e3,slowest_cross_us=remote.duration_ns.max()/1e3,
                all_cross_p50_us=step[~step.local].duration_ns.median()/1e3,
                all_cross_p99_us=step[~step.local].duration_ns.quantile(.99)/1e3,
                slow_ring=int(last.ring))
    return result,key


def report():
    results,frames=zip(*(chain(j) for j in JOBS if is_dp(j[1])))
    pd.DataFrame(results).to_csv(ROOT/"critical.csv",index=False)
    pd.concat(frames).to_csv(ROOT/"critical_steps.csv",index=False)

if __name__=="__main__":
    report()
