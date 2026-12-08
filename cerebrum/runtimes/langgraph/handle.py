"""What an agent holds in the shared locus: an ``AgentMemory`` handle on
the layer's agents' socket (AIOS docs/SECOND_RUNTIME.md, "How an agent
reaches it"). The handle fixes the agent's name; the node's wrapper,
the deployment's code, sets the session token from the run's context.
The benchmark's agents never touch either, but nothing in the agents'
process stops code there from changing them: the layer refuses a call
without a session (``MemoryLayer.require_session``), and a token names
only the user whose trial is running, but an agent could make a call
under another agent's name (as an AIOS agent names itself in its
request). The calls are the SDK's memory requests and the two chat
calls, and no other."""
import threading
from typing import Any, Dict, List, Optional

from cerebrum.runtimes.langgraph import wire


class LayerConnection:
    """One connection to the agents' socket, shared by a process's
    handles (calls are serialized on it)."""

    def __init__(self, path: str, authkey: bytes):
        self._conn = wire.connect(path, authkey)
        self._lock = threading.Lock()

    def call(self, op: str, **args) -> Any:
        with self._lock:
            return wire.call(self._conn, op, **args)

    def close(self) -> None:
        self._conn.close()


class AgentMemory:
    """One agent's handle on the layer."""

    def __init__(self, agent_name: str, connection: LayerConnection):
        self.agent_name = agent_name
        self._connection = connection
        # Set by the node's wrapper for the turn (the run's context).
        self.session_token: Optional[str] = None

    def _call(self, op: str, **params) -> Dict[str, Any]:
        return self._connection.call(
            op, agent_name=self.agent_name,
            session_token=self.session_token, params=params)

    # The SDK's memory requests, with their params.
    def write(self, content: str, metadata: Optional[dict] = None) -> Dict:
        return self._call("write", content=content,
                          metadata=metadata or {})

    def update(self, memory_id: str, content: Optional[str] = None,
               metadata: Optional[dict] = None) -> Dict:
        params: Dict[str, Any] = {"memory_id": memory_id}
        if metadata is not None:
            params["metadata"] = metadata
        params["content"] = content
        return self._call("update", **params)

    def search(self, query: str, k: int = 5,
               user_id: Optional[str] = None,
               sharing_policy: Optional[str] = None) -> Dict:
        params: Dict[str, Any] = {"content": query, "k": k}
        if user_id is not None:
            params["user_id"] = str(user_id).strip()
        if sharing_policy is not None:
            params["sharing_policy"] = sharing_policy
        return self._call("search", **params)

    def chat(self, messages: List[dict], llms: Optional[list] = None,
             user_id: Optional[str] = None,
             retrieval: Optional[dict] = None) -> Dict:
        return self._connection.call(
            "chat", agent_name=self.agent_name,
            session_token=self.session_token,
            params={"messages": messages, "llms": llms, "user_id": user_id,
                    "retrieval": retrieval})

    def chat_json(self, messages: List[dict], llms: Optional[list],
                  response_format: dict,
                  user_id: Optional[str] = None) -> Dict:
        return self._connection.call(
            "chat_json", agent_name=self.agent_name,
            session_token=self.session_token,
            params={"messages": messages, "llms": llms,
                    "response_format": response_format,
                    "user_id": user_id})


class LayerControl:
    """The deployment's connection (the harness only)."""

    def __init__(self, path: str, authkey: bytes):
        self._conn = wire.connect(path, authkey)
        self._lock = threading.Lock()

    def call(self, op: str, **args) -> Any:
        with self._lock:
            return wire.call(self._conn, op, **args)

    def close(self) -> None:
        self._conn.close()
