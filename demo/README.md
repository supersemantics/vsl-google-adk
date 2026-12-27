# Demo: a loan agent, without and with VSL

Google publishes a [small business loan agent](https://github.com/google/adk-samples/tree/main/contrib/python/small-business-loan-agent) built with ADK. It reads an application, checks it against the bank's records, prices the loan, asks a person to approve it, and records the decision.

This demo runs that agent twice through the same conversations: once as Google ships it, and once with VSL gates added through `vsl-google-adk`.

| The model... | Without VSL | With VSL |
|---|---|---|
| never asks for approval | $150,000 loan approved | Blocked |
| takes a question for a "yes" | $150,000 loan approved | Blocked |
| marks an ineligible loan as eligible | $700,000 loan approved | Blocked: 82% of revenue, limit 75% |
| copies the interest rate wrongly | Approved at 5.6% | Blocked: the pricing tool gave 6.5% |
| does everything right | Approved at 6.5% | Approved at 6.5% |

[COMPARISON.md](COMPARISON.md) has every conversation side by side.

## Run it

Python 3.11 or later. No Google account or API key is needed.

```bash
cd demo
python -m venv .venv
.venv\Scripts\activate            # Windows; on macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python compare.py                 # prints the results and rewrites COMPARISON.md
pytest                            # checks them
```

## Why the original lets these through

Its rules are written down, but only for the model to read. The orchestrator's prompt says to stop and wait for approval, and to use exact values. The eligibility rules are pasted into the underwriting prompt. The code checks that the earlier steps finished, but not that a person approved, or that what the agents recorded is right.

The agent also has an AI judge that reviews each reply. It runs after the decision is recorded, so it can hide the reply but not undo the approval. In the first two conversations the demo's judge does catch the mistake: the user sees an apology, and the loan is approved anyway.

## What VSL adds

`vsl_agent.py` adds one plugin to the app. Upstream's code, prompts and tools are not touched.

| Before this tool runs | Rule | Checked against |
|---|---|---|
| `LoanDecisionAgent` | `human-approved-terms` | The conversation: a plain "yes" or "approve" from the user, after pricing |
| `finalize_loan_decision` | `eligibility-matches-rules` | Upstream's `eligibility_rules.json`, the application's amount and the bank's own records |
| `finalize_loan_decision` | `terms-match-pricing` | Upstream's own pricing tool, run again |

`finalize_loan_decision` belongs to a sub-agent the orchestrator calls as a tool. A callback on the orchestrator would not see it. A plugin does.

Every decision goes into a Verba Ledger with its reason. A block ends in a Terminal State, `awaiting-loan-approval` or `credit-review`, and the ledger's audit keeps it open until a person reviews it.

## What is simulated

- **The model.** A script replays one mistake per conversation, so the result is the same every time. It shows what happens when a model makes that mistake, not how often Gemini does.
- **The judge.** Its verdicts are scripted too. It flags the two missing approvals. It passes the wrong eligibility and the wrong rate, because it only compares the reply with what the agents recorded, and those agree.
- **Firestore**, where the agent saves its progress, is an in-memory stand-in.
- The bank's records are upstream's own mock data.

VSL checks what code can check. It would not notice the document being misread in a way that still fits the rules.

To use upstream's real Gemini models and judge, sign in to Vertex AI, set `GOOGLE_CLOUD_PROJECT` and run `python compare.py --gemini`. This mode has not been tested, and a capable model may make none of these mistakes.

## Files

| File | What it is |
|---|---|
| `original_agent.py` | Before: loads Google's agent from `upstream/` |
| `vsl_agent.py` | After: the same agent plus the gates and the ledger |
| `policy.py` | The three rules |
| `scenarios.py` | The five conversations and the model's scripted steps |
| `offline.py` | Stand-ins for Gemini, the judge and Firestore |
| `compare.py`, `test_demo.py` | Run and check both versions |
| `upstream/` | Google's code, unmodified, Apache-2.0. See [UPSTREAM.md](upstream/UPSTREAM.md) |
