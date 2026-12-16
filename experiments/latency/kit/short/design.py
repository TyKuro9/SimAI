"""Original payloads with a short 1F1B event graph, never rescaled bytes."""
import sys
from pathlib import Path
BASE=Path(__file__).resolve().parent
sys.path.insert(0,str(BASE.parent))
import scaled
from protocol import ROOT,HERE,SRC,sha,read,check,write_csv,product,json
import numpy as np

SEEDS=(17,37,59,83,109)
SIZES=(256,576)
MODELS=("Dense","MoE")
GA=8
PROFILES=BASE/"inputs"
PACKET=BASE/"one_step"
NETWORKS={s:("Mix","ROFT","HPN","RO","ZCube")+(("MixFull",) if s==576 else ()) for s in SIZES}
def split(text):
    header,count,*lines=text.splitlines()
    tokens=header.split()
    spans=[tuple(map(int,k.split("-"))) for k in tokens[tokens.index("pp_microbatch_ranges:")+1].split(",")]
    check(len(lines)==int(count) and len(spans)==int(tokens[tokens.index("ga:")+1]),"workload format")
    return tokens,spans,lines

def trim(original,model,ga=GA):
    h,spans,rows=split(original)
    check(1<=ga<=len(spans),"GA")
    compact=rows[:spans[0][0]]
    result=[]
    for a,b in spans[:ga]:
        body=rows[a:b+1]
        labels=[x.split()[0] for x in body]
        start="attention_layer" if model=="Dense" else "attention_column"
        starts=[i for i,name in enumerate(labels) if name==start]
        check(labels[0]=="embedding_layer" and starts[0]==1 and len(starts)>1,"layer format")
        final=body[-1:] if labels[-1]=="final_column" else []
        first=body[:starts[1]]+final
        result.append(f"{len(compact)}-{len(compact)+len(first)-1}")
        compact.extend(first)
    compact.extend(rows[spans[-1][1]+1:])
    h[h.index("ga:")+1]=str(ga)
    h[h.index("pp_microbatch_ranges:")+1]=",".join(result)
    return "\n".join([" ".join(h),str(len(compact)),*compact])+"\n"

def read_payloads(text):
    h,_,lines=split(text)
    by_name={r[0]:r for r in map(str.split,lines)}
    return (int(h[h.index("pp_comm:")+1]),int(by_name["grad_param_comm"][10]),
            int(by_name["moe_grad_norm2"][10]))

def totals(cfg,meta,counts):
    d,p,e,ga=[cfg[k] for k in ("DP_total","PP","EP","microbatches")]
    pp=2*(p-1)*ga*8*d*meta["pp_B"]
    dp=16*p*((d-1)*meta["dp_B"]+(d//e-1)*e*meta["expert_dp_B"])
    # Four passes per layer, excluding assignments kept on the same device.
    ep=0
    if counts is not None:
        local=counts[...,np.arange(d),np.arange(d)%e]
        ep=4*8*1024*(int(counts.sum())-int(local.sum()))
    return pp,dp,ep

def prepare(s,model):
    original=ROOT/f"inputs/{s}/{model.lower()}.txt"
    old=next(x for x in read(ROOT/"profiles.csv") if int(x["size"])==s and x["kind"]==model.lower())
    check(sha(original)==old["profile_sha256"],"parent trace changed")
    desc=json.loads((SRC/f"profiles/{s}.json").read_text())[model]
    p,d,e=[desc[k] for k in ("PP","DP_total","EP")]
    cfg=dict(desc,layers=p,microbatches=GA,GBS=GA*d*desc["MBS"])
    file=PROFILES/f"{s}_{model}.txt"
    file.write_text(trim(original.read_text(),model))
    (PROFILES/f"{s}_{model}.json").write_text(json.dumps(cfg,indent=2))
    meta=scaled.profile(s,model,config=cfg,workload=file,out=PROFILES,factor=1,token_template=desc)
    expected=read_payloads(original.read_text())
    check(expected==read_payloads(file.read_text())==(meta["pp_B"],meta["dp_B"],meta["expert_dp_B"]),"payload changed")
    lines=(PROFILES/f"{s}_{model}.schedule").read_text().splitlines()
    h=lines[0].split()
    check(h[-3:]==["2","5","1"] and list(map(int,h[6:9]))==list(expected),"timing header")
    lines[0]=" ".join(h[:-3]+["0","1","1"])
    (PACKET/f"{s}_{model}.schedule").write_text("\n".join(lines)+"\n")
    counts=[None]*7
    if model=="MoE":
        counts=np.fromfile(PROFILES/f"{s}.tokens",dtype="<u2").reshape(7,p,GA,1,d,e)
        parent=np.fromfile(HERE/f"screen/{s}.tokens",dtype="<u2").reshape(7,p,desc["microbatches"],desc["layers"]//p,d,e)
        check(np.array_equal(counts,parent[:,:,:GA,:1]),"expert assignment changed")
        check(np.all(counts.sum(axis=-1)==2*cfg["seq"]),"unassigned token")
        counts[0].tofile(PACKET/f"{s}.tokens")
    volumes=[]
    for i,step in enumerate(counts):
        pp,dp,ep=totals(cfg,meta,step)
        volumes.append(dict(size=s,model=model,step=i,pp_bytes=pp,dp_bytes=dp,ep_bytes=ep,total_bytes=pp+dp+ep))
    meta.update(layers=cfg["layers"],old_layers=desc["layers"],old_ga=desc["microbatches"],gbs=cfg["GBS"],
                original_hash=sha(original),short_hash=sha(file),step_hash=sha(PACKET/f"{s}_{model}.schedule"))
    return meta,volumes

if __name__=="__main__":
    for out in (PROFILES,PACKET):out.mkdir(exist_ok=True)
    profiles,traffic=[],[]
    for s,m in product(SIZES,MODELS):
        meta,volumes=prepare(s,m)
        profiles.append(meta)
        traffic.extend(volumes)
        print(s,m,meta["pp_B"],meta["dp_B"],meta["expert_dp_B"],[round(x/2**30,3) for x in list(volumes[0].values())[3:]])
    write_csv(BASE/"profiles.csv",profiles)
    write_csv(BASE/"traffic.csv",traffic)
    for s in SIZES:
        for n in NETWORKS[s]:scaled.paths(s,n,output=PROFILES/f"{s}_{n}.graph")
