"""Explicit owner-side evidence adapter; no backend monkeypatch or RPC dispatch."""
from agent_wow_finishing import coordinate_exit


def should_exit(reason, evidence, window, record):
    return not coordinate_exit(reason, evidence, window, record)


def fight_check(evidence_provider, window, record):
    def check(reason, state, target):
        evidence = evidence_provider(state, target)
        return coordinate_exit(reason, evidence, window, record)
    return check
