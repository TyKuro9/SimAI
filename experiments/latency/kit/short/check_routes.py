"""Rebuild every network demand of the launch step with the Python kit selector."""
from design import *
from protocol import Paths,choose
from collections import Counter,defaultdict
from statistics import mean
from concurrent.futures import ProcessPoolExecutor

def demands(s,m,divisor=1):
    info=json.loads((PROFILES/f"{s}_{m}.json").read_text())
    p,d,e=info["PP"],info["DP_total"],info["EP"]
    pp,grad,expert=read_payloads((ROOT/f"inputs/{s}/{m.lower()}.txt").read_text())
    check(divisor in (1,1024) and all(v%divisor==0 for v in (pp,grad,expert)),"payload divisor")
    pp,grad,expert=pp//divisor,grad//divisor,expert//divisor
    # PP messages include separate forward and backward IDs.
    for team in scaled.read_group(s,"PP" if m=="Dense" else "MoE_PP"):
        for j,(a,b) in enumerate(zip(team,team[1:])):
            for k in range(GA):
                yield "PP",f"PP:0:{j}:{k}",a,b,pp
                yield "PP",f"PP:0:{j+1}:{k+GA}",b,a,pp
    if e>1:
        tokens=np.fromfile(PACKET/f"{s}.tokens",dtype="<u2").reshape(p,GA,d,e)
        for g in scaled.read_group(s,"MoE_EP"):
            stage=g[0]//8%p
            for mb in range(GA):
                for src in g:
                    for idx,dst in enumerate(g):
                        if src==dst:continue
                        amount=int(tokens[stage,mb,src//8//p,idx])*(1024//divisor)
                        if amount==0:continue
                        for pos in (mb,GA+mb):
                            yield "EP",f"EP:0:{stage}:{pos}:0",src,dst,amount
                            yield "EP",f"EP:0:{stage}:{pos}:1",dst,src,amount
    for part,total in enumerate([grad,expert]):
        if total==0:continue
        teams=scaled.read_group(s,"MoE_EDP" if part else m+"_DP")
        for g in teams:
            stage=g[0]//8%p
            base,extra=divmod(total//2,len(g))
            for k in range(2*(len(g)-1)):
                for j,(a,b) in enumerate(zip(g,g[1:]+g[:1])):
                    amount=2*(base+int((j-k)%len(g)<extra))
                    yield ("EDP" if part else "DP"),f"DP:0:{stage}:{part}:{k}",a,b,amount

def verify(job):
    s,m,n=job
    ps=Paths(s,n)
    edges=defaultdict(Counter)
    stats=defaultdict(Counter)
    inputs={}
    for role,label,a,b,num in demands(s,m):
        opts=ps.bundles(a,b)
        check(opts and a%8==b%8,"rail alignment")
        key=role,label
        for j in range(4):
            v=num//4+int(j<num%4)
            path=choose(opts,"E4",17,f"{label}:{a}:{b}",j)
            stats[role][len(path)+1]+=v
            if role in ("DP","EDP"):
                inputs[key]=max(inputs.get(key,0),num)
                for src,dst in zip(path,path[1:]):
                    edges[key][src,dst]+=v
        if role in ("DP","EDP") and key not in edges:edges[key]=Counter()
    totals=sum(stats.values(),Counter())
    r=read(BASE/f"quick/{s}_{m}_P0_E4_17_{n}.csv")[0]
    check(all(int(r["hop"+str(k)])==totals[k] for k in (2,3,4)),"C++ / Python route drift")
    check(int(r["dp_bytes"])==sum(stats["DP"].values())+sum(stats.get("EDP",{}).values()),"gradient drift")
    check(int(r["pp_bytes"])==sum(stats["PP"].values()) and int(r["ep_bytes"])==sum(stats.get("EP",{}).values()),"traffic drift")
    result=[]
    for role,c in stats.items():
        ratios=[max((v*400/float(ps.graph[u][w]) for (u,w),v in used.items()),default=0)/inputs[key]
                for key,used in edges.items() if key[0]==role]
        result.append(dict(size=s,model=m,topology=n,role=role,seed=17,step=0,bytes=sum(c.values()),
                           hop2=c[2],hop3=c[3],hop4=c[4],multi_switch_pct=100*(c[3]+c[4])/sum(c.values()),
                           mean_stage_peak=mean(ratios) if ratios else None,max_stage_peak=max(ratios,default=None)))
    ps.segment.cache_clear()
    return result

if __name__=="__main__":
    jobs=[(s,m,n) for s in SIZES for m in MODELS for n in NETWORKS[s]]
    with ProcessPoolExecutor(8) as pool:rows=[r for group in pool.map(verify,jobs) for r in group]
    write_csv(BASE/"paths.csv",rows)
    print(len(jobs),"launch steps checked; per-stage limits exclude other overlapping phases")
