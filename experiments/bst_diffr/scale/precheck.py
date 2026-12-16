"""Build in an isolated tree and check both legacy behavior and admission gates."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT.parent))
import build
import micro
import verify

AWARE="diffr_redundancy_packet"
EXE=ROOT/"build/bst"

def main():
    build.OUT=EXE.parent
    build.EXE=micro.EXE=EXE
    micro.ROOT=ROOT/"micro"
    (ROOT/"micro").mkdir(exist_ok=True)
    build.build()
    for job in micro.jobs():
        micro.run(job)
        verify.micro(micro.ROOT/job[0]/job[1],job)
    a=micro.ROOT/"zero"/micro.REMOTE
    b=micro.ROOT/"incast"/micro.MIN
    for name in ("fct","links","paths","buffers","windows","counters"):
        verify.check((a/(name+".csv")).read_bytes()==(b/(name+".csv")).read_bytes(),"tq=0 "+name)
    rows=[]
    for name,num,count in [("equal",1,1),("spare",1,1),("deficit",3,3),("unexpected",1,3)]:
        den=2 if name=="spare" else 1
        hint=micro.ROOT/(name+".q")
        hint.write_text(f"12 13 {num} {den}\n")
        flows=[(i,3+i,2*2**20,1000) for i in range(count)]
        job=name,AWARE,flows,{"DEMAND":hint,"TQ":36000,"LOW":9000}
        micro.run(job)
        out=micro.ROOT/name/AWARE
        stats=verify.micro(out,job)
        gate,=verify.read(out/"gates.csv")
        if name=="deficit":
            verify.check(int(gate["deficit"])==stats["sent"] and stats["hop6"],"deficit")
        elif name=="unexpected":
            verify.check(int(gate["pressure"]) and int(gate["prefer"]) and stats["hop6"],"fallback")
        else:
            verify.check(int(gate["prefer"])==stats["sent"] and not stats["hop6"],"direct")
        rows.append(dict(case=name,via=stats["hop6"],**gate))
    verify.save(micro.ROOT/"gates.csv",rows)
    (micro.ROOT/"verified.json").write_bytes((EXE.parent/"hashes.json").read_bytes())

if __name__=="__main__":
    main()
