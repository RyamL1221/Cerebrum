"""Re-judge decoys drawn from other users of the fixed dataset
(Subtask 15)."""
import sys
sys.path.insert(0, ".")

import os

from benchmarks.shared_memory.facts import build_real_facts
from benchmarks.shared_memory.models import (
    SyntheticProfile, SyntheticTaskContext, SyntheticTrialData,
)
from benchmarks.shared_memory.rejudge_missing_facts import (
    dataset_decoy_sources, dataset_user_key, decoys_for,
    pick_dataset_source,
)

DATASET = os.path.join("benchmarks", "shared_memory", "datasets",
                       "pm_v1.json")


def _trial(sources):
    key = "u020_laura_mitchell"
    src = sources[key][0]
    data = SyntheticTrialData(
        profile=src.profile, task_context=src.task_context,
        follow_up_query="q", user_id=f"{key}_runx_s0")
    return {"run_id": "runx", "trial": 3, "user_id": data.user_id,
            "reals": build_real_facts(data)}


def test_sources_are_the_split_users():
    sources = dataset_decoy_sources(DATASET, "dev")
    assert len(sources) == 20
    assert all(len(v) == 12 for v in sources.values())
    assert dataset_user_key("u020_laura_mitchell_runx_s0__kernel_shared",
                            sources) == "u020_laura_mitchell"


def test_decoys_come_from_other_users_deterministically():
    sources = dataset_decoy_sources(DATASET, "dev")
    trial = _trial(sources)
    users = []
    for rep in range(6):
        user, src = pick_dataset_source(trial, rep, sources)
        assert user != "u020_laura_mitchell"
        users.append(user)
        decoys = decoys_for(trial, rep, 0, source=src)
        again = decoys_for(trial, rep, 0,
                           source=pick_dataset_source(trial, rep,
                                                      sources)[1])
        assert [d.fact_id for d in decoys] == [d.fact_id for d in again]
        assert len(decoys) == 2 and all(d.is_decoy for d in decoys)
        real_text = " ".join(f.text for f in trial["reals"]).casefold()
        assert all(d.value.casefold() not in real_text for d in decoys)
    # Each replicate uses a different other user.
    assert len(set(users)) == 6


def test_empty_audit_rows_get_real_facts_from_the_dataset(tmp_path):
    import json
    from benchmarks.shared_memory.rejudge_missing_facts import load_trials

    run = "runz"
    uid = f"u020_laura_mitchell_{run}_s0"
    rows = [{"run_id": run, "user_id": uid, "query": "q", "response": r,
             "facts": []} for r in ("resp0", "resp1")]
    audit = tmp_path / "missing_fact_audit.jsonl"
    audit.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    ep = tmp_path / f"{run}.jsonl"
    ep.write_text("\n".join(json.dumps(
        {"event": "response", "response_text": r["response"]})
        for r in rows) + "\n")
    trials = load_trials(str(audit), str(tmp_path), dataset_path=DATASET)
    assert len(trials) == 2
    t0, t1 = trials
    assert t0["reals"] and t1["reals"]
    cats = {f.category for f in t0["reals"]}
    assert {"profile_name", "task_project"} <= cats
    # The second trial uses the user's second interaction.
    ds = json.load(open(DATASET))
    u = next(x for x in ds["users"] if x["user_key"] ==
             "u020_laura_mitchell")
    proj = u["interactions"][1]["task_context"]["current_project"]
    assert any(proj in f.text for f in t1["reals"])
    # Without the dataset the rows stay empty.
    assert not load_trials(str(audit), str(tmp_path))[0]["reals"]
