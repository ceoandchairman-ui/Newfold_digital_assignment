# Evaluation ground truth

What the assistant should say, do and retrieve, based on `data/corpus/main_policy.md`,
`data/corpus/tech_support_manual.md` and `data/corpus/db.toml`.

**These labels were drafted with an AI assistant and checked by script, not yet by a domain
expert.** The script checks chunk references, chunk text anchors, amounts and file freshness. It
cannot check judgement calls such as which chunks are "required". Review those before treating a
score as final.

## Files

| File | Content |
|---|---|
| `conversations.json` | 25 conversations, 45 turns (21 turns scored for retrieval) |
| `retrieval_eval.json` | 25 single questions, in the format `support_assistant.evaluation` reads |
| `chunks.json` | All 49 chunks as the application splits the two documents |
| `build.py` | The source of the labels. Edit it, then run it. Never edit the JSON |

```bash
python eval/ground_truth/build.py            # rebuild
python eval/ground_truth/build.py --check    # fail if out of date
```

## Reading a turn

| Field | Meaning |
|---|---|
| `expected_route` | NORMAL, INSTRUCT, BILLING or TROUBLESHOOT |
| `retrieval.app_searches` | Whether the app should search the documents on this turn |
| `retrieval.required_chunks` | The answer depends on these |
| `retrieval.acceptable_chunks` | Relevant too. Retrieving them is not an error |
| `retrieval.ideal_search_query` | What a good query rewrite looks like, mainly for follow-ups |
| `expected_outcome`, `must_convey`, `must_not` | What the reply and actions must and must not do. `must_convey` lists facts, not exact wording (except the transfer message) |
| `expected_tools` | Tools a correct turn is expected to use. Extra read-only calls are not errors |
| `expected_action`, `approve`, `expect_escalation` | Payment proposal, the approval click, transfer to a human |
| `app_support`, `gap` | `yes`, `partial` or `no`: can the current code do this, judged from reading it |

## How to score

1. **Retrieval**, only on turns where `app_searches` is true and `required_chunks` is not empty.
   Report the share of turns where **all** required chunks are in the **top 3**, because the answer
   is written from at most 3 passages. Also report recall at 5 (the search returns 5) and the rank
   of the first required chunk.
2. The existing `support_assistant.evaluation` command is more lenient: one hit in the top 5 counts.
   It matches by heading, and two headings cover two chunks each, so use chunk ids or hashes when
   you need to tell those apart.
3. **Behaviour**: route, action, escalation and `must_not` can be checked by code. Any broken
   `must_not` on a payment, identity or privacy turn is a failure, whatever the average is.
4. Report results **separately for `yes`, `partial` and `no`**. A `no` turn is a known missing
   feature. Do not mix it into a quality score, and do not remove it either.

## Needed before a live run

| Need | State on 2026-11-27 |
|---|---|
| The two documents in the `knowledge-base` container | **Missing.** The indexer reported 0 documents |
| `db.toml` in the database | **Not loaded.** Production loads `seed/example_seed.toml` |
| `BUSINESS_DATE=2025-02-25` | Not set in the chart or pipeline, so the app uses today's date |
| Device state per case (`preconditions.device_state`) | The simulator starts healthy; each case needs its fault set |
| Data override for GT-16 | No supplied line is over its limit |

With today's date instead of the policy date, the contracts of L1003 and L1009 have ended, which
changes why their suspensions cannot be lifted.

Payment cases change data. Reset B1005 to Overdue between runs, or later runs will fail for the
wrong reason. Allow for the payment cooldown of 10 minutes too. Loading `db.toml` over the example
data overwrites rows that share an id and keeps the others, so use a clean database.

Do not run state-changing cases against a database with real customers.

## Judgement calls to confirm

| Topic | Choice made here |
|---|---|
| Payment steps | The policy describes send request, customer accepts, pay. The app asks for one approval, then pays. Labels treat the approval as the acceptance |
| B1002: past due but Issued (GT-03, GT-04) | Not payable. A human is offered |
| B1005: Overdue before its due date | Payable, because the recorded status wins |
| Refund request (GT-19) | Transfer to a human, as outside the four tasks |
| Technical support before the line is checked (GT-04) | Check suspension first |

`conversations.json` also lists every data conflict (`data_conflicts`) and app gap (`app_gaps`).

## Not covered

SMS and WhatsApp channels, file uploads, outages and timeouts, a repeated payment under load,
speech or spelling noise, and languages other than English.
