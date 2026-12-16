"""Build a private replay program and use live paths only in this library."""
import sys,json
from pathlib import Path
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent.parent))
import build_latency as compiler
from fabric import sha

if __name__=="__main__":
    dest=HERE.parent/"short/verified" if "short" in sys.argv else HERE
    compiler.ROOT=dest
    dest.mkdir(exist_ok=True,parents=True)
    b=compiler.build
    b.OUT=dest/"build"
    b.EXE=b.OUT/"bst"
    if "frontend" not in sys.argv:
        b.build(("-DAS_AIDC_FIXED_QP","-DAS_AIDC_TRAINING","-I"+str(HERE)))
    if "library" not in sys.argv:
        compiler.main(replay=HERE/"replay.cc",extra_links=["-Wl,--export-dynamic","-l:libcrypto.so.3"])
        info={}
        for key in ("hashes","replay_hashes"):
            info.update(json.loads((b.OUT/(key+".json")).read_text()))
        info.update({str(p):sha(p) for p in (HERE/"aidc-route.h",b.PILOT/"seeded_network.cc")})
        (b.OUT/"versions.json").write_text(json.dumps(info,indent=2))
