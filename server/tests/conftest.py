"""Suite-wide fixtures."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _access_mode_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run ``load_config`` with ``DOCSERVER_ACCESS_MODE=off`` unless a test says otherwise.

    The production default is ``enforce``, which refuses to start without Cloudflare
    Access settings. Tests that build a ``Config`` directly pass ``access_mode="off"``
    themselves; ``tests/test_access.py`` covers the other modes.
    """
    monkeypatch.setenv("DOCSERVER_ACCESS_MODE", "off")
