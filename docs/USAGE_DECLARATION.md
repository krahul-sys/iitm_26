# Usage declaration

Team NightWatch, Sherlock-RCA 2.0.0, Shaastra × FedEx Hackathon 2027, Level 02.

## 1. Models used while the agent runs

| | |
|---|---|
| **By default** | **None.** Detection, diagnosis, recommendation and the approval package come from rules, statistics and evidence scoring. Same input, same output. |
| **Optional (`--llm`)** | A language model checks each diagnosis: it can lower the confidence, but not raise it, change the diagnosis or touch the recommendation. If nothing explains a failure, it searches for leads, and every quote it gives is checked against the data. |

When the option is on, every package states the provider, model, number of calls, tokens in and out, settings and the
hash of the prompt (`usage.language_model` in the JSON). Supported services and defaults:

| Provider | Default model | Other models |
|---|---|---|
| Gemini | `gemini-3.5-flash-lite` | any, with `RCA_LLM_MODEL` |
| Groq | `openai/gpt-oss-120b` | any |
| Anthropic | `claude-sonnet-5-6` | any |
| OpenAI, Ollama or any OpenAI-style server | none, set `RCA_LLM_MODEL` | any |

Settings: temperature 0 (for Gemini the provider's default, as Google advises) and seed 7 where the service accepts them, low reasoning effort for Gemini, at most 4,000 output tokens per call,
and 6 lookups to check a diagnosis or 8 to search for leads. The prompts are [`reviewer.md`](../rca_agent/prompts/reviewer.md) and [`detective.md`](../rca_agent/prompts/detective.md).

**What we have tested:** one trial with `gemini-3.5-flash-lite` on 18 new simulated incidents: 120 requests, 262,807 tokens in,
9,497 tokens out, 12 minutes ([results](BENCHMARK.md#with-a-language-model)). Private values are masked before the model sees them,
and none was in the 18 packages. The key was typed in on our own computer and was not saved. Automated tests of the connection, limits and rules use a stand-in server (`tests/test_llm.py`). The benchmark
and the 12 example packages were made without a model.

## 2. Token and tool-call totals

For the 12 example packages in [`examples/incidents`](../examples/incidents). Produced by `python -m rca_agent usage examples/incidents`,
which adds up any folder of saved runs, including runs with a model.

| Package | Lookups | Language model | Model calls | Tokens in | Tokens out |
|---|---|---|---|---|---|
| PKG-ALRT-16126-r1 | 145 | none (rules only) | 0 | 0 | 0 |
| PKG-ALRT-29449-r1 | 174 | none (rules only) | 0 | 0 | 0 |
| PKG-ALRT-36534-r1 | 141 | none (rules only) | 0 | 0 | 0 |
| PKG-ALRT-45548-r1 | 202 | none (rules only) | 0 | 0 | 0 |
| PKG-ALRT-60518-r1 | 179 | none (rules only) | 0 | 0 | 0 |
| PKG-ALRT-64427-r1 | 158 | none (rules only) | 0 | 0 | 0 |
| PKG-ALRT-70158-r1 | 188 | none (rules only) | 0 | 0 | 0 |
| PKG-ALRT-70233-r1 | 177 | none (rules only) | 0 | 0 | 0 |
| PKG-ALRT-84415-r1 | 186 | none (rules only) | 0 | 0 | 0 |
| PKG-ALRT-87741-r1 | 179 | none (rules only) | 0 | 0 | 0 |
| PKG-ALRT-93828-r1 | 120 | none (rules only) | 0 | 0 | 0 |
| PKG-ALRT-94986-r1 | 168 | none (rules only) | 0 | 0 | 0 |
| **Total (12 runs)** | 2,017 |  | 0 | 0 | 0 |

## 3. External services

None by default. The agent, the simulator, the console and the tests work without an internet connection. With `--llm`
the chosen model service is the only one contacted. It receives masked evidence, never raw logs or secret values.

## 4. Software and licences

| What | Used for | Licence |
|---|---|---|
| Python 3.10 or newer, standard library only | everything at runtime | PSF |
| Barlow and Barlow Semi Condensed (fonts, included) | the console | SIL OFL 1.1, [text](../rca_agent/console/web/fonts/OFL.txt) |
| pytest, jsonschema | running the tests | MIT |
| GitHub Actions | running the tests on Linux and Windows | hosted service |

## 5. Data

All data is simulated. No real company, customer or FedEx data was used. Names, addresses, keys and card numbers in
the simulated logs are invented or official test numbers. They are planted on purpose, to prove that none of them gets out.

## 6. Repeating our results

- Every random platform is fixed by its seed; the benchmark prints the seeds it used.
- Every threshold is in [`rca_agent/config.py`](../rca_agent/config.py). Its fingerprint (`b8ffdc88d447`) is stamped into every package.
- `python examples/record_runs.py` writes the example packages again. `python -m rca_agent benchmark --official --size 15 --start 9000000` repeats the benchmark.

## 7. How it was built

The code, tests, documents, slides and the screen recording for the demo were made with Claude (Anthropic) under the direction of team NightWatch:
Claude Opus 5.5 for Level 01 and Claude Opus 5.6 for Level 02, used in the Claude app. Nothing of Claude is part of
the running agent.
