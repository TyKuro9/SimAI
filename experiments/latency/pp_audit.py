"""Validate 1F1B microbatch dependencies as well as all PP wire messages."""
import csv
from collections import Counter
from itertools import product
from batch import target
from fabric import check,ROOT,NAMES,MIB,SEEDS,write_csv
from validate_pp_trace import validate

def audit(j):
    s,n,w,r,seed=j
    d=target(*j)
    vol=int(w[2:])*MIB
    res=validate(d,s,8,8,12,vol)
    check(res["min_rank_compute_ticks"]==res["max_rank_compute_ticks"]==0,"PP not isolated")
    width=int(r[1:])
    with (d/"spray_subflows.csv").open() as f:
        flows={(int(row["orig_src"]),int(row["orig_dst"]),int(row["sport"])):row for row in csv.DictReader(f)}
    check(len(flows)==res["messages"]*width,"missing PP stripe")
    traffic=Counter()
    with (d/"fct.txt").open() as f:
        for line in f:
            sip,dip,sport,dp,v,t,dt,_,a,b,kind,_,count,fid=line.split()
            a,b,p=map(int,(a,b,sport))
            row=flows.pop((a,b,p))
            check(int(row["stripe_count"])==width and row["flow_id"]==fid and int(v)*width==vol and kind=="none","FCT")
            check(abs(a-b)==8 and a//64==b//64 and int(t)+int(dt)<=res["jct_ns"],"PP stage pairing")
            traffic[a,b]+=int(v)
    check(not flows and len(traffic)==s*7//4 and set(traffic.values())=={12*vol},"peer byte balance")
    with (d/"routing_audit_hops.csv").open() as f:
        hops=Counter()
        for row in csv.DictReader(f):
            check(row["cross_server"]=="1","unexpected local PP")
            hops[int(row["link_hops"])]+=int(row["payload_bytes"])
    check(sum(hops.values())==res["pp_payload_bytes"] and set(hops)<={2,3,4},"PP hop accounting")
    return dict(size=s,topology=n,route=r,seed=seed,mb=12,message_MiB=vol/MIB,ms=res["jct_ns"]/1e6,
                pp_messages=res["messages"],qps=res["messages"]*width,pp_payload_bytes=res["pp_payload_bytes"],
                compute_ticks=res["max_rank_compute_ticks"],schedule=res["schedule"],verified=res["verified"],
                hop2_MiB=hops[2]/MIB,hop3_MiB=hops[3]/MIB,hop4_MiB=hops[4]/MIB,
                xi_cross=1-hops[2]/sum(hops.values()))

if __name__=="__main__":
    jobs=list(product((256,),NAMES,("pp8",),("E1","E4"),SEEDS[:1]))
    rows=[audit(j) for j in jobs if (target(*j).parent/"ok.json").exists()]
    if rows:write_csv(ROOT/"pp8_256.csv",rows)
    print("verified PP:",len(rows),"/",len(jobs))
