"""Packet-level sensitivity, separate IDs. Keep logical hashes and port pairs fixed."""
from micro import dp,pp,prepare,dp_jobs,launch,spec,cell_dir,payload
from protocol import *
from concurrent.futures import ProcessPoolExecutor

def measure(pair):
    ref,factor=pair
    r=dict(ref,divisor=factor,run_id=f"shrink{factor}_"+ref["run_id"])
    s,n,w,p,_=spec(r)
    d=cell_dir(r)
    base=cell_dir(ref)
    original=json.loads((base/"metrics.json").read_text())
    key=ref["primary_ms"]+"_ms"
    if (d/"metrics.json").exists():
        result=json.loads((d/"metrics.json").read_text())
    elif w=="DP64":
        d=prepare(r,dp_jobs(r))
        if not (d/"real/runner.json").exists():
            lines=(ROOT/f"inputs/{s}/dp64.txt").read_text().splitlines()
            row=lines[-1].split()
            check(row[9]=="ALLREDUCE" and int(row[10])==p["input_MiB_per_gpu"]*MIB,"DP profile")
            row[10]=str(payload(r,p,"input_MiB_per_gpu"))
            lines[-1]=" ".join(row)
            prof=d/"dp.txt"
            prof.write_text("\n".join(lines)+"\n")
            launch(r,d,prof)
        result=dp(r)
    else:
        result=pp(r)
    for field in ("messages","qps","dual_messages","port_plan_hash","edge_hash","placement_hash","calibration_id"):
        check(result[field]==original[field],field)
    check(all(result[k]*factor==original[k] for k in ("hop2","hop3","hop4","max_ls_bytes","max_gpu_tx_bytes")),"byte scaling")
    check(sha(d/"ports.txt")==sha(base/"ports.txt"),"rerouted")
    print(r["run_id"],result[key],flush=True)
    return dict(run_id=r["run_id"],reference=ref["run_id"],topology=n,workload=w,seed=r["seed"],divisor=factor,
        metric=key,full_ms=original[key],reduced_ms=result[key],time_ratio=result[key]/original[key],
        span_ms=result.get("PP_span_ms",""),qps=result["qps"],port_plan_hash=result["port_plan_hash"])

if __name__=="__main__":
    cases=[r for r in read(SRC/"pilot.csv") if r["workload"]=="PP8" and r["route"]=="E4"]
    cases.extend(r for r in dp_panel() if r["route"]=="E4")
    check(len(cases)==30,"subset")
    for k,h in json.loads((HERE/"build/hashes.json").read_text()).items():
        check(sha(Path(k))==h,"stale build: "+k)
    with ProcessPoolExecutor(int(os.getenv("LAT_JOBS","8"))) as pool:
        rows=list(pool.map(measure,product(cases,(16,1024))))
    write_csv(HERE/"scale_checks.csv",rows)
