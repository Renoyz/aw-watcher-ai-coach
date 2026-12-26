"""Persistent remote-vision circuit breaker tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from aw_coach.storage import Storage
from aw_coach.vision_runtime import VisionCircuitBreaker


def test_circuit_opens_after_three_failures_and_allows_half_open_probe(tmp_path):
    now = datetime(2026, 7, 27, 10, 0, tzinfo=timezone.utc)
    with Storage(tmp_path / "coach.db") as storage:
        circuit = VisionCircuitBreaker(storage, fingerprint="model-a")
        for _ in range(2):
            state = circuit.record_failure(now)
            assert state.status == "closed"
        opened = circuit.record_failure(now)

        assert opened.status == "open"
        assert opened.next_probe_at == now + timedelta(minutes=15)
        assert circuit.before_call(now + timedelta(minutes=14)).allowed is False
        probe = circuit.before_call(now + timedelta(minutes=15))
        assert probe.allowed is True
        assert probe.status == "half_open"


def test_half_open_failure_uses_exponential_cooldown_and_success_resets(tmp_path):
    now = datetime(2026, 7, 27, 10, 0, tzinfo=timezone.utc)
    with Storage(tmp_path / "coach.db") as storage:
        circuit = VisionCircuitBreaker(storage, fingerprint="model-a")
        for _ in range(3):
            circuit.record_failure(now)
        circuit.before_call(now + timedelta(minutes=15))
        reopened = circuit.record_failure(now + timedelta(minutes=15))

        assert reopened.next_probe_at == now + timedelta(minutes=45)
        reset = circuit.record_success(now + timedelta(minutes=45))
        assert reset.status == "closed"
        assert reset.consecutive_failures == 0


def test_circuit_state_survives_reopen_and_config_change_resets_it(tmp_path):
    path = tmp_path / "coach.db"
    now = datetime(2026, 7, 27, 10, 0, tzinfo=timezone.utc)
    with Storage(path) as storage:
        circuit = VisionCircuitBreaker(storage, fingerprint="model-a")
        for _ in range(3):
            circuit.record_failure(now)

    with Storage(path) as storage:
        restored = VisionCircuitBreaker(storage, fingerprint="model-a")
        assert restored.before_call(now + timedelta(minutes=1)).allowed is False

        changed = VisionCircuitBreaker(storage, fingerprint="model-b")
        assert changed.before_call(now + timedelta(minutes=1)).allowed is True
        assert changed.snapshot().status == "closed"
