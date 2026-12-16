import unittest
from design import *
from validate_pp_trace import action_order
from protocol import read
from collections import defaultdict

class ShortWorkload(unittest.TestCase):
    def test_trim(self):
        for s,m in product(SIZES,MODELS):
            source=(ROOT/f"inputs/{s}/{m.lower()}.txt").read_text()
            reduced=(PROFILES/f"{s}_{m}.txt").read_text()
            orig,old,rows=split(source)
            h,spans,short=split(reduced)
            self.assertEqual(len(spans),GA)
            self.assertEqual(read_payloads(source),read_payloads(reduced))
            self.assertEqual(rows[:old[0][0]],short[:spans[0][0]])
            self.assertEqual(rows[old[-1][1]+1:],short[spans[-1][1]+1:])
            for i,(lo,hi) in enumerate(spans):
                body=short[lo:hi+1]
                if m=="Dense":
                    self.assertEqual(body,rows[old[i][0]:old[i][0]+3])
                else:
                    self.assertEqual(body,rows[old[i][0]:old[i][0]+8]+[rows[old[i][1]]])
                    self.assertEqual(sum(x.split()[3]=="ALLTOALL_EP" for x in body),2)

    def test_schedule(self):
        for s,m in product(SIZES,MODELS):
            name=f"{s}_{m}.schedule"
            full=(PROFILES/name).read_text().splitlines()
            one=(PACKET/name).read_text().splitlines()
            self.assertEqual(full[1:],one[1:])
            self.assertEqual(full[0].split()[:-3],one[0].split()[:-3])
            self.assertTrue(one[0].endswith(" 0 1 1"))
            content=iter(full)
            g,d,p,e,ga,l,pp,grad,expert,update,warm,num,factor=map(int,next(content).split())
            self.assertEqual((g,ga,l,warm,num,factor),(s,8,1,2,5,1))
            self.assertEqual(s,p*d*8)
            self.assertEqual((pp,grad,expert),read_payloads((ROOT/f"inputs/{s}/{m.lower()}.txt").read_text()))
            for j in range(p):
                for direction,index in action_order(j,p,ga,"1f1b"):
                    mb,back,segments=map(int,next(content).split())
                    self.assertEqual((mb,back,segments),(index,int(direction=="backward"),1 if e==1 else 3))
                    for _ in range(segments):next(content)
            self.assertIsNone(next(content,None))

    def test_paths_and_totals(self):
        checks=defaultdict(int)
        for row in read(BASE/"paths.csv"):
            self.assertEqual(sum(int(row["hop"+str(h)]) for h in (2,3,4)),int(row["bytes"]))
            checks[int(row["size"]),row["model"],row["topology"]]+=int(row["bytes"])
        expected={(int(x["size"]),x["model"]):int(x["total_bytes"]) for x in read(BASE/"traffic.csv") if x["step"]=="0"}
        for s in SIZES:
            for m,n in product(MODELS,NETWORKS[s]):
                self.assertEqual(checks[s,m,n],expected[s,m])

    def test_paired_estimates(self):
        paired=defaultdict(set)
        for x in read(BASE/"estimates.csv"):
            k=(int(x["size"]),x["model"],x["topology"],x["route"])
            self.assertNotIn(int(x["seed"]),paired[k])
            paired[k].add(int(x["seed"]))
            self.assertAlmostEqual(float(x["estimated_5step_ms"]),5*float(x["estimated_step_ms"]))
            self.assertAlmostEqual(float(x["expert_dp_ms"])+float(x["shared_dp_ms"]),float(x["dp_ms"]))
        self.assertEqual(len(paired),44)
        self.assertTrue(all(v==set(SEEDS) for v in paired.values()))
