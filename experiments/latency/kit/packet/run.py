"""Reduced training; replay the external packets, not analytic network times."""
from pathlib import Path
import sys
BASE=Path(__file__).resolve().parent
sys.path.insert(0,str(BASE.parent))
from scaled import read_group,validate_map,required_pairs
from protocol import *
from time import monotonic

SC=HERE/"screen"
def case(s,n,kind,route,seed):
    return BASE/"serial"/f"{s}_{kind}_P0_{route}_{seed}_{n}"

def inputs(s,n,kind,d):
    cfg=json.loads((SRC/f"profiles/{s}.json").read_text())[kind]
    validate_map(s,kind,cfg)
    number,peers=render(s,n,d/"network.topo")
    ps=Paths(s,n)
    with (d/"options.txt").open("w") as out:
        for a,neighbors in enumerate(required_pairs(s)):
            for b in sorted(neighbors):
                lanes=ps.bundles(a,b)
                check(len(lanes) in (1,2),"unreachable")
                print(a,b,len(lanes),file=out)
                for lane in lanes:
                    print(len(lane),file=out)
                    for path in lane:
                        nodes=[a,*map(number,path),b]
                        print(len(nodes)-1,*[v for u,w in zip(nodes,nodes[1:]) for v in (u,peers[u].index(w))],file=out)
    ps.segment.cache_clear()

def launch(job,*,backend=BASE,source=SC,one_step=False,timeout=5400):
    s,n,kind,route,seed=job
    check(s in (256,576) and route in ("E1","E4") and kind in ("Dense","MoE"),"unsupported replay")
    d=backend/"serial"/case(*job).name
    if (d/"success.json").is_file():return
    d.mkdir(exist_ok=False,parents=True)
    versions=json.loads((backend/"build/versions.json").read_text())
    for k,v in versions.items():check(sha(Path(k))==v,"build drift: "+k)
    t=monotonic()
    inputs(s,n,kind,d)
    schedule=source/f"{s}_{kind}.schedule"
    tokens=source/f"{s}.tokens"
    check(schedule.read_text().splitlines()[0].endswith(" 0 1 1" if one_step else " 2 5 1024"),"unexpected workload")
    runner.write_config(d,buffer_size_mib=128)
    env={k:v for k,v in os.environ.items() if not k.startswith(("AS_","MIX_COLLISION_"))}
    env.update(AS_PP_PROBE_SWITCH_SALT=str(seed),AS_NS3_ROUTING_POLICY="ecmp" if route=="E1" else "spray",
               AS_NS3_SPRAY_WIDTH=route[1:],AS_NS3_ROUTING_STATS="0",AS_NS3_ROUTING_AUDIT="0")
    inputs_hash=dict(schedule=sha(schedule),topology=sha(d/"network.topo"),routes=sha(d/"options.txt"),
                     experts=sha(tokens) if kind=="MoE" else None,placement=sha(SRC/f"maps/{s}_{kind}_P0.csv"),
                     build=sha(backend/"build/versions.json"),transport=sha(d/"ns3.conf"),job=job)
    (d/"inputs.json").write_text(json.dumps(inputs_hash,indent=2))
    with (d/"run.log").open("w") as f:
        subprocess.run([backend/"build/replay","network.topo","ns3.conf",schedule,tokens,
                     "options.txt",route[1:],str(seed)],env=env,cwd=d,stdout=f,stderr=subprocess.STDOUT,check=True,timeout=timeout)
    records=read(d/"steps.csv")
    check(len(records)==(1 if one_step else 7),"missing step")
    wall=round(monotonic()-t,3)
    (d/"success.json").write_text(json.dumps(dict(wall_s=wall,steps=sha(d/"steps.csv"),actions=sha(d/"actions.csv"),
                    draws=sha(d/"draws.csv"),inputs=sha(d/"inputs.json")),indent=2))
    print(d.name,wall,flush=True)

if __name__=="__main__":
    kind,route,sizes,networks,seeds=sys.argv[1:]
    jobs=[(int(s),n,kind,route,int(seed)) for s,n,seed in product(sizes.split(","),networks.split(","),seeds.split(","))
          if n!="MixFull" or s=="576"]
    with ThreadPoolExecutor(int(os.environ.get("LAT_JOBS",6))) as ex:list(ex.map(launch,jobs))
