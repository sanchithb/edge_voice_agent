# Data sources

The core demo runs entirely on project-authored fixtures. Nothing below is
required to run it.

| Source | Intended use here | Provenance and access terms | Known limitations | What this repo actually used |
|---|---|---|---|---|
| **CFPB Consumer Complaint Database**: [database](https://www.consumerfinance.gov/data-research/consumer-complaints/), [2026 product/issue options](https://files.consumerfinance.gov/f/documents/cfpb_consumer-complaint-form-product-issue-options_2026.pdf) | Use the debt-collection *issue and sub-issue taxonomy* to check intent and escalation coverage. | Public US-government data. Complaints are consumer-reported and published after company response; narratives appear only with consumer opt-in and are scrubbed. | These are **reported experiences**, not verified facts, and the sample is skewed toward people who complain. Issue wording changes over time (the 2026 options document lists sub-issues under "Attempts to collect debt not owed": debt belongs to someone else, identity theft, already paid, discharged in bankruptcy). The CFPB's FDCPA annual report says "debt not owed" has been the leading issue since 2013. | **Only the category names**, as themes. Each theme maps to an intent: not owed → `dispute`; identity theft → `identity_theft`; communication tactics and frequent calls → `opt_out`; third-party disclosure → `wrong_party` handling; threatened legal action → `legal`; written notification → `faq_notice`/`faq_validation`. No narratives, complaint IDs, company data or attachments were downloaded or copied. Answer text comes from regulations and agency pages, not complaints. |
| **Mozilla Common Voice (English)**: [datasets](https://commonvoice.mozilla.org/en/datasets), [cv-dataset](https://github.com/common-voice/cv-dataset) | Spot-check ASR on varied real voices and accents. | Historically CC0. Since late 2025, new releases are distributed through Mozilla Data Collective, which needs an account and acceptance of its terms; the terms also forbid trying to identify speakers. | Read speech, mostly from close microphones, so it is a weak proxy for 8 kHz phone calls with crosstalk. | **Not downloaded.** It requires an account, and the terms must be accepted by a person. Setup: create an MDC account, download the English test split, convert clips to 16 kHz mono WAV, and write a manifest in the `var/audio/manifest.json` format (`id`, `text`, `audio_ms`). Then `edgecall bench --manifest <that>`. |
| **LibriSpeech**: [openslr.org/12](https://www.openslr.org/12) | ASR spot checks (`test-clean`, `test-other`). | CC BY 4.0, from LibriVox audiobooks. | Read audiobook speech at 16 kHz. Even less like a phone call than Common Voice. | **Not used in this run.** Same manifest path as above. `test-clean` is about 346 MB. Attribution is required if any of it is redistributed (don't commit it). |
| **Google Speech Commands**: [TF datasets / paper](https://arxiv.org/abs/1804.03209) | Optional keyword, silence and background-noise experiments. | CC BY 4.0. | One-second single words. Useless for multiword opt-outs, which is why the project's own set contains them. | **Not used.** The VAD and noise tests use the authored set with seeded synthetic noise instead. |
| **Project-authored turns and audio**: `data/dialogue/turns.jsonl`, `tools/author_turns.py`, `tools/make_test_audio.py` | Labelled regression set for intent, action and safety. | Written for this repo (MIT). Audio is synthesized locally and git-ignored. | 136 turns from one author. The rules were written by the same person who wrote the train split, so **train-split scores are optimistic by construction**; read the test split. Synthetic TTS speech is clean, slow and accent-free. | Everything. 45 paraphrase groups, 18 of them held out whole as the test split (54 turns). Coverage includes ambiguity, negation, wrong party, sensitive requests, silence, unsupported language and noise markers. Test audio uses a different TTS voice (Zira) from the train speaker (David), so speakers never cross splits. Audio variants: clean, noisy (10 dB SNR, seeded), and telephony (8 kHz G.711 mu-law). |

## Is there a reusable public dataset of real debt-collection calls?

I didn't find one. What exists:

* **CallCenterEN** ([arXiv 2507.02958](https://arxiv.org/abs/2507.02958)): about 91.7k
  English call-center transcripts with PII redaction. The license is **CC BY-NC 4.0**
  (non-commercial), and the audio is **not** released. The paper does not make
  clear whether any calls are collections calls. Usable for research and
  non-commercial evaluation only, so it is a poor fit for a vendor demo.
* **LDC telephone corpora** (Switchboard, Fisher, CALLHOME): real
  telephone speech under the LDC user agreement (paid or membership). Not
  collections calls.
* **NCSU robocall audio dataset** ([GitHub](https://github.com/wspr-ncsu/robocall-audio-dataset)):
  FTC-sourced robocall recordings (data public domain, docs CC BY-ND). These are
  fraud and robocall audio, not collector conversations, but they could be a
  source of "suspicious call" examples.
* Commercial "call center datasets" from data vendors publish no license terms
  in their listings.

Conclusion: real collections audio would have to come from a contact center's own
recordings, under its consent and retention policy. That is a decision for the
pilot, not a download.

## How to report results from these sets

`edgecall eval` prints the split, row count and source (text or ASR transcripts),
and labels the set as "tiny synthetic regression set; not an accuracy estimate
for real calls." The per-scenario safety-miss list is the part to act on.
