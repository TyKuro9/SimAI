"""Candidate full profiles from local AICB templates; no runtime extrapolation."""
import csv,json,re,os,sys,tempfile
from pathlib import Path
from batch import runner,POLICIES
from fabric import base,ROOT,REPO,check,write_csv,sha,TARGET,SEEDS
from validate_pp_trace import validate
from prepare_pp_workload import annotate
from exposure import expose

def input_spec(s,kind):
    if kind=="dense":
        large=s>=1024
        model="GPT-175B" if large else "GPT-22B"
        tp,pp,ep,seq=8,8,1,4096 if large else 2048
        batch={256:384,576:864,1024:1536,4096:1536}[s]
        pattern=f"H100-gpt_{model[4:]}-world_size{s if large else 256}-tp8-pp8-ep1-gbs{batch if large else 384}-mbs1-seq{seq}-MOE-False*"
    else:
        model="Mixtral-8x7B"
        tp,pp,ep,seq=8,2,4 if s==576 else 8,2048
        batch=576 if s==576 else 1024
        pattern="H100-Mixtral*7B-world_size1024-tp8-pp2-ep8-gbs1024-mbs1-seq2048*"
    template,=(REPO/"my_workloads").glob(pattern)
    dp=s//(tp*pp)
    check(s==dp*tp*pp and dp%ep==batch%dp==0,"training mesh")
    return template,dict(size=s,kind=kind,model=model,tp=tp,pp=pp,dp=dp,ep=ep,edp=dp//ep,
                         gbs=batch,mbs=1,ga=batch//dp,sequence=seq,steps=5)

def create(s,kind):
    template,cfg=input_spec(s,kind)
    header,count,*lines=template.read_text().splitlines()
    rows=[l.split() for l in lines]
    check(len(rows)==int(count) and all(len(r)==12 for r in rows),"template")
    starts=[i for i,r in enumerate(rows) if r[0]=="embedding_layer"]
    first=starts[0]
    last=next(i for i,r in enumerate(rows) if r[0]=="cross_entropy1")
    ends=starts[1:]+[last]
    chunks=[rows[a:b] for a,b in zip(starts,ends)]
    check(all(b==chunks[1] for b in chunks[1:]),"non-repeating microbatches")
    body=[chunks[0]]+[chunks[1]]*(cfg["ga"]-1)
    prefix=rows[:first]
    if kind=="dense":
        # The stored template uses a distributed optimizer. Substitute the
        # requested full-gradient reduction at the same gradient precision.
        gather,grad=prefix[:2]
        check(gather[9]=="ALLGATHER" and grad[9]=="REDUCESCATTER" and int(grad[10])==2*int(gather[10]),"gradient schema")
        gather[9:11]=["NONE","0"]
        grad[9]="ALLREDUCE"
    else:
        for row in prefix:
            if row[9].endswith("_DP_EP"):
                row[10]=str(int(row[10])*8//cfg["ep"])
        check(sum(r[3]=="ALLTOALL_EP" and r[6]=="ALLTOALL_EP" for r in body[0])==32,
              "expected dispatch and combine for 16 layers per PP stage")
    tokens=header.split()
    for field,value in [("ep:",cfg["ep"]),("ga:",cfg["ga"]),("all_gpus:",s),("vpp:",1)]:
        tokens[tokens.index(field)+1]=str(value)
    p=tokens.index("pp_comm:")+1
    tokens[p]=str(int(float(tokens[p])))
    source=prefix+[row for group in body for row in group]+rows[last:]
    # Annotate by the true boundaries even when a Dense template omits final_column.
    indexed=[list(r) for r in source]
    for i in range(len(body)):
        indexed[first+(i+1)*len(body[0])-1][0]="final_column"
    annotated,manifest=annotate("\n".join([" ".join(tokens),str(len(source))]+[" ".join(r) for r in indexed]))
    text="\n".join([annotated.splitlines()[0],str(len(source))]+[" ".join(r) for r in source])+"\n"
    file=base(s)/(kind+".txt")
    file.write_text(text)
    tp_ar=sum(int(row[k+1]) for row in source for k in (3,6) if row[k]=="ALLREDUCE")
    cfg.update(template=template.name,template_sha256=sha(template),profile_sha256=sha(file),
               pp_bytes=manifest["pp_bytes_per_message"],pp_messages=manifest["expected_pp_messages_per_iteration"],
               pp_GiB_5steps=manifest["expected_pp_payload_bytes_per_iteration"]*5/2**30,
               tp_ring_ar_GiB_5steps=tp_ar*2*7/8*s*5/2**30,
               epit_per_rank=sum(row[k]=="ALLTOALL_EP" for row in source for k in (3,6)),
               rows=len(source),tokens=cfg["steps"]*cfg["gbs"]*cfg["sequence"])
    return cfg

def train(s,kind,name,route,seed):
    check(route in ("E1","E4","A4","D4"),"route")
    for path,digest in json.loads((ROOT/"build/train_hashes.json").read_text()).items():
        check(sha(Path(path))==digest,"stale training build")
    profile=base(s)/(kind+".txt")
    cfg=next(x for x in csv.DictReader((ROOT/"profiles.csv").open()) if x["kind"]==kind and int(x["size"])==s)
    check(sha(profile)==cfg["profile_sha256"],"profile drift")
    out=ROOT/"runs"/str(s)/kind/route/str(seed)
    policy=POLICIES[route]
    d=out/name/policy
    check(not d.exists(),"occupied training cell")
    runner.TOPOLOGIES[name]=base(s)/(name+".topo")
    for key in list(os.environ):
        if key.startswith(("AS_","MIX_COLLISION_")):del os.environ[key]
    width=str(int(route[1:]))
    args=runner.build_parser().parse_args(["--binary",str(ROOT/"build/train"),"--workload",str(profile),
        "--output-dir",str(out),"--threads","1","--policies",policy,"--spray-width",width,
        "--switch-dlb-lane-workers",width,"--switch-dlb-lane-chunks",width,"--switch-dlb-lane-worker-min-mib","0",
        "--pxn-policy","off","--buffer-size-mib","128","--timeout",os.getenv("LAT_TRAIN_TIMEOUT","2592000"),
        "--jct-only","--jct-routing-stats"])
    args.extra_env={"AS_TRAIN_STEPS":"5","AS_PP_TRACE":"1","AS_REPEAT_LAYER_CACHE":"0","AS_PP_PROBE_SWITCH_SALT":str(seed)}
    result=runner.run_one(args,name,policy)
    (d/"runner.json").write_text(json.dumps(result,indent=2))
    check(result["status"]=="success","incomplete training cell")
    trace=validate(d,s,8,int(cfg["pp"]),int(cfg["ga"]),int(cfg["pp_bytes"]),passes=5,profile=profile)
    trace.update(steps=int(cfg["steps"]),topology_sha256=sha(runner.TOPOLOGIES[name]),
                 workload_sha256=sha(profile),binary_sha256=sha(ROOT/"build/train"))
    trace["last_rank"]=expose(d,profile,trace["jct_ns"])
    trace.update(JCT_ms=trace["jct_ns"]/1e6,iteration_ms=trace["jct_ns"]/5e6,tokens_s=int(cfg["tokens"])*1e9/trace["jct_ns"])
    (d/"training.json").write_text(json.dumps(trace,indent=2))

if __name__=="__main__":
    if len(sys.argv)==1:
        write_csv(ROOT/"profiles.csv",[create(s,k) for s in TARGET for k in ("dense","moe")])
    else:
        _,size,kind,name,route,seed=sys.argv
        train(int(size),kind,name,route,int(seed))
