"""Pure checks of original Harbor identities and declared trial budgets."""
from __future__ import annotations

from types import MethodType, SimpleNamespace
from harbor.trial.trial import Trial


def require_equal(field, expected, actual):
    if actual != expected:
        raise RuntimeError(f"{field}: expected={expected!r}; actual={actual!r}")


def validate_launch_contract(config, task, *, trial_name, sessions,
                             research_seconds, harbor_seconds, verifier_seconds,
                             runtime_total_seconds=None):
    """Use installed Harbor's pure methods; perform no I/O or Trial creation."""
    require_equal("config.trial_name", trial_name, config.trial_name)
    require_equal("agent.session_id", sessions[0], config.trial_name + "__env")
    # Harbor's helper only reads config and computes a string. Do not duplicate
    # its sanitizer, length limit, truncation or hash implementation here.
    probe = SimpleNamespace(config=config)
    verifier_session = Trial._separate_verifier_session_id(probe, "trial")
    require_equal("verifier.session_id", sessions[1], verifier_session)

    probe.task = SimpleNamespace(config=SimpleNamespace(
        agent=SimpleNamespace(timeout_sec=task["agent"]["timeout_sec"]),
        verifier=SimpleNamespace(timeout_sec=task["verifier"]["timeout_sec"])))
    probe._resolve_timeout_sec = MethodType(Trial._resolve_timeout_sec, probe)
    agent_timeout = Trial._compute_agent_timeout_sec(probe)
    verifier_timeout = Trial._compute_verifier_timeout_sec(probe)
    require_equal("agent_timeout_sec", harbor_seconds, agent_timeout)
    require_equal("verifier_timeout_sec", verifier_seconds, verifier_timeout)
    total = research_seconds if runtime_total_seconds is None else runtime_total_seconds
    require_equal("framework.max_seconds", total,
                  config.agent.kwargs.get("max_seconds"))
    if runtime_total_seconds is not None:
        require_equal("framework.research_seconds", research_seconds,
            total - config.agent.kwargs.get("closeout_seconds", 0))
        require_equal("Harbor outer timeout guard", total + 120, harbor_seconds)
    return dict(agent_session=sessions[0], verifier_session=verifier_session,
                agent_timeout_sec=agent_timeout, verifier_timeout_sec=verifier_timeout,
                research_seconds=research_seconds, runtime_total_seconds=total,
                harbor_guard_seconds=harbor_seconds-total)


def validate_runtime_contract(trial, *, sessions, harbor_seconds, verifier_seconds):
    """Check already-created runtime values, with exact mismatch diagnostics."""
    require_equal("agent_environment.session_id", sessions[0],
                  trial.agent_environment.session_id)
    require_equal("verifier.session_id", sessions[1],
                  trial._separate_verifier_session_id("trial"))
    require_equal("agent_timeout_sec", harbor_seconds, trial.agent_timeout_sec)
    require_equal("verifier_timeout_sec", verifier_seconds, trial.verifier_timeout_sec)
