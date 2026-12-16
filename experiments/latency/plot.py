"""Render only audited comparisons. Never assign zero duration to infeasible cells."""
import matplotlib
matplotlib.use("Agg")
from matplotlib import pyplot as plt, font_manager
import numpy as np
import pandas as pd
from fabric import ROOT, SEEDS, NAMES, check

names = {f.name for f in font_manager.fontManager.ttflist}
font = next(x for x in ("Noto Sans CJK SC","Noto Sans CJK JP","Droid Sans Fallback") if x in names)
ink, blue, hot, green, light = "#142E42", "#2265A4", "#BF532E", "#007767", "#D6E1E6"
plt.rcParams.update({"font.family":font,"font.size":11,"text.color":ink,"axes.labelcolor":ink,
    "xtick.color":ink,"ytick.color":ink,"axes.spines.top":False,"axes.spines.right":False,
    "axes.spines.left":False,"axes.edgecolor":light,"axes.unicode_minus":False})

def read(name):
    return pd.read_csv(ROOT/name)

def panel(title,subtitle):
    fig, ax = plt.subplots(1,2,figsize=(13.4,5.6))
    fig.subplots_adjust(top=.716,bottom=.18,left=.066,right=.975,wspace=.21)
    fig.text(.037,.905,title,fontsize=19,weight="bold")
    fig.text(.037,.836,subtitle,fontsize=11,color="#465F71")
    for a in ax:
        a.tick_params(length=0,pad=6)
        a.set_axisbelow(True)
        a.grid(axis="y",color=light,linewidth=.8)
    return fig,ax

def done(fig,foot,path):
    fig.text(.037,.043,foot,fontsize=10,color="#465F71")
    fig.savefig(ROOT/path,dpi=154)
    plt.close(fig)

def dp_plot():
    fig,axes = panel("64 MiB Ring AllReduce   |   完成全部 16 个 DP 组需要多久？",
        "PP-first 放置，种子 1804011。蓝色为单 QP，绿色为 4 QP 独立哈希。横虚线是按 400 Gbps 计算的单卡带宽下界。")
    for ax,size in zip(axes,(256,576)):
        frame = read(f"dp64_{size}_{SEEDS[0]}.csv")
        order = ["Mix"] + (["MixFull"] if size==576 else []) + list(NAMES[1:])
        tab = frame.pivot(index="topology",columns="route",values="dp_ms").loc[order]
        x = np.arange(len(tab))
        for delta,policy,col in ((-.188,"E1",blue),(.188,"E4",green)):
            rect = ax.bar(x+delta,tab[policy],width=.35,color=col)
            ax.bar_label(rect,fmt="%.2f",fontsize=9,padding=3,color=col)
        ax.set_xticks(x,tab.index)
        ax.set_title(f"{size} 卡，DP = {size//16}   |   完成时间（ms）",loc="left",fontsize=13,pad=12)
        ax.axhline(frame.nic_bound_ms.iloc[0],color=hot,ls="--",lw=1.2)
        ax.set_ylim(0,20)
    done(fig,"两图纵轴相同。MixFull 为 576 卡重建的全覆盖对照。ZCube 为原生最短路径，未强制 3 跳。此图不是五个种子的平均值。","dp.png")

def a2a_plot():
    fig,axes = panel("8 卡一组的跨轨 All-to-All   |   直接传输与源端中转",
        "PP-first 放置，种子 1804011，4 QP 独立哈希。每卡向 7 个对端各发 8 MiB，PXN 的计时包括通过 NVSwitch 的第一段。")
    data = read("a2a_routes.csv")
    for ax,size in zip(axes,(256,576)):
        order = list(NAMES) if size==256 else ["Mix","MixFull","ROFT"]
        mask = (data["size"]==size)&(data.seed==SEEDS[0])&(data.route=="E4")
        tab = data.loc[mask].pivot(index="topology",columns="pattern",values="time_ms").loc[order]
        x = np.arange(len(tab))
        for delta,pat,col in ((-.185,"cross",blue),(.185,"pxn",hot)):
            good = tab[pat].notna()
            bars = ax.bar(x[good]+delta,tab.loc[good,pat],width=.34,color=col)
            ax.bar_label(bars,fmt="%.2f",color=col,fontsize=10,padding=4)
            for i in x[~good]:
                check(order[i]=="RO" and pat=="cross","missing A2A result")
                ax.text(i+delta,.15,"不可达",ha="center",color=ink,fontsize=9,rotation=90)
        ax.set_xticks(x,tab.index)
        ax.set_title(f"{size} 卡   |   最后一个逻辑发送的完成时间（ms）",loc="left",fontsize=13,pad=12)
        ax.set_ylim(0,1.2*max(3.3,data.loc[(data.route=="E4")&data.pattern.isin(["cross","pxn"]),"time_ms"].max()))
    done(fig,"蓝色：跨轨直传。橙色：强制源端 PXN。RO 的直传不可达，未按零耗时计入。576 卡只展示已运行的三种拓扑。","a2a.png")

def sensitivity_plot():
    fig,axes = panel("256 卡 Mix BIBD   |   增加 QP 和改变放置的影响",
        "每个点为 5 个配对种子的均值，竖线为最小值到最大值。左右图使用不同的通信任务，只在同一张子图内比较时间。")
    q = read("qp_summary.csv")
    dp = read("sensitivity_summary.csv").set_index(["placement","route"])
    z = dp.loc[[("PP-first",r) for r in ("E1","E4","A4","D4")]+[("DP-first","E4"),("random","E4")]]
    check(q.n.eq(5).all() and len(q)==6 and z.n.eq(5).all(), "incomplete paired runs")
    for ax,d,col,labels,title in [(axes[0],z,"cct_ms",["E1","E4","A4","D4","DP 优先\nE4","随机\nE4"],"16 MiB DP   |   全体完成时间（ms）"),
                             (axes[1],q,"mean_ms",q.qps_per_send,"跨轨 A2A   |   全体完成时间（ms）")]:
        x=np.arange(len(d))
        for i,(_,r) in enumerate(d.iterrows()):
            color=green if ax is axes[0] and i>=4 else blue
            ax.errorbar(i,r[col],yerr=[[max(0,r[col]-r.min_ms)],[max(0,r.max_ms-r[col])]],fmt="o",color=color,ms=7,capsize=5)
            ax.annotate(f"{r[col]:.3f}",(i,r.max_ms),xytext=(0,9),textcoords="offset points",ha="center",color=color)
        ax.set_xticks(x,labels)
        ax.set_xlim(-.52,len(d)-.48)
        ax.set_ylim(0,d.max_ms.max()*1.21)
        ax.set_title(title,loc="left",pad=12,fontsize=13)
    axes[0].axvline(3.5,color=light,ls=":")
    axes[0].axhline(z.nic_bound_ms.iloc[0],color=hot,ls="--",lw=1.1)
    axes[1].plot(np.arange(len(q)),q.mean_ms,color=blue,zorder=0,lw=1.2)
    axes[1].set_xlabel("每对 GPU 的 QP 数（每对合计 8 MiB）",labelpad=7)
    done(fig,"左图前四项固定 PP-first，后两项只改放置，虚线为单卡带宽下界。右图固定 PP-first 和 ECMP，仅改变分片数。","sensitivity.png")

if __name__=="__main__":
    dp_plot()
    sensitivity_plot()
    a2a_plot()
