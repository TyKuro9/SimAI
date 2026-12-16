"""Build the native adaptive/DiffR variants without overriding baseline QP routes."""
import json
import sys
from pathlib import Path

HOME=Path(__file__).resolve().parent
sys.path.insert(0,str(HOME.parents[2]))
import build_latency as compiler
from fabric import sha

if __name__=="__main__":
    compiler.ROOT=HOME
    b=compiler.build
    b.OUT=HOME/"build"
    b.EXE=b.OUT/"bst"
    b.build(("-DAS_AIDC_STUDY","-DAS_AIDC_TRAINING","-I"+str(HOME)))
    if "library" not in sys.argv:
        compiler.main(replay=HOME/"native.cc",extra_links=["-Wl,--export-dynamic","-l:libcrypto.so.3"])
        manifest={}
        for name in ("hashes","native_hashes"):
            manifest.update(json.loads((b.OUT/(name+".json")).read_text()))
        packet=HOME.parents[1]/"packet"
        manifest.update({str(f):sha(f) for f in (packet/"replay.cc",packet/"aidc-route.h",
                          HOME/"study-watch.h",b.PILOT/"seeded_network.cc")})
        (b.OUT/"versions.json").write_text(json.dumps(manifest,indent=2))
