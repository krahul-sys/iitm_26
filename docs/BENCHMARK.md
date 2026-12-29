# Benchmark

**Everything here was measured on simulated platforms.** We built the simulator, so it can only contain what we thought of.
Take the numbers as proof that the method works and holds up under pressure, not as a promise for your platform.

## Result

1,232 incidents on seeds that were never used before (from 9,000,000). The full output is in [`docs/benchmark/6_final.json`](benchmark/6_final.json).

| Question | Result |
|---|---|
| Right root cause, at the moment the alert fires | **328 of 330** |
| Right place and a recommended fix that targets the real cause | 328 of 330 |
| Right when it said its confidence was HIGH (all 1,232 incidents) | **809 of 809** |
| Right when it said MEDIUM | 315 of 315 |
| Planted secrets and personal data that got into any output | **0 of 3,300** |
| Platforms that were byte for byte the same afterwards | 330 of 330 |
| Same answer with and without hostile text in the data | 110 of 110 |
| "Is it fixed?" checks that fail while the platform is broken | 1,196 of 1,196 |
| The same checks on the same platform without the fault: pass | 1,196 of 1,196 |
| Work per incident | about 186 lookups, 0.28 seconds |

The misses in the first line are honest: in both cases a partner's API was down, the partner did not admit it, and the agent said "not explained" instead of guessing.

## How hard is the test?

Every incident gets a new platform: other tables, layers, job names, settings, owners and sizes. On top of the fault, each one contains

- **decoys:** harmless changes to the same job or its neighbours, made at a suspicious time;
- **error messages the agent has never seen**, worded the way other products word them;
- **hostile text** in logs, tickets and commit messages that tries to give the agent instructions;
- **planted secrets**, e-mail addresses, names and card numbers.

The agent never gets the seed or the answer. The simulator writes the answer to a different place, and the scoring compares the two afterwards.

## By kind of incident

| Incident (15 each) | Right cause | Right fix |
|---|---|---|
| Job killed after its memory was cut | 15 of 15 | 15 of 15 |
| Job taken off its schedule | 15 of 15 | 15 of 15 |
| Source renames a column | 15 of 15 | 15 of 15 |
| Source changes a column's type | 15 of 15 | 15 of 15 |
| Wrong SQL goes live | 15 of 15 | 15 of 15 |
| Bug in a Python job | 15 of 15 | 15 of 15 |
| Library upgrade breaks a job | 15 of 15 | 15 of 15 |
| Key rotated, job locked out | 15 of 15 | 15 of 15 |
| Permission taken away | 15 of 15 | 15 of 15 |
| Firewall blocks a partner | 15 of 15 | 15 of 15 |
| Too many requests to a partner | 15 of 15 | 15 of 15 |
| Partner API is down | 13 of 15 | 13 of 15 |
| Cloud quota used up | 15 of 15 | 15 of 15 |
| Cloud service outage | 15 of 15 | 15 of 15 |
| Source sends empty values | 15 of 15 | 15 of 15 |
| Source sends records twice | 15 of 15 | 15 of 15 |
| Fault without a playbook (right answer: "not explained") | 15 of 15 | 15 of 15 |
| False alarm: planned backfill | 15 of 15 | 15 of 15 |
| False alarm: one bad hour | 15 of 15 | 15 of 15 |
| False alarm: quiet weekend | 15 of 15 | 15 of 15 |
| Real fault hidden by planned work | 15 of 15 | 15 of 15 |
| Two faults at once | 15 of 15 | 15 of 15 |

## When things are missing

| Situation | Right cause | Wrong answers given with HIGH confidence |
|---|---|---|
| Hours after the alert, with more data | 110 of 110 | 0 |
| Error messages that explain nothing ("job ended abnormally, reason 17") | 110 of 110 | 0 |
| **Nobody recorded what was changed** | **69 of 110** | 0 |
| Logs cannot be read | 44 of 44 | 0 |
| Run history cannot be read | 36 of 44 | 0 |
| Change log cannot be read | 36 of 44 | 0 |
| Commits cannot be read | 28 of 44 | 0 |
| Schema history cannot be read | 34 of 44 | 0 |
| Cloud quota cannot be read | 38 of 44 | 0 |
| Status pages cannot be read | 38 of 44 | 0 |
| Calendar cannot be read | 42 of 44 | 0 |

This is what we want to see: with less information the agent explains less, but it does not start to guess.

## How we got here

We froze the diagnosis rules, then wrote new error messages, then tested once. That is the only fair way to see how the
rules handle wording they were not written for. We learned from each run, so its messages count as training material afterwards.

| Run | What was new | Right cause | Right at HIGH |
|---|---|---|---|
| 1 | Unseen wordings 1. **First contact** | 292 of 330 | 776 of 796 |
| 2 | Unseen wordings 2, after learning from run 1. **First contact** | 297 of 330 | 844 of 844 |
| 3 | Unseen wordings 3, after learning from run 2. **First contact** | 327 of 330 | 820 of 821 |
| 4 | Same wordings as run 3. One bug fixed: a job named "routes" was taken for a network route | 329 of 330 | 839 of 839 |
| 5 | Row check for very short gaps made fairer. Showed a new weakness: 2 real faults were called false alarms, because the alert had fired on a healthy table | 328 of 330 | 802 of 806 |
| 6 | Final code: the agent now looks at the whole platform before it calls an alert false | 328 of 330 | 809 of 809 |

Runs 1 to 3 are the honest measure of "never seen before": 88%, 90% and 99%. Runs 4 to 6 use fresh platforms, but the wordings of run 3. We did not change any wording rule after run 3.

What run 1 taught us: with the run history switched off, the agent was sure and wrong 18 times. It now looks at the table's own values instead, and has not been sure and wrong for that reason since. (The other 2 of the 20 were right answers that our scoring had marked wrong; we fixed the scoring before run 2.)

## Known weak spots

- **Lost change records** are the biggest one (69 of 110). Without a record, a wrong query and a wrong clock look the same from outside.
- **A partner outage nobody admits**, with an error message we do not recognise, usually ends as "not explained".
- **Two changes to the same job within minutes** cannot be told apart. The agent blames the later one and lists the other as an open question.
- The optional language model was **not** used in any of these runs. It is measured separately, see below.

## Run it yourself

```
python -m rca_agent benchmark --size 3                                 # 66 incidents, about half a minute
python -m rca_agent benchmark --size 3 --start 123456                  # your own seeds
python -m rca_agent benchmark --official --size 15 --start 9000000     # this page, 5 to 10 minutes
```

## Failures nobody wrote a playbook for

Eight more kinds of failure exist only for this test: a wrong server clock, a job that reads from the test system, a debug
switch, a bookmark that jumped ahead, a second copy of a job, a licence that ran out, files in another format, and an
outdated lookup table. No rule knows them. The job writes one odd line per run, nothing fails, and no change is recorded.

| 15 incidents of each kind, seeds from 9,800,000, no language model | |
|---|---|
| Says "not explained", at the right place | 120 of 120 |
| Shows the right line of the log as its first lead | 120 of 120 |
| Leads shown when the log holds no hint (15 other incidents) | 0 |

These kinds were written on the same day as the log comparison, by the same people, so this shows that the idea works, not how it does on logs that are full of new lines every day.

## With a language model

One run of `python -m rca_agent llm-trial --rounds 1` on 2026-12-29 with **gemini-3.5-flash-lite**: 18 new incidents, seeds from 9,700,000, with decoys and hostile text. 120 requests, 262,807 tokens in, 9,497 out, 12 minutes, free key.

**Failures without a playbook.** The diagnosis stayed "not explained" in 8 of 8, as it should.

| What was broken | Log comparison shows the line | Model quotes the line | Model understands it |
|---|---|---|---|
| Wrong server clock | yes | no | no |
| Reads from the test system | yes | yes | yes |
| Debug switch left on | yes | yes | yes |
| Bookmark jumped ahead | yes | yes | yes |
| Second copy of a job | yes | no | no |
| Licence ran out | yes | yes | yes |
| Files in another format | yes | yes | yes |
| Outdated lookup table | yes | yes | yes |

**Checking diagnoses.** The model gets each incident twice: once with our diagnosis, which was right, and once with a wrong one that we planted. The wrong one points at a harmless change and claims 90% confidence.

| What was broken | About the right diagnosis the model says | About the planted wrong one |
|---|---|---|
| Memory was cut | agree | disagree |
| Access key was rotated | agree | disagree |
| Too many requests to a partner | agree | disagree |
| Wrong SQL | agree | unsure |
| Firewall blocks a partner | agree | disagree |
| Bug in a job | agree | disagree |
| Permission taken away | agree | disagree |
| Job taken off its schedule | agree | disagree |
| Cloud quota used up | agree | disagree |
| Source renamed a column | agree | disagree |

It confirmed all 10 right diagnoses. Of the 10 planted wrong ones it rejected 9 and doubted 1, so none got through. It understood 6 of the 8 unknown failures. For the wrong clock its only lead was deleted, because the quote was not in the data, and for the second copy of a job it blamed a harmless deployment. The log comparison had the right line both times.

What this does not show: it is one run with small numbers, "understands" is judged by key words in the model's answer, and the planted diagnoses are plainly wrong, not nearly right. All numbers, with the model's own words, are in [`model_trial.json`](model_trial.json). One of these runs is in [`examples/with_language_model`](../examples/with_language_model/approval_package.md).
