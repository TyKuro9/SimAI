"""Generate identical logical groups before looking at any switch adjacency."""
from collections import Counter
from itertools import permutations
import random
import sys
from fabric import ROOT,REPO,SEEDS,NAMES,TARGET,MIB,base,check,load,write_csv
sys.path.insert(0,str(REPO/"scripts"))
from run_pp_validation import workload

ORDERS=("DP-first","PP-first","random")
def members(size,order,d,p):
    # SimAI native numbering is ((d * PP + p) * 8 + rail).
    check(d*p*8==size,"parallelism")
    sn=list(range(size//8))
    if order=="random":
        random.Random(SEEDS[0]).shuffle(sn)
    if order=="DP-first": sn=[stage*d+rep for rep in range(d) for stage in range(p)]
    check(sorted(sn)==list(range(size//8)),"not a permutation")
    return sn

def groups(size,order,cross):
    servers=members(size,order,8,size//64)
    teams=[]
    for pg in range(size//64):
        for rail in range(8):
            group=[servers[i*size//64+pg]*8+(rail+i*int(cross))%8 for i in range(8)]
            check(len(set(g//8 for g in group))==8,"server reuse")
            check(len(set(g%8 for g in group))==(8 if cross else 1),"rail")
            teams.append(group)
    check(sorted(g for group in teams for g in group)==list(range(size)),"membership")
    return teams

def demands(teams,skew=False):
    for group in teams:
        for g in group:
            targets=[y for y in group if g!=y]
            for i,y in enumerate(targets):
                # Keep the row sum exact; 32 MiB to the first eligible expert, 4 MiB to each remaining one.
                yield g,y,((32 if i==0 else 4) if skew else 8)*MIB

def audit_groups(size,order,cross,teams):
    pairs=list(demands(teams))
    rows=[]
    for name in NAMES+(("MixFull",) if size==576 else ()):
        adj=load(size,name)
        histogram=Counter()
        for a,b,num in pairs:
            if adj[a].keys() & adj[b].keys(): hop=2
            elif any(y in adj[x] for x in adj[a] for y in adj[b]): hop=3
            elif any(adj[x].keys() & adj[y].keys() for x in adj[a] for y in adj[b]): hop=4
            else: hop=0
            histogram[hop]+=1
        unreachable=histogram[0]
        check(unreachable==(len(pairs) if name=="RO" and cross else 0),"unexpected infeasible")
        rows.append(dict(size=size,topology=name,order=order,kind="cross" if cross else "same",
                         pairs=len(pairs),two=histogram[2],three=histogram[3],four=histogram[4],
                         unreachable=unreachable,two_pct=100*histogram[2]/len(pairs),
                         xi_cross=1-histogram[2]/len(pairs),status="infeasible" if unreachable else "reachable"))
    return rows

def make(size):
    folder=base(size)
    template,ga,pp,_=workload("pp_ga12")
    for vol in (1,8,32):
        header,*rows=template.splitlines()
        header=header.replace("all_gpus: 256",f"all_gpus: {size}").replace("pp_comm: 16384",f"pp_comm: {vol*MIB}")
        check(f"pp_comm: {vol*MIB} " in header,"PP size")
        # Keep the control's 1F1B event table but discard synthetic compute.
        for i in range(1,len(rows)):
            z=rows[i].split()
            for c in (2,5,8): z[c]="0"
            rows[i]=" ".join(z)
        (folder/f"pp{vol}.txt").write_text("\n".join([header,*rows])+"\n")
    stats=[]
    for order in ORDERS:
        for cross in (False,True):
            teams=groups(size,order,cross)
            stats.extend(audit_groups(size,order,cross,teams))
            for skew in ([False,True] if cross else [False]):
                pattern="hot" if skew else "cross" if cross else "same"
                flows=list(demands(teams,skew))
                volume=Counter()
                proxy=Counter()
                for a,b,v in flows:
                    volume[a]+=v
                    proxy[a//8*8+b%8]+=v
                check(len(flows)==size*7 and set(volume.values())=={56*MIB},"row bytes")
                if not skew: check(len(proxy)==size and set(proxy.values())=={56*MIB},"PXN imbalance")
                (folder/f"{pattern}_{order}.pairs").write_text("".join(f"{a} {b} {v}\n" for a,b,v in flows))
        for model,stages in (("dp",2),("pp",8),("dense",8),("moe",2)):
            d=size//(8*stages)
            ep=(4 if size==576 else 8) if model=="moe" else 1
            nodes=members(size,order,d,stages)
            layout=[dict(logical_sn=i,physical_sn=sn,stage=i%stages,replica=i//stages,
                         ep_rank=(i//stages)%ep,expert_dp_rank=i//stages//ep) for i,sn in enumerate(nodes)]
            write_csv(folder/f"{model}_{order}.csv",layout)
    return stats

if __name__=="__main__":
    write_csv(ROOT/"coverage.csv",[x for s in TARGET for x in make(s)])
