"""Paired comparisons. Positive numbers mean a shorter completion time."""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager
from matplotlib.colors import LinearSegmentedColormap
from matplotlib.ticker import FuncFormatter
import numpy as np
import pandas as pd
from matrix import ROOT, SUITE, SIZES

families={font.name for font in font_manager.fontManager.ttflist}
cjk=next(f for f in ("Noto Sans CJK SC","Noto Sans CJK JP","Droid Sans Fallback") if f in families)
plt.rcParams.update({"font.family":cjk,"axes.unicode_minus":False,
                     "axes.spines.top":False,"axes.spines.right":False,"font.size":12,
                     "text.color":"#1b3546","axes.labelcolor":"#1b3546","axes.titleweight":"bold",
                     "xtick.color":"#1b3546","ytick.color":"#1b3546","axes.edgecolor":"#d0dbe0"})
LABEL=["DP 2 MiB  ·  R=0.5","DP 8 MiB  ·  R=0.5","DP 8 MiB  ·  R=1.5",
       "PP  ·  每方向 1/4 发送","PP  ·  全并发发送","同轨均匀 A2A","跨轨均匀 A2A","跨轨偏斜 A2Av"]
BLUE,RED,GREEN="#255585","#bc482a","#00746c"
COLORS=LinearSegmentedColormap.from_list("diff",["#a7351a","#f7c2a5","#f5f6f5","#a8dfd1","#00665b"])


def heatmap(table):
    fig,axs=plt.subplots(1,2,figsize=(13,6.2))
    fig.subplots_adjust(left=.213,right=.98,bottom=.18,top=.77,wspace=.13)
    fig.text(.02,.921,"开放中转后，各类通信的完成时间变化",fontsize=20,weight="bold")
    fig.text(.02,.855,"相对最短逐包的时间缩短比例。绿色为更快，红色为更慢。每格取三个配对种子的平均时间计算。",fontsize=12)
    for i,(ax,mode,title) in enumerate(zip(axs,["diffr","aware"],["原版 DiffR","冗余感知 DiffR"])):
        z=table.pivot(index="name",columns="size",values=mode+"_vs_short_pct").loc[list(SUITE),list(SIZES)].to_numpy()
        # Reduce visual dominance of very large regressions; every cell shows its exact value.
        scale=np.clip(np.arcsinh(z/8)/np.arcsinh(80/8),-1,1)
        ax.imshow(scale,cmap=COLORS,vmin=-1,vmax=1,aspect="auto")
        ax.set_title(title,pad=11)
        ax.set_xticks(range(4),[f"{x} 卡" for x in SIZES])
        ax.set_yticks(range(len(LABEL)),LABEL if not i else [""]*len(LABEL))
        ax.tick_params(length=0,pad=7)
        for sp in ax.spines.values(): sp.set_visible(False)
        for j in range(1,len(LABEL)): ax.axhline(j-.5,color="white",lw=3 if j in (3,5) else 1.2)
        for j in range(1,4): ax.axvline(j-.5,color="white",lw=1.2)
        for (y,x),value in np.ndenumerate(z):
            label="0.0%" if abs(value)<.05 else f"{value:+.1f}%"
            ax.text(x,y,label,ha="center",va="center",color="white" if abs(scale[y,x])>.75 else "#173642",
                    weight="bold",fontsize=11)
    fig.text(.02,.066,"PP、A2A、A2Av 均为每发送 GPU 3 MiB 的通信回放，非训练 JCT。色深按非线性刻度显示，超过 ±80% 饱和。",fontsize=10)
    fig.text(.02,.024,"128 卡仅含半个接线周期，跨轨可用容量比与其他规模不同。跨规模同时增加 Leaf 端口和 Spine 数量。",fontsize=10)
    fig.savefig(ROOT/"routing.png",dpi=175)
    plt.close(fig)


def intervals(pairs):
    order=["dp2","dp8","wide8","pp_equal","pp_full","ep_same","ep_cross","ep_skew","dp64","ep_cross12","ep_skew12"]
    labels=LABEL+["DP 64 MiB  ·  R=0.5","跨轨均匀 A2A 12 MiB","跨轨偏斜 A2Av 12 MiB"]
    fig,ax=plt.subplots(figsize=(11.4,7.2))
    fig.subplots_adjust(left=.235,right=.967,bottom=.16,top=.81)
    fig.text(.025,.925,"256 卡：冗余感知相对原版 DiffR 的变化",fontsize=19,weight="bold")
    fig.text(.025,.866,"短线为三次配对结果范围，圆点为均值之比算出的改善。正数更快，负数更慢。")
    vals=pairs.query("size==256")
    pos=np.arange(len(order))
    ax.axvline(0,c="#48667d",lw=1)
    ax.axhline(7.5,c="#c0cdd5",lw=1,ls="--")
    for y,w in enumerate(order):
        v=vals[vals.name==w]
        x=v.aware_vs_diffr_pct
        delta=100*(1-v.aware.mean()/v.diffr.mean())
        color=RED if delta<-.05 else (GREEN if delta>.05 else BLUE)
        ax.hlines(y,x.min(),x.max(),lw=3,color=color)
        ax.scatter(delta,y,c=color,s=70,zorder=4,edgecolors="white")
        ax.annotate(f"{delta:+.1f}%" if abs(delta)>=.05 else "0.0%",(max(x.max(),delta),y),
                    xytext=(10,0),textcoords="offset points",va="center",color=color)
    ax.set_ylim(len(order)-.4,-.6)
    ax.margins(x=.19)
    ax.set_axisbelow(True)
    ax.grid(axis="x",alpha=.25)
    ax.set_yticks(pos,labels)
    ax.tick_params(axis="y",length=0,pad=10)
    ax.spines["left"].set_visible(False)
    ax.xaxis.set_major_formatter(FuncFormatter(lambda x,_:f"{x:g}%"))
    ax.set_xlabel("完成时间缩短比例")
    fig.text(.025,.025,"虚线下为大消息补测。上方 PP、A2A、A2Av 均为每发送 GPU 3 MiB。三次重复的范围不是置信区间。",fontsize=10)
    fig.savefig(ROOT/"gating.png",dpi=175)
    plt.close(fig)


def tail(data):
    subset=data[(data.name=="dp8") & (data["mode"]!="diffr_local_remote_packet")]
    d=subset.groupby(["size","mode"]).mean(numeric_only=True).sort_index(level=[0,1],ascending=[True,False])
    fig,ax=plt.subplots(figsize=(11,6.2))
    fig.subplots_adjust(left=.10,right=.97,bottom=.19,top=.75)
    fig.text(.03,.92,"8 MiB DP：最后完成的 Ring 链条，时间花在哪里？",fontsize=18,weight="bold")
    fig.text(.03,.856,"低冗余 M2，R=0.5。每对柱左边是最短逐包，右边是冗余感知 DiffR。三个种子取均值。",fontsize=11)
    x=np.repeat(np.arange(4),2)+np.tile([-.18,.18],4)
    y=np.zeros(8)
    for v,label,c in [(d.local_us,"同 Leaf",BLUE),(d.remote_us,"跨 Leaf",GREEN),
                      (d.launch_us+d.post_us,"启动间隔及收尾","#e0b757")]:
        ax.bar(x,v.to_numpy(),width=.31,bottom=y,color=c,label=label)
        for pos,base,dur in zip(x,y,v):
            if dur>120:
                ax.text(pos,base+dur/2,f"{dur:.0f}",color="white",ha="center",va="center",fontsize=10)
        y+=v.to_numpy()
    for pos,total in zip(x,y):
        ax.text(pos,total+18,f"{total:.0f}",ha="center",weight="bold",fontsize=11)
    ax.set_ylim(0,1110)
    ax.set_ylabel("完成时间（微秒）")
    ax.set_xticks(range(4),[f"{s} 卡" for s in SIZES])
    ax.set_axisbelow(True)
    ax.grid(axis="y",alpha=.22)
    ax.legend(frameon=False,ncol=3,loc="lower left",bbox_to_anchor=(0,1.0),fontsize=11)
    fig.text(.03,.05,"从最后完成的逻辑发送沿前驱回溯 30 步。同 Leaf 和跨 Leaf 各 15 步，包含传输及发送期间的等待。",fontsize=10)
    fig.savefig(ROOT/"tail.png",dpi=160)
    plt.close(fig)


if __name__=="__main__":
    heatmap(pd.read_csv(ROOT/"summary.csv"))
    intervals(pd.read_csv(ROOT/"paired.csv"))
    tail(pd.read_csv(ROOT/"critical.csv"))
