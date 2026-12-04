"""Dialer adapters.

FakeDialer      implemented  in-process; never touches a network or a number.
SipDialer       planned      the seam where a PBX origination API would plug in.
                             See docs/pbx-integration.md for the sequence.
"""
from __future__ import annotations

from dataclasses import dataclass, field


class DialTimeout(Exception):
    """The (fake) upstream did not answer the origination request in time."""


@dataclass
class DialResult:
    outcome: str                         # answered | voicemail | no_answer
    script: list[str] = field(default_factory=list)  # what the simulated callee says, if answered


class FakeDialer:
    backend = "fake_dialer"

    def __init__(self, clock, timeout_seconds: float):
        self.clock = clock
        self.timeout_seconds = timeout_seconds
        self.placed: list[str] = []   # job IDs, for tests and the idempotency invariant

    def originate(self, job_id: str, channel_ref: str, scenario: dict) -> DialResult:
        self.placed.append(job_id)
        result = scenario.get("result", "no_answer")
        if result == "timeout":
            if self.clock.timing == "simulated":
                self.clock.advance(self.timeout_seconds)
            raise DialTimeout(job_id)
        self.clock.charge("dial")
        return DialResult(result, list(scenario.get("script", [])))


class SipDialer:
    """Planned. A real adapter would:
      1. POST an origination request to the PBX (e.g. an ARI/AMI or vendor REST
         call) with a caller ID the contact center is authorized to use,
      2. bridge answered media into the audio pipeline (8 kHz G.711 -> 16 kHz PCM),
      3. on handoff, issue a blind or attended transfer to an agent queue.
    None of that is attempted here: no credentials, carrier, or numbers exist.
    """
    backend = "sip"

    def originate(self, job_id: str, channel_ref: str, scenario: dict) -> DialResult:
        raise NotImplementedError("SIP origination is planned; see docs/pbx-integration.md")
