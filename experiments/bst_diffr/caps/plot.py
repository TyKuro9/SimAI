"""Plot the measured completion-time range and actual route mix."""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager
from matplotlib.ticker import MaxNLocator
import pandas as pd
from sweep import OUT,CAPS,FINE

fonts={f.name for f in font_manager.fontManager.ttflist}
font=next(f for f in ("Noto Sans CJK SC","Noto Sans CJK JP","Droid Sans Fallback") if f in fonts)
ink="#163048"
plt.rcParams.update({"font.family":font,"font.size":12,"text.color":ink,"axes.labelcolor":ink,
                     "xtick.color":ink,"ytick.color":ink,"axes.edgecolor":"#CCD7DD",
                     "axes.spines.right":False,"axes.spines.top":False,"axes.unicode_minus":False})


def plot(data):
    fig,axes=plt.subplots(1,2,figsize=(14 if FINE else 12,5.65),sharey=not FINE)
    fig.subplots_adjust(top=.70 if FINE else .725,bottom=.235,left=.086,right=.975,wspace=.18 if FINE else .10)
    title="DiffR 绕路上限细扫：35% 至 65%" if FINE else "限制 DiffR 中转比例后，DP 完成时间如何变化？"
    fig.text(.035,.916,title,fontsize=19,weight="bold")
    fig.text(.035,.844,"Mix BIBD M2   /   DP16 Ring AllReduce   /   每卡 8 MiB   /   每次逻辑发送 4 个 QP   /   保留远端反馈",fontsize=11)
    lo,hi=data.min_ms.min(),data.max_ms.max()
    for ax,s in zip(axes,(256,1024)):
        part=data[data["size"]==s].set_index("detour_cap_pct").loc[list(CAPS)]
        ax.set_title(f"{s} GPU",loc="left",weight="bold",fontsize=14,pad=10)
        if FINE:
            ax.set_title(f"参考：0%  {part.loc[0,'ms']:.4f} ms     不限  {part.loc[100,'ms']:.4f} ms",
                         loc="right",color="#486276",fontsize=10,pad=11)
            part=part.loc[35:65]
            lo,hi=part.min_ms.min(),part.max_ms.max()
            ax.plot(range(len(part)),part.ms,color="#a5bdca",lw=1.4,zorder=1)
        ax.set_axisbelow(True)
        ax.grid(axis="y",color="#dee5e8",lw=.8)
        ax.set_xticks(range(len(part)),[f"{c}%" if c!=100 else "不限" for c in part.index])
        ax.set_xlim(-.5,len(part)-.5)
        ax.set_ylim(lo-.12*(hi-lo),hi+.2*(hi-lo))
        ax.yaxis.set_major_locator(MaxNLocator(nbins=6))
        ax.tick_params(length=0,pad=7)
        if not FINE:
            ax.axhline(part.ms.iloc[0],color="#859ca9",ls="--",lw=1)
        for i,(_,r) in enumerate(part.iterrows()):
            color="#007665" if r.ms==part.ms.min() else "#315f8a"
            ax.vlines(i,r.min_ms,r.max_ms,lw=2,color=color)
            ax.hlines([r.min_ms,r.max_ms],i-.07,i+.07,color=color,lw=1.2)
            ax.scatter(i,r.ms,s=86,facecolor=color,zorder=3,edgecolor="white",lw=1)
            ax.annotate(f"{r.ms:.3f}",(i,r.max_ms),xytext=(0,9),textcoords="offset points",
                        color=color,ha="center",fontsize=11,weight="bold")
            value=f"{r.actual_pct:.3f}%" if FINE else f"{r.actual_pct:.1f}%"
            ax.text(i,-.21,value,transform=ax.get_xaxis_transform(),
                    color="#486276",fontsize=9 if FINE else 10,ha="center")
    axes[0].set_ylabel("全体 DP 完成时间（ms）",labelpad=10)
    fig.text(.074,.192,"上限",ha="right",fontsize=10)
    fig.text(.074,.132,"实际",ha="right",fontsize=10)
    note="圆点为三次均值，竖线为最小至最大值，绿色为图中均值最低的一档。实际比例只统计跨 Leaf 的有效载荷。"
    fig.text(.035,.034,note+("两图纵轴刻度不同。" if FINE else ""),fontsize=10)
    fig.savefig(OUT/"caps.png",dpi=155)
    plt.close(fig)


if __name__=="__main__":
    plot(pd.read_csv(OUT/"summary.csv"))
