#!/usr/bin/env python3
"""Zero-dependency HTTP + SSE + same-origin /artifacts/ server for agent-ops.

Strictly binds to 127.0.0.1 (default port 18900, configurable via --port or AGENT_OPS_PORT).
Routes:
- GET / or GET /index.html -> <AGENT_OPS_ROOT>/static/index.html
- GET /api/snapshot?project=all|<project-id> -> latest JSON snapshot (Cache-Control: no-store)
- GET /api/events -> SSE stream (event: snapshot), pushes immediately on connect and every 2s
- GET /artifacts/<project_id>/<relpath> -> same-origin hosting of project HTML/Markdown/assets
  with strict Path.resolve().is_relative_to(allowed_root.resolve()) traversal guard (403 Forbidden).
"""
from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.parse

import collect
import operations
import config

STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_HTML_PATH = STATIC_DIR / "index.html"


def _pick(row: dict, fields: str) -> dict:
    return {k: row[k] for k in fields.split() if k in row}


def _board_view(snapshot: dict, view: str) -> dict:
    if view == "full":
        return snapshot
    data = _pick(snapshot, "schema_version seq observed_at stale collect_error active_project")
    if view == "details":
        data["projects"] = {pid: _pick(p, "id name worktrees artifacts") for pid, p in snapshot["projects"].items()}
        return data

    task_fields = "task_id project_id title tier status repo assigned_seat epoch pr_number updated_at"
    session_fields = "host model session_id project_id seat_id ctx_pct compact_pct rotation_pct needs_rotation rolling_tok_per_sec tok_per_sec updated_at stale"
    active = [_pick(s, session_fields) for s in snapshot["sessions"] if not s["stale"]]
    data.update(_pick(snapshot, "model_pools role_routing leases file_locks runs"))
    data["sessions"] = active
    data["telemetry"] = {**snapshot["telemetry"], "sessions": active}
    data["db_tasks"] = [_pick(t, task_fields) for t in snapshot["db_tasks"]]
    data["events"] = []
    for event in snapshot["events"]:
        row = _pick(event, "id type task_id seat_id project_id ts iso_time")
        payload = event.get("payload")
        if isinstance(payload, dict):
            row["payload"] = _pick(payload, "pr pr_number pr_ref status")
            for name in ("summary", "message", "reason", "blocker"):
                if isinstance(payload.get(name), str):
                    row["payload"][name] = payload[name][:180]
                    break
        data["events"].append(row)
    data["projects"] = {}
    for pid, project in snapshot["projects"].items():
        row = _pick(project, "id name stale collect_error leases file_locks runs live_board")
        row["db_tasks"] = [_pick(t, task_fields) for t in project["db_tasks"]]
        row["worktree_count"] = len(project["worktrees"])
        row["artifact_count"] = len(project["artifacts"])
        data["projects"][pid] = row
    return data


def _valid_project_filter(value: str) -> str:
    if value == "all":
        return value
    return value if any(p.get("id") == value for p in config.list_projects()) else "all"


class AgentOpsHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with clean shutdown flag for SSE streams and customizable state."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        RequestHandlerClass: Callable[..., BaseHTTPRequestHandler],
        state_root: Optional[Path] = None,
        sse_interval: float = 2.0,
    ) -> None:
        super().__init__(server_address, RequestHandlerClass)
        self.state_root = state_root
        self.sse_interval = sse_interval
        self.stop_event = threading.Event()
        self._cache_lock = threading.Lock()
        self._bots = operations.BotCache(native=True) if state_root is None else None
        self._snapshots: Dict[str, Tuple[float, dict]] = {}
        self._project_snapshots: Dict[str, Tuple[float, dict]] = {}

    def _read_project(self, cfg: dict, **kwargs: Any) -> dict:
        cached_at, snapshot = self._project_snapshots.get(cfg["id"], (0.0, {}))
        if not snapshot or time.monotonic() - cached_at >= 30:
            snapshot = collect.collect_for_project(cfg, **kwargs)
            if cfg.get("sot_dir"):
                snapshot["quality"] = operations.quality(cfg["sot_dir"])
            self._project_snapshots[cfg["id"]] = (time.monotonic(), snapshot)
        return snapshot

    def get_snapshot(self, project_filter: str = "all", max_age: float = 0.0) -> Dict[str, Any]:
        with self._cache_lock:
            cached_at, snapshot = self._snapshots.get(project_filter, (0.0, {}))
            if not snapshot or time.monotonic() - cached_at >= max_age:
                snapshot = collect.collect_snapshot(
                    project_filter=project_filter,
                    state_root=self.state_root,
                    project_reader=self._read_project,
                    persist=project_filter == "all",
                )
                if self._bots is not None:
                    bots_snap = self._bots.read()
                    for proj_snap in snapshot["projects"].values():
                        lb = proj_snap.get("live_board")
                        if isinstance(lb, dict) and isinstance(lb.get("operations"), dict):
                            lb["operations"]["bots"] = bots_snap
                    collect.apply_native_limits(snapshot["model_pools"], self._bots.limits)
                self._snapshots[project_filter] = (time.monotonic(), snapshot)
            return snapshot

    def server_close(self) -> None:
        self.stop_event.set()
        super().server_close()


ALLOWED_ARTIFACT_EXTENSIONS = frozenset(
    {".html", ".htm", ".md", ".markdown", ".txt", ".json", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".css"}
)
FORBIDDEN_SUFFIXES = frozenset({".env", ".db", ".sqlite", ".sqlite3", ".key", ".pem", ".p12", ".pfx", ".sh", ".py"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]", "::1"})


def _resolve_artifact_path(project_id: str, raw_relpath: str) -> Tuple[int, Optional[Path], str]:
    """Validate and resolve /artifacts/<project_id>/<relpath>.

    Strictly restricts access to declared artifact directories (`sot_dir`, `design_dir`)—NEVER the entire
    project `root`—and rejects dotfiles (.env, .git, etc.) and executable/secret extensions.
    """
    if not project_id or project_id in (".", "..") or "/" in project_id or "\\" in project_id:
        return int(HTTPStatus.FORBIDDEN), None, "403 Forbidden: invalid project_id"

    unquoted = urllib.parse.unquote(raw_relpath)
    if "\x00" in unquoted:
        return int(HTTPStatus.FORBIDDEN), None, "403 Forbidden: null byte in path"

    try:
        pcfg = config.load_project_config(project_id)
    except FileNotFoundError:
        return int(HTTPStatus.NOT_FOUND), None, f"404 Not Found: unknown project {project_id}"
    except Exception as exc:
        return int(HTTPStatus.INTERNAL_SERVER_ERROR), None, f"500 Internal Error: {exc}"

    allowed_roots: List[Path] = []
    for key in ("sot_dir", "design_dir"):
        val = pcfg.get(key)
        if val:
            allowed_roots.append(Path(val).resolve())

    if not allowed_roots:
        return int(HTTPStatus.NOT_FOUND), None, "404 Not Found: no configured artifact roots"

    rel_clean = unquoted.lstrip("/")
    if not rel_clean:
        return int(HTTPStatus.FORBIDDEN), None, "403 Forbidden: empty artifact path"

    rel_parts = Path(rel_clean).parts
    if any(part in ("..", ".", "rules-snapshots") or part.startswith(".") for part in rel_parts):
        return (
            int(HTTPStatus.FORBIDDEN),
            None,
            "403 Forbidden: parent traversal '..' and dotfiles are not allowed",
        )

    # Reject paths inside nested product worktrees (any configured repo prefix or `wt-*` or subdir containing `.git`)
    repo_prefixes = tuple(
        str(r.get("id") or "").strip()
        for r in (pcfg.get("repos") or [])
        if isinstance(r, dict) and str(r.get("id") or "").strip()
    ) + ("wt-",)
    if any(part.startswith(repo_prefixes) for part in rel_parts):
        return (
            int(HTTPStatus.FORBIDDEN),
            None,
            "403 Forbidden: product worktree contents are not served via /artifacts/",
        )

    suffix = Path(rel_clean).suffix.lower()
    if not suffix or suffix in FORBIDDEN_SUFFIXES or suffix not in ALLOWED_ARTIFACT_EXTENSIONS:
        return (
            int(HTTPStatus.FORBIDDEN),
            None,
            f"403 Forbidden: file extension '{suffix or '<none>'}' is not an allowed artifact type",
        )

    for base in allowed_roots:
        base_resolved = base.resolve()
        # Support both direct relpath under base (e.g. task-1/task.md) and prefixed with base.name (e.g. tasks/task-1/task.md)
        sub_rel = Path(*rel_parts[1:]) if (len(rel_parts) > 1 and rel_parts[0] == base_resolved.name) else Path(rel_clean)
        cand = (base_resolved / sub_rel).resolve()
        if not cand.is_relative_to(base_resolved):
            return (
                int(HTTPStatus.FORBIDDEN),
                None,
                "403 Forbidden: resolved path escapes allowed artifact directory",
            )
        rel_resolved_parts = cand.relative_to(base_resolved).parts
        if (
            any(part.startswith((".", *repo_prefixes)) or part == "rules-snapshots" for part in rel_resolved_parts)
            or cand.suffix.lower() != suffix
        ):
            return int(HTTPStatus.FORBIDDEN), None, "403 Forbidden: private artifact"
        # Also block anything nested inside a directory containing `.git` (linked worktree or repo)
        cur = cand.parent
        while cur != base_resolved and cur.is_relative_to(base_resolved):
            if (cur / ".git").exists():
                return int(HTTPStatus.FORBIDDEN), None, "403 Forbidden: product worktree contents are not served via /artifacts/"
            cur = cur.parent
        if cand.is_file():
            return int(HTTPStatus.OK), cand, "OK"

    return int(HTTPStatus.NOT_FOUND), None, f"404 Not Found: {rel_clean}"


def _guess_content_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in (".html", ".htm"):
        return "text/html; charset=utf-8"
    if ext in (".md", ".markdown", ".txt", ".log"):
        return "text/plain; charset=utf-8"
    if ext == ".json":
        return "application/json; charset=utf-8"
    if ext == ".css":
        return "text/css; charset=utf-8"
    if ext == ".js":
        return "application/javascript; charset=utf-8"
    if ext == ".svg":
        return "image/svg+xml"
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


class AgentOpsRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle(self) -> None:
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, fmt: str, *args: Any) -> None:
        if os.environ.get("AGENT_OPS_QUIET") == "1":
            return
        super().log_message(fmt, *args)

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if getattr(self, "command", "GET") != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self) -> None:
        self.do_GET()

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(
            status,
            raw,
            "application/json; charset=utf-8",
            extra_headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    def _valid_host(self) -> bool:
        raw_host = (self.headers.get("Host") or "").strip().lower()
        if not raw_host:
            return True
        if raw_host.startswith("["):
            host_only = raw_host.split("]", 1)[0] + "]"
        else:
            host_only = raw_host.split(":", 1)[0]
        return host_only in LOOPBACK_HOSTS

    def do_GET(self) -> None:
        if not self._valid_host():
            self._send_json(
                int(HTTPStatus.FORBIDDEN),
                {"error": "403 Forbidden: non-loopback Host header rejected"},
            )
            return
        parsed = urllib.parse.urlsplit(self.path)
        raw_path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if raw_path in ("/", "/index.html"):
            self._handle_index()
            return

        if raw_path == "/api/snapshot":
            project_filter = _valid_project_filter((query.get("project") or ["all"])[0])
            view = (query.get("view") or ["board"])[0]
            srv: AgentOpsHTTPServer = self.server  # type: ignore[assignment]
            snap = srv.get_snapshot(project_filter=project_filter, max_age=1.0)
            self._send_json(int(HTTPStatus.OK), _board_view(snap, view))
            return

        if raw_path == "/api/events":
            project_filter = _valid_project_filter((query.get("project") or ["all"])[0])
            once = (query.get("once") or ["0"])[0] == "1"
            view = (query.get("view") or ["board"])[0]
            self._handle_sse(project_filter=project_filter, once=once, view=view)
            return

        if raw_path.startswith("/artifacts/"):
            self._handle_artifact(raw_path)
            return

        self._send_json(
            int(HTTPStatus.NOT_FOUND),
            {"error": "Not Found", "path": raw_path},
        )

    def _handle_index(self) -> None:
        if not INDEX_HTML_PATH.is_file():
            self._send_bytes(
                int(HTTPStatus.NOT_FOUND),
                b"index.html not found",
                "text/plain; charset=utf-8",
            )
            return
        body = INDEX_HTML_PATH.read_bytes()
        self._send_bytes(
            int(HTTPStatus.OK),
            body,
            "text/html; charset=utf-8",
            extra_headers={"Cache-Control": "no-cache"},
        )

    def _handle_artifact(self, raw_path: str) -> None:
        rest = raw_path[len("/artifacts/") :]
        if not rest or rest.startswith("/"):
            self._send_json(
                int(HTTPStatus.FORBIDDEN),
                {"error": "403 Forbidden: malformed artifact path"},
            )
            return
        project_id, sep, relpath = rest.partition("/")
        if not sep or not relpath:
            self._send_json(
                int(HTTPStatus.FORBIDDEN),
                {"error": "403 Forbidden: missing artifact relative path"},
            )
            return

        status, resolved_path, msg = _resolve_artifact_path(project_id, relpath)
        if status != int(HTTPStatus.OK) or resolved_path is None:
            self._send_json(status, {"error": msg, "project": project_id})
            return

        try:
            data = resolved_path.read_bytes()
        except Exception as exc:
            self._send_json(
                int(HTTPStatus.INTERNAL_SERVER_ERROR),
                {"error": f"Failed reading artifact: {exc}"},
            )
            return

        ctype = _guess_content_type(resolved_path)
        # Sandbox artifact HTML in an opaque origin (no allow-same-origin) so artifact scripts cannot read /api/snapshot
        self._send_bytes(
            int(HTTPStatus.OK),
            data,
            ctype,
            extra_headers={
                "Cache-Control": "no-cache",
                "Content-Security-Policy": (
                    "sandbox allow-scripts allow-forms; "
                    "default-src 'none'; img-src 'self' data: blob:; "
                    "style-src 'self' 'unsafe-inline'; font-src 'self' data:; script-src 'unsafe-inline'"
                ),
            },
        )

    def _handle_sse(self, project_filter: str = "all", once: bool = False, view: str = "board") -> None:
        srv: AgentOpsHTTPServer = self.server  # type: ignore[assignment]
        self.close_connection = True
        self.send_response(int(HTTPStatus.OK))
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close" if once else "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        previous = None

        def _push_frame() -> None:
            nonlocal previous
            snap = _board_view(srv.get_snapshot(project_filter=project_filter, max_age=1.5), view)
            comparable = {k: v for k, v in snap.items() if k not in {"seq", "observed_at"}}
            if comparable == previous:
                event, data = "heartbeat", {"observed_at": snap["observed_at"]}
            else:
                event, data = "snapshot", snap
                previous = comparable
            payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            frame = f"event: {event}\ndata: {payload}\n\n".encode("utf-8")
            self.wfile.write(frame)
            self.wfile.flush()

        try:
            _push_frame()
            if once:
                return
            while not srv.stop_event.is_set():
                if srv.stop_event.wait(timeout=srv.sse_interval):
                    break
                _push_frame()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


def create_server(
    host: str = config.BOARD_HOST,
    port: int = config.BOARD_PORT,
    state_root: Optional[Path] = None,
    sse_interval: float = 2.0,
) -> AgentOpsHTTPServer:
    """Create a ThreadingHTTPServer strictly bound to 127.0.0.1."""
    if host != "127.0.0.1":
        raise ValueError("Security policy: agent-ops board server must bind strictly to 127.0.0.1")
    return AgentOpsHTTPServer(
        (host, port),
        AgentOpsRequestHandler,
        state_root=state_root,
        sse_interval=sse_interval,
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run agent-ops local HTTP + SSE control board server on 127.0.0.1."
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("AGENT_OPS_PORT", str(config.BOARD_PORT))),
        help="Port to bind on 127.0.0.1 (default: 18900 or AGENT_OPS_PORT)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="SSE push interval in seconds (default: 2.0)",
    )
    args = parser.parse_args(argv)

    server = create_server(host="127.0.0.1", port=args.port, sse_interval=args.interval)
    actual_host, actual_port = server.server_address[:2]
    print(
        f"🚀 AgentOps Live Board listening on http://{actual_host}:{actual_port} (SSE /api/events)",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
