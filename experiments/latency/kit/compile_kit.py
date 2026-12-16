"""Private build; no production SimAI binary is overwritten."""
import sys,json
from pathlib import Path
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
import build_latency as compiler
from fabric import sha,check

if __name__=="__main__":
    compiler.ROOT=HERE
    b=compiler.build
    b.OUT=HERE/"build"
    b.EXE=b.OUT/"bst"
    b.build(("-DAS_AIDC_FIXED_QP", "-I"+str(HERE)))
    # Compile the matrix replay driver against the kit library.
    old=compiler.ROOT/"a2a.cc"
    check(old.exists(),"missing a2a.cc")
    compiler.main()
    f=b.OUT/"hashes.json"
    data=json.loads(f.read_text())
    data.update({str(p):sha(p) for p in [HERE/"aidc-route.h",HERE.parent/"a2a.cc",b.OUT/"a2a"]})
    f.write_text(json.dumps(data,indent=2))
