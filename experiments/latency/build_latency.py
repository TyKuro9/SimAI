"""Build the existing seeded frontend and a traffic-matrix driver into this experiment only."""
import json
from pathlib import Path
import shlex
import subprocess
import sys
from fabric import ROOT,REPO,sha,check

sys.path.insert(0,str(ROOT.parent/"bst_diffr"))
import build

def main(*, replay=None, extra_links=()):
    build.OUT=folder=ROOT/"build"
    build.EXE=folder/"bst"
    if not build.EXE.exists():
        build.build()
    for file,digest in json.loads((folder/"hashes.json").read_text()).items():
        check(sha(Path(file))==digest,"build source mismatch: "+file)
    lib,=folder.glob("lib*point-to-point*.so")
    training=sys.argv[1:]==["train"]
    source=replay or (build.HERE/"driver.cc" if training else ROOT/"a2a.cc")
    target=folder/(replay.stem if replay else ("train" if training else "a2a"))
    obj=target.with_suffix(".o")
    ref=next(r for r in json.loads((build.CACHE/"compile_commands.json").read_text())
             if Path(r["file"]).name=="AstraSimNetwork.cc")
    cmd=shlex.split(ref["command"])
    front=build.HERE.parents[1]/"astra-sim-alibabacloud/astra-sim/network_frontend/ns3/AstraSimNetwork.cc"
    if training:
        # Prefer current SimAI sources over the older staged scratch copy.
        cmd[1:1]=["-iquote",str(front.parent)]
    cmd[cmd.index("-c")+1]=str(source)
    cmd[cmd.index("-o")+1]=str(obj)
    cmd+=[f"-I{build.NS}/scratch",f"-I{build.PILOT}",f"-I{build.MODEL}","-g0","-O2"]
    subprocess.run(cmd,cwd=ref["directory"],check=True)
    link=build.CACHE/"scratch/CMakeFiles/scratch_AstraSimNetwork.dir/link.txt"
    cmd=shlex.split(link.read_text())
    cmd[cmd.index("-o")+1]=str(target)
    i,=[i for i,t in enumerate(cmd) if t.endswith("AstraSimNetwork.cc.o")]
    cmd[i]=str(obj)
    cmd[i+1:i+1]=["-Wl,--disable-new-dtags,-rpath,"+str(folder),"-Wl,--no-as-needed",str(lib)]
    if training:
        sys_src=REPO/"astra-sim-alibabacloud/astra-sim/system/Sys.cc"
        rec=next(r for r in json.loads((build.CACHE/"compile_commands.json").read_text())
                 if Path(r["file"]).name=="Sys.cc")
        flags=shlex.split(rec["command"])
        so=folder/"Sys.o"
        flags[flags.index("-o")+1]=str(so)
        flags[flags.index("-c")+1]=str(sys_src)
        subprocess.run(flags+["-g0","-O2"],cwd=rec["directory"],check=True)
        cmd[i:i]=["-Wl,--export-dynamic",str(so)]
    subprocess.run(cmd+list(extra_links),cwd=link.parents[2],check=True)
    check(str(lib) in subprocess.check_output(["ldd",target],text=True),"unexpected ns3 library")
    record=(replay.stem+"_hashes.json") if replay else ("train_hashes.json" if training else "matrix_hashes.json")
    if not training: front=build.NS/"scratch/AstraSimNetwork.cc"
    if training: check(b"AS_TRAIN_STEPS" in target.read_bytes(),"stale training frontend")
    tracked=[lib,target,source,front]+([sys_src] if training else [])
    (folder/record).write_text(json.dumps({str(f):sha(f) for f in tracked}))

if __name__=="__main__": main()
