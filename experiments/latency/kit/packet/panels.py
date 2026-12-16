"""Communications on the hybrid replay critical path, in ms per step."""
from run import BASE,check
from plot import panel,done,blue,green,plt,np,pd

def table(df):
    columns=["hybrid_5step_ms","hybrid_iter_ms","synthetic_tokens_s","pp_ms","dp_ms",
             "ratio_vs_ROFT","capacity_5step_ms","delta_ms","external_ms"]
    out=[]
    for (s,n,r),g in df.groupby(["size","topology","route"]):
        expected={17,37,59,83,109} if s==256 else {17}
        check(set(g.seed)==expected and len(g)==len(expected),"seed coverage")
        m=g[columns].median()
        out.append(dict(size=s,topology=n,route=r,n_seeds=len(g),**m.to_dict(),
                        min_diff_ms=g.diff_vs_ROFT_ms.min(),max_diff_ms=g.diff_vs_ROFT_ms.max(),
                        median_diff_ms=g.diff_vs_ROFT_ms.median(),min_ms=g.hybrid_5step_ms.min(),max_ms=g.hybrid_5step_ms.max()))
    return pd.DataFrame(out)

def summarize():
    df=pd.read_csv(BASE/"dense.csv")
    df["external_ms"]=df.pp_ms+df.dp_ms
    keys=["size","route","seed","trace","placement","calibration"]
    pairs=df.merge(df.loc[df.topology=="ROFT",keys+["hybrid_5step_ms"]].rename(columns={"hybrid_5step_ms":"ref"}),
                   on=keys,how="left",validate="m:1")
    check(len(pairs)==62 and pairs.ref.notna().all() and np.allclose(pairs.hybrid_5step_ms/pairs.ref,pairs.ratio_vs_ROFT),"reference mismatch")
    pairs["diff_vs_ROFT_ms"]=pairs.hybrid_5step_ms-pairs.ref
    tab=table(pairs)
    tab.to_csv(BASE/"summary.csv",index=False)
    print(tab[["size","route","topology","hybrid_5step_ms","pp_ms","dp_ms","median_diff_ms","min_diff_ms","max_diff_ms","delta_ms"]].round(5).to_string(index=False))
    for s in (256,576):
        for route in ("E1","E4"):
            v=tab[(tab["size"]==s)&(tab.route==route)].hybrid_5step_ms
            print(s,route,"range_ms",v.max()-v.min(),"spread_pct",100*(v.max()/v.min()-1))
    return tab

def figure(tab):
    fig,axes=panel("GPT-22B 缩量回放   |   关键路径上，哪段跨机通信更耗时？",
        "消息字节数缩至 1/1024。蓝色是 PP，绿色是 DP。每个拓扑左为 E1，右为 E4。纵轴仅统计每步关键路径上的跨机通信。")
    for s,ax in zip((256,576),axes):
        order=["Mix"]+(["MixFull"] if s==576 else [])+["ROFT","RO","HPN","ZCube"]
        x=np.arange(len(order))
        subset=tab[tab["size"]==s]
        for off,route in ((-.19,"E1"),(.19,"E4")):
            v=subset[subset.route==route].set_index("topology").loc[order]
            tx=x+off
            ax.bar(tx,v.pp_ms,width=.34,color=blue)
            ax.bar(tx,v.dp_ms,bottom=v.pp_ms,width=.34,color=green)
            for xx,y in zip(tx,v.pp_ms+v.dp_ms):
                ax.text(xx,y+.04,f"{y:.2f}",ha="center",fontsize=8.5)
        ax.set_xticks(x,order)
        ax.set_ylim(0,2.25)
        ax.set_yticks(np.arange(0,2.25,.5))
        ax.set_title(str(s)+" 卡   |   "+("五种子分项中位数" if s==256 else "仅种子 17")+"（ms / 步）",loc="left",pad=10,fontsize=13)
    done(fig,"每组 2 步预热、5 步计时。跨机按 ns-3 包级传输，计算、TP 和更新为模型估算。分项中位数之和与总量中位数可能略有差异。",BASE/"dense.png")

if __name__=="__main__":figure(summarize())
