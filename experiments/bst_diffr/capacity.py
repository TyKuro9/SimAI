"""Whole-collective splittable multicommodity capacity, without round barriers."""
from collections import Counter
from itertools import pairwise
from pathlib import Path

from verify import graph, paths_for, save, check


def solve(topo, demands, allow, target):
    import numpy as np
    from scipy.optimize import linprog
    from scipy.sparse import coo_matrix
    gpu,ports=graph(topo)
    # Unit = 1 MiB. Each directed link has capacity 1 unit per normalized time.
    paths=[]
    edges={(a,b):i for i,(a,b) in enumerate((a,b) for a in ports for b in ports[a])}
    constraints,rows,cols=[],[],[]
    for i,(a,b) in enumerate(demands):
        for p in paths_for(gpu[a],gpu[b],set(gpu.values()),ports):
            if not allow and len(p)==5:
                continue
            route=(a,*p,b)
            constraints.append(i)
            for edge in pairwise(route):
                rows.append(edges[edge])
                cols.append(len(paths))
            paths.append(route)
    n=len(paths)
    budget=coo_matrix(([1]*len(rows)+[-1]*len(edges),
                       (rows+list(range(len(edges))),cols+[n]*len(edges))),shape=(len(edges),n+1))
    conservation=coo_matrix((np.ones(n),(constraints,range(n))),shape=(len(demands),n+1))
    result=linprog([0]*n+[1],A_ub=budget,b_ub=np.zeros(len(edges)),A_eq=conservation,
                   b_eq=np.array(list(demands.values()))/2**20,method="highs")
    check(result.success,result.message)
    allocation=[]
    used=Counter()
    sent=Counter()
    for p,x in zip(paths,result.x[:-1]):
        if x>1e-10:
            sent[p[0],p[-1]]+=x
            allocation.append(dict(path=":".join(map(str,p)),MiB=x))
            for e in pairwise(p):
                used[e]+=x
    check(all(abs(sent[k]-v/2**20)<1e-6 for k,v in demands.items()),"LP demand conservation")
    check(abs(max(used.values())-result.fun)<1e-6,"LP physical bottleneck")
    save(target,allocation)
    return dict(paths=n,peak_MiB=result.fun,ms=result.fun*2**20/50e6,dual_gap=abs(result.fun-result.eqlin.marginals @ (conservation@result.x)))


def bounds():
    from dp import CASES,DEMAND,ROOT
    out=ROOT/"lp"
    out.mkdir(exist_ok=True,parents=True)
    rows=[]
    for case,(topo,g,q) in CASES.items():
        for allow in (False,True):
            label="one_relay" if allow else "minimal"
            r=solve(topo,DEMAND,allow,out/f"{case}_{label}.csv")
            rows.append(dict(case=case,paths_allowed=label,g=g,q=q,**r))
            print(rows[-1],flush=True)
    save(out/"bounds.csv",rows)
    return rows


if __name__=="__main__":
    bounds()
