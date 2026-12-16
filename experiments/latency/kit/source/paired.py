"""Pair actual measured times with ROFT. Usage: python3 paired.py my_results.csv > comparison.csv
Times are in ms. Rows with status other than OK are not measured values.
"""
from pathlib import Path
from collections import defaultdict
import csv, sys, statistics, math
ROOT=Path(__file__).resolve().parent
def read(path):
    with open(path,encoding="utf-8-sig",newline="") as f:
        return list(csv.DictReader(f))
def unique(records):
    out={}
    for r in records:
        if r['run_id'] in out: raise ValueError("Duplicate ID "+r['run_id'])
        out[r['run_id']]=r
    return out
def main(path):
    planned=unique(read(ROOT/'runs.csv'))
    results=unique(read(path))
    if not set(results)<=set(planned): raise ValueError("Unknown run IDs")
    groups=defaultdict(list)
    skipped=0
    for run,obs in results.items():
        r=planned[run]
        ref=results.get(r['reference_id'])
        if obs['status']!='OK' or not ref or ref['status']!='OK':
            skipped+=1
            continue
        match=['backend','calibration_id','trace_hash','placement_hash']
        if any(not obs[k].strip() or obs[k]!=ref[k] for k in match):
            raise ValueError("Backend, calibration, logical trace or placement mismatch: "+run)
        key=r['primary_ms']+'_ms'
        t,baseline=float(obs[key]),float(ref[key])
        if not all(math.isfinite(x) and x>0 for x in [t,baseline]): raise ValueError("Invalid time: "+run)
        k=tuple(r[x] for x in ['gpu','topology','workload','placement','route','pxn','primary_ms'])+(obs['backend'],obs['calibration_id'])
        groups[k].append((t,t/baseline,r['seed']))
    out=csv.writer(sys.stdout)
    out.writerow(['gpu','topology','workload','placement','route','pxn','metric','backend','calibration_id',
                  'paired_n','median_ms','median_ratio_vs_ROFT','min_ratio','max_ratio','seeds','all_5'])
    for k,v in sorted(groups.items()):
        t,rat,seeds=zip(*v)
        out.writerow([*k,len(v),statistics.median(t),statistics.median(rat),min(rat),max(rat),'|'.join(seeds),int(len(v)==5)])
    print('Submitted:',len(results),'of',len(planned),'unpaired or non-OK:',skipped,file=sys.stderr)
if __name__=='__main__':
    if len(sys.argv)!=2: raise SystemExit(__doc__)
    main(sys.argv[1])
