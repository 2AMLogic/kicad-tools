#!/usr/bin/env bash
# Run one part of the scheduled slow suite. Keeping the exclusions beside the
# isolated files makes every newly discovered slow test part of the remainder.
set -euo pipefail

routes=(
  tests/router/test_board03_routing_baseline.py
  tests/test_route_auto_mfr_tier_integration.py
  tests/test_routing_plan_5510.py
)
lattice=tests/test_lattice_boards_manufacturable_6449.py

case "${1:-}" in
  remaining)
    selection=(-n auto --dist loadscope)
    for file in "${routes[@]}" "$lattice"; do
      selection+=("--ignore=$file")
    done
    ;;
  routes) selection=(-n 0 "${routes[@]}") ;;
  lattice) selection=(-n 0 "$lattice") ;;
  *) echo "Usage: $0 {remaining|routes|lattice} [pytest options]" >&2; exit 2 ;;
esac
shift

# The Board 07 recipes pin this process setting. The original slow suite
# leaves it unset; each route retains its own explicit seed policy.
unset PYTHONHASHSEED
export PYTHONUNBUFFERED=1
export KCT_NATIVE_MAX_CONCURRENCY="${KCT_NATIVE_MAX_CONCURRENCY:-2}"
exec uv run pytest -v -o addopts= --benchmark-disable --timeout=1200 --durations=25 \
  -rfEs -m slow "${selection[@]}" "$@"
