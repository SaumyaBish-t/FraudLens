"""`fraudlens` command line. Subcommands are filled in from D1 onwards."""

from __future__ import annotations

import argparse

from .contracts import CONTRACTS_VERSION


def main() -> None:
    parser = argparse.ArgumentParser(prog="fraudlens")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("version", help="print contracts version")
    inv = sub.add_parser("investigate", help="investigate an alert (D2, owner: P2)")
    inv.add_argument("alert_id")
    gen = sub.add_parser("generate", help="generate synthetic data (D1, owner: P1)")
    gen.add_argument("--scenario", default="fraudlens/datagen/scenarios/rs5_8cr.yaml")
    gen.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    if args.cmd == "version":
        print(CONTRACTS_VERSION)
    elif args.cmd is None:
        parser.print_help()
    else:
        raise SystemExit(f"'{args.cmd}' is not implemented yet (see PLAN.md section 5)")


if __name__ == "__main__":
    main()
