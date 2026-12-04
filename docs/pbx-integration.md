# Proposed PBX / SIP integration

**Status: planned. Nothing here is implemented or tested against a real PBX.**
It shows where a Vaspian-style hosted PBX or contact-center platform would
connect to this box. Vaspian publicly offers call recording, speech analytics and
outbound contact-center (predictive dialing, campaigns, CRM integrations)
products ([vaspian.com/solutions](https://vaspian.com/solutions/),
[outbound](https://vaspian.com/solutions/outbound-call-center-solutions/)). Any
real interface would be whatever that platform exposes. The names below are
generic.

```
            PSTN / carrier                      Contact-center PBX (proposed)              Raspberry Pi 5 (edgecall)
   caller ─────────────── SIP trunk ───────► [ IVR / queue ] ──(1) SIP INVITE / media ─► SipMediaAdapter (planned)
                                                  │                 G.711 μ-law 8 kHz         │ decode_telephony(): μ-law → PCM16,
                                                  │                                           │ 8 → 16 kHz   (audio/pcm.py)
                                                  │                                           ▼
                                                  │                                   VAD → streaming ASR → screen →
                                                  │                                   intent → policy → cached prompt WAV
                                                  │                                           │ (same path as POST .../turns)
                                                  │ ◄────────(2) RTP prompt audio ────────────┘ (re-encode 16 k → 8 k μ-law)
                                                  │
                                                  │ ◄──(3) transfer: REFER / API "move to queue" + handoff packet
                                                  ▼     {reason_code, clarify_count, direction}   (no transcript)
                                            [ agent queue ] ──► human agent (verifies identity)

   Outbound:  campaign scheduler ──► POST /v1/outbound/preview (policy, reason codes)
                                 └─► dispatch: policy recheck ──(4) origination request ──► PBX dialer API
                                                                   (SipDialer.originate, planned)
```

| # | Seam | In this repo today | What a real adapter does |
|---|---|---|---|
| 1 | Inbound media | `POST /v1/sessions/{id}/turns/audio` takes a whole WAV (16 kHz PCM or 8 kHz μ-law) | Terminates SIP/RTP (or a platform media-fork WebSocket) and pushes 20 ms frames into the same `Segmenter` + Vosk stream. `BoundedAudioQueue` caps buffered audio. |
| 2 | Prompt audio | Cached template WAVs at 16 kHz | Pre-render the cache at 8 kHz μ-law (or resample on the way out) and stream over RTP. Barge-in would stop playback on VAD onset. |
| 3 | Human transfer | `HandoffQueue` simulates agents and waiting slots | A blind or attended transfer via SIP REFER or the platform's queue API. The handoff packet travels as SIP headers or a CRM screen-pop, never as a transcript. |
| 4 | Outbound origination | `FakeDialer.originate` | `SipDialer.originate` calls the PBX dialer API with an authorized caller ID, **after** the dispatch-time policy recheck. The idempotency key goes with the request. |

Not addressed here: SRTP/TLS, NAT, codec negotiation beyond G.711, DTMF,
answering-machine detection (and its error rate, which matters because voicemail
is disabled), call recording, and failover when the Pi is down (the PBX should
route to a human queue by default).
