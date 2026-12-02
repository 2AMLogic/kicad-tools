"""Read-only JSON evidence for supplier placement review."""

import argparse
import json
import sys
from pathlib import Path

from ..export.cpl_fit import check_catalog_fit


def run(args: argparse.Namespace) -> int:
    try:
        report = check_catalog_fit(
            Path(args.cpl),
            Path(args.bom),
            Path(args.frames),
            front=Path(args.front) if args.front else None,
            back=Path(args.back) if args.back else None,
            tolerance_mm=args.tolerance_mm,
        )
    except (OSError, ValueError) as exc:
        print(f"cpl-fit: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0
