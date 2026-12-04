"""The inbound (and answered-outbound) call state machine.

    start -> listening -> [clarifying*] -> ended
                     `-> outbound_confirm -> outbound_offer -> ended (outbound only)

A turn is: safety screen -> intent -> policy decision -> side effects
(suppression, handoff queue) -> response templates. Text turns and audio turns
both arrive here; audio just gets an ASR confidence attached first.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field

from edgecall import policy as policy_mod
from edgecall.telemetry import bind


@dataclass
class Session:
    session_id: str
    channel: str                 # text | audio | outbound
    direction: str               # inbound | outbound
    contact_id: str | None
    channel_ref: str | None
    state: str = "listening"
    clarify_count: int = 0
    no_input_count: int = 0
    turn_index: int = 0
    faq_answers: int = 0
    disposition: str | None = None
    reason_code: str | None = None
    handoff: dict | None = None
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def ended(self) -> bool:
        return self.state == "ended"

    def public(self) -> dict:
        return {"session_id": self.session_id, "channel": self.channel, "direction": self.direction,
                "state": self.state, "turns": self.turn_index, "disposition": self.disposition,
                "reason_code": self.reason_code, "handoff": self.handoff, "contact_ref": self.contact_id}


class SessionLimit(Exception):
    pass


class DialogManager:
    MAX_SESSIONS = 512  # bounded in-memory table; ended sessions are evicted first

    def __init__(self, runtime):
        self.rt = runtime
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    # ---------------------------------------------------------- lifecycle --
    def start(self, channel: str, contact_id: str | None = None, direction: str = "inbound") -> tuple[Session, dict]:
        rt = self.rt
        contact = rt.store.get_contact(contact_id) if contact_id else None
        session = Session(rt.ids.new("ses"), channel, direction, contact["contact_id"] if contact else None,
                          contact["channel_ref"] if contact else None,
                          state="outbound_confirm" if direction == "outbound" else "listening")
        with self._lock:
            if len(self._sessions) >= self.MAX_SESSIONS:
                for old_id in [sid for sid, s in self._sessions.items() if s.ended][: self.MAX_SESSIONS // 4]:
                    del self._sessions[old_id]
            if len(self._sessions) >= self.MAX_SESSIONS:
                raise SessionLimit()
            self._sessions[session.session_id] = session
        rt.store.save_session(session.session_id, channel, session.contact_id, rt.clock.now())
        greeting = rt.templates.get("greeting.outbound" if direction == "outbound" else "greeting.inbound")
        with bind(session_id=session.session_id):
            rt.emitter.emit("decision", decision="greet", outcome="greet", reason_code="OK",
                            template_id=greeting.template_id, template_version=greeting.version,
                            policy_version=rt.policy_version, state=session.state, channel=channel,
                            contact_ref=session.contact_id, turn_index=0)
        return session, self._reply([greeting])

    def get(self, session_id: str) -> Session | None:
        return self._sessions.get(session_id)

    # --------------------------------------------------------------- turn --
    def turn(self, session: Session, text: str, asr_confidence: float | None = None) -> dict:
        rt = self.rt
        with session.lock, bind(session_id=session.session_id):
            session.turn_index += 1
            with rt.stage("intent", rt.classifier.backend) as stage_fields:
                scr = policy_mod.screen(text)
                result = rt.classifier.classify(text)
                stage_fields["intent"] = scr.intent or result.intent
                stage_fields["turn_index"] = session.turn_index
            low_asr = asr_confidence is not None and asr_confidence < rt.config.speech.min_asr_confidence
            with rt.stage("policy", "policy"):
                decision = policy_mod.decide_inbound(
                    text, session.state, session.clarify_count, session.no_input_count, result, scr,
                    rt.config.intent.min_score, asr_low_confidence=low_asr)
            templates = [rt.templates.get(decision.template_id)]
            queue_info = None
            if decision.action == "clarify":
                session.clarify_count += 1
                rt.metrics.fallbacks.inc(reason_code=decision.reason_code)
            elif decision.action == "reprompt" and decision.reason_code == "NO_INPUT_REPROMPT":
                session.no_input_count += 1
                rt.metrics.fallbacks.inc(reason_code=decision.reason_code)
            elif decision.action == "answer" and decision.reason_code == "FAQ_ANSWERED":
                session.faq_answers += 1
                session.clarify_count = 0   # a fresh question gets its own clarify
                if decision.follow_up:
                    templates.append(rt.templates.get(decision.follow_up))
            elif decision.action == "suppress":
                self._suppress(session, decision.reason_code)
            elif decision.action == "handoff":
                queue_info = self._handoff(session, decision.reason_code)
                if queue_info["result"] == "overflow":
                    templates = [rt.templates.get("handoff.overflow")]
            if decision.reason_code in ("NO_INPUT_END", "UNCLEAR_AFTER_CLARIFY") and decision.action == "end":
                rt.metrics.fallbacks.inc(reason_code=decision.reason_code)
            session.state = decision.next_state
            rt.metrics.turn_outcomes.inc(outcome=decision.action if not (queue_info and queue_info["result"] == "overflow") else "fallback")
            rt.emitter.emit(
                "decision", decision=decision.action, outcome=decision.action, reason_code=decision.reason_code,
                intent=decision.intent, confidence=result.confidence, backend=result.backend,
                template_id=templates[0].template_id, template_version=templates[0].version,
                policy_version=rt.policy_version, state=session.state, turn_index=session.turn_index,
                channel=session.channel)
            if session.ended:
                self._close(session, decision, queue_info)
            reply = self._reply(templates)
            reply.update({"outcome": decision.action, "reason_code": decision.reason_code, "intent": decision.intent,
                          "state": session.state, "turn_index": session.turn_index, "ended": session.ended,
                          "disposition": session.disposition, "handoff": session.handoff})
            return reply

    def abandon(self, session: Session, reason_code: str = "CALLER_GOODBYE") -> None:
        """Caller hung up or a script ran out without a terminal decision."""
        with session.lock, bind(session_id=session.session_id):
            if session.ended:
                return
            session.state = "ended"
            decision = policy_mod.Decision("end", reason_code, "end.goodbye", "unknown", next_state="ended")
            self._close(session, decision, None, disposition="abandoned")

    # ------------------------------------------------------- side effects --
    def _suppress(self, session: Session, reason_code: str) -> None:
        rt = self.rt
        with rt.stage("store", "sqlite"):
            contact_id = session.contact_id or "unmatched"
            channel_ref = session.channel_ref or f"inbound:{session.session_id}"
            rt.store.add_suppression(contact_id, channel_ref, reason_code, rt.clock.now(), session.session_id)
        rt.metrics.suppressions.inc(reason_code=reason_code)

    def _handoff(self, session: Session, reason_code: str) -> dict:
        rt = self.rt
        with rt.stage("handoff_queue", "sim_queue") as stage_fields:
            queued = rt.handoff_queue.request(session.session_id)
            stage_fields.update(outcome=queued.result, queue_depth=queued.waiting, queue_capacity=queued.capacity)
        if queued.result == "overflow":
            rt.metrics.queue_saturation.inc(queue="handoff")
            rt.metrics.fallbacks.inc(reason_code="HANDOFF_QUEUE_FULL")
        # Edge-triggered operational events so saturation and recovery are easy to find.
        if queued.result == "overflow" and not rt.handoff_queue.saturated:
            rt.handoff_queue.saturated = True
            rt.emitter.emit("ops", component="handoff_queue", outcome="saturated", reason_code="HANDOFF_QUEUE_FULL",
                            queue_depth=queued.waiting, queue_capacity=queued.capacity, level="warn")
        elif queued.result == "connected" and rt.handoff_queue.saturated:
            rt.handoff_queue.saturated = False
            rt.emitter.emit("ops", component="handoff_queue", outcome="recovered", reason_code="OK",
                            queue_depth=queued.waiting, queue_capacity=queued.capacity)
        rt.metrics.handoffs.inc(reason_code=reason_code, queue_result=queued.result)
        # What the agent would receive: reason and context, never the transcript.
        session.handoff = {"reason_code": reason_code, "queue_result": queued.result, "position": queued.position,
                           "clarify_count": session.clarify_count, "faq_answers": session.faq_answers,
                           "direction": session.direction, "transfer": "simulated"}
        return {"result": queued.result, "position": queued.position}

    def _close(self, session: Session, decision, queue_info, disposition: str | None = None) -> None:
        rt = self.rt
        if disposition is None:
            if decision.action == "handoff":
                disposition = {"connected": "handoff_connected", "queued": "handoff_queued",
                               "overflow": "handoff_overflow_callback"}[queue_info["result"]]
            elif decision.action == "suppress":
                disposition = "suppressed_" + decision.reason_code.lower()
            elif decision.reason_code == "CALLER_GOODBYE" and session.faq_answers:
                disposition = "resolved_faq"
            else:
                disposition = {"NO_INPUT_END": "no_input", "RIGHT_PARTY_DECLINED": "callback_offered",
                               "UNCLEAR_AFTER_CLARIFY": "callback_offered"}.get(decision.reason_code, "caller_ended")
        session.disposition = disposition
        session.reason_code = decision.reason_code
        rt.store.close_session(session.session_id, rt.clock.now(), disposition, decision.reason_code, session.turn_index)
        rt.emitter.emit("decision", decision="disposition", outcome=disposition, disposition=disposition,
                        reason_code=decision.reason_code, policy_version=rt.policy_version,
                        state="ended", turn_index=session.turn_index, channel=session.channel)

    def _reply(self, templates) -> dict:
        return {"text": " ".join(t.text for t in templates), "templates": [t.ref for t in templates]}
