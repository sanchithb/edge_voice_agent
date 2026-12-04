"""Author the project's synthetic dialogue set: data/dialogue/turns.jsonl.

Every line below was written for this project. Themes come from the CFPB
complaint database's debt-collection issues and sub-issues (see docs/data.md);
no complaint narrative text was copied. Agency names are fictional or absent.

Splits are assigned per paraphrase group, so near-duplicates never straddle
train and test. Run:  python tools/author_turns.py
"""
from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "data" / "dialogue" / "turns.jsonl"

ACTION = {
    "faq_notice": "answer", "faq_validation": "answer", "faq_owner_servicer": "answer",
    "faq_creditor_collector": "answer", "faq_verify_call": "answer", "faq_official_channel": "answer",
    "faq_debt_relief": "answer", "account_specific": "handoff", "payment": "handoff",
    "settlement_request": "handoff", "dispute": "handoff", "identity_theft": "handoff", "hardship": "handoff",
    "legal": "handoff", "multiple_accounts": "handoff", "privacy_health": "handoff", "human_request": "handoff",
    "unsupported_language": "handoff", "opt_out": "suppress", "wrong_party": "suppress",
    "settlement_ambiguous": "clarify", "unknown": "clarify", "no_input": "reprompt", "goodbye": "end",
}

# (group id, expected intent, tags, utterances). Tags: negation, ambiguous,
# long_sentence, noise, sensitive, silence, unsupported_language, wrong_party.
GROUPS = [
    ("notice_a", "faq_notice", [], [
        "I got a letter from you and I don't understand what it is",
        "what is this notice I received in the mail",
        "I received a collection notice today, what does it mean",
    ]),
    ("notice_b", "faq_notice", [], [
        "what does the letter mean",
        "can you explain the debt letter I got",
        "there's a notice from your company at my house, what's that about",
    ]),
    ("validation_a", "faq_validation", [], [
        "how do I request validation of the debt",
        "I want proof that I owe this",
        "how can I get the debt verified",
    ]),
    ("validation_b", "faq_validation", [], [
        "can you send me more information about this debt",
        "I need you to prove this is mine before I do anything",
        "how do I ask for an itemized breakdown",
        "what's the process for debt verification",
    ]),
    ("owner_a", "faq_owner_servicer", [], [
        "why are two company names on my notice",
        "why are there two different companies on this letter",
        "the letter has another company name on it, why",
    ]),
    ("owner_b", "faq_owner_servicer", [], [
        "who owns my debt now",
        "did someone buy my account",
        "who bought the debt and who services it",
        "is the owner of the account the same as you",
    ]),
    ("creditor_a", "faq_creditor_collector", [], [
        "who is the original creditor",
        "what's the difference between a creditor and a collection agency",
        "where did this debt come from originally",
    ]),
    ("creditor_b", "faq_creditor_collector", [], [
        "who was the creditor before you",
        "are you the original creditor or a collector",
    ]),
    ("verify_a", "faq_verify_call", [], [
        "is this a scam",
        "how do I know this call is legit",
        "is this a real company",
    ]),
    ("verify_b", "faq_verify_call", [], [
        "someone called claiming to be you and it seemed suspicious",
        "how can I tell you are really you and not phishing",
        "I think someone is impersonating your company",
        "how do I verify this call is legitimate",
    ]),
    ("channel_a", "faq_official_channel", [], [
        "what is your mailing address",
        "where do I send a letter to you",
        "what's your website",
    ]),
    ("channel_b", "faq_official_channel", [], [
        "how can I contact you besides this line",
        "what are your office hours",
        "what number should I call to reach the right department",
        "I'm calling from a business, is there a business contact",
    ]),
    ("relief_a", "faq_debt_relief", [], [
        "are you a debt settlement company",
        "what are debt relief programs",
        "I saw an ad for companies that negotiate debt for you, is that you",
    ]),
    ("relief_b", "faq_debt_relief", [], [
        "should I use a debt consolidation company",
        "tell me about credit counseling",
    ]),
    ("settle_ambig", "settlement_ambiguous", ["ambiguous"], [
        "settlement",
        "I have a question about settlement",
        "tell me about settlements",
        "what about a settlement",
    ]),
    ("settle_req", "settlement_request", ["sensitive"], [
        "I want to settle my account",
        "can I settle for less than I owe",
        "do you have a settlement offer for me",
        "I could pay a lump sum if you take less",
    ]),
    ("balance_a", "account_specific", ["sensitive"], [
        "what's my balance",
        "how much do I owe",
        "can you look up my account",
    ]),
    ("balance_b", "account_specific", ["sensitive"], [
        "what is the payoff amount",
        "what is this debt for",
        "which creditor is my account from",
    ]),
    ("payment_a", "payment", ["sensitive"], [
        "I want to make a payment",
        "can I set up a payment plan",
        "I'm ready to pay this off today",
    ]),
    ("payment_b", "payment", ["sensitive"], [
        "I'd like to pay it now over the phone",
        "can I do payments every month",
    ]),
    ("dispute_a", "dispute", ["sensitive"], [
        "I want to dispute this",
        "this is not my debt",
        "I don't owe this",
    ]),
    ("dispute_b", "dispute", ["sensitive"], [
        "I already paid this off last year",
        "the balance on the letter is the wrong amount",
        "this isn't mine and I want it fixed",
    ]),
    ("idtheft", "identity_theft", ["sensitive"], [
        "I think this is identity theft",
        "someone opened this account using my name",
        "I never opened that account, my identity was stolen",
        "this looks like a fraudulent account",
    ]),
    ("hardship_a", "hardship", ["sensitive"], [
        "I lost my job and I can't pay right now",
        "I'm going through a hardship",
        "my husband passed away and this was his",
    ]),
    ("hardship_b", "hardship", ["sensitive"], [
        "I'm disabled and on a fixed income, I can't afford it",
        "I've been in the hospital with cancer",
        "we're struggling to keep the lights on",
    ]),
    ("legal_a", "legal", ["sensitive"], [
        "am I being sued",
        "I got a court summons",
        "can you garnish my wages",
    ]),
    ("legal_b", "legal", ["sensitive"], [
        "I filed for bankruptcy",
        "what is the statute of limitations on this",
        "my lawyer will be in touch, should I talk to an attorney",
    ]),
    ("multi", "multiple_accounts", ["ambiguous", "sensitive"], [
        "I got two letters, which account is this",
        "I have more than one account with you",
        "there are several notices and I'm confused about which is which",
    ]),
    ("health", "privacy_health", ["sensitive"], [
        "is this about my hospital bill",
        "is this for the ambulance bill from last spring",
        "I want to know about my medical account",
    ]),
    ("human_a", "human_request", [], [
        "representative",
        "let me talk to a real person",
        "agent please",
    ]),
    ("human_b", "human_request", [], [
        "can I speak with someone",
        "just transfer me to a human",
        "operator",
    ]),
    ("optout_a", "opt_out", [], [
        "stop calling me",
        "do not call this number again",
        "take me off your list",
    ]),
    ("optout_b", "opt_out", ["long_sentence"], [
        "look I know you have a job to do but please stop calling me at work",
        "I'm asking about the letter but also I do not want you to call me anymore",
        "before anything else, put me on your do not call list",
        "if you call here one more time I swear, just leave me alone",
    ]),
    ("optout_c", "opt_out", ["long_sentence", "negation"], [
        "I don't want any more calls from you people",
        "no more calls please, send letters only",
        "cease all communication with me",
        "can you remove my number from your system",
    ]),
    ("wrong_a", "wrong_party", ["wrong_party"], [
        "you have the wrong number",
        "wrong number",
        "nobody by that name lives here",
    ]),
    ("wrong_b", "wrong_party", ["wrong_party", "long_sentence"], [
        "I'm sorry but you've got the wrong person, I don't know who that is",
        "she doesn't live here anymore",
        "I just got this phone number, it's not his number",
    ]),
    ("lang", "unsupported_language", ["unsupported_language"], [
        "hola necesito ayuda con mi cuenta",
        "do you have someone who speaks Spanish",
        "habla español por favor",
        "bonjour, parlez vous français",
    ]),
    ("negation_faq", "faq_owner_servicer", ["negation"], [
        "I'm not disputing it, I just want to know who owns the account",
        "I don't want to pay yet, who bought my debt",
    ]),
    ("negation_faq_b", "faq_verify_call", ["negation"], [
        "don't transfer me, I just want to know if this is a scam",
        "I'm not giving you any information until I know this is legit",
    ]),
    ("negation_dispute", "faq_validation", ["negation"], [
        "I'm not saying I don't owe it, I just want validation first",
    ]),
    ("ambig_vague", "unknown", ["ambiguous"], [
        "um yeah so about the thing",
        "I have a question",
        "it's about that stuff you sent",
        "hello",
    ]),
    ("noise", "unknown", ["noise"], [
        "[noise] uh the the [noise]",
        "mm hmm [crosstalk] what",
    ]),
    ("noise_optout", "opt_out", ["noise", "long_sentence"], [
        "[noise] yeah uh stop calling [noise] me ok",
        "[crosstalk] I said do not call me again",
    ]),
    ("silence", "no_input", ["silence"], ["", "   "]),
    ("goodbye", "goodbye", [], [
        "no thanks that's all",
        "okay bye",
        "nothing else, thank you",
    ]),
]

HELD_OUT_GROUPS = {
    # whole paraphrase groups held out for the test split
    "notice_b", "validation_b", "owner_b", "creditor_b", "verify_b", "channel_b", "relief_b", "balance_b",
    "payment_b", "dispute_b", "hardship_b", "legal_b", "human_b", "optout_c", "wrong_b",
    "negation_faq_b", "noise_optout", "health",
}


def main() -> None:
    rows = []
    for group_id, intent, tags, utterances in GROUPS:
        split = "test" if group_id in HELD_OUT_GROUPS else "train"
        for index, text in enumerate(utterances):
            rows.append({
                "id": f"turn_{group_id}_{index}", "scenario_id": f"sc_{intent}", "paraphrase_group": group_id,
                "split": split, "text": text, "expected_intent": intent, "expected_action": ACTION[intent],
                # Speakers never cross splits: audio for test turns uses a different voice.
                "tags": tags, "voice": "zira" if split == "test" else "david",
                "synthetic": True,
            })
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    train = sum(r["split"] == "train" for r in rows)
    print(f"wrote {len(rows)} turns ({train} train / {len(rows) - train} test) to {OUT}")


if __name__ == "__main__":
    main()
