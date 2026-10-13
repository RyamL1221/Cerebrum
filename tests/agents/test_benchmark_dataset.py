"""The fixed benchmark dataset and the harness's ``--dataset`` path.

No kernel and no model: sessions are built by hand, and the harness is
run with its pipeline, judge and writer replaced.
"""

import json
import sys

sys.path.insert(0, ".")

from unittest.mock import patch

import pytest

from benchmarks.shared_memory import dataset as ds
from benchmarks.shared_memory.models import (
    ConditionSummary,
    SummaryStatistics,
    SyntheticProfile,
    SyntheticSession,
    SyntheticTaskContext,
    SyntheticTrialData,
    TrialResult,
)

NAMES = ["Ada Lovelace", "Grace Hopper", "Alan Turing", "Edsger Dijkstra",
         "Barbara Liskov", "Donald Knuth", "Margaret Hamilton",
         "Ken Thompson"]


def make_session(index, interactions, name=None, query=None, frozen=False):
    """A valid hand-built session (same shape the generator returns)."""
    profile = SyntheticProfile(
        user_name=name or NAMES[index % len(NAMES)],
        preferred_tools=["Grafana", "Terraform"],
        preferred_language="Haskell",
        response_style="concise",
    )
    items = []
    for i in range(interactions):
        step = 0 if frozen else i
        items.append(SyntheticTrialData(
            profile=profile,
            task_context=SyntheticTaskContext(
                current_project=f"Billing migration {index}",
                active_experiment=f"shadow traffic round {step}",
                goals=[f"cut over region {step}"],
                blockers=[] if step % 2 else [f"quota ticket {step}"],
                next_steps=[f"replay day {step}"],
            ),
            follow_up_query=query or "What should I look at next?",
            plausible_actions=[f"action {i}"],
            user_id="gen", session_id="gen", interaction_index=i,
        ))
    return SyntheticSession(
        session_id="gen", user_id="gen", profile=profile,
        interactions=items)


def make_dataset(users=8, interactions=4, dev=4, test=4):
    return ds.build_dataset(
        [make_session(i, interactions) for i in range(users)],
        name="unit", generator_model="fake:model",
        interactions=interactions, dev=dev, test=test,
        created_at="2026-10-08T00:00:00+00:00", cerebrum_commit="abc123")


@pytest.fixture
def dataset_path(tmp_path):
    path = tmp_path / "unit.json"
    ds.write_dataset(make_dataset(), str(path))
    return str(path)


# --- file format, split, hash -------------------------------------------

def test_file_metadata_and_split(dataset_path):
    data = json.load(open(dataset_path))
    assert data["format_version"] == ds.FORMAT_VERSION
    assert data["generator_model"] == "fake:model"
    assert data["created_at"] == "2026-10-08T00:00:00+00:00"
    assert data["cerebrum_commit"] == "abc123"
    assert data["sha256"] == ds.content_sha256(data)
    assert len(data["sha256"]) == 64
    dev, test = data["splits"]["dev"], data["splits"]["test"]
    assert len(dev) == 4 and len(test) == 4
    assert not set(dev) & set(test)
    assert set(dev) | set(test) == {u["user_key"] for u in data["users"]}
    # No run-scoped id is stored.
    assert "user_id" not in json.dumps(data["users"])


def test_split_is_deterministic_and_independent_of_input_order():
    keys = [ds.user_key_for(i, n) for i, n in enumerate(NAMES)]
    first = ds.split_users(keys, 4, 4)
    assert ds.split_users(list(reversed(keys)), 4, 4) == first
    assert make_dataset()["splits"] == make_dataset()["splits"]
    with pytest.raises(ds.DatasetError):
        ds.split_users(keys, 5, 4)


def test_loader_rejects_an_edited_file(dataset_path):
    data = json.load(open(dataset_path))
    data["users"][0]["profile"]["preferred_language"] = "COBOL"
    json.dump(data, open(dataset_path, "w"))
    with pytest.raises(ds.DatasetError, match="sha256 mismatch"):
        ds.BenchmarkDataset.load(dataset_path)


def test_loaded_dataset_revalidates_clean(dataset_path):
    loaded = ds.BenchmarkDataset.load(dataset_path)
    assert loaded.problems() == []
    stats = ds.validation_stats(loaded.data["users"])
    assert stats["users"] == 8 and stats["distinct_user_names"] == 8
    assert stats["task_context_steps"] == 8 * 3
    assert stats["min_fields_changed_per_step"] >= 1
    assert stats["mean_fields_changed_per_step"] == 4.0


# --- validation ------------------------------------------------------------

def test_validate_session_accepts_a_good_session():
    assert ds.validate_session(make_session(0, 4)) == []


def test_validate_session_flags_each_problem():
    not_vague = ds.validate_session(
        make_session(0, 2, query="How do I do this in Haskell?"))
    assert any("not vague" in p for p in not_vague)

    frozen = ds.validate_session(make_session(0, 3, frozen=True))
    assert sum("did not change" in p for p in frozen) == 2

    empty = make_session(0, 1)
    empty.interactions[0].task_context.goals = []
    empty.profile.response_style = "  "
    problems = ds.validate_session(empty)
    assert "profile.response_style is empty" in problems
    assert "interaction 0: task_context.goals is empty" in problems

    # An empty blockers list is allowed.
    ok = make_session(0, 1)
    ok.interactions[0].task_context.blockers = []
    assert ds.validate_session(ok) == []


def test_generation_retries_failures_and_reports_them():
    calls = []

    def flaky(seed_index, interactions):
        calls.append(seed_index)
        slot, attempt = seed_index % 1000, seed_index // 1000
        if slot == 0 and attempt == 0:
            raise ValueError("bad JSON")
        if slot == 1 and attempt == 0:
            return make_session(1, interactions, frozen=True)
        if slot == 3 and attempt == 0:
            # Repeats the name slot 2 was just accepted with.
            return make_session(3, interactions, name=NAMES[2])
        return make_session(slot, interactions)

    sessions, report = ds.generate_sessions(
        flaky, users=4, interactions=3, workers=1)
    assert [s.profile.user_name for s in sessions] == NAMES[:4]
    assert report["attempts"] == 7 and report["failures"] == 3
    assert report["failure_reasons"] == {
        "duplicate user name": 1,
        "generation error: ValueError": 1,
        "task context did not change": 2,
    }
    assert all(ds.validate_session(s) == [] for s in sessions)


def test_generation_gives_up_after_max_attempts():
    with pytest.raises(ds.DatasetError, match="no valid session"):
        ds.generate_sessions(
            lambda i, n: make_session(0, n, frozen=True),
            users=1, interactions=2, max_attempts=2, workers=1)


# --- resumable generation --------------------------------------------------
FILE_KW = dict(
    users=6, interactions=3, name="unit", generator_model="fake:model",
    dev=3, test=3, workers=1, created_at="2026-10-08T00:00:00+00:00",
    cerebrum_commit="abc123")


def _recording(calls, stop_at=None):
    """Mock generator. From slot ``stop_at`` on, every call raises as
    in a killed process: nothing is generated after the kill."""
    dead = []

    def make(seed_index, interactions):
        if dead or seed_index == stop_at:
            dead.append(seed_index)
            raise KeyboardInterrupt
        calls.append(seed_index)
        return make_session(seed_index, interactions)
    return make


def test_interrupted_generation_resumes_to_the_same_file(tmp_path):
    clean = str(tmp_path / "clean.json")
    ds.generate_dataset_file(_recording([]), clean, **FILE_KW)

    out = str(tmp_path / "resumed.json")
    partial = ds.checkpoint_path_for(out)
    assert partial == out + ".partial.jsonl"
    with pytest.raises(KeyboardInterrupt):
        ds.generate_dataset_file(_recording([], stop_at=3), out, **FILE_KW)
    # Nothing but the checkpoint exists, one line per finished user.
    assert not (tmp_path / "resumed.json").exists()
    lines = open(partial, encoding="utf-8").read().splitlines()
    assert [json.loads(line)["slot"] for line in lines] == [0, 1, 2]

    calls = []
    progress = []
    data, _, problems = ds.generate_dataset_file(
        _recording(calls), out, progress=progress.append, **FILE_KW)
    # The generator is never called for checkpointed users.
    assert sorted(calls) == [3, 4, 5]
    assert problems == [] and data["generation"]["resumes"] == 1
    assert not (tmp_path / "resumed.json.partial.jsonl").exists()
    # Byte-identical to the uninterrupted file, but for the resume count.
    clean_text = open(clean, encoding="utf-8").read()
    assert '"resumes": 0' in clean_text
    assert open(out, encoding="utf-8").read() == clean_text.replace(
        '"resumes": 0', '"resumes": 1')
    assert data["sha256"] == ds.BenchmarkDataset.load(clean).sha256
    # One progress line per user generated in this run.
    ok = [m for m in progress if " ok " in m]
    assert len(ok) == 3 and all(
        m.startswith("user ") and "/6 ok" in m and "elapsed=" in m
        and "calls=" in m for m in ok)


def test_generation_creates_the_output_directory(tmp_path):
    out = str(tmp_path / "datasets" / "d.json")
    _, size, problems = ds.generate_dataset_file(
        _recording([]), out, **FILE_KW)
    assert size > 0 and problems == []


def test_corrupt_last_checkpoint_line_is_regenerated(tmp_path):
    out = str(tmp_path / "d.json")
    partial = ds.checkpoint_path_for(out)
    with pytest.raises(KeyboardInterrupt):
        ds.generate_dataset_file(_recording([], stop_at=4), out, **FILE_KW)
    text = open(partial, encoding="utf-8").read()
    assert text.count("\n") == 4
    # The run was killed while writing the last line.
    with open(partial, "w", encoding="utf-8") as fh:
        fh.write(text[:-40])

    calls = []
    data, _, problems = ds.generate_dataset_file(
        _recording(calls), out, **FILE_KW)
    assert sorted(calls) == [3, 4, 5]
    assert problems == []
    assert [u["user_key"][:4] for u in data["users"]] == [
        f"u{i:03d}" for i in range(6)]
    clean = str(tmp_path / "clean.json")
    ds.generate_dataset_file(_recording([]), clean, **FILE_KW)
    assert data["sha256"] == ds.BenchmarkDataset.load(clean).sha256


def test_retries_before_an_interruption_are_still_reported(tmp_path):
    out = str(tmp_path / "d.json")

    def flaky(seed_index, interactions):
        slot, attempt = seed_index % 1000, seed_index // 1000
        if slot == 1 and attempt == 0:
            raise ValueError("bad JSON")
        if slot >= 3 or (slot == 1 and attempt == 1):
            raise KeyboardInterrupt  # killed before slot 1 was retried
        return make_session(slot, interactions)

    with pytest.raises(KeyboardInterrupt):
        ds.generate_dataset_file(flaky, out, **FILE_KW)
    data, _, _ = ds.generate_dataset_file(_recording([]), out, **FILE_KW)
    assert data["generation"] == {
        "attempts": 7, "failures": 1,
        "failure_reasons": {"generation error: ValueError": 1},
        "resumes": 1,
    }


# --- replay ----------------------------------------------------------------

def test_range_errors(dataset_path):
    loaded = ds.BenchmarkDataset.load(dataset_path)
    with pytest.raises(ds.DatasetError, match="exceeds the 4 users"):
        loaded.sessions("dev", 5, 2, "r")
    with pytest.raises(ds.DatasetError, match="exceeds the 4 interactions"):
        loaded.sessions("dev", 2, 5, "r")
    with pytest.raises(ds.DatasetError, match="unknown split"):
        loaded.sessions("train", 1, 1, "r")


def test_user_ids_are_run_scoped_and_data_is_not(dataset_path):
    loaded = ds.BenchmarkDataset.load(dataset_path)
    run_a = loaded.sessions("dev", 3, 2, "runA")
    run_b = loaded.sessions("dev", 3, 2, "runB")
    keys = loaded.split_keys("dev")[:3]
    assert [s.user_id for s in run_a] == [
        f"{k}_runA_s{i}" for i, k in enumerate(keys)]
    assert not {s.user_id for s in run_a} & {s.user_id for s in run_b}

    def content(sessions):
        return [(s.profile.model_dump(),
                 [(i.task_context.model_dump(), i.follow_up_query,
                   i.plausible_actions, i.interaction_index)
                  for i in s.interactions]) for s in sessions]
    assert content(run_a) == content(run_b)
    assert all(len(s.interactions) == 2 for s in run_a)
    assert all(i.user_id == s.user_id and i.session_id == s.user_id
               for s in run_a for i in s.interactions)
    # dev and test hold different users.
    assert content(loaded.sessions("test", 3, 2, "runA")) != content(run_a)


# --- harness ---------------------------------------------------------------

def _summary():
    z = SummaryStatistics(mean=0.0, std=0.0, min=0.0, max=0.0)
    return ConditionSummary(
        profile_usage=z, task_usage=z, integration=z, latency=z,
        memory_total=z, memory_shared=z, memory_private=z,
        injected_memories=z, total_trials=0, failed_trials=0)


def _run_harness(dataset_path, run_id, users=2, interactions=3,
                 split="dev"):
    """Run the --method path on a dataset with everything downstream of
    trial-data selection replaced. Returns (experiment, seen trial
    data, generator mock)."""
    from benchmarks.shared_memory import run_evaluation as rev

    seen = []

    def fake_single_trial(self, trial_index, condition, pipeline,
                          method=None, trial_data=None):
        seen.append((trial_index, trial_data))
        return TrialResult(
            trial_index=trial_index, condition=condition,
            method=method or condition,
            session_id=trial_data.session_id,
            interaction_index=trial_data.interaction_index)

    with patch.object(rev, "SyntheticDataGenerator") as gen_cls, \
            patch.object(rev, "HybridJudge"), \
            patch.object(rev, "MethodPipeline"), \
            patch.object(rev, "ResultsWriter") as writer_cls, \
            patch.object(rev.EvaluationOrchestrator, "run_single_trial",
                         fake_single_trial), \
            patch.object(rev.EvaluationOrchestrator,
                         "_verify_gating_status", return_value={}), \
            patch.object(rev.EvaluationOrchestrator,
                         "_cross_reference_kernel_logs"):
        writer = writer_cls.return_value
        writer.compute_summary_statistics.return_value = _summary()
        writer.write_json.return_value = "/tmp/x.json"
        orch = rev.EvaluationOrchestrator(
            trials=1, output_dir="/tmp/unused", write_csv=False,
            condition=None, method="kernel_shared", run_id=run_id,
            users=users, interactions_per_user=interactions,
            dataset=dataset_path, split=split)
        experiment = orch.run()
    return experiment, seen, gen_cls


def _trial_content(seen):
    return [(index, td.profile.model_dump(), td.task_context.model_dump(),
             td.follow_up_query, td.plausible_actions,
             td.interaction_index) for index, td in seen]


def test_same_dataset_and_split_give_identical_trial_data(dataset_path):
    _, first, _ = _run_harness(dataset_path, "runA")
    _, second, _ = _run_harness(dataset_path, "runB")
    assert len(first) == 2 * 3
    assert _trial_content(first) == _trial_content(second)
    assert [i for i, _ in first] == list(range(6))
    # ...while the two runs never share a user id (kernel collection).
    assert not ({td.user_id for _, td in first}
                & {td.user_id for _, td in second})
    assert all("runA" in td.user_id for _, td in first)


def test_generator_is_never_called_on_a_dataset_run(dataset_path):
    _, seen, gen_cls = _run_harness(dataset_path, "runA")
    assert len(seen) == 6
    generator = gen_cls.return_value
    for method in ("generate_session", "generate_trial_data",
                   "generate_profile", "generate_task_context",
                   "evolve_task_context", "generate_vague_query",
                   "generate_plausible_actions"):
        assert getattr(generator, method).call_count == 0, method


def test_generation_on_a_dataset_run_raises(dataset_path):
    from benchmarks.shared_memory import run_evaluation as rev
    with patch.object(rev, "SyntheticDataGenerator"), \
            patch.object(rev, "HybridJudge"), \
            patch.object(rev, "ResultsWriter"):
        orch = rev.EvaluationOrchestrator(
            trials=1, output_dir="/tmp/unused", write_csv=False,
            condition=None, method="kernel_shared", run_id="r",
            users=1, interactions_per_user=1, dataset=dataset_path)
    with pytest.raises(RuntimeError, match="must not generate"):
        orch.generator.generate_session(0, 1)


def test_results_metadata_records_the_dataset(dataset_path):
    experiment, seen, _ = _run_harness(
        dataset_path, "runA", users=2, interactions=3, split="test")
    meta = experiment.experiment_metadata.dataset
    loaded = ds.BenchmarkDataset.load(dataset_path)
    assert meta == {
        "path": dataset_path,
        "name": "unit",
        "format_version": ds.FORMAT_VERSION,
        "sha256": loaded.sha256,
        "generator_model": "fake:model",
        "split": "test",
        "user_keys": loaded.split_keys("test")[:2],
        "interactions_per_user": 3,
    }
    assert all(any(k in td.user_id for k in meta["user_keys"])
               for _, td in seen)


@pytest.mark.parametrize("users,interactions,message", [
    (5, 2, "exceeds the 4 users"),
    (2, 5, "exceeds the 4 interactions"),
])
def test_harness_range_error(dataset_path, users, interactions, message):
    with pytest.raises(ValueError, match=message):
        _run_harness(dataset_path, "runA", users=users,
                     interactions=interactions)


def test_dataset_requires_session_mode(dataset_path):
    with pytest.raises(ValueError, match="requires --users"):
        _run_harness(dataset_path, "runA", users=None)


def test_cli_exposes_dataset_and_split():
    from benchmarks.shared_memory.run_evaluation import build_arg_parser
    args = build_arg_parser().parse_args(
        ["--dataset", "d.json", "--split", "test", "--users", "2"])
    assert (args.dataset, args.split) == ("d.json", "test")
    assert build_arg_parser().parse_args([]).split == "dev"
    assert build_arg_parser().parse_args([]).dataset is None
