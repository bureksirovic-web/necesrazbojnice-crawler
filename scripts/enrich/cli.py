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
    except RegisterError as exc:
        print(f"enrich: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
