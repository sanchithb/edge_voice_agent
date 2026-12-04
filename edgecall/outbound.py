"""Outbound preview and simulation.

Every simulated call goes: claim idempotency key -> policy at queue time ->
policy again at dispatch time -> fake dialer -> (answered) the same dialog the
inbound path uses. A denied job never reaches the dialer, so it can never emit
a dial event; tools/verify checks that invariant on every fixture.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

from edgecall.config import PROJECT_ROOT
from edgecall.dialer import DialTimeout
from edgecall.policy import evaluate_outbound
from edgecall.store import IdempotencyConflict
from edgecall.telemetry import bind

FIXTURES_PATH = PROJECT_ROOT / "data" / "outbound_fixtures.json"
IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_.:\-]{8,64}$")


class OutboundError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


class OutboundService:
    def __init__(self, runtime, dialer, fixtures_path=FIXTURES_PATH):
        self.rt = runtime
        self.dialer = dialer
        self.fixtures = json.loads(fixtures_path.read_text(encoding="utf-8"))["fixtures"]
        self.before_dispatch = None   # test seam: callable(job_id) run between the two policy checks

    # ------------------------------------------------------------ preview --
    def preview(self, contact_id: str, debt_ref: str | None = None, at: datetime | None = None) -> dict:
        rt = self.rt
        at = at or rt.clock.now()
        contact = rt.store.get_contact(contact_id)
        decision = self._evaluate(contact, debt_ref, at, "preview", None)
        return {"contact_ref": contact_id, "allowed": decision.allowed, "reason_code": decision.reason_code,
                "reason_codes": decision.reason_codes, "check_point": "preview",
                "policy_version": rt.policy_version,
                "recipient_local_time": decision.local_time.isoformat() if decision.local_time else None}

    def _evaluate(self, contact, debt_ref, at, check_point, job_id):
        rt = self.rt
        with rt.stage("policy", "policy"):
            decision = evaluate_outbound(contact=contact, debt_ref=debt_ref, at=at, store=rt.store,
                                         config=rt.config, check_point=check_point, exclude_job=job_id)
        rt.metrics.outbound_decisions.inc(decision="allow" if decision.allowed else "deny",
                                          reason_code=decision.reason_code, check_point=check_point)
        rt.emitter.emit("decision", decision="allow" if decision.allowed else "deny",
                        outcome="allow" if decision.allowed else "deny", reason_code=decision.reason_code,
                        reason_codes=decision.reason_codes, check_point=check_point,
                        policy_version=rt.policy_version, contact_ref=contact["contact_id"] if contact else None,
                        policy_time=rt.emitter.timestamp(at))
        return decision

    # ----------------------------------------------------------- simulate --
    def simulate(self, fixture_id: str, idempotency_key: str) -> dict:
        rt = self.rt
        fixture = self.fixtures.get(fixture_id)
        if fixture is None:
            raise OutboundError(404, "unknown_fixture")
        if not IDEMPOTENCY_KEY.match(idempotency_key or ""):
            raise OutboundError(400, "invalid_idempotency_key")
        at = datetime.fromisoformat(fixture["at"])
        contact = rt.store.get_contact(fixture["contact_id"])
        job_id = rt.ids.new("job")
        try:
            existing = rt.store.claim_idempotency_key(idempotency_key, job_id, fixture_id, fixture["contact_id"],
                                                      contact["debt_ref"] if contact else None, at)
        except IdempotencyConflict:
            raise OutboundError(409, "idempotency_key_reused_for_other_fixture") from None
        if existing is not None:
            with bind(job_id=existing["job_id"], fixture_id=fixture_id):
                rt.emitter.emit("decision", decision="replay", outcome="replay", reason_code="IDEMPOTENT_REPLAY",
                                policy_version=rt.policy_version, replayed=True)
            result = json.loads(existing["result_json"]) if existing["result_json"] else {
                "job_id": existing["job_id"], "status": existing["status"]}
            result["replayed"] = True
            return result
        with bind(job_id=job_id, fixture_id=fixture_id):
            result = self._run_job(job_id, fixture_id, fixture, contact, at)
            if fixture.get("followup_attempt") and result["status"] in ("completed", "suppressed"):
                result["followup"] = self._followup(fixture_id, idempotency_key, contact, at)
        return result

    def _run_job(self, job_id, fixture_id, fixture, contact, at) -> dict:
        rt = self.rt
        cfg = rt.config.outbound
        debt_ref = contact["debt_ref"] if contact else None
        result = {"job_id": job_id, "fixture_id": fixture_id, "contact_ref": fixture["contact_id"],
                  "policy_version": rt.policy_version, "replayed": False, "checks": []}

        def finish(status, reason, **extra):
            result.update(status=status, reason_code=reason, **extra)
            rt.store.finish_job(job_id, status, reason, result)
            return result

        queued = self._evaluate(contact, debt_ref, at, "queue", job_id)
        result["checks"].append({"check_point": "queue", "allowed": queued.allowed, "reason_codes": queued.reason_codes})
        if not queued.allowed:
            return finish("denied", queued.reason_code)
        rt.store.finish_job(job_id, "queued", "ALLOWED", result)

        if self.before_dispatch:
            self.before_dispatch(job_id)
        dispatch_at = at + timedelta(seconds=fixture.get("dispatch_delay_seconds", cfg.dispatch_delay_seconds))
        dispatch = self._evaluate(contact, debt_ref, dispatch_at, "dispatch", job_id)
        result["checks"].append({"check_point": "dispatch", "allowed": dispatch.allowed,
                                 "reason_codes": dispatch.reason_codes})
        if not dispatch.allowed:
            return finish("denied", dispatch.reason_code, denied_at="dispatch")

        try:
            with rt.stage("dial", self.dialer.backend):
                dialed = self.dialer.originate(job_id, contact["channel_ref"], fixture["dialer"])
        except DialTimeout:
            rt.metrics.timeouts.inc(component="dialer")
            rt.metrics.fake_dials.inc(outcome="timeout")
            rt.emitter.emit("dial", outcome="timeout", backend=self.dialer.backend, reason_code="UPSTREAM_TIMEOUT",
                            simulated=True, sim_fault="upstream_timeout", contact_ref=contact["contact_id"])
            rt.store.record_attempt(job_id, contact["contact_id"], debt_ref, dispatch_at, "timeout")
            return finish("failed", "UPSTREAM_TIMEOUT", retry="not_automatic")

        rt.metrics.fake_dials.inc(outcome=dialed.outcome)
        rt.emitter.emit("dial", outcome=dialed.outcome, backend=self.dialer.backend, simulated=True,
                        contact_ref=contact["contact_id"], reason_code="OK")
        rt.store.record_attempt(job_id, contact["contact_id"], debt_ref, dispatch_at, dialed.outcome)
        if dialed.outcome == "voicemail":
            # Voicemail delivery is disabled in the demo: hang up, leave nothing.
            return finish("completed", "VOICEMAIL_NO_MESSAGE", voicemail_left=False)
        if dialed.outcome == "no_answer":
            return finish("completed", "NO_ANSWER")

        session, greeting = rt.dialog.start("outbound", contact["contact_id"], direction="outbound")
        turns = [{"bot": greeting["templates"]}]
        for utterance in dialed.script:
            reply = rt.dialog.turn(session, utterance)
            turns.append({"bot": reply["templates"], "outcome": reply["outcome"], "reason_code": reply["reason_code"]})
            if reply["ended"]:
                break
        if not session.ended:
            rt.dialog.abandon(session)
        if session.reason_code == "RIGHT_PARTY_TRANSFER":
            rt.store.record_conversation(contact["contact_id"], debt_ref, dispatch_at, session.session_id)
        status = "suppressed" if session.disposition and session.disposition.startswith("suppressed") else "completed"
        return finish(status, session.reason_code, session_id=session.session_id, disposition=session.disposition,
                      turns=turns)

    def _followup(self, fixture_id, idempotency_key, contact, at) -> dict:
        """Exercise the very next attempt against the contact we just suppressed."""
        rt = self.rt
        follow_job = rt.ids.new("job")
        next_at = at + timedelta(minutes=5)
        rt.store.claim_idempotency_key(f"{idempotency_key}:next"[:64], follow_job, fixture_id + ":followup",
                                       contact["contact_id"], contact["debt_ref"], next_at)
        with bind(job_id=follow_job):
            decision = self._evaluate(contact, contact["debt_ref"], next_at, "queue", follow_job)
        status = "denied" if not decision.allowed else "allowed_not_dialed"
        followup = {"job_id": follow_job, "status": status, "reason_code": decision.reason_code,
                    "reason_codes": decision.reason_codes}
        rt.store.finish_job(follow_job, status, decision.reason_code, followup)
        return followup

    # -------------------------------------------------------- kill switch --
    def set_kill_switch(self, engaged: bool) -> dict:
        rt = self.rt
        rt.store.set_kill_switch(engaged)
        rt.emitter.emit("ops", component="kill_switch", outcome="engaged" if engaged else "released",
                        reason_code="KILL_SWITCH" if engaged else "OK")
        return {"kill_switch": "engaged" if engaged else "released"}
