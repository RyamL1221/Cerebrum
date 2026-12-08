"""The agents' process sandbox in the shared locus (AIOS
docs/SECOND_RUNTIME.md, "Decisions", "The boundary"; FC6).

macOS ``sandbox-exec`` with a profile that denies reading or writing the
layer's store directory and every network connection but the layer's
agents' socket: an agent can reach the layer only through its handle,
not the store's files, not the model's server, not the deployment's
socket. Apple marks ``sandbox-exec`` deprecated; ``available`` says
whether it runs here, and ``probe`` shows the profile armed."""
import os
import shutil
import subprocess
import sys
from typing import List


def _literal(path: str) -> str:
    return '"' + os.path.realpath(path).replace('"', '\\"') + '"'


def profile(store_dir: str, agents_socket: str,
            hidden: tuple = ()) -> str:
    """The sandbox profile (SBPL; later rules win). ``hidden`` are more
    paths the agents may not read (the layer's spec file)."""
    store = _literal(store_dir)
    return "\n".join([
        "(version 1)",
        "(allow default)",
        "(deny network*)",
        "(allow network-outbound (remote unix-socket (path-literal "
        f"{_literal(agents_socket)})))",
        f"(deny file-read* (subpath {store}))",
        f"(deny file-write* (subpath {store}))",
        *(f"(deny file-read* (literal {_literal(path)}))"
          for path in hidden),
    ])


def available() -> bool:
    """Whether ``sandbox-exec`` exists and enforces a profile here."""
    exe = shutil.which("sandbox-exec")
    if not exe:
        return False
    done = subprocess.run([exe, "-p", "(version 1)(allow default)",
                           "/usr/bin/true"], capture_output=True)
    return done.returncode == 0


def wrap(argv: List[str], store_dir: str, agents_socket: str,
         hidden: tuple = ()) -> List[str]:
    """``argv`` run inside the sandbox."""
    return ["sandbox-exec", "-p",
            profile(store_dir, agents_socket, hidden), *argv]


def armed(result: dict) -> bool:
    """The probe shows the sandbox's own denials: both the store and the
    model's server refused with PermissionError inside, while the server
    answered outside (else the probe proves nothing)."""
    return (result.get("store") == "PermissionError"
            and result.get("model_server") == "PermissionError"
            and result.get("outside") == "connected")


PROBE = r"""
import json, os, socket, sys
store, host, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
out = {}
try:
    os.listdir(store); out["store"] = "read"
except OSError as e:
    out["store"] = type(e).__name__
try:
    socket.create_connection((host, port), timeout=3).close()
    out["model_server"] = "connected"
except OSError as e:
    out["model_server"] = type(e).__name__
print(json.dumps(out))
"""


def probe(store_dir: str, agents_socket: str, model_url: str) -> dict:
    """FC6: inside the sandbox, list the store's directory and connect
    to the model's server; both must be refused by the sandbox
    (PermissionError), and the server must answer outside it. Returns
    what each did."""
    from urllib.parse import urlparse

    url = urlparse(model_url)
    argv = wrap([sys.executable, "-I", "-c", PROBE, store_dir,
                 url.hostname or "127.0.0.1", str(url.port or 80)],
                store_dir, agents_socket)
    done = subprocess.run(argv, capture_output=True, text=True,
                          timeout=60)
    import json
    import socket

    result = json.loads(done.stdout.strip().splitlines()[-1])
    try:
        socket.create_connection((url.hostname or "127.0.0.1",
                                  url.port or 80), timeout=3).close()
        result["outside"] = "connected"
    except OSError as e:
        result["outside"] = type(e).__name__
    result["armed"] = armed(result)
    return result
