"""Separate first-hop payload from borrowed transit on each LS directed link."""
from collections import Counter
import pandas as pd

from sweep import JOBS,OUT,original,directory,run
from verify import check,graph,read
from matrix import paths


def exits(job):
    s,c,seed=job
    rd=run.data_dir(original(*job),directory(*job))
    _,adj=graph(paths(s,"dp8")[0])
    destinations={int(r["src"]):int(r["dst"]) for r in read(rd/"detour_budget.csv")}
    local=Counter()
    via=Counter()
    for r in read(rd/"paths.csv"):
        route=tuple(map(int,r["route"].strip(":").split(":")))
        if len(route)==1: continue
        check(destinations[route[0]]==route[-1],"expected one cross-Leaf destination per source")
        edge=route[:2]
        if len(route)==5: via[edge]+=int(r["bytes"])
        else: local[edge]+=int(r["bytes"])
    links=[]
    for r in read(rd/"links.csv"):
        if r["type"]!="LS": continue
        a,b=int(r["src"]),int(r["dst"])
        kind="shared" if b in adj[destinations[a]] else "indirect"
        direct=local[a,b]
        borrowed=int(r["transit"])
        total=int(r["payload"])
        check(total==direct+via[a,b]+borrowed and (not direct or kind=="shared"),"LS attribution")
        links.append(dict(size=s,cap=c,seed=seed,leaf=a,spine=b,kind=kind,direct_MiB=direct/2**20,
                          detour_first_MiB=via[a,b]/2**20,relay_MiB=borrowed/2**20,total_MiB=total/2**20))
    check(sum(via.values())==sum(round(x["relay_MiB"]*2**20) for x in links),"2nd uplink")
    return links


def report(jobs):
    links=pd.DataFrame([row for j in jobs for row in exits(j)])
    data=links.groupby(["size","cap","kind"])[["direct_MiB","detour_first_MiB","relay_MiB","total_MiB"]].mean()
    if len(jobs)==len(JOBS):
        OUT.mkdir(exist_ok=True)
        links.to_csv(OUT/"uplinks.csv",index=False)
        data.to_csv(OUT/"port_means.csv")
    print(data.round(3).to_string())


if __name__=="__main__":
    report(JOBS)
