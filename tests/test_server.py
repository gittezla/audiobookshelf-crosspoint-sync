"""The MCP server as a client sees it: authentication, tool list, a call and a refused call."""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytest.importorskip("mcp")
ROOT = Path(__file__).resolve().parent.parent
TOKEN = "t" * 32


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(world, tmp_path):
    world.add("li_1", "The Book", file="Book.epub", seed=7)
    world.state.add_pair("li_1", "The Book", "Book.epub")
    world.listen("li_1", 900)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    for n, v in (("abs_token", "abs-token"), ("crosspoint_password", "pw"), ("mcp_token", TOKEN + "\n")):
        (secrets / n).write_text(v)
    port = free_port()
    env = {**os.environ, "PYTHONPATH": str(ROOT / "sync"), "ABS_URL": world.abs.url, "CROSSPOINT_URL": world.cps.url, "CROSSPOINT_USER": "me",
           "TRANSCRIBER_URL": world.tr.url, "SECRETS_DIR": str(secrets), "EBOOKS_DIR": str(world.ebooks), "DB_PATH": str(tmp_path / "sync.db"),
           "PORT": str(port), "ALLOWED_HOSTS": f"localhost:{port}"}
    p = subprocess.Popen([sys.executable, "-m", "absync.server"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    for _ in range(100):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1)
            break
        except OSError:
            assert p.poll() is None, p.stderr.read().decode()
            time.sleep(0.1)
    yield f"http://127.0.0.1:{port}", env
    p.terminate()
    p.wait(10)
    p.stderr.close()


def call(url, method, params=None, token=TOKEN, host=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if host:
        headers["Host"] = host
    req = urllib.request.Request(url + "/mcp", data=json.dumps(body).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, None


def test_server(server):
    url, env = server
    for bad in (None, "", "x" * 32, TOKEN + "x", TOKEN[:-1], "ü"):
        assert call(url, "tools/list", token=bad and bad.encode().decode("latin-1"))[0] == 401
    assert call(url, "tools/list", host="evil.example")[0] in (400, 403, 421)
    code, r = call(url, "tools/list")
    tools = {t["name"]: t for t in r["result"]["tools"]}
    assert code == 200 and set(tools) == {"sync_status", "sync_to_reader", "sync_to_audiobook", "list_books", "unpair",
                                          "transcription_status", "transcription_add", "transcription_remove"}
    assert list(tools["sync_to_reader"]["inputSchema"]["properties"]) == ["title", "confirm", "chapter", "accept_match"]
    r = call(url, "tools/call", {"name": "sync_to_reader", "arguments": {"title": "The Book"}})[1]["result"]
    assert json.loads(r["content"][0]["text"])["preview"] is True
    r = call(url, "tools/call", {"name": "sync_status", "arguments": {"title": "No such book"}})[1]["result"]
    assert r["isError"] and "no audiobook" in r["content"][0]["text"]


@pytest.mark.parametrize("change,message", [({"AUTH_MODE": "none"}, "AUTH_MODE"), ({"AUTH_MODE": "cloudflare"}, "CF_ACCESS"),
                                            ({"TRANSCRIBE": "x"}, "TRANSCRIBE")])
def test_refuses_to_start_without_protection(server, change, message):
    p = subprocess.run([sys.executable, "-m", "absync.server"], env={**server[1], **change, "PORT": str(free_port())}, capture_output=True, timeout=30)
    assert p.returncode != 0 and message in p.stderr.decode()


def test_short_token(server, tmp_path):
    (tmp_path / "secrets" / "mcp_token").write_text("short")
    p = subprocess.run([sys.executable, "-m", "absync.server"], env={**server[1], "PORT": str(free_port())}, capture_output=True, timeout=30)
    assert p.returncode != 0 and "too short" in p.stderr.decode()


def test_cli(server):
    env = server[1]
    ok = subprocess.run([sys.executable, "-m", "absync.cli", "status", "The Book"], env={**env, "PYTHONIOENCODING": "utf-8"}, capture_output=True)
    assert ok.returncode == 0 and json.loads(ok.stdout)["audiobook"] == "The Book"
    bad = subprocess.run([sys.executable, "-m", "absync.cli", "status", "Nothing"], env=env, capture_output=True)
    assert bad.returncode == 1 and b"no audiobook" in bad.stderr
