"""Independent hand-solvable bounds for pipeline stalls versus critical transfer time."""
import unittest
from tempfile import TemporaryDirectory
from protocol import *

class CriticalPath(unittest.TestCase):
    def toy(self,D):
        with TemporaryDirectory() as tmp:
            dest=Path(tmp)
            S=D*16
            with (dest/"schedule").open("w") as f:
                print(S,D,2,1,1,1,50000,100000,0,1000,2,5,16,file=f)
                for stage in range(2):
                    print("0 0 1\n1000000 2500 4\n0 1 1\n2000000 2500 4",file=f)
            with (dest/"graph").open("w") as f:
                print(S+1,S,file=f)
                for u in range(S):print(u,S,400,file=f)
                for u in range(S):
                    for v in range(u%8,S,8):
                        if u!=v:print(u,v,1,1,1,S,file=f)
            subprocess.run([HERE/"build/critical_screen",dest/"schedule",dest/"graph","unused","4","17",dest/"out"],check=True)
            rows=read(dest/"out")
            self.assertEqual(len(rows),7)
            for r in rows:
                self.assertEqual(int(r["last_stage"]),0)
                # Two stages each do 3 ms compute, 5 us TP, each PP
                # transfer takes 1 us to serialize plus 2 us propagation.
                self.assertAlmostEqual(float(r["critical_compute_ms"]),6)
                self.assertAlmostEqual(float(r["critical_tp_ms"]),.010)
                self.assertAlmostEqual(float(r["critical_pp_ms"]),.006)
                self.assertAlmostEqual(float(r["upstream_wait_ms"]),3.011)
                self.assertAlmostEqual(float(r["critical_ep_ms"]),0)
                self.assertAlmostEqual(float(r["critical_update_ms"]),.001)
                # Only the last stage-0 DP tail is exposed on the path.
                tail=.006 if D==2 else 0
                self.assertAlmostEqual(float(r["critical_dp_ms"]),tail)
                self.assertAlmostEqual(float(r["elapsed_ms"]),6.017+tail)
    def test_pp_only(self): self.toy(1)
    def test_dp_overlap(self): self.toy(2)

if __name__=="__main__":unittest.main()
