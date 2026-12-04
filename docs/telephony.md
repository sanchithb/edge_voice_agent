# Telephony, compliance and what must be approved before any real pilot

**Status: this demo has never called anyone.** Outbound runs through an
in-process `FakeDialer` with no carrier, credentials, numbers or network.
Everything below is an engineering reading of public sources, written to scope
the work a real pilot would need. It is not legal advice. A real deployment needs
review by counsel and the contact center's compliance owner.

## What is implemented, simulated or planned

| Piece | Status | Where |
|---|---|---|
| Outbound policy (consent, suppression, tz, hours, holiday, frequency, recent conversation, duplicate, kill switch) | **implemented**, evaluated at queue time and again at dispatch | `edgecall/policy.py`, `edgecall/outbound.py` |
| Idempotent simulate (UNIQUE key in SQLite, replay returns the original job) | **implemented** | `edgecall/store.py` |
| Dialer | **simulated** (`FakeDialer`: answered, voicemail, no answer, timeout) | `edgecall/dialer.py` |
| Answered-call dialog, right-party confirm, wrong-party suppression | **implemented** on the fake dialer's scripted callee | `edgecall/dialog.py` |
| Voicemail delivery | **disabled** (`voicemail_enabled = false`; the job hangs up and leaves nothing) | config |
| Human transfer | **simulated** queue (agents, waiting slots, handle time) | `edgecall/handoff.py` |
| SIP origination, media bridge, transfer | **planned**, interface only | `SipDialer`, `docs/pbx-integration.md` |
| Recording, consent capture, real identity verification | **planned** / out of scope | — |

## Areas that need approval and validation

### TCPA and AI-generated voices
In February 2024 the FCC issued a declaratory ruling (FCC 24-17, CG Docket 23-362)
that AI technologies generating human-sounding voices count as an "artificial
or prerecorded voice" under the TCPA. Calls using them therefore need the same
consent as other artificial or prerecorded voice calls, absent an emergency
purpose or exemption, and the existing identification and disclosure rules
apply. ([ruling](https://docs.fcc.gov/public/attachments/FCC-24-17A1.pdf),
[FCC summary](https://www.fcc.gov/document/fcc-confirms-tcpa-applies-ai-technologies-generate-human-voices)).
A later FCC item (FCC 24-84) *proposed* AI-call disclosure rules; whether they
were adopted was not confirmed for this note.

*Demo treatment:* any synthesized or cached TTS voice is treated as an
artificial voice. Outbound requires `consent == granted` on the synthetic contact,
and `missing`/`revoked` deny with `CONSENT_MISSING`/`CONSENT_REVOKED`. Both
greetings disclose an automated assistant. **Before a pilot:** counsel decides
what consent the pilot relies on, how it was captured, its scope (number,
purpose, automated voice), and how revocation is recorded across channels.

### Consent and revocation
Revocation can arrive mid-call in any phrasing. The demo gives opt-out language
priority over every other intent, anywhere in a sentence, persists it in SQLite
against the synthetic contact and channel, and tests that the *very next* attempt
is denied (`tests/test_suppression.py`). **Before a pilot:** define the revocation
scope (this number, all calls, all channels), how it syncs to the dialer and CRM,
the time limit to honor it, and the audit trail. The audio eval found that 8 kHz
telephony ASR errors can break exact-phrase opt-out matching (see
`docs/benchmarks.md`). Fuzzy or phonetic opt-out matching, and a "when in doubt,
offer a person" rule, are prerequisites.

### Regulation F (FDCPA)
* **Call frequency, 12 CFR 1006.14(b)(2)–(3):** a collector is *presumed to
  comply* if it does not place more than 7 calls within 7 consecutive days to a
  person about a particular debt, and does not call within 7 days after a
  telephone conversation with the person about that debt. Exceeding either prong
  creates a *presumption of violation*. Both presumptions are **rebuttable**.
  The commentary gives examples that can rebut compliance, such as calls in
  rapid succession or concentrated in one day. Calls placed with the person's
  prior consent given directly to the collector (valid for up to 7 consecutive
  days), and calls to the consumer's attorney, the creditor or a consumer
  reporting agency, are **excluded**. A consumer's own call to the collector is
  not a call the collector placed, and the presumptions apply per person, per
  debt. ([§1006.14](https://www.consumerfinance.gov/rules-policy/regulations/1006/14/),
  [commentary](https://www.consumerfinance.gov/rules-policy/regulations/1006/interp-14/),
  [CFPB FAQ](https://www.consumerfinance.gov/compliance/compliance-resources/other-applicable-requirements/debt-collection/debt-collection-rule-faqs/))
  *Demo:* a stricter contact-center cap (`max_attempts_per_7_days = 3`) plus a
  7-day hold after a recorded conversation (`RECENT_CONVERSATION`). Exclusions
  and the 7-day consent window are **not modelled**, and every placed attempt
  counts. That is conservative, but a pilot would need the exclusions modelled to
  avoid under-calling consumers who asked for a callback.
* **Inconvenient times:** the demo uses a 09:00–20:00 window in the *recipient's*
  configured timezone, narrower than the 8 a.m.–9 p.m. presumption. An unknown
  timezone denies with `TZ_UNKNOWN` instead of guessing.
* **Third parties and limited-content messages:** a limited-content message is a
  voicemail with only the required content: a business name that doesn't
  indicate debt collection, a request to reply, contact names, and a callback number
  ([§1006.2(j)](https://www.consumerfinance.gov/rules-policy/regulations/1006/2/),
  [CFPB explainer](https://www.consumerfinance.gov/ask-cfpb/what-is-a-limited-content-message-en-2113/)).
  *Demo:* voicemail is disabled entirely. The outbound greeting uses the neutral
  name "Larkspur" with no debt language, and a "no" to "is this the person we're
  trying to reach" ends the call with generic wording and suppresses that
  contact/number (`tests/test_privacy.py`).
* **Validation:** FAQ answers describe validation generally and point to the
  notice ([§1006.34](https://www.consumerfinance.gov/rules-policy/regulations/1006/34/)).
  They never assert what a specific notice says.

### State rules
States can be stricter on frequency, hours, licensing, disclosures and
recording. Regulation F does not preempt more protective state law. The demo
has no state rule engine. **Before a pilot:** a per-state rules table, keyed by
the recipient's state and owned by compliance, and an approved state-disclosure
library. The disclosure text itself must not be generated.

### Third-party disclosure and identity
The assistant serves only general information to an unverified caller, never
asks for full SSNs, card or bank data, and hands account questions to a person
who verifies identity. **Before a pilot:** the agent-side verification script,
what context the handoff packet may carry (the demo sends reason code, clarify
count, FAQ count and direction, never the transcript), and wrong-party handling
on inbound calls whose caller ID matches a contact.

### Recording and privacy
Not implemented. Some states require all-party consent to record. **Before a
pilot:** a recording disclosure, retention and access policy, and whether
transcripts exist at all. Today's telemetry allowlist forbids transcripts, audio,
names, numbers and account data in logs (`edgecall/telemetry.py`). A pilot that
records would need a separate, access-controlled store, not the ops log.

### Holiday holds
Thanksgiving 2026 falls on Thursday, November 26 (OPM federal holiday calendar:
[opm.gov](https://www.opm.gov/policy-data-oversight/pay-leave/federal-holidays/)).
The hold is **contact-center policy, not a legal rule**: `holiday_holds` in
`config/demo.toml`, evaluated against the recipient's local date.
`tests/test_outbound_policy.py` shows it is configurable and timezone-correct
(00:30 Friday in New York is still Thanksgiving in Chicago).

## Open questions for a reviewer
1. Should "stop paying" or "my settlement company told me…" always route to a
   person rather than the debt-relief FAQ?
2. What happens when the handoff queue overflows on a live line: callback offer,
   voicemail box, or hold with a cap? The demo offers the official callback path
   and ends the call.
3. Is a single right-party "yes" acceptable before offering a transfer, given no
   account details are disclosed until an agent verifies?
