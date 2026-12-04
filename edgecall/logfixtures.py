"""Generate fixtures/logs/api-2026-11-20_to_2026-11-27.synthetic.jsonl.

This does not write log lines by hand. It builds a normal Runtime with a
SimulatedClock, seeded IDs and an in-memory database, then drives the real
App.handle() through a week of scheduled scenarios. Every line in the file
came out of the same emitter and serializer the running service uses.

Generated demo traffic. Every record has synthetic=true and timing="simulated".
Load-spike traffic carries sim_load, the injected dialer timeout carries
sim_fault, so both stay identifiable after export.
"""
from __future__ import annotations

import json
import random
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from edgecall.api import App
from edgecall.clock import IdFactory, SimulatedClock
from edgecall.config import PROJECT_ROOT, load_config
from edgecall.runtime import Runtime
from edgecall.telemetry import JsonlSink, bind

NY = ZoneInfo("America/New_York")
FIRST_DAY, LAST_DAY = date(2026, 11, 20), date(2026, 11, 27)
THANKSGIVING = date(2026, 11, 26)
DEFAULT_OUT = PROJECT_ROOT / "fixtures" / "logs" / "api-2026-11-20_to_2026-11-27.synthetic.jsonl"
SEED = 20261126

# Caller scripts. Each is a list of turns; the session ends when policy ends it
# or the script runs out (then the caller says goodbye).
FAQ_SCRIPTS = [
    ["why are there two company names on my notice", "no thanks that's all"],
    ["what is this notice I received in the mail", "who owns my debt now", "okay bye"],
    ["how do I request validation of the debt", "nothing else, thank you"],
    ["is this a scam", "what's your website", "bye"],
    ["who is the original creditor", "no thanks that's all"],
    ["are you a debt settlement company", "okay bye"],
    ["what is your mailing address", "bye"],
]
CLARIFY_SCRIPTS = [
    ["I have a question", "it's about a letter I got from you", "bye"],
    ["settlement", "I mean those companies that negotiate for you", "bye"],
    ["settlement", "settle my account with you"],
    ["um yeah so about the thing", "hello"],
]
HANDOFF_SCRIPTS = [
    ["I want to dispute this"],
    ["how much do I owe"],
    ["I want to make a payment"],
    ["I lost my job and I can't pay right now"],
    ["I think this is identity theft"],
    ["am I being sued"],
    ["representative"],
    ["hola necesito ayuda con mi cuenta"],
    ["is this about my hospital bill"],
    ["I got two letters, which account is this"],
]
SUPPRESS_SCRIPTS = [
    ["I'm asking about the letter but also I do not want you to call me anymore"],
    ["you have the wrong number"],
]
SILENCE_SCRIPTS = [["", "what's your website", "bye"], ["", ""]]


def _at(day: date, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=NY)


class Generator:
    def __init__(self, out: Path, seed: int = SEED):
        self.out = Path(out)
        self.rng = random.Random(seed)
        self.out.parent.mkdir(parents=True, exist_ok=True)
        self.out.write_text("", encoding="utf-8")
        self.clock = SimulatedClock(_at(FIRST_DAY, 5, 58), seed=seed)
        config = load_config()
        self.rt = Runtime(config, clock=self.clock, ids=IdFactory(seed), sinks=[JsonlSink(self.out)],
                          synthetic=True, db_path=":memory:", speech=False)
        self.app = App(self.rt)
        self.key_counter = 0

    # ------------------------------------------------------------ helpers --
    def call(self, method: str, path: str, payload: dict | None = None) -> dict:
        body = json.dumps(payload).encode() if payload is not None else b""
        response = self.app.handle(method, path, {"Content-Type": "application/json"}, body)
        if response.content_type.startswith("application/json"):
            return {"status": response.status, **json.loads(response.body)}
        return {"status": response.status}

    def inbound(self, script: list[str], contact_ref: str | None = None) -> None:
        payload = {"channel": "text"}
        if contact_ref:
            payload["contact_ref"] = contact_ref
        started = self.call("POST", "/v1/sessions", payload)
        session_id = started["session_id"]
        for text in script:
            self.clock.advance(self.rng.uniform(4.0, 14.0))   # caller thinking + speaking
            reply = self.call("POST", f"/v1/sessions/{session_id}/turns", {"text": text})
            if reply.get("ended"):
                break
        else:
            self.clock.advance(self.rng.uniform(3.0, 8.0))
            self.call("POST", f"/v1/sessions/{session_id}/turns", {"text": "bye"})
        if self.rng.random() < 0.25:
            self.call("GET", f"/v1/sessions/{session_id}")   # an agent desktop polling disposition

    def preview(self, contact_ref: str) -> None:
        self.call("POST", "/v1/outbound/preview", {"contact_ref": contact_ref})

    def simulate(self, fixture_id: str, key: str | None = None) -> None:
        self.key_counter += 1
        self.call("POST", "/v1/outbound/simulate",
                  {"fixture_id": fixture_id, "idempotency_key": key or f"gen-{fixture_id}-{self.key_counter:04d}"})

    def pick_script(self, weights: dict) -> list[str]:
        family = self.rng.choices(list(weights), weights=list(weights.values()))[0]
        pool = {"faq": FAQ_SCRIPTS, "clarify": CLARIFY_SCRIPTS, "handoff": HANDOFF_SCRIPTS,
                "suppress": SUPPRESS_SCRIPTS, "silence": SILENCE_SCRIPTS}[family]
        return list(self.rng.choice(pool))

    # ----------------------------------------------------------- schedule --
    def day_plan(self, day: date) -> list[tuple[datetime, str, tuple]]:
        plan: list[tuple[datetime, str, tuple]] = []
        weekend = day.weekday() >= 5
        holiday = day == THANKSGIVING
        # Monitoring: liveness every 20 min, readiness hourly, scrape every 30 min.
        for minute in range(6 * 60, 23 * 60 + 40, 20):
            plan.append((_at(day, minute // 60, minute % 60, 5), "health", ("/healthz",)))
        for hour in range(6, 24):
            plan.append((_at(day, hour, 0, 35), "health", ("/readyz",)))
            plan.append((_at(day, hour, 30, 50), "health", ("/metrics",)))
        # Ordinary inbound traffic, spread over business hours.
        sessions = self.rng.randint(8, 11) if weekend else self.rng.randint(17, 23)
        weights = {"faq": 45, "clarify": 15, "handoff": 30, "suppress": 6, "silence": 4}
        for _ in range(sessions):
            start = _at(day, 8) + timedelta(minutes=self.rng.uniform(0, 12 * 60))
            plan.append((start, "inbound", (self.pick_script(weights),)))
        # Routine outbound previews on business days.
        if not weekend:
            for contact in ("ct_lab_01", "ct_noconsent_02", "ct_pacific_06", "ct_holiday_10"):
                plan.append((_at(day, 9, 50) + timedelta(minutes=self.rng.uniform(0, 300)), "preview", (contact,)))
        if holiday:
            plan.extend(self.thanksgiving_extras(day))
        return plan

    def thanksgiving_extras(self, day: date) -> list:
        extras = []
        # Load spike: holiday callers with routine questions, 09:00-13:00.
        spike_weights = {"faq": 62, "clarify": 10, "handoff": 24, "suppress": 2, "silence": 2}
        for _ in range(80):
            start = _at(day, 9) + timedelta(minutes=self.rng.uniform(0, 240))
            extras.append((start, "spike_inbound", (self.pick_script(spike_weights),)))
        # A half-hour surge heavy on handoffs saturates the two simulated agents;
        # the queue recovers once handle times elapse.
        surge_weights = {"faq": 45, "clarify": 5, "handoff": 50}
        for _ in range(40):
            start = _at(day, 10) + timedelta(minutes=self.rng.uniform(0, 30))
            extras.append((start, "spike_inbound", (self.pick_script(surge_weights),)))
        # Monitoring tightened during the spike: liveness every 2 minutes.
        for minute in range(9 * 60, 13 * 60, 2):
            extras.append((_at(day, minute // 60, minute % 60, 20), "spike_health", ("/healthz",)))
        # Outbound previews all held by the configured holiday policy.
        for minute in range(9 * 60 + 15, 18 * 60, 30):
            for contact in ("ct_holiday_10", "ct_holiday_17", "ct_holiday_18", "ct_lab_01"):
                extras.append((_at(day, minute // 60, minute % 60, 40), "preview", (contact,)))
        return extras

    def fixture_events(self) -> list:
        """The approved outbound suite, at each fixture's own simulated time."""
        events = []
        for fixture_id, fixture in self.rt.outbound.fixtures.items():
            if fixture_id == "fx_demo_after_inbound":
                continue
            when = datetime.fromisoformat(fixture["at"])
            events.append((when, "simulate", (fixture_id,)))
        lab = datetime.fromisoformat(self.rt.outbound.fixtures["fx_approved_lab"]["at"])
        events.append((lab + timedelta(minutes=3), "replay", ("fx_approved_lab",)))
        # Kill switch drill on the 25th: engage, try a preview, release.
        events.append((_at(date(2026, 11, 25), 14, 0), "kill", (True,)))
        events.append((_at(date(2026, 11, 25), 14, 2), "preview", ("ct_lab_01",)))
        events.append((_at(date(2026, 11, 25), 14, 10), "kill", (False,)))
        # Inbound opt-out from a known synthetic contact, then the next outbound check.
        events.append((_at(date(2026, 11, 25), 10, 5), "inbound_contact",
                       (["please stop calling me about this"], "ct_demo_16")))
        events.append((_at(date(2026, 11, 25), 10, 20), "preview", ("ct_demo_16",)))
        return events

    # ---------------------------------------------------------------- run --
    def run(self) -> Path:
        events = self.fixture_events()
        day = FIRST_DAY
        while day <= LAST_DAY:
            events.extend(self.day_plan(day))
            day += timedelta(days=1)
        events.sort(key=lambda item: item[0])
        approved_key = "gen-approved-lab-0001"
        for when, kind, args in events:
            self.clock.advance_to(when)
            if kind in ("health", "spike_health"):
                if kind == "spike_health":
                    with bind(sim_load="thanksgiving_spike", simulated=True):
                        self.call("GET", args[0])
                else:
                    self.call("GET", args[0])
            elif kind == "inbound":
                self.inbound(args[0])
            elif kind == "spike_inbound":
                self.clock.load_factor = 2.5
                with bind(sim_load="thanksgiving_spike", simulated=True):
                    self.inbound(args[0])
                self.clock.load_factor = 1.0
            elif kind == "inbound_contact":
                self.inbound(args[0], args[1])
            elif kind == "preview":
                self.preview(args[0])
            elif kind == "simulate":
                self.simulate(args[0], approved_key if args[0] == "fx_approved_lab" else None)
            elif kind == "replay":
                self.simulate(args[0], approved_key)
            elif kind == "kill":
                self.call("POST", "/v1/admin/kill-switch", {"engaged": args[0]})
        self.rt.close()
        return self.out


def generate(out: Path = DEFAULT_OUT, seed: int = SEED) -> Path:
    return Generator(out, seed).run()
