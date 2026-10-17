"""Tests for the live-kernel guard in tests/conftest.py.

Each case runs a small test file in an isolated pytester directory that
uses a copy of the real conftest, with a dummy HTTP server standing in
for the kernel on a free port (``kernel.base_url`` is pointed at it).
"""

import http.server
import pathlib
import socketserver
import threading

import pytest

CONFTEST = pathlib.Path(__file__).with_name("conftest.py").read_text()


@pytest.fixture
def dummy_kernel():
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            # Read the body before replying; closing with unread request
            # data makes the OS send a TCP reset.
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_GET = do_POST

        def log_message(self, *args):
            pass

    # TCPServer, not HTTPServer: HTTPServer.server_bind does a reverse
    # DNS lookup (getfqdn) that can stall for ~30 s on macOS.
    server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1], hits
    server.shutdown()
    server.server_close()


def _setup(pytester, port, monkeypatch, body):
    # Point the guard's endpoint list at the dummy server.
    conftest = CONFTEST.replace(
        "endpoints = {(h, 8000) for h in _LOCAL_HOSTS}",
        f"endpoints = {{(h, {port}) for h in _LOCAL_HOSTS}}",
    )
    pytester.makeconftest(conftest)
    pytester.makepyfile(test_case=(
        "import requests, pytest\n"
        f"URL = 'http://127.0.0.1:{port}/query'\n" + body
    ))


def test_unmarked_test_is_blocked_and_fails(pytester, dummy_kernel,
                                            monkeypatch):
    port, hits = dummy_kernel
    monkeypatch.delenv("CEREBRUM_LIVE_KERNEL_TESTS", raising=False)
    _setup(pytester, port, monkeypatch, (
        "def test_swallows():\n"
        "    try:\n"
        "        requests.post(URL, json={})\n"
        "    except Exception:\n"
        "        pass\n"
    ))
    result = pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*tried to reach the AIOS kernel*"])
    assert hits == []


def test_marked_test_skips_without_opt_in(pytester, dummy_kernel,
                                          monkeypatch):
    port, hits = dummy_kernel
    monkeypatch.delenv("CEREBRUM_LIVE_KERNEL_TESTS", raising=False)
    _setup(pytester, port, monkeypatch, (
        "@pytest.mark.live_kernel\n"
        "def test_live():\n"
        "    requests.post(URL, json={})\n"
    ))
    result = pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider")
    result.assert_outcomes(skipped=1)
    assert hits == []


def test_marked_test_runs_with_opt_in(pytester, dummy_kernel, monkeypatch):
    port, hits = dummy_kernel
    monkeypatch.setenv("CEREBRUM_LIVE_KERNEL_TESTS", "1")
    _setup(pytester, port, monkeypatch, (
        "@pytest.mark.live_kernel\n"
        "def test_live():\n"
        "    assert requests.post(URL, json={}).status_code == 200\n"
    ))
    result = pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider")
    result.assert_outcomes(passed=1)
    assert hits == ["/query"]


def test_opt_in_alone_does_not_unblock_unmarked(pytester, dummy_kernel,
                                                monkeypatch):
    port, hits = dummy_kernel
    monkeypatch.setenv("CEREBRUM_LIVE_KERNEL_TESTS", "1")
    _setup(pytester, port, monkeypatch, (
        "def test_unmarked():\n"
        "    requests.post(URL, json={})\n"
    ))
    result = pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider")
    result.assert_outcomes(failed=1)
    assert hits == []


def test_online_marker_skips_without_opt_in(pytester, dummy_kernel,
                                            monkeypatch):
    port, _ = dummy_kernel
    monkeypatch.delenv("CEREBRUM_ONLINE_TESTS", raising=False)
    _setup(pytester, port, monkeypatch, (
        "@pytest.mark.online\n"
        "def test_hub():\n"
        "    raise AssertionError('must not run')\n"
    ))
    result = pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider")
    result.assert_outcomes(skipped=1)
