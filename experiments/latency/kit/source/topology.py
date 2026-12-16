#!/usr/bin/env python3
"""Build and audit the static, scale-out-only candidates for the latency study.

Python >=3.10, standard library. Running this file recreates its CSVs in the
adjacent topologies/ directory. Each row describes one undirected, full-duplex
link, with Gbps per direction. G(8*sn+t) names lane t of supernode sn. Add
the same intra-server fabric in the simulator for every graph.

L/S denote Leaf/Spine. In a ZCube graph they are replaced by A/B, and both
A and B use the GPU-facing switch budget PL. For ZCube only, n and F in the
summary count servers per A and number of As. GL counts all GPU-facing links,
LS counts interswitch links, including A-B. Usage is wired bandwidth divided
by installed nominal switch capacity, not measured traffic or busy time.
"""
from __future__ import annotations

import csv
from collections import Counter, defaultdict
from itertools import combinations, product
from math import isqrt
from pathlib import Path

OUT = Path(__file__).resolve().parent / "topologies"
PL = {256: 16, 576: 32, 1024: 32, 4096: 64}
M = 8
GPU_GBPS = 400
Row = tuple[str, str, int]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def local_group_size(g: int, name: str) -> int:
    if name == "ZCube":
        return isqrt(g) // M
    if name == "HPN":
        return 24 if g == 576 else PL[g]
    if g == 576:
        return 8 if name in ("Mix", "MixFull") else 12
    return PL[g] // 2


def rail_groups(block: int, k_r: int) -> list[list[int]]:
    """One full parallel class per Module block, without global reweighting."""
    mask = 1 + block % 7
    if k_r == 2:
        groups = [[i, i ^ mask] for i in range(M) if i < (i ^ mask)]
    elif k_r == 4:
        groups = [[i for i in range(M) if (i & mask).bit_count() % 2 == side]
                  for side in (0, 1)]
    else:
        raise ValueError("Unknown rail block size")
    require(sorted(i for group in groups for i in group) == list(range(M))
            and all(len(group) == k_r for group in groups), "Invalid rail partition")
    return groups


def build(g: int, name: str) -> tuple[list[Row], list[Row]]:
    n = local_group_size(g, name)
    F = g // (M * n)
    require(g == F * M * n, "Uneven attachment")
    gl: list[Row] = []
    ls: list[Row] = []
    if name == "ZCube":
        # A covers one row of s GPUs (s/8 complete servers).
        # B covers one local GPU position across all rows.
        s = isqrt(g)
        require(s*s == g and s % M == 0, "Invalid ZCube shape")
        for i in range(g):
            a, b = divmod(i, s)
            gl.extend([(f"G{i}", f"A{a}", 200), (f"G{i}", f"B{b}", 200)])
        ls = [(f"A{a}", f"B{b}", 200) for a, b in product(range(s), repeat=2)]
        return gl, ls

    planes = 2 if name == "HPN" else 1
    rate = GPU_GBPS // planes
    # HPN uses separate leaves on each rail in each plane.
    for i in range(g):
        a, t = i // (n * M), i % M
        for p in range(planes):
            gl.append((f"G{i}", f"L{planes * (M * a + t) + p}", rate))
    if name in ("ROFT", "RO", "HPN"):
        # ROFT has one fabric, RO has one per rail, HPN has two by parity.
        for leaf in range(planes * M * F):
            fabric = {"ROFT": 0, "RO": leaf % M, "HPN": leaf % 2}[name]
            for j in range(n):
                ls.append((f"L{leaf}", f"S{fabric*n+j}", rate))
    elif name in ("Mix", "MixFull"):
        strict = g == 576 and name == "Mix"
        require(name != "MixFull" or g == 576, "MixFull is a 576-only control")
        k_r = 4 if g == 576 else 2
        # mu=x=h=1. At 576 the complements form 2-(9,8,7). Else each
        # repeated full Module block has an independently numbered fabric.
        for j in range(F if strict else n):
            attachments = [a for a in range(F) if not (strict and a == j)]
            for z, group in enumerate(rail_groups(j, k_r)):
                switch = j * (M // k_r) + z
                for a, t in product(attachments, group):
                    ls.append((f"L{M*a+t}", f"S{switch}", 400))
    else:
        raise ValueError(name)
    return gl, ls


def audit(g: int, name: str, gl: list[Row], ls: list[Row]) -> dict:
    n = local_group_size(g, name)
    F = g // (M * n)
    zcube = name == "ZCube"
    p_l, p_s = PL[g], 2 * PL[g]
    cap_l, cap_s = p_l * 400, (p_l if zcube else p_s) * 400
    rate = 200 if name in ("HPN", "ZCube") else 400
    left, right = ("A", "B") if zcube else ("L", "S")
    seen = set()
    down, up = Counter(), Counter()
    gl_neigh, ls_neigh = defaultdict(set), defaultdict(set)
    for u, v, r in gl + ls:
        require(u != v and r == rate, "Bad endpoint or speed")
        pair = frozenset((u, v))
        require(pair not in seen, "Repeated link")
        seen.add(pair)
    for u, v, r in gl:
        require(u.startswith("G") and (v.startswith(left) or
                (zcube and v.startswith(right))), "Bad GL role")
        down[v] += r
        gl_neigh[u].add(v)
    for u, v, r in ls:
        require(u.startswith(left) and v.startswith(right), "Bad LS role")
        ls_neigh[u].add(v)
        up[u] += r
        up[v] += r
    require(set(gl_neigh) == {f"G{i}" for i in range(g)}, "Missing GPU")
    require(all(len(d) * rate == GPU_GBPS for d in gl_neigh.values()), "Bad NIC rate")
    switches = set(down) | set(up)
    L = {v for v in switches if v.startswith(left)}
    S = switches - L
    for family, prefix in [(L, left), (S, right)]:
        require(family == {f"{prefix}{i}" for i in range(len(family))},
                "Nonconsecutive switch numbering")
    for node in switches:
        if node in L or zcube:
            require(up[node] == down[node] > 0, "Not a 1:1 switch")
        else:
            require(down[node] == 0, "GPU linked to a Spine")
        budget = cap_l if node in L else cap_s
        require(up[node] + down[node] <= budget, "Switch capacity exceeded")

    # Check every GPU maps to the advertised switch(es). For Leaf-Spine,
    # all GPUs in one (attachment, rail) have exactly the same neighbors.
    # Hence enumerating the class pairs exhausts all interattachment pairs.
    for i in range(g):
        a, t = i // (n * M), i % M
        if zcube:
            expected = {f"A{a}", f"B{i % (n*M)}"}
        elif name == "HPN":
            expected = {f"L{2*(M*a+t)+p}" for p in (0, 1)}
        else:
            expected = {f"L{M*a+t}"}
        require(gl_neigh[f"G{i}"] == expected, "Wrong GPU position")

    sr_min = sr_max = xr_min = xr_max = ""
    if zcube:
        # Any GPU can reach any other via its A and the remote GPU's B.
        require(len(L) == len(S) == isqrt(g) and
                all(ls_neigh[a] == S for a in L), "Missing A-B route")
    else:
        neighbors = {(a, i): set().union(*(ls_neigh[v] for v in
                     gl_neigh[f"G{a*n*M+i}"])) for a, i in product(range(F), range(M))}
        same, cross = [], []
        for a, b in combinations(range(F), 2):
            for i, j in product(range(M), repeat=2):
                count = len(neighbors[a, i] & neighbors[b, j])
                (same if i == j else cross).append(count)
        sr_min, sr_max = min(same), max(same)
        xr_min, xr_max = min(cross), max(cross)
        expected = 7 if (g, name) == (576, "Mix") else n * (2 if name == "HPN" else 1)
        require(sr_min == sr_max == expected and sr_min > 0, "Wrong same-rail reachability")
        if name == "RO":
            require(xr_max == 0, "RO unexpectedly crosses rails")
        else:
            require(xr_min > 0, "Missing interattachment cross-rail route")
        if name == "HPN":
            require(all(int(u[1:]) % 2 == int(v[1:]) // n for u, v, _ in ls),
                    "HPN plane crossing")
    # Usage and idle capacity count each attached port at its own switch.
    used_l = sum(up[k]+down[k] for k in L)
    used_s = sum(up[k]+down[k] for k in S)
    return dict(gpu=g, topology=name, n=n, F=F, leaf_A=len(L), spine_B=len(S),
                GL=len(gl), LS=len(ls),
                leaf_usage=used_l / (len(L)*cap_l), spine_usage=used_s / (len(S)*cap_s),
                link_Gbps=rate, leaf_A_cap_Gbps=cap_l, spine_B_cap_Gbps=cap_s,
                leaf_A_idle_Gbps=len(L)*cap_l-used_l, spine_B_idle_Gbps=len(S)*cap_s-used_s,
                same_rail_common_spine_min=sr_min, same_rail_common_spine_max=sr_max,
                cross_rail_common_spine_min=xr_min, cross_rail_common_spine_max=xr_max)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    results = []
    for g in PL:
        names = ["Mix", "ROFT", "HPN", "RO", "ZCube"]
        if g == 576:
            names.append("MixFull")
        for name in names:
            gl, ls = build(g, name)
            results.append(audit(g, name, gl, ls))
            with (OUT / f"{g}_{name}.csv").open("w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["src", "dst", "Gbps"])
                writer.writerows(gl)
                writer.writerows(ls)
    with (OUT / "summary.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(results[0]))
        writer.writeheader()
        writer.writerows(results)
    print(f"Verified and wrote {len(results)} networks to {OUT}")


if __name__ == "__main__":
    main()
