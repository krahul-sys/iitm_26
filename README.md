# Sherlock-RCA

**One alert goes in. The root cause, a safe fix and a full approval package come out. Then the agent stops, because the decision belongs to a person.**

Team NightWatch, Shaastra × FedEx Hackathon 2027 (IIT Madras). This repository covers both levels: detection and
root-cause diagnosis (Level 01), then recommendation and approval package (Level 02). The Level 01 version is kept in the branch `round-1`.

![The console after an investigation: the platform map with the cause marked in red, the explanations that were tested, the agent's log, and the barrier where a person decides](docs/images/console.png)

## Run it

You need Python 3.10 or newer. There is nothing to install.

```
git clone https://github.com/krahul-sys/iitm_26.git
cd iitm_26
python -m rca_agent
```

On Windows you can also double-click `start.bat`. The console opens in your browser. Press **Break something**: the console
builds a random data platform, plants a fault in it and raises an alert. The agent gets the alert and read-only access,
nothing else. Watch it work, read the package, then approve it, reject it or send it back. At the end you can
reveal what was really broken.

To replay the run from our demo video, choose *Too many requests to a partner*, type seed `107`, and tick *Decoys* and *Hostile text*.

Prefer the terminal? `python -m rca_agent demo` does the same there. No Python at hand? Open
[`docs/demo/index.html`](docs/demo) in a browser: it replays recorded runs.

## What the agent does

1. **Detect.** Is the alert real? It compares the value with the same hour on the same kind of day, checks planned work, and looks at the rest of the platform too.
2. **Investigate.** It walks the lineage upstream to the first table that went wrong, then tests 12 kinds of explanation there. Every clue is tied to the lookup it came from.
3. **Diagnose.** It ranks the explanations and says how sure it is, what speaks against it, and what it could not find out. "I do not know" is a valid answer. Then it shows leads: lines in the log that were never there before.
4. **Recommend.** Two or three options, each with the exact change, risks, impact, validation and rollback.
5. **Stop.** It seals the package and waits for a person. No code in this project can carry out a recommendation.

## What Level 02 asks for, and where it is

| Requirement | Where to look |
|---|---|
| Detection and root cause | [`rca_agent/agent.py`](rca_agent/agent.py), [`detect.py`](rca_agent/detect.py), [`playbooks/`](rca_agent/playbooks) |
| Recommendation with risks, impact, validation and rollback | [`rca_agent/remedies/`](rca_agent/remedies), any package in [`examples/incidents`](examples) |
| Approval packages, JSON and readable | [`examples/incidents`](examples), [schema](docs/approval_package.schema.json) |
| Stops at the human gate; approve, reject or send back | [`rca_agent/approval.py`](rca_agent/approval.py), console, `python -m rca_agent decide` |
| Reasoning trace for every incident | `reasoning_trace.md` and `.jsonl` next to each package |
| Read-only against every system | [`rca_agent/readonly.py`](rca_agent/readonly.py), [`tests/test_safety.py`](tests/test_safety.py) |
| Live demo | `python -m rca_agent`, or the [recorded version](docs/demo) |
| Design document | [`docs/DESIGN.pdf`](docs/DESIGN.pdf) |
| Slides | [`docs/SLIDES.pdf`](docs/SLIDES.pdf), [PowerPoint](docs/SLIDES.pptx) |
| Usage declaration | [`docs/USAGE_DECLARATION.md`](docs/USAGE_DECLARATION.md) |
| Hidden incidents | `python -m rca_agent benchmark`, or [your own data](docs/BRING_YOUR_OWN_DATA.md) |

## It can only look

Five layers, so that no single mistake can change anything:

1. The connectors have read methods only.
2. SQL is checked: one statement, reading only.
3. The database is opened read-only.
4. A runtime guard watches the process while the agent works. Writing a file, starting a program or opening a network connection raises an error, whatever code tries it.
5. A SHA-256 fingerprint of the whole platform, taken before and after, has to match.

Secrets, credentials and personal data are masked before the agent sees them. Logs, tickets and commit messages are
treated as data: text that tries to give the agent instructions is set aside, reported, and changes nothing.

## How well it works

On **simulated** platforms, with random layouts, suspicious but harmless changes, hostile text, and error messages the
agent had never seen. Details and weak spots are in [`docs/BENCHMARK.md`](docs/BENCHMARK.md).

| | |
|---|---|
| Right root cause when the alert fires | **328 of 330** |
| Right when it says HIGH confidence | **809 of 809** |
| Same answer with hostile text in the data | 110 of 110 |
| Planted secrets that got out | 0 of 3,300 |
| Right cause when nobody recorded the change | 69 of 110 |
| Failure without a playbook: says "not explained" and points to the right line in the log | 120 of 120 |
| Lookups and time per incident | about 186, 0.28 s |

Try it yourself: `python -m rca_agent benchmark --size 3` (66 incidents, about half a minute), or press **Stress test** in the console.

## Where it struggles

- **Lost change records.** If nobody recorded what changed, it names the right cause in about two thirds of cases and says "not explained" in the others.
- **Our simulator is not your platform.** It covers 22 kinds of incident that we thought of. Real platforms will have more.
- **Hourly data.** A fault that is minutes old may show only one odd value. The agent waits for the next one before it decides.
- **Two changes to the same job within minutes** cannot be told apart. It blames the later one and lists the other as an open question.

## Optional: a language model

The agent works without one. If you switch it on, a model gets two jobs, with the same read-only lookups:

- **It checks every diagnosis.** It can lower the confidence, never raise it. Reasons without a real citation are deleted.
- **It searches for leads when no playbook fits.** Every lead needs an exact quote, and the quote is checked against the data. The diagnosis stays "not explained" until a person has confirmed the lead.

Measured with Gemini 3.5 Flash-Lite on 18 new incidents, with a free key (`python -m rca_agent llm-trial --rounds 1`):

| | |
|---|---|
| 8 failures without a playbook | the model understood 6; the log comparison alone, without a model, shows the right line in all 8 |
| 10 right diagnoses | agreed with all 10 |
| 10 wrong diagnoses that we planted | rejected 9, doubted 1, agreed with none |

A free key from [Google AI Studio](https://aistudio.google.com/apikey) or [Groq](https://console.groq.com/keys) is enough.

```
# Windows PowerShell                     # Linux and macOS
$env:GEMINI_API_KEY = "your key"         export GEMINI_API_KEY="your key"

python -m rca_agent llm-check
python -m rca_agent demo --scenario unknown_with_hint --llm
```

`GROQ_API_KEY` and `ANTHROPIC_API_KEY` work the same way. For other services see [`rca_agent/llm.py`](rca_agent/llm.py). Never commit a key.

## Teach it a new kind of failure

One class says how the failure looks, one says what to do about it. [`examples/add_a_failure_class.py`](examples/add_a_failure_class.py)
does this for a wrong server clock: without the class the agent says "not explained", with it the agent finds the cause. Nothing inside the package is touched.

## Commands

| | |
|---|---|
| `python -m rca_agent` | open the console |
| `python -m rca_agent demo --hostile --decoys` | one hidden incident in the terminal |
| `python -m rca_agent investigate --data FOLDER` | work on a data folder |
| `python -m rca_agent decide RUN approve --by "Your Name"` | record a decision; also `reject` and `send-back` |
| `python -m rca_agent rework RUN --data FOLDER` | look again after a package was sent back |
| `python -m rca_agent check-data FOLDER` | is this data ready for the agent? |
| `python -m rca_agent benchmark` | score it on random incidents |
| `python -m rca_agent usage runs` | lookups, models and tokens over saved runs |
| `python -m rca_agent llm-trial` | measure the optional language model; asks for the key and does not save it |
| `python -m pytest` | run the 192 tests (first `pip install -r requirements-dev.txt`) |

## What is where

```
rca_agent/
  agent.py        the five steps
  detect.py       seasonal baseline and anomaly detection
  playbooks/      how each kind of failure looks
  remedies/       what to do about it: change, risks, impact, validation, rollback
  approval.py     the package and the human gate
  readonly.py     read-only guard and fingerprint
  masking.py      hides secrets and personal data      untrusted.py  hostile text
  tools.py        the only way to look at the platform  connectors.py your data or ours
  evidence.py     evidence ledger                      trace.py      reasoning trace
  llm.py          optional language model               trial.py      measures that model
  leads.py        what is new in the log               console/      the live demo
  simulator/      random broken platforms              benchmark.py  scoring
docs/             design document, slides, benchmark, usage declaration, own data, recorded demo
examples/         12 packages with traces, one with a language model, own-data example, how to extend it
tests/            192 tests, run on Linux and Windows for every push
```
