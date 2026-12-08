"""The layer's wire: JSON messages over a Unix-domain socket of the
standard library's ``multiprocessing.connection`` (with an auth key).
JSON, not pickle, so a peer can send only data."""
import json
from multiprocessing.connection import Client, Listener
from typing import Any, Dict


def send(conn, message: Dict[str, Any]) -> None:
    conn.send_bytes(json.dumps(message, default=str).encode())


def receive(conn) -> Dict[str, Any]:
    return json.loads(conn.recv_bytes().decode())


def listener(path: str, authkey: bytes) -> Listener:
    return Listener(address=path, family="AF_UNIX", authkey=authkey)


def connect(path: str, authkey: bytes):
    return Client(address=path, family="AF_UNIX", authkey=authkey)


class RemoteError(RuntimeError):
    """The layer answered a call with an error."""


def call(conn, op: str, **args) -> Any:
    """One request and its answer; an error answer raises."""
    send(conn, {"op": op, "args": args})
    reply = receive(conn)
    if "error" in reply:
        raise RemoteError(reply["error"])
    return reply.get("result")
