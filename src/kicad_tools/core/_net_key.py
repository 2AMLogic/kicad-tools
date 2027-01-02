"""The one net-name key shared by the creepage census, rule export and router.

These consumers must agree on which board nets match a voltage-map entry;
otherwise the router could enforce a different clearance from the rule exported
to KiCad.  Keep this module free of imports so the router can use it without
loading the creepage engine.
"""


def _norm_net_key(name: str) -> str:
    """Normalise a net name for voltage-map lookup (drop one leading ``/``).

    KiCad emits hierarchical net names with a leading ``/`` (``/AC_LINE``);
    hand-authored voltage maps may or may not include it.  Stripping a single
    leading slash on both sides makes the lookup robust to either convention.
    Only one slash is dropped and sheet paths are kept: ``//AC_LINE`` becomes
    ``/AC_LINE`` and ``/PWR/LINE`` becomes ``PWR/LINE``.
    """
    return name[1:] if name.startswith("/") else name
