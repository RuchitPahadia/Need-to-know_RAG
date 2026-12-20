"""Eval under INJECTION_QUARANTINE: the detector-sensitivity control runs with quarantine forced off, and the main
run tallies how many hits quarantine withheld. No Postgres, no OpenFGA."""

from __future__ import annotations

from core.answer import AnswerService
from core.embedding import build_embedder
from core.services import assemble
from core.store import MemoryStore
from eval.harness import QuarantineTally, control_settings
from tests.conftest import make_settings
from tests.unit.test_quarantine import FakeRetriever, RecordingLLM, _hit


def test_control_settings_force_quarantine_off() -> None:
    on = make_settings(injection_quarantine=True)
    off = control_settings(on)
    assert on.injection_quarantine is True  # the original is untouched
    assert off.injection_quarantine is False
    services = assemble(off, MemoryStore(), object(), build_embedder(off), RecordingLLM())  # type: ignore[arg-type]
    assert services.answers.quarantine is False


async def test_quarantine_tally_sums_over_queries() -> None:
    hits = [_hit(0.9, "flagged"), _hit(0.0, "clean")]
    inner = AnswerService(FakeRetriever(hits), RecordingLLM(), MemoryStore(), quarantine=True)  # type: ignore[arg-type]
    tally = QuarantineTally(inner)
    await tally.answer("iris", "q", 2)
    await tally.answer("iris", "q", 2)
    assert (tally.quarantined, tally.queries) == (2, 2)
