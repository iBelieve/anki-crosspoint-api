"""Fixtures for tests against a real Anki sync server. Run them with bin/test."""

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from anki_crosspoint_api.clock import Clock

SHIM = Path(__file__).parent.parent / "build/clockshim.so"
USER, PASSWORD = "reader", "made-up-password"


@pytest.fixture(scope="session")
def clock():
    return Clock()


@pytest.fixture
def sync_url(tmp_path):
    """An empty sync server. SYNC_SERVER_PYTHON can name a Python with another anki version."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}
    env |= {
        "SYNC_USER1": f"{USER}:{PASSWORD}",
        "SYNC_BASE": str(tmp_path / "server"),
        "SYNC_HOST": "127.0.0.1",
        "SYNC_PORT": str(port),
        "RUST_LOG": "warn",
    }
    python = os.environ.get("SYNC_SERVER_PYTHON", sys.executable)
    server = subprocess.Popen([python, "-m", "anki.syncserver"], env=env)
    url = f"http://127.0.0.1:{port}/"
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(f"{url}health", timeout=1).close()
                break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("the sync server did not start")
        yield url
    finally:
        server.terminate()
        server.wait()
