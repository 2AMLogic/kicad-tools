"""Lattice netset negotiation round cap and stop-reason reporting (issue #6362).

``Autorouter._negotiate_lattice_netset`` runs the whole-board lattice
negotiation once, bounded by two independent limits: a round cap
(``max_iterations``) and an optional wall-clock deadline.  When the run ends
unconverged, the summary line alone (``iterations=N, converged=False``) does
not say which limit fired, so a reader cannot tell "give it more rounds"
(``--lattice-iterations``) from "give it more time" (``--timeout`` /
``--per-net-timeout``).  :func:`lattice_stop_reason` names it.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .pathfinder import LatticeNegotiationStats

# Issue #6381: pair-free boards get the same 12 rounds as boards with coupled
# diff pairs (#4270).  ``kct route --lattice-iterations N`` overrides it.
LATTICE_NEGOTIATION_DEFAULT_ROUNDS = 12


# Issue #8012: the two terms that can bind the negotiation deadline.
BINDING_PER_NET_TIMEOUT = "--per-net-timeout"
BINDING_TIMEOUT = "--timeout"


def lattice_deadline_binding(
    link_budget_s: float | None,
    link_count: int,
    timeout_remaining_s: float | None,
) -> tuple[float | None, str | None]:
    """Return ``(effective_seconds, binding_flag)`` for the negotiation deadline.

    The deadline is ``min(per_net_timeout x links, --timeout remaining)``;
    ``--timeout`` can only lower it.  ``(None, None)`` means unbounded.
    """
    per_link = link_budget_s * max(1, link_count) if link_budget_s and link_budget_s > 0 else None
    if per_link is None and timeout_remaining_s is None:
        return None, None
    if per_link is None:
        return timeout_remaining_s, BINDING_TIMEOUT
    if timeout_remaining_s is None or per_link <= timeout_remaining_s:
        return per_link, BINDING_PER_NET_TIMEOUT
    return timeout_remaining_s, BINDING_TIMEOUT


def lattice_stop_reason(
    stats: LatticeNegotiationStats, cap: int, binding: str | None = None
) -> str | None:
    """Return a log clause naming the limit that ended an unconverged run.

    Returns ``None`` for a converged run (its output stays unchanged) and for
    an unconverged run that hit neither limit (nothing honest to report).
    The deadline wins when both are true: a deadline cut is the binding
    constraint even if it happened to land on the final round.
    """
    if stats.converged:
        return None
    if stats.deadline_hit:
        if binding == BINDING_PER_NET_TIMEOUT:
            hint = (
                "raise --per-net-timeout (or set it to 0 so --timeout is the "
                "only bound) for more time"
            )
        elif binding == BINDING_TIMEOUT:
            hint = "raise --timeout for more time"
        else:
            hint = "raise --timeout / --per-net-timeout for more time"
        return (
            f"stopped by: deadline after {stats.iterations}/{cap} round(s) "
            f"({stats.elapsed_s:.1f}s) -- {hint}"
        )
    if stats.iterations >= cap:
        return f"stopped by: round cap ({cap}) -- raise --lattice-iterations for more rounds"
    return None


def lattice_open_summary(
    failure_reasons: Mapping[object, str], attempted: Collection[object]
) -> str:
    """Split a deadline-cut run's open connections by what was tried (#11962).

    A ``deadline-exceeded`` decline alone does not say whether a connection is
    hard or was simply never reached.  ``attempted`` holds the keys whose
    search started in any round: a key outside it was never searched; a key
    inside it either carries its own decline reason or, still stamped
    ``deadline-exceeded``, got no verdict: its search was cut by the
    deadline, or the kept round never came back to it.

    Issue #11966: ``search-budget`` is apart from both -- the key was
    searched, in every round it was reached, and each search was cut by the
    per-search cap before it reached a verdict.
    """
    never = sum(1 for key in failure_reasons if key not in attempted)
    cut = sum(
        1
        for key, reason in failure_reasons.items()
        if key in attempted and reason == "deadline-exceeded"
    )
    capped = sum(
        1
        for key, reason in failure_reasons.items()
        if key in attempted and reason == "search-budget"
    )
    declined = len(failure_reasons) - never - cut - capped
    text = (
        f"open: {len(failure_reasons)} connection(s) -- {never} never attempted before "
        f"the deadline, {declined} searched and declined"
    )
    if cut:
        text += f", {cut} cut by the deadline without a verdict"
    if capped:
        text += f", {capped} cut by the per-search cap without a verdict"
    return text
