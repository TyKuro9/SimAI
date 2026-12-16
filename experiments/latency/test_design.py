"""Read back the simulator inputs without calling the generator or its audit."""
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path
import csv
import unittest

ROOT=Path(__file__).resolve().parent
INPUT=ROOT/"inputs"

def rows(path):
    with path.open() as f:
        return list(csv.DictReader(f))

def physical(size,name):
    header,_,*lines=(INPUT/str(size)/f"{name}.topo").read_text().splitlines()
    graph=defaultdict(dict)
    for line in lines:
        a,b,speed,delay,loss=line.split()
        u,v=int(a),int(b)
        if u==v or u in graph[v] or loss!="0":
            raise ValueError(line)
        graph[u][v]=graph[v][u]=int(speed[:-4])
    return list(map(int,header.split()[:5])),graph

class Validation(unittest.TestCase):
    def test_switch_budget(self):
        capacities={256:16,576:32,1024:32,4096:64}
        hardware=rows(ROOT/"hardware.csv")
        self.assertEqual(len(hardware),21)
        for row in hardware:
            size,name=int(row["size"]),row["name"]
            start=size+size//8
            leafs,spines=int(row["leaves"]),int(row["spines"])
            h,graph=physical(size,name)
            self.assertEqual(h,[start+leafs+spines,8,size//8,leafs+spines,
                                size+int(row["gl"])+int(row["ls"])])
            self.assertEqual(sum(map(len,graph.values())),2*h[-1])
            self.assertEqual(set(graph),set(range(h[0])))
            for g in range(size):
                self.assertEqual(graph[g][size+g//8],1600)
                self.assertEqual(sum(graph[g].values())-1600,400)
            for u in range(start,h[0]):
                down=sum(c for v,c in graph[u].items() if v<size)
                limit=capacities[size]*400*(1 if u<start+leafs or name=="ZCube" else 2)
                self.assertLessEqual(sum(graph[u].values()),limit)
                if name=="ZCube":
                    self.assertEqual(float(row["leaf_util"]),float(row["spine_util"]))
                if down:
                    self.assertEqual(2*down,sum(graph[u].values()))

    def test_module(self):
        expected=[(256,"Mix",4,8,4,8,2),(576,"Mix",9,8,8,7,4),(576,"MixFull",9,8,9,8,4),
                  (1024,"Mix",8,16,8,16,2),(4096,"Mix",16,32,16,32,2)]
        for size,name,F,n,k,lam,kr in expected:
            h,graph=physical(size,name)
            a=size+size//8
            b=a+F*8
            self.assertEqual(n*(k-1),lam*(F-1))
            for g in range(size):
                self.assertEqual(set(graph[g]),{size+g//8,a+8*(g//(8*n))+g%8})
            for i in range(a,b):
                self.assertEqual(sum(u>=b for u in graph[i]),n)
            for s in range(b,h[0]):
                self.assertEqual(len(graph[s]),k*kr)
                self.assertEqual(len({(u-a)//8 for u in graph[s]}),k)
                self.assertEqual(len({(u-a)%8 for u in graph[s]}),kr)
            for i,j in combinations(range(a,b),2):
                common=graph[i].keys()&graph[j].keys()
                self.assertTrue(common)
                if (i-j)%8==0:
                    self.assertEqual(len(common),lam)

    def test_groups_and_volume(self):
        for size in (256,576,1024,4096):
            folder=INPUT/str(size)
            for p in folder.glob("*.pairs"):
                teams=defaultdict(dict)
                for line in p.read_text().splitlines():
                    a,b,v=map(int,line.split())
                    self.assertNotIn(b,teams[a])
                    self.assertNotEqual(a//8,b//8)
                    self.assertEqual(a%8==b%8,p.name.startswith("same"))
                    teams[a][b]=v
                self.assertEqual(set(teams),set(range(size)))
                for g,peers in teams.items():
                    self.assertEqual(len(peers),7)
                    group=set(peers)|{g}
                    self.assertEqual(len({x//8 for x in group}),8)
                    self.assertEqual(len({x%8 for x in group}),1 if p.name.startswith("same") else 8)
                    self.assertTrue(all(set(teams[q])|{q}==group for q in peers))
                    values=[4]*6+[32] if p.name.startswith("hot") else [8]*7
                    self.assertEqual(sorted(peers.values()),[v*2**20 for v in values])
            for f in folder.glob("*.csv"):
                if f.name.endswith(".ports.csv"):continue
                layout=rows(f)
                self.assertEqual(sorted(int(r["physical_sn"]) for r in layout),list(range(size//8)))
                self.assertEqual(len({(r["stage"],r["replica"]) for r in layout}),size//8)

    def test_profiles(self):
        profiles=rows(ROOT/"profiles.csv")
        self.assertEqual(len(profiles),8)
        for r in profiles:
            s,tp,pp,dp,ep,edp,ga,batch,steps=map(int,(r[x] for x in
                ("size","tp","pp","dp","ep","edp","ga","gbs","steps")))
            self.assertEqual((tp*dp*pp,ep*edp,ga*dp,steps),(s,dp,batch,5))
            lines=(INPUT/str(s)/(r["kind"]+".txt")).read_text().splitlines()
            header=lines[0].split()
            self.assertEqual(int(lines[1]),len(lines)-2)
            self.assertEqual([int(header[header.index(k)+1]) for k in ("ep:","pp:","all_gpus:","ga:")],
                             [ep,pp,s,ga])
            self.assertEqual(int(r["pp_messages"]),2*ga*(pp-1)*s//pp)
            tokens=Counter(line.split()[j] for line in lines[2:] for j in (3,6,9))
            if r["kind"]=="moe":
                self.assertEqual(tokens["ALLTOALL_EP"],64*ga)
                self.assertGreater(tokens["REDUCESCATTER_DP_EP"],0)
            else:
                self.assertEqual(next(x.split()[9] for x in lines if x.startswith("grad_param_comm ")),"ALLREDUCE")

if __name__=="__main__":
    unittest.main()
