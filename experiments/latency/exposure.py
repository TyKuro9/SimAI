"""Non-overlapping wall-time buckets on each rank, not a global causal DAG."""
import csv
from collections import Counter
from fabric import check, write_csv


def rank_exposure(file, layers):
    totals = Counter()
    pending = set()
    last = 0
    state = "other"
    with file.open() as f:
        for row in csv.DictReader(f):
            now, i = int(row["tick"]), int(row["layer"])
            event = row["event"]
            check(now >= last, "out-of-order events")
            # Count a DP tail only outside compute and explicit blocking waits.
            category = "dp_exposed" if state == "other" and pending else state
            totals[category] += now-last
            last = now
            if event == "iteration_start":
                check(not pending, "old DP callback")
                visits = Counter()
            elif event == "wait_receive":
                state = "pp_wait"
            elif event in ("action_start","action_end","iteration_end"):
                state = "other"
            elif event == "compute_start":
                state = "compute"
            elif event == "compute_end":
                phase = visits[i]
                visits[i] += 1
                check(phase < 3, "extra compute task")
                token = layers[i][3+phase*3]
                # Weight gradient communication is asynchronous. Fwd and input
                # gradient collectives block until the next task becomes ready.
                if phase == 2 or token == "NONE":
                    state = "other"
                elif token.endswith("_DP_EP") or token.endswith("_DP"):
                    state = "dp_wait"
                elif token.endswith("_EP"):
                    state = "ep_wait"
                else:
                    state = "tp_wait"
            elif event == "dp_collective_issue":
                check(i not in pending, "duplicate DP issue")
                pending.add(i)
            elif event == "dp_collective_complete":
                pending.remove(i)
    check(not pending and sum(totals.values()) == last and event=="iteration_end", "time accounting")
    fields = ("compute","pp_wait","tp_wait","ep_wait","dp_wait","dp_exposed","other")
    return dict(rank=int(row["rank"]),stage=int(row["stage"]),finish_ns=last,
                **{k+"_ns":totals[k] for k in fields})


def expose(folder, profile, jct_ns):
    layers = [line.split() for line in profile.read_text().splitlines()[2:]]
    rows = [rank_exposure(p,layers) for p in sorted(folder.glob("pp_trace_rank*.csv"))]
    write_csv(folder/"rank_waits.csv",rows)
    last = max(rows,key=lambda x:(x["finish_ns"],-x["rank"]))
    check(last["finish_ns"]==jct_ns, "different last-rank time")
    return last
