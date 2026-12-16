"""Compile only the dual-NIC observer, linking the exact Mix routing library."""
from run_routes import HOME, MANIFEST, verify_build, sha, json
import build_latency as compiler

if __name__=="__main__":
    verify_build()
    compiler.ROOT=HOME
    compiler.main(replay=HOME/"paired.cc",extra_links=["-Wl,--export-dynamic","-l:libcrypto.so.3"])
    build=MANIFEST.parent
    original=json.loads(MANIFEST.read_text())
    paired=json.loads((build/"paired_hashes.json").read_text())
    library,=build.glob("lib*point-to-point*.so")
    assert original[str(library)]==paired[str(library)]
    paired[str(MANIFEST)]=sha(MANIFEST)
    (build/"paired_versions.json").write_text(json.dumps(paired,indent=2))
