"""Exercise the real ingress path, including uneven tails and in-band feedback."""
from collections import Counter
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT.parent/"scale"))
from precheck import AWARE,build,micro,verify
from verify import check,read,save

EXE=ROOT/"build/bst"
CAPS=(0,25,50,75,100)


def prepare():
    build.OUT=EXE.parent
    build.EXE=micro.EXE=EXE
    micro.ROOT=ROOT/"micro"
    micro.ROOT.mkdir(exist_ok=True)
    build.build()
    flows=[(0,3,1048592,1000),(1,4,1572880,1800),(4,1,2097184,2500),(2,0,123456,3000)]
    matrix=micro.ROOT/"pairs.q"
    matrix.write_text("12 13 2 1\n13 12 2 1\n")
    jobs=[("ref",micro.MIN,flows,{}),("ref",micro.REMOTE,flows,{})]
    jobs.extend((str(cap),AWARE,flows,{"DEMAND":matrix,"DETOUR_CAP_PCT":cap}) for cap in CAPS)
    _,mode,traffic,opts=next(j for j in micro.jobs() if j[:2]==("pressure",micro.REMOTE))
    jobs.append(("pressure",mode,traffic,opts))
    jobs.append(("limited_pressure",mode,traffic,dict(opts,DETOUR_CAP_PCT=50)))
    summary=[]
    for job in jobs:
        name,mode,_,opts=job
        micro.run(job)
        out=micro.ROOT/name/mode
        # Replay the same branch blocking and reopening assertions under the cap.
        case="pressure" if name=="limited_pressure" else name
        stats=verify.micro(out,(case,*job[1:]))
        if "DETOUR_CAP_PCT" in opts:
            cap=opts["DETOUR_CAP_PCT"]
            paths={r["id"]:tuple(map(int,r["route"].strip(":").split(":"))) for r in read(out/"paths.csv")}
            total,via=Counter(),Counter()
            for r in read(out/"hops.csv"):
                p=paths[r["path"]]
                if len(p)==1 or int(r["switch"])!=p[0]: continue
                k=p[0],p[-1]
                total[k]+=int(r["bytes"])
                if len(p)==5: via[k]+=int(r["bytes"])
                check(via[k]*100<=cap*total[k],f"{name} over cap at {r['uid']}")
            for r in read(out/"detour_budget.csv"):
                k=int(r["src"]),int(r["dst"])
                check(int(r["via_bytes"])==via[k] and int(r["payload"])==total.pop(k),"meter mismatch")
            check(not total and sum(via.values())==stats["hop6"],"incomplete route counters")
        if name=="limited_pressure":
            check(stats["delivered"] and stats["clears"] and stats["skipped"],"capped feedback inactive")
        summary.append(dict(case=name,mode=mode,cct_us=stats["cct_us"],hop6=stats["hop6"],
                            notifications=stats["notifications"],clears=stats["clears"],skips=stats["skipped"]))
    for label,mode in [("0",micro.MIN),("100",micro.REMOTE)]:
        for name in ("fct","links","paths","counters"):
            a=micro.ROOT/"ref"/mode/(name+".csv")
            b=micro.ROOT/label/AWARE/(name+".csv")
            check(a.read_bytes()==b.read_bytes(),f"reference mismatch {mode} {name}")
    save(micro.ROOT/"summary.csv",summary)
    (micro.ROOT/"verified.json").write_bytes((EXE.parent/"hashes.json").read_bytes())


if __name__=="__main__":
    prepare()
