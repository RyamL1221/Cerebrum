"""Every results file records the local model server it ran on (AIOS
NeurIPS Subtask 20d; ``benchmarks/shared_memory/local_models.py``): the
Ollama server's version and the digest of each Ollama model of the run.

Before, both were noted by hand, and nothing in a results file said
which server answered. The block is read when the file is written and
must never lose a finished cell: whatever the server does, the helper
returns JSON types and raises nothing.
"""
import ast
import datetime
import inspect
import json
from unittest.mock import MagicMock, patch

import pytest
import requests

from benchmarks.shared_memory import local_models, models, run_evaluation
from benchmarks.shared_memory.models import ExperimentMetadata
from benchmarks.shared_memory.pipeline import PipelineResult
from benchmarks.shared_memory.run_evaluation import EvaluationOrchestrator

# The real transport, taken before the suite's fixture replaces it.
REAL_GET_JSON = local_models._get_json
QWEN = "845dbda0ea48ed749caafd9e6037047aa19acfcfd82e704d7ca97d631a0b697e"
NOMIC = "0a109f422b47e3a30ba2b10eca18548e944e8a23073ee3f3e947efcf3c45e59f"
TAGS = {"models": [
    {"name": "qwen2.5:7b", "model": "qwen2.5:7b", "digest": QWEN,
     "modified_at": "2026-12-01T20:57:04-05:00", "size": 4683087332},
    {"name": "nomic-embed-text:latest", "model": "nomic-embed-text:latest",
     "digest": NOMIC},
]}
KERNEL = {"embedding": {"provider": "ollama", "model": "nomic-embed-text",
                        "dimension": 768,
                        "ollama_base_url": "http://ollama.test:11434/"},
          "backend_llm": {"provider": "azure_openai", "model": "gpt-4o"}}
ASSISTANT = [{"name": "qwen2.5:7b", "backend": "ollama",
              "temperature": 0.0, "seed": 1}]


def server(version="0.40.16", tags=TAGS):
    """A transport that answers as an Ollama server and records what it
    was asked."""
    asked = []

    def get_json(url, timeout):
        asked.append((url, timeout))
        if url.endswith("/api/version"):
            return {"version": version}
        if url.endswith("/api/tags"):
            return tags
        raise AssertionError(url)

    get_json.asked = asked
    return get_json


@pytest.fixture
def ollama(monkeypatch):
    transport = server()
    monkeypatch.setattr(local_models, "_get_json", transport)
    return transport


# -- the helper ------------------------------------------------------------

def test_the_block_holds_the_version_and_each_local_models_digest(ollama):
    declared = local_models.declared(ASSISTANT, "azure/gpt-5.4", KERNEL)
    assert declared == {"ollama/qwen2.5:7b": ["assistant"],
                        "ollama/nomic-embed-text": ["embedding"]}
    block = local_models.snapshot(declared, local_models.base_url(KERNEL))
    assert block == {
        "server": "ollama", "base_url": "http://ollama.test:11434",
        "ollama_version": "0.40.16",
        "models": {
            "ollama/qwen2.5:7b": {"roles": ["assistant"],
                                  "tag": "qwen2.5:7b", "digest": QWEN},
            # A name without a tag is the server's :latest; the tag that
            # matched is recorded.
            "ollama/nomic-embed-text": {
                "roles": ["embedding"], "tag": "nomic-embed-text:latest",
                "digest": NOMIC},
        },
        "error": None,
    }
    assert [url for url, _ in ollama.asked] == [
        "http://ollama.test:11434/api/version",
        "http://ollama.test:11434/api/tags"]
    assert all(timeout == local_models.TIMEOUT_SECONDS
               for _, timeout in ollama.asked)
    assert json.loads(json.dumps(block)) == block


def test_only_ollama_models_are_declared_each_with_its_roles():
    both = {"embedding": {"provider": "ollama", "model": "qwen2.5:7b"},
            "backend_llm": {"provider": "ollama", "model": "qwen2.5:7b"}}
    assert local_models.declared(ASSISTANT, "ollama/qwen2.5:7b", both) == {
        "ollama/qwen2.5:7b": ["assistant", "judge", "embedding",
                              "backend_llm"]}
    cloud = [{"name": "gpt-4o", "backend": "azure"}]
    assert local_models.declared(cloud, "azure/gpt-5.4", {
        "embedding": {"provider": "openai", "model": "text-embedding-3"},
        "backend_llm": {"provider": "azure_openai", "model": "gpt-4o"},
    }) == {}
    assert local_models.declared(None, None, None) == {}
    # What a test double hands over is not a model.
    assert local_models.declared(MagicMock(), MagicMock(), MagicMock()) == {}
    assert local_models.declared([MagicMock(), {"backend": "ollama"}],
                                 None, {"embedding": MagicMock()}) == {}
    assert local_models.declared([], "ollama_chat/llama3.1:8b", {}) == {
        "ollama_chat/llama3.1:8b": ["judge"]}
    # Every assistant entry, not the first only.
    two = ASSISTANT + [{"name": "llama3.1:8b", "backend": "ollama"}]
    assert local_models.declared(two, None, {}) == {
        "ollama/qwen2.5:7b": ["assistant"],
        "ollama/llama3.1:8b": ["assistant"]}


def test_a_tags_entry_is_found_by_name_or_by_model_first_one_wins(
        monkeypatch):
    tags = {"models": [
        {"model": "qwen2.5:7b", "digest": QWEN},          # no name
        {"name": "nomic-embed-text:latest", "digest": NOMIC},  # no model
        {"name": "qwen2.5:7b", "digest": "later-entry"},
    ]}
    monkeypatch.setattr(local_models, "_get_json", server(tags=tags))
    block = local_models.snapshot({"ollama/qwen2.5:7b": ["assistant"],
                                   "ollama/nomic-embed-text": ["embedding"]})
    assert block["models"]["ollama/qwen2.5:7b"]["digest"] == QWEN
    assert block["models"]["ollama/nomic-embed-text"]["digest"] == NOMIC


def test_a_tag_is_the_name_without_its_prefix_latest_when_untagged():
    assert local_models.tag_of("ollama/qwen2.5:7b") == "qwen2.5:7b"
    assert local_models.tag_of("ollama_chat/qwen2.5:7b") == "qwen2.5:7b"
    assert local_models.tag_of("ollama/nomic-embed-text") == \
        "nomic-embed-text:latest"
    # A colon in a registry host is not a tag.
    assert local_models.tag_of("ollama/host:5000/team/model") == \
        "host:5000/team/model:latest"
    assert local_models.tag_of("ollama/hf.co/team/model:Q4") == \
        "hf.co/team/model:Q4"


def test_the_server_asked_is_the_kernels_embedding_server():
    assert local_models.base_url(KERNEL) == "http://ollama.test:11434"
    for other in ({}, None, {"embedding": None}, {"embedding": {}},
                  {"embedding": {"ollama_base_url": ""}}, MagicMock()):
        assert local_models.base_url(other) == local_models.DEFAULT_BASE_URL
    assert local_models.snapshot({}, None)["base_url"] == \
        "http://localhost:11434"


def test_a_model_the_server_does_not_list_is_named(monkeypatch):
    monkeypatch.setattr(local_models, "_get_json", server())
    block = local_models.snapshot({"ollama/qwen2.5:7b": ["assistant"],
                                   "ollama/llama3.1:8b": ["judge"]})
    assert block["models"]["ollama/qwen2.5:7b"]["digest"] == QWEN
    assert block["models"]["ollama/llama3.1:8b"] == {
        "roles": ["judge"], "tag": None, "digest": None,
        "error": "llama3.1:8b is not in /api/tags"}
    # In the block's error too, so a reader of the one field, and the
    # cell's log, sees a missing digest.
    assert block["error"] == \
        "ollama/llama3.1:8b: llama3.1:8b is not in /api/tags"
    assert block["ollama_version"] == "0.40.16"


def test_a_run_with_no_local_model_still_records_the_version(monkeypatch):
    transport = server()
    monkeypatch.setattr(local_models, "_get_json", transport)
    block = local_models.snapshot({})
    assert block["ollama_version"] == "0.40.16" and block["models"] == {}
    assert [url.rsplit("/", 1)[1] for url, _ in transport.asked] == \
        ["version"]


@pytest.mark.parametrize("failure", [
    requests.ConnectionError("refused"), requests.Timeout("slow"),
    ValueError("not JSON"), AssertionError("no call expected"),
    KeyError("models"), RuntimeError("x" * 5000),
])
def test_a_server_that_cannot_be_asked_is_recorded_not_raised(
        monkeypatch, failure):
    def get_json(url, timeout):
        raise failure

    monkeypatch.setattr(local_models, "_get_json", get_json)
    block = local_models.snapshot({"ollama/qwen2.5:7b": ["assistant"]})
    assert block["ollama_version"] is None
    assert block["models"]["ollama/qwen2.5:7b"] == {
        "roles": ["assistant"], "tag": None, "digest": None}
    assert type(failure).__name__ in block["error"]
    assert "/api/version" in block["error"] and "/api/tags" in block["error"]
    assert len(block["error"]) <= 2 * local_models.MAX_ERROR + 2
    json.dumps(block)


@pytest.mark.parametrize("version_reply, tags_reply", [
    (MagicMock(), MagicMock()),
    ([], []),
    ({}, {}),
    ({"version": 40}, {"models": "qwen2.5:7b"}),
    ({"version": ""}, {"models": [None, 3, {"name": "qwen2.5:7b"},
                                  {"name": "qwen2.5:7b", "digest": 7},
                                  {"digest": QWEN}]}),
    ({"version": datetime.datetime(2026, 12, 4)},
     {"models": [{"name": "qwen2.5:7b",
                  "digest": datetime.datetime(2026, 12, 4)}]}),
])
def test_a_reply_of_another_shape_is_recorded_and_the_block_stays_json(
        monkeypatch, version_reply, tags_reply):
    """Several tests replace ``requests.get`` with a mock, and the
    installed Ollama client returns datetimes: nothing but strings may
    reach the file, which is written with a plain ``json.dump``."""
    def get_json(url, timeout):
        return version_reply if url.endswith("version") else tags_reply

    monkeypatch.setattr(local_models, "_get_json", get_json)
    block = local_models.snapshot({"ollama/qwen2.5:7b": ["assistant"]})
    assert json.loads(json.dumps(block)) == block
    assert block["ollama_version"] is None
    assert block["models"]["ollama/qwen2.5:7b"]["digest"] is None
    assert "/api/version" in block["error"]


def test_the_transport_is_one_get_with_a_timeout():
    with patch.object(local_models.requests, "get") as get:
        get.return_value.json.return_value = {"version": "1"}
        assert REAL_GET_JSON("http://h/api/version", 3.0) == \
            {"version": "1"}
    get.assert_called_once_with("http://h/api/version", timeout=3.0)
    get.return_value.raise_for_status.assert_called_once_with()


def test_the_log_line_names_the_version_and_short_digests(ollama):
    block = local_models.snapshot(
        local_models.declared(ASSISTANT, None, KERNEL),
        local_models.base_url(KERNEL))
    assert local_models.summary(block) == (
        "local models: Ollama 0.40.16 at http://ollama.test:11434; "
        "ollama/qwen2.5:7b 845dbda0ea48, "
        "ollama/nomic-embed-text 0a109f422b47")
    assert local_models.summary(None) == "local models: not recorded"
    failed = {"ollama_version": None, "base_url": "u", "models": {},
              "error": "/api/version: ConnectionError: refused"}
    assert local_models.summary(failed).endswith(
        "none (/api/version: ConnectionError: refused)")


def test_no_unit_test_asks_the_developers_server():
    """The suite's fixture (tests/conftest.py) replaces the transport:
    without a transport of its own a test records that the server could
    not be asked."""
    block = local_models.snapshot({"ollama/qwen2.5:7b": ["assistant"]})
    assert block["ollama_version"] is None
    assert "no local model server in unit tests" in block["error"]


# -- the results file --------------------------------------------------------

def run_cell(tmp_path, **orchestrator):
    from tests.agents.test_judge_prompt_v2 import PROFILE, TASK

    trial_data = models.SyntheticTrialData(
        profile=PROFILE, task_context=TASK, follow_up_query="q",
        plausible_actions=["a"], user_id="u")
    with patch("benchmarks.shared_memory.run_evaluation."
               "SyntheticDataGenerator") as generator, \
            patch("benchmarks.shared_memory.run_evaluation."
                  "MethodPipeline") as pipeline:
        generator.return_value.generate_trial_data.return_value = trial_data
        pipeline.return_value.run_trial.return_value = PipelineResult(
            profile_result={}, task_result={}, assistant_result={},
            assistant_response="r", latency_seconds=1.0)
        runner = EvaluationOrchestrator(
            trials=1, output_dir=str(tmp_path), write_csv=False,
            condition=None, method="kernel_private", **orchestrator)
        with patch.object(runner.judge, "evaluate",
                          return_value=MagicMock(
                              profile_usage_score=3, task_context_score=3,
                              integration_score=3)):
            runner.run()
    data = json.loads((tmp_path / "results_kernel_private.json").read_text())
    return data["experiment_metadata"]


def test_a_results_file_records_the_block(tmp_path, monkeypatch, ollama):
    monkeypatch.setattr(models, "_config_snapshot", lambda: dict(KERNEL))
    meta = run_cell(tmp_path, assistant_llms=ASSISTANT, judge=False)
    assert meta["local_models"] == {
        "server": "ollama", "base_url": "http://ollama.test:11434",
        "ollama_version": "0.40.16",
        "models": {
            "ollama/qwen2.5:7b": {"roles": ["assistant"],
                                  "tag": "qwen2.5:7b", "digest": QWEN},
            "ollama/nomic-embed-text": {
                "roles": ["embedding"], "tag": "nomic-embed-text:latest",
                "digest": NOMIC}},
        "error": None}


def test_a_cell_is_written_when_the_server_cannot_be_asked(tmp_path,
                                                          monkeypatch):
    monkeypatch.setattr(models, "_config_snapshot", lambda: dict(KERNEL))
    meta = run_cell(tmp_path, assistant_llms=ASSISTANT, judge=False)
    block = meta["local_models"]
    assert block["ollama_version"] is None and block["error"]
    assert block["models"]["ollama/qwen2.5:7b"]["digest"] is None


def test_a_cell_is_written_when_the_helper_itself_fails(tmp_path,
                                                       monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("helper bug")

    monkeypatch.setattr(local_models, "snapshot", broken)
    meta = run_cell(tmp_path, assistant_llms=ASSISTANT, judge=False)
    assert meta["local_models"]["error"] == "RuntimeError: helper bug"
    assert meta["local_models"]["ollama_version"] is None


def orchestrator(tmp_path, **kwargs):
    return EvaluationOrchestrator(
        trials=1, output_dir=str(tmp_path), write_csv=False,
        condition=None, method="kernel_shared", **kwargs)


def test_the_judge_is_listed_only_when_local_and_the_run_was_judged(
        tmp_path, ollama):
    """The judge's model is the judge's own description: ``judge_llms``
    falls back to the assistant's entries and is ignored for a named
    judge, so reading it would list Qwen as the judge of a
    gpt-5.4-judged Qwen cell."""
    named = orchestrator(tmp_path, assistant_llms=ASSISTANT,
                         judge_name="gpt-5.4")
    assert named.judge.describe()["model"] == "azure/gpt-5.4"
    assert named._local_models(KERNEL)["models"][
        "ollama/qwen2.5:7b"]["roles"] == ["assistant"]

    local = orchestrator(tmp_path, assistant_llms=ASSISTANT,
                         judge_llms=[{"name": "qwen2.5:7b",
                                      "backend": "ollama"}])
    assert local._local_models(KERNEL)["models"][
        "ollama/qwen2.5:7b"]["roles"] == ["assistant", "judge"]

    unjudged = orchestrator(tmp_path, assistant_llms=ASSISTANT,
                            judge_llms=[{"name": "qwen2.5:7b",
                                         "backend": "ollama"}], judge=False)
    assert unjudged._local_models(KERNEL)["models"][
        "ollama/qwen2.5:7b"]["roles"] == ["assistant"]


def test_every_place_that_builds_the_metadata_records_the_block():
    """Two functions build ``ExperimentMetadata`` (the method path and
    the older condition path); each must set the block (a source check:
    the condition path's own tests are among the known failures)."""
    tree = ast.parse(inspect.getsource(run_evaluation))
    builders, recorders = set(), set()
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef):
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and getattr(
                    node.func, "id", "") == "ExperimentMetadata":
                builders.add(function.name)
            if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Attribute) and t.attr == "local_models"
                    for t in node.targets) and ast.unparse(node.value) == \
                    "self._local_models(metadata.config_snapshot)":
                recorders.add(function.name)
    assert builders == {"_run_legacy_condition", "_run_method"}
    assert recorders == builders


def test_a_stored_file_keeps_its_own_block_and_an_old_one_has_none(
        monkeypatch):
    """Never a default: a file written before the field loads with
    None, without asking today's server, and a re-validated or re-judged
    file keeps the block of its own run."""
    def no_call(url, timeout):
        raise AssertionError("a stored file asked the server")

    monkeypatch.setattr(local_models, "_get_json", no_call)
    old = {"trials_per_condition": 1, "timestamp": "t", "kernel_url": "u",
           "conditions_run": [], "config_snapshot": {}, "git_commit": None,
           "kernel_git_commit": None}
    assert ExperimentMetadata.model_validate(old).local_models is None
    block = {"server": "ollama", "ollama_version": "0.40.11", "models": {}}
    meta = ExperimentMetadata.model_validate({**old, "local_models": block})
    again = ExperimentMetadata.model_validate_json(meta.model_dump_json())
    assert again.local_models == block
    assert again.model_copy(update={"rejudge": {}}).local_models == block


def test_the_cells_log_names_the_block_and_warns_on_an_error(
        tmp_path, monkeypatch, caplog):
    import logging

    runner = orchestrator(tmp_path, assistant_llms=ASSISTANT, judge=False)
    monkeypatch.setattr(local_models, "_get_json", server())
    with caplog.at_level(logging.INFO, logger=run_evaluation.logger.name):
        runner._local_models(KERNEL)
    lines = [(r.levelno, r.getMessage()) for r in caplog.records
             if "local models:" in r.getMessage()]
    assert lines == [(logging.INFO, local_models.summary(
        local_models.snapshot(local_models.declared(ASSISTANT, None, KERNEL),
                              local_models.base_url(KERNEL))))]
    caplog.clear()
    monkeypatch.setattr(local_models, "_get_json", server(tags={"models": []}))
    with caplog.at_level(logging.INFO, logger=run_evaluation.logger.name):
        runner._local_models(KERNEL)
    assert [r.levelno for r in caplog.records
            if "local models:" in r.getMessage()] == [logging.WARNING]


def test_the_legacy_condition_file_records_the_block(tmp_path, monkeypatch):
    """The ``--condition`` path writes results.json itself (the source
    check above pins that it sets the block; this, that the file holds
    it)."""
    from tests.agents.test_judge_prompt_v2 import PROFILE, TASK

    monkeypatch.setattr(local_models, "_get_json", server())
    monkeypatch.setattr(models, "_config_snapshot", lambda: dict(KERNEL))
    trial_data = models.SyntheticTrialData(
        profile=PROFILE, task_context=TASK, follow_up_query="q",
        plausible_actions=["a"], user_id="u")
    with patch("benchmarks.shared_memory.run_evaluation."
               "SyntheticDataGenerator") as generator, \
            patch("benchmarks.shared_memory.run_evaluation."
                  "AgentPipeline") as pipeline:
        generator.return_value.generate_trial_data.return_value = trial_data
        pipeline.return_value.run_trial.return_value = PipelineResult(
            profile_result={}, task_result={}, assistant_result={},
            assistant_response="r", latency_seconds=1.0)
        runner = EvaluationOrchestrator(
            trials=1, output_dir=str(tmp_path), write_csv=False,
            condition="phase1", assistant_llms=ASSISTANT, judge=False)
        runner.run()
    data = json.loads((tmp_path / "results.json").read_text())
    block = data["experiment_metadata"]["local_models"]
    assert block["ollama_version"] == "0.40.16"
    assert block["models"]["ollama/qwen2.5:7b"]["digest"] == QWEN


def test_a_rejudged_file_keeps_its_sources_block():
    """``rejudge.py`` re-validates a stored file and writes a new one:
    the block is the source run's, not the re-judge's."""
    from benchmarks.shared_memory import rejudge
    from benchmarks.shared_memory.judge import make_judge
    from benchmarks.shared_memory.models import ExperimentResults

    block = {"server": "ollama", "ollama_version": "0.40.11",
             "models": {"ollama/qwen2.5:7b": {"roles": ["assistant"],
                                              "tag": "qwen2.5:7b",
                                              "digest": QWEN}},
             "error": None}
    source = ExperimentResults.model_validate({
        "experiment_metadata": {
            "trials_per_condition": 1, "timestamp": "t", "kernel_url": "u",
            "conditions_run": ["kernel_shared"], "config_snapshot": {},
            "git_commit": None, "kernel_git_commit": None,
            "local_models": block},
        "conditions": []})
    judge = make_judge(None, [{"name": "gpt-4o", "backend": "azure"}], 1)
    meta = rejudge.rejudged_metadata(source, judge, "src.json", None)
    assert meta.local_models == block



@pytest.mark.parametrize("tags, message", [
    ({}, "no models list"),
    ({"models": [{"name": "qwen2.5:7b", "digest": ""}]}, "/api/tags"),
])
def test_a_tags_reply_without_a_list_or_a_digest_is_an_error(
        monkeypatch, tags, message):
    monkeypatch.setattr(local_models, "_get_json", server(tags=tags))
    block = local_models.snapshot({"ollama/qwen2.5:7b": ["assistant"]})
    assert block["models"]["ollama/qwen2.5:7b"]["digest"] is None
    assert message in block["error"]
