#!/usr/bin/env python3
"""Map each DP group to one attachment without changing the physical fabric."""

import argparse
import json
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

from fault_tolerance_experiments import parse_topology, write_topology


def host_attachments(topology):
    tp = topology.gpus_per_server
    world = topology.gpu_count
    ports = defaultdict(set)
    for link in topology.links:
        a, b = link.src, link.dst
        if topology.node_type(b) == "gpu":
            a, b = b, a
        if topology.node_type(a) == "gpu" and topology.node_type(b) == "switch":
            ports[a].add(b)
    groups = defaultdict(list)
    for host in range(world // tp):
        signature = tuple(tuple(sorted(ports[host * tp + lane])) for lane in range(tp))
        if not all(signature):
            raise ValueError(f"host {host} has a GPU without a fabric port")
        groups[signature].append(host)
    return list(groups.values())


def attachment_counts(mapping, group_of, pp, dp):
    def crosses(a, b):
        return group_of[mapping[a]] != group_of[mapping[b]]

    dp_cross = [sum(crosses(r * pp + s, ((r + 1) % dp) * pp + s)
                    for r in range(dp)) for s in range(pp)]
    pp_cross = [sum(crosses(r * pp + s, r * pp + s + 1)
                    for s in range(pp - 1)) for r in range(dp)]
    return {"dp_cross_ring_edges_per_stage": dp_cross,
            "pp_cross_boundaries_per_replica": pp_cross}


def prepare(topology, pp, dp):
    if min(pp, dp) < 2:
        raise ValueError("expected at least two stages and two DP replicas")
    world, tp = topology.gpu_count, topology.gpus_per_server
    hosts = pp * dp
    if world != hosts * tp or topology.nvswitch_count != hosts:
        raise ValueError("expected one complete TP group and one NVSwitch per host")
    if topology.nvswitch_ids != set(range(world, world + hosts)):
        raise ValueError("unexpected NVSwitch numbering")
    attachments = host_attachments(topology)
    if any(len(group) % dp for group in attachments):
        raise ValueError("each attachment must hold an integer number of DP groups")
    group_of = {host: group for group, members in enumerate(attachments)
                for host in members}
    physical_order = [host for members in attachments for host in members]
    mapping = [physical_order[stage * dp + replica]
               for replica in range(dp) for stage in range(pp)]
    inverse = {physical: logical for logical, physical in enumerate(mapping)}

    def relabel(node):
        if node < world:
            host, lane = divmod(node, tp)
            return inverse[host] * tp + lane
        if node in topology.nvswitch_ids:
            return world + inverse[node - world]
        return node

    links = []
    for link in topology.links:
        src, dst = relabel(link.src), relabel(link.dst)
        for gpu, switch in ((src, dst), (dst, src)):
            if gpu < world and switch in topology.nvswitch_ids and switch != world + gpu // tp:
                raise ValueError("placement split an intra-host NVLink connection")
        raw = f"{src} {dst} {link.bandwidth} {link.latency} {link.error_rate}"
        links.append(replace(link, src=src, dst=dst, raw=raw))
    stats = {"source": str(topology.path.resolve()), "tp": tp, "pp": pp, "dp": dp,
             "physical_attachment_hosts": attachments,
             "physical_attachment_by_host": [group_of[i] for i in range(hosts)],
             "default": {"logical_to_physical_host": list(range(hosts)),
                         **attachment_counts(list(range(hosts)), group_of, pp, dp)},
             "dp_local": {"logical_to_physical_host": mapping,
                          **attachment_counts(mapping, group_of, pp, dp)}}
    if any(stats["dp_local"]["dp_cross_ring_edges_per_stage"]):
        raise ValueError("a DP group still crosses attachments")
    return replace(topology, links=links), stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("topology", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--pp", type=int, required=True)
    parser.add_argument("--dp", type=int, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise ValueError(f"refusing to overwrite {args.output}")
    updated, stats = prepare(parse_topology(args.topology), args.pp, args.dp)
    write_topology(updated, set(), args.output)
    args.output.with_suffix(".json").write_text(json.dumps(stats, indent=2) + "\n")


if __name__ == "__main__":
    main()
