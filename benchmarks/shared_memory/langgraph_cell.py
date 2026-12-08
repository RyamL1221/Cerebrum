"""The LangGraph cells of NeurIPS Subtask 22 (AIOS
docs/SECOND_RUNTIME.md, "Decisions"): ``lg_shared_inhouse``,
``lg_replicated_inhouse`` and ``lg_native_inhouse``.

A ``LangGraphCell`` is the deployment: it starts, in the shared locus,
the layer in a process of its own (``cerebrum.runtimes.langgraph.layer``)
and the agents' process (``runner``) inside the OS sandbox, holding the
layer's deployment socket itself; in the replicated and native loci it
starts the agents' process alone, each agent with its own store client
and model client. It opens a session per trial (shared), sends the
trial's three turns, and builds the ``PipelineResult`` the agent-managed
conditions build (``pipeline.MethodPipeline._run_agent_managed``), plus
a ``runtime`` record: the runtime, the model configuration, the
layer's call counts and the consumer's model request (FC5, FC11).

The settings come from a JSON file (``CEREBRUM_LANGGRAPH_SETTINGS``):
``memory``, the ``memory:`` block the AIOS reference cells' kernel runs
with, and ``ollama_base_url``. No kernel may be listening: the cell
refuses to start when one answers (FC2).
"""
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional

import requests

from cerebrum.runtimes.langgraph import sandbox
from cerebrum.runtimes.langgraph.handle import LayerControl
from cerebrum.runtimes.langgraph.layer import settings_report
from cerebrum.runtimes.langgraph.model import ModelConfig, client_version

LANGGRAPH_CONDITIONS = ("lg_shared_inhouse", "lg_replicated_inhouse",
                        "lg_native_inhouse")
LOCI = {"lg_shared_inhouse": "shared",
        "lg_replicated_inhouse": "replicated",
        "lg_native_inhouse": "native"}
SETTINGS_ENV = "CEREBRUM_LANGGRAPH_SETTINGS"
STORE_ENV = "CEREBRUM_LANGGRAPH_MEMORY_DIR"


class KernelListening(RuntimeError):
    """A LangGraph cell found an AIOS kernel answering (FC2)."""


def check_no_kernel(kernel_url: str) -> None:
    """Refuse to run while anything answers at the kernel's URL."""
    try:
        requests.get(f"{kernel_url.rstrip('/')}/status", timeout=2)
    except requests.RequestException:
        return
    raise KernelListening(
        f"a kernel answers at {kernel_url}: a LangGraph cell runs with "
        "none (AIOS docs/SECOND_RUNTIME.md, FC2)")


def model_config(assistant_llms: Optional[list], base_url: str,
                 num_ctx: int) -> ModelConfig:
    """The one model configuration of the cell, with the model's
    digest as the Ollama server reports it."""
    from benchmarks.shared_memory import local_models

    entry = (assistant_llms or [{}])[0]
    tag = local_models.tag_of(entry["name"])
    block = local_models.snapshot({tag: ["assistant"]}, base_url)
    digest = ((block.get("models") or {}).get(tag) or {}).get("digest")
    return ModelConfig(
        model=tag, base_url=base_url, num_ctx=int(num_ctx),
        temperature=float(entry.get("temperature", 0.0)),
        seed=int(entry.get("seed", 20261105)), digest=digest,
        client=client_version())


def load_settings(path: Optional[str] = None) -> Dict[str, Any]:
    path = path or os.environ.get(SETTINGS_ENV)
    if not path:
        raise SystemExit(f"set {SETTINGS_ENV} to the LangGraph cells' "
                         "settings file")
    with open(path) as handle:
        return json.load(handle)


class LangGraphCell:
    """One LangGraph cell's processes."""

    def __init__(self, method: str, assistant_llms: Optional[list],
                 settings: Dict[str, Any], store_root: str,
                 log_dir: Optional[str] = None,
                 use_sandbox: bool = True):
        self.method = method
        self.locus = LOCI[method]
        self.memory = dict(settings["memory"])
        self.store_root = os.path.abspath(store_root)
        os.makedirs(self.store_root, exist_ok=True)
        self.model = model_config(
            assistant_llms, settings["ollama_base_url"],
            settings.get("num_ctx", 16384))
        self.llms = assistant_llms
        self.report = settings_report(
            self.memory, "inhouse",
            os.path.join(self.store_root, "tombstones.sqlite"))
        self.log_dir = log_dir or self.store_root
        # Unix socket paths are short (about 100 bytes): under /tmp.
        self.sockets = tempfile.mkdtemp(prefix="lg22-", dir="/tmp")
        self.layer = None
        self.control: Optional[LayerControl] = None
        self.sandboxed = False
        self.probe: Optional[dict] = None
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("LAYER_")}
        # The settings report as the layer's own process gives it (FC4
        # reads its library version); the harness's otherwise.
        self.layer_report: Optional[dict] = None
        argv = [sys.executable, "-m", "cerebrum.runtimes.langgraph.runner"]
        setup: Dict[str, Any] = {"op": "setup", "locus": self.locus,
                                 "llms": assistant_llms}
        if self.locus == "shared":
            agents_sock = os.path.join(self.sockets, "agents.sock")
            control_sock = os.path.join(self.sockets, "control.sock")
            agents_key = secrets.token_hex(16)
            control_key = secrets.token_hex(16)
            self._start_layer(agents_sock, control_sock, agents_key,
                              control_key)
            self.layer_report = self.control.call("settings")
            setup["agents_socket"] = agents_sock
            env["LAYER_AGENTS_KEY"] = agents_key
            # The agents' process is given no store path or settings.
            for name in [k for k in env
                         if k.startswith("CEREBRUM_LANGGRAPH_")]:
                env.pop(name)
            if use_sandbox:
                if not sandbox.available():
                    raise RuntimeError(
                        "sandbox-exec is not available on this machine: "
                        "the shared cells stop (SECOND_RUNTIME.md)")
                self.probe = sandbox.probe(self.store_root, agents_sock,
                                           self.model.base_url)
                if not self.probe["armed"]:
                    raise RuntimeError(f"sandbox not armed: {self.probe}")
                argv = sandbox.wrap(argv, self.store_root, agents_sock,
                                    hidden=(os.path.join(self.sockets,
                                                         "layer.json"),))
                self.sandboxed = True
        else:
            setup["model"] = self.model.as_dict()
            setup["settings"] = self.report
            env["CEREBRUM_REPLICATED_MEMORY_DIR"] = self.store_root
            env["CEREBRUM_NATIVE_MEMORY_DIR"] = self.store_root
        self._agents_log = open(os.path.join(
            self.log_dir, f"agents_{self.method}.log"), "a")
        self.agents = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self._agents_log, text=True, env=env,
            cwd=os.getcwd())
        self._ask(setup)

    def _start_layer(self, agents_sock, control_sock, agents_key,
                     control_key) -> None:
        spec = {"memory_config": self.memory, "store_root": self.store_root,
                "model": self.model.as_dict(),
                "agents_socket": agents_sock,
                "control_socket": control_sock}
        path = os.path.join(self.sockets, "layer.json")
        with open(path, "w") as handle:
            json.dump(spec, handle)
        env = dict(os.environ, LAYER_AGENTS_KEY=agents_key,
                   LAYER_CONTROL_KEY=control_key)
        self._layer_log = open(os.path.join(
            self.log_dir, f"layer_{self.method}.log"), "a")
        self.layer = subprocess.Popen(
            [sys.executable, "-m", "cerebrum.runtimes.langgraph.layer",
             "--config", path], stdout=self._layer_log,
            stderr=subprocess.STDOUT, env=env, cwd=os.getcwd())
        deadline = time.time() + 120
        while not os.path.exists(control_sock):
            if self.layer.poll() is not None or time.time() > deadline:
                raise RuntimeError("the layer did not start")
            time.sleep(0.2)
        self.control = LayerControl(control_sock, control_key.encode())

    def _ask(self, message: Dict[str, Any]) -> Any:
        self.agents.stdin.write(json.dumps(message, default=str) + "\n")
        self.agents.stdin.flush()
        line = self.agents.stdout.readline()
        if not line:
            raise RuntimeError("the agents' process ended")
        reply = json.loads(line)
        if "error" in reply:
            raise RuntimeError(f"agents' process: {reply['error']}")
        return reply["result"]

    def trial(self, trial_data, method_user_id: str,
              variants: Optional[Dict[str, str]],
              extra_metadata: Dict[str, dict]) -> Dict[str, Any]:
        """One trial's turns; the agents' results and the layer's view
        of the trial (shared): its cost read and call counts."""
        token = None
        if self.control is not None:
            token = self.control.call(
                "open_session", user_id=method_user_id)["session_token"]
        try:
            out = self._ask({
                "op": "trial", "user_id": method_user_id,
                "profile": json.dumps(trial_data.profile.model_dump()),
                "task": json.dumps(trial_data.task_context.model_dump()),
                "query": trial_data.follow_up_query,
                "variants": variants, "session_token": token,
                "extra_metadata": extra_metadata,
            })
        finally:
            if token is not None:
                self.control.call("close_session", session_token=token)
        if self.control is not None:
            out["layer_cost"] = self.control.call(
                "cost", user_id=method_user_id)
            out["layer_counts"] = self.control.call(
                "counts", user_id=method_user_id)
        return out

    def audit(self, user_id: str) -> Optional[dict]:
        if self.control is None:
            return None
        return self.control.call("audit", user_id=user_id)

    def runtime_record(self) -> Dict[str, Any]:
        return {"runtime": "langgraph", "locus": self.locus,
                "model": self.model.as_dict(),
                "sandboxed": self.sandboxed, "sandbox_probe": self.probe,
                "langsmith_tracing": os.environ.get("LANGSMITH_TRACING"),
                "settings": self.report}

    def close(self) -> None:
        try:
            if self.agents.poll() is None:
                self._ask({"op": "stop"})
        except Exception:
            pass
        if self.agents.poll() is None:
            self.agents.kill()
        if self.control is not None:
            try:
                self.control.call("stop")
            except Exception:
                pass
        if self.layer is not None:
            try:
                self.layer.wait(30)
            except subprocess.TimeoutExpired:
                self.layer.kill()
