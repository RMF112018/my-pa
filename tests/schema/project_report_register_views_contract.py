"""Views admitted by `c3a91e7b4d20`, set aside by the earlier vocabulary freezes.

Frozen literals, never derived from the enums they are checked against. This is
a helper module, not a test module: pytest does not collect it.
"""

from __future__ import annotations

from typing import Final

REGISTER_VIEWS: Final[frozenset[str]] = frozenset({"rfi_register", "observation_register"})
REGISTER_PAIRS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("rfis", "rfi_register"),
        ("observations", "observation_register"),
    }
)
