"""Necessary bounds on the aggregate detour fraction at the splittable optimum."""
from collections import Counter
from matrix import ROOT,paths,demands,graph,check,save
from verify import read


def budget(row):
    size,name=int(row["size"]),row["name"]
    gpu,adj=graph(paths(size,name)[0])
    leaves=set(gpu.values())
    uplinks=sum(len(adj[v]-set(gpu)) for v in leaves)
    t=float(row["via_ms"])*50e6
    demand=Counter()
    for (a,b),vol in demands(size,name).items():
        if gpu[a]!=gpu[b]:
            demand[gpu[a],gpu[b]]+=vol
    remote=sum(demand.values())
    # Each direct direction has at most g distinct LS links. Detours
    # share the overall LS budget with the first uplinks of every flow.
    must=sum(max(0,vol-len(adj[a]&adj[b])*t) for (a,b),vol in demand.items())
    least=must/remote
    most=max(0,min(1,uplinks*t/remote-1))
    split=0
    delivered=Counter()
    for part in read(ROOT/"lp"/f"{size}_{name}_via.csv"):
        p=tuple(map(int,part["path"].split(":")))
        vol=float(part["payload_bytes"])
        delivered[p[0],p[-1]]+=vol
        if len(p)==5: split+=vol
    check(delivered.keys()==demand.keys() and all(abs(delivered[k]-v)<.1 for k,v in demand.items()),"LP bytes")
    check(least-1e-7<=split/remote<=most+1e-7,"split budget")
    return dict(size=size,name=name,remote_bytes=remote,uplinks=uplinks,bytes_per_link=t,
                necessary_min_pct=round(100*least,8),necessary_max_pct=round(100*most,8),
                one_lp_solution_pct=round(100*split/remote,8))


if __name__=="__main__":
    save(ROOT/"budget.csv",[budget(r) for r in read(ROOT/"bounds.csv")])
