"""Independent, splittable lower bound on collective wire time (no synchronization)."""
from collections import Counter
from itertools import pairwise
from concurrent.futures import ProcessPoolExecutor
import numpy as np
from scipy.optimize import linprog
from scipy.sparse import coo_matrix
from matrix import ROOT, paths, demands, graph, save, check
from verify import read, paths_for, fabric_cdg


def solve(size,name):
    topo,_,_=paths(size,name)
    gpu,adj=graph(topo)
    tx,rx,need=Counter(),Counter(),Counter()
    for (a,b),v in demands(size,name).items():
        tx[a]+=v
        rx[b]+=v
        if gpu[a]!=gpu[b]: need[gpu[a],gpu[b]]+=v
    # Endpoint load is route-independent; all demands with the same Leaf pair
    # have identical remaining choices. Fractional splits can be disaggregated.
    unit=max(*tx.values(),*rx.values())
    leaves=set(gpu.values())
    edges={(a,b):i for i,(a,b) in enumerate((a,b) for a in adj for b in adj[a] if a not in gpu and b not in gpu)}
    result=dict(size=size,name=name,nic_ms=unit/50e6)
    for detour,label in [(False,"min"),(True,"via")]:
        pathlist=[]
        rows,cols,commodity=[],[],[]
        for j,(a,b) in enumerate(need):
            for p in paths_for(a,b,leaves,adj):
                if not detour and len(p)>3: continue
                for e in pairwise(p):
                    rows.append(edges[e])
                    cols.append(len(pathlist))
                pathlist.append(p)
                commodity.append(j)
        n=len(pathlist)
        cons=coo_matrix((np.ones(n),(commodity,range(n))),shape=(len(need),n+1))
        cap=coo_matrix(([1]*len(rows)+[-1]*len(edges),(rows+list(range(len(edges))),cols+[n]*len(edges))),
                       shape=(len(edges),n+1))
        rhs=np.array(list(need.values()))/unit
        lp=linprog([0]*n+[1],A_ub=cap,b_ub=np.zeros(len(edges)),A_eq=cons,b_eq=rhs,
                   bounds=[(0,None)]*n+[(1,None)],method="highs")
        check(lp.success,lp.message)
        check(max(abs(cons@lp.x-rhs))<1e-6 and max(cap@lp.x)<1e-6,"LP residual")
        dual=rhs@lp.eqlin.marginals+lp.lower.marginals[-1]
        check(abs(lp.fun-dual)<1e-6,"duality")
        result[label+"_k"]=lp.fun
        result[label+"_ms"]=lp.fun*unit/50e6
        result[label+"_paths"]=n
        save(ROOT/"lp"/f"{size}_{name}_{label}.csv",[
            dict(path=":".join(map(str,p)),payload_bytes=unit*v)
            for p,v in zip(pathlist,lp.x) if v>1e-10])
    check(result["via_k"]<=result["min_k"]+1e-6,"relaxation")
    print(size,name,result["min_k"],result["via_k"],flush=True)
    return result


def case(r):
    return solve(int(r["size"]),r["name"])


def fabric(r):
    s,k=r["size"],r["kind"]
    return dict(size=s,kind=k,**fabric_cdg(ROOT/"inputs"/s/(k+".topo")))


if __name__=="__main__":
    (ROOT/"lp").mkdir(exist_ok=True)
    with ProcessPoolExecutor(4) as pool:
        save(ROOT/"bounds.csv",list(pool.map(case,read(ROOT/"cases.csv"))))
        save(ROOT/"dependencies.csv",list(pool.map(fabric,read(ROOT/"fabrics.csv"))))
