"""Scale physical ports from the audited 256-GPU adjacency, not from measured performance."""
from collections import Counter, defaultdict
from fractions import Fraction
from itertools import product
from precheck import ROOT, AWARE
from dp import CASES, MIN, REMOTE, SEEDS, WL, sha
from verify import graph, check, save

SIZES=(128,256,512,1024)
MODES=(MIN,REMOTE,AWARE)
MIB=2**20
# Size is tensor bytes for AllReduce; for one-way patterns, total sent per source.
SUITE={"dp2":("M2",2),"dp8":("M2",8),"wide8":("M1",8),
       "pp_equal":("M2",3),"pp_full":("M2",3),
       "ep_same":("M2",3),"ep_cross":("M2",3),"ep_skew":("M2",3)}
EXTRA={"dp64":("M2",64),"ep_cross12":("M2",12),"ep_skew12":("M2",12)}
ALL={**SUITE,**EXTRA}
JOBS=[(size,name,mode,seed) for size in SIZES for name in (ALL if size==256 else SUITE)
      for mode,seed in product(MODES,SEEDS)]


def is_dp(name):
    return name.startswith(("dp","wide"))


def paths(size,name):
    d=ROOT/"inputs"/str(size)
    return d/(ALL[name][0]+".topo"),d/(name+".txt"),d/(name+".q")


def folder(size,name,mode,seed):
    return ROOT/"runs"/str(size)/name/mode/str(seed)


def pin(file,text):
    file.parent.mkdir(parents=True,exist_ok=True)
    if file.exists():
        check(file.read_text()==text,f"unexpected change in {file}")
    else:
        file.write_text(text)


def make_topo(size,kind):
    ref=CASES[{"M1":"M1_R4_C","M2":"M2_R2_C"}[kind]][0]
    _,adj=graph(ref)
    n=size//32
    first=size+size//8
    base=first+32
    total=base+3*n
    attachment=lambda g:(g//(size//8))%4
    order=sorted(range(size),key=attachment)
    links=[(g,first+8*attachment(g)+g%8) for g in order]
    # Half a cycle at 128, exactly the original cycle at 256. Copies are distinct switches.
    for k in range(3*n):
        links.extend((first+a-288,base+k) for a in sorted(adj[320+k%24]))
    text=f"{total} 8 {size//8} {total-first} {size+len(links)} H100\n"
    text+=" ".join(map(str,range(size,total)))+"\n"
    text+="".join(f"{g} {size+g//8} 1600Gbps 25ns 0\n" for g in order)
    text+="".join(f"{a} {b} 400000Mbps 1us 0\n" for a,b in links)
    file=ROOT/"inputs"/str(size)/(kind+".topo")
    pin(file,text)
    if size==256:
        check(sha(file)==sha(ref),"256 topology drift")
    gpu,adj=graph(file)
    check(set(gpu.values())==set(range(first,base)),"leaves")
    check(set(Counter(gpu.values()).values())=={n} and
          all(len(adj[x])==n+3*n//4 for x in range(first,base)) and
          all(len(adj[x])==8 for x in range(base,total)),"radices")
    check(all((l-first)%8==a%8 for a,l in gpu.items()),"rail")
    return dict(size=size,kind=kind,leaves=32,spines=3*n,down=n,up=3*n//4,leaf_ports=7*n//4,
                spine_ports=8,GL=len(gpu),LS=3*n*8,sha=sha(file))


def demands(size,name):
    topo,wl,qfile=paths(size,name)
    gpu,adj=graph(topo)
    n=size//32
    volume=ALL[name][1]*MIB
    if is_dp(name):
        return {(g,(g+size//16)%size):volume//16*30 for g in range(size)}
    # k indexes aligned SN slots within a physical attachment.
    slots=defaultdict(list)
    for g,l in sorted(gpu.items()):
        slots[(l-size-size//8)//8,g%8].append(g)
    if name.startswith("pp"):
        return {(slots[x,i][k],slots[x+1,i][k]):volume for x,i,k in
                product((0,2),range(8),range(n if name=="pp_full" else n//4))}
    shifts=[0,0,0,0] if name=="ep_same" else [0,6,5,4]
    weights=[6,1,1] if "skew" in name else [1,1,1]
    d={}
    for k,i in product(range(n),range(8)):
        team=[slots[x,i^delta][k] for x,delta in enumerate(shifts)]
        for j,a in enumerate(team):
            for step,w in enumerate(weights,1):
                b=team[(j+step)%4]
                d[a,b]=volume*w//sum(weights)
    return d


def materialize(size,name):
    topo,wl,qfile=paths(size,name)
    gpu,adj=graph(topo)
    d=demands(size,name)
    out=Counter()
    inc=Counter()
    for (a,b),v in d.items():
        out[a]+=v
        inc[b]+=v
        check(a!=b and v%4==0 and (a%8!=b%8)==name.startswith(("ep_cross","ep_skew")),"endpoint")
    check(len(set(out.values()))==1 and sorted(inc.values())==sorted(out.values()),"NIC demand")
    if is_dp(name):
        text=WL.read_text().replace("pp: 2 ","pp: %d "%(size//128)).replace("all_gpus: 256",f"all_gpus: {size}")
        text=text.replace("67108864",str(ALL[name][1]*MIB))
        check(len(d)==size and set(out.values())=={ALL[name][1]*MIB*30//16},"dp")
    else:
        text="".join(f"{a} {b} {v} 1000\n" for (a,b),v in sorted(d.items()))
        if name.startswith("ep"):
            check(len(d)==3*size and set(out)==set(inc)==set(range(size)),"EP4")
        else:
            check(not (set(out)&set(inc)) and len(d)==size//(2 if name=="pp_full" else 8),"PP")
        check(set(out.values())=={ALL[name][1]*MIB},"P2P")
    pin(wl,text)
    need=Counter()
    for (a,b),v in d.items():
        if gpu[a]!=gpu[b]:
            need[gpu[a],gpu[b]]+=Fraction(v,out[a])
    rows=[]
    for (a,b),q in sorted(need.items()):
        g=len(adj[a]&adj[b])
        check(g>0,"infeasible: missing shared Spine")
        rows.append(dict(a=a,b=b,g=g,q=float(q),R=float(g/q)))
    pin(qfile,"".join(f"{a} {b} {q.numerator} {q.denominator}\n" for (a,b),q in sorted(need.items())))
    save(qfile.with_suffix(".csv"),rows)
    return dict(size=size,name=name,fabric=ALL[name][0],MiB=ALL[name][1],senders=len(out),peers=len(d),
                total_bytes=sum(d.values()),g_min=min(x['g'] for x in rows),g_max=max(x['g'] for x in rows),
                r_min=min(x['R'] for x in rows),r_max=max(x['R'] for x in rows),workload_sha=sha(wl),q_sha=sha(qfile))


def prepare():
    save(ROOT/"fabrics.csv",[make_topo(s,k) for s,k in product(SIZES,("M2","M1"))])
    save(ROOT/"cases.csv",[materialize(s,w) for s in SIZES for w in (ALL if s==256 else SUITE)])
    print(len(JOBS),"paired cells")

if __name__=="__main__":
    prepare()
