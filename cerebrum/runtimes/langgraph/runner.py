"""The agents' process (AIOS docs/SECOND_RUNTIME.md, "Decisions",
"The boundary"): the compiled graph and the agents of one locus, driven
by the harness over this process's standard input and output (one JSON
message a line). In the shared locus the process holds only the
agents' socket of the layer and runs inside the OS sandbox, which
denies it the store's directory, the layer's spec file and every
network connection but that socket; it is started without the cell's
store and settings variables, and holds no model client. In the replicated and native loci each
agent builds its own memory and model client here.

Messages: ``{"op": "setup", ...}`` builds the locus; ``{"op":
"trial", ...}`` runs one v1 trial's three turns (each its own graph
run, under ``VariantRunner``) and answers the three results; ``{"op":
"stop"}`` ends the process. The protocol uses a copy of the standard
output taken at start; everything else printed goes to standard error.
No SDK request leaves this process: ``send_request`` is replaced by one
that raises.
"""
import json
import os
import sys
import time
import uuid
from typing import Any, Dict, Optional

from cerebrum.runtimes.langgraph.graph import build_graph, run_turn

WRITERS = ("profile_agent", "task_agent")
AGENTS = WRITERS + ("assistant_agent",)


class SdkRequestRefused(RuntimeError):
    """An agent of a LangGraph cell tried to reach the AIOS kernel."""


def _refuse_sdk() -> None:
    """Every SDK request raises in this process (FC2)."""
    from cerebrum.utils import communication

    def refused(*args, **kwargs):
        raise SdkRequestRefused("no SDK request leaves a LangGraph cell")

    communication.send_request = refused
    for name in ("cerebrum.llm.apis", "cerebrum.memory.apis"):
        module = sys.modules.get(name)
        if module is not None and hasattr(module, "send_request"):
            module.send_request = refused


def build_agents(setup: Dict[str, Any]) -> Dict[str, Any]:
    """The locus's three agents."""
    from cerebrum.runtimes.langgraph import agents as lg
    from cerebrum.runtimes.langgraph.model import ModelConfig, OllamaRoute

    locus = setup["locus"]
    if locus == "shared":
        from cerebrum.runtimes.langgraph.handle import (
            AgentMemory,
            LayerConnection,
        )

        connection = LayerConnection(
            setup["agents_socket"],
            os.environ["LAYER_AGENTS_KEY"].encode())
        return {
            "profile_agent": lg.SharedProfileAgent(
                "profile_agent", AgentMemory("profile_agent", connection)),
            "task_agent": lg.SharedTaskAgent(
                "task_agent", AgentMemory("task_agent", connection)),
            "assistant_agent": lg.SharedAssistantAgent(
                "assistant_agent",
                AgentMemory("assistant_agent", connection)),
        }
    config = ModelConfig.from_dict(setup["model"])
    settings = setup["settings"]
    if locus == "replicated":
        from cerebrum.example.agents.replicated.agents import ReplicatedMemory

        def memory():
            return ReplicatedMemory("inhouse", settings)
        classes = (lg.LGReplicatedProfileAgent, lg.LGReplicatedTaskAgent,
                   lg.LGReplicatedAssistantAgent)
    elif locus == "native":
        from cerebrum.example.agents.native import backends
        from cerebrum.example.agents.native.agents import NativeMemory

        native = backends.NativeSettings.from_kernel_config(settings)

        def memory():
            return NativeMemory("inhouse", native)
        classes = (lg.LGNativeProfileAgent, lg.LGNativeTaskAgent,
                   lg.LGNativeAssistantAgent)
    else:
        raise ValueError(f"unknown locus {locus!r}")
    # Each agent its own memory and its own client, from one config.
    return {name: cls(name, memory(), OllamaRoute(config))
            for name, cls in zip(AGENTS, classes)}


class Cell:
    """One cell's agents and graph in this process."""

    def __init__(self, setup: Dict[str, Any]):
        self.locus = setup["locus"]
        self.llms = setup.get("llms")
        self.agents = build_agents(setup)
        self.records: Dict[str, dict] = {}
        self.runner = None
        self.app = build_graph(
            {name: self._turn(name) for name in AGENTS}, self.records)

    def _turn(self, name: str):
        def work(task_input, context):
            agent = self.agents[name]
            memory = getattr(agent, "memory", None)
            # The deployment's wrapper: the turn's session, from the
            # run's context, on the agent's handle (shared locus only).
            if self.locus == "shared":
                memory.session_token = context.session_token
            started = time.perf_counter()
            try:
                record = self.runner.run(name, agent, task_input)
                record["turn_seconds"] = time.perf_counter() - started
                return record
            finally:
                if self.locus == "shared":
                    memory.session_token = None
        return work

    def trial(self, message: Dict[str, Any]) -> Dict[str, Any]:
        from benchmarks.shared_memory.pipeline import VariantRunner

        locus = {"shared": "kernel"}.get(self.locus, self.locus)
        self.runner = VariantRunner(message.get("variants"), locus)
        user_id = message["user_id"]
        for name in AGENTS:
            agent = self.agents[name]
            agent.user_id = user_id
            agent.llms = self.llms
            if name in WRITERS or self.locus != "shared":
                agent.extra_metadata = dict(
                    message["extra_metadata"].get(name) or {})
        token = message.get("session_token")
        inputs = {"profile_agent": message["profile"],
                  "task_agent": message["task"],
                  "assistant_agent": message["query"]}
        results: Dict[str, Any] = {}
        for name in AGENTS:
            if name == "assistant_agent" and any(
                    (results[w] or {}).get("writer_failed")
                    for w in WRITERS):
                results[name] = None
                break
            results[name] = run_turn(self.app, self.records, name,
                                     inputs[name], token,
                                     f"{user_id}:{name}:{uuid.uuid4()}")
        out = {"results": results, "codes": self.runner.codes,
               "not_applied": self.runner.not_applied,
               "user_ids": self.runner.user_ids}
        assistant = results.get("assistant_agent")
        if self.locus != "shared" and assistant:
            # The backend usage of the trial's ids, a V2 alias's
            # included, from this process's accumulator, where the
            # agents' calls were counted.
            from benchmarks.shared_memory.pipeline import (
                trial_backend_usage,
            )
            out["backend_usage"] = trial_backend_usage(
                assistant["backend_usage"], self.runner.user_ids)
        return out


def protocol_stream():
    """The protocol's stream: a copy of file descriptor 1, which is then
    pointed at standard error, so that nothing else written to it,
    native code's output included, reaches the protocol."""
    out = os.fdopen(os.dup(1), "w", buffering=1)
    sys.stdout.flush()
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return out


def main() -> int:
    out = protocol_stream()
    _refuse_sdk()
    cell: Optional[Cell] = None
    for line in sys.stdin:
        message = json.loads(line)
        try:
            if message["op"] == "setup":
                cell = Cell(message)
                reply = {"result": {"ready": True}}
            elif message["op"] == "trial":
                reply = {"result": cell.trial(message)}
            elif message["op"] == "stop":
                out.write(json.dumps({"result": {"stopped": True}}) + "\n")
                return 0
            else:
                reply = {"error": f"unknown op {message['op']!r}"}
        except Exception as e:
            import traceback
            traceback.print_exc()
            reply = {"error": f"{type(e).__name__}: {e}"}
        out.write(json.dumps(reply, default=str) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
