"""Schematic property flags shared by the model, tidy and field checks (Issue #12160)."""

_FONT = "(font (size 1.27 1.27))"

# Property children after (at ...), expected visibility. The last flag wins.
FIELD_VISIBILITY_CASES = [
    (f"(effects {_FONT} hide)", False),
    (f"(effects {_FONT} (hide yes))", False),
    (f"(hide yes) (effects {_FONT})", False),
    (f"(effects {_FONT} (hide no))", True),
    (f"(hide no) (effects {_FONT})", True),
    (f"(hide yes) (effects {_FONT} (hide no))", True),
    (f"(effects {_FONT} (hide no)) (hide yes)", False),
]
