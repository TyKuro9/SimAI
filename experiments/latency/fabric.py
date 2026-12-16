"""Reconstruction from the pasted latency specification, not the unpublished ZIP."""
from collections import Counter,defaultdict
from itertools import combinations,product
from pathlib import Path
from math import isqrt
import csv
import hashlib
import json
import sys

ROOT=Path(__file__).resolve().parent
REPO=ROOT.parents[1]
sys.path.insert(0,str(REPO/"astra-sim-alibabacloud/inputs/topo"))
from custom_topo_generator import TopoGenerator

NAMES=("Mix","ROFT","HPN","RO","ZCube")
# Per-scale acceptance criteria: leaf/spine equivalent port ceilings and switch counts.
TARGET={
 256:((16,32),(32,32),(32,8),(32,32),(32,64),(16,16)),
 576:((32,64),(72,18),(48,12),(48,48),(48,96),(24,24),(72,16)),
 1024:((32,64),(64,64),(64,16),(64,64),(64,128),(32,32)),
 4096:((64,128),(128,128),(128,32),(128,128),(128,256),(64,64))
}
SEEDS=(1804011,1804051,1804099,1804159,1804201)
MIB=2**20

def check(condition,msg):
    if not condition: raise ValueError(msg)

def sha(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()

def write_csv(file,rows):
    file.parent.mkdir(exist_ok=True,parents=True)
    with file.open("w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

def base(size):
    return ROOT/"inputs"/str(size)

def design(size,name):
    n={256:8,576:12,1024:16,4096:32}[size]
    if name=="ZCube":
        d=isqrt(size)
        for g in range(size):
            yield "gl",g,g//d,200
            yield "gu",g,g%d,200
        for i,j in product(range(d),repeat=2): yield "ls",i,j,200
    elif name=="HPN":
        for g,p in product(range(size),range(2)):
            yield "gl",g,16*(g//(16*n))+8*p+g%8,200
        for l,s in product(range(size//n),range(2*n)):
            yield "ls",l,((l//8)%2)*(2*n)+s,200
    elif name in ("RO","ROFT"):
        for g in range(size): yield "gl",g,(g//(8*n))*8+g%8,400
        for l,s in product(range(size//n),range(n)):
            yield "ls",l,(l%8*n if name=="RO" else 0)+s,400
    else:
        if size==576: n=8
        F=size//(8*n)
        for g in range(size): yield "gl",g,(g//(8*n))*8+g%8,400
        # Each omitted-family block uses a full rail parallel class. For kR=4,
        # the two blocks are complementary affine hyperplanes over GF(2)^3.
        for b in range(F if size==576 and name=="Mix" else n):
            for f,r in product(range(F),range(8)):
                if size==576 and name=="Mix" and b==f: continue
                delta=b%7+1
                if size==576:
                    spine=2*b+bin(delta&r).count("1")%2
                else:
                    firsts=[i for i in range(8) if i<(i^delta)]
                    spine=4*b+firsts.index(min(r,r^delta))
                yield "ls",f*8+r,spine,400

def make(size,name):
    out=base(size)
    out.mkdir(parents=True,exist_ok=True)
    file=out/(name+".topo")
    edges=list(design(size,name))
    t=TopoGenerator(str(file))
    t.SetConfig(size,8,1,"H100")
    t.AddNVSwitches()
    leaf=t.AddASWSwitches(1+max(b for k,a,b,c in edges if k=="gl"))
    spine=t.AddPSWSwitches(1+max(b for k,a,b,c in edges if k=="ls"))
    t.ConnectGPUsToNVSwitch("1600Gbps","25ns")
    for kind,a,b,c in edges:
        t.AddLink(leaf[a] if kind=="ls" else a,leaf[b] if kind=="gl" else spine[b],f"{c}Gbps","1us")
    t.Generate()
    return audit(size,name)

def load(size,name):
    file=base(size)/(name+".topo")
    h,nodes,*rows=file.read_text().splitlines()
    total,m,sn,count,links=map(int,h.split()[:5])
    check(m==8 and sn*8==size and total==size+sn+count and links==len(rows),"header")
    check(list(map(int,nodes.split()))==list(range(size,total)),"node IDs")
    adj=defaultdict(dict)
    nv=set()
    for line in rows:
        a,b,speed,delay,loss=line.split()
        a,b=int(a),int(b)
        check(loss=="0" and 0<=a<b<total and speed.endswith("Gbps"),"edge")
        if size<=b<size+sn:
            check(a<size and b==size+a//8 and speed=="1600Gbps" and delay=="25ns" and a not in nv,"NV")
            nv.add(a)
        else:
            check(delay=="1us" and b>=size+sn and (a<size or a>=size+sn) and b not in adj[a],"duplicate or invalid")
            adj[a][b]=adj[b][a]=int(speed[:-4])
    check(len(nv)==size and len(adj)==size+count,"connectivity")
    return adj

def audit(size,name):
    adj=load(size,name)
    (lc,sc),*expected=TARGET[size]
    if name=="ZCube":
        sc=lc  # Both switch groups attach GPUs and use the same device budget.
    L,S=expected[(NAMES+("MixFull",)).index(name)]
    start=size+size//8
    leaf=set(range(start,start+L))
    spine=set(range(start+L,start+L+S))
    double=name in ("HPN","ZCube")
    check(len(adj)==size+L+S,"switch totals")
    for g in range(size):
        check(sorted(adj[g].values())==([200,200] if double else [400]),"GPU NIC")
        check(len(leaf&adj[g].keys())==(2 if name=="HPN" else 1),"GPU membership")
        check(len(spine&adj[g].keys())==int(name=="ZCube"),"second switch group")
    ports=[]
    for u in sorted(leaf|spine):
        down=sum(c for v,c in adj[u].items() if v<size)
        up=sum(adj[u].values())-down
        check(all(v<size or v in (spine if u in leaf else leaf) for v in adj[u]),"lateral edge")
        check(down==up if u in leaf or name=="ZCube" else down==0,"up/down imbalance")
        check(0<up+down<=400*(lc if u in leaf else sc),"port budget")
        ports.append(dict(node=u,down_Gbps=down,inter_Gbps=up,ports=len(adj[u]),equiv=(up+down)/400))
    write_csv(base(size)/(name+".ports.csv"),ports)
    if name.startswith("Mix"):
        n=8 if size==576 else size//L
        F=L//8
        k=8 if F==9 and name=="Mix" else F
        lam=7 if k<F else n
        kr=4 if size==576 else 2
        blocks=[]
        for a in range(start+L,start+L+S,8//kr):
            seen=set()
            for s in range(a,a+8//kr):
                fs={(u-start)//8 for u in adj[s]}
                rs={(u-start)%8 for u in adj[s]}
                check(len(fs)==k and len(rs)==kr and not seen&rs,"block size/overlap")
                check(set(adj[s])=={start+8*f+r for f,r in product(fs,rs)},"SSC expansion")
                if seen: check(fs==last,"module changed within class")
                seen|=rs
                last=fs
            blocks.append(fs)
        check(all(sum(f in t for t in blocks)==n for f in range(F)),"module degree")
        check(all(sum({a,b}<=t for t in blocks)==lam for a,b in combinations(range(F),2)),"lambda")
        check(n*(k-1)==lam*(F-1),"BIBD")
    # Check coverage over access signatures, not sampled pairs. ZCube's two
    # groups are complete bipartite, so every non-local pair has a 3-hop route.
    if name=="ZCube":
        check(all(spine<=adj[a].keys() for a in leaf),"ZCube mesh")
    else:
        for x,y in combinations(sorted(leaf),2):
            if name=="HPN" and (x-start)//8%2!=(y-start)//8%2: continue
            common=spine&adj[x].keys()&adj[y].keys()
            check(bool(common)==(name!="RO" or (x-y)%8==0),f"coverage {x} {y}")
    return dict(size=size,name=name,leaves=L,spines=S,switches=L+S,
        gl=sum(len(adj[g]) for g in range(size)),ls=sum(len(spine&adj[u].keys()) for u in leaf),
        leaf_max=max(p["equiv"] for p in ports[:L]),spine_max=max(p["equiv"] for p in ports[L:]),
        leaf_util=sum(p["equiv"] for p in ports[:L])/L/lc,spine_util=sum(p["equiv"] for p in ports[L:])/S/sc,
        sha256=sha(base(size)/(name+".topo")))

def prepare():
    stats=[]
    for size in TARGET:
        for name in NAMES+(("MixFull",) if size==576 else ()):
            stats.append(make(size,name))
        template=(ROOT.parent/"bst_diffr/scale/inputs/256/dp64.txt").read_text()
        for vol in (16,64,256):
            wl=template.replace("all_gpus: 256",f"all_gpus: {size}").replace("67108864",str(vol*MIB))
            check(f"ALLREDUCE {vol*MIB} " in wl,"bad DP template")
            (base(size)/f"dp{vol}.txt").write_text(wl)
    write_csv(ROOT/"hardware.csv",stats)

if __name__=="__main__": prepare()
