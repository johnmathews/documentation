"""Suite-wide fixtures."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from docserver.embedding import OnnxEmbeddingFunction
from docserver.reranker import OnnxCrossEncoder

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _access_mode_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run ``load_config`` with ``DOCSERVER_ACCESS_MODE=off`` unless a test says otherwise.

    The production default is ``enforce``, which refuses to start without Cloudflare
    Access settings. Tests that build a ``Config`` directly pass ``access_mode="off"``
    themselves; ``tests/test_access.py`` covers the other modes.
    """
    monkeypatch.setenv("DOCSERVER_ACCESS_MODE", "off")


@pytest.fixture
def model_spies() -> Iterator[SimpleNamespace]:
    """Spy on the two ONNX forward passes a search makes: ``embed`` (the query
    embedding) and ``rerank`` (the cross-encoder scoring). Both still run.

    Seeding chunks embeds them too: call ``reset()`` after seeding in a test."""
    with (
        patch.object(
            OnnxEmbeddingFunction,
            "_forward",
            autospec=True,
            side_effect=OnnxEmbeddingFunction._forward,
        ) as forward,
        patch.object(
            OnnxCrossEncoder,
            "_score_pairs",
            autospec=True,
            side_effect=OnnxCrossEncoder._score_pairs,
        ) as score,
    ):
        yield SimpleNamespace(
            embed=forward,
            rerank=score,
            reset=lambda: (forward.reset_mock(), score.reset_mock()),
        )
