"""Paired Mix DP16 MiB controls: change either routing or placement, never both."""
from itertools import product
import csv
from fabric import base,SEEDS,check,load
from batch import execute

def place(s,n,placement):
    # SimAI uses logical GPU IDs. Reindex the physical SN bundles, retaining
    # every rail and the physical port order, and give each bundle its own NV.
    name=n+"_"+placement
    path=base(s)
    with (path/f"dp_{placement}.csv").open() as f:
        inverse={int(r["physical_sn"]):int(r["logical_sn"]) for r in csv.DictReader(f)}
    check(sorted(inverse.values())==sorted(inverse)==list(range(s//8)),"not a permutation")
    def logical(x):
        if x<s:return inverse[x//8]*8+x%8
        if x<s+s//8:return s+inverse[x-s]
        return x
    h,ids,*edges=(path/f"{n}.topo").read_text().splitlines()
    new=[]
    for edge in edges:
        a,b,attrs=edge.split(maxsplit=2)
        new.append(f"{logical(int(a))} {logical(int(b))} {attrs}")
    (path/f"{name}.topo").write_text("\n".join([h,ids,*new])+"\n")
    adj=load(s,name)
    ref=load(s,n)
    for u in ref:
        check({logical(v):bw for v,bw in ref[u].items()}==adj[logical(u)],"fabric changed")

def jobs():
    return (list(product((256,),("Mix",),("dp16",),("E1","E4","A4","D4"),SEEDS))+
            list(product((256,),("Mix",),("dp16_DP-first","dp16_random"),("E4",),SEEDS)))

if __name__=="__main__":
    for p in ("DP-first","random"):place(256,"Mix",p)
    execute(jobs())
