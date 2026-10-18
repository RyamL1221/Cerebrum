"""Session-mode threshold search (Subtask 15): fixed-dataset sessions,
per-model grids, permissive held baselines, per-trial persistence and
resume, and the paired candidate comparison. No kernel, no harness:
apply / run are injected fakes."""
import sys
sys.path.insert(0, ".")

import json

import pytest

from benchmarks.shared_memory import threshold_search as ts

GRIDS = {
    "m1": {"novelty_threshold": (0.95, 0.99, 1.01),
           "similarity_threshold": (0.0, 0.5, 0.6),
           "redundancy_threshold": (0.8, 0.99, 1.01)},
}
BASELINES = {"novelty_threshold": 1.01, "similarity_threshold": 0.0,
             "redundancy_threshold": 1.01}
SESSION = ts.SessionSpec(dataset="pm_v1.json", split="dev", users=4,
                         interactions=6)


def test_harness_cmd_session_vs_trials():
    cmd = ts.build_harness_cmd("py", "qwen2.5:7b", "ollama", 8, "out",
                               "rid", "http://k", "gpt-5.4:azure",
                               session=SESSION)
    joined = " ".join(cmd)
    assert "--dataset pm_v1.json --split dev --users 4" in joined
    assert "--interactions-per-user 6" in joined
    assert "--trials" not in cmd
    assert "--method kernel_shared_tuned" in joined
    cmd = ts.build_harness_cmd("py", "m", "b", 8, "out", "rid", "k", "j")
    assert cmd[2:4] == ["--trials", "8"]
    assert SESSION.num_trials == 24


def test_keyed_rewards_and_block_tokens(tmp_path):
    data = {"conditions": [{"trials": [
        {"trial_index": 0, "profile_usage_score": 4,
         "task_usage_score": 2, "integration_score": 3},
        {"trial_index": 1, "failed": True, "profile_usage_score": 5},
        {"trial_index": 2, "profile_usage_score": None},
        {"trial_index": 3, "profile_usage_score": 5,
         "task_usage_score": 5, "integration_score": 5},
    ]}]}
    assert ts.keyed_rewards(data) == {"0": 3.0, "3": 5.0}
    log = tmp_path / "run.jsonl"
    log.write_text("\n".join(json.dumps(e) for e in (
        {"event": "injection", "memory_block_tokens": 100},
        {"event": "injection", "memory_block_tokens": 0},
        {"event": "write"})) + "\n")
    assert ts.mean_block_tokens(log) == 50.0
    assert ts.mean_block_tokens(tmp_path / "missing.jsonl") is None


class _Fake:
    """Injected apply / run: scores = a fixed function of (gate, value)."""

    def __init__(self, scores, fail_after=None):
        self.scores = scores
        self.applied = []
        self.runs = []
        self.fail_after = fail_after

    def apply(self, candidate, **kw):
        self.applied.append(candidate)
        return None

    def run(self, **kw):
        if self.fail_after is not None and len(self.runs) >= self.fail_after:
            raise RuntimeError("simulated crash")
        self.runs.append(kw)
        base = self.scores[(kw["threshold_name"], kw["value"])]
        per = {str(i): base + (0.1 if i % 2 else -0.1)
               for i in range(kw["num_trials"])}
        return ts.CandidateTrialResult(
            model_name=kw["model_name"], threshold_name=kw["threshold_name"],
            value=kw["value"], num_trials_requested=kw["num_trials"],
            num_trials_completed=kw["num_trials"], num_trials_failed=0,
            batch_mean_score=base, per_trial_rewards=list(per.values()),
            results_json_path="x", results_csv_path=None, output_dir="o",
            per_trial_by_index=per, mean_block_tokens=10 * kw["value"])


SCORES = {
    ("novelty_threshold", 0.95): 3.0, ("novelty_threshold", 0.99): 3.5,
    ("novelty_threshold", 1.01): 3.5,
    ("similarity_threshold", 0.0): 4.0,
    ("similarity_threshold", 0.5): 3.0, ("similarity_threshold", 0.6): 2.0,
    ("redundancy_threshold", 0.8): 3.9, ("redundancy_threshold", 0.99): 4.0,
    ("redundancy_threshold", 1.01): 4.0,
}


def _search(tmp_path, fake, run_id="s15t"):
    return ts.run_full_search(
        config_path="c.yaml", aios_repo_dir=".", output_root=tmp_path,
        search_run_id=run_id, models=("m1",),
        model_backends={"m1": "ollama"}, apply_fn=fake.apply,
        run_fn=fake.run, write_final=False, progress_root=tmp_path,
        grids_by_model=GRIDS, baselines=BASELINES, session=SESSION,
        episode_dir=tmp_path)


def test_grids_baselines_session_and_ties(tmp_path):
    fake = _Fake(SCORES)
    states = _search(tmp_path, fake)
    # Ties resolve to the earliest grid value (novelty 0.99, redundancy
    # 0.99); per-model grids are the values actually tried.
    assert states["m1"].winners == {"novelty_threshold": 0.99,
                                    "similarity_threshold": 0.0,
                                    "redundancy_threshold": 0.99}
    tried = [(c.threshold_name, c.value) for c in fake.applied]
    assert tried[:3] == [("novelty_threshold", v) for v in (0.95, 0.99,
                                                            1.01)]
    # The novelty step holds the other gates at the permissive baselines;
    # later steps hold earlier winners.
    first = fake.applied[0].other_thresholds_at
    assert first["similarity_threshold"] == 0.0
    assert first["redundancy_threshold"] == 1.01
    last = fake.applied[-1].other_thresholds_at
    assert last["novelty_threshold"] == 0.99
    assert last["similarity_threshold"] == 0.0
    # Session mode: 4 x 6 trials per candidate, episode dir passed.
    assert all(r["num_trials"] == 24 for r in fake.runs)
    assert all(r["session"] is SESSION for r in fake.runs)
    assert all(r["episode_dir"] == tmp_path for r in fake.runs)


def test_resume_reuses_persisted_attempts_with_per_trial(tmp_path):
    crash = _Fake(SCORES, fail_after=4)
    with pytest.raises(RuntimeError):
        _search(tmp_path, crash)
    recovered = ts.load_progress("s15t", progress_root=tmp_path,
                                 grids_by_model=GRIDS)["m1"]
    assert recovered.winners == {"novelty_threshold": 0.99}
    assert len(recovered.history) == 4
    assert len(recovered.history[0].per_trial) == 24
    assert recovered.history[0].mean_block_tokens == pytest.approx(9.5)
    resumed = _Fake(SCORES)
    states = _search(tmp_path, resumed)
    # Only the 5 not-yet-run candidates ran after the crash.
    assert len(resumed.runs) == 5
    assert states["m1"].completed


def test_paired_difference_and_step_report(tmp_path):
    win = {str(i): 4.0 for i in range(24)}
    close = {str(i): 4.0 + (0.5 if i % 2 else -0.5) for i in range(24)}
    worse = {str(i): 3.0 for i in range(24)}
    d = ts.paired_difference(worse, win)
    assert d["n_pairs"] == 24 and d["mean_diff"] == pytest.approx(-1.0)
    assert d["ci_high"] < 0
    d = ts.paired_difference(close, win)
    assert d["ci_low"] <= 0 <= d["ci_high"]
    assert ts.paired_difference({}, win)["n_pairs"] == 0

    def att(v, per, score):
        return ts.CandidateAttempt("similarity_threshold", v, score, 24, 0,
                                   per_trial=per, mean_block_tokens=v)

    rep = ts.step_report([att(0.0, win, 4.0), att(0.5, close, 4.0),
                          att(0.6, worse, 3.0)], (0.0, 0.5, 0.6))
    assert rep["winner"] == 0.0
    assert rep["indistinguishable_neighbors"] == [0.5]
    assert rep["winner_distinguishable"] is False
    assert rep["candidates"][2]["mean_diff"] == pytest.approx(-1.0)
    assert rep["candidates"][1]["mean_block_tokens"] == 0.5


def test_search_report_reads_the_log(tmp_path):
    _search(tmp_path, _Fake(SCORES))
    rep = ts.search_report("s15t", GRIDS, progress_root=tmp_path)
    assert set(rep["m1"]) == {"novelty_threshold", "similarity_threshold",
                              "redundancy_threshold"}
    sim = rep["m1"]["similarity_threshold"]
    assert sim["winner"] == 0.0 and sim["winner_distinguishable"] is True
