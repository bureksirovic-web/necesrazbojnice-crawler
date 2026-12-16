"""cr#633 (ENRICH-WEB 6a): ``enrich`` CLI.

Usage:
  python -m scripts.enrich list [--register PATH]
  python -m scripts.enrich purge --source X --root DIR [--root DIR ...]
      [--tombstones PATH]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from scripts.enrich.gate import Gate
from scripts.enrich.health import morning_check, ramp_eligible
from scripts.enrich.limits import NightLedger
from scripts.enrich.purge import load_tombstones, purge_source
from scripts.enrich.registry import DEFAULT_REGISTER, registry
from scripts.enrich.schema import RegisterError


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="enrich")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_list = sub.add_parser("list")
    p_list.add_argument("--register", type=Path, default=DEFAULT_REGISTER)
    p_purge = sub.add_parser("purge")
    p_purge.add_argument("--source", required=True)
    p_purge.add_argument("--root", type=Path, action="append", required=True)
    p_purge.add_argument(
        "--tombstones", type=Path, default=Path("data/enrich_tombstones.yaml")
    )
    p_morning = sub.add_parser("morning-check")
    p_morning.add_argument("--host", required=True)
    p_morning.add_argument("--chain", required=True)
    p_morning.add_argument("--evidence", type=Path, required=True)
    p_morning.add_argument("--state-dir", type=Path, default=Path("data/enrich-state"))
    p_morning.add_argument("--timer", type=Path, default=None)
    p_ramp = sub.add_parser("ramp")
    p_ramp.add_argument("--host", required=True)
    p_ramp.add_argument("--chain", required=True)
    p_ramp.add_argument("--evidence", type=Path, required=True)
    p_ramp.add_argument("--state-dir", type=Path, default=Path("data/enrich-state"))
    p_nightly = sub.add_parser(
        "nightly", help="arrival outcomes + coverage scoreboard (cr#636)"
    )
    p_nightly.add_argument("nightly_args", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)

    try:
        if args.cmd == "list":
            reg = registry(args.register)
            gate = Gate(
                reg["sources"],
                tombstones=load_tombstones(Path("data/enrich_tombstones.yaml")),
            )
            print(json.dumps(gate.listing(), indent=2, ensure_ascii=False))
            return 0
        if args.cmd == "purge":
            res = purge_source(args.source, roots=args.root, tombstones=args.tombstones)
            print(json.dumps(res, ensure_ascii=False))
            return 1 if res["errors"] else 0
        if args.cmd == "morning-check":
            ledger = NightLedger(args.state_dir, timer_path=args.timer)
            try:
                res = morning_check(ledger, args.host, args.chain, args.evidence)
                print(json.dumps(res, ensure_ascii=False))
                return 0
            finally:
                ledger.close()
        if args.cmd == "ramp":
            ledger = NightLedger(args.state_dir)
            try:
                ok = ramp_eligible(ledger, args.host, args.chain, args.evidence)
                print(json.dumps({"ramped": ok}, ensure_ascii=False))
                return 0
            finally:
                ledger.close()
        if args.cmd == "nightly":
            from scripts.enrich.nightly import main as nightly_main

            rest = [a for a in args.nightly_args if a != "--"]
            return nightly_main(rest)
    except RegisterError as exc:
        print(f"enrich: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
