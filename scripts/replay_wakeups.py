#!/usr/bin/env python3
"""Replay a room's history through the wake rules: as sent, then rewritten the way the new flags would send it.

    thebees --room R history --json -n 100000 > history.ndjson
    thebees --room R roster --json > roster.json
    python scripts/replay_wakeups.py history.ndjson roster.json [--json] [--min-cut 0.5]

The rewrite: a bare acknowledgment becomes --kind fyi; a question, verdict, done or system post keeps waking every
recipient it names; any other post with several recipients keeps the first in --to and moves the rest to --cc.
Exit 1 when the cut is under --min-cut or a verdict or question would no longer wake a recipient it names.
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "src"))

from thebees import store, wakeups  # noqa: E402

VERDICT_RE = re.compile(r"^(static |scoped static |kcheck |kcheck rerun )?(pass|changes_needed)\b|^compile-check \S+: (pass|fail)",
                        re.IGNORECASE)
ALWAYS_WAKE_KINDS = {"question", "verdict", "done", "system"}


def is_verdict(post):
    return post["kind"] in ("review", "verdict") or bool(VERDICT_RE.match(post["body"].strip()))


def rewrite(post):
    """The post as a sender using --cc and --kind fyi/verdict would have written it."""
    if store.looks_like_ack(post["body"]) and post["kind"] not in ALWAYS_WAKE_KINDS:
        return {**post, "kind": "fyi"}
    if is_verdict(post):
        return {**post, "kind": "verdict"}
    if post["kind"] in ALWAYS_WAKE_KINDS or store.is_stop(post):
        return post
    targets = [t for t in post["to"].split(",") if t]
    if len(targets) < 2 or "all" in targets:
        return post
    return {**post, "cc": ",".join(targets[1:])}


def lost(before_posts, after_posts, seats):
    """(post id, seat) pairs where a verdict or question woke a seat as sent and would not after the rewrite."""
    missing = []
    for old, new in zip(before_posts, after_posts):
        if not (is_verdict(old) or old["kind"] == "question"):
            continue
        for seat in seats:
            if store.deliverable(old, seat.agent, groups=seat.groups) and not store.wakes(new, seat.agent, seat.groups):
                missing.append([old["id"], seat.agent])
    return missing


def summarize(counts):
    return {"deliveries": counts.deliveries, "wakes": counts.wakes, "held": counts.held,
            "never_handed": counts.never_handed, "max_hold_min": round(counts.max_hold_ms / 60000, 1)}


def report(posts, roster):
    seats = wakeups.seats_from_roster(roster)
    rewritten = [rewrite(p) for p in posts]
    before = wakeups.count_room(posts, seats)
    after = wakeups.count_room(rewritten, seats)
    turns = {m["agent"]: int(m.get("turns") or 0) for m in roster}
    total_before = sum(c.wakes for c in before.values())
    total_after = sum(c.wakes for c in after.values())
    return {
        "posts": len(posts),
        "acks_as_fyi": sum(p["kind"] == "fyi" for p in rewritten),
        "with_cc": sum(bool(p.get("cc")) for p in rewritten),
        "wakes_before": total_before,
        "wakes_after": total_after,
        "cut": round(1 - total_after / total_before, 3) if total_before else 0.0,
        "lost_verdicts_or_questions": lost(posts, rewritten, seats),
        "seats": {
            s.agent: {"turns": turns.get(s.agent, 0), "before": summarize(before[s.agent]),
                      "after": summarize(after[s.agent])}
            for s in seats
        },
    }


def print_table(result):
    print(f"{'seat':<18}{'turns':>7}{'deliv':>7}{'wakes':>7}{'after':>7}{'held':>6}{'never':>7}{'max hold':>10}")
    for agent, row in sorted(result["seats"].items(), key=lambda kv: -kv[1]["before"]["wakes"]):
        b, a = row["before"], row["after"]
        print(f"{agent:<18}{row['turns']:>7}{b['deliveries']:>7}{b['wakes']:>7}{a['wakes']:>7}{a['held']:>6}"
              f"{a['never_handed']:>7}{a['max_hold_min']:>9}m")
    print(f"\nposts {result['posts']}  acks->fyi {result['acks_as_fyi']}  posts with cc {result['with_cc']}")
    print(f"wakes {result['wakes_before']} -> {result['wakes_after']}  cut {result['cut']:.1%}")
    print(f"verdicts or questions that would no longer wake a named seat: {len(result['lost_verdicts_or_questions'])}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("history", help="NDJSON from thebees history --json")
    parser.add_argument("roster", help="JSON from thebees roster --json")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--min-cut", type=float, default=0.5)
    args = parser.parse_args(argv)
    with open(args.history, encoding="utf-8") as f:
        posts = [json.loads(line) for line in f if line.strip()]
    with open(args.roster, encoding="utf-8") as f:
        roster = json.load(f)
    result = report(posts, roster)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print_table(result)
    ok = result["cut"] >= args.min_cut and not result["lost_verdicts_or_questions"]
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
