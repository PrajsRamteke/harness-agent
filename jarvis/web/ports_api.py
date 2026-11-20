"""Servers in the web inspector: every TCP port listening on this computer,
who runs it, and a way to stop it.

UI-free. ``list_ports(root)`` answers ``GET /api/ports``; ``kill(pid, port)``
answers ``POST /api/ports {op: kill}``. Every external command goes through
:func:`_run`, so tests can swap in a fake.

What a row says:

* ``port`` / ``hosts`` / ``scope`` — ``local`` (loopback only) or ``all``
  (reachable from the network).
* ``name`` — a readable name: ``postgres``, ``next-server``, ``vite``,
  ``http.server``, ``gradle daemon`` … (an interpreter's script, not "node").
* ``owner`` — who started it: ``jarvis`` (a command Jarvis ran),
  ``job`` (a background job, ``#N``), ``terminal`` (a shell in the web
  terminal panel, by tab name), ``project`` (another Jarvis), else ``""``.
* ``here`` — it runs inside this project (its working folder) or Jarvis /
  the terminal panel started it.
* ``can_kill`` / ``why`` — this Jarvis itself, the process that runs it,
  another Jarvis (stop those from Projects) and other users' processes are
  never stopped from here.

macOS's own listeners (AirPlay on :5000/:7000, ``rapportd`` …) are counted
in ``hidden`` but not listed: nobody wants to kill them.
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

PORTS_API_VERSION = 1

RUN_TIMEOUT = 6.0
CACHE_SECONDS = 1.0
KILL_WAIT = 3.0          # SIGTERM: how long to wait for the port to close
FORCE_WAIT = 1.5         # SIGKILL
COMMAND_MAX = 600        # characters of the command line sent to the page

# Executables that belong to the OS. Their ports are counted, never listed.
SYSTEM_PREFIXES = ("/System/", "/usr/libexec/", "/usr/sbin/", "/sbin/", "/Library/Apple/")

DB_NAMES = {
    "postgres", "postmaster", "mysqld", "mariadbd", "mongod", "mongos", "redis-server",
    "valkey-server", "memcached", "clickhouse", "clickhouse-server", "cockroach",
    "elasticsearch", "opensearch", "cassandra", "neo4j", "couchdb", "influxd", "etcd",
    "minio", "rabbitmq-server", "beam.smp", "kafka", "nats-server", "surreal", "qdrant",
    "meilisearch", "typesense-server", "dragonfly", "keydb-server",
}
DB_PORTS = {
    5432: "postgres", 3306: "mysql", 6379: "redis", 27017: "mongodb", 11211: "memcached",
    9200: "elasticsearch", 5984: "couchdb", 7687: "neo4j", 8086: "influxdb",
    26257: "cockroach", 9042: "cassandra", 1433: "sql server", 1521: "oracle",
    4222: "nats", 5672: "rabbitmq", 9092: "kafka", 2181: "zookeeper", 6333: "qdrant",
    7700: "meilisearch", 8108: "typesense",
}
INTERPRETERS = re.compile(r"^(node|nodejs|bun|deno|python[0-9.]*|Python|ruby|java|php|perl|dotnet|elixir|erl|beam\.smp|uv)$")
CONTAINER_NAMES = {"com.docker.backend", "com.docker.vpnkit", "vpnkit", "docker-proxy", "OrbStack Helper", "orbstack", "limactl", "colima", "podman", "gvproxy"}

_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "root": "", "data": None}


# ─── Running commands ──────────────────────────────────────────────────────

def _run(args: list[str], timeout: float = RUN_TIMEOUT) -> tuple[int, str]:
    """Run a command, return (exit code, stdout). Never raises."""
    try:
        res = subprocess.run(  # noqa: S603 - fixed argv, no shell
            args, capture_output=True, text=True, errors="replace",
            timeout=timeout, stdin=subprocess.DEVNULL,
        )
        return res.returncode, res.stdout
    except (OSError, subprocess.SubprocessError):
        return 127, ""


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A finished child of ours is a zombie until reaped: it still "exists".
    code, out = _run(["ps", "-o", "stat=", "-p", str(pid)], timeout=2.0)
    return code == 0 and bool(out.strip()) and not out.strip().startswith("Z")


# ─── Parsing ───────────────────────────────────────────────────────────────

def _split_addr(name: str) -> tuple[str, int] | None:
    """``127.0.0.1:5432`` / ``[::1]:5432`` / ``*:7000`` → (host, port)."""
    name = name.strip().split(" ", 1)[0]
    host, _, port = name.rpartition(":")
    if not port.isdigit():
        return None
    host = host.strip("[]") or "*"
    return host, int(port)


def parse_lsof(out: str) -> list[tuple[int, str, str, int]]:
    """``lsof -F pcn`` → [(pid, command, host, port)], one per listening socket."""
    rows: list[tuple[int, str, str, int]] = []
    pid, cmd = 0, ""
    for line in out.splitlines():
        if not line:
            continue
        tag, val = line[0], line[1:]
        if tag == "p":
            pid = int(val) if val.isdigit() else 0
            cmd = ""
        elif tag == "c":
            cmd = val
        elif tag == "n" and pid:
            if "->" in val:  # a connection, not a listener
                continue
            addr = _split_addr(val)
            if addr:
                rows.append((pid, cmd, addr[0], addr[1]))
    return rows


_SS_USERS = re.compile(r'\("([^"]*)",pid=(\d+)')


def parse_ss(out: str) -> list[tuple[int, str, str, int]]:
    """``ss -Hltnp`` (Linux without lsof) → [(pid, command, host, port)]."""
    rows: list[tuple[int, str, str, int]] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        addr = _split_addr(parts[3])
        if not addr:
            continue
        users = _SS_USERS.findall(line)
        for cmd, pid in users[:1]:
            rows.append((int(pid), cmd, addr[0], addr[1]))
    return rows


def parse_ps_table(out: str) -> dict[int, tuple[int, int, str]]:
    """``ps -axww -o pid=,ppid=,uid=,comm=`` → {pid: (ppid, uid, executable)}."""
    table: dict[int, tuple[int, int, str]] = {}
    for line in out.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        try:
            uid = int(parts[2])
        except ValueError:
            uid = -1
        table[int(parts[0])] = (int(parts[1]), uid, parts[3] if len(parts) > 3 else "")
    return table


def parse_pid_values(out: str) -> dict[int, str]:
    """``ps -o pid=,args=`` → {pid: args}."""
    vals: dict[int, str] = {}
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if parts and parts[0].isdigit():
            vals[int(parts[0])] = parts[1] if len(parts) > 1 else ""
    return vals


def parse_lsof_cwd(out: str) -> dict[int, str]:
    """``lsof -a -d cwd -F pn`` → {pid: folder}."""
    cwds: dict[int, str] = {}
    pid = 0
    for line in out.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid:
            cwds[pid] = line[1:]
    return cwds


# ─── Names ─────────────────────────────────────────────────────────────────

def app_name(exe: str) -> str:
    """``/Applications/Cursor.app/Contents/…`` → ``Cursor`` (the outer bundle)."""
    m = re.search(r"/([^/]+)\.app/Contents/", exe or "")
    # Python.org / Homebrew Pythons run from a Python.app stub: not an app.
    return m.group(1) if m and m.group(1) != "Python" else ""


def _node_pkg(path: str) -> str:
    """A script inside node_modules → its package (``.bin/vite`` → ``vite``)."""
    tail = path.rsplit("node_modules/", 1)[1]
    parts = [p for p in tail.split("/") if p]
    if not parts:
        return ""
    if parts[0] == ".bin" and len(parts) > 1:
        return parts[1]
    if parts[0].startswith("@") and len(parts) > 1:
        return f"{parts[0]}/{parts[1]}"
    return parts[0]


def friendly_name(exe: str, args: str) -> str:
    """What to call a process: the script an interpreter runs, else the program."""
    base = os.path.basename(exe or "") or os.path.basename(args.split()[0] if args.split() else "")
    if base == "postmaster":
        return "postgres"
    if not INTERPRETERS.match(base):
        return base or "process"
    # argv: the executable's own path may hold spaces ("Android Studio.app").
    if exe and args.startswith(exe):
        rest = args[len(exe):].split()
    else:
        tokens = args.split()
        first = os.path.basename(tokens[0]) if tokens else ""
        if tokens and not INTERPRETERS.match(first):
            # The server renamed its process (Next.js: "next-server (v15.1.0)").
            return args.split("(", 1)[0].strip() or base
        rest = tokens[1:]
    kind = base
    if kind.startswith("java"):
        if "GradleDaemon" in args:
            return "gradle daemon"
        if "KotlinCompileDaemon" in args:
            return "kotlin daemon"
        if "-jar" in rest:
            i = rest.index("-jar")
            if i + 1 < len(rest):
                return os.path.basename(rest[i + 1])
        for tok in reversed(rest):
            if re.match(r"^[a-z][\w]*(\.[\w$]+)+$", tok) and tok.rsplit(".", 1)[-1][:1].isupper():
                return tok.rsplit(".", 1)[-1]
        return "java"
    skip_next = False
    for i, tok in enumerate(rest):
        if skip_next:
            skip_next = False
            continue
        if kind.startswith(("python", "Python")) and tok == "-m" and i + 1 < len(rest):
            return rest[i + 1]
        if tok in ("-c", "-e", "--eval"):
            return kind  # inline code: nothing better to call it
        if tok in ("-r", "--require", "--import", "--loader", "-W", "-X"):
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        if "node_modules/" in tok:
            pkg = _node_pkg(tok)
            if pkg:
                return pkg
        name = os.path.basename(tok.rstrip("/"))
        if name in ("manage.py",) and i + 1 < len(rest):
            return f"{name} {rest[i + 1]}"
        if name == "run" and kind in ("bun", "deno", "uv") and i + 1 < len(rest):
            return f"{kind} {rest[i + 1]}"
        return name or kind
    return kind


def kind_of(name: str, exe: str, port: int) -> str:
    """``db`` · ``container`` · ``app`` · ``web``."""
    base = os.path.basename(exe or "")
    low = name.lower()
    if base in CONTAINER_NAMES or name in CONTAINER_NAMES:
        return "container"
    if base in DB_NAMES or low in DB_NAMES or any(low.startswith(d) for d in ("postgres", "mysql", "mongo", "redis")):
        return "db"
    if port in DB_PORTS and not INTERPRETERS.match(base):
        return "db"
    if app_name(exe):
        return "app"
    return "web"


def _is_system(exe: str) -> bool:
    return bool(exe) and exe.startswith(SYSTEM_PREFIXES)


def _display(path: str) -> str:
    home = str(Path.home())
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def _inside(path: str, root: str) -> bool:
    if not path or not root:
        return False
    try:
        p = os.path.realpath(path)
        r = os.path.realpath(root)
    except OSError:
        return False
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


# ─── Who started it ────────────────────────────────────────────────────────

def _terminal_shells() -> dict[int, str]:
    """{shell pid: tab title} for the web terminal panel's shells."""
    try:
        from . import terminal_api

        return terminal_api.shell_pids()
    except Exception:
        return {}


def _background_jobs() -> dict[int, int]:
    """{pid: job number} for Jarvis's background jobs (run_bg)."""
    try:
        from ..tools import background

        return {j.proc.pid: j.id for j in background.jobs() if j.running}
    except Exception:
        return {}


def _other_jarvis() -> dict[int, str]:
    """{pid: project name} for the other Jarvis instances on this computer."""
    try:
        from . import registry

        out: dict[int, str] = {}
        for rec in registry.list_instances(prune=False):
            pid = int(rec.get("pid") or 0)
            if pid and pid != os.getpid():
                out[pid] = str(rec.get("project") or os.path.basename(str(rec.get("cwd") or "")) or "another project")
        return out
    except Exception:
        return {}


def _ancestors(pid: int, table: dict[int, tuple[int, int, str]]) -> list[int]:
    chain: list[int] = []
    seen = {pid}
    cur = table.get(pid, (0, 0, ""))[0]
    while cur > 1 and cur not in seen and len(chain) < 64:
        chain.append(cur)
        seen.add(cur)
        cur = table.get(cur, (0, 0, ""))[0]
    return chain


def _owner(pid: int, table: dict[int, tuple[int, int, str]], shells: dict[int, str],
           jobs: dict[int, int], others: dict[int, str]) -> tuple[str, str]:
    """(owner kind, label) — the nearest ancestor that tells us something."""
    me = os.getpid()
    if pid in others:
        return "project", f"Jarvis · {others[pid]}"
    for p in [pid, *_ancestors(pid, table)]:
        if p in jobs:
            return "job", f"Job #{jobs[p]}"
        if p in shells:
            return "terminal", f"Terminal · {shells[p]}" if shells[p] and shells[p] != "Terminal" else "Terminal"
        if p == me:
            return "jarvis", "Jarvis"
        if p in others:
            return "project", f"Jarvis · {others[p]}"
    return "", ""


# ─── Listing ───────────────────────────────────────────────────────────────

def _listeners() -> tuple[list[tuple[int, str, str, int]], str]:
    """Every listening TCP socket we can see, and the tool that answered."""
    if shutil.which("lsof"):
        code, out = _run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-F", "pcn"])
        if code in (0, 1):  # 1 = nothing found
            return parse_lsof(out), "lsof"
    if shutil.which("ss"):
        code, out = _run(["ss", "-Hltnp"])
        if code == 0:
            return parse_ss(out), "ss"
    return [], ""


def _cwds(pids: list[int]) -> dict[int, str]:
    if not pids:
        return {}
    if sys.platform.startswith("linux"):
        out: dict[int, str] = {}
        for pid in pids:
            try:
                out[pid] = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                pass
        return out
    code, text = _run(["lsof", "-a", "-d", "cwd", "-F", "pn", "-p", ",".join(map(str, pids))])
    return parse_lsof_cwd(text) if text else {}


_libproc: Any = None


def _darwin_path(pid: int) -> str:
    """The executable's real path on macOS (``ps`` shows a renamed process's
    title instead — Electron helpers, Next.js …)."""
    global _libproc
    try:
        import ctypes
        import ctypes.util

        if _libproc is None:
            _libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")
        buf = ctypes.create_string_buffer(4096)
        n = _libproc.proc_pidpath(int(pid), buf, ctypes.c_uint32(4096))
        return buf.value.decode("utf-8", "replace") if n > 0 else ""
    except Exception:
        _libproc = False
        return ""


def _exe_paths(pids: list[int], table: dict[int, tuple[int, int, str]]) -> dict[int, str]:
    out = {pid: table.get(pid, (0, 0, ""))[2] for pid in pids}
    if sys.platform == "darwin" and _libproc is not False:
        for pid in pids:
            path = _darwin_path(pid)
            if path:
                out[pid] = path
    if sys.platform.startswith("linux"):
        for pid in pids:
            try:
                out[pid] = os.readlink(f"/proc/{pid}/exe")
            except OSError:
                pass
    return out


def _protected() -> set[int]:
    """This Jarvis and every process above it (the shell / terminal that runs it)."""
    code, out = _run(["ps", "-axww", "-o", "pid=,ppid=,uid=,comm="])
    table = parse_ps_table(out) if code == 0 else {}
    me = os.getpid()
    return {me, *_ancestors(me, table)}


def _scan(root: str) -> dict[str, Any]:
    socks, tool = _listeners()
    if not tool:
        return {
            "ok": True, "available": False, "rows": [], "hidden": 0,
            "error": "Can't list ports here: needs lsof (macOS, most Linux) or ss.",
        }
    code, ps_out = _run(["ps", "-axww", "-o", "pid=,ppid=,uid=,comm="])
    table = parse_ps_table(ps_out) if code == 0 else {}
    me = os.getpid()
    pids = sorted({s[0] for s in socks if s[0] != me})
    exes = _exe_paths(pids, table)
    user_pids = [p for p in pids if not _is_system(exes.get(p, ""))]
    hidden_pids = set(pids) - set(user_pids)
    args: dict[int, str] = {}
    if user_pids:
        _, a_out = _run(["ps", "-ww", "-o", "pid=,args=", "-p", ",".join(map(str, user_pids))])
        args = parse_pid_values(a_out)
    cwds = _cwds(user_pids)
    shells, jobs, others = _terminal_shells(), _background_jobs(), _other_jarvis()
    protected = {me, *_ancestors(me, table)}
    my_uid = os.getuid() if hasattr(os, "getuid") else -1

    grouped: dict[tuple[int, int], dict[str, Any]] = {}
    hidden = set()
    for pid, cmd, host, port in socks:
        if pid == me:
            continue  # this web remote itself
        if pid in hidden_pids:
            hidden.add((pid, port))
            continue
        key = (pid, port)
        row = grouped.get(key)
        if row is None:
            exe = exes.get(pid) or cmd
            argv = args.get(pid, "") or cmd
            name = friendly_name(exe, argv) or cmd
            owner, owner_label = _owner(pid, table, shells, jobs, others)
            cwd = cwds.get(pid, "")
            uid = table.get(pid, (0, my_uid, ""))[1]
            why = ""
            if pid in protected:
                why = "This runs Jarvis — quit it there"
            elif owner == "project" and pid in others:
                why = "Another Jarvis — stop it from Projects"
            elif my_uid >= 0 and uid >= 0 and uid != my_uid:
                why = "Owned by another user"
            row = {
                "id": f"{pid}:{port}",
                "port": port,
                "pid": pid,
                "name": name,
                "exe": exe,
                "command": argv[:COMMAND_MAX],
                "cwd": cwd,
                "cwd_display": _display(cwd) if cwd else "",
                "app": app_name(exe),
                "kind": kind_of(name, exe, port),
                "owner": owner,
                "owner_label": owner_label,
                "here": owner in ("jarvis", "job", "terminal") or _inside(cwd, root),
                "hosts": [],
                "scope": "local",
                "can_kill": not why,
                "why": why,
            }
            if row["kind"] == "db" and row["name"] in ("", cmd) and port in DB_PORTS:
                row["name"] = DB_PORTS[port]
            grouped[key] = row
        if host not in row["hosts"]:
            row["hosts"].append(host)
        if host in ("*", "0.0.0.0", "::"):
            row["scope"] = "all"
    rows = sorted(grouped.values(), key=lambda r: (not r["here"], r["kind"] == "app", r["port"]))
    return {"ok": True, "available": True, "rows": rows, "hidden": len(hidden), "tool": tool, "root": root}


def list_ports(root: str | None = None, *, refresh: bool = False) -> dict[str, Any]:
    """Every listening port (cached ``CACHE_SECONDS``; several pages poll)."""
    root = root or os.getcwd()
    now = time.monotonic()
    with _lock:
        if (not refresh and _cache["data"] is not None and _cache["root"] == root
                and now - _cache["at"] < CACHE_SECONDS):
            return _cache["data"]
    data = _scan(root)
    data["api"] = PORTS_API_VERSION
    with _lock:
        _cache.update(at=time.monotonic(), root=root, data=data)
    return data


def forget() -> None:
    with _lock:
        _cache["data"] = None


# ─── Stopping ──────────────────────────────────────────────────────────────

def _listening(pid: int, port: int) -> bool:
    socks, _ = _listeners()
    return any(p == pid and pt == port for p, _c, _h, pt in socks)


def _holder(port: int) -> int:
    """Who listens on ``port`` now (0 = nobody)."""
    socks, _ = _listeners()
    return next((p for p, _c, _h, pt in socks if pt == port), 0)


def kill(pid: Any, port: Any, *, force: bool = False, root: str | None = None) -> dict[str, Any]:
    """Stop the process listening on ``port`` (SIGTERM, or SIGKILL with ``force``).

    The page names a (pid, port) pair it was shown; it is checked again here so
    a pid reused since then is never hit.
    """
    try:
        pid, port = int(pid), int(port)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Pick a server to stop."}
    if pid <= 1 or not 0 < port < 65536:
        return {"ok": False, "error": "Pick a server to stop."}
    forget()
    data = list_ports(root, refresh=True)
    row = next((r for r in data.get("rows", []) if r["pid"] == pid and r["port"] == port), None)
    if row is None:
        if pid == os.getpid():
            return {"ok": False, "code": "protected", "error": "That's this Jarvis's own web remote."}
        return {"ok": True, "gone": True, "port": port, "pid": pid, "message": f"Nothing listens on :{port} anymore"}
    if not row["can_kill"]:
        return {"ok": False, "code": "protected", "error": row["why"] or "That process can't be stopped from here."}
    if pid in _protected():  # double check right before the signal
        return {"ok": False, "code": "protected", "error": "This runs Jarvis — quit it there"}
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        forget()
        return {"ok": True, "gone": True, "port": port, "pid": pid, "name": row["name"]}
    except PermissionError:
        return {"ok": False, "code": "denied", "error": f"Not allowed to stop PID {pid} ({row['name']})."}
    except OSError as exc:
        return {"ok": False, "error": f"Could not stop PID {pid}: {exc}"}
    deadline = time.monotonic() + (FORCE_WAIT if force else KILL_WAIT)
    stopped = False
    while time.monotonic() < deadline:
        time.sleep(0.15)
        if not _pid_alive(pid) or not _listening(pid, port):
            stopped = True
            break
    forget()
    if not stopped:
        return {
            "ok": False, "code": "still_running", "port": port, "pid": pid, "name": row["name"],
            "error": f"{row['name']} (PID {pid}) is still running on :{port}.",
        }
    result: dict[str, Any] = {
        "ok": True, "port": port, "pid": pid, "name": row["name"],
        "signal": "SIGKILL" if force else "SIGTERM",
    }
    # A watcher (nodemon, a dev server's parent) may have started it again.
    time.sleep(0.3)
    again = _holder(port)
    if again and again != pid:
        result["restarted_by"] = again
    return result


def post(op: str, data: dict[str, Any], *, root: str | None = None) -> dict[str, Any]:
    if op == "kill":
        return kill(data.get("pid"), data.get("port"), force=bool(data.get("force")), root=root)
    if op == "list":
        return list_ports(root, refresh=True)
    return {"ok": False, "error": f"unknown ports op: {op}"}
