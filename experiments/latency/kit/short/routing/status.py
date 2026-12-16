"""Live paired status. Progress is acknowledged payload, not simulated speed."""
from datetime import datetime
from run_routes import BASE, HOME, SIZES, MODELS, POLICIES, product, reference, cell, read


def report():
    targets={(int(v["size"]),v["model"]):int(v["total_bytes"])
             for v in read(BASE/"traffic.csv") if v["step"]=="0"}
    info={}
    for name in (BASE/"packet.csv",HOME/"full/results.csv"):
        if name.exists():
            for row in read(name):
                if row.get("topology","Mix")=="Mix":
                    info[int(row["size"]),row["model"],row["route"]]=float(row["step_ms"])
    print(datetime.now().isoformat(timespec="seconds"),"  ACK % or verified step ms (delta vs ECMP)")
    columns=["E4",*POLICIES]
    print("Workload     "+"".join(f"{col:>24}" for col in columns))
    for s,m in product(SIZES,MODELS):
        baseline=info.get((s,m,"E4"))
        cells=[]
        for route in columns:
            key=s,m,route
            d=reference(s,m) if route=="E4" else cell(HOME/"full",key)
            progress=d/"progress.csv"
            if (d/"failure.log").exists():
                text="ERROR"
            elif key in info:
                text=f"{info[key]:.3f} ms"
                if baseline and route!="E4":
                    text+=f" ({100*(info[key]/baseline-1):+.2f}%)"
            elif progress.exists() and (rows:=read(progress)):
                ack=sum(int(rows[-1][field+"_ack_bytes"]) for field in ("dp","ep","pp"))
                text=f"{100*ack/targets[s,m]:.4f}%"
            else:
                text="pending"
            cells.append(text)
        print(f"{str(s)+' '+m:<13}"+"".join(f"{x:>24}" for x in cells))


if __name__=="__main__":
    report()
