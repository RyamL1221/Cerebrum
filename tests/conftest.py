# Test-suite guards shared by every Cerebrum test.
#
# Live-kernel isolation (AIOS DEV_STATUS known issue 19): no test may
# open a connection to the AIOS kernel (localhost:8000, plus whatever
# ``kernel.base_url`` is configured to) unless it is marked
# ``live_kernel`` AND ``CEREBRUM_LIVE_KERNEL_TESTS=1`` is set. Tests
# used to reach a running dev kernel and write collections into its
# store (``eve_davis__mem0_default``, ``test_user_abc__mem0_default``).
#
# The guard works at the socket level, so it covers ``requests``,
# ``httpx`` and ``urllib`` alike. A blocked connect raises
# ``ConnectionRefusedError`` (as if no kernel were listening) and is
# recorded; the test then FAILS with a clear message even when the
# code under test swallows the error (the agents catch everything).
#
# Online tests (public agent hub) are opt-in with
# ``CEREBRUM_ONLINE_TESTS=1`` via the ``online`` marker.

import os
import socket
import threading
from urllib.parse import urlparse

import pytest

# pytester drives the guard's own tests (tests/test_live_kernel_guard.py).
pytest_plugins = ["pytester"]

LIVE_KERNEL_ENV = "CEREBRUM_LIVE_KERNEL_TESTS"
ONLINE_ENV = "CEREBRUM_ONLINE_TESTS"

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def _kernel_endpoints():
    """(host, port) pairs that count as the kernel."""
    endpoints = {(h, 8000) for h in _LOCAL_HOSTS}
    try:
        from cerebrum.config.config_manager import config

        url = urlparse(config.get_kernel_url() or "")
        if url.hostname:
            port = url.port or (443 if url.scheme == "https" else 80)
            hosts = (
                _LOCAL_HOSTS if url.hostname in _LOCAL_HOSTS
                else {url.hostname}
            )
            endpoints |= {(h, port) for h in hosts}
    except Exception:
        pass
    return endpoints


_KERNEL_ENDPOINTS = _kernel_endpoints()
_state = threading.local()
_attempts = []
_attempts_lock = threading.Lock()
_allow_live = False
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


def _is_kernel(address):
    if not isinstance(address, tuple) or len(address) < 2:
        return False
    host, port = address[0], address[1]
    return (str(host).lower(), port) in _KERNEL_ENDPOINTS


def _blocked(address):
    with _attempts_lock:
        _attempts.append(address)
    return ConnectionRefusedError(
        f"live-kernel guard: connection to {address[0]}:{address[1]} "
        "blocked (mark the test live_kernel and set "
        f"{LIVE_KERNEL_ENV}=1 to allow it)"
    )


def _guarded_connect(self, address):
    if not _allow_live and _is_kernel(address):
        raise _blocked(address)
    return _real_connect(self, address)


def _guarded_connect_ex(self, address):
    if not _allow_live and _is_kernel(address):
        _blocked(address)
        return 61  # ECONNREFUSED
    return _real_connect_ex(self, address)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "live_kernel: sends requests to a running AIOS kernel; runs only "
        f"with {LIVE_KERNEL_ENV}=1",
    )
    config.addinivalue_line(
        "markers",
        "online: needs a public network service (agent hub); runs only "
        f"with {ONLINE_ENV}=1",
    )
    socket.socket.connect = _guarded_connect
    socket.socket.connect_ex = _guarded_connect_ex


def pytest_unconfigure(config):
    socket.socket.connect = _real_connect
    socket.socket.connect_ex = _real_connect_ex


def pytest_collection_modifyitems(config, items):
    live_ok = os.environ.get(LIVE_KERNEL_ENV) == "1"
    online_ok = os.environ.get(ONLINE_ENV) == "1"
    for item in items:
        if "live_kernel" in item.keywords and not live_ok:
            item.add_marker(pytest.mark.skip(
                reason=f"live_kernel test; set {LIVE_KERNEL_ENV}=1"))
        if "online" in item.keywords and not online_ok:
            item.add_marker(pytest.mark.skip(
                reason=f"online test; set {ONLINE_ENV}=1"))


def _check_item(item):
    """Allow kernel traffic only for opted-in live_kernel tests; return
    the attempts recorded during the phase."""
    global _allow_live
    _allow_live = (
        "live_kernel" in item.keywords
        and os.environ.get(LIVE_KERNEL_ENV) == "1"
    )
    with _attempts_lock:
        _attempts.clear()


def _raise_if_attempted(item, phase):
    with _attempts_lock:
        hits = list(_attempts)
        _attempts.clear()
    if hits:
        host, port = hits[0][0], hits[0][1]
        pytest.fail(
            f"{item.nodeid} tried to reach the AIOS kernel at "
            f"{host}:{port} during {phase} ({len(hits)} connection "
            "attempt(s)). Unit tests must not talk to a live kernel: mock "
            "the client, or mark the test @pytest.mark.live_kernel (it "
            f"then runs only with {LIVE_KERNEL_ENV}=1).",
            pytrace=False,
        )


# Each phase reports its own attempts, also when the phase raised (a test
# that lets the blocked connect propagate fails with the guard's message,
# not a bare ConnectionRefusedError and a teardown error).
@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item):
    _check_item(item)
    try:
        return (yield)
    finally:
        _raise_if_attempted(item, "setup")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    try:
        return (yield)
    finally:
        _raise_if_attempted(item, "the test")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    global _allow_live
    try:
        return (yield)
    finally:
        _allow_live = False
        _raise_if_attempted(item, "teardown")
