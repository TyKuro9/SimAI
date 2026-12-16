"""A separate, explicitly synthetic screening model, never submitted to paired.py."""
from protocol import *
import numpy as np
from validate_pp_trace import action_order
from functools import lru_cache
from statistics import mean
from concurrent.futures import ProcessPoolExecutor

FACTOR=int(os.environ.get("LAT_SHRINK","1024"))
check(FACTOR in (16,1024),"unexpected scaling")
CRITICAL=os.getenv("LAT_CRITICAL")=="1"
COMMON=HERE/("critical" if CRITICAL else "screen")
FAST=COMMON if CRITICAL or FACTOR==1024 else HERE/f"screen_{FACTOR}"
check(not CRITICAL or FACTOR==16,"critical panel uses one fixed scale")
def read_group(s,kind):
    return json.loads((SRC/f"groups/{s}_{kind}_P0.json").read_text())

def validate_map(s,kind,p):
    D,P,E=p["DP_total"],p["PP"],p["EP"]
    check(s==8*D*P and D%E==0 and p["GBS"]==D*p["microbatches"],"mesh")
    for r in read(SRC/f"maps/{s}_{kind}_P0.csv"):
        d,j,t,g=map(int,(r["d"],r["p"],r["t"],r["gpu"]))
        check(g==(d*P+j)*8+t,"P0")
    def verify(name,want):
        observed=read_group(s,name)
        check(sorted(want)==sorted(observed) and sorted(g for team in observed for g in team)==list(range(s)),name)
    verify("PP" if kind=="Dense" else "MoE_PP",[[8*(d*P+j)+t for j in range(P)] for d,t in product(range(D),range(8))])
    verify(kind+"_DP",[[8*(d*P+j)+t for d in range(D)] for j,t in product(range(P),range(8))])
    if E>1:
        verify("MoE_EP",[[8*((q*E+e)*P+j)+t for e in range(E)] for q,j,t in product(range(D//E),range(P),range(8))])
        verify("MoE_EDP",[[8*((q*E+e)*P+j)+t for q in range(D//E)] for e,j,t in product(range(E),range(P),range(8))])

def tensor_time(op,v,factor=FACTOR):
    if not v or op=="NONE":return (0,0)
    check(op in ("ALLGATHER","REDUCESCATTER","ALLREDUCE"),op)
    n=14 if op=="ALLREDUCE" else 7
    size=(v+factor-1)//factor
    return (n*50+size*n/1600,size)

def profile(s,kind,*,config=None,workload=None,out=FAST,factor=FACTOR,token_template=None):
    p=config or json.loads((SRC/f"profiles/{s}.json").read_text())[kind]
    validate_map(s,kind,p)
    D,P,E,GA,L=[p[k] for k in ("DP_total","PP","EP","microbatches","layers")]
    L//=P
    wl=workload or ROOT/f"inputs/{s}/{kind.lower()}.txt"
    lines=wl.read_text().splitlines()
    tokens=lines[0].split()
    pp_bytes=int(tokens[tokens.index("pp_comm:")+1])
    ranges=[tuple(map(int,v.split("-"))) for v in tokens[tokens.index("pp_microbatch_ranges:")+1].split(",")]
    rows=[v.split() for v in lines[2:]]
    check(len(ranges)==GA,"microbatch count")
    by_name={r[0]:r for r in rows}
    grad=int(by_name["grad_param_comm"][10])
    expert=int(by_name["moe_grad_norm2"][10])
    update=int(by_name["grad_param_compute"][5])
    def scaled(v):return (v+factor-1)//factor
    # Each segment ends just before an EP collective. Original order is
    # dispatch -> combine, then inverse-combine -> inverse-dispatch on backward.
    def segments(m,back):
        a,b=ranges[m]
        body=rows[a:b+1]
        result=[]
        c=t=vol=0
        def phase(r,k,recompute=False):
            nonlocal c,t,vol
            c+=int(r[k])
            op=r[k+1]
            num=int(r[k+2])
            if op=="ALLTOALL_EP":
                check(num==2*p["seq"]*p["hidden"]*2//8,"dispatch bytes")
                if not recompute:
                    result.append((c,t,vol))
                    c=t=vol=0
            else:
                delay,amount=tensor_time(op,num,factor)
                t+=delay
                vol+=amount
        if back:
            # Full-layer local recompute cost. Saved dispatch/combine ordering;
            # no assumption of an extra copy of the EP trace during recompute.
            for r in body:phase(r,2,True)
            for r in reversed(body):
                phase(r,5)
                phase(r,8)
        else:
            for r in body:phase(r,2)
        result.append((c,t,vol))
        check(len(result)==1+(2*L if E>1 else 0),"EP segments")
        return result
    schedule=[[dict(mb=m,back=int(direction=="backward"),segments=segments(m,direction=="backward"))
              for direction,m in action_order(j,P,GA,"1f1b")] for j in range(P)]
    file=out/f"{s}_{kind}.schedule"
    with file.open("w") as f:
        print(s,D,P,E,GA,L,scaled(pp_bytes),scaled(grad),scaled(expert),update,
              p["warmup_steps"],p["timed_steps"],factor,file=f)
        for stage in schedule:
            for action in stage:
                seg=action["segments"]
                print(action["mb"],action["back"],len(seg),file=f)
                for c,t,v in seg:print(c,t,v,file=f)
    assignment_hash=None
    if E>1:
        # Two different experts per token. This fixed synthetic sequence does
        # not depend on topology, route or transport seed.
        path=out/f"{s}.tokens"
        h=hashlib.sha256()
        with path.open("wb") as f:
            for step in range(p["warmup_steps"]+p["timed_steps"]):
                for stage in range(P):
                    rng=np.random.Generator(np.random.Philox([20261215,step,stage,s]))
                    for m in range(GA):
                        # first in [0,8), second in [0,7) skipping the first.
                        # Draw the entire original microbatch before selecting
                        # layers, so later microbatches retain their expert IDs.
                        original_layers=token_template["layers"]//P if token_template else L
                        sample=rng.integers(0,56,(original_layers,D,p["seq"]),dtype=np.uint8)[:L]
                        first=sample//7
                        second=sample%7
                        second+=second>=first
                        check(np.all(first!=second) and np.all(second<8),"top-2")
                        h.update(sample.tobytes())
                        offset=(np.arange(L*D,dtype=np.int32).reshape(L,D,1)*E)
                        counts=sum(np.bincount((offset+ids//(8//E)).ravel(),minlength=L*D*E) for ids in (first,second))
                        check(np.all(counts.reshape(-1,E).sum(axis=1)==2*p["seq"]),"token conservation")
                        counts.astype("<u2").tofile(f)
        assignment_hash=h.hexdigest()
    return dict(size=s,model=kind,dp=D,pp=P,ep=E,ga=GA,scale_divisor=factor,
                pp_B=scaled(pp_bytes),dp_B=scaled(grad),expert_dp_B=scaled(expert),
                dispatch_B=(2*p["seq"]*p["hidden"]*2//8//factor if E>1 else 0),
                optimizer_proxy_ns=update,warmup=p["warmup_steps"],timed=p["timed_steps"],
                trace=digest([sha(wl),sha(file),p,assignment_hash]),token_trace=assignment_hash or "none")

def required_pairs(s):
    # Restrict the cached graph to actual events, not a quadratic all-pairs
    # graph. Missing demands are fatal in the simulator.
    dest=[set() for _ in range(s)]
    for kind in ("Dense_DP","MoE_DP","MoE_EDP","PP","MoE_PP","MoE_EP"):
        for team in read_group(s,kind):
            if kind.endswith("PP"):
                for a,b in zip(team,team[1:]):
                    dest[a].add(b)
                    dest[b].add(a)
            elif kind=="MoE_EP":
                for a in team:dest[a].update(set(team)-{a})
            else:
                for a,b in zip(team,team[1:]+team[:1]):
                    if a!=b:dest[a].add(b)
    return dest

def paths(s,n,*,physical=None,output=None):
    ps=Paths(s,n)
    _,a,b,end,edges,number=wiring(s,n)
    file=output or FAST/f"{s}_{n}.graph"
    if physical is None:physical=list(range(s))
    check(sorted(physical)==list(range(s)),"placement is not a permutation")
    inverse={g:i for i,g in enumerate(physical)}
    with file.open("w") as f:
        print(end,len(edges),file=f)
        for u,v,c in edges:print(inverse.get(u,u),inverse.get(v,v),c,file=f)
        # The event graph uses P0 coordinates. Relabel only GL endpoints;
        # switching paths are computed between the actual physical GPUs.
        for g,partners in enumerate(required_pairs(s)):
            for d in sorted(partners):
                if g==d:continue
                check(g%8==d%8 and g//8!=d//8,"P0 endpoints")
                packs=ps.bundles(physical[g],physical[d])
                check(len(packs) in (1,2),"unreachable")
                print(g,d,len(packs),file=f)
                for pack in packs:
                    print(len(pack),file=f)
                    for via in pack:print(len(via),*map(number,via),file=f)
    ps.segment.cache_clear()

def run(job,*,placement="P0",out=None,graph=None):
    s,kind,n,r,seed=job
    name=f"shrink{FACTOR}_{s}_{kind}_{placement}_{r}_{seed}_{n}"
    file=(out or FAST)/(name+".csv")
    exe=HERE/"build"/("critical_screen" if CRITICAL else "screen")
    subprocess.run([exe,FAST/f"{s}_{kind}.schedule",graph or COMMON/f"{s}_{n}.graph",
                    FAST/f"{s}.tokens",r[1:],str(seed),file],check=True,timeout=1200)
    rows=read(file)
    check(len(rows)==7 and [int(x["step"]) for x in rows]==list(range(7)),"step coverage")
    measured=rows[2:]
    ms=[float(x["elapsed_ms"]) for x in rows]
    check(max(ms)/min(ms)<1.01,"iteration drift")
    item=next(x for x in read(FAST/"profiles.csv") if int(x["size"])==s and x["model"]==kind)
    t=sum(float(row["elapsed_ms"]) for row in measured)
    print(name,round(t,6),flush=True)
    cfg=json.loads((SRC/f"profiles/{s}.json").read_text())[kind]
    return dict(experiment=name,size=s,model=kind,topology=n,placement=placement,route=r,seed=seed,
                trace=item["trace"],estimated_5step_ms=t,estimated_iter_ms=t/5,
                synthetic_tokens_s=5*cfg["GBS"]*cfg["seq"]*1000/t,
                **{key:mean(float(x[key]) for x in measured) for key in measured[0] if key.endswith("_ms") and key!="elapsed_ms"})

if __name__=="__main__":
    FAST.mkdir(exist_ok=True)
    sizes=(256,576,1024,4096) if CRITICAL else (256,576)
    meshes=[(s,n) for s in sizes for n in (("Mix","MixFull","ROFT","RO","HPN","ZCube") if s==576 else ("Mix","ROFT","RO","HPN","ZCube"))]
    if sys.argv[1]=="prepare":
        with ProcessPoolExecutor(4) as pool:
            info=[pool.submit(profile,s,k) for s,k in product(sizes,("Dense","MoE"))]
            graphs=[pool.submit(paths,s,n) for s,n in meshes] if FAST==COMMON else []
            write_csv(FAST/"profiles.csv",[x.result() for x in info])
            for x in graphs:x.result()
    elif sys.argv[1]=="run":
        jobs=[(s,k,n,r,seed) for s,n in meshes for k,r,seed in product(("Dense","MoE"),("E1","E4"),(17,37,59,83,109))]
        with ThreadPoolExecutor(int(os.environ.get("LAT_JOBS",12))) as pool:
            results=list(pool.map(run,jobs))
        for r in results:
            baseline,=[b for b in results if b["topology"]=="ROFT" and b["trace"]==r["trace"] and b["route"]==r["route"] and b["seed"]==r["seed"]]
            r["ratio_vs_ROFT"]=r["estimated_5step_ms"]/baseline["estimated_5step_ms"]
        write_csv(FAST/"estimated.csv",results)
    else:raise SystemExit("prepare | run")
