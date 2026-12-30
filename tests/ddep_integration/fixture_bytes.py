"""The envelopes of `INTEROP_CONTRACT_V1` as bytes: one for each way the check can end well.

    PYTHONPATH=src:. python -m tests.ddep_integration.fixture_bytes FOLDER

`tests/unit/test_prep_handoff.py` holds the stored files to what the code builds.
"""

from __future__ import annotations

import sys
from pathlib import Path

from my_pa.application.prep_handoff import canonical
from tests.unit.test_prep_handoff import BRIEF, CHANGED, first, refresh

HERE = Path(__file__).resolve().parent / "fixtures"


def built() -> dict[str, bytes]:
    text = BRIEF.replace("$750k", "$870k")
    changed = CHANGED["new_version"]
    envelopes = {
        "first_prep": first()[2],
        "verified_no_change": refresh()[2],
        "material_delta": refresh(changed, text)[2],
        "changed_source_same_words": refresh(changed, BRIEF)[2],
    }
    files = {f"{name}.json": canonical(envelope) for name, envelope in envelopes.items()}
    return {**files, "brief_v1.md": BRIEF.encode(), "brief_v2.md": text.encode()}


if __name__ == "__main__":
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for name, data in built().items():
        (out / name).write_bytes(data)
