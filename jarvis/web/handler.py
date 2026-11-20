"""HTTP request handler for Jarvis web remote (API + static assets)."""
from __future__ import annotations

import hmac
import ipaddress
import json
import mimetypes
import os
import queue
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import hub, registry
from .bridge import CLOSE_SENTINEL, WebBridge
from .pickers_api import (
    get_skill,
    list_agents,
    list_mcp_servers,
    list_models,
    list_sessions,
    list_skills,
)
from .state_api import snapshot_from_state, state_fields

if TYPE_CHECKING:
    from ..tui.app import JarvisTUI

_STATIC_DIR = Path(__file__).with_name("static")
_HEARTBEAT_SECS = 8.0
_POLL_WAIT_SECS = 20.0
_PING = b'data: {"type": "ping", "data": {}, "ts": 0}\n\n'
_INDEX_PATH = _STATIC_DIR / "index.html"
_SW_PATH = _STATIC_DIR / "sw.js"
_APP_BG = "#0a0a0b"  # matches <meta name="theme-color"> in index.html

_MIME = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
}


def _normalize_answers(result: dict[str, Any]) -> dict[str, Any]:
    """Accept ``selected`` (older web clients) as ``selected_ids``.

    ``ask_user_question`` consumers (plan approval, the tool result) read
    ``selected_ids`` / ``labels`` — the same shape the TUI askbar returns.
    """
    answers = []
    for ans in result.get("answers") or []:
        if not isinstance(ans, dict):
            continue
        ans = dict(ans)
        if "selected_ids" not in ans and isinstance(ans.get("selected"), list):
            ans["selected_ids"] = ans.pop("selected")
        ans.setdefault("selected_ids", [])
        ans.setdefault("labels", [])
        answers.append(ans)
    out = dict(result)
    out["answers"] = answers
    return out


class WebHandler(BaseHTTPRequestHandler):
    bridge: WebBridge
    app: JarvisTUI | None = None
    instance_id: str | None = None  # this server's entry in ``registry`` (None: not listed)
    _base = ""  # "/p/<id>" while serving a page opened through the project switcher

    def log_message(self, *_args: Any) -> None:
        return

    def _authorized(self) -> bool:
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return self._token_ok(auth[7:].strip())
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        token = (qs.get("token") or [""])[0]
        return self._token_ok(token)

    # Headers a reverse proxy / tunnel adds. Their presence means the request
    # did not come straight from a browser on this network.
    _PROXY_HEADERS = (
        "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded",
        "X-Real-IP", "Cf-Connecting-Ip", "Cf-Ray", "Cdn-Loop", "Ngrok-Trace-Id",
    )

    def _may_hand_out_token(self) -> bool:
        """Only a direct visit from this computer or the LAN gets the token.

        A tunnel (cloudflared / ngrok) connects from 127.0.0.1 too, so the
        client address alone can't tell — proxy headers and the tunnel's
        public Host can.
        """
        for name in self._PROXY_HEADERS:
            if self.headers.get(name):
                return False
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        public_host = (getattr(self.bridge, "public_host", "") or "").lower()
        if public_host and host == public_host:
            return False
        if host.endswith((".trycloudflare.com", ".ngrok-free.app", ".ngrok.app", ".ngrok.io", ".ngrok.dev")):
            return False
        try:
            ip = ipaddress.ip_address((self.client_address or ("",))[0])
        except ValueError:
            return False
        return ip.is_loopback or ip.is_private or ip.is_link_local

    def _tunnel_request(self, op: str) -> dict[str, Any]:
        """The QR dialog's "Anywhere" switch (``/web anywhere`` / ``/web local``).

        Only a direct visit (this computer, the LAN) may turn the public link
        on or off; a page that came in through the tunnel just sees its state.
        """
        if getattr(self.bridge, "_on_action", None) is None:
            return {"ok": True, "status": "unavailable", "link": "", "can_toggle": False,
                    "error": "Start Jarvis in a terminal (jarvis --web) to use an Anywhere link."}
        can = self._may_hand_out_token()
        result = self.bridge.request_action("tunnel", {"op": op if can else "status"})
        if not isinstance(result, dict):
            result = {"ok": False, "status": "error", "error": "invalid response"}
        result = dict(result)
        if op != "status" and not can:
            result.update(ok=False, code="remote",
                          error="Turn the Anywhere link on or off from this computer or your own network.")
        result["can_toggle"] = can
        return result

    def _token_ok(self, token: str) -> bool:
        return hmac.compare_digest(token.encode("utf-8"), self.bridge.token.encode("utf-8"))

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # Assets change with every upgrade and are tiny — always revalidate.
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any], *, close: bool = False) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if not close:
            self._send_bytes(status, body, "application/json; charset=utf-8")
            return
        # Answering before the request body was read: the socket can't be reused.
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    def _busy(self) -> bool:
        return bool(getattr(self.app, "_busy", False)) if self.app else False

    def _snapshot(self) -> dict[str, Any]:
        snap = snapshot_from_state(busy=self._busy())
        # LAN link (with token) so "Copy link" works on other devices too.
        snap["remote_url"] = str(
            getattr(self.app, "_web_public_link", "")
            or getattr(self.app, "_web_primary_url", "")
            or ""
        )
        return snap

    def _parse_query(self) -> tuple[str, dict[str, list[str]]]:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)
        return path, qs

    def _resolve_project(self, path: str) -> tuple[str, str]:
        """Strip ``/p/<id>``: ``(path, id of another project or "")``.

        Sets ``_base`` so redirects keep the prefix. ``/p/<this server's id>``
        is just this server; ``/static`` is shared by every project.
        """
        self._base = ""
        project = hub.split_project_path(path)
        if project is None:
            return path, ""
        pid, rest = project
        if rest.startswith("/static/"):
            return rest, ""
        self._base = f"/p/{pid}"
        return (rest.rstrip("/") or "/"), ("" if pid == self.instance_id else pid)

    def _request_hostname(self) -> str | None:
        """The host name this request was sent to, without the port (``[::1]`` kept bracketed)."""
        host = (self.headers.get("Host") or "").strip()
        if host.startswith("["):
            end = host.find("]")
            name = host[: end + 1] if end > 0 else ""
        else:
            name = host.split(":", 1)[0]
        return name if re.fullmatch(r"[A-Za-z0-9.\-]+|\[[0-9A-Fa-f:.]+\]", name or "") else None

    def _forward_to_project(self, pid: str, *, close: bool = False) -> None:
        record = registry.get(pid)
        if record is None:
            self._send_json(404, {"error": "That project is no longer running."}, close=close)
            return
        hub.forward(self, record, self.path[len(f"/p/{pid}"):])

    def _query_str(self, qs: dict[str, list[str]], key: str, default: str = "") -> str:
        return (qs.get(key) or [default])[0]

    def _query_int(self, qs: dict[str, list[str]], key: str, default: int) -> int:
        try:
            return int(self._query_str(qs, key, str(default)) or default)
        except ValueError:
            return default

    def _serve_index(self) -> None:
        if not _INDEX_PATH.is_file():
            self._send_json(500, {"error": "index.html missing"})
            return
        self._send_bytes(200, _INDEX_PATH.read_bytes(), "text/html; charset=utf-8")

    def _serve_manifest(self, qs: dict[str, list[str]]) -> None:
        """Web app manifest (Add to Home Screen / Install).

        The installed app opens ``start_url``; it carries the token only for a
        page that already has it (the link tag passes it along) — otherwise
        the app starts at ``/`` like any other visit.
        """
        token = self._query_str(qs, "token")
        start = f"/?token={urllib.parse.quote(token)}" if token and self._token_ok(token) else "/"
        icon = "/static/icons/"
        manifest = {
            "id": "/",
            "name": "Jarvis",
            "short_name": "Jarvis",
            "description": "Jarvis web remote: your Jarvis sessions from any device.",
            "start_url": start,
            "scope": "/",
            "display": "standalone",
            "background_color": _APP_BG,
            "theme_color": _APP_BG,
            "icons": [
                {"src": icon + "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": icon + "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                {"src": icon + "maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            ],
        }
        body = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
        self._send_bytes(200, body, "application/manifest+json; charset=utf-8")

    def _serve_service_worker(self) -> None:
        """``/sw.js`` from the site root, so its scope covers every page (``/``, ``/p/<id>/``)."""
        if not _SW_PATH.is_file():
            self.send_response(404)
            self.end_headers()
            return
        body = _SW_PATH.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Service-Worker-Allowed", "/")
        self.end_headers()
        self.wfile.write(body)

    def _push_request(self, path: str, data: dict[str, Any]) -> None:
        """``/api/push/*`` that belong to the device, not a project (never forwarded)."""
        from . import push

        endpoint = str(data.get("endpoint") or "")
        try:
            if path == "/api/push/subscribe":
                label = str(data.get("label") or self.headers.get("User-Agent") or "")
                # The page's own server's token: the link a notification opens.
                push.add_subscription(data.get("subscription"), token=self.bridge.token, label=label)
                self._send_json(200, {"ok": True})
            elif path == "/api/push/unsubscribe":
                self._send_json(200, {"ok": True, "removed": push.remove_subscription(endpoint)})
            else:  # /api/push/test
                self._send_json(200, push.send_test(endpoint))
        except push.PushError as exc:
            self._send_json(200, {"ok": False, "error": str(exc)})

    def _serve_static(self, path: str) -> None:
        if not path.startswith("/static/"):
            self.send_response(404)
            self.end_headers()
            return
        rel = path[len("/static/"):]
        if ".." in rel or rel.startswith("/"):
            self.send_response(403)
            self.end_headers()
            return
        file_path = (_STATIC_DIR / rel).resolve()
        if not str(file_path).startswith(str(_STATIC_DIR.resolve())):
            self.send_response(403)
            self.end_headers()
            return
        if not file_path.is_file():
            self.send_response(404)
            self.end_headers()
            return
        ext = file_path.suffix.lower()
        mime = _MIME.get(ext) or mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
        self._send_bytes(200, file_path.read_bytes(), mime)

    # ─── Media: uploads from the page, files served back by id ───────────
    _UPLOAD_READ_TIMEOUT = 60.0  # a phone that drops mid-upload must not pin a thread

    def _handle_upload(self) -> None:
        """``POST /api/upload`` — raw file body; name in ``X-File-Name`` (URL-encoded)."""
        from .. import media

        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_json(411, {"ok": False, "code": "length_required",
                                  "error": "The upload had no size. Try again."}, close=True)
            return
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(400, {"ok": False, "code": "bad_length", "error": "The upload had an invalid size."}, close=True)
            return
        name = urllib.parse.unquote(self.headers.get("X-File-Name") or "")
        ctype = self.headers.get("Content-Type") or ""
        previous = self.connection.gettimeout()
        try:
            self.connection.settimeout(self._UPLOAD_READ_TIMEOUT)
            record = media.save_upload(self.rfile, length, name, ctype)
        except media.UploadError as exc:
            # Refused before the body was read (too large / empty): close the socket.
            unread = exc.code in ("too_large", "empty", "interrupted")
            self._send_json(exc.status, {"ok": False, "code": exc.code, "error": str(exc)}, close=unread)
            return
        except Exception as exc:  # never leave the page waiting on a 500 with no body
            self._send_json(500, {"ok": False, "code": "failed",
                                  "error": f"The upload failed on the computer ({type(exc).__name__})."}, close=True)
            return
        finally:
            try:
                self.connection.settimeout(previous)
            except OSError:
                pass
        self._send_json(200, {"ok": True, "file": record})

    def _serve_media(self, uid: str, qs: dict[str, list[str]]) -> None:
        """``GET /api/media/<id>[?v=thumb|view][&dl=1]`` — byte ranges for video seeking."""
        from .. import media

        try:
            found = media.media_file(uid, self._query_str(qs, "v"))
        except Exception:
            found = None
        if found is None:
            self._send_json(404, {"error": "This file is no longer on the computer."})
            return
        path, mime, name = found
        try:
            size = path.stat().st_size
            fh = open(path, "rb")
        except OSError:
            self._send_json(404, {"error": "This file is no longer on the computer."})
            return
        with fh:
            start, end, status = 0, size - 1, 200
            rng = (self.headers.get("Range") or "").strip()
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng) if rng else None
            if m and (m.group(1) or m.group(2)) and size:
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:  # suffix range: the last N bytes
                    start = max(0, size - int(m.group(2)))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206
            length = end - start + 1 if size else 0
            disposition = "attachment" if self._query_str(qs, "dl") == "1" else "inline"
            ascii_name = re.sub(r'[^\x20-\x7e]|["\\]', "_", name) or "file"
            self.send_response(status)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Disposition",
                             f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{urllib.parse.quote(name)}")
            # Ids never point at different bytes, so the browser may keep them.
            self.send_header("Cache-Control", "private, max-age=86400")
            self.send_header("X-Content-Type-Options", "nosniff")
            # Uploaded files are shown, never run (an SVG or HTML can't script this page).
            # Chrome won't render PDFs in a sandbox, and its viewer is isolated anyway.
            csp = "default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'"
            if not mime.startswith("application/pdf"):
                csp += "; sandbox"
            self.send_header("Content-Security-Policy", csp)
            self.end_headers()
            if self.command == "HEAD":
                return
            fh.seek(start)
            remaining = length
            try:
                while remaining > 0:
                    chunk = fh.read(min(1 << 16, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass  # the viewer closed or seeked elsewhere

    def _stream_events(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        # no-transform: a tunnel / CDN (Cloudflare) must not compress or buffer
        # the stream — events have to reach the browser as they happen.
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        snap = self._snapshot()
        sub = self.bridge.subscribe()
        try:
            # Read after subscribing: a prompt asked from here on is on the
            # queue, one asked before is in this list — none falls in between.
            snap["prompts"] = self.bridge.pending_events()
            hello = json.dumps({"type": "snapshot", "data": snap, "ts": 0}, ensure_ascii=False)
            self.wfile.write(f"data: {hello}\n\n".encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    line = sub.get(timeout=_HEARTBEAT_SECS)
                except queue.Empty:
                    # A real event, not an SSE comment: the page watches for
                    # silence to spot connections that died without an error
                    # (laptop sleep, phone lock, Wi-Fi switch) and reconnects.
                    self.wfile.write(_PING)
                    self.wfile.flush()
                    continue
                if line == CLOSE_SENTINEL:
                    break
                self.wfile.write(f"data: {line}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.bridge.unsubscribe(sub)

    def _poll_events(self, qs: dict[str, list[str]]) -> None:
        """Long-poll transport — for tunnels that hold SSE back until it ends.

        No ``cursor``: the snapshot (with the pending prompts) and the cursor
        to continue from. With ``cursor``: events after it, waiting up to 20 s.
        """
        client_id = self._query_str(qs, "cid")[:64]
        raw = self._query_str(qs, "cursor").strip()
        if not raw:
            self.bridge.touch_poller(client_id)
            snap = self._snapshot()
            cursor = self.bridge.latest_seq()
            # After the cursor, like the SSE stream's subscribe.
            snap["prompts"] = self.bridge.pending_events()
            events = [{"type": "snapshot", "data": snap, "ts": 0}]
            body = json.dumps({"cursor": cursor, "events": events}, ensure_ascii=False)
        else:
            try:
                cursor = int(raw)
            except ValueError:
                cursor = -1
            body = self.bridge.poll(cursor, timeout=_POLL_WAIT_SECS, client_id=client_id)
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, no-transform")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    # ─── Terminal (terminal_api.py): a real shell on a PTY ───────────────
    def _terminal_allowed(self) -> bool:
        """A shell is outside the approval flow: direct visits only, unless the
        QR dialog's "Terminal on the link" switch was turned on.

        The token is private, but an Anywhere link is made to be handed to a
        phone, so a page that came through the tunnel gets no shell until a
        direct visit flips ``bridge.terminal_over_tunnel``.
        """
        if self._may_hand_out_token():
            return True
        return bool(getattr(self.bridge, "terminal_over_tunnel", False))

    def _terminal_tunnel_state(self) -> dict[str, Any]:
        """The "Terminal on the link" switch, as the QR dialog reads it."""
        return {
            "ok": True,
            "allowed": self._terminal_allowed(),
            "on": bool(getattr(self.bridge, "terminal_over_tunnel", False)),
            "can_toggle": self._may_hand_out_token(),
        }

    def _terminal_tunnel_request(self, on: bool) -> dict[str, Any]:
        """Flip the switch — direct visits only, so a tunnel page can never
        hand itself a shell."""
        if not self._may_hand_out_token():
            state = self._terminal_tunnel_state()
            state.update(ok=False, code="remote",
                         error="Turn this on from this computer or your own network.")
            return state
        self.bridge.terminal_over_tunnel = bool(on)
        setter = getattr(self.app, "_set_terminal_over_tunnel", None)
        if callable(setter):
            # The app prints the warning to the terminal and tells other pages.
            setter(bool(on))
        return self._terminal_tunnel_state()

    _TERMINAL_DENIED = {
        "ok": False,
        "code": "local_only",
        "error": "The terminal is only available on this computer or your own network.",
    }

    def _handle_terminal_get(self, path: str, qs: dict[str, list[str]]) -> bool:
        from . import terminal_api

        if path == "/api/terminal/list":
            self._send_json(200, {
                "ok": True,
                "allowed": self._terminal_allowed(),
                "on": bool(getattr(self.bridge, "terminal_over_tunnel", False)),
                "can_toggle": self._may_hand_out_token(),
                "terminals": terminal_api.list_terminals(),
                "cwd": os.getcwd(),
                "shell": os.environ.get("SHELL") or "",
            })
            return True
        if path == "/api/terminal/tunnel":
            self._send_json(200, self._terminal_tunnel_state())
            return True
        if path == "/api/terminal/poll":
            # Every shell the page shows, in one held request: `ids=<id>:<cursor>,…`
            if not self._terminal_allowed():
                self._send_json(200, self._TERMINAL_DENIED)
                return True
            cursors: dict[str, int] = {}
            for part in self._query_str(qs, "ids").split(","):
                tid, _, cur = part.partition(":")
                if tid:
                    try:
                        cursors[tid[:40]] = max(0, int(cur or 0))
                    except ValueError:
                        cursors[tid[:40]] = 0
                if len(cursors) >= terminal_api.MAX_SESSIONS:
                    break
            if not cursors:
                self._send_json(200, {"ok": True, "terminals": {}})
                return True
            wait = min(terminal_api.READ_WAIT_MAX, max(0.0, float(self._query_int(qs, "wait", 15000)) / 1000.0))
            self._send_json(200, terminal_api.read_many(cursors, wait))
            return True
        if path in ("/api/terminal/scripts", "/api/terminal/status"):
            # The package-script dropdown: what to offer (every package.json under
            # the project) and what the shell is doing (busy? which folder?).
            if not self._terminal_allowed():
                self._send_json(200, self._TERMINAL_DENIED)
                return True
            session = terminal_api.get_terminal(self._query_str(qs, "id"))
            if path == "/api/terminal/status":
                if session is None:
                    self._send_json(404, {"ok": False, "code": "gone", "error": "That terminal closed."})
                else:
                    self._send_json(200, {"ok": True, **session.status()})
                return True
            from . import scripts_api

            result = dict(scripts_api.list_scripts(refresh=self._query_str(qs, "refresh") == "1"))
            result["shell"] = session.status() if session is not None else None
            self._send_json(200, result)
            return True
        if path == "/api/terminal/read":
            if not self._terminal_allowed():
                self._send_json(200, self._TERMINAL_DENIED)
                return True
            tid = self._query_str(qs, "id")
            session = terminal_api.get_terminal(tid)
            if session is None:
                self._send_json(404, {"ok": False, "code": "gone", "error": "That terminal closed."})
                return True
            try:
                cursor = max(0, int(self._query_str(qs, "cursor", "0") or 0))
            except ValueError:
                cursor = 0
            wait = min(terminal_api.READ_WAIT_MAX, max(0.0, float(self._query_int(qs, "wait", 15000)) / 1000.0))
            self._send_json(200, session.read(cursor, wait))
            return True
        return False

    def _handle_terminal_post(self, path: str, data: dict[str, Any]) -> bool:
        from . import terminal_api

        if not path.startswith("/api/terminal/"):
            return False
        if path == "/api/terminal/tunnel":
            on = data.get("on")
            if not isinstance(on, bool):
                self._send_json(400, {"ok": False, "error": "on must be true or false"})
                return True
            self._send_json(200, self._terminal_tunnel_request(on))
            return True
        if not self._terminal_allowed():
            self._send_json(403, self._TERMINAL_DENIED)
            return True
        if path == "/api/terminal/open":
            cwd = terminal_api.cwd_for_shell(str(data.get("cwd") or ""))
            result = terminal_api.open_terminal(
                cols=int(data.get("cols") or 80),
                rows=int(data.get("rows") or 24),
                cwd=cwd,
            )
            self._send_json(200, result)
            return True
        if path == "/api/terminal/suggest":
            # Words → one shell command, from the side model. Never run here:
            # the page writes it at the prompt and the user presses Enter.
            from .terminal_ai import SuggestError, suggest_command

            shell = terminal_api.get_terminal(str(data.get("id") or ""))
            try:
                found = suggest_command(
                    str(data.get("request") or ""),
                    context=str(data.get("context") or ""),
                    cwd=shell.cwd if shell is not None else os.getcwd(),
                )
            except SuggestError as exc:
                self._send_json(200, {"ok": False, "error": str(exc)})
                return True
            self._send_json(200, {"ok": True, "command": found.command, "risky": found.risky})
            return True
        tid = str(data.get("id") or "")
        if path == "/api/terminal/close":
            self._send_json(200, {"ok": terminal_api.close_terminal(tid)})
            return True
        session = terminal_api.get_terminal(tid)
        if session is None:
            self._send_json(404, {"ok": False, "code": "gone", "error": "That terminal closed."})
            return True
        if path == "/api/terminal/input":
            ok = session.write(str(data.get("data") or ""))
            self._send_json(200, {"ok": ok})
            return True
        if path == "/api/terminal/resize":
            session.resize(int(data.get("cols") or 80), int(data.get("rows") or 24))
            self._send_json(200, {"ok": True})
            return True
        if path == "/api/terminal/rename":
            title = str(data.get("title") or "").strip()[:40]
            if title:
                session.title = title
            self._send_json(200, {"ok": True, "terminal": session.public()})
            return True
        self._send_json(404, {"ok": False, "error": "unknown terminal action"})
        return True

    def _handle_api_get(self, path: str, qs: dict[str, list[str]]) -> None:
        if self._handle_terminal_get(path, qs):
            return
        if path == "/api/sessions":
            self._send_json(200, list_sessions(
                limit=self._query_int(qs, "limit", 50),
                offset=self._query_int(qs, "offset", 0),
                scope=self._query_str(qs, "scope", "all") or "all",
                cwd=self._query_str(qs, "cwd", ""),
                q=self._query_str(qs, "q", ""),
                view=self._query_str(qs, "view", "active") or "active",
                sort=self._query_str(qs, "sort", "recent") or "recent",
                folders=self._query_str(qs, "folders") == "1",
            ))
            return
        if path == "/api/sessions/export":
            from .pickers_api import export_session

            res = export_session(self._query_int(qs, "id", 0))
            self._send_json(200 if res.get("ok") else 404, res)
            return
        if path == "/api/models":
            self._send_json(200, list_models(query=self._query_str(qs, "q"),
                                             for_side=self._query_str(qs, "for") == "side"))
            return
        if path == "/api/agents":
            raw = self._query_str(qs, "include_global", "")
            include = None if raw == "" else raw.lower() in ("1", "true", "yes")
            self._send_json(200, list_agents(include_global=include))
            return
        if path == "/api/skills":
            raw = self._query_str(qs, "include_global", "")
            include = None if raw == "" else raw.lower() in ("1", "true", "yes")
            self._send_json(200, list_skills(include_global=include, query=self._query_str(qs, "q")))
            return
        if path.startswith("/api/skills/") and path != "/api/skills":
            name = urllib.parse.unquote(path[len("/api/skills/"):])
            payload = get_skill(name)
            if payload is None:
                self._send_json(404, {"error": "skill not found"})
                return
            self._send_json(200, payload)
            return
        if path == "/api/mcp":
            self._send_json(200, list_mcp_servers(query=self._query_str(qs, "q")))
            return
        if path == "/api/commands":
            from .commands_api import list_commands as list_custom_commands

            self._send_json(200, list_custom_commands())
            return
        if path == "/api/mcp/auth":
            from .extensions_api import mcp_auth_status

            self._send_json(200, mcp_auth_status(self._query_str(qs, "name")))
            return
        if path == "/api/tunnel":
            self._send_json(200, self._tunnel_request("status"))
            return
        if path == "/api/ports":
            # The git card's Servers list: every listening port (ports_api.py).
            from . import ports_api

            result = dict(ports_api.list_ports(os.getcwd(), refresh=self._query_str(qs, "refresh") == "1"))
            result["can_kill"] = self._terminal_allowed()
            self._send_json(200, result)
            return
        if path == "/api/git":
            # The inspector's git card: branch, ahead/behind, +/−, editors (git_api.py).
            from . import git_api

            self._send_json(200, git_api.status(os.getcwd()))
            return
        if path == "/api/qr":
            # QR for the link the page would copy. The page may pass the link
            # it is showing (``url``); otherwise the server's own remote link.
            from .qr_ascii import qr_svg

            url = self._query_str(qs, "url") or self._snapshot().get("remote_url", "")
            if not url.startswith(("http://", "https://")) or len(url) > 2000:
                self._send_json(404, {"error": "no shareable link"})
                return
            self._send_bytes(200, qr_svg(url).encode("utf-8"), "image/svg+xml")
            return
        if path == "/api/subagents":
            from .state_api import subagents_board

            board = subagents_board(self._query_str(qs, "id"))
            if board is None:
                self._send_json(404, {"error": "no agents board for this tool call"})
            else:
                self._send_json(200, board)
            return
        if path == "/api/tool-output":
            from .state_api import tool_output_text

            found = tool_output_text(self._query_str(qs, "id"))
            if found is None:
                self._send_json(404, {"error": "no full output for this tool call"})
            else:
                self._send_json(200, found)
            return
        if path == "/api/changes":
            from .. import file_changes

            self._send_json(200, file_changes.summaries())
            return
        if path == "/api/changes/file":
            from .. import file_changes

            found = file_changes.detail(self._query_str(qs, "id"))
            if found is None:
                self._send_json(404, {"error": "file has no changes"})
            else:
                self._send_json(200, found)
            return
        if path == "/api/changes/patch":
            from .. import file_changes

            fid = self._query_str(qs, "id") or None
            self._send_json(200, {"patch": file_changes.patch_text(fid)})
            return
        if path == "/api/pin":
            from ..storage import pin as pin_store

            self._send_json(200, pin_store.public())
            return
        if path == "/api/btw":
            # Open /btw side windows (a reloaded page restores its own).
            from .btw_api import public as btw_public

            tab = self._query_int(qs, "tab", 0) or None
            session = self._query_int(qs, "session", 0) or None
            self._send_json(200, btw_public(tab, session))
            return
        if path == "/api/memory":
            # Memory facts + lessons for the Memory dialog (jarvis/web/memory_api.py).
            from .memory_api import public as memory_public

            self._send_json(200, memory_public())
            return
        if path == "/api/settings/all":
            # Every setting for the Settings dialog (jarvis/web/settings_api.py).
            from .settings_api import public as settings_public

            self._send_json(200, settings_public())
            return
        if path == "/api/usage/summary":
            # The usage ledger (every provider and model): totals, by provider /
            # model / day for the last ``days`` days (0 = all), plus this chat.
            from .. import state
            from ..storage import usage_log

            try:
                days = int(self._query_str(qs, "days") or 7)
            except ValueError:
                days = 7
            self._send_json(200, usage_log.summary(max(0, days), session_id=state.current_session_id))
            return
        if path == "/api/usage":
            # OpenRouter key spend; ``refresh=1`` asks OpenRouter now (this thread).
            from ..auth import openrouter_usage

            from ..auth import claude_agent_usage

            which = self._query_str(qs, "provider")
            if self._query_str(qs, "refresh") == "1":
                if which == "claude":  # Claude Code's own /usage numbers (no model request)
                    claude_agent_usage.refresh(wait=True)
                else:
                    openrouter_usage.refresh(wait=True)
            self._send_json(200, {"openrouter": openrouter_usage.public(any_provider=True),
                                  "claude": claude_agent_usage.public(kick=False)})
            return
        if path == "/api/local":
            from .local_api import get_local

            self._send_json(200, get_local(force_scan=self._query_str(qs, "scan") == "1"))
            return
        if path == "/api/providers":
            from .providers_api import list_providers

            self._send_json(200, list_providers())
            return
        if path == "/api/providers/oauth":
            from .providers_api import oauth_status

            self._send_json(200, oauth_status(self._query_str(qs, "flow")))
            return
        self.send_response(404)
        self.end_headers()

    def _handle_providers_post(self, path: str, data: dict[str, Any]) -> None:
        """Keys, sign-in and switching (``providers_api``). Network calls run
        here; session changes hop to the TUI main thread via the bridge."""
        from . import providers_api as pv

        run = pv.bridge_runner(self.bridge)
        card_id = str(data.get("id") or "").strip()
        flow_id = str(data.get("flow") or "").strip()
        if path == "/api/providers/key":
            result = pv.save_key(card_id, str(data.get("key") or ""), use=bool(data.get("use", True)), run_action=run)
        elif path == "/api/providers/key/remove":
            result = run("provider_key_remove", {"id": card_id})
        elif path == "/api/providers/use":
            result = run("provider_use", {"id": card_id})
        elif path == "/api/providers/signout":
            result = run("provider_sign_out", {"id": card_id})
        elif path == "/api/providers/cli/check":
            result = pv.check_cli(run_action=run)
        elif path == "/api/providers/oauth/start":
            result = pv.start_oauth(card_id, run_action=run)
        elif path == "/api/providers/oauth/finish":
            result = pv.finish_oauth(flow_id, str(data.get("code") or ""), run_action=run)
        elif path == "/api/providers/oauth/cancel":
            result = pv.cancel_oauth(flow_id)
        else:
            self.send_response(404)
            self.end_headers()
            return
        body = dict(result) if isinstance(result, dict) else {"ok": False, "error": "invalid response"}
        try:
            body["providers"] = pv.list_providers()
            fields = state_fields(busy=self._busy())
            body["state"] = fields
        except Exception:
            fields = None
        if body.get("ok") and fields is not None and path not in (
            "/api/providers/oauth/start", "/api/providers/oauth/cancel",
        ):
            # Other open tabs see the new model / provider now, not on the
            # next watcher tick (the provider list event comes from ``run``).
            self.bridge.emit("state", fields)
        self._send_json(200, body)

    def _handle_extensions_post(self, path: str, data: dict[str, Any]) -> None:
        """Add / sign in to / remove skills and MCP servers (``extensions_api``)."""
        from . import extensions_api as ext

        dry_run = path in ("/api/mcp/parse", "/api/skills/inspect")  # reads only: no fresh list, no event
        try:
            if path.startswith("/api/skills/"):
                result = ext.run_skills(path, data)
                fresh = {} if dry_run else {"skills": ext.skills_state()}
                changed = "skills"
            else:
                result = ext.run_mcp(path, data)
                fresh = {} if dry_run else {"mcp": ext.mcp_state()}
                changed = "mcp"
        except Exception as exc:  # never leave the page hanging on a 500
            self._send_json(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            return
        body = dict(result) if isinstance(result, dict) else {"ok": False, "error": "invalid response"}
        body.update(fresh)
        body.update(ext.scope_flags())
        if not dry_run:
            # Other open pages reload their lists now.
            self.bridge.emit(changed, {"event": path.rsplit("/", 1)[-1], "name": str(data.get("name") or "")})
        self._send_json(200, body)

    def _handle_commands_post(self, path: str, data: dict[str, Any]) -> None:
        """Create / edit / delete / copy custom slash commands (``commands_api``)."""
        from . import commands_api

        try:
            result = commands_api.run(path, data)
        except Exception as exc:  # never leave the page hanging on a 500
            self._send_json(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            return
        body = dict(result) if isinstance(result, dict) else {"ok": False, "error": "invalid response"}
        body["list"] = commands_api.list_commands()
        if body.get("ok"):
            # Other open pages reload their slash menu and dialog now.
            self.bridge.emit("commands", {"event": path.rsplit("/", 1)[-1], "name": str(body.get("name") or "")})
        self._send_json(200, body)

    def _handle_prompt(self, data: dict[str, Any]) -> None:
        """``POST /api/prompt`` ``{text, attachments?: [upload ids]}``."""
        from .. import media

        text = str(data.get("text") or "").strip()
        wanted = data.get("attachments") or []
        if not text and not wanted:
            self._send_json(400, {"error": "empty prompt"})
            return
        # "/btw …" is a side question: answered in its own window, never queued
        # behind (or merged into) the turn that's running. The page normally
        # handles it itself; this keeps other clients of the API honest too.
        from .. import btw

        side = btw.parse(text) if not wanted else None
        if side is not None:
            from .btw_api import run as btw_run

            res = btw_run({"op": "ask", "text": side}, self.bridge) if side else {"ok": True}
            self._send_json(200 if res.get("ok") else 400, {**res, "btw": True})
            return
        files: list[dict[str, Any]] = []
        if wanted:
            if text.startswith(("/", "!")):
                self._send_json(400, {"ok": False, "code": "command_with_files",
                                      "error": "Commands can’t carry attachments. Remove the files, or write a message."})
                return
            try:
                files = media.resolve(wanted)
            except media.UploadError as exc:
                self._send_json(exc.status, {"ok": False, "code": exc.code, "error": str(exc)})
                return
        ok = self.bridge.submit_prompt(text, [m["id"] for m in files])
        if ok and files:
            media.mark_sent(files)
        self._send_json(200 if ok else 503, {"ok": ok})

    def _handle_api_post(self, path: str, data: dict[str, Any]) -> None:
        if self._handle_terminal_post(path, data):
            return
        if path.startswith("/api/providers/"):
            self._handle_providers_post(path, data)
            return

        from .extensions_api import handles as _ext_handles

        if _ext_handles(path):
            self._handle_extensions_post(path, data)
            return

        from .commands_api import handles as _commands_handles

        if _commands_handles(path):
            self._handle_commands_post(path, data)
            return

        if path == "/api/action":
            action = str(data.get("action") or "").strip()
            if not action:
                self._send_json(400, {"ok": False, "error": "missing action"})
                return
            payload = data.get("data")
            if not isinstance(payload, dict):
                payload = {k: v for k, v in data.items() if k != "action"}
            result = self.bridge.request_action(action, payload)
            if not isinstance(result, dict):
                result = {"ok": False, "error": "invalid action response"}
            body = dict(result)
            try:
                body["state"] = self._snapshot()
            except Exception as exc:
                body["state"] = {}
                if body.get("ok"):
                    body["snapshot_error"] = str(exc)
            if body.get("ok") and body.get("state"):
                self.bridge.emit("snapshot", body["state"])
            return self._send_json(200, body)

        if path == "/api/prompt":
            self._handle_prompt(data)
            return

        if path == "/api/local":
            # Local models: probing / adding run here, switching on the TUI thread.
            from .local_api import post_local

            self._send_json(200, post_local(data, self.bridge))
            return

        if path == "/api/pin":
            # Pinned context: runs on the terminal's thread; every page refreshes.
            result = self.bridge.request_action("pin", data)
            if not isinstance(result, dict):
                result = {"ok": False, "error": "invalid response"}
            if result.get("pin") is not None:
                self.bridge.emit("pin", result["pin"])
            self._send_json(200, result)
            return

        if path == "/api/memory":
            # Memory / lessons: the stores lock their own files, so this runs
            # here; every page refreshes.
            from .memory_api import apply as memory_apply

            result = memory_apply(data)
            if result.get("data") is not None:
                self.bridge.emit("memory", result["data"])
            self._send_json(200, result)
            return

        if path == "/api/settings/all":
            # One setting {op: set|reset, key, value}: runs on the terminal's
            # thread (it repaints what it shows); every page refreshes.
            result = self.bridge.request_action("settings_set", data)
            if not isinstance(result, dict):
                result = {"ok": False, "error": "invalid response"}
            if result.get("settings") is not None:
                self.bridge.emit("settings_all", result["settings"])
            self._send_json(200, result)
            return

        if path == "/api/tabs":
            # Chat tabs {op: new|switch|close, id}: run on the terminal's thread,
            # which sends pages the shown tab's snapshot itself.
            result = self.bridge.request_action("tabs", data)
            if not isinstance(result, dict):
                result = {"ok": False, "error": "invalid response"}
            self._send_json(200, result)
            return

        if path == "/api/queue":
            # Edit / remove / "send now" a queued message (``prompt_queue.apply_op``).
            result = self.bridge.request_action("queue", data)
            if not isinstance(result, dict):
                result = {"ok": False, "error": "invalid response"}
            from .. import prompt_queue

            body = {**result, "items": prompt_queue.labels(), "entries": prompt_queue.public()}
            self.bridge.emit("queue", {"items": body["items"], "entries": body["entries"]})
            self._send_json(200, body)
            return

        if path == "/api/upload/remove":
            from .. import media

            self._send_json(200, {"ok": media.remove(str(data.get("id") or ""))})
            return

        if path == "/api/subagents/stop":
            # One parallel agent (``agent`` = its index) or the whole team.
            from .. import subagents

            agent = data.get("agent")
            try:
                index = None if agent is None or agent == "" else int(agent)
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": "agent must be a number"})
                return
            ok = subagents.stop(str(data.get("id") or ""), index)
            self._send_json(200, {"ok": ok})
            return

        if path == "/api/cancel":
            ok = self.bridge.cancel_turn()
            self._send_json(200, {"ok": ok})
            return

        if path == "/api/btw":
            # /btw side question: its own worker thread and model request; the
            # running turn, its queue and the transcript are never touched.
            from .btw_api import run as btw_run

            self._send_json(200, btw_run(data, self.bridge))
            return

        if path == "/api/enhance":
            # Side request on this handler thread — nothing joins the chat.
            from ..prompt_enhance import EnhanceError, enhance_prompt

            try:
                result = enhance_prompt(str(data.get("text") or ""))
            except EnhanceError as exc:
                self._send_json(200, {"ok": False, "error": str(exc)})
                return
            self._send_json(200, {"ok": True, "text": result.text, "changed": result.changed})
            return

        if path == "/api/respond":
            prompt_id = str(data.get("id") or "").strip()
            if not prompt_id:
                self._send_json(400, {"error": "missing id"})
                return
            result = data.get("result")
            if isinstance(result, dict) and "answers" in result:
                payload = json.dumps(_normalize_answers(result), ensure_ascii=False)
            elif result is None:
                payload = "n"
            else:
                payload = str(result)
            ok = self.bridge.resolve_prompt(prompt_id, payload)
            self._send_json(200 if ok else 404, {"ok": ok})
            return

        if path == "/api/settings":
            updated = self.bridge.request_settings(data)
            # A setting the current model can't take: say why (the page toasts
            # it and shows the real state from the snapshot below).
            error = updated.pop("error", "") if isinstance(updated, dict) else ""
            if updated:
                self.bridge.emit("settings", updated)
            body = {"ok": True, "settings": self._snapshot()}
            if error:
                body["error"] = str(error)
            self._send_json(200, body)
            return

        self.send_response(404)
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path, qs = self._parse_query()
        path, foreign = self._resolve_project(path)

        if path.startswith("/static/"):
            self._serve_static(path)
            return

        if path == "/manifest.webmanifest":
            self._serve_manifest(qs)
            return

        if path == "/sw.js":
            self._serve_service_worker()
            return

        if path == "/":
            if foreign and registry.get(foreign) is None:
                # That project closed since the link was made: back to this one.
                query = urllib.parse.urlparse(self.path).query
                self.send_response(302)
                self.send_header("Location", f"/?{query}" if query else "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if not self._authorized():
                if self._may_hand_out_token():
                    # Same network: redirect so the local QR can omit the token.
                    self.send_response(302)
                    self.send_header("Location", f"{self._base}/?token={self.bridge.token}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                # Through a tunnel / from outside: the page shows "open the
                # link from your terminal" — it never learns the token.
            self._serve_index()
            return

        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"})
            return

        if path == "/api/appearance":
            # One look for every project / address: read here, never forwarded.
            from . import appearance_api

            self._send_json(200, {"ok": True, "appearance": appearance_api.load()})
            return

        if path == "/api/push/config":
            # Device-level (one key and device list per computer): never forwarded.
            from . import push

            body: dict[str, Any] = {"ok": True, "available": push.available(), "public_key": ""}
            if body["available"]:
                try:
                    body["public_key"] = push.public_key()
                    endpoint = self._query_str(qs, "endpoint")
                    body["subscribed"] = bool(endpoint) and push.has_subscription(endpoint)
                    if body["subscribed"]:
                        push.mark_seen(endpoint)  # this device has Jarvis open again
                    body["active_minutes"] = round(push.active_seconds() / 60)
                except push.PushError as exc:
                    body.update(available=False, error=str(exc))
            self._send_json(200, body)
            return

        if foreign:
            self._forward_to_project(foreign)
            return

        if path == "/api/projects/launch":
            from . import launcher

            found = launcher.launch_status(self._query_str(qs, "id"))
            if found is None:
                self._send_json(404, {"ok": False, "error": "That launch is no longer known."})
            else:
                self._send_json(200, {"ok": True, "launch": found})
            return

        if path == "/api/projects/saved":
            from . import launcher

            self._send_json(200, {"ok": True, "saved": launcher.saved_workspace()})
            return

        if path == "/api/fs/dirs":
            from . import fs_api

            try:
                self._send_json(200, fs_api.list_dirs(
                    self._query_str(qs, "path"), show_hidden=self._query_str(qs, "hidden") == "1",
                ))
            except fs_api.FsError as exc:
                self._send_json(200, {"ok": False, "code": exc.code, "error": str(exc)})
            return

        if path == "/api/fs/start":
            from . import fs_api

            self._send_json(200, {"ok": True, "home": str(fs_api.home()), "recent": fs_api.recent_dirs(),
                                  "shortcuts": fs_api.shortcuts()})
            return

        if path in ("/api/workspace", "/api/workspace/terminals", "/api/workspace/scan"):
            from . import workspace_api

            if path == "/api/workspace":
                self._send_json(200, workspace_api.payload(self.instance_id))
            elif path == "/api/workspace/scan":
                self._send_json(200, workspace_api.scan(self._query_str(qs, "path")))
            else:
                fwd = None if self._may_hand_out_token() else str((self.client_address or ("",))[0] or "unknown")
                self._send_json(200, workspace_api.terminals_payload(self.instance_id, forwarded_for=fwd))
            return

        if path == "/api/projects":
            self._send_json(200, hub.projects_payload(
                self.instance_id,
                direct_host=self._request_hostname() if self._may_hand_out_token() else None,
                link=str(getattr(self.app, "_web_public_link", "") or getattr(self.app, "_web_primary_url", "") or ""),
            ))
            return

        if path == "/api/events":
            self._stream_events()
            return

        if path == "/api/poll":
            self._poll_events(qs)
            return

        if path == "/api/state":
            self._send_json(200, self._snapshot())
            return

        if path.startswith("/api/media/"):
            self._serve_media(path[len("/api/media/"):], qs)
            return

        if path.startswith("/api/"):
            self._handle_api_get(path, qs)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        path, _qs = self._parse_query()
        path, foreign = self._resolve_project(path)

        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"}, close=path == "/api/upload")
            return

        if path == "/api/appearance":
            # One look for every project / address: stored here, never forwarded.
            from . import appearance_api

            saved = appearance_api.save(self._read_json().get("appearance"))
            if saved is None:
                self._send_json(400, {"ok": False, "error": "appearance must be an object"})
                return
            self.bridge.emit("appearance", saved)
            self._send_json(200, {"ok": True, "appearance": saved})
            return

        if path in ("/api/push/subscribe", "/api/push/unsubscribe", "/api/push/test"):
            self._push_request(path, self._read_json())
            return

        if foreign:  # the body is streamed to that project, not read here
            self._forward_to_project(foreign, close=True)
            return

        if path == "/api/upload":  # raw file body, not JSON
            self._handle_upload()
            return

        data = self._read_json()

        if path == "/api/push/presence":
            # From the project the page shows: while it's on screen, this Jarvis stays quiet.
            from . import push

            push.note_presence(str(data.get("client") or ""), bool(data.get("visible")))
            if data.get("endpoint"):  # open (shown or not) = connected: keep its alerts on
                push.mark_seen(str(data.get("endpoint")))
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/workspace/"):
            # The saved project list: any project's page may edit it (it is one file for all of them).
            from . import workspace_api

            self._send_json(200, workspace_api.post(
                path.rsplit("/", 1)[1], data, direct=self._may_hand_out_token(), self_id=self.instance_id,
            ))
            return

        if path in ("/api/projects/open", "/api/projects/stop", "/api/projects/stop_all",
                    "/api/projects/restore", "/api/projects/forget_saved"):
            # Start / stop another Jarvis — this server's job, whichever project is shown.
            from . import launcher

            if path.endswith("/open"):
                result = launcher.open_project(str(data.get("path") or ""), reuse=bool(data.get("reuse", True)))
            elif path.endswith("/stop_all"):
                result = launcher.stop_all(self.instance_id or "")
            elif path.endswith("/restore"):
                result = launcher.restore_workspace()
            elif path.endswith("/forget_saved"):
                launcher.forget_workspace()
                result = {"ok": True}
            else:
                result = launcher.stop_project(str(data.get("id") or ""))
                if result.get("retired"):
                    # Kept up only to serve the page: its own reply stops like a real stop would.
                    self.bridge.cancel_turn()
            self._send_json(200, result)
            return

        if path == "/api/ports":
            # Stop the process on a port. Killing processes is outside the
            # approval flow, so it follows the terminal's rule: direct visits
            # only unless "Terminal on the link" is on.
            from . import ports_api

            op = str(data.get("op") or "")
            if op == "kill" and not self._terminal_allowed():
                self._send_json(403, {
                    "ok": False, "code": "local_only",
                    "error": "Stopping servers works only on this computer or your own network.",
                })
                return
            self._send_json(200, ports_api.post(op, data, root=os.getcwd()))
            return

        if path == "/api/git":
            # Switch branch, stash, commit, push, PR, open in an editor, write a message.
            from . import git_api

            op = str(data.get("op") or "")
            result = git_api.post(op, data, busy=self._busy())
            if result.get("ok") and op in git_api.MUTATING:
                try:
                    self.bridge.emit("git", git_api.status(os.getcwd()))
                except Exception:
                    pass
            self._send_json(200, result)
            return

        if path == "/api/files":
            # The inspector's file browser: list, search, read, edit (files_api.py).
            from . import files_api, git_api

            op = str(data.get("op") or "")
            result = files_api.post(op, data)
            if result.get("ok") and op in files_api.MUTATING:
                try:
                    self.bridge.emit("git", git_api.status(os.getcwd()))
                except Exception:
                    pass
            self._send_json(200, result)
            return

        if path == "/api/tunnel":
            op = str(data.get("op") or "status")
            if op not in ("status", "start", "stop"):
                self._send_json(400, {"ok": False, "error": "op must be start, stop or status"})
                return
            self._send_json(200, self._tunnel_request(op))
            return

        if path == "/api/cwd":
            # "Move this chat here": not while a turn runs (its tools work in the old folder).
            if self._busy():
                self._send_json(200, {"ok": False, "code": "busy",
                                      "error": "Jarvis is working. Wait for it to finish, or stop it first."})
                return
            result = self.bridge.request_action("cwd_change", {"path": str(data.get("path") or "")})
            if not isinstance(result, dict):
                result = {"ok": False, "error": "invalid response"}
            if result.get("ok") and not result.get("unchanged"):
                try:
                    self.bridge.emit("state", state_fields(busy=self._busy()))
                except Exception:
                    pass
            self._send_json(200, result)
            return

        if path.startswith("/api/"):
            self._handle_api_post(path, data)
            return

        self.send_response(404)
        self.end_headers()
