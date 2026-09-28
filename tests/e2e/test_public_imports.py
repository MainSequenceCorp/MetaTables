"""The installed MetaTables root exposes the supported client surfaces."""

from __future__ import annotations

import metatables


def test_all_declared_public_exports_resolve():
    missing = []
    for name in metatables.__all__:
        try:
            getattr(metatables, name)
        except (ImportError, AttributeError) as exc:
            missing.append(f"{name}: {exc}")
    assert not missing, "Public exports failed to import:\n" + "\n".join(missing)
