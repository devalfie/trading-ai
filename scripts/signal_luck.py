"""Which registered signal ideas are more than luck, counting every idea from every lane?

    python scripts/signal_luck.py                       # the project's register
    python scripts/signal_luck.py --register my/folder --rate 0.05
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from trading_ai.research.signals.register import (  # noqa: E402
    RATE,
    RegisterError,
    pool,
    read_register,
)

REGISTER = Path("/mnt/project-files/research/register")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--register", type=Path, default=REGISTER, help=f"default: {REGISTER}")
    ap.add_argument("--rate", type=float, default=RATE, help="share of false finds allowed")
    ap.add_argument("--top", type=int, default=10, help="how many of the best to list")
    args = ap.parse_args(argv)
    try:
        out = pool(read_register(args.register), args.rate)
    except (RegisterError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    total = len(out.ideas)
    print(f"{total} ideas ({out.variants} settings), {out.finished} finished, "
          f"{total - out.finished} waiting. Unfinished ideas count towards the total.")
    print(f"The best idea needs p of {out.bar(1):.4f} or less.\n")
    print(f"{'idea':<24}{'p':>8}{'needs':>9}  clears")
    for n, idea in enumerate(out.ideas[:args.top], 1):
        if idea.p is None:
            break
        print(f"{idea.name:<24}{idea.p:>8.4f}{out.bar(n):>9.4f}  "
              f"{'yes' if idea in out.cleared else 'no'}")
    print()
    if out.cleared:
        print("Clears the luck rule: " + ", ".join(i.name for i in out.cleared))
        print("Still to check for each: the expected sign in both halves, by day and by holding; "
              "half the effect left after one more day; costs.")
    else:
        print("Nothing clears the bar.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
