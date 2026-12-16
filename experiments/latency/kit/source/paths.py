"""Reference candidate paths only. No queue or event simulator is embedded.
Run python3 paths.py to check dual-port pairing and path availability.
"""
import csv,itertools,hashlib
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
ROOT = Path(__file__).resolve().parent
class Paths:
    def __init__(self,g,name):
        self.name=name
        self.graph=defaultdict(dict)
        with (ROOT/f'topologies/{g}_{name}.csv').open() as f:
            for row in csv.DictReader(f):
                a,b=row['src'],row['dst']
                self.graph[a][b]=self.graph[b][a]=int(row['Gbps'])
        self.ports=[tuple(sorted(self.graph[f'G{i}'],key=lambda x:(x[0],int(x[1:])))) for i in range(g)]
    @lru_cache(maxsize=8192)
    def segment(self,x,y):
        if x==y: return ((x,),)
        if y in self.graph[x]: return ((x,y),)
        mids=self.graph[x].keys() & self.graph[y].keys()
        return tuple((x,v,y) for v in sorted(mids) if not v.startswith('G'))
    def bundles(self,src,dst):
        """Return one or two end-port bundles, each with one or more switch sequences.
        Endpoints must be different SNs. For source PXN first call proxy().
        """
        assert src//8 != dst//8
        a,b=self.ports[src],self.ports[dst]
        if self.name=='ZCube' and not set(a)&set(b): b=b[::-1]
        return tuple(paths for x,y in zip(a,b) if (paths:=self.segment(x,y)))
def proxy(src,dst):
    return 8*(src//8)+dst%8
def draw(seed,*parts):
    key='|'.join(map(str,(seed,)+parts))
    return int.from_bytes(hashlib.sha256(key.encode()).digest()[:8],'big')
def choose(bundles,route,seed,message_id,qp,packet=0,delay_ns=None):
    """Select switch sequence. message_id is a stable logical send ID across topologies.
    delay_ns(x,y) is the current local egress backlog in ns, not an end-to-end oracle.
    For A4, call once on first packet of each QP and cache until send completes.
    """
    if not bundles: raise ValueError('unreachable')
    assert route in ('E1','E2','E4','E8','E16','E32','A4','D4')
    assert 0<=qp<int(route[1:])
    idx=(draw(seed,'lane',message_id)+qp)%len(bundles)
    b=bundles[idx]
    if len(b)==1: return b[0]
    if route[0]=='E': return b[draw(seed,'ecmp',message_id,qp)%len(b)]
    if delay_ns is None: raise ValueError("queue state required")
    pkt=packet if route=='D4' else 0
    j=draw(seed,'first',message_id,qp,pkt)%len(b)
    k=(1+j+draw(seed,'second',message_id,qp,pkt)%(len(b)-1))%len(b)
    return min((b[j],b[k]),key=lambda path: delay_ns(path[0],path[1]))

if __name__=='__main__':
    count=0
    for rec in csv.DictReader((ROOT/'topologies/summary.csv').open()):
        g=int(rec['gpu']); name=rec['topology']
        p=Paths(g,name)
        # One source GPU per rail to every remote GPU, all switch paths in both bundles.
        for a,b in itertools.product(range(8),range(8,g)):
            h=p.bundles(a,b)
            assert len(h)==(0 if name=='RO' and a%8!=b%8 else len(p.ports[a]))
            assert p.bundles(proxy(a,b),b)
            if not h: continue
            assert len({lane[0][0] for lane in h})==len({lane[0][-1] for lane in h})==len(h)
            for lane in h:
                for path in lane:
                    route=(f'G{a}',)+path+(f'G{b}',)
                    assert len(set(route))==len(route)
                    assert all(y in p.graph[x] for x,y in zip(route,route[1:]))
            if a==0 and b<128:
                for r in ('E1','E4','A4','D4'):
                    for qp in range(int(r[1])):
                        assert choose(h,r,17,'msg',qp,1,lambda u,v:0) in h[(draw(17,'lane','msg')+qp)%len(h)]
            count+=1
    print('Verified reachable port pairings from the first SN:',count)
