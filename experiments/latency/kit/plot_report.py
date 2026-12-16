"""Plots for the fixed-routing kit; time estimates never enter measured.csv."""
from protocol import HERE, SRC, read, check
from plot import panel, done, blue, hot, green, ink, light, plt, np, pd

ORDER=["Mix","ROFT","RO","HPN","ZCube"]
def packet():
    df=pd.read_csv(HERE/"details.csv")
    plan=pd.read_csv(SRC/"runs.csv")
    frame=df.merge(plan[["run_id","gpu","topology","workload","route","seed"]],on="run_id",validate="1:1")
    check(len(df)==len(frame),"not on the run list")
    fig,axes=panel("256 卡   |   4 个 QP 对 DP 和 PP 的影响不同",
        "SimAI / ns-3。蓝色为 E1，绿色为 E4。DP 看全部 16 个 Ring 完成时间，PP 看 1F1B 总时长减去 69 ms 的零通信参考。")
    x=np.arange(len(ORDER))
    for i,ax in enumerate(axes):
        col,w=("PP_wait_ms","PP8") if i else ("CCT_ms","DP64")
        part=frame[frame.workload==w]
        for r,color,offset in [("E1",blue,-.18),("E4",green,.18)]:
            table=part[part.route==r].pivot(index="topology",columns="seed",values=col).loc[ORDER]
            check(table.shape==(5,1 if i else 5) and not table.isna().any().any(),"missing simulations")
            if i:
                rect=ax.bar(x+offset,table[17],.326,color=color)
                ax.bar_label(rect,fmt="%.2f",color=color,padding=4,fontsize=9)
            else:
                for j,t in enumerate(table.values):
                    xx=j+offset
                    ax.scatter(xx+np.linspace(-.092,.092,5),t,color=color,s=21,alpha=.65)
                    ax.hlines(np.median(t),xx-.13,xx+.13,color=color,lw=2.3)
                    ax.text(xx,t.max()+.95,f"{np.median(t):.2f}",ha="center",fontsize=9,color=color)
        ax.set_xticks(x,ORDER)
        ax.set_xlim(-.55,4.55)
        ax.set_ylim(0,24 if i else 30)
        ax.set_title(["DP64，P0   |   完成时间（ms）","PP8，P1   |   网络增加的时间（ms）"][i],loc="left",pad=11,fontsize=13)
    done(fig,"左：每个点代表一个配对种子，横线和数字为中位数。右：仅种子 17，不是估算的训练总时间。",HERE/"communication.png")

def training():
    data=pd.read_csv(HERE/"scaled_table.csv")
    fig,axes=panel("缩小通信量后，不同拓扑的预计总时间有多接近？",
        "容量模型，非包级训练结果。同一规模、模型和路由下，按各拓扑的五种子中位时间计算差距。橙色为原字节数的 1/16，蓝色为 1/1024。")
    for ax,route in zip(axes,("E1","E4")):
        part=data.loc[data.route==route].pivot(index=["size","model"],columns="factor",values="spread_percent")
        check(part.shape==(4,2) and not part.isna().any().any(),"training panel")
        x=np.arange(4)
        for factor,offset,col in [(16,-.185,hot),(1024,.185,blue)]:
            bars=ax.bar(x+offset,part[factor],.336,color=col)
            ax.bar_label(bars,fmt="%.3f",color=col,padding=3,fontsize=9)
        ax.set_title(route+"   |   最慢相对最快的差距（%）",loc="left",pad=11,fontsize=13)
        ax.set_xticks(x,[f"{s} 卡\n{k}" for s,k in part.index])
        ax.set_ylim(0,.36)
    done(fig,"同一档只缩小通信量，计算模板不变。256 卡含 5 种拓扑，576 卡另含 MixFull。每次先预热 2 步，再累计 5 步。",HERE/"training_spread.png")

def scale():
    df=pd.read_csv(HERE/"scale_checks.csv")
    fig,axes=panel("256 卡   |   缩量后，包级仿真还保留原有差距吗？",
        "SimAI / ns-3，E4。DP 取五种子中位数，PP 仅种子 17。相同种子下逐个 QP 核对转发端口。两图纵轴为对数刻度。")
    for ax,work in zip(axes,("DP64","PP8")):
        for n,color,mark in zip(ORDER,[green,blue,"#BE5B33","#8351A2","#9A7332"],["o","s","^","D","v"]):
            part=df[(df.workload==work)&(df.topology==n)]
            check(len(part)==(10 if work=="DP64" else 2),"missing cases")
            rows=part.groupby("divisor")[["full_ms","reduced_ms"]].median()
            check(len(rows)==2 and rows.full_ms.nunique()==1,"scale coverage")
            times=np.array([rows.iloc[0].full_ms,rows.loc[16].reduced_ms,rows.loc[1024].reduced_ms])
            if work=="PP8":times-=69
            check((times>0).all(),"nonpositive time")
            ax.plot(np.arange(3),times,label=n,color=color,marker=mark,ms=6,lw=1.6,alpha=.86)
        ax.set_yscale("log")
        ax.set_xticks([0,1,2],["64 MiB","4 MiB","64 KiB"] if work=="DP64" else ["8 MiB","512 KiB","8 KiB"])
        ax.set_xlim(-.22,2.22)
        ax.set_ylim(.08,32)
        ax.set_yticks([.1,.3,1,3,10,30],["0.1","0.3","1","3","10","30"])
        ax.minorticks_off()
        ax.set_title("DP 整体完成时间（ms）" if work=="DP64" else "PP 总时长减去零通信参考（ms）",loc="left",pad=11,fontsize=13)
    fig.legend(*axes[0].get_legend_handles_labels(),loc="lower center",ncol=5,frameon=False,bbox_to_anchor=(.5,.014))
    done(fig,"",HERE/"scale_checks.png")

if __name__=="__main__":
    packet()
    training()
    if (HERE/"scale_checks.csv").exists():scale()
