"""Pack locally auditable results without shipping raw logs or simulator builds."""
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
from hashlib import sha256
import csv
import sys

HERE=Path(__file__).resolve().parent
ROOT=HERE.parent
def selected():
    for p in HERE.iterdir():
        if p.is_file() and p.suffix in {".cc",".cpp",".h",".py",".csv",".json",".md",".png"}:yield p
    for name in ("screen","screen_16","source","topologies"):
        for p in (HERE/name).rglob("*"):
            if p.is_file() and p.suffix not in (".graph",".pyc"):yield p
    for sub in ("cells","scale_checks"):
        for p in (HERE/sub).glob("*/*"):
            if p.name in ("metrics.json","plan.json","rings.csv","boundaries.csv","link_bytes.csv","dp.txt","pp.txt"):
                yield p
    for p in ("transport.conf","hardware.csv","profiles.csv","a2a.cc","dp_audit.py","build_latency.py",
              "profiles.py","fabric.py","plot.py","batch.py"):
        yield ROOT/p
    for s in ("256","576"):
        for f in ("dense.txt","moe.txt","dp64.txt"):
            yield ROOT/"inputs"/s/f

def extended():
    yield HERE/"AIDC_Latency.html"
    for name in ("critical","placement","local","packet"):
        for p in (HERE/name).iterdir():
            if p.is_file() and p.suffix in {".py",".cc",".h",".md",".csv",".json",".png",".tokens",".schedule"}:
                yield p
    for sub in ("cells","scale_checks","recheck"):
        for p in (HERE/"local"/sub).glob("*/*"):
            if p.name in {"metrics.json","plan.json","decisions.csv","rings.csv","link_bytes.csv","endpoints.csv"}:yield p
    for s in ("1024","4096"):
        for f in ("dense.txt","moe.txt"):yield ROOT/"inputs"/s/f
    yield HERE/"packet/build/versions.json"
    for p in (HERE/"packet/serial").glob("*/*"):
        if p.name in {"steps.csv","actions.csv","draws.csv","inputs.json","success.json"}:
            yield p

def archive(full=False):
    target=HERE/("AIDC_Latency_Study.zip" if full else "AIDC_Latency_Results.zip")
    hashes={}
    with ZipFile(target,"w",ZIP_DEFLATED,compresslevel=6) as z:
        files=list(selected())
        if full:files.extend(extended())
        for p in sorted(files):
            name=p.relative_to(ROOT).as_posix()
            data=p.read_bytes()
            hashes[name]=sha256(data).hexdigest()
            z.writestr(name,data)
        z.writestr("SHA256SUMS","\n".join(f"{val}  {name}" for name,val in hashes.items())+"\n")
    with ZipFile(target) as z:
        assert z.testzip() is None and len(z.namelist())==len(hashes)+1
        for path,h in hashes.items():assert sha256(z.read(path)).hexdigest()==h
        for folder,want in (("cells",94),("scale_checks",60)):
            assert sum(name.startswith("kit/"+folder+"/") and name.endswith("/metrics.json") for name in hashes)==want
        assert sum(name.startswith("kit/screen") and "/shrink" in name and name.endswith(".csv") for name in hashes)==440
        if full:
            for name,expected in (("cells",140),("scale_checks",9),("recheck",5)):
                assert sum(k.startswith("kit/local/"+name+"/") and k.endswith("/metrics.json") for k in hashes)==expected
            for name,expected in (("critical",420),("placement",220)):
                assert sum(k.startswith("kit/"+name+"/shrink") and k.endswith(".csv") for k in hashes)==expected
            for name,expected in (("measured",140),("step_load",3600),("identical_repeats",5),("repeats",50)):
                assert len(list(csv.DictReader(z.read(f"kit/local/{name}.csv").decode().splitlines())))==expected
            for name,expected in (("dense",62),("summary",22)):
                assert len(list(csv.DictReader(z.read(f"kit/packet/{name}.csv").decode().splitlines())))==expected
            for name in ("steps.csv","actions.csv","draws.csv","inputs.json","success.json"):
                assert sum(k.startswith("kit/packet/serial/") and k.endswith("/"+name) for k in hashes)==62
            for key in ("local/REPORT.md","local/routes.png","packet/dense.png"):
                assert "kit/"+key in hashes
        for name,count in (("measured",94),("scale_checks",60),("study_status",5415)):
            assert len(list(csv.DictReader(z.read(f"kit/{name}.csv").decode().splitlines())))==count
        print(len(hashes),"verified files,",target.stat().st_size,"bytes")

if __name__=="__main__":archive("extended" in sys.argv)
