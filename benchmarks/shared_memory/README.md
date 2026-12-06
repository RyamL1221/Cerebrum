# Shared Memory Benchmark — Personalization Baselines

## Overview

Compares four personalization methods using the same synthetic trial data,
HybridJudge scoring, and qwen2.5:7b as the assistant model with GPT-5.4 as
the judge.

## Methods

| # | Method | Description | Kernel Config |
|---|--------|-------------|---------------|
| 1 | naive_concat | Full context concatenation into prompt | auto_inject: false, auto_extract: false |
| 2 | vanilla_rag | TF-IDF retrieval over context chunks | auto_inject: false, auto_extract: false |
| 3 | kernel_private | The kernel pipeline of method 4 with sharing off: the agents write private memories, so the assistant sees none | auto_inject: true, auto_extract: true |
| 4 | kernel_shared | AIOS kernel shared memory (auto_inject) | auto_inject: true, auto_extract: true |

## Fixed users and paired comparisons (NeurIPS Subtask 9)

Reported results use the fixed dataset `data/users_v1.jsonl` (150 users
generated once with `synth.py`'s prompts, GPT-4o, seed 20261104; the
header record holds the generation details). `--dataset users_v1` runs
all 150, `--dataset pilot_v1` the first 30; trial `i` is user `i`, so
every cell scores the same users and two cells pair by trial index.
`--dataset random` (the default) generates each trial's user and is
never used for reported results. Compare two cells with
`python -m benchmarks.shared_memory.compare <a> <b>` (paired t,
Wilcoxon, 95% CI, TOST ±0.25); the pilot table comes from
`python -m benchmarks.shared_memory.pilot_report results/pilot_v1`.
Never edit a dataset file; make a new version (`dataset.py generate`).

**Fixed decoding (Subtask 9d).** Every assistant and writer call runs at
`--temperature 0.0` with `--seed 20261105` by default (`--seed none` for
no seed; `--sampled` for the kernel's old default, temperature 1.0 and no
seed, only to compare with earlier runs). The settings ride on the model
entry (`--assistant-model` is required) because the kernel's `/query`
handler drops `LLMQuery.temperature`; the judge keeps its own settings.
Results record the requested decoding in `experiment_metadata.decoding`
and the applied one per trial in `decoding`. Qwen on Ollama then
decodes greedily, but its answers are not byte-reproducible from call
to call: a few answers to one prompt differ (8 of 180 and 4 of 210 in
two recorded pairs of runs, with no judge-free pass and no decision
letter changed; Llama was not compared; AIOS `docs/MODELS.md`). Azure
GPT-4o treats the seed as best effort and still varies.

Writers validate their extraction against the profile / task schema and
retry twice; a writer that still fails stores nothing, and its trial is
recorded with `writer_failed` and not scored. The judge retries three
times, then fails the trial (no keyword-only scores).

## Setup: the kernel's package (AIOS Subtask 20d)

The scorer's matcher, the ablation switches and the replicated agents
import the kernel's memory library by name, `aios.memory.pipeline`. The
venv provides it as an editable install of the AIOS checkout:

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install --no-deps -r requirements-lock.txt
.venv/bin/python -m pip install --no-deps -e .
.venv/bin/python -m pip install --no-deps --no-build-isolation -e ../AIOS
```

`requirements-lock.txt` holds every package of the venv at the version
it had when AIOS Subtask 20b ran (`tests/agents/test_requirements_lock.py`
compares the installed names and versions with it). This checkout's
own editable install builds with hatchling, which pip fetches from the
index; the AIOS install uses the venv's locked setuptools.
`cerebrum/utils/aios_checkout.py` is the lookup of the AIOS checkout's
directory (for its `.env`, its config and its commit): the directory
holding the imported package. `AIOS_ROOT` selects no code; a driver
exports it as the directory it runs from, and the harness refuses to
run when the package it imports is another checkout's (the report
redaction also reads the keys of the directory it names). To run
against another AIOS tree, put on `PYTHONPATH` a directory holding only
a symlink `aios -> <tree>/aios` and set `AIOS_ROOT=<tree>`; the tree
itself on `PYTHONPATH` would replace this checkout's `tests` package
with its own. This checkout's development stub of kernel code is
`aios_stub/` (it was `aios/`, and shadowed the kernel's package).

## Provenance of a run

Every results file's `experiment_metadata` records the harness's and
the kernel checkout's commits (`git_commit`, `kernel_git_commit`), the
kernel's memory settings and library version (`config_snapshot`), and,
since AIOS Subtask 20d, `local_models`: the Ollama server's version and
the digest of each Ollama model the run can name (the
`--assistant-model` entries, the judge when local, the embedding model
and backend LLM the kernel reports), read once, when the file is
written, from the kernel's embedding server. It never fails a run: a
server that cannot be asked, or a model it does not list, is recorded
in `error`. A re-judged file keeps its source's block. A benchmark-v2
run's `run_settings.preflight` also records `library_version`, the
library this harness imports, which a kernel or replicated cell
requires to equal the kernel's (a hash of the library's source).

`bench_v2_compare.py` compares two runs of the v2 driver probe by
probe: blocks, injected rows, outcomes, decision letters and every other
field, with answers whose text differs counted apart.

## Run Commands

Run sequentially in this order. Restart the kernel between each method to
clear the memory store.

```bash
# ============================================================
# 1. Naive Concat
# ============================================================
# Kernel config: auto_inject: false, auto_extract: false
# Restart kernel, then run:
python benchmarks/shared_memory/run_evaluation.py --trials 150 --output results/naive_concat/ --method naive_concat --assistant-model "qwen2.5:7b:ollama" --judge-model "gpt-5.4:openai" --csv

# ============================================================
# 2. Vanilla RAG
# ============================================================
# Kernel config: auto_inject: false, auto_extract: false
# Restart kernel, then run:
python benchmarks/shared_memory/run_evaluation.py --trials 150 --output results/vanilla_rag/ --method vanilla_rag --assistant-model "qwen2.5:7b:ollama" --judge-model "gpt-5.4:openai" --csv

# ============================================================
# 3. Kernel Private
# ============================================================
# Kernel config: auto_inject: true, auto_extract: true
# Restart kernel, then run:
python benchmarks/shared_memory/run_evaluation.py --trials 150 --output results/kernel_private/ --method kernel_private --assistant-model "qwen2.5:7b:ollama" --judge-model "gpt-5.4:openai" --csv

# ============================================================
# 4. Kernel Shared (AIOS shared memory system)
# ============================================================
# Kernel config: auto_inject: true, auto_extract: true
# Restart kernel, then run:
python benchmarks/shared_memory/run_evaluation.py --trials 150 --output results/kernel_shared/ --method kernel_shared --assistant-model "qwen2.5:7b:ollama" --judge-model "gpt-5.4:openai" --csv
```

## Kernel Config Changes

In the AIOS kernel's `config.yaml`, toggle these fields under `memory:`:

```yaml
# For methods 1-2 (naive_concat, vanilla_rag):
auto_extract: false
auto_inject: false

# For methods 3-4 (kernel_private, kernel_shared):
auto_extract: true
auto_inject: true
```

All other config fields stay the same across all runs.

## Condition names

`kernel_private` was called `mem0_default` until Subtask 4 of the
NeurIPS plan; it was always the kernel pipeline with sharing off, not
Mem0's own behavior. The old name still works as a deprecated alias
with a warning (`conditions.py`, `CONDITION_ALIASES`), and readers find
results directories written under it (`conditions.results_path`).

## Judge prompt

`judge.py` holds the judge prompt. `JUDGE_PROMPT_VERSION` and
`judge_prompt_sha256()` are recorded in every results file's
`experiment_metadata`; files without them used version 1. Version 2
names no memory mechanism and drops the plausible-actions section.
`rejudge.py` re-scores the stored responses of a results file with the
current prompt, making judge calls only.

## Notes

- Assistant model: qwen2.5:7b via Ollama (the model being evaluated)
- Judge model: GPT-5.4 via Azure OpenAI (scores responses on 1-5 rubric)
- Restart the kernel between each method to clear the memory store
- Results are written to `results/<method_name>/`
- Each run takes approximately 80-90 minutes (150 trials × ~35s/trial)
