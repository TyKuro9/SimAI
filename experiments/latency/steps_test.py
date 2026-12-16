"""Exercise five actual iterations; never report this tiny workload as training."""
from pathlib import Path
import json,os,sys,tempfile
from batch import runner
from fabric import ROOT,check,base,sha
from run_pp_validation import workload
from validate_pp_trace import validate
from exposure import expose

exe=ROOT/"build/train"
for f,d in json.loads((exe.parent/"train_hashes.json").read_text()).items():
    check(sha(Path(f))==d,"stale build")
for key in list(os.environ):
    if key.startswith("AS_"): del os.environ[key]
runner.TOPOLOGIES["Mix"]=base(256)/"Mix.topo"
def test(case):
    out=ROOT/"runs"/"tests"
    out.mkdir(exist_ok=True,parents=True)
    target=Path(tempfile.mkdtemp(prefix=case+"_",dir=out))
    text,ga,pp,payload=workload(case)
    file=target/"control.txt"
    file.write_text(text)
    args=runner.build_parser().parse_args(["--binary",str(exe),"--workload",str(file),
         "--output-dir",str(target),"--threads","1","--policies","ecmp","--spray-width","1",
         "--pxn-policy","off","--buffer-size-mib","128","--timeout","900","--fct-only"])
    args.extra_env={"AS_TRAIN_STEPS":"5","AS_PP_TRACE":"1","AS_REPEAT_LAYER_CACHE":"0"}
    result=runner.run_one(args,"Mix","ecmp")
    path=target/"Mix/ecmp"
    print(case,path,result["status"],flush=True)
    check(result["status"]=="success","timing failure")
    res=validate(path,256,8,pp,ga,payload,passes=5,profile=file)
    res["last_rank"]=expose(path,file,res["jct_ns"])
    check(res["messages"]==2*256//pp*(pp-1)*ga*5,"iteration mismatch")
    res["case"]=case
    return res

if __name__=="__main__":
    checks=[test(case) for case in sys.argv[1:]]
    print(checks)
    (ROOT/"step_controls.json").write_text(json.dumps(checks,indent=2))
