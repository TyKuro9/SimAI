"""Compile the changed ns-3 objects and seeded SimAI frontend privately."""
import hashlib
import json
from pathlib import Path
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor

HERE = Path(__file__).resolve().parent
NS = HERE.parents[1] / "ns-3-alibabacloud/simulation"
CACHE = NS / "cmake-cache"
MODEL = NS / "src/point-to-point/model"
OUT = HERE / "build"
EXE = OUT / "bst"
PILOT = HERE.parent / "pp_modeling/mixed128_dp8_pp2_pilot"


def build(extra_flags=()):
    OUT.mkdir(exist_ok=True)
    records = {Path(r["file"]).name: r for r in json.loads((CACHE / "compile_commands.json").read_text())}
    def compile_one(name):
        front = name == "driver"
        source = HERE/"driver.cc" if front else MODEL/(name+".cc")
        ref = records["AstraSimNetwork.cc" if front else "switch-node.cc"]
        cmd = shlex.split(ref["command"])
        cmd.extend(extra_flags)
        target = OUT/(name+".o")
        cmd[cmd.index("-o")+1] = str(target)
        cmd[cmd.index("-c")+1] = str(source)
        cmd += [f"-I{NS}/scratch", f"-I{PILOT}", f"-I{MODEL}", "-g0", "-O2",
                "-MMD", "-MF", str(target.with_suffix(".d"))]
        dep = target.with_suffix(".d")
        if target.exists() and dep.exists():
            dependencies = dep.read_text().replace("\\\n"," ").split()[1:]
            if all((Path(ref["directory"])/f).stat().st_mtime < target.stat().st_mtime
                   for f in dependencies+[__file__]):
                return
        subprocess.run(cmd, cwd=ref["directory"], check=True)

    files = ["qbb-net-device","switch-mmu","switch-node","rdma-hw","diffr"]
    with ThreadPoolExecutor(6) as ex:
        list(ex.map(compile_one, files+["driver"]))
    def link(path, objects, extra):
        cmd = shlex.split(path.read_text())
        target = OUT/Path(cmd[cmd.index("-o")+1]).name if not extra else EXE
        cmd[cmd.index("-o")+1] = str(target)
        cmd = [arg for arg in cmd if not (arg.endswith(".cc.o") and Path(arg).name[:-5] in objects)]
        cmd[1:1] = [str(OUT/(name+".o")) for name in objects.values()]+extra
        subprocess.run(cmd, cwd=path.parents[2], check=True)
        return target
    lib = link(CACHE/"src/point-to-point/CMakeFiles/libpoint-to-point.dir/link.txt",
               dict(zip(files, files)), [])
    link(CACHE/"scratch/CMakeFiles/scratch_AstraSimNetwork.dir/link.txt",
         {"AstraSimNetwork":"driver"}, ["-Wl,--disable-new-dtags,-rpath,"+str(OUT),"-Wl,--no-as-needed",str(lib)])
    if str(lib) not in subprocess.check_output(["ldd",EXE],text=True):
        raise RuntimeError("not using private switch library")
    (OUT/"hashes.json").write_text(json.dumps({str(p): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in [EXE,lib,HERE/"driver.cc",MODEL/"diffr.h"]+[MODEL/(f+".cc") for f in files]},indent=2))

if __name__ == "__main__":
    build()
