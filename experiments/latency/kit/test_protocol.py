"""Independent validation against the supplied maps, static counts and trace semantics."""
import unittest
from itertools import permutations
from protocol import *
from micro import zero_pp

class ProtocolTest(unittest.TestCase):
    def test_placement(self):
        for s in (256,576,1024,4096):
            permutation=sorted(range(s//8),key=lambda sn:hashlib.sha256(f"AIDC/20261215/{s}/{sn}".encode()).digest())
            conf=json.loads((SRC/f"profiles/{s}.json").read_text())
            for kind,order in product(("Dense","MoE"),("P0","P1","PR")):
                cfg=conf[kind]
                rows=read(SRC/f"maps/{s}_{kind}_{order}.csv")
                self.assertEqual(sorted(int(r["gpu"]) for r in rows),list(range(s)))
                self.assertEqual(sorted(int(r["logical_rank"]) for r in rows),list(range(s)))
                for r in rows:
                    p,d,t,g=map(int,(r["p"],r["d"],r["t"],r["gpu"]))
                    a,b=d*cfg["PP"]+p,p*cfg["DP_total"]+d
                    self.assertEqual(g,8*{"P0":a,"P1":b,"PR":permutation[a]}[order]+t)
                    if kind=="MoE":
                        self.assertEqual((d%cfg["EP"],d//cfg["EP"]),(int(r["ep_index"]),int(r["expert_dp_index"])))
            for f in (SRC/"groups").glob(f"{s}_*.json"):
                groups=json.loads(f.read_text())
                self.assertEqual(sorted(g for team in groups for g in team),list(range(s)))
                for team in groups:
                    self.assertEqual(len({g//8 for g in team}),len(team))
                    self.assertEqual(len({g%8 for g in team}),8 if "Cross" in f.stem else 1)

    def test_pr_and_native(self):
        for s in (256,576,1024,4096):
            a,b=[json.loads((SRC/f"groups/{s}_{kind}_PR.json").read_text()) for kind in ("Same","Cross")]
            for sam,cross in zip(a,b):
                self.assertEqual(cross,[g//8*8+(g+i)%8 for i,g in enumerate(sam)])
                self.assertTrue(all(proxy(x,y)//8==x//8 and proxy(x,y)%8==y%8 and proxy(x,y)!=x for x,y in permutations(cross,2)))

    def test_every_static_row(self):
        prev=None
        rows=read(SRC/"static_pairs.csv")
        for record in rows:
            s,n,w,pl=int(record["gpu"]),record["topology"],record["class"],record["placement"]
            if prev!=(s,n):
                neighbors=defaultdict(set)
                for l in (HERE/f"topologies/{s}_{n}.topo").read_text().splitlines()[2+s:]:
                    a,b=map(int,l.split()[:2])
                    neighbors[a].add(b)
                    neighbors[b].add(a)
                prev=(s,n)
            pattern="Cross" if w in ("Native","PXN") else w
            groups=json.loads((SRC/f"groups/{s}_{pattern}_{pl}.json").read_text())
            count=Counter()
            for team in groups:
                edges=zip(team,team[1:]+team[:1]) if w=="DP" else zip(team,team[1:]) if w=="PP" else permutations(team,2)
                for a,b in edges:
                    x=neighbors[proxy(a,b) if w=="PXN" else a]
                    y=neighbors[b]
                    if x&y:h=2
                    elif any(i in neighbors[j] for i in x for j in y):h=3
                    elif any(neighbors[i]&neighbors[j] for i in x for j in y):h=4
                    else:h=0
                    count[h]+=1
            self.assertEqual([sum(count.values()),count[2],count[3],count[4],count[0]],
                             [int(record[k]) for k in ("pairs","min_2links","min_3links","min_4links","unreachable")])
        self.assertEqual(len(rows),315)

    def test_reference_pp(self):
        for ga in (1,2,8,16):
            self.assertEqual(zero_pp(8,ga,1000000,2000000),(ga+7)*3)

    def test_dual_qp_bindings(self):
        for n in ("HPN","ZCube"):
            p=Paths(256,n)
            for src in range(256):
                dst=(src+16)%256
                bundle=p.bundles(src,dst)
                chosen=[choose(bundle,"E4",17,f"DP64:0:{src%16}:0:{src//16}",i) for i in range(4)]
                for index in (0,-1):self.assertEqual(sorted(Counter(r[index] for r in chosen).values()),[2,2])
                if n=="ZCube":self.assertEqual(sorted(len(v)+1 for v in chosen),[2,2,4,4])

if __name__=="__main__":unittest.main()
