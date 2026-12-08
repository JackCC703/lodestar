#!/usr/bin/env python3
"""Compare the finality update served by two Lodestar nodes on the same canonical chain.

A row is accepted only when all of the following hold:
  - both nodes report the same head slot and root before the REST reads
  - both nodes still report that head slot and root after the reads
  - two reads of the finality update, at least one second apart, agree on the
    attested header and the signature slot
  - the sync aggregate has at least one participant
Four consecutive canonical heads are reported, then the script exits.
"""
import argparse
import json
import ssl
import sys
import time
import traceback
import urllib.request

OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=ssl.create_default_context()),
)


def request(url, timeout=5):
    with OPENER.open(url, timeout=timeout) as res:
        return json.loads(res.read())


def head(node):
    data = request(f"{node}/eth/v1/beacon/headers/head")["data"]
    if "root" not in data:
        raise RuntimeError(f"head response without root: {json.dumps(data)[:300]}")
    return int(data["header"]["message"]["slot"]), data["root"]


def finality_update(node):
    return request(f"{node}/eth/v1/beacon/light_client/finality_update")["data"]


def signature(update):
    beacon = update["attested_header"]["beacon"]
    return int(beacon["slot"]), int(update["signature_slot"]), beacon["parent_root"]


def aggregate_bits(update):
    bits = update["sync_aggregate"]["sync_committee_bits"]
    return int(bits, 16) if isinstance(bits, str) else sum(int(b, 16) for b in bits)


def finalized_checkpoint(node):
    data = request(f"{node}/eth/v1/beacon/states/head/finality_checkpoints")["data"]
    return int(data["finalized"]["epoch"]), data["finalized"]["root"]


def sample(nodes, interval, min_finalized_epoch):
    """Return one accepted observation, or a reason string."""
    checkpoints = {name: finalized_checkpoint(url) for name, url in nodes.items()}
    if len(set(checkpoints.values())) != 1:
        return None, f"finalized checkpoints differ: {checkpoints}"
    finalized_epoch, _ = next(iter(checkpoints.values()))
    if finalized_epoch < min_finalized_epoch:
        return None, f"finalized epoch {finalized_epoch} is below {min_finalized_epoch}"

    before = {name: head(url) for name, url in nodes.items()}
    if len(set(before.values())) != 1:
        return None, f"heads differ: {before}"

    updates = {}
    for name, url in nodes.items():
        try:
            updates[name] = finality_update(url)
        except Exception as e:  # nodes may briefly 500 before the first finality
            return None, f"{name}: finality update failed: {e}"

    after = {name: head(url) for name, url in nodes.items()}
    if before != after:
        return None, f"head moved during reads: {before} -> {after}"

    time.sleep(max(1.0, interval))
    second = {name: finality_update(nodes[name]) for name in nodes}
    finalized_slots = {}
    for name in nodes:
        if signature(updates[name]) != signature(second[name]):
            return None, f"{name}: update changed between reads"
        if aggregate_bits(updates[name]) == 0:
            return None, f"{name}: empty sync aggregate"
        finalized_slots[name] = int(updates[name]["finalized_header"]["beacon"]["slot"])
    if len(set(finalized_slots.values())) != 1 or next(iter(finalized_slots.values())) == 0:
        return None, f"finality update finalized headers differ or are empty: {finalized_slots}"

    slot, root = next(iter(before.values()))
    return {
        "head_slot": slot,
        "head_root": root,
        "nodes": {
            name: {
                "attested_slot": signature(updates[name])[0],
                "signature_slot": signature(updates[name])[1],
                "finalized_header_slot": int(updates[name]["finalized_header"]["beacon"]["slot"]),
            }
            for name in nodes
        },
    }, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", required=True)
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--rows", type=int, default=4)
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--duration", type=float, default=1800.0)
    ap.add_argument("--min-finalized-epoch", type=int, default=2)
    ap.add_argument("--out", default="results.jsonl")
    args = ap.parse_args()

    nodes = {"baseline": args.baseline.rstrip("/"), "candidate": args.candidate.rstrip("/")}
    rows = []
    deadline = time.time() + args.duration
    seen = set()

    with open(args.out, "w") as f:
        while time.time() < deadline and len(rows) < args.rows:
            try:
                row, reason = sample(nodes, args.interval, args.min_finalized_epoch)
            except Exception as e:
                print(f"skip: {e!r}", flush=True)
                key = type(e).__name__
                if key not in seen:
                    seen.add(key)
                    traceback.print_exc()
                time.sleep(args.interval)
                continue
            if row is None:
                print(f"skip: {reason}", flush=True)
                time.sleep(args.interval)
                continue
            if rows and row["head_slot"] <= rows[-1]["head_slot"]:
                time.sleep(args.interval)
                continue
            rows.append(row)
            f.write(json.dumps(row) + "\n")
            f.flush()
            print(f"accepted head {row['head_slot']} {row['head_root']}", flush=True)

    if len(rows) < args.rows:
        print(f"only {len(rows)} accepted rows", flush=True)
        sys.exit(1)

    print("")
    print("| Canonical head slot | Baseline finality update, attested / signature | Candidate finality update, attested / signature |")
    print("|---:|---:|---:|")
    for row in rows:
        b = row["nodes"]["baseline"]
        c = row["nodes"]["candidate"]
        print(
            f"| {row['head_slot']} "
            f"| {b['attested_slot']} / {b['signature_slot']} "
            f"| {c['attested_slot']} / {c['signature_slot']} |"
        )
    first = rows[0]["nodes"]["baseline"]
    print("")
    print(f"finalized header at the first row: slot {first['finalized_header_slot']}")


if __name__ == "__main__":
    main()
