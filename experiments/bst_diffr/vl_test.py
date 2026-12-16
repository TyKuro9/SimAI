"""Link an isolated check against the same ns-3 classes loaded by the simulator."""
import subprocess
from build import HERE, NS, OUT

def test(out=OUT, results=HERE/"micro"):
    libs=NS/"build/lib"
    cmd=["c++","-std=c++17","-DNS3_MTP","-DNS3_ASSERT_ENABLE","-DNS3_LOG_ENABLE",
         "-I"+str(NS/"build/include"),str(HERE/"test_vl.cc"),"-o",str(out/"test_vl"),
         "-Wl,--disable-new-dtags,-rpath,"+str(out)+":"+str(libs)]
    cmd.append("-Wl,--no-as-needed")
    for key in ("point-to-point","applications","internet","network","core","mtp"):
        cmd.append(str((out if key=="point-to-point" else libs)/f"libns3.36.1-{key}-debug.so"))
    subprocess.run(cmd,check=True)
    result=subprocess.check_output([out/"test_vl"],text=True)
    print(result)
    (results/"vl-test.txt").write_text(result)


if __name__=="__main__":
    test()
