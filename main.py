"""
Find the largest rectangular ADU that fits inside an irregular parcel while
avoiding the existing house footprint represented as polygon holes.

Default usage:
    python main.py

Command-line solver usage:
    python main.py solve varied_parcels_with_irregular_house_holes.geojson adu_results.geojson
"""

from __future__ import annotations

import sys

sys.setrecursionlimit(max(sys.getrecursionlimit(), 10000))

from src.adu.solver import build_parser, solve
from src.adu.web import build_web_parser, run_web_app


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)

    if argv and argv[0] == "solve":
        solve(build_parser().parse_args(argv[1:]))
        return

    if argv and argv[0] != "--web":
        solve(build_parser().parse_args(argv))
        return

    web_args = build_web_parser().parse_args(argv)
    run_web_app(web_args.host, web_args.port)


if __name__ == "__main__":
    main()
