"""Verify fixed-QP matrix replay against the forwarding records, not routing predictions."""
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from statistics import mean
import json
from dp_audit import records, node
from fabric import base, ROOT, check, MIB, write_csv, sha


def audit(path):
    d = path.parent
    row = json.loads(path.read_text())
    size, name = row["size"], row["topology"]
    meta = json.loads((d / "meta.json").read_text())
    topo = base(size) / (name + ".topo")
    pattern = row["pattern"]
    demand = base(size) / (("cross" if pattern == "pxn" else pattern) + "_" + row["placement"] + ".pairs")
    check(sha(topo) == meta["topo"] and sha(demand) == meta["workload"], "input drift")
    check(row["status"] == "verified", "not a completed run")
    # Interface 0 is loopback. The first physical device is the NV link.
    ports = defaultdict(lambda: [None])
    speed = {}
    for line in topo.read_text().splitlines()[2:]:
        a, b, bw, *_ = line.split()
        u, v = int(a), int(b)
        ports[u].append(v)
        ports[v].append(u)
        speed[u, v] = speed[v, u] = int(bw[:-4])
    seen = defaultdict(dict)
    for r in records(d / "route_choices.csv"):
        a, b, p = node(r["sip_hex"]), node(r["dip_hex"]), int(r["sport"])
        u = int(r["sw_id"])
        out = int(r["out_dev"])
        check(r["routing_mode"] == "ecmp_hash" and u not in seen[a,b,p] and out > 0 and int(r["packets"]) > 0,
              "not a fixed QP path")
        seen[a,b,p][u] = (ports[u][int(r["in_dev"])], ports[u][out])
    tx, rx, paths = defaultdict(set), defaultdict(set), defaultdict(Counter)
    hops, edges, delivered, local = Counter(), Counter(), Counter(), Counter()
    inputs = [tuple(map(int, line.split())) for line in demand.read_text().splitlines()]
    stops = []
    for r in records(d / "arrivals.csv"):
        i, nv, a, b, p, volume, t, finish = map(int, r.values())
        ori, dst, total = inputs[i]
        proxy = ori // 8 * 8 + dst % 8 if pattern == "pxn" else ori
        check((a,b) == ((ori,proxy) if nv else (proxy,dst)) and finish > t, "bad endpoints")
        switches = seen.pop((a,b,p))
        route = [a]
        while route[-1] != b:
            u = route[-1]
            prev, v = switches.pop(u)
            check(v not in route and (u == a or route[-2] == prev), "disconnected path")
            edges[u,v] += volume
            route.append(v)
        check(not switches, "extra segments")
        if nv:
            check(pattern == "pxn" and route == [ori, size+ori//8, proxy] and t == 1000, "not local NVSwitch")
            local[i] += volume
            continue
        check(3 <= len(route) <= 5 and all(u >= size+size//8 for u in route[1:-1]), "invalid scale-out hop")
        stops.append(finish)
        tx[a].add(route[1])
        rx[b].add(route[-2])
        paths[i][tuple(route)] += volume
        hops[len(route)-1] += volume
        delivered[i] += volume
    check(not seen and len(tx) == len(rx) == size and len(paths) == len(inputs) == 7*size, "coverage")
    check(all(delivered[i] == v and local[i] == (v if pattern == "pxn" else 0)
              for i, (_, _, v) in enumerate(inputs)), "payload conservation")
    check(abs(row["time_ms"] * 1e6 - (max(stops)-1000)) < 0.01, "arrival time")
    link_rows = [dict(src=a,dst=b,gbps=speed[a,b],bytes=v,time_ms=8*v/speed[a,b]/1e6)
                 for (a,b), v in sorted(edges.items())]
    write_csv(d / "directed_links.csv", link_rows)
    peak = max(rec["time_ms"] for rec in link_rows)
    check(peak <= row["time_ms"], "directed link capacity exceeded")
    mid = [v for (u,w),v in edges.items() if min(u,w) >= size+size//8]
    row.update(qps_per_send=int(row["route"][1:]), link_bound_ms=peak,
               peak_inter_MiB=max(mid,default=0)/MIB, xi_cross=1-hops[2]/sum(hops.values()),
               mean_paths=mean(map(len,paths.values())),
               effective_paths=mean(sum(p.values())**2/sum(v*v for v in p.values()) for p in paths.values()),
               hop2_MiB=hops[2]/MIB,hop3_MiB=hops[3]/MIB,hop4_MiB=hops[4]/MIB,
               tx_dual=sum(len(p)>1 for p in tx.values()),rx_dual=sum(len(p)>1 for p in rx.values()))
    return row


if __name__ == "__main__":
    files = sorted(f for f in (ROOT/"runs").glob("*/a2a/*/*/*/*/*/verified.json")
                   if json.loads(f.read_text())["status"] == "verified")
    with ProcessPoolExecutor(max_workers=6) as pool:
        rows = list(pool.map(audit,files))
    write_csv(ROOT/"a2a_routes.csv",rows)
    print("Audited",len(rows),"runs,",sum(row["remote_qps"] for row in rows),"remote QPs")
