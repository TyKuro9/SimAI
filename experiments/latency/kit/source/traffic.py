"""Create a simulator-neutral experiment manifest, rank maps and communication groups.
Python >= 3.10. Does NOT launch a simulator or claim measured results.
"""
import csv, json, hashlib, itertools
from functools import lru_cache
from math import isqrt
from collections import Counter,defaultdict
from pathlib import Path
ROOT=Path(__file__).resolve().parent
SCALES=[256,576,1024,4096]
SEEDS=[17,37,59,83,109]
BASE=['Mix','ROFT','HPN','RO','ZCube']
R=['E1','E4','A4','D4']
CORE=['Dense','MoE','DP64','PP8','Same','Native','PXN']
PAIRED=['Dense','MoE','DP64','PP8']
def save(name,header,rows):
    f=ROOT/name
    f.parent.mkdir(parents=True,exist_ok=True)
    with f.open('w',encoding='utf-8',newline='') as out:
        w=csv.writer(out)
        w.writerow(header)
        w.writerows(rows)

@lru_cache(None)
def perm(g):
    # Independent of transport seed. Sorting the hash makes this language independent.
    return sorted(range(g//8),key=lambda sn:hashlib.sha256(f'AIDC/20261215/{g}/{sn}'.encode()).digest())

def rank(p,d,t,P,D,pl):
    sn=d*P+p if pl=='P0' else p*D+d
    if pl=='PR': sn=perm(8*P*D)[d*P+p]
    return 8*sn+t

def training(g,w):
    dense=w=='Dense'
    p=8 if dense else 2
    d=g//(8*p)
    ep=1 if dense else (4 if g==576 else 8)
    b=({256:384,576:864,1024:1536,4096:1536}[g] if dense else (576 if g==576 else 1024))
    assert d%ep==b%d==0 and g==8*p*d
    model=('GPT22' if g<1024 else 'GPT175') if dense else 'Mixtral8x7B'
    seq=4096 if model=='GPT175' else 2048
    return dict(model=model,TP=8,PP=p,DP_total=d,EP=ep,expert_DP=d//ep if not dense else None,
                ETP=8 if not dense else None,CP=1,sequence_parallel=True,seq=seq,GBS=b,MBS=1,
                microbatches=b//d,VPP=1,precision='BF16',schedule='1F1B',warmup_steps=2,timed_steps=5,
                top_k=2 if not dense else None,experts=8 if not dense else None,
                layers={'GPT22':48,'GPT175':96,'Mixtral8x7B':32}[model],
                hidden={'GPT22':6144,'GPT175':12288,'Mixtral8x7B':4096}[model],
                heads={'GPT22':64,'GPT175':96,'Mixtral8x7B':32}[model],
                dp_sync='ring_allreduce_after_accumulation',gradient_dtype='BF16',
                async_dp_overlap=False,optimizer='AdamW',activation_recompute='full_layer')

def groups(g,kind,pl):
    # All peers of one group are on distinct supernodes.
    sets=[]
    if kind in ('Same','Cross'):
        b=g//64
        for u,t in itertools.product(range(b),range(8)):
            sets.append([8*(u+e*b if pl=='spread' else perm(g)[8*u+e] if pl=='PR' else 8*u+e)
                         + ((t+e)%8 if kind=='Cross' else t) for e in range(8)])
    elif kind in ('MoE_DP','MoE_EP','MoE_EDP','MoE_PP'):
        c=training(g,'MoE')
        D,P,E=c['DP_total'],c['PP'],c['EP']
        if kind=='MoE_PP':
            sets=[[rank(p,d,t,P,D,pl) for p in range(P)] for d,t in itertools.product(range(D),range(8))]
        else:
            for p,t in itertools.product(range(P),range(8)):
                s=[rank(p,d,t,P,D,pl) for d in range(D)]
                if kind=='MoE_DP': sets.append(s)
                if kind=='MoE_EP': sets.extend(s[j:j+E] for j in range(0,D,E))
                if kind=='MoE_EDP': sets.extend(s[j::E] for j in range(E))
    else:
        P=2 if kind=='DP' else 8
        D=g//(8*P)
        if kind in ('DP','Dense_DP'):
            sets=[[rank(p,d,t,P,D,pl) for d in range(D)] for p,t in itertools.product(range(P),range(8))]
        elif kind=='PP':
            sets=[[rank(p,d,t,P,D,pl) for p in range(P)] for d,t in itertools.product(range(D),range(8))]
        else: raise ValueError(kind)
    assert sorted(itertools.chain.from_iterable(sets))==list(range(g))
    for s in sets:
        assert len(s)==len(set(x//8 for x in s))
        assert len(set(x%8 for x in s))==(8 if kind=='Cross' else 1)
    return sets

def jobs(g):
    return dict(Dense=training(g,'Dense'),MoE=training(g,'MoE'),
      **{f'DP{b}':dict(operation='ring_allreduce',input_MiB_per_gpu=b,
          channels=1,groups=16,group_size=g//16,steps=2*(g//16-1)) for b in [16,64,256]},
      **{f'PP{b}':dict(operation='1F1B',TP=8,PP=8,DP=g//64,microbatches=16,MiB_per_direction_per_rank=b,
                        compute_us_per_stage_forward=1000,compute_us_per_stage_backward=2000) for b in [1,8,32]},
      **{w:dict(operation='alltoallv' if w=='Hot' else 'alltoall',group_size=8,
        total_remote_MiB_per_source=56,transport='source_proxy' if w=='PXN' else 'direct',
        distribution='to peer 0:32, to other remote peers:4, source 0:8 per peer' if w=='Hot' else '8 MiB per remote peer',
        pattern='Cross' if w in ('Native','PXN') else 'Same') for w in ['Same','Native','PXN','Hot']})

def workload_files(g,w,pl):
    kind={'MoE':'MoE','Dense':'Dense','Same':'Same','Native':'Cross','PXN':'Cross','Hot':'Same'}.get(w,w[:2])
    if w in ('Dense','MoE'): return f'maps/{g}_{kind}_{pl}.csv'
    return f'groups/{g}_{kind}_{pl}.json'

def emit_maps():
    for g in SCALES:
        for w in ('Dense','MoE'):
            c=training(g,w)
            P,D,E=c['PP'],c['DP_total'],c['EP']
            for pl in ('P0','P1','PR'):
                rows=[]
                for p,d,t in itertools.product(range(P),range(D),range(8)):
                    i=rank(p,d,t,P,D,pl)
                    rows.append(((p*D+d)*8+t,p,d,t,d%E if E>1 else '',d//E if E>1 else '',i//8,i))
                assert sorted(r[-1] for r in rows)==list(range(g))
                save(workload_files(g,w,pl),['logical_rank','p','d','t','ep_index','expert_dp_index','sn','gpu'],rows)
        for kind in ['DP','PP','Dense_DP','MoE_DP','MoE_EP','MoE_EDP','MoE_PP','Same','Cross']:
            for pl in (['spread','compact','PR'] if kind in ('Same','Cross') else ['P0','P1','PR']):
                file=ROOT/f'groups/{g}_{kind}_{pl}.json'
                file.parent.mkdir(exist_ok=True)
                file.write_text(json.dumps(groups(g,kind,pl))+'\n',encoding='utf-8')
        (ROOT/f'profiles/{g}.json').write_text(json.dumps(jobs(g),indent=2)+'\n',encoding='utf-8')

def matrix():
    # Each run ID is unique. Native RO cannot finish, recorded once per graph.
    rows=[]; seen=set()
    def add(stage,g,top,w,route,seed,pl=None):
        if w=='Native' and top=='RO': return
        if pl is None: pl='PR' if w in ('Same','Native','PXN','Hot') else ('P1' if w.startswith('PP') else 'P0')
        key=f'{g}_{w}_{pl}_{route}_{seed}'
        run=key+'_'+top
        assert run not in seen,run
        seen.add(run)
        graph=f'topologies/{g}_{top}.csv'
        ref=key+'_ROFT'
        mapping=workload_files(g,w,pl)
        for path in (graph,mapping): assert (ROOT/path).is_file(),path
        rows.append([run,stage,seed,g,top,w,pl,route,'source_proxy' if w=='PXN' else 'off',graph,
                    f'profiles/{g}.json',mapping,ref,'JCT5' if w in ('Dense','MoE') else ('PP_span' if w.startswith('PP') else 'CCT')])
    for g in SCALES:
        for top in BASE+(['MixFull'] if g==576 else []):
            for w,r,seed in itertools.product(CORE,R,SEEDS):
                stage='main'
                if top=='MixFull': stage='module'
                elif g==256 and seed==17 and r in ('E1','E4'): stage='pilot'
                add(stage,g,top,w,r,seed)
            for w,r,seed in itertools.product(PAIRED,['E4','D4'],SEEDS):
                add('placement',g,top,w,r,seed,'P0' if w=='PP8' else 'P1')
            for w,seed in itertools.product(['DP16','DP256','PP1','PP32','Hot','Same','Native','PXN'],SEEDS):
                add('sensitivity',g,top,w,'E4',seed,'compact' if w in ('Same','Native','PXN') else None)
            for w,seed in itertools.product(PAIRED+['Same','Native','PXN'],SEEDS):
                add('ordering',g,top,w,'E4',seed,'PR' if w in PAIRED else 'spread')
            if g==256:
                for w,r,seed in itertools.product(['DP64','Native'],['E2','E8','E16','E32'],SEEDS):
                    add('qp',g,top,w,r,seed)
    assert all(r[-2] in seen for r in rows)
    header=['run_id','stage','seed','gpu','topology','workload','placement','route','pxn','edge_file','profile_file','mapping_file','reference_id','primary_ms']
    rows.sort(key=lambda r:(['pilot','main','module','placement','sensitivity','ordering','qp'].index(r[1]),r[3],r[2],r[5],r[7],r[4]))
    save('runs.csv',header,rows)
    save('quick10.csv',header,[r for r in rows if r[1]=='pilot' and r[5]=='DP64'])
    save('pilot.csv',header,[r for r in rows if r[1]=='pilot'])
    if not (ROOT/'results_template.csv').exists(): save('results_template.csv',['run_id','status','backend','calibration_id','trace_hash','placement_hash','JCT5_ms','iter_mean_ms',
       'CCT_ms','PP_span_ms','PP_wait_ms','msg_p99_ms','max_ls_bytes','max_gpu_tx_bytes','critical_group','note'],[])
    print('Runs by stage:',Counter(r[1] for r in rows),'total',len(rows))
    print('Primary by workload:',Counter(r[5] for r in rows if r[1] in ('pilot','main')))
    print('Primary by scale:',Counter(r[3] for r in rows if r[1] in ('pilot','main')))

def static():
    # These are endpoint counts, not delay predictions. For PXN use the proxy GPU as the NIC source.
    table=[]
    for rec in csv.DictReader((ROOT/'topologies/summary.csv').open(encoding='utf-8')):
        g=int(rec['gpu']);top=rec['topology']
        gl=defaultdict(set);up=defaultdict(set)
        with (ROOT/f'topologies/{g}_{top}.csv').open() as f:
            for row in csv.DictReader(f):
                a,b=row['src'],row['dst']
                if a.startswith('G'): gl[int(a[1:])].add(b)
                else: up[a].add(b);up[b].add(a)
        for kind in ['DP','PP','Same','Native','PXN']:
            for pl in (['spread','compact','PR'] if kind in ('Same','Native','PXN') else ['P0','P1','PR']):
                hh=Counter()
                for s in groups(g,'Cross' if kind in ('Native','PXN') else kind,pl):
                    if kind=='DP': pairs=zip(s,s[1:]+s[:1])
                    elif kind=='PP': pairs=zip(s,s[1:])
                    else: pairs=itertools.permutations(s,2)
                    for a,b in pairs:
                        if kind=='PXN': a=8*(a//8)+b%8
                        if gl[a]&gl[b]: h=2
                        elif any(v in up[u] for u in gl[a] for v in gl[b]): h=3
                        elif any(up[v]&up[u] for u in gl[a] for v in gl[b]): h=4
                        else:h='NA'
                        hh[h]+=1
                cnt=sum(hh.values())
                assert hh['NA']==(cnt if kind=='Native' and top=='RO' else 0)
                table.append([g,top,kind,pl,cnt,hh[2],hh[3],hh[4],hh['NA'],1-hh['NA']/cnt])
    save('static_pairs.csv',['gpu','topology','class','placement','pairs','min_2links','min_3links','min_4links','unreachable','native_or_postproxy_coverage'],table)
    print('Static checks',len(table),'unreachable rows',sum(t[-1]<1 for t in table))

def main():
    (ROOT/'profiles').mkdir(exist_ok=True)
    emit_maps()
    matrix()
    static()
    files=[f for f in sorted(ROOT.rglob('*')) if f.is_file() and f.suffix in ('.json','.csv','.py') and not f.name.startswith('results_')]
    (ROOT/'checksums.sha256').write_text(''.join(f'{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.relative_to(ROOT).as_posix()}\n' for f in files))

if __name__=='__main__': main()
