"""End-to-end input tests independent of the matrix generator and recorded CCT."""
from collections import Counter,defaultdict
from fractions import Fraction
from pathlib import Path
import json
from precheck import ROOT,EXE
from verify import read,graph,check
from dp import CASES, WL, sha
from vl_test import test
from capacity import solve


def verify_case(row):
    s,w,n=int(row["size"]),row["name"],int(row["MiB"])*2**20
    d=ROOT/"inputs"/str(s)
    topo=d/(row["fabric"]+".topo")
    g,adj=graph(topo)
    teams=defaultdict(set)
    sends={}
    file=d/(w+".txt")
    if w.startswith(("dp","wide")):
        config,layers,line=file.read_text().splitlines()
        fields=config.split()[1:]
        header=dict(zip(fields[::2],map(int,fields[1::2])))
        check(header["all_gpus:"]==s==header["model_parallel_NPU_group:"]*header["pp:"]*16 and
              header["pp_comm:"]==0 and layers=="1" and line.split()[9:11]==["ALLREDUCE",str(n)],"DP16")
        for i in range(s//16):
            group=list(range(i,s,s//16))
            teams[i]=set(group)
            for a,b in zip(group,group[1:]+group[:1]): sends[a,b]=n*30//16
        check(sum(g[a]!=g[b] for a,b in sends)==s//2,"cross-Leaf share")
    else:
        for r in file.read_text().splitlines():
            a,b,v,t=map(int,r.split())
            check(a!=b and (a,b) not in sends and t==1000 and v>0 and v%4==0,"physical demand")
            sends[a,b]=v
            teams[a].add(b)
        if w.startswith("ep"):
            check(set(teams)==set(range(s)),"missing rank")
            for a,peers in teams.items():
                check(len(peers)==3 and all(teams[b]|{b}==peers|{a} for b in peers),"EP4 clique")
                check(len({x%8 for x in peers|{a}})==(1 if w=="ep_same" else 4),"EP rails")
                weights=sorted(Fraction(sends[a,b],n) for b in peers)
                check(weights==([Fraction(1,8)]*2+[Fraction(3,4)] if "skew" in w else [Fraction(1,3)]*3),"EP weights")
        else:
            check(len(sends)==s//(8 if w=="pp_equal" else 2) and len(teams)==len(sends),"PP sources")
            check(len({b for a,b in sends})==len(sends) and all(a%8==b%8 for a,b in sends),"PP bijection")
    out=Counter()
    inc=Counter()
    for (a,b),v in sends.items(): out[a]+=v; inc[b]+=v
    check(sorted(out.values())==sorted(inc.values()) and len(set(out.values()))==1,"split NIC load")
    if not w.startswith(("dp","wide")): check(set(out.values())=={n},"injection")
    vol=Counter()
    for (a,b),v in sends.items():
        if g[a]!=g[b]:
            check(adj[g[a]]&adj[g[b]],"direct reachability")
            vol[g[a],g[b]]+=v
    expected={p:Fraction(v,max(out.values())) for p,v in vol.items()}
    actual={}
    for line in (d/(w+".q")).read_text().splitlines():
        a,b,p,q=map(int,line.split())
        check((a,b) not in actual,"duplicate q")
        actual[a,b]=Fraction(p,q)
    check(actual==expected,"pre-route demand")
    if s==256:
        ref=CASES["M2_R2_C" if row["fabric"]=="M2" else "M1_R4_C"][0]
        check(sha(topo)==sha(ref),"historical graph")
        if w=="dp64":
            check(sha(file)==sha(WL),"historical operand")
    return sends


if __name__=="__main__":
    for p,h in json.loads((ROOT/"micro/verified.json").read_text()).items():
        check(sha(Path(p))==h,"build identity")
    test(EXE.parent,ROOT/"micro")
    bounds={(r["size"],r["name"]):r for r in read(ROOT/"bounds.csv")}
    cases=list(read(ROOT/"cases.csv"))
    for row in cases:
        d=verify_case(row)
        if row["size"]=="256" and row["name"]=="dp64":
            for relay,label in [(False,"min"),(True,"via")]:
                result=solve(CASES["M2_R2_C"][0],d,relay,ROOT/"lp"/("reference_"+label+".csv"))
                check(abs(result["ms"]-float(bounds["256","dp64"][label+"_ms"]))<1e-6,"LP reference")
    print(len(cases),"matrices checked; per-GPU LP agrees with the Leaf-pair LP on the 256 reference")
