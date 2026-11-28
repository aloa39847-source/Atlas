from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.entities import SystemState


ACTIVE_STATES = {"starting", "running", "analyzing", "executing", "waiting_data"}


def recover_interrupted_worker(db: Session) -> dict:
    """Fail closed after process restart; never pretend an in-memory worker survived."""
    state = db.get(SystemState, 1)
    if state is None or str(state.bot_run_state or "").lower() not in ACTIVE_STATES:
        return {"recovered": False, "reason": "no_interrupted_worker"}

    target = str(getattr(state, "account_target", "demo") or "demo").lower()
    previous_state = str(state.bot_run_state)
    live_execution_was_approved = bool(
        getattr(state, "live_trading_enabled", False)
        and getattr(state, "live_confirmed_by_user", False)
    )
    state.bot_run_state = "stopped"
    state.autonomous_enabled = False
    state.live_trading_enabled = False
    state.live_confirmed_by_user = False
    state.bot_stopped_at = datetime.now(timezone.utc)
    state.bot_stop_reason = "process_restart_recovery"
    # An interrupted approved Live worker latches emergency stop. A read-only
    # Live observer is stopped and approval revoked without a false trade alarm.
    if target == "live" and live_execution_was_approved:
        state.emergency_stop = True
    summary = dict(state.status_summary or {})
    summary["restart_recovery"] = {
        "detected": True,
        "previous_state": previous_state,
        "account_target": target,
        "positions_preserved_for_reconciliation": True,
        "automatic_resume": False,
        "live_approval_revoked": bool(target == "live" and live_execution_was_approved),
    }
    state.status_summary = summary
    db.add(state)
    db.commit()
    return {
        "recovered": True,
        "previous_state": previous_state,
        "account_target": target,
        "automatic_resume": False,
        "live_approval_revoked": bool(target == "live" and live_execution_was_approved),
    }
