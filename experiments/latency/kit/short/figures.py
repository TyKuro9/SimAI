from design import *
from plot import panel,done,blue,green,ink,pd

def panels():
    data=pd.read_csv(BASE/"summary.csv")
    e4=data[data.route=="E4"]
    fig,axes=panel("原始消息量，短日程   |   4-QP 每步时间估算",
        "每个 stage 保留一层，GA = 8。蓝色为 Dense，绿色为 MoE。柱顶为五种子的中位数，竖线为最小至最大值。")
    for s,ax in zip(SIZES,axes):
        names=["Mix"]+(["MixFull"] if s==576 else [])+["ROFT","RO","HPN","ZCube"]
        x=np.arange(len(names))
        for model,color,delta in zip(MODELS,(blue,green),(-.19,.19)):
            v=e4[(e4.model==model)&(e4["size"]==s)].set_index("topology").loc[names]
            t=v.estimated_step_ms
            ax.bar(x+delta,t,width=.35,color=color)
            ax.errorbar(x+delta,t,yerr=[t-v.min_ms,v.max_ms-t],color=ink,fmt="none",elinewidth=1,capsize=2)
            for u,y,top in zip(x+delta,t,v.max_ms):
                ax.text(u,top+10,f"{y:.0f}",ha="center",color=color,fontsize=9.5)
        ax.set_title(f"{s} GPU    |    ms / 步，越低越好",loc="left",pad=13,fontsize=13)
        ax.set_xticks(x,names)
        ax.set_ylim(0,780)
    done(fig,"容量模型，非 ns-3 实测。固定每卡 400G，P0 放置，2 步预热后计 5 步。不同模型和规模的训练参数不同，仅在同一组内比较。",BASE/"comparison.png")

if __name__=="__main__":panels()
