"""Servers in the git card (jarvis/web/ports_api.py + static/js/ports.js):
list listening ports, name them, tell this project's from the rest, stop one."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from jarvis.web import ports_api
from jarvis.web.bridge import WebBridge

STATIC = Path(__file__).resolve().parents[1] / "jarvis" / "web" / "static"
needs_lsof = pytest.mark.skipif(not (shutil.which("lsof") or shutil.which("ss")), reason="needs lsof or ss")

LISTEN = (
    "import socket, signal, sys, time\n"
    "if 'stubborn' in sys.argv: signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen()\n"
    "print(s.getsockname()[1], flush=True)\n"
    "time.sleep(120)\n"
)


@pytest.fixture(autouse=True)
def _fresh_cache():
    ports_api.forget()
    yield
    ports_api.forget()


def _server(cwd: Path, *extra: str) -> tuple[subprocess.Popen, int]:
    script = cwd / "serve_here.py"
    script.write_text(LISTEN)
    proc = subprocess.Popen([sys.executable, str(script), *extra], cwd=cwd, stdout=subprocess.PIPE, text=True)
    port = int(proc.stdout.readline())
    return proc, port


def _row(port: int, root: Path) -> dict | None:
    data = ports_api.list_ports(str(root), refresh=True)
    return next((r for r in data["rows"] if r["port"] == port), None)


# ─── Parsing + names ──────────────────────────────────────────────────────


def test_parse_lsof_listeners_and_skips_connections():
    out = "p891\ncpostgres\nf7\nn[::1]:5432\nf8\nn127.0.0.1:5432\np642\ncControlCe\nf9\nn*:7000\nf10\nn127.0.0.1:5000->127.0.0.1:60000\n"
    assert ports_api.parse_lsof(out) == [
        (891, "postgres", "::1", 5432), (891, "postgres", "127.0.0.1", 5432), (642, "ControlCe", "*", 7000),
    ]


def test_parse_ss_for_linux_without_lsof():
    out = 'LISTEN 0 4096 127.0.0.1:5432 0.0.0.0:* users:(("postgres",pid=891,fd=7))\n' \
          'LISTEN 0 511 *:3000 *:* users:(("node",pid=1234,fd=20))\n'
    assert ports_api.parse_ss(out) == [(891, "postgres", "127.0.0.1", 5432), (1234, "node", "*", 3000)]


def test_ps_table_keeps_paths_with_spaces():
    out = "  641     1   501 /Applications/Android Studio.app/Contents/jbr/bin/java\n   12     1     0 /sbin/launchd\n"
    table = ports_api.parse_ps_table(out)
    assert table[641] == (1, 501, "/Applications/Android Studio.app/Contents/jbr/bin/java")
    assert ports_api.app_name(table[641][2]) == "Android Studio"
    framework = "/Library/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python"
    assert ports_api.app_name(framework) == ""  # a Python script server is not "an app"
    assert ports_api.kind_of("serve.py", framework, 8000) == "web"


@pytest.mark.parametrize(("exe", "args", "name"), [
    ("/usr/local/bin/node", "node /p/node_modules/.bin/vite --port 3000", "vite"),
    ("/usr/local/bin/node", "next-server (v15.1.0)", "next-server"),
    ("/usr/local/bin/node", "node /p/node_modules/@remix-run/dev/dist/cli.js dev", "@remix-run/dev"),
    ("/usr/bin/node", "node --require ts-node/register src/server.ts", "server.ts"),
    ("/opt/homebrew/bin/python3.12", "/opt/homebrew/bin/python3.12 -m http.server 8000", "http.server"),
    ("/x/bin/python3", "/x/bin/python3 manage.py runserver", "manage.py runserver"),
    ("/x/bin/python3", "/x/bin/python3 -c import socket", "python3"),
    ("/u/bun", "bun run dev", "bun dev"),
    ("/A S.app/jbr/bin/java", "/A S.app/jbr/bin/java -cp a.jar org.gradle.launcher.daemon.bootstrap.GradleDaemon 9.4.1",
     "gradle daemon"),
    ("/opt/homebrew/bin/postgres", "/opt/homebrew/bin/postgres -D /var/pg", "postgres"),
    ("/Applications/Cursor.app/Contents/Frameworks/Cursor Helper (Plugin).app/Contents/MacOS/Cursor Helper (Plugin)",
     "Cursor Helper (Plugin): extension-host", "Cursor Helper (Plugin)"),
])
def test_friendly_names(exe, args, name):
    assert ports_api.friendly_name(exe, args) == name


def test_kinds():
    assert ports_api.kind_of("postgres", "/opt/homebrew/bin/postgres", 5432) == "db"
    assert ports_api.kind_of("redis-server", "/usr/bin/redis-server", 6380) == "db"
    assert ports_api.kind_of("vite", "/usr/bin/node", 5173) == "web"
    assert ports_api.kind_of("vite", "/usr/bin/node", 5432) == "web"  # a node app on 5432 is still node
    assert ports_api.kind_of("x", "/Applications/Cursor.app/Contents/MacOS/Cursor", 4000) == "app"
    assert ports_api.kind_of("com.docker.backend", "/Applications/Docker.app/Contents/MacOS/com.docker.backend", 8080) == "container"


# ─── Real processes ───────────────────────────────────────────────────────


@needs_lsof
def test_lists_a_server_in_this_project_and_another_elsewhere(tmp_path, monkeypatch):
    proj, other = tmp_path / "proj", tmp_path / "other"
    proj.mkdir()
    other.mkdir()
    a, port_a = _server(proj)
    b, port_b = _server(other)
    try:
        # Started by this process (= Jarvis here): labelled and counted as this project's.
        row_b = _row(port_b, proj)
        assert row_b["owner"] == "jarvis" and row_b["owner_label"] == "Jarvis" and row_b["here"]
        # Started by someone else: only its folder decides.
        monkeypatch.setattr(ports_api, "_owner", lambda *a: ("", ""))
        row_a, row_b = _row(port_a, proj), _row(port_b, proj)
        assert row_a and row_a["pid"] == a.pid and row_a["here"] and row_a["scope"] == "local"
        assert row_a["name"] == "serve_here.py" and row_a["kind"] == "web" and row_a["can_kill"]
        assert row_a["hosts"] == ["127.0.0.1"] and "serve_here.py" in row_a["command"]
        assert row_b and not row_b["here"]
        rows = ports_api.list_ports(str(proj), refresh=True)["rows"]
        assert rows.index(row_a) < rows.index(row_b)  # this project's servers first
    finally:
        a.kill()
        b.kill()
        a.wait()
        b.wait()


@needs_lsof
def test_this_jarvis_is_never_listed_or_stopped(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        assert _row(port, tmp_path) is None
        res = ports_api.kill(os.getpid(), port, root=str(tmp_path))
        assert not res["ok"] and res["code"] == "protected"


@needs_lsof
def test_stop_frees_the_port(tmp_path):
    proc, port = _server(tmp_path)
    try:
        res = ports_api.kill(proc.pid, port, root=str(tmp_path))
        assert res["ok"] and res["signal"] == "SIGTERM" and res["name"] == "serve_here.py"
        assert proc.wait(timeout=5) != 0
        assert _row(port, tmp_path) is None
        # Asked again: it's already gone, which is fine.
        assert ports_api.kill(proc.pid, port, root=str(tmp_path))["gone"]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@needs_lsof
def test_a_process_that_ignores_sigterm_offers_force_quit(tmp_path, monkeypatch):
    monkeypatch.setattr(ports_api, "KILL_WAIT", 0.8)
    proc, port = _server(tmp_path, "stubborn")
    try:
        res = ports_api.kill(proc.pid, port, root=str(tmp_path))
        assert not res["ok"] and res["code"] == "still_running" and proc.poll() is None
        res = ports_api.kill(proc.pid, port, force=True, root=str(tmp_path))
        assert res["ok"] and res["signal"] == "SIGKILL"
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@needs_lsof
def test_a_reused_pid_is_not_hit(tmp_path):
    proc, port = _server(tmp_path)
    try:
        # The page names (pid, port); a pid that doesn't listen there is left alone.
        res = ports_api.kill(proc.pid, port + 1 if port < 65535 else port - 1, root=str(tmp_path))
        assert res["ok"] and res["gone"] and proc.poll() is None
    finally:
        proc.kill()
        proc.wait()


def test_bad_input_and_unknown_op():
    assert not ports_api.kill("x", 80)["ok"]
    assert not ports_api.kill(1, 80)["ok"]
    assert "unknown" in ports_api.post("nope", {})["error"]


def test_no_lsof_no_ss_says_so(monkeypatch):
    monkeypatch.setattr(ports_api.shutil, "which", lambda _name: None)
    data = ports_api.list_ports("/", refresh=True)
    assert data["ok"] and data["available"] is False and data["rows"] == [] and "lsof" in data["error"]


# ─── HTTP ─────────────────────────────────────────────────────────────────


def _start():
    from jarvis.web.server import start_web_server

    bridge = WebBridge()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server, _urls, port = start_web_server(bridge=bridge, app=None, port=port, host="127.0.0.1")
    return bridge, server, f"http://127.0.0.1:{port}"


@needs_lsof
def test_http_list_and_kill(tmp_path, monkeypatch):
    from jarvis.web.server import stop_web_server

    monkeypatch.chdir(tmp_path)
    proc, port = _server(tmp_path)
    bridge, server, base = _start()
    auth = {"Content-Type": "application/json", "Authorization": f"Bearer {bridge.token}"}
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{base}/api/ports?refresh=1", headers=auth), timeout=10) as r:
            body = json.loads(r.read())
        assert body["can_kill"] is True and body["api"] == ports_api.PORTS_API_VERSION
        assert any(r["port"] == port and r["here"] for r in body["rows"])
        assert all(r["pid"] != os.getpid() for r in body["rows"])  # the web remote itself
        req = urllib.request.Request(f"{base}/api/ports", method="POST", headers=auth,
                                     data=json.dumps({"op": "kill", "pid": proc.pid, "port": port}).encode())
        with urllib.request.urlopen(req, timeout=10) as r:
            assert json.loads(r.read())["ok"]
        proc.wait(timeout=5)
    finally:
        stop_web_server(server, bridge)
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_http_kill_through_a_tunnel_is_refused(tmp_path, monkeypatch):
    from jarvis.web.server import stop_web_server

    killed = []
    monkeypatch.setattr(ports_api, "kill", lambda *a, **k: killed.append(a) or {"ok": True})
    bridge, server, base = _start()
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {bridge.token}",
               "X-Forwarded-For": "203.0.113.9"}
    try:
        req = urllib.request.Request(f"{base}/api/ports", method="POST", headers=headers,
                                     data=json.dumps({"op": "kill", "pid": 4242, "port": 3000}).encode())
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req, timeout=5)
        assert err.value.code == 403 and not killed
        # "Terminal on the link" turned on from this computer → allowed.
        bridge.terminal_over_tunnel = True
        req = urllib.request.Request(f"{base}/api/ports", method="POST", headers=headers,
                                     data=json.dumps({"op": "kill", "pid": 4242, "port": 3000}).encode())
        with urllib.request.urlopen(req, timeout=5) as r:
            assert json.loads(r.read())["ok"] and killed
    finally:
        stop_web_server(server, bridge)


# ─── Page wiring ──────────────────────────────────────────────────────────


def test_page_wiring():
    app = (STATIC / "js" / "app.js").read_text()
    assert "import { initPorts } from './ports.js'" in app and "initPorts();" in app
    js = (STATIC / "js" / "ports.js").read_text()
    # Its own data attribute, so git.js's card click handler never runs these.
    assert "data-act=" not in js and "data-sact=" in js
    assert "'/api/ports'" in js and "op: 'kill'" in js and "Force quit" in js
    assert ".gc-servers" in (STATIC / "css" / "git.css").read_text()
