"""The memory library on LangGraph (NeurIPS Subtask 22; AIOS
docs/SECOND_RUNTIME.md, "What keeps it at parity" and "Decisions").

In-process: the layer over the in-memory provider (made to commit like
a real store, so the barrier is not bypassed) and a scripted model; the
socket test runs the layer's real server in a thread.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from aios.memory.pipeline import MemoryPipeline, PipelineSettings
from aios.memory.providers.in_house import InHouseProvider

from cerebrum.runtimes.langgraph import agents as lg
from cerebrum.runtimes.langgraph.graph import build_graph, run_turn
from cerebrum.runtimes.langgraph.handle import (
    AgentMemory,
    LayerConnection,
    LayerControl,
)
from cerebrum.runtimes.langgraph.layer import (
    MemoryLayer,
    serve_forever,
    settings_report,
)
from cerebrum.runtimes.langgraph.model import ModelConfig, OllamaRoute

ROOT = Path(__file__).resolve().parents[2]
MEMORY = {
    "provider": "in-house", "auto_inject": True, "auto_extract": True,
    "relevance_threshold": 0.0, "max_injected_memories": 5,
    "max_memory_tokens": 1500,
    "write_barrier": {"enabled": True, "timeout_ms": 5000},
    "identity": {"casefold": True, "email_domains": ["users.example"]},
}
MODEL = ModelConfig(model="qwen2.5:7b", digest="d1")
PROFILE = {"user_name": "Ada Lovelace", "preferred_tools": ["vim"],
           "preferred_language": "Python", "response_style": "brief"}
TASK = {"current_project": "Engine", "active_experiment": "loops",
        "goals": ["run"], "blockers": [], "next_steps": ["test"]}


class SlowStore(InHouseProvider):
    """The in-memory store, committing like a real one (the barrier
    waits), each add taking ``delay`` seconds."""
    synchronous_commit = False
    delay = 0.0

    def add(self, *args, **kwargs):
        time.sleep(self.delay)
        return super().add(*args, **kwargs)


class ScriptedChat:
    """A chat model that answers a writer's schema from its input and
    an answer with the block it was sent."""

    def __init__(self, echo=True):
        self.requests = []
        self.echo = echo

    def invoke(self, messages, **kwargs):
        from langchain_core.messages import AIMessage
        self.requests.append((messages, kwargs))
        fmt = kwargs.get("response_format")
        if fmt:
            props = fmt["json_schema"]["schema"]["properties"]
            given = json.loads(messages[-1].content)
            text = json.dumps({k: given.get(k, "") for k in props})
        else:
            system = "\n".join(m.content for m in messages
                               if m.type == "system")
            text = "A.\n" + system if self.echo else "A."
        return AIMessage(content=text, usage_metadata={
            "input_tokens": 3, "output_tokens": 2, "total_tokens": 5})


class Direct:
    """A ``LayerConnection`` that calls the layer in this process."""

    def __init__(self, layer):
        self.layer = layer

    def call(self, op, agent_name, session_token, params):
        return self.layer.serve(agent_name, session_token, op,
                                dict(params))


def layer(echo=True, **memory):
    config = {**MEMORY, **memory}
    return MemoryLayer(config, tempfile.mkdtemp(prefix="lgs-"), MODEL,
                       provider=SlowStore(),
                       model=OllamaRoute(MODEL, ScriptedChat(echo)))


def shared_agents(the_layer):
    conn = Direct(the_layer)
    return {
        "profile_agent": lg.SharedProfileAgent(
            "profile_agent", AgentMemory("profile_agent", conn)),
        "task_agent": lg.SharedTaskAgent(
            "task_agent", AgentMemory("task_agent", conn)),
        "assistant_agent": lg.SharedAssistantAgent(
            "assistant_agent", AgentMemory("assistant_agent", conn)),
    }


def run_trial(the_layer, agents, user, token=None, variants=None):
    """The runner's trial: each agent's turn as its own graph run."""
    from benchmarks.shared_memory.pipeline import VariantRunner

    records = {}
    runner = VariantRunner(variants, "kernel")

    def turn(name):
        def work(task_input, context):
            agents[name].memory.session_token = context.session_token
            try:
                return runner.run(name, agents[name], task_input)
            finally:
                agents[name].memory.session_token = None
        return work

    app = build_graph({n: turn(n) for n in agents}, records)
    for agent in agents.values():
        agent.user_id = user
        agent.llms = [{"name": "qwen2.5:7b", "backend": "ollama",
                       "temperature": 0.0, "seed": 20261105}]
    out = {}
    for name, given in (("profile_agent", json.dumps(PROFILE)),
                        ("task_agent", json.dumps(TASK)),
                        ("assistant_agent", "What should I do next?")):
        out[name] = run_turn(app, records, name, given, token,
                             f"{user}:{name}")
    the_layer.drain()
    return out, app


# -- The layer imports nothing of the kernel ---------------------------

def test_langgraph_code_loads_no_kernel_module():
    """A fresh interpreter builds the layer and the three loci's agents
    and loads no AIOS kernel module (the library and providers only)."""
    code = """
import sys
import tempfile
from cerebrum.runtimes.langgraph import agents, graph, handle, layer, model
from cerebrum.runtimes.langgraph import runner, sandbox, wire
from benchmarks.shared_memory import langgraph_cell
from aios.memory.providers.in_house import InHouseProvider
m = model.ModelConfig(model="qwen2.5:7b")
layer.MemoryLayer({"provider": "in-house", "auto_inject": True},
                  tempfile.mkdtemp(), m, provider=InHouseProvider(),
                  model=object())
banned = ("aios.memory.manager", "aios.memory.context_injector",
          "aios.memory.conversation_extractor", "aios.syscall",
          "aios.scheduler", "aios.config", "aios.llm_core", "aios.hooks",
          "runtime")
print(sorted(n for n in sys.modules
             if any(n == b or n.startswith(b + ".") for b in banned)))
"""
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().splitlines()[-1] == "[]"


# -- Parity with a direct library call ---------------------------------

@pytest.mark.parametrize("seed", range(20))
def test_the_layers_injection_equals_the_librarys(seed):
    """For seeded users, the messages the layer sends the model equal a
    direct ``MemoryPipeline.inject`` over the same rows, byte for byte,
    and the diagnostics agree without their timings."""
    the_layer = layer()
    user = f"user{seed}"
    for i in range(seed % 4 + 1):
        the_layer.serve("profile_agent", None, "write", {
            "content": f"fact {seed}-{i} about tools",
            "metadata": {"user_id": user, "sharing_policy": "shared"}})
    the_layer.drain()
    messages = [{"role": "system", "content": "You help."},
                {"role": "user", "content": f"tools? {seed}"}]
    # The direct call first: the layer's chat then stores its turn.
    direct = MemoryPipeline(the_layer.host.provider,
                            the_layer.host.pipeline_settings(),
                            barrier=None, tombstones=None)
    sent, diagnostics = direct.inject(
        "assistant_agent", messages, user_id=user, k=5, max_tokens=1500,
        barrier_snapshot=0)
    reply = the_layer.chat("assistant_agent", None, messages,
                           user_id=user)
    assert reply["request"]["messages"] == sent
    timings = {"barrier_wait_ms", "search_ms", "select_ms", "format_ms",
               "fetch_started_at", "barrier_snapshot", "barrier_waits"}
    got = reply["injection_diagnostics"]
    assert {k: v for k, v in got.items() if k not in timings} == {
        k: v for k, v in diagnostics.items() if k not in timings}


def test_the_layer_accepts_as_the_kernel_does():
    """The layer's acceptance is the library's (``bind_request``, then
    ``stamp_request``, then ``serve_request``): a write's stamp, the
    key its release uses and its row are those of the host's own
    sequence on the same request."""
    from aios.memory.pipeline.host import HostQuery, HostRequest

    the_layer = layer()
    token = the_layer.host.open_session("Ada@users.example")
    reply = the_layer.serve("profile_agent", token, "write", {
        "content": "likes tea",
        "metadata": {"user_id": "ADA", "sharing_policy": "shared"}})
    assert reply["success"] and "identity_overridden" not in reply
    other = layer()
    token2 = other.host.open_session("Ada@users.example")
    request = HostRequest("profile_agent", HostQuery("add_memory", {
        "content": "likes tea",
        "metadata": {"user_id": "ADA", "sharing_policy": "shared"}}),
        session_token=token2)
    other.host.bind_request(request.query, token2)
    other.host.stamp_request(request)
    assert other.host.serve_request(request)["success"]
    rows = [r["metadata"]["user_id"] for r in
            the_layer.host.audit_rows("ada")["rows"]]
    assert rows == [r["metadata"]["user_id"] for r in
                    other.host.audit_rows("ada")["rows"]] == ["ada"]
    assert the_layer.host.barrier.stats() == other.host.barrier.stats()


# -- Difference 1: one barrier ------------------------------------------

def test_a_read_waits_for_another_agents_accepted_write():
    """Through the layer a read accepted during another agent's slow
    write waits and sees it; a replicated reader's own barrier does
    not know the write, and misses it."""
    the_layer = layer()
    the_layer.host.provider.delay = 0.5
    writing = threading.Thread(target=the_layer.serve, args=(
        "profile_agent", None, "write",
        {"content": "likes tea", "metadata": {
            "user_id": "u1", "sharing_policy": "shared"}}))
    writing.start()
    time.sleep(0.1)  # the write is accepted, not committed
    found = the_layer.serve("assistant_agent", None, "search", {
        "content": "tea", "user_id": "u1", "sharing_policy": "shared"})
    writing.join()
    assert len(found["search_results"]) == 1

    store = SlowStore()
    store.delay = 0.5
    writer = MemoryPipeline(store, PipelineSettings())
    reader = MemoryPipeline(store, PipelineSettings())
    from aios.memory.pipeline import note_from_request
    note = note_from_request({"content": "likes tea", "metadata": {
        "user_id": "u1", "sharing_policy": "shared"}})
    writing = threading.Thread(target=writer.write,
                               args=("profile_agent", "u1", note))
    writing.start()
    time.sleep(0.1)
    rows, _ = reader.retrieve("assistant_agent", "u1", "tea", k=5,
                              include_shared=True)
    writing.join()
    assert rows == []


# -- Identity binding ----------------------------------------------------

def test_a_write_claiming_another_user_lands_in_the_sessions_user():
    the_layer = layer()
    token = the_layer.host.open_session("alice")
    reply = the_layer.serve("profile_agent", token, "write", {
        "content": "likes tea",
        "metadata": {"user_id": "bob", "sharing_policy": "shared"}})
    assert reply["identity_overridden"] == {"claimed": "bob",
                                            "bound": "alice"}
    assert the_layer.host.audit_rows("bob")["rows"] == []
    assert len(the_layer.host.audit_rows("alice")["rows"]) == 1
    started = time.perf_counter()
    found = the_layer.serve("assistant_agent", token, "search", {
        "content": "tea", "user_id": "alice", "sharing_policy": "shared"})
    assert time.perf_counter() - started < 1.0
    assert len(found["search_results"]) == 1


def test_an_unknown_session_is_refused():
    from aios.memory.pipeline import UnknownSession

    the_layer = layer()
    with pytest.raises(UnknownSession):
        the_layer.serve("profile_agent", "never-opened", "write",
                        {"content": "x", "metadata": {"user_id": "a"}})


# -- A trial through the graph ------------------------------------------

def test_a_shared_trial_through_the_graph():
    the_layer = layer()
    token = the_layer.host.open_session("u7")
    out, _ = run_trial(the_layer, shared_agents(the_layer), "u7", token)
    assert out["profile_agent"]["stored_rows"] == 1
    assert out["task_agent"]["stored_rows"] == 1
    diagnostics = out["assistant_agent"]["injection_diagnostics"]
    assert diagnostics["injected_count"] == 2
    assert "Ada Lovelace" in out["assistant_agent"]["result"]
    counts = the_layer.control("counts", {"user_id": "u7"})
    assert counts == {"chat_json": 2, "search": 2, "write": 2,
                      "chat": 1, "turn": 1}
    rows = the_layer.host.audit_rows("u7")["rows"]
    assert sorted(r["metadata"]["memory_type"] for r in rows) == [
        "conversation", "profile", "task_context"]


def test_no_block_reaches_the_graphs_state():
    """A node returns only the reply's text; the block and the
    diagnostics leave through the record, so neither the run's output
    nor the updates it streams hold the block."""
    the_layer = layer(echo=False)
    agents = shared_agents(the_layer)
    out, app = run_trial(the_layer, agents, "u8")
    block = out["assistant_agent"]["injection_diagnostics"]["block_text"]
    assert block
    records = {}
    from cerebrum.runtimes.langgraph.graph import TurnContext
    streamed = list(app.stream(
        {"agent": "assistant_agent", "input": "What next?"},
        context=TurnContext(None, "t-stream"), stream_mode="updates"))
    text = json.dumps(streamed, default=str)
    assert block not in text and "Known about this user" not in text


def test_the_graph_has_no_store_and_no_checkpointer():
    app = build_graph({"a": lambda text, ctx: {"result": text}}, {})
    assert app.checkpointer is None
    assert app.store is None


@pytest.mark.parametrize("code, check", [
    ("V1", lambda w: w["task_agent"]["written"]["sharing_policy"]
     == "private"),
    ("V3", lambda w: "sharing_policy" not in
     (w["task_agent"]["written"] or {})
     or w["task_agent"]["written"].get("sharing_policy") != "shared"),
    ("V5", lambda w: True),
])
def test_a_writer_variant_reaches_a_shared_agent(code, check):
    """A variant reaches the shared writers through the kernel's seams
    (``create_memory`` of their module), as the kernel's writers."""
    the_layer = layer()
    out, _ = run_trial(the_layer, shared_agents(the_layer), "u9",
                       variants={"task_agent": code})
    assert check(out)
    rows = the_layer.host.audit_rows("u9")["rows"]
    task = [r for r in rows
            if r["metadata"].get("memory_type") == "task_context"
            or r["metadata"].get("owner_agent") == "task_agent"]
    assert task
    if code == "V5":
        assert task[0]["content"].startswith("{")


def test_a_v2_alias_is_the_same_user_and_no_override():
    the_layer = layer()
    token = the_layer.host.open_session("u10")
    out, _ = run_trial(the_layer, shared_agents(the_layer), "u10", token,
                       variants={"profile_agent": "V2"})
    diagnostics = out["assistant_agent"]["injection_diagnostics"]
    assert "identity_overridden" not in diagnostics
    assert diagnostics["injected_count"] == 2


def test_a_v4_consumers_settings_are_not_applied():
    the_layer = layer()
    out, _ = run_trial(the_layer, shared_agents(the_layer), "u11",
                       variants={"assistant_agent": "V4"})
    diagnostics = out["assistant_agent"]["injection_diagnostics"]
    assert diagnostics["consumer_config"]["applied"] is False
    assert diagnostics["injected_count"] == 2


# -- The model --------------------------------------------------------

def test_every_call_sets_the_recorded_options():
    chat = ScriptedChat()
    route = OllamaRoute(MODEL, chat)
    route.chat([{"role": "user", "content": "hi"}])
    assert chat.requests[-1][1]["options"] == {
        "num_ctx": 16384, "temperature": 0.0, "seed": 20261105}
    route.chat([{"role": "user", "content": "hi"}],
               llms=[{"temperature": 0.7, "seed": 20261106}])
    assert chat.requests[-1][1]["options"] == {
        "num_ctx": 16384, "temperature": 0.7, "seed": 20261106}
    assert route.calls == 2


def test_chat_ollama_sends_the_options_and_the_schema():
    """``ChatOllama`` puts the per-call options and the response
    format's schema into its request to Ollama."""
    from langchain_ollama import ChatOllama
    from cerebrum.example.agents.writer_formats import PROFILE_FORMAT
    from cerebrum.runtimes.langgraph.model import to_langchain

    model = ChatOllama(model="qwen2.5:7b")
    params = model._chat_params(
        to_langchain([{"role": "system", "content": "a"},
                      {"role": "system", "content": "b"},
                      {"role": "user", "content": "c"}]),
        options={"num_ctx": 16384, "temperature": 0.0, "seed": 1},
        response_format=PROFILE_FORMAT)
    assert params["options"] == {"num_ctx": 16384, "temperature": 0.0,
                                 "seed": 1}
    assert params["format"] == PROFILE_FORMAT["json_schema"]["schema"]
    assert [m["role"] for m in params["messages"]] == [
        "system", "system", "user"]


def test_the_settings_report_is_what_replicated_agents_read():
    report = settings_report(MEMORY)
    from cerebrum.example.agents.native import backends
    assert report["pipeline"]["max_injected_memories"] == 5
    assert report["identity"]["email_domains"] == ["users.example"]
    backends.NativeSettings.from_kernel_config(report)
    PipelineSettings.from_memory_config(report["pipeline"])


# -- The replicated path is untouched (R4) -------------------------------

def test_a_replicated_agent_builds_no_host_and_shares_nothing(tmp_path,
                                                              monkeypatch):
    from aios.memory.pipeline import host as host_module
    from cerebrum.example.agents.replicated.agents import ReplicatedMemory

    report = settings_report(MEMORY)
    built = []
    monkeypatch.setattr(host_module.MemoryHost, "__init__",
                        lambda self, *a, **k: built.append(self))
    one = ReplicatedMemory("inhouse", report, provider=InHouseProvider(),
                           tombstones_path=str(tmp_path / "t.sqlite"))
    two = ReplicatedMemory("inhouse", report, provider=InHouseProvider(),
                           tombstones_path=str(tmp_path / "t.sqlite"))
    assert built == []
    assert isinstance(one.pipeline, MemoryPipeline)
    assert one.pipeline.barrier is not two.pipeline.barrier
    assert one.pipeline.resolver is not two.pipeline.resolver
    assert one.pipeline.quota is not two.pipeline.quota


# -- The real server ------------------------------------------------------

def test_the_layers_sockets(tmp_path):
    """Over the real sockets: an agent's call through its handle, the
    deployment's calls on the other socket, and a wrong key refused."""
    import tempfile
    sockets = tempfile.mkdtemp(prefix="lgt-", dir="/tmp")
    agents_sock = os.path.join(sockets, "a.sock")
    control_sock = os.path.join(sockets, "c.sock")
    the_layer = layer()
    ready = threading.Event()
    threading.Thread(target=serve_forever, args=(
        the_layer, agents_sock, control_sock, b"agents", b"control",
        ready), daemon=True).start()
    assert ready.wait(10)
    control = LayerControl(control_sock, b"control")
    token = control.call("open_session", user_id="u12")["session_token"]
    handle = AgentMemory("profile_agent",
                         LayerConnection(agents_sock, b"agents"))
    handle.session_token = token
    reply = handle.write("likes tea", {"user_id": "u12",
                                       "sharing_policy": "shared"})
    assert reply["success"]
    assert len(control.call("audit", user_id="u12")["rows"]) == 1
    assert control.call("counts", user_id="u12") == {"write": 1}
    from multiprocessing import AuthenticationError
    with pytest.raises(AuthenticationError):
        LayerConnection(agents_sock, b"wrong")
    # The agents' socket serves no deployment call.
    with pytest.raises(Exception):
        LayerConnection(agents_sock, b"agents").call(
            "open_session", agent_name="x", session_token=None,
            params={"user_id": "u13"})
    control.call("stop")


# -- No SDK request -----------------------------------------------------

def test_the_agents_process_refuses_every_sdk_request():
    code = """
from cerebrum.runtimes.langgraph import runner
from cerebrum.llm import apis
from cerebrum.memory import apis as mem
runner._refuse_sdk()
for call in (lambda: apis.llm_chat(agent_name="a", messages=[]),
             lambda: mem.create_memory("a", "x", {})):
    try:
        call()
    except runner.SdkRequestRefused:
        print("refused")
"""
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                         capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["refused", "refused"], out.stderr


# -- The sandbox (macOS) ------------------------------------------------

def test_the_sandbox_denies_the_store_and_the_network(tmp_path):
    """On macOS the sandbox denies both; elsewhere (CI's Linux runners)
    it reports itself unavailable, so a shared cell refuses to start
    unless told to run without it, and records which it did."""
    from cerebrum.runtimes.langgraph import sandbox

    if sys.platform != "darwin":
        assert not sandbox.available()
        return
    assert sandbox.available()
    store = tmp_path / "store"
    store.mkdir()
    result = sandbox.probe(str(store), str(tmp_path / "a.sock"),
                           "http://127.0.0.1:11434")
    assert result["store"] == "PermissionError"
    assert result["model_server"] == "PermissionError"
    # Armed only when the server answered outside the sandbox.
    assert result["armed"] is (result["outside"] == "connected")


@pytest.mark.parametrize("method, cell", [
    ("lg_shared_inhouse", ("kernel", "inhouse")),
    ("lg_replicated_inhouse", ("replicated", "inhouse")),
    ("lg_native_inhouse", ("native", "inhouse")),
])
def test_the_reports_read_the_langgraph_cells_by_locus(method, cell):
    from benchmarks.shared_memory import heterogeneity_report as hr
    from benchmarks.shared_memory.conditions import locus_of

    assert hr.cell_of({"config_snapshot": {"provider": "mem0"}},
                      method) == cell
    assert locus_of(method) == cell[0]


# -- Review fixes (rule 6) ------------------------------------------------

def test_a_v2_writers_calls_count_to_the_canonical_user():
    """FC5: a V2 alias's calls count to the user's canonical id."""
    the_layer = layer()
    token = the_layer.host.open_session("u20")
    run_trial(the_layer, shared_agents(the_layer), "u20", token,
              variants={"profile_agent": "V2"})
    counts = the_layer.control("counts", {"user_id": "u20"})
    assert counts["chat_json"] == 2 and counts["write"] == 2


def test_the_counts_wait_for_the_turn():
    """FC5: the turn stored after the reply is counted before the counts
    are read (they drain the layer's background writes)."""
    the_layer = layer()
    the_layer.host.provider.delay = 0.3
    the_layer.chat("assistant_agent", None,
                   [{"role": "user", "content": "hi"}], user_id="u21")
    assert the_layer.control("counts", {"user_id": "u21"}).get("turn") == 1


def test_a_failed_turn_is_released_under_the_canonical_user():
    the_layer = layer()

    def broken(*args, **kwargs):
        raise RuntimeError("store down")
    # An exception that escapes the library's write (which releases a
    # failed store write itself).
    the_layer.host.serve_request = broken
    the_layer.chat("assistant_agent", None,
                   [{"role": "user", "content": "hi"}], user_id="Alice")
    the_layer.drain()
    assert the_layer.host.barrier.stats()["pending_by_user"] == {}


def test_an_agents_call_without_a_session_is_refused():
    the_layer = layer()
    the_layer.require_session = True
    with pytest.raises(PermissionError):
        the_layer.serve("profile_agent", None, "search",
                        {"content": "x", "user_id": "someone"})
    with pytest.raises(PermissionError):
        the_layer.chat("assistant_agent", None,
                       [{"role": "user", "content": "x"}], user_id="x")


def test_the_layers_store_gets_the_kernels_inhouse_settings():
    from cerebrum.runtimes.langgraph.layer import store_settings

    config = {"chroma_inhouse": {"path": "/kernel/path",
                                 "collection_prefix": "p_"}}
    got = store_settings(config, "/layer")["chroma_inhouse"]
    assert got == {"path": "/layer/chroma", "collection_prefix": "p_"}


@pytest.mark.parametrize("result, armed", [
    ({"store": "PermissionError", "model_server": "PermissionError",
      "outside": "connected"}, True),
    ({"store": "PermissionError", "model_server": "ConnectionRefusedError",
      "outside": "connected"}, False),
    ({"store": "FileNotFoundError", "model_server": "PermissionError",
      "outside": "connected"}, False),
    ({"store": "PermissionError", "model_server": "PermissionError",
      "outside": "ConnectionRefusedError"}, False),
])
def test_the_sandbox_is_armed_only_by_its_own_denials(result, armed):
    from cerebrum.runtimes.langgraph import sandbox

    assert sandbox.armed(result) is armed


def test_the_agents_process_keeps_native_output_off_the_protocol():
    """Anything written to file descriptor 1 in the agents' process goes
    to standard error, not into the protocol stream."""
    code = """
import os, sys
from cerebrum.runtimes.langgraph import runner
out = runner.protocol_stream()
os.write(1, b"native noise\\n")
out.write("protocol\\n"); out.flush()
"""
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                          capture_output=True, text=True, timeout=60)
    assert done.stdout == "protocol\n", done.stdout
    assert "native noise" in done.stderr


def test_a_shared_agents_error_is_its_result_as_the_kernels():
    """As AIOS's kernel agents: an exception is the turn's result."""
    the_layer = layer()
    agents = shared_agents(the_layer)

    def broken(*args, **kwargs):
        raise RuntimeError("layer down")
    agents["assistant_agent"].memory.chat = broken
    agents["profile_agent"].memory.chat_json = broken
    agents["assistant_agent"].user_id = "u22"
    agents["profile_agent"].user_id = "u22"
    assert agents["assistant_agent"].run("hi")["result"].startswith(
        "Error: ")
    result = agents["profile_agent"].run(json.dumps(PROFILE))
    assert result["writer_failed"] or result["result"].startswith("Error")


# -- Verification fixes (rule 6) -----------------------------------------

def test_a_shared_writers_error_keeps_its_extraction_report():
    """A write that raises is the writer's result, as the kernel's, with
    the extraction's report (its attempts), so FC5 counts its calls."""
    the_layer = layer()
    agents = shared_agents(the_layer)
    writer = agents["profile_agent"]
    writer.user_id = "u30"

    def broken(*args, **kwargs):
        raise RuntimeError("layer down")
    writer.memory.search = broken
    result = writer.run(json.dumps(PROFILE))
    assert result["result"] == "Error: layer down"
    assert len(result["writer_attempt_settings"]) == 1


def test_a_closed_session_is_refused_for_every_agent_call():
    from aios.memory.pipeline import UnknownSession

    the_layer = layer()
    the_layer.require_session = True
    token = the_layer.host.open_session("u31")
    the_layer.host.close_session(token)
    for call in (
            lambda: the_layer.serve("a", token, "chat_json", {
                "messages": [{"role": "user", "content": "{}"}],
                "response_format": None}),
            lambda: the_layer.serve("a", token, "search",
                                    {"content": "x"})):
        with pytest.raises(UnknownSession):
            call()


class _FakeCell:
    locus = "shared"
    report = {"pipeline_version": "harness"}
    layer_report = {"pipeline_version": "layer"}

    def __init__(self, out, locus="shared"):
        self.out, self.locus = out, locus

    def trial(self, *args):
        return self.out

    def runtime_record(self):
        return {"runtime": "langgraph"}


def _cell_out(locus):
    writer = {"written": {"owner_agent": "p", "memory_type": "profile",
                          "sharing_policy": "shared", "user_id": "u"},
              "stored_rows": 1, "writer_attempt_settings": [{}],
              "token_usage": None}
    assistant = {"result": "A.", "injection_diagnostics": {},
                 "turn_seconds": 1.0,
                 "timing": {"retrieve_seconds": 0.1, "llm_seconds": 0.2},
                 "backend_usage": {"embedding_tokens": {"calls": 9}}}
    out = {"results": {"profile_agent": writer, "task_agent": writer,
                       "assistant_agent": assistant},
           "codes": {}, "not_applied": {}, "user_ids": ["u"]}
    if locus == "shared":
        out["layer_cost"] = {"backend_llm_tokens": {},
                             "embedding_tokens": {"calls": 4}}
    else:
        out["backend_usage"] = {"backend_llm_tokens": {},
                                "embedding_tokens": {"calls": 7}}
    return out


@pytest.mark.parametrize("locus, method, version, calls", [
    ("shared", "lg_shared_inhouse", "layer", 4),
    ("replicated", "lg_replicated_inhouse", None, 7),
])
def test_the_trial_reads_the_layers_version_and_the_agents_usage(
        locus, method, version, calls):
    """FC4 reads the layer process's own library version; a replicated
    trial's backend usage is the agents' process's count."""
    from benchmarks.shared_memory.models import (
        SyntheticProfile, SyntheticTaskContext, SyntheticTrialData)
    from benchmarks.shared_memory.pipeline import MethodPipeline

    pipeline = MethodPipeline(method)
    pipeline._langgraph_cell = _FakeCell(_cell_out(locus), locus)
    pipeline._variants = None
    trial = SyntheticTrialData(
        user_id="u", profile=SyntheticProfile(**PROFILE),
        task_context=SyntheticTaskContext(**TASK),
        follow_up_query="next?", plausible_actions=[])
    result = pipeline.run_trial(trial)
    assert result.pipeline_version == version
    assert result.embedding_tokens.calls == calls
    # The shared consumer's latency is its turn; its injection is the
    # layer's, reported as the kernel's (P02, P03).
    if locus == "shared":
        assert result.latency_seconds == 1.0
        assert result.retrieval_log.injection_status == "confirmed"
    else:
        assert result.latency_seconds == pytest.approx(0.3)


def test_a_writers_error_text_reaches_the_runtime_record():
    """P04: a writer's caught error reaches ``runtime.stored``, which the
    analysis reads."""
    from benchmarks.shared_memory.models import (
        SyntheticProfile, SyntheticTaskContext, SyntheticTrialData)
    from benchmarks.shared_memory.pipeline import MethodPipeline

    out = _cell_out("shared")
    out["results"]["profile_agent"] = {"result": "Error: layer down",
                                       "written": None}
    pipeline = MethodPipeline("lg_shared_inhouse")
    pipeline._langgraph_cell = _FakeCell(out)
    pipeline._variants = None
    result = pipeline.run_trial(SyntheticTrialData(
        user_id="u", profile=SyntheticProfile(**PROFILE),
        task_context=SyntheticTaskContext(**TASK),
        follow_up_query="next?", plausible_actions=[]))
    assert result.runtime["stored"]["profile_agent"] == "Error: layer down"


# -- Mutation survivors pinned (rule 6) --------------------------------

def test_sdk_requests_are_refused_even_when_the_apis_load_later():
    """The agents' process refuses SDK requests before the agents import
    the SDK's API modules (R01)."""
    code = """
from cerebrum.runtimes.langgraph import runner
runner._refuse_sdk()
from cerebrum.llm import apis
from cerebrum.memory import apis as mem
for call in (lambda: apis.llm_chat(agent_name="a", messages=[]),
             lambda: mem.create_memory("a", "x", {})):
    try:
        call()
    except runner.SdkRequestRefused:
        print("refused")
"""
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                         capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["refused", "refused"], out.stderr


def test_the_runner_applies_variants_in_the_shared_locus(monkeypatch):
    """The shared locus's variants are applied as the kernel's (R05)."""
    from cerebrum.runtimes.langgraph import runner

    the_layer = layer()
    monkeypatch.setattr(runner, "build_agents",
                        lambda setup: shared_agents(the_layer))
    cell = runner.Cell({"locus": "shared", "llms": None})
    token = the_layer.host.open_session("u40")
    out = cell.trial({
        "user_id": "u40", "profile": json.dumps(PROFILE),
        "task": json.dumps(TASK), "query": "next?",
        "variants": {"task_agent": "V1", "assistant_agent": "V4"},
        "session_token": token, "extra_metadata": {}})
    assert out["codes"] == {"task_agent": "V1", "assistant_agent": "V4"}
    assert out["results"]["task_agent"]["written"]["sharing_policy"] == \
        "private"


def test_the_extractor_sends_each_attempts_decoding():
    """A retry's raised temperature and moved seed reach the model (A09)."""
    sent = []

    def call(messages, llms, fmt):
        sent.append(llms)
        return {"response": {"response_message": "not json"},
                "token_usage": None}
    from cerebrum.example.agents.writer_formats import PROFILE_FORMAT
    extractor = lg.LangGraphExtractor("profile", "p", PROFILE_FORMAT, call)
    extractor.llms = [{"name": "q", "temperature": 0.0, "seed": 1}]
    extractor.extract("{}")
    assert sent[0][0]["seed"] == 1 and sent[1][0]["seed"] == 2
    assert sent[1][0]["temperature"] != 0.0


def test_the_route_reports_token_usage_by_kind():
    reply = OllamaRoute(MODEL, ScriptedChat()).chat(
        [{"role": "user", "content": "hi"}])
    assert reply["token_usage"] == {"prompt_tokens": 3,
                                    "completion_tokens": 2,
                                    "total_tokens": 5}


def test_an_own_model_assistant_records_its_request(tmp_path):
    """FC11 compares the replicated consumer's request (A08)."""
    from cerebrum.example.agents.replicated.agents import ReplicatedMemory

    memory = ReplicatedMemory("inhouse", settings_report(MEMORY),
                              provider=InHouseProvider(),
                              tombstones_path=str(tmp_path / "t.sqlite"))
    route = OllamaRoute(MODEL, ScriptedChat())
    agent = lg.LGReplicatedAssistantAgent("assistant_agent", memory, route)
    agent.user_id = "u41"
    result = agent.run("hi")
    assert result["model_request"] == route.last_request is not None


def test_a_cell_refuses_to_start_while_a_kernel_answers():
    """FC2's check in the cell (C01)."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from benchmarks.shared_memory.langgraph_cell import (
        KernelListening, check_no_kernel)

    class Status(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), Status)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(KernelListening):
            check_no_kernel(f"http://127.0.0.1:{server.server_port}")
    finally:
        server.shutdown()
    check_no_kernel(f"http://127.0.0.1:{server.server_port}")


def test_the_layer_stores_no_turn_without_auto_extract():
    the_layer = layer(auto_extract=False)
    the_layer.chat("assistant_agent", None,
                   [{"role": "user", "content": "hi"}], user_id="u42")
    the_layer.drain()
    assert the_layer.host.audit_rows("u42")["rows"] == []


def test_a_turn_counts_in_its_sessions_quota_bucket():
    """Y07: each session its own bucket (one write each here)."""
    the_layer = layer(write_quota={"enabled": True, "max_writes": 1})
    for n in range(2):
        token = the_layer.host.open_session("u43")
        for _ in range(2):
            the_layer.chat("assistant_agent", token,
                           [{"role": "user", "content": f"hi {n}"}],
                           user_id="u43")
            the_layer.drain()
    # One turn admitted per session's bucket, the second of each refused.
    assert len(the_layer.host.audit_rows("u43")["rows"]) == 2


def test_a_failed_injection_is_reported():
    the_layer = layer()

    def broken(*args, **kwargs):
        raise RuntimeError("store down")
    the_layer.host.memory_pipeline = broken
    reply = the_layer.chat("assistant_agent", None,
                           [{"role": "user", "content": "hi"}],
                           user_id="u44")
    assert reply["injection_diagnostics"]["injection_error"] == (
        "RuntimeError: store down")


def test_the_shared_writers_other_branches():
    the_layer = layer()
    writer = shared_agents(the_layer)["profile_agent"]
    with pytest.raises(ValueError):
        writer.run(json.dumps({"v2_session": {"session": 1,
                                              "events": []}}))
    writer.user_id = ""
    assert writer.run(json.dumps(PROFILE))["written"] is None
    assert the_layer.counts.get("", {}).get("write") is None
    writer.user_id = "u45"
    writer.run(json.dumps(PROFILE))
    again = writer.run(json.dumps(PROFILE))
    assert again["written"]["memory_type"] == "profile"
    assert again["stored_rows"] == 1


def test_the_sandbox_profile_denies_writes_and_hidden_paths(tmp_path):
    from cerebrum.runtimes.langgraph import sandbox

    text = sandbox.profile(str(tmp_path), str(tmp_path / "a.sock"),
                           hidden=(str(tmp_path / "layer.json"),))
    real = os.path.realpath(str(tmp_path))
    assert f'(deny file-write* (subpath "{real}"))' in text
    assert f'(deny file-read* (literal "{real}/layer.json"))' in text
