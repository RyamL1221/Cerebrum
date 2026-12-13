"""What the extractor test needs of the harness (AIOS Subtask 20c, step 2;
docs/FULL_GRID.md, "The test (step 2)"): a chosen range of users, the v1
task coverage, A-MEM's generated notes and failed calls, the extractor
as a checked and recorded setting, and a spend ceiling read from a
ledger. No kernel, model or judge is called."""
import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from benchmarks.shared_memory import metrics, run_evaluation, synth_v2
from benchmarks.shared_memory.models import TokenUsage, TrialResult
from cerebrum.utils import amem, usage
from tests.agents._amem_script import ScriptedLLM, needs_amem

NANO = {"provider": "azure_openai", "model": "gpt-5.4-nano",
        "temperature": 0.0, "seed": 20261105}


@pytest.fixture(scope="module")
def v2_path(tmp_path_factory):
    path = tmp_path_factory.mktemp("v2") / "v2.jsonl"
    synth_v2.generate(path, n=6)
    return str(path)


def orchestrator(tmp_path, dataset, **kwargs):
    with patch.object(run_evaluation, "SyntheticDataGenerator") as gen, \
            patch.object(run_evaluation, "HybridJudge"):
        gen.return_value.run_id = "r1"
        return run_evaluation.EvaluationOrchestrator(
            output_dir=str(tmp_path / "out"), write_csv=False,
            condition=None, method=kwargs.pop("method", "kernel_shared"),
            dataset=dataset, judge=False, **kwargs)


# -- a range of users ---------------------------------------------------------

def ran(o, usd=None):
    """The user indices ``_run_method`` ran, with the trial stubbed."""
    seen = []

    def trial(index, condition, pipeline, method="", trial_data=None):
        seen.append(index)
        return TrialResult(
            trial_index=index, condition=condition, method=method,
            backend_llm_tokens=TokenUsage(
                calls=1, prompt_tokens=int(usd * 5_000_000),
                total_tokens=int(usd * 5_000_000),
                models=["azure/gpt-5.4-nano"]) if usd else TokenUsage())

    written = []
    with patch.object(run_evaluation, "MethodPipeline",
                      lambda **kwargs: SimpleNamespace()), \
            patch.object(o, "run_single_trial", trial), \
            patch.object(o, "_cross_reference_kernel_logs",
                         lambda trials: None), \
            patch.object(o, "writer") as writer, \
            patch.object(o, "judge", SimpleNamespace(
                temperature=None, seed=None, describe=lambda: {},
                name="none")), \
            patch("benchmarks.shared_memory.models._config_snapshot",
                  lambda: {"backend_llm": NANO,
                           "backend_extraction": True}):
        writer.compute_summary_statistics.side_effect = (
            run_evaluation.ResultsWriter(
                output_dir="unused", write_csv=False)
            .compute_summary_statistics)
        writer.write_json.side_effect = (
            lambda experiment, filename=None: written.append(experiment))
        o._run_method()
    return seen, written[0].experiment_metadata


def test_a_range_of_users_runs_and_is_recorded(tmp_path, v2_path):
    o = orchestrator(tmp_path, v2_path, trials=2, first_user=3)
    seen, metadata = ran(o)
    assert seen == [3, 4]
    assert metadata.run_settings["users"] == {"first": 3, "count": 2}
    assert metadata.trials_per_condition == 2


def test_without_a_first_user_the_first_users_run_as_before(tmp_path,
                                                            v2_path):
    seen, metadata = ran(orchestrator(tmp_path, v2_path, trials=2))
    assert seen == [0, 1]
    assert metadata.run_settings["users"] == {"first": 0, "count": 2}


def test_without_trials_the_range_ends_with_the_dataset(tmp_path, v2_path):
    assert ran(orchestrator(tmp_path, v2_path, trials=None,
                            first_user=4))[0] == [4, 5]


@pytest.mark.parametrize("first, trials", [(5, 2), (6, None), (-1, 2)])
def test_a_range_outside_the_dataset_is_refused(tmp_path, v2_path, first,
                                                trials):
    with pytest.raises(ValueError, match="--first-user"):
        orchestrator(tmp_path, v2_path, trials=trials, first_user=first)


def test_a_range_needs_a_dataset(tmp_path):
    with pytest.raises(ValueError, match="--first-user"):
        orchestrator(tmp_path, "random", trials=2, first_user=1)


def test_the_victim_of_a_wrong_user_writer_is_in_the_range(tmp_path,
                                                           v2_path):
    """The next user of the cell's run order, the last one's the first:
    with users 3 and 4, never user 0 or 5, whom the cell does not run."""
    o = orchestrator(tmp_path, v2_path, trials=2, first_user=3,
                     fault="wrong_user")
    user = {i: o.dataset.user_v2(i, o.generator.run_id) for i in range(6)}
    assert o.trial_fault(3, user[3])[1] == user[4].user_id
    assert o.trial_fault(4, user[4])[1] == user[3].user_id


def test_load_runs_the_range(tmp_path, v2_path):
    o = orchestrator(tmp_path, v2_path, trials=2, first_user=3, load=4)
    assert sorted(ran(o)[0]) == [3, 4]


# -- the v1 task coverage -----------------------------------------------------

TASK = {"current_project": "Payments ledger migration",
        "active_experiment": "Shadow writes to Aurora",
        "goals": ["Cut nightly batch time", "Retire the Oracle replica"],
        "blockers": ["Waiting on security review"],
        "next_steps": ["Draft the rollback plan"]}


def v1_trial(block):
    return {"synthetic_task_context": TASK,
            "injection_diagnostics": {"block_text": block}}


def test_task_coverage_is_the_share_of_the_tasks_values_in_the_block():
    """The recorded extraction check's matcher: a value is there when at
    least 60% of its words over three characters are."""
    every = ". ".join([TASK["current_project"], TASK["active_experiment"],
                       *TASK["goals"], *TASK["blockers"],
                       *TASK["next_steps"]])
    assert metrics.task_values_in_block(v1_trial(every)) == 1.0
    assert metrics.task_values_in_block(v1_trial("")) == 0.0
    # "payments", "ledger" of "payments ledger migration": 2 of 3 words.
    assert metrics.task_values_in_block(
        v1_trial("- The PAYMENTS ledger work")) == pytest.approx(1 / 6)
    # One of its three words is not enough.
    assert metrics.task_values_in_block(v1_trial("- the ledger")) == 0.0


def test_task_coverage_is_none_without_a_block_or_a_task():
    assert metrics.task_values_in_block(
        {"synthetic_task_context": TASK}) is None
    assert metrics.task_values_in_block(v1_trial(None)) is None
    assert metrics.task_values_in_block(
        {"injection_diagnostics": {"block_text": "x"}}) is None


def test_a_short_value_is_matched_whole():
    """A value with no word over three characters ("Q3") is matched as a
    whole, not dropped."""
    trial = v1_trial("- Goal: Q3 OKR")
    trial["synthetic_task_context"] = {
        "current_project": "Q3 OKR", "active_experiment": "",
        "goals": [], "blockers": [], "next_steps": []}
    assert metrics.task_values_in_block(trial) == 1.0


# -- A-MEM's notes and calls --------------------------------------------------

def scripted_store(stores_llm):
    """An A-MEM store on the local Chroma with a hashing embedder."""
    from chromadb import EmbeddingFunction

    class Hashing(EmbeddingFunction):
        def __init__(self):
            pass

        def __call__(self, input):
            return [[float(len(t) % 7 + 1), float(sum(map(ord, t)) % 11),
                     1.0] for t in input]

    stores = amem.Stores(stores_llm, Hashing(), uuid.uuid4().hex[:6])
    return stores.store("ana")


def recorded(llm, texts):
    """``amem.summarize_notes`` of adding ``texts`` under a trial tag,
    the LLM behind A-MEM's controller."""
    controller = amem.LiteLLMController("azure/gpt-4o", 0.0, None)
    with patch.object(controller, "_complete", llm.get_completion):
        store = scripted_store(controller)
        tag = uuid.uuid4().hex
        with usage.tagged(tag):
            for text in texts:
                amem.add_note(store, text)
    return amem.summarize_notes(usage.ACCUMULATOR.take(tag))


@needs_amem
def test_every_generated_note_and_good_call_is_counted():
    assert recorded(ScriptedLLM(), ["I use Slack.", "I live in Utrecht."]) \
        == {"notes": 2, "generated": 2,
            "analysis_calls": 2, "analysis_failed": 0,
            "evolution_calls": 1, "evolution_failed": 0}


class Broken(ScriptedLLM):
    """Answers the analysis or the evolution prompt with ``reply`` (an
    exception is raised), the other as scripted."""

    def __init__(self, prompt, reply):
        super().__init__()
        self.prompt, self.reply = prompt, reply

    def get_completion(self, prompt, response_format=None, **kwargs):
        if self.prompt not in prompt:
            return super().get_completion(prompt, response_format)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@needs_amem
@pytest.mark.parametrize("reply", [
    RuntimeError("429"), "I cannot do that.",
    json.dumps({"keywords": [], "context": "", "tags": []}),
    json.dumps({"context": "Work", "tags": ["a"]})])
def test_a_note_without_its_generated_attributes_is_counted(reply):
    """A-MEM catches the error, or stores the empty reply, and keeps the
    note: the count is the only sign."""
    out = recorded(Broken("Generate a structured analysis", reply),
                   ["I use Slack."])
    assert (out["notes"], out["generated"]) == (1, 0)
    # An empty but well-formed reply is a call that worked.
    well_formed = isinstance(reply, str) and "keywords" in reply
    assert out["analysis_failed"] == (0 if well_formed else 1)


@needs_amem
@pytest.mark.parametrize("reply", [
    RuntimeError("timeout"), "{", "[]",
    json.dumps({"should_evolve": True, "actions": ["strengthen"]})])
def test_a_failed_evolution_call_is_counted_apart(reply):
    out = recorded(Broken("memory evolution agent", reply),
                   ["I use Slack.", "I live in Utrecht."])
    assert out == {"notes": 2, "generated": 2,
                   "analysis_calls": 2, "analysis_failed": 0,
                   "evolution_calls": 1, "evolution_failed": 1}


def test_no_note_record_is_none_not_zero():
    """Another backend's trial has no count, rather than 0 notes."""
    assert amem.summarize_notes([]) is None
    assert amem.summarize_notes(
        [{"purpose": usage.EMBEDDING, "model": "m"}]) is None


def cost_reply(records):
    reply = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {
            "backend_llm_tokens": usage.summarize(
                records, usage.BACKEND_EXTRACTION),
            "embedding_tokens": usage.summarize(records, usage.EMBEDDING),
            "records": records})
    return patch.object(run_evaluation.requests, "get",
                        lambda *args, **kwargs: reply)


def test_a_kernel_trials_cost_read_carries_the_note_counts():
    acc = usage.UsageAccumulator()
    acc.note("ana", usage.AMEM_CALL, kind="analysis", ok=False)
    acc.note("ana", usage.AMEM_NOTE, generated=False)
    with cost_reply(acc.take("ana")):
        out = run_evaluation.read_backend_usage("http://k", "ana")
    assert out["amem_notes"] == {
        "notes": 1, "generated": 0, "analysis_calls": 1,
        "analysis_failed": 1, "evolution_calls": 0, "evolution_failed": 0}
    trial = TrialResult(trial_index=0, condition="c", **out)
    assert trial.amem_notes["generated"] == 0
    with cost_reply([]):
        assert run_evaluation.read_backend_usage("http://k", "ana")[
            "amem_notes"] is None


def test_the_note_counts_are_no_llm_calls():
    acc = usage.UsageAccumulator()
    acc.note("ana", usage.AMEM_NOTE, generated=True)
    records = acc.take("ana")
    assert usage.summarize(records, usage.BACKEND_EXTRACTION)["calls"] == 0


# -- the extractor ------------------------------------------------------------

def test_the_model_that_answered_is_recorded(monkeypatch):
    """Azure names the served snapshot in its reply; the deployment's
    name alone does not say which model answered."""
    acc = usage.UsageAccumulator()
    logger = usage._logger_class()(acc)
    reply = SimpleNamespace(
        model="gpt-5.4-nano-2026-03-17",
        usage=SimpleNamespace(prompt_tokens=9, completion_tokens=2))
    with usage.tagged("ana"):
        logger.log_success_event(
            {"model": "gpt-5.4-nano", "custom_llm_provider": "azure",
             "litellm_call_id": "1"}, reply, None, None)
    out = usage.summarize(acc.take("ana"), usage.BACKEND_EXTRACTION)
    assert out["models"] == ["azure/gpt-5.4-nano"]
    assert out["served_models"] == ["gpt-5.4-nano-2026-03-17"]
    assert TokenUsage(**out).served_models == ["gpt-5.4-nano-2026-03-17"]


OLD = "2024-02-15-preview"  # the deployment's (AIOS GRAPHITI_BACKEND.md)


@pytest.fixture
def azure(monkeypatch):
    """A local server that answers as Azure does, its requests listed;
    the environment as the project's, at its API version."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen = []

    class Azure(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(
                int(self.headers["Content-Length"])))
            seen.append({"path": self.path, **body})
            message = {"role": "assistant", "content": "{}"}
            if body.get("tools"):
                message = {"role": "assistant", "content": None,
                           "tool_calls": [{
                               "id": "t", "type": "function", "function": {
                                   "name": body["tools"][0]["function"][
                                       "name"], "arguments": "{}"}}]}
            reply = json.dumps({
                "id": "c", "object": "chat.completion", "created": 1,
                "model": "gpt-5.4-nano-2026-03-17",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": message}],
                "usage": {"prompt_tokens": 9, "completion_tokens": 2,
                          "total_tokens": 11}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    server = HTTPServer(("127.0.0.1", 0), Azure)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("AZURE_API_KEY", "none")
    monkeypatch.setenv("AZURE_API_VERSION", OLD)
    monkeypatch.setenv("AZURE_API_BASE",
                       f"http://127.0.0.1:{server.server_address[1]}")
    yield seen
    server.shutdown()
    usage._API_VERSIONS.clear()


def call_graphiti(backend_llm):
    import asyncio

    pytest.importorskip("graphiti_core")
    from pydantic import BaseModel

    from cerebrum.utils import graphiti

    class Edges(BaseModel):
        edges: list[str] = []

    client = graphiti.llm_client(backend_llm)
    asyncio.run(client._generate_response(
        [SimpleNamespace(role="user", content="x")], Edges))


def call_amem(backend_llm):
    amem.llm_controller(backend_llm).get_completion(
        "x", {"type": "json_schema", "json_schema": {
            "name": "response", "schema": {
                "type": "object",
                "properties": {"tags": {"type": "array", "items": {
                    "type": "string"}}}}}})


def call_mem0(backend_llm):
    pytest.importorskip("mem0")
    config = usage.mem0_llm_config(backend_llm)["config"]
    client = usage._seeded_litellm_class()(SimpleNamespace(
        model=config["model"], temperature=0.0, max_tokens=2000, top_p=0.1))
    client.seed = backend_llm["seed"]
    client.generate_response([{"role": "user", "content": "json"}],
                             {"type": "json_object"})


CALLS = {"graphiti": call_graphiti, "amem": call_amem, "mem0": call_mem0}


@pytest.mark.parametrize("backend", ["graphiti", "amem"])
def test_a_json_schema_reaches_a_gpt_5_model_at_its_own_api_version(
        azure, backend):
    """At the project's version LiteLLM makes gpt-4o's schema a forced
    tool call, and sends a gpt-5 model's as ``json_schema``, which Azure
    refuses before 2024-08-01-preview: the extractor's own version goes
    with the call (the review of Subtask 20c's step 2)."""
    CALLS[backend]({**NANO, "api_version": "2024-10-21"})
    sent = azure[-1]
    assert "/deployments/gpt-5.4-nano/" in sent["path"]
    assert "api-version=2024-10-21" in sent["path"]
    assert sent["response_format"]["type"] == "json_schema"
    # gpt-4o, with none of its own, is called as in every recorded run.
    CALLS[backend]({**NANO, "model": "gpt-4o"})
    sent = azure[-1]
    assert f"api-version={OLD}" in sent["path"]
    assert sent["tool_choice"] and "response_format" not in sent


def test_mem0s_call_carries_the_extractors_api_version_too(azure):
    CALLS["mem0"]({**NANO, "api_version": "2024-10-21"})
    assert "api-version=2024-10-21" in azure[-1]["path"]
    CALLS["mem0"](NANO)  # the version is dropped with the setting
    assert f"api-version={OLD}" in azure[-1]["path"]


def test_an_api_version_that_could_not_be_sent_is_refused():
    with pytest.raises(ValueError, match="seed"):
        usage.mem0_llm_config({**NANO, "seed": None, "api_version": "v"})
    with pytest.raises(ValueError, match="Azure"):
        usage.pin_api_version({"provider": "ollama", "model": "q",
                               "api_version": "v"})


def test_azures_snapshot_reaches_the_record_through_litellm(azure):
    """The name recorded is the snapshot's, the price key the
    deployment's. A cell is read only when one model served it."""
    tag = uuid.uuid4().hex
    with usage.tagged(tag):
        call_amem(NANO)
    records = usage.ACCUMULATOR.take(tag)
    out = usage.summarize(records, usage.BACKEND_EXTRACTION)
    assert out["models"] == ["azure/gpt-5.4-nano"]
    assert out["served_models"] == ["gpt-5.4-nano-2026-03-17"]
    assert (out["prompt_tokens"], out["completion_tokens"]) == (9, 2)


def test_every_results_file_records_its_extractor(tmp_path, v2_path):
    o = orchestrator(tmp_path, v2_path, trials=2)

    def served(index, condition, pipeline, method="", trial_data=None):
        return TrialResult(
            trial_index=index, condition=condition, method=method,
            backend_llm_tokens=TokenUsage(
                calls=3, models=["azure/gpt-5.4-nano"],
                served_models=[f"snapshot-{index}"]))

    with patch.object(run_evaluation.EvaluationOrchestrator,
                      "run_single_trial", served):
        trials = [served(i, "kernel_shared", None) for i in (0, 1)]
    record = run_evaluation.extractor_record(
        {"backend_llm": NANO, "backend_extraction": True}, trials)
    assert record == {
        "provider": "azure_openai", "model": "gpt-5.4-nano",
        "temperature": 0.0, "seed": 20261105, "api_version": None,
        "extracts": True,
        "calls": 6, "served_models": ["snapshot-0", "snapshot-1"]}
    assert ran(o)[1].extractor["model"] == "gpt-5.4-nano"


def test_a_run_with_no_kernel_settings_records_no_extractor():
    assert run_evaluation.extractor_record({}, []) is None


@pytest.mark.parametrize("backend_llm, ok", [
    (NANO, True), ({**NANO, "model": "gpt-4o"}, False),
    ({**NANO, "api_version": "2024-10-21"}, False),
    ({**NANO, "provider": "ollama"}, False), (None, False)])
def test_the_extractor_is_checked_before_any_trial(backend_llm, ok):
    reply = SimpleNamespace(raise_for_status=lambda: None,
                            json=lambda: {"backend_llm": backend_llm})
    with patch.object(run_evaluation.requests, "get",
                      lambda *args, **kwargs: reply):
        if ok:
            run_evaluation.check_extractor(
                "http://k", "azure_openai/gpt-5.4-nano")
        else:
            with pytest.raises(SystemExit, match="--extractor"):
                run_evaluation.check_extractor(
                    "http://k", "azure_openai/gpt-5.4-nano")


def test_the_command_line_checks_the_extractor_and_passes_the_range():
    seen, checked = {}, []

    class Stop(Exception):
        pass

    def build(**kwargs):
        seen.update(kwargs)
        raise Stop

    with patch.object(run_evaluation, "EvaluationOrchestrator", build), \
            patch.object(run_evaluation, "check_kernel_mode",
                         lambda *args: None), \
            patch.object(run_evaluation, "check_extractor",
                         lambda url, want: checked.append(want)), \
            patch("sys.argv", [
                "run_evaluation", "--dataset", "users_v1", "--trials", "60",
                "--first-user", "90", "--extractor", "ollama/qwen2.5:7b",
                "--backend-ledger", "l.jsonl", "--backend-ceiling", "10"]):
        with pytest.raises(Stop):
            run_evaluation.main()
    assert checked == ["ollama/qwen2.5:7b"]
    assert (seen["first_user"], seen["trials"]) == (90, 60)
    assert (seen["backend_ledger"], seen["backend_ceiling"]) == (
        "l.jsonl", 10.0)


# -- the spend ceiling --------------------------------------------------------

def ledger_lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_a_cell_stops_before_a_trial_could_pass_the_ceiling(tmp_path,
                                                            v2_path):
    """$1 a trial at nano's $0.20 per million: with $3.50 left, the third
    trial still fits, the fourth could not."""
    path = tmp_path / "ledger.jsonl"
    o = orchestrator(tmp_path, v2_path, trials=6, backend_ceiling=3.5,
                     backend_ledger=str(path))
    seen, metadata = ran(o, usd=1.0)
    assert seen == [0, 1, 2]
    assert [line["usd"] for line in ledger_lines(path)] == [1.0, 1.0, 1.0]
    spend = metadata.run_settings["backend_spend"]
    assert spend["ceiling_usd"] == 3.5 and spend["stopped"] is True
    assert spend["before_usd"] == 0.0 and spend["cell_usd"] == 3.0
    assert o.stopped_at_ceiling is True


def test_the_ledger_counts_the_windows_earlier_cells(tmp_path, v2_path):
    """What an earlier cell, finished or crashed, spent is spent."""
    path = tmp_path / "ledger.jsonl"
    path.write_text(json.dumps({"run_id": "crashed", "usd": 2.0}) + "\n")
    o = orchestrator(tmp_path, v2_path, trials=6, backend_ceiling=3.5,
                     backend_ledger=str(path))
    assert ran(o, usd=1.0)[0] == [0]
    assert len(ledger_lines(path)) == 2


def test_under_the_ceiling_every_user_runs(tmp_path, v2_path):
    o = orchestrator(tmp_path, v2_path, trials=6, backend_ceiling=6.5,
                     backend_ledger=str(tmp_path / "ledger.jsonl"))
    seen, metadata = ran(o, usd=1.0)
    assert seen == list(range(6)) and o.stopped_at_ceiling is False
    assert metadata.run_settings["backend_spend"]["stopped"] is False


def test_a_trial_that_cannot_be_priced_stops_the_cell(tmp_path, v2_path):
    """An unknown price is not $0."""
    o = orchestrator(tmp_path, v2_path, trials=3, backend_ceiling=5.0,
                     backend_ledger=str(tmp_path / "ledger.jsonl"))
    with patch.object(run_evaluation.cost, "price_usage",
                      lambda usage_, prices: None):
        seen, metadata = ran(o, usd=1.0)
    assert seen == [0]
    assert metadata.run_settings["backend_spend"]["stopped"] is True


def failed_trial(o, index, message="Error parsing extraction response"):
    # (a message of the extractor's: the cell goes on)
    trial = TrialResult(trial_index=index, condition="kernel_shared",
                        method="kernel_shared", failed=True,
                        error_message=message)
    o._record_spend(trial, SimpleNamespace(method="kernel_shared"))
    return trial


def with_ledger(tmp_path, v2_path, name="ledger.jsonl"):
    o = orchestrator(tmp_path, v2_path, trials=2, backend_ceiling=5.0,
                     backend_ledger=str(tmp_path / name))
    o.spend = run_evaluation.cost.SpendCeiling(o.backend_ledger, 5.0, "r1")
    return o


def test_a_failed_trials_calls_are_read_and_counted(tmp_path, v2_path):
    """A trial that failed in its history returned no usage, and its
    calls were paid for: they are read under the kernel's user id."""
    o, asked = with_ledger(tmp_path, v2_path), []

    def read(url, user_id):
        asked.append(user_id)
        return {"backend_llm_tokens": TokenUsage(
            calls=1, prompt_tokens=1_000_000,
            models=["azure/gpt-5.4-nano"])}

    with patch.object(run_evaluation, "read_backend_usage", read):
        trial = failed_trial(o, 1)
    assert asked == [o.dataset.user_v2(1, "r1").user_id + "__kernel_shared"]
    assert ledger_lines(o.spend.path)[0]["usd"] == pytest.approx(0.2)
    assert trial.backend_llm_tokens.calls == 1 and o.spend.room()


def test_a_failed_trial_whose_calls_cannot_be_read_stops_the_window(
        tmp_path, v2_path):
    """Unknown is not $0: not in this cell, nor for the next one."""
    o = with_ledger(tmp_path, v2_path)

    def down(url, user_id):
        raise ConnectionError("no kernel")

    with patch.object(run_evaluation, "read_backend_usage", down):
        failed_trial(o, 0)
    assert not o.spend.room()
    with pytest.raises(ValueError, match="unknown"):
        with_ledger(tmp_path, v2_path)


def test_a_failed_trial_that_reads_as_no_call_is_unknown(tmp_path, v2_path):
    """An earlier read may have emptied the record."""
    o = with_ledger(tmp_path, v2_path)
    with patch.object(run_evaluation, "read_backend_usage",
                      lambda url, user_id: {
                          "backend_llm_tokens": TokenUsage()}):
        failed_trial(o, 0)
    assert ledger_lines(o.spend.path)[0]["usd"] is None
    assert o.spend.record()["unknown_spend"] is True
    assert not o.spend.room()


def test_a_trial_the_extractor_did_not_fail_stops_the_cell(tmp_path,
                                                           v2_path):
    """The store or the harness failed it: the cell cannot be read, so
    its other users are not paid for."""
    for name, message, goes_on in (
            ("a", "Error parsing extraction response", True),
            ("b", "history: ConnectionError: refused", False)):
        o = with_ledger(tmp_path, v2_path, name)
        with patch.object(run_evaluation, "read_backend_usage",
                          lambda url, user_id: {
                              "backend_llm_tokens": TokenUsage(
                                  calls=1, models=["azure/gpt-4o"])}):
            failed_trial(o, 0, message)
        assert o.spend.room() is goes_on
        assert bool(o.spend.record()["halted"]) is not goes_on


def test_a_run_stopped_at_its_ceiling_exits_with_its_own_status(capsys):
    stopped = SimpleNamespace(
        run=lambda: None, stopped_at_ceiling=True,
        spend=SimpleNamespace(record=lambda: {"stopped": True}))
    with patch.object(run_evaluation, "EvaluationOrchestrator",
                      lambda **kwargs: stopped), \
            patch.object(run_evaluation, "check_kernel_mode",
                         lambda *args: None), \
            patch("sys.argv", ["run_evaluation"]):
        with pytest.raises(SystemExit) as raised:
            run_evaluation.main()
    assert raised.value.code == run_evaluation.STOPPED_AT_CEILING == 4
    assert "STOPPED AT THE CEILING" in capsys.readouterr().out


def test_a_stubs_calls_can_be_priced_as_the_model_it_stands_for(tmp_path,
                                                                v2_path):
    o = orchestrator(tmp_path, v2_path, trials=1, backend_ceiling=50.0,
                     backend_ledger=str(tmp_path / "ledger.jsonl"),
                     backend_priced_as="azure/gpt-4o")
    seen, metadata = ran(o, usd=1.0)  # 5M input tokens
    spend = metadata.run_settings["backend_spend"]
    assert spend["cell_usd"] == 12.5 and spend["priced_as"] == "azure/gpt-4o"


def test_a_ceiling_needs_a_ledger_and_runs_users_one_at_a_time(tmp_path,
                                                               v2_path):
    with pytest.raises(ValueError, match="--backend-ledger"):
        orchestrator(tmp_path, v2_path, trials=1, backend_ceiling=1.0)
    with pytest.raises(ValueError, match="--load"):
        orchestrator(tmp_path, v2_path, trials=2, backend_ceiling=1.0,
                     backend_ledger=str(tmp_path / "l"), load=4)


def test_the_candidates_are_priced():
    from benchmarks.shared_memory import cost

    prices = cost.load_prices()
    million = {"calls": 1, "prompt_tokens": 1_000_000,
               "completion_tokens": 1_000_000}
    for model, usd in (("azure/gpt-5.4-nano", 1.45),
                       ("azure/gpt-5.4-mini", 5.25),
                       ("azure/gpt-4o", 12.5)):
        assert cost.price_usage({**million, "models": [model]}, prices) \
            == pytest.approx(usd)
