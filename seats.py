"""Seat drivers for the four carrier modes: ``agy`` / ``orca`` / ``tmux`` / ``headless``.

Seat drivers, terminal screen classifier, Orca sidebar spawner, and auto-rotation engine.

- ``classify_screen(text)`` -> one of the four states in :data:`SCREEN_STATES`.
- ``list_seats`` / ``probe_seat`` / ``send_to_seat`` (never blind-sends: unless the screen classifies as
  ``READY_FOR_INPUT`` nothing is typed into the terminal).
- ``select_model_for_task`` -> multi-pool routing from ``config.select_worker_model``.

Seat addressing: a registered seat id / title (``<state>/<project>/seats.json`` or the project config's optional
``seats_list`` file in ``seats.list`` format), or a direct ``<mode>:<handle>`` such as ``tmux:%3``,
``orca:term_abc``, ``headless:12345`` (pid), ``agy:w1-core``.
AGY swarm members are driven through the swarm board, not keystrokes: probing reports ``AGY_MANAGED`` and
sending is refused.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

try:
    from . import config  # type: ignore
except ImportError:  # pragma: no cover
    import config  # type: ignore

WAITING_APPROVAL = "WAITING_APPROVAL"
ERROR_OR_EXITED = "ERROR_OR_EXITED"
BUSY_RUNNING = "BUSY_RUNNING"
READY_FOR_INPUT = "READY_FOR_INPUT"
SCREEN_STATES = (WAITING_APPROVAL, ERROR_OR_EXITED, BUSY_RUNNING, READY_FOR_INPUT)
AGY_MANAGED = "AGY_MANAGED"
UNREACHABLE = "UNREACHABLE"
MODES = ("agy", "orca", "tmux", "headless")

# How many trailing non-empty lines each signal family looks at (old scrollback must not dominate).
_WIN_APPROVAL, _WIN_ERROR, _WIN_BUSY, _WIN_PROMPT = 20, 12, 10, 10

_EXITED = re.compile(r"\[process exited", re.I)
_APPROVAL = [
    re.compile(r"\bAllow\b"),
    re.compile(r"\bApprove\b"),
    re.compile(r"Do you want to proceed", re.I),
    re.compile(r"\[\s*y\s*/\s*n\s*\]", re.I),
    re.compile(r"\bpermission\b(?!\s+denied)", re.I),
]
_ERROR = [
    re.compile(r"\bTraceback\b"),
    re.compile(r"\bFATAL\b"),
    re.compile(r"usage limit", re.I),
    re.compile(r"quota exceeded", re.I),
]
_BUSY = [
    re.compile(r"\bThinking\b"),
    re.compile(r"\bRunning\b"),
    re.compile(r"\bExecuting\b"),
    re.compile(r"\bWorking\b"),
    re.compile(r"esc to interrupt", re.I),
    re.compile(r"esc to cancel", re.I),
    re.compile(r"^[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⢿⣻⣽⣾⣷⣯⣟⡿]\s"),
]
_PROMPT = re.compile(r"^(?:(?:codex|claude|agy)>(?:\s.*|$)|[❯›](?:\s.*|$)|>\s*(?:Auto mode:.*)?)$", re.I)
_BG_TASK_RX = re.compile(r"\btimer running\b|\b[1-9]\d*\s+task\(s\)\s*·\s*/tasks\b", re.I)
_ROTATION_STATUS_RX = re.compile(r"\bctx\s+\d+K/\d+K\b[^\n]*⛔建议换新窗")
_BOX_CHARS = " \t│┃║|╭╮╰╯┌┐└┘─━═▌▐"
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")


def has_background_task(screen_text: str) -> bool:
    """Return True if the terminal screen shows an active AGY background timer or background task."""
    text = _ANSI.sub("", screen_text or "")
    tail_lines = [ln for ln in text.splitlines() if ln.strip()][-12:]
    return any(_BG_TASK_RX.search(ln) for ln in tail_lines)


def has_rotation_alert_on_screen(screen_text: str) -> bool:
    """Return True ONLY when the live bottom statusline displays the ctx rotation alert (never chat scrollback)."""
    tail_lines = _lines(screen_text)[-4:]
    return any(_ROTATION_STATUS_RX.search(ln) for ln in tail_lines)


def _lines(screen_text: str) -> List[str]:
    text = _ANSI.sub("", screen_text or "").replace("\r", "")
    return [ln for ln in text.split("\n") if ln.strip()]


def classify_screen(screen_text: str) -> str:
    """Classify a terminal tail into one of the four seat states.

    Priority: process exited > approval prompt > error/quota > busy spinner > input prompt.
    A blank screen or unrecognised non-blank output counts as BUSY_RUNNING (conservative: never type into
    an uninitialised or unrecognised screen). Bare `>` only matches when it is an empty prompt box/line,
    never a markdown blockquote (`> quoted sentence`).
    """
    lines = _lines(screen_text)
    if not lines:
        return BUSY_RUNNING

    def tail(n: int) -> List[str]:
        return lines[-n:]

    if any(_EXITED.search(ln) for ln in tail(_WIN_ERROR)):
        return ERROR_OR_EXITED
    if any(p.search(ln) for ln in tail(_WIN_APPROVAL) for p in _APPROVAL):
        return WAITING_APPROVAL
    if any(p.search(ln) for ln in tail(_WIN_ERROR) for p in _ERROR):
        return ERROR_OR_EXITED
    if any(p.search(ln) for ln in tail(_WIN_BUSY) for p in _BUSY):
        return BUSY_RUNNING
    for ln in tail(_WIN_PROMPT):
        stripped = ln.strip(_BOX_CHARS)
        if _PROMPT.match(stripped) or (stripped.startswith("»") and _IDLE_HINT.fullmatch(stripped)):
            return READY_FOR_INPUT
    return BUSY_RUNNING


# ---------------------------------------------------------------------- process plumbing (patchable in tests)
def _run_cmd(argv: List[str], timeout: int = 30) -> Tuple[int, str, str]:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        return r.returncode, r.stdout, r.stderr
    except FileNotFoundError as e:
        return 127, "", str(e)
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s: {' '.join(argv[:3])}"


def _default_project() -> str:
    return os.environ.get("AGENT_OPS_PROJECT", config.DEFAULT_PROJECT_ID)


# ---------------------------------------------------------------------- registry
def _registry_path(project_id: str):
    return config.ensure_state_dirs(project_id) / "seats.json"


@contextmanager
def _seats_lock(project_id: str) -> Iterator[None]:
    lock_path = config.ensure_state_dirs(project_id) / "seats.lock"
    fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _load_registry(project_id: str) -> Dict[str, Dict[str, Any]]:
    try:
        with open(config.STATE_ROOT / project_id / "seats.json", "r", encoding="utf-8") as f:
            data = json.load(f)
            if not isinstance(data, dict) or not all(isinstance(row, dict) for row in data.values()):
                raise ValueError("席位登记损坏，保留原文件")
            return data
    except FileNotFoundError:
        return {}


def _save_registry(project_id: str, reg: Dict[str, Dict[str, Any]], before_publish=None) -> Optional[str]:
    path = _registry_path(project_id)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False, indent=2, sort_keys=True)
        if before_publish:
            error = before_publish()
            if error:
                return error
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def register_seat(seat_id: str, mode: str, handle: str, title: str = "", project_id: Optional[str] = None,
                  **extra: Any) -> Dict[str, Any]:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    project_id = project_id or _default_project()
    with _seats_lock(project_id):
        reg = _load_registry(project_id)
        reg[seat_id] = {"seat_id": seat_id, "mode": mode, "handle": str(handle), "title": title or seat_id,
                        "registered_at": time.time(), **extra}
        _save_registry(project_id, reg)
        return reg[seat_id]


def unregister_seat(seat_id: str, project_id: Optional[str] = None) -> bool:
    project_id = project_id or _default_project()
    with _seats_lock(project_id):
        reg = _load_registry(project_id)
        if reg.pop(seat_id, None) is None:
            return False
        _save_registry(project_id, reg)
        return True


def _parse_seats_list(path: str) -> List[Dict[str, Any]]:
    """Parse ``seats.list``: ``<orca-handle> <title> [# comment]``; ``#`` lines are retired handles."""
    out: List[Dict[str, Any]] = []
    try:
        with open(os.path.expanduser(path), "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.split("#", 1)[0].strip()
                if not line:
                    continue
                parts = line.split(None, 1)
                handle, title = parts[0], (parts[1].strip() if len(parts) > 1 else parts[0])
                out.append({"seat_id": title, "mode": "orca", "handle": handle, "title": title,
                            "source": "seats_list"})
    except FileNotFoundError:
        pass
    return out


def list_seats(project_id: Optional[str] = None) -> List[Dict[str, Any]]:
    project_id = project_id or _default_project()
    seats = list(_load_registry(project_id).values())
    try:
        cfg = config.load_project_config(project_id)
    except (FileNotFoundError, ValueError, OSError):
        cfg = {}
    if cfg.get("seats_list"):
        known = {s["seat_id"] for s in seats}
        seats += [s for s in _parse_seats_list(cfg["seats_list"]) if s["seat_id"] not in known]
    return seats


def resolve_seat(seat_id: str, project_id: Optional[str] = None) -> Dict[str, Any]:
    mode, sep, handle = seat_id.partition(":")
    if sep and mode in MODES and handle:
        return {"seat_id": seat_id, "mode": mode, "handle": handle, "title": seat_id}
    for s in list_seats(project_id):
        if seat_id in (s.get("seat_id"), s.get("title")):
            return s
    raise LookupError(f"unknown seat: {seat_id}")


def read_screen(seat: Dict[str, Any], lines: int = 80, *, live_only=False) -> Tuple[Optional[str], str]:
    mode, h = seat["mode"], seat["handle"]
    if mode == "tmux":
        rc, out, err = _run_cmd(["tmux", "capture-pane", "-p", "-e", "-J", "-t", h, "-S", f"-{lines}"])
    elif mode == "orca":
        rc, out, err = _run_cmd(["orca", "terminal", "read", "--screen", "--terminal", h])
        if not live_only and (rc != 0 or not (out or "").strip()):
            rc, out, err = _run_cmd(["orca", "terminal", "read", "--terminal", h])
    else:
        return None, f"mode {mode} has no readable screen"
    if rc != 0:
        return None, (err or out).strip() or f"rc={rc}"
    return "\n".join(out.splitlines()[-lines:]), ""


def _orca_agent_result(args, timeout):
    try:
        rc, out, _ = _run_cmd(["orca", "agent", *args, "--json"], timeout=timeout)
        data = json.loads(out) if rc == 0 else None
        if isinstance(data, dict):
            return data.get("result", data) if data.get("ok", True) else None
        return data
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def list_orca_agents(worktree: str = "", state: str = "", timeout: int = 10) -> List[Dict[str, Any]]:
    args = ["list"]
    if worktree:
        args += ["--worktree", worktree]
    if state:
        args += ["--state", state]
    rows = _orca_agent_result(args, timeout)
    if isinstance(rows, dict):
        rows = rows.get("agents")
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _session_id(value):
    return value.strip().removeprefix("orca_session_id:").strip() if isinstance(value, str) else ""


def read_orca_agent(session_id: str, limit: int = 20, timeout: int = 10) -> Optional[Dict[str, Any]]:
    sid = _session_id(session_id)
    if not sid:
        return None
    data = _orca_agent_result(["read", f"orca_session_id:{sid}", "--limit", str(limit)], timeout)
    if (isinstance(data, dict) and isinstance(data.get("entries"), list)
            and _session_id(data.get("orcaSessionId", sid)) == sid):
        return data
    return None


def _seat_agent(seat, agents=None, terminals=None):
    handle = seat.get("handle")
    agents = list_orca_agents() if agents is None else agents
    rows = [a for a in agents if _session_id(a.get("orcaSessionId"))]
    matches = [a for a in rows if handle and handle in (a.get("address"), a.get("terminalHandle"))]
    if not matches and handle and any(a.get("paneKey") for a in rows):
        if terminals is None:
            _, terminals = _default_list_orca_terminals()
        panes = [f"{t['tabId']}:{t['leafId']}" for t in terminals
                 if t.get("handle") == handle and t.get("tabId") and t.get("leafId")]
        matches = [a for a in rows if a.get("paneKey") in panes]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        return {"orcaSessionId": ""}
    # A cached transcript survives sleep, but cannot prove ownership of a live PTY.
    cached = _session_id(seat.get("orca_session_id"))
    for row in rows:
        if _session_id(row["orcaSessionId"]) == cached:
            return dict(row, hasLivePty=False)
    return {"orcaSessionId": cached}


def resolve_orca_session_id(seat: Dict[str, Any], agents: Optional[List[Dict[str, Any]]] = None,
                            terminals: Optional[List[Dict[str, Any]]] = None) -> str:
    return _session_id(_seat_agent(seat, agents, terminals)["orcaSessionId"])


def _live_pty(agent, handle):
    if "hasLivePty" in agent:
        return agent["hasLivePty"] is True
    # Current Orca exposes hasLivePty on worktree ps, not agent list.
    try:
        ps = orca_worktree_ps(limit=200, agent_wait=False)
        return ps["ok"] and any(
            a.get("address") == handle and a.get("hasLivePty") is True
            and _session_id(a.get("orcaSessionId")) == _session_id(agent["orcaSessionId"])
            and (not agent.get("paneKey") or a.get("paneKey") == agent["paneKey"])
            for wt in ps["worktrees"] for a in wt.get("agents") or [])
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        return False


def probe_seat(seat_id: str, project_id: Optional[str] = None, *, cache_session=True) -> Dict[str, Any]:
    seat = resolve_seat(seat_id, project_id)
    base = {"seat_id": seat["seat_id"], "mode": seat["mode"], "handle": seat["handle"], "observed_at": time.time()}
    mode = seat["mode"]
    if mode == "agy":
        return {**base, "state": AGY_MANAGED, "note": "AGY swarm member: inspect via swarm status / board"}
    if mode == "headless":
        try:
            pid = int(seat["handle"])
        except ValueError:
            return {**base, "state": UNREACHABLE, "error": "headless handle must be a pid"}
        from_store_dead = _pid_dead(pid)
        return {**base, "state": ERROR_OR_EXITED if from_store_dead else BUSY_RUNNING, "pid": pid}
    agent = _seat_agent(seat) if mode == "orca" and seat["handle"].startswith("term_") else {}
    sid = _session_id(agent.get("orcaSessionId"))
    if cache_session and sid and "registered_at" in seat and sid != seat.get("orca_session_id"):
        proj = project_id or _default_project()
        try:
            with _seats_lock(proj):
                reg = _load_registry(proj)
                if reg.get(seat["seat_id"]) == seat:
                    reg[seat["seat_id"]]["orca_session_id"] = sid
                    _save_registry(proj, reg)
        except (OSError, ValueError):
            pass  # A cache miss must not interrupt a probe.
    main = agent.get("mainAgent")
    status = agent.get("state") or (main.get("state") if isinstance(main, dict) else "")
    states = {"working": BUSY_RUNNING, "blocked": WAITING_APPROVAL, "waiting": WAITING_APPROVAL}
    native = isinstance(status, str) and status in (*states, "done")
    base.update(orca_session_id=sid, agent_state=status if native else "",
                state_source="orca_agent" if native else "screen")
    screen, err = read_screen(seat, live_only=True) if status == "done" else read_screen(seat)
    state = classify_screen(screen) if screen is not None else UNREACHABLE
    if status == "done":
        if not _live_pty(agent, seat["handle"]):
            state = UNREACHABLE
        elif screen is None:
            state = READY_FOR_INPUT
        elif state != READY_FOR_INPUT:
            base["state_source"] = "screen"
    elif native:
        state = states[status]
    if screen is None:
        return {**base, "state": state, "error": err}
    return {
        **base,
        "state": state,
        "pending_input": _pending_input(screen),
        "has_background_task": has_background_task(screen),
        "needs_rotation_on_screen": has_rotation_alert_on_screen(screen),
        "tail": "\n".join(_lines(screen)[-8:]),
    }


def _pid_dead(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (PermissionError, OSError):
        return False
    return False


def _mail_body(text, body_file):
    if not body_file:
        return text
    with open(body_file, encoding="utf-8", newline="") as src:
        return src.read()


def _orca_mail(args, timeout, *, text=None, retry_request=""):
    argv = ["orca", "orchestration", *args]
    receipt = {"ok": False, "transport": "orchestration", "message_id": "", "retry_request": retry_request}
    try:
        if text is None:
            rc, out, err = _run_cmd([*argv, "--json"], timeout=timeout)
        else:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="") as body:
                body.write(text)
                body.flush()
                rc, out, err = _run_cmd([*argv, "--body-file", body.name, "--json"], timeout=timeout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {**receipt, "error": str(exc)}
    try:
        data = json.loads(out)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    result = data.get("result")
    if rc or data.get("ok") is not True or not isinstance(result, dict):
        error = data.get("error")
        if isinstance(error, dict):
            detail = error.get("data")
            if isinstance(detail, dict):
                receipt["retry_request"] = detail.get("orchestrationRequestId") or retry_request
            error = error.get("message") or error.get("code")
        return {**receipt, "error": error or err.strip() or f"invalid Orca response (rc={rc})"}
    message_id = result.get("messageId") or result.get("id")
    if text is not None and not (isinstance(message_id, str) and message_id.strip()):
        return {**receipt, "error": "missing Orca message id"}
    return {**receipt, "ok": True, "result": result, "error": "", "message_id": message_id or ""}


def _send_via_orchestration(target, text, *, subject="Dispatch", msg_type="handoff", delivery="immediate",
                            interrupt=False, retry_request="", timeout=15) -> Dict[str, Any]:
    args = ["send", "--to", target, "--subject", subject, "--type", msg_type]
    args += ["--interrupt"] if interrupt else ["--delivery", delivery]
    if retry_request:
        args += ["--retry-request", retry_request]
    return _orca_mail(args, timeout, text=text, retry_request=retry_request)


def check_seat_mail(limit: int = 20, timeout: int = 10) -> Dict[str, Any]:
    # Plain check consumes a FIFO batch. Peek has no server-side limit.
    receipt = _orca_mail(["check", "--peek"], timeout)
    messages = receipt.pop("result", {}).get("messages")
    if not isinstance(messages, list):
        return {**receipt, "ok": False, "messages": [], "error": receipt["error"] or "invalid Orca inbox"}
    return {"ok": True, "messages": messages[:max(0, limit)]}


def reply_seat_mail(message_id: str, text: str, *, body_file: str = "", timeout: int = 15) -> Dict[str, Any]:
    failure = {"ok": False, "transport": "orchestration", "message_id": "", "retry_request": ""}
    if not message_id or not str(message_id).strip():
        return {**failure, "error": "message id and reply body required"}
    try:
        text = _mail_body(text, body_file)
    except (OSError, ValueError) as exc:
        return {**failure, "error": str(exc)}
    if not text.strip():
        return {**failure, "error": "message id and reply body required"}
    return _orca_mail(["reply", "--id", message_id], timeout, text=text)


def _send_readiness(seat_id, proj):
    probe = probe_seat(seat_id, proj, cache_session=False)  # Already holding _seats_lock.
    state = probe["state"]
    if state != READY_FOR_INPUT:
        return state, f"seat not READY_FOR_INPUT ({state}); refusing to send"
    if "error" in probe:
        return state, "cannot verify input without a live screen"
    if probe.get("pending_input"):
        return state, "seat has pending input/draft; refusing to send"
    return state, ""


def send_to_seat(seat_id: str, text: str, require_ready: bool = True,
                 project_id: Optional[str] = None, *, limits=None, expected_handle="", transport: str = "auto",
                 subject: str = "", retry_request: str = "", interrupt: bool = False, body_file: str = "") -> Dict[str, Any]:
    """Send under the seat lock, using Orca mail first for addressable Orca seats."""
    if transport not in ("auto", "orchestration", "pty"):
        raise ValueError("invalid seat transport")
    try:
        text = _mail_body(text, body_file)
    except (OSError, ValueError) as exc:
        return {"sent": False, "reason": str(exc)}
    proj = project_id or _default_project()
    with _seats_lock(proj):
        seat = resolve_seat(seat_id, proj)
        mode = seat["mode"]
        if expected_handle and seat["handle"] != expected_handle:
            return {"sent": False, "reason": "换窗目标已改变"}
        if mode == "orca" and seat_id.startswith("orca:"):
            seat = next((s for s in list_seats(proj) if s.get("handle") == seat["handle"]), seat)
        if seat.get("pending_handoff"):
            return {"sent": False, "reason": "seat has pending handoff"}
        if not config.model_allowed(seat.get("model", ""), _seat_limits(seat, limits)):
            return {"sent": False, "reason": "任务禁用当前模型"}
        if mode in ("agy", "headless"):
            return {"sent": False, "seat_id": seat["seat_id"], "mode": mode,
                    "reason": f"{mode} seats are not keystroke-driven (use the swarm board / task queue)"}
        h = seat["handle"]
        res = {"sent": False, "seat_id": seat["seat_id"], "mode": mode, "handle": h, "state": None}
        if transport == "orchestration" and mode != "orca":
            return {**res, "transport": transport, "reason": f"{mode} seats do not support orchestration transport"}
        if require_ready:
            res["state"], reason = _send_readiness(seat_id, proj)
            if reason:
                return {**res, "reason": reason}
        if mode == "orca" and transport != "pty":
            # Terminal mail needs the live handle. Session addresses are for chat agents.
            sid = _session_id(seat.get("orca_session_id"))
            target = h if h.startswith(("term_", "orca_session_id:")) else (f"orca_session_id:{sid}" if sid else "")
            if target:
                mail = _send_via_orchestration(target, text, subject=subject or "Dispatch",
                                               delivery="immediate" if require_ready else "queue",
                                               interrupt=interrupt, retry_request=retry_request)
                if mail["ok"]:
                    return {**res, **mail, "sent": True}
                if transport == "orchestration":
                    return {**res, **mail, "reason": mail["error"]}
                res.update(fallback_reason=mail["error"], retry_request=mail["retry_request"])
                if require_ready:  # A draft or approval prompt may have appeared during delivery.
                    res["state"], reason = _send_readiness(seat_id, proj)
                    if reason:
                        return {**res, "reason": reason}
            elif transport == "orchestration":
                return {**res, "transport": transport, "reason": "no Orca mailbox address"}
        res["transport"] = "pty"
        try:
            if mode == "tmux":
                rc, out, err = _run_cmd(["tmux", "send-keys", "-t", h, "-l", "--", text])
                if rc == 0:
                    rc, out, err = _run_cmd(["tmux", "send-keys", "-t", h, "Enter"])
            else:
                rc, out, err = _run_cmd(["orca", "terminal", "send", "--terminal", h, "--text", text, "--enter"])
        except (OSError, ValueError) as exc:
            return {**res, "reason": str(exc)}
        res["sent"] = rc == 0
        if rc != 0:
            res["reason"] = (err or out).strip() or f"rc={rc}"
        return res


def wait_seat_idle(
    seat_id: str,
    project_id: Optional[str] = None,
    wait_for: str = "tui-idle",
    timeout_sec: float = 120.0,
) -> Dict[str, Any]:
    """Event-driven wait for a seat to settle via native `orca terminal wait --for tui-idle|exit`."""
    seat = resolve_seat(seat_id, project_id)
    mode, h = seat["mode"], seat["handle"]
    wait_kind = wait_for if wait_for in ("tui-idle", "exit") else "tui-idle"
    timeout_ms = max(1000, int(float(timeout_sec) * 1000))
    if mode == "orca":
        argv = [
            "orca", "terminal", "wait",
            "--terminal", h,
            "--for", wait_kind,
            "--timeout-ms", str(timeout_ms),
            "--json",
        ]
        rc, out, err = _run_cmd(argv, timeout=max(30, int(float(timeout_sec)) + 15))
        parsed: Dict[str, Any] = {}
        try:
            parsed = json.loads(out) if out.strip() else {}
        except Exception:
            parsed = {}
        ok = (rc == 0) and bool(parsed.get("ok", True))
        return {
            "ok": ok,
            "seat_id": seat["seat_id"],
            "mode": mode,
            "handle": h,
            "wait_for": wait_kind,
            "timeout_ms": timeout_ms,
            "result": parsed.get("result") if parsed else None,
            "error": (parsed.get("error") or (err or out).strip()) if not ok else "",
        }
    if mode == "tmux":
        deadline = time.monotonic() + max(1.0, float(timeout_sec))
        while True:
            p = probe_seat(seat_id, project_id)
            st = p.get("state")
            if (wait_kind == "tui-idle" and st == READY_FOR_INPUT) or (wait_kind == "exit" and st == ERROR_OR_EXITED):
                return {"ok": True, "seat_id": seat["seat_id"], "mode": mode, "handle": h, "wait_for": wait_kind, "state": st}
            if time.monotonic() >= deadline:
                return {"ok": False, "seat_id": seat["seat_id"], "mode": mode, "handle": h, "wait_for": wait_kind, "state": st, "error": "timeout"}
            time.sleep(1.0)
    return {"ok": False, "seat_id": seat["seat_id"], "mode": mode, "handle": h, "error": f"mode {mode} does not support terminal wait"}


def orca_worktree_ps(limit: int = 30, since: str = "", agent_wait: bool = True) -> Dict[str, Any]:
    """Query Orca's native multi-worktree orchestration summary (`orca worktree ps --agent-wait --json`)."""
    argv = ["orca", "worktree", "ps", "--limit", str(max(1, int(limit))), "--json"]
    if since:
        argv += ["--since", str(since)]
    if agent_wait:
        argv.append("--agent-wait")
    rc, out, err = _run_cmd(argv, timeout=20)
    if rc != 0 or not out.strip():
        return {"ok": False, "error": (err or out).strip() or f"rc={rc}", "worktrees": []}
    try:
        parsed = json.loads(out)
        res = parsed.get("result") or {}
        return {"ok": bool(parsed.get("ok", True)), "worktrees": res.get("worktrees") or [], "raw": res}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "worktrees": []}


def attach_worktree_reference(
    worktree_selector: str,
    urls: List[str],
    workspace_status: str = "",
) -> Dict[str, Any]:
    """Attach GitHub PR / Issue URLs to an Orca worktree (`orca reference add`, with `orca worktree set` fallback for folder workspaces)."""
    clean_urls = [u.strip() for u in (urls or []) if u and u.strip()]
    if not worktree_selector or not clean_urls:
        return {"ok": False, "error": "worktree_selector and at least one url are required"}
    argv = ["orca", "reference", "add", *clean_urls, "--worktree", worktree_selector, "--json"]
    rc, out, err = _run_cmd(argv, timeout=20)
    try:
        parsed = json.loads(out) if out.strip() else {}
    except Exception:
        parsed = {}
    ok = (rc == 0) and bool(parsed.get("ok", True))
    if ok:
        return {"ok": True, "method": "reference_add", "worktree": worktree_selector, "urls": clean_urls, "result": parsed.get("result"), "error": ""}

    # Folder-backed Orca workspaces accept `orca worktree set --pr/--issue/--comment` directly
    set_argv = ["orca", "worktree", "set", "--worktree", worktree_selector, "--json"]
    pr_num: Optional[str] = None
    issue_num: Optional[str] = None
    for u in clean_urls:
        m_pr = re.search(r"/pull/(\d+)", u)
        m_iss = re.search(r"/issues/(\d+)", u)
        if m_pr and not pr_num:
            pr_num = m_pr.group(1)
        if m_iss and not issue_num:
            issue_num = m_iss.group(1)
    if pr_num:
        set_argv += ["--pr", pr_num]
    if issue_num:
        set_argv += ["--issue", issue_num]
    if workspace_status:
        set_argv += ["--workspace-status", workspace_status]
    set_argv += ["--comment", " | ".join(clean_urls)]
    rc2, out2, err2 = _run_cmd(set_argv, timeout=20)
    try:
        parsed2 = json.loads(out2) if out2.strip() else {}
    except Exception:
        parsed2 = {}
    ok2 = (rc2 == 0) and bool(parsed2.get("ok", True))
    return {
        "ok": ok2,
        "method": "worktree_set",
        "worktree": worktree_selector,
        "urls": clean_urls,
        "pr": int(pr_num) if pr_num else None,
        "issue": int(issue_num) if issue_num else None,
        "result": parsed2.get("result"),
        "error": (parsed2.get("error") or (err2 or out2).strip()) if not ok2 else "",
    }


def search_orca_sessions(query: str, agent: str = "", limit: int = 10, fresh: bool = False) -> Dict[str, Any]:
    """Search indexed agent sessions across Antigravity / Codex / Claude via `orca search`."""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "query is required", "hits": []}
    argv = ["orca", "search", q, "--limit", str(max(1, int(limit))), "--json"]
    if agent:
        argv += ["--agent", agent.strip()]
    if fresh:
        argv.append("--fresh")
    rc, out, err = _run_cmd(argv, timeout=20)
    if rc != 0 or not out.strip():
        return {"ok": False, "error": (err or out).strip() or f"rc={rc}", "hits": []}
    try:
        parsed = json.loads(out)
        res = parsed.get("result") or {}
        hits = res.get("results") or res.get("hits") or res.get("matches") or []
        return {"ok": bool(parsed.get("ok", True)), "query": q, "hits": hits, "raw": res}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "hits": []}


def select_model_for_task(role: str = "writer", tier: str = "L", shard_index: int = 0) -> Dict[str, Any]:
    pick = dict(config.select_worker_model(role, tier, shard_index))
    pool = config.MODEL_POOLS.get(pick.get("pool", ""), {})
    pick.update(role=role, tier=tier.upper(), shard_index=shard_index,
                provider=pool.get("provider", ""), pool_label=pool.get("label", ""))
    return pick


def select_execution_pair(
    role: str = "writer",
    tier: str = "L",
    repo: str = "",
    task_kind: str = "",
    shard_index: int = 0,
    exclude_providers: Tuple[str, ...] = (),
    codex_quota_pct: Optional[float] = None,
    limits: Optional[dict] = None,
) -> Dict[str, Any]:
    pair = config.select_execution_and_review_pair(
        role=role,
        tier=tier,
        repo=repo,
        task_kind=task_kind,
        shard_index=shard_index,
        exclude_providers=exclude_providers,
        codex_quota_pct=codex_quota_pct,
        limits=limits,
    )
    pair["spawn_preset"] = {"backend_writer": "codex-backend", "research": "codex-research",
                            "test_engineer": "codex-test", "design": "design", "writer": "writer"}.get(pair["effective_role"])
    return pair


SPECIALIST_PRESETS: Dict[str, Dict[str, str]] = {
    "design": {
        "title": "设计席 · UI与原型",
        "provider": "codex",
        "sandbox": "workspace-write",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "fallback_model": "claude-opus-5-5-high",
        "fallback_effort": "high",
        "prompt": (
            "你是专职【独立设计席】（默认 Codex gpt-6.3-astra High；备用 Claude Opus 5.5），"
            "严格遵循项目设计规范与视觉一致性，可自由只读查阅项目源码与既有原型截图以对齐真实界面与交互。"
            "正式设计产物仅写入目标设计目录，严禁改动业务代码或执行对外操作。请先用一句话简短报到并待命。"
        ),
    },
    "ops": {
        "title": "运营席 · 增长与文案",
        "model": "gemini-helium-medium",
        "effort": "medium",
        "prompt": (
            "你是专职【运营与增长席】（运行在 AGY Gemini Helium Medium，高性价比高速执行），"
            "负责产品运营策划、用户增长转化、文案创意与数据分析；引用任何数据或文件前必须实读实查，未查证须标注未验证。"
            "用户会随时在侧边栏点开本席位直接沟通。请先用一句话简短报到并待命。"
        ),
    },
    "pm": {
        "title": "产品席 · 需求与调研",
        "model": "gemini-4-neon-high",
        "effort": "high",
        "prompt": (
            "你是专职【产品调研席】（运行在 AGY Gemini 4 Neon High），"
            "专门负责产品需求拆解、竞品调研、功能优先级与交互方案对比。"
            "引用代码、接口或数据时必须实读核对，严禁凭记忆脑补。请先用一句话简短报到并待命。"
        ),
    },
    "writer": {
        "title": "开发席 · 代码执行",
        "model": "gemini-4-neon-high",
        "effort": "high",
        "prompt": (
            "你是专职【开发执行席】（运行在 AGY Gemini 4，核心研发主力），严格遵循项目 AGENTS.md、TDD 纪律与极简原则"
            "（优先收敛单源状态机、删大于增、严禁叠零散布尔补丁）。"
            "⛔ 测试瘦身：每条缺陷只补 1–3 条短小精准的真权威用例，严禁堆砌冗长测试桩。"
            "动手前必须实读目标文件获取真实行号与契约，改完必须实跑测试验证，严禁口头报绿。"
            "总控可通过 ops.py seat send 向你派发开发批次。请先用一句话简短报到并待命。"
        ),
    },
    "writer-orch": {
        "title": "开发席 · 双模型编排",
        "model": "gemini-pro-orchestrator-neon",
        "effort": "high",
        "prompt": (
            "你是专职【双模型编排开发席】（运行在 AGY Orchestrator (Neon)），"
            "专门承接已过方案定稿的多文件实现与测试闭环。"
            "严格按定稿锚点改动并实跑测试验证，严禁擅自扩 scope 或跳过测试。请先用一句话简短报到并待命。"
        ),
    },
}

CODEX_SEAT_PRESETS: Dict[str, Dict[str, str]] = {
    "codex-research": {
        "title": "调研席 · Codex 只读预诊",
        "provider": "codex",
        "sandbox": "read-only",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "prompt": (
            "你是专职【Codex 只读调研与根因预诊席】（运行在外部 Codex CLI `gpt-6.3-astra`，严格只读沙箱 `-s read-only`），"
            "专门负责写码前只读定位、缺陷根因预诊、高危方案攻防与跨仓契约体检。"
            "必须实读目标仓库代码给出：复现证据、精确调用链与 file:line 锚点、最小修法建议，未查证标 `未验证`，严禁修改业务文件。"
            "请先用一句话简短报到并待命。"
        ),
    },
    "codex-state": {
        "title": "攻坚席 · Codex 状态机与并发",
        "provider": "codex",
        "sandbox": "workspace-write",
        "model": "gpt-6.3-astra",
        "effort": "xhigh",
        "prompt": (
            "你是专职【Codex 复杂状态机/并发攻坚写席】（运行在外部 Codex CLI `gpt-6.3-astra` xhigh），"
            "遵循极简原则（删大于增、先收敛单源状态机、严禁叠零散布尔标志打窄补丁）。"
            "写前必列完整对偶矩阵（成/败、早/晚、挂起/重进、销毁）一次闭环；"
            "每条缺陷仅补 1–3 条短小精准的真权威用例，严禁顺手造新抽象。"
            "遵循工作区 AGENTS.md 与目录边界；产出交由异构模型零上下文只读审查（严禁同源自审）。"
            "请先用一句话简短报到并待命。"
        ),
    },
    "codex-backend": {
        "title": "开发席 · Codex 后端与逻辑",
        "provider": "codex",
        "sandbox": "workspace-write",
        "model": "gpt-6.3-astra",
        "effort": "xhigh",
        "prompt": (
            "你是专职【Codex 划界后端与纯逻辑写席】（运行在外部 Codex CLI `gpt-6.3-astra`），"
            "专门承接边界清晰、已定位、单行为可独立验收的后端与纯逻辑单点修复。"
            "只改简报点名的已复现行为与文件，沿用现有校验与错误处理；先跑现有用例，仅在现有用例无法捕获回归时补精准断言。"
            "遵循工作区 AGENTS.md 与目录边界；本席产出的代码交由异构模型做独立 Gate 审查（严禁同源自审）。"
            "请先用一句话简短报到并待命。"
        ),
    },
    "codex-test": {
        "title": "测试席 · Codex 单测与契约",
        "provider": "codex",
        "sandbox": "workspace-write",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "prompt": (
            "你是专职【Codex 按缺口测试工兵席】（运行在外部 Codex CLI `gpt-6.3-astra`），"
            "按缺口启用：只在某条具体并发/竞态/跨仓契约回归现有用例无法证明时，补那一条精准断言或单点变异测试。"
            "复用现有测试文件与夹具，严禁顺手重写测试框架或堆砌低价值样板测试；严格遵守 cpu_heavy 租约与三态实测，产出交由 AGY Gemini 异构复核。"
            "请先用一句话简短报到并待命。"
        ),
    },
}


def get_seat_preset(preset: str) -> Dict[str, str]:
    key = (preset or "writer").strip().lower()
    if key in CODEX_SEAT_PRESETS:
        return CODEX_SEAT_PRESETS[key]
    return SPECIALIST_PRESETS.get(key, SPECIALIST_PRESETS["writer"])


def _seat_limits(seat, limits):
    limits = limits or {}
    return config.task_limits(*limits.get("task_configs", ()), inherited=seat.get("constraints"),
                              providers=limits.get("exclude_providers", ()), models=limits.get("exclude_models", ()))


_INPUT_LINE = re.compile(r"(codex>|claude>|agy>|[❯›»>])\s*(.*)", re.I)
_IDLE_HINT = re.compile(
    r'[›»]\s+(?:Implement \{feature\}|Ask Codex to do anything|Explain this codebase|'
    r'Find and fix a bug in @filename|Write tests for @filename|Summarize recent commits)'
    r'|❯\s+Try "[^"]+"|>\s*(?i:Auto mode):.*'
)
_MUTED_TEXT = re.compile(r"\x1b\[(?:0;)?(?:2(?:;[0-9;]+)?|90|38;5;24[0-9])m([^\x1b]+)")


def _pending_input(text):
    # Keep style until we know whether the entire composer text is a dim hint.
    lines = [(line, raw) for raw in (text or "").splitlines()
             if (line := _ANSI.sub("", raw).strip(_BOX_CHARS))][-_WIN_PROMPT:]
    if any(re.search(r"queued messages?|messages? queued|pending input|排队中|待发送|待处理消息", ln, re.I) for ln, _ in lines):
        return True
    for i in range(len(lines) - 1, -1, -1):
        line, raw = lines[i]
        match = _INPUT_LINE.fullmatch(line)
        if not match:
            continue
        prompt, body = match.groups()
        if body and not _IDLE_HINT.fullmatch(line) and not any(
            span.strip(_BOX_CHARS) in (body, line) for span in _MUTED_TEXT.findall(raw)
        ):
            return True
        # A just-submitted turn can sit above the empty box. Ignore Markdown quotes in other TUIs.
        previous = _INPUT_LINE.fullmatch(lines[i-1][0]) if i else None
        return bool(previous and previous[1] == prompt and previous[2])
    return False


def _rotation_frame(seat, since):
    """Check the original handle even after Orca creates a new terminal."""
    screen, _ = read_screen(seat, live_only=True)
    if not screen or classify_screen(screen) != READY_FOR_INPUT or has_background_task(screen) or _pending_input(screen):
        return None
    root = os.environ.get("AGENT_OPS_STATE_DIR") or str(config.STATE_ROOT)
    marker = os.path.join(root, "telemetry", f".last-input-{seat['handle']}")
    try:
        last = os.stat(marker).st_mtime
        if last > since or time.time() - last < 6:
            return None
    except FileNotFoundError:
        pass
    except OSError:
        return None
    return _lines(screen)


def _await_registration(project, seat_id, stamp):
    # The new shell waits on the creator's lock. A refused handoff never starts a second agent.
    with _seats_lock(project):
        if _load_registry(project).get(seat_id, {}).get("registered_at") != float(stamp):
            sys.exit("换窗取消，保留原席位。请回旧窗核对新消息。")


def _launch_argv(provider, model, effort, worktree_id, launch_dir, prompt, focus, retry_launch):
    agent = "antigravity" if provider == "agy" else provider
    # Several Orca workspaces can share one checkout. Reuse the caller's ID only for that root.
    root = os.path.realpath(launch_dir)
    current = os.environ.get("ORCA_WORKTREE_ID", "")
    if not worktree_id and current.partition("::")[2].partition("::workspace:")[0] == root:
        worktree_id = current
    selector = f"id:{worktree_id}" if worktree_id else f"path:{root}"
    argv = ["orca", "agent", "launch", "--agent", agent, "--surface", "terminal", "--worktree", selector,
            "--model", model]
    if effort and not model.startswith("gemini-pro-orchestrator"):
        argv += ["--effort", effort]
    argv += ["--prompt", prompt]
    if focus:
        argv.append("--focus")
    if retry_launch:
        argv += ["--retry-launch", retry_launch]
    return [*argv, "--json"]


def _native_launch(argv, retry_launch):
    try:
        rc, out, err = _run_cmd(argv, timeout=120)
        data = json.loads(out or "{}")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"error": str(exc), "retry_launch": retry_launch}

    def obj(value):
        return value if isinstance(value, dict) else {}

    data = obj(data)
    result, error = obj(data.get("result")), obj(data.get("error"))
    outcome = obj(result.get("outcome"))
    terminal = result.get("terminal")
    handle = outcome.get("handle") or obj(terminal).get("handle") or result.get("handle") or terminal
    op = obj(error.get("data")).get("operationId") or result.get("operationId") or data.get("operationId")
    if (rc or data.get("ok") is not True or outcome.get("kind", "terminal") != "terminal"
            or not isinstance(handle, str) or not re.fullmatch(r"term_\S+", handle)):
        return {"error": error.get("message") or err.strip() or f"invalid Orca launch receipt (rc={rc})",
                "retry_launch": op or retry_launch}
    sid = outcome.get("orcaSessionId") or obj(terminal).get("orcaSessionId") or result.get("orcaSessionId")
    return {"handle": handle, "operation_id": op or retry_launch, "orca_session_id": _session_id(sid),
            "worktree_id": result.get("worktreeId"),
            "prompt_outcome": obj(result.get("prompt")).get("outcome"), "warning": result.get("warning")}


def spawn_orca_seat(
    seat_id: str,
    project_id: Optional[str] = None,
    preset: str = "design",
    title: str = "",
    model: str = "",
    effort: str = "",
    prompt: str = "",
    workdir: str = "",
    worktree_id: str = "",
    pr_url: str = "",
    focus: bool = False,
    dry_run: bool = False,
    skip_permissions: bool = True,
    tier: str = "",
    shard_index: int = 0,
    task_id: str = "",
    epoch: Optional[int] = None,
    limits: Optional[dict] = None,
    replacing: Optional[dict] = None,
    rotation_since: float = 0,
    close_old: bool = False,
    driver: str = "shell",
    retry_launch: str = "",
) -> Dict[str, Any]:
    """默认用 shell 创建席位，显式选择 launch 时在现有 Orca 工作区启动终端。"""
    proj = project_id or _default_project()
    try:
        pcfg = config.load_project_config(proj)
    except Exception:
        pcfg = {}
    wdir = os.path.expanduser(workdir or pcfg.get("root") or os.getcwd())
    project_root = os.path.expanduser(str(pcfg.get("root") or "")).strip()
    launch_dir = wdir
    wdir_real = os.path.realpath(wdir)
    in_project = False
    if project_root:
        root_real = os.path.realpath(project_root)
        try:
            if os.path.commonpath([root_real, wdir_real]) == root_real:
                launch_dir = root_real
                in_project = True
        except ValueError:
            pass

    spec = get_seat_preset(preset)
    if driver not in ("shell", "launch"):
        raise ValueError("invalid seat driver")
    fallback = ""
    if driver == "launch":
        if spec.get("sandbox") == "read-only" or preset == "codex-research":
            fallback = "read-only"
        elif not skip_permissions:
            fallback = "no-skip-permissions"
        elif replacing:
            fallback = "replacing"
    native = driver == "launch" and not fallback
    final_title = title or spec["title"]
    if tier and preset in ("codex-backend", "codex-test", "codex-research") and not model:
        final_model = spec["model"]
        final_effort = effort or ("xhigh" if tier.upper() == "L" else "high")
    elif not model and preset == "writer" and tier:
        picked = select_model_for_task("writer", tier, shard_index)
        final_model = picked["model"]
        final_effort = effort or picked["effort"]
    else:
        final_model = model or spec["model"]
        final_effort = effort or spec.get("effort", "")
    limits = limits or config.task_limits()
    if not config.model_allowed(final_model, limits):
        raise ValueError(f"任务禁用所选模型 {final_model}")
    if effort:
        supported = (config.MODEL_CAPABILITY_SPECS.get(final_model) or {}).get("supported_efforts") or ()
        if supported and final_effort not in supported:
            raise ValueError(f"模型 {final_model} 不支持 effort={final_effort}（允许：{', '.join(supported)}）")
    final_prompt = prompt or spec["prompt"]
    if preset == "design":
        final_prompt = f"目标目录 {wdir}，可自由只读查阅项目源码和参考图，设计产物仅写入设计目录，禁止修改业务代码。\n" + final_prompt
    codex_models = set((config.MODEL_POOLS.get("codex_cli") or {}).get("models") or ())
    is_codex = (spec.get("provider") == "codex" and not model) or final_model in codex_models
    final_provider = "codex" if is_codex else "agy"
    if not is_codex and preset in CODEX_SEAT_PRESETS:
        raise ValueError("Codex 预设与请求模型冲突")
    if replacing and replacing.get("sandbox") == "read-only" and spec.get("sandbox") != "read-only":
        raise ValueError("禁止换窗扩大只读权限")
    if os.path.realpath(launch_dir) != wdir_real and spec.get("sandbox") == "read-only":
        final_prompt = f"【目标工作区】{wdir}，仅可只读查阅，不可写入。\n" + final_prompt
    elif os.path.realpath(launch_dir) != wdir_real and preset != "design":
        final_prompt = (
            f"【目标工作区】{wdir}（本席在已信任的项目根 {launch_dir} 启动以避免新 worktree 反复弹出首次信任遮罩；"
            f"可自由只读查阅工作区内业务仓源码与规范；"
            f"所有业务代码写入、git、构建与测试命令作用于 {wdir}，任务报告与验证产物允许写入所属任务目录或 /tmp，严禁改动目标工作区外的业务文件）。\n\n"
            f"{final_prompt}"
        )

    sandbox_mode = spec.get("sandbox") or "workspace-write"
    launch_argv = []
    if native:
        base_model = final_model
        # Effort-suffixed Claude IDs use the AGY pool.
        if spec.get("provider") == "claude" or (
                spec.get("provider") != "agy" and final_model.startswith("claude-")
                and final_model not in config.VALID_AGY_MODELS):
            final_provider = "claude"
            if (config._fixed_provider(limits) == "agy" or "claude" in limits.get("exclude_providers", ())
                    or not config.model_allowed(f"{final_model}-{final_effort}", limits)):
                raise ValueError(f"任务禁用所选模型 {final_model}")
        elif final_provider == "agy" and not final_model.startswith("gemini-pro-orchestrator"):
            family, _, suffix = final_model.rpartition("-")
            if suffix in ("low", "medium", "high", "xhigh"):
                base_model, final_effort = family, effort or suffix
            final_model = f"{base_model}-{final_effort}"
            if final_model not in config.VALID_AGY_MODELS:
                raise ValueError(f"无效 AGY 模型 {final_model}")
            if not config.model_allowed(final_model, limits) or not config.model_allowed(base_model, limits):
                raise ValueError(f"任务禁用所选模型 {final_model}")
        # Orca accepts AGY xhigh only in the model ID.
        launch_effort = final_effort
        if final_provider == "agy" and final_effort == "xhigh":
            base_model, launch_effort = final_model, ""
        launch_argv = _launch_argv(final_provider, base_model, launch_effort, worktree_id, launch_dir,
                                   final_prompt, focus, retry_launch)
        shell_cmd = shlex.join(launch_argv)
    elif is_codex:
        network_presets = (pcfg.get("codex_delegation") or {}).get("workspace_write_network_presets")
        workspace_network = (in_project and sandbox_mode == "workspace-write"
                             and isinstance(network_presets, list) and preset in network_presets)
        # A network-enabled workspace can rotate without upgrading its file permissions.
        if (workspace_network and replacing and replacing.get("sandbox") == "workspace-write"
                and replacing.get("skip_permissions") is False):
            skip_permissions = False
        if sandbox_mode == "read-only":
            codex_perm = "-s read-only -a never "
        elif skip_permissions:
            codex_perm = "--dangerously-bypass-approvals-and-sandbox "
        else:
            codex_perm = f"-s {shlex.quote(sandbox_mode)} -a never "
            if workspace_network:
                codex_perm += "-c sandbox_workspace_write.network_access=true "
        shell_cmd = (
            f"cd {shlex.quote(launch_dir)} && "
            f"export AGENT_OPS_SEAT={shlex.quote(seat_id)} "
            f"AGENT_OPS_PROJECT={shlex.quote(proj)} "
            f"AGENT_OPS_WORKDIR={shlex.quote(wdir)} && "
            f"codex --no-daemon {codex_perm}-m {shlex.quote(final_model)} "
            f"-c {shlex.quote(f'model_reasoning_effort=\"{final_effort}\"')} "
            f"-C {shlex.quote(launch_dir)} {shlex.quote(final_prompt)}"
        )
    else:
        perm_flag = "--dangerously-skip-permissions " if skip_permissions else ""
        compact_override = str(getattr(config, "AGY_AUTO_COMPACT_OVERRIDE", "85%") or "85%")
        shell_cmd = (
            f"cd {shlex.quote(launch_dir)} && "
            f"export AGENT_OPS_SEAT={shlex.quote(seat_id)} "
            f"AGENT_OPS_PROJECT={shlex.quote(proj)} "
            f"AGENT_OPS_WORKDIR={shlex.quote(wdir)} "
            f"AGY_CLI_AUTO_COMPACT_OVERRIDE={shlex.quote(compact_override)} && "
            f"agy {perm_flag}--model {shlex.quote(final_model)} --effort {shlex.quote(final_effort)} "
            f"-i {shlex.quote(final_prompt)}"
        )
    plan = {
        "seat_id": seat_id,
        "project_id": proj,
        "preset": preset,
        "provider": final_provider,
        "title": final_title,
        "model": final_model,
        "effort": final_effort,
        "workdir": wdir,
        "launch_dir": launch_dir,
        "command": shell_cmd,
        "driver": driver, "effective_driver": "launch" if native else "shell",
        "driver_fallback_reason": fallback, "launch_argv": launch_argv,
    }
    if retry_launch and not native:
        return {**plan, "spawned": False, "error": "cannot replay a launch via shell", "retry_launch": retry_launch}
    if dry_run:
        return {**plan, "spawned": False, "dry_run": True}

    stamp = time.time()
    if replacing:
        check = "import sys; sys.path.insert(0,sys.argv[1]); import seats; seats._await_registration(*sys.argv[2:])"
        shell_cmd = shlex.join([sys.executable, "-I", "-c", check, os.path.dirname(os.path.abspath(__file__)),
                               proj, seat_id, str(stamp)]) + " && " + shell_cmd

    # 1. 查找 Orca 是否已有指定 worktree_id 或同名 worktree 条目；没有则创建到左侧边栏
    wt_id: Optional[str] = worktree_id or None
    if not native and not wt_id:
        rc_w, out_w, _ = _run_cmd(["orca", "worktree", "list", "--json"], timeout=15)
        if rc_w == 0 and out_w.strip():
            try:
                wts = ((json.loads(out_w).get("result") or {}).get("worktrees")) or []
                for w in wts:
                    if not w.get("isArchived") and w.get("displayName") == final_title:
                        wt_id = w.get("id")
                        break
            except Exception:
                pass

    if not native and not wt_id:
        create_wt_argv = [
            "orca", "worktree", "create",
            "--repo", f"path:{launch_dir}",
            "--name", final_title,
            "--no-parent",
            "--json",
        ]
        if focus:
            create_wt_argv.append("--activate")
        rc_cw, out_cw, err_cw = _run_cmd(create_wt_argv, timeout=20)
        if rc_cw != 0:
            # Fallback: create in active Orca repo if wdir is not a separate registered Orca repo
            fallback_argv = ["orca", "worktree", "create", "--name", final_title, "--no-parent", "--json"]
            if focus:
                fallback_argv.append("--activate")
            rc_cw, out_cw, err_cw = _run_cmd(fallback_argv, timeout=20)
        if rc_cw == 0 and out_cw.strip():
            try:
                res_obj = json.loads(out_cw).get("result") or {}
                wt_obj = res_obj.get("worktree") or res_obj
                wt_id = wt_obj.get("id") or res_obj.get("worktreeId")
            except Exception:
                pass

    # 2. 在该左侧边栏条目下创建终端并启动交互式 agy 席位
    term_argv = ["orca", "terminal", "create", "--title", final_title, "--command", shell_cmd, "--json"]
    if wt_id:
        term_argv[3:3] = ["--worktree", f"id:{wt_id}"]
    if focus:
        term_argv.append("--focus")
    with _seats_lock(proj):
        reg = _load_registry(proj)
        current = reg.get(seat_id)
        if replacing:
            if current != replacing or current.get("pending_handoff"):
                return {**plan, "spawned": False, "error": "原席位已变更或正在交接"}
            frame = _rotation_frame(current, rotation_since)
            if frame is None:
                return {**plan, "spawned": False, "error": "旧窗有输入或不空闲，保留原席位"}
        elif current:
            rc, listing, _ = _run_cmd(["orca", "terminal", "list", "--json"])
            data = json.loads(listing) if rc == 0 and listing.strip() else {}
            terms = (data.get("result") or {}).get("terminals") if data.get("ok", True) else None
            if (current.get("mode") != "orca" or current.get("pending_handoff") or not isinstance(terms, list)
                    or any(not isinstance(t, dict) or not t.get("handle") or t["handle"] == current.get("handle") for t in terms)):
                return {**plan, "spawned": False, "error": "重名席位仍在使用或状态不明"}
        if native:
            receipt = _native_launch(launch_argv, retry_launch)
            if "error" in receipt:
                return {**plan, **receipt, "spawned": False}
            plan.update(receipt)
            handle = receipt["handle"]
            wt_id = receipt["worktree_id"] or wt_id
        else:
            rc_t, out_t, err_t = _run_cmd(term_argv, timeout=20)
            if rc_t != 0:
                return {**plan, "spawned": False, "error": (err_t or out_t).strip() or f"rc={rc_t}"}
            handle = ""
            try:
                t_res = json.loads(out_t).get("result") or {}
                term_obj = t_res.get("terminal") or t_res
                handle = str(term_obj.get("handle") or t_res.get("handle") or "")
            except Exception:
                pass

        if handle:
            def finish_rotation():
                old = replacing["handle"]
                if handle == old or _rotation_frame(replacing, rotation_since) != frame:
                    return "旧窗有变化，取消接手，请核对新消息"
                if close_old:
                    rc, _, err = _run_cmd(["orca", "terminal", "close", "--terminal", old], timeout=10)
                    if rc:
                        return err or "旧窗未关闭，取消接手"
                return None

            extra_meta: Dict[str, Any] = {
                "preset": preset,
                "provider": final_provider,
                "model": final_model,
                "effort": final_effort,
                "worktree_id": wt_id or "",
                "workdir": wdir,
                "skip_permissions": skip_permissions,
                "sandbox": sandbox_mode if is_codex else "agy-default",
                "constraints": limits,
            }
            if native:
                extra_meta.update(driver="launch", orca_session_id=plan["orca_session_id"], sandbox="orca-default")
            if tier:
                extra_meta["tier"] = tier
            if task_id:
                extra_meta["task_id"] = task_id
            if epoch is not None:
                extra_meta["epoch"] = epoch
            reg[seat_id] = {
                "seat_id": seat_id, "mode": "orca", "handle": str(handle),
                "title": final_title or seat_id, "registered_at": stamp, **extra_meta,
            }
            try:
                error = _save_registry(proj, reg, finish_rotation if replacing else None)
            except OSError as exc:
                if not native:
                    raise
                return {**plan, "spawned": False, "error": str(exc), "retry_launch": plan["operation_id"]}
            if error:
                return {**plan, "spawned": False, "handle": handle, "error": error}
    linked_ref = None
    if not dry_run and pr_url and wt_id:
        linked_ref = attach_worktree_reference(f"id:{wt_id}", [pr_url])
    return {**plan, "spawned": bool(handle), "handle": handle, "worktree_id": wt_id, "linked_ref": linked_ref}


def _lookup_orca_terminal_meta(handle: str) -> Dict[str, str]:
    """查询 Orca 当前终端列表获取该 handle 绑定的精确 worktreeId 与 worktreePath。"""
    if not handle:
        return {}
    rc, out, _ = _run_cmd(["orca", "terminal", "list", "--json"], timeout=15)
    if rc != 0 or not out.strip():
        return {}
    try:
        terms = ((json.loads(out).get("result") or {}).get("terminals")) or []
        for t in terms:
            if t.get("handle") == handle:
                return {
                    "worktree_id": str(t.get("worktreeId") or ""),
                    "workdir": str(t.get("worktreePath") or ""),
                }
    except Exception:
        pass
    return {}


def rotate_orca_seat(
    seat_id: str,
    project_id: Optional[str] = None,
    handoff_doc: str = "",
    close_old: bool = True,
    focus: bool = False,
    dry_run: bool = False,
    fallback_quota: bool = False,
    limits: Optional[dict] = None,
    expected_handle: str = "",
    rotation_since: float = 0,
    *, model: str = "", effort: str = "",
) -> Dict[str, Any]:
    """原位换新窗口（解决 AGY 48% 自动压缩无限循环不换窗问题）：
    在同一个 Orca 左侧边栏条目下启动一个全新 0% 上下文的 `agy` 终端，自动读取 progress.md / BRIEF.md 接力，
    并关闭已多次压缩的旧终端。传 `fallback_quota=True` 时（如设计席 Opus 5.5 额度耗尽），自动切换到对应 fallback_model（`gemini-4-neon-high`）。
    """
    proj = project_id or _default_project()
    seat = resolve_seat(seat_id, proj)
    old_handle = seat.get("handle") or ""
    if (not dry_run and seat.get("mode") != "orca") or not old_handle or (expected_handle and expected_handle != old_handle):
        return {"spawned": False, "closed_old_terminal": False, "error": "原席位已变更或非 Orca"}
    seat_id = seat["seat_id"]
    rotation_since = rotation_since or time.time()
    limits = _seat_limits(seat, limits)
    title = seat.get("title") or seat_id
    preset = seat.get("preset") or "writer"
    spec = get_seat_preset(preset)
    is_design = preset.lower() == "design" or "设计" in str(title)
    is_ctrl = "controller" in str(seat_id).lower() or "总控" in str(title)
    raw_model = (
        seat.get("model")
        or seat.get("target_model")
        or seat.get("fallback_model")
        or spec["model"]
    )
    codex_models = set((config.MODEL_POOLS.get("codex_cli") or {}).get("models") or ())
    raw_str = str(raw_model).strip()
    is_codex_seat = (
        str(seat.get("provider") or "").lower() == "codex"
        or raw_str in codex_models
        or (not raw_str and spec.get("provider") == "codex")
    )
    tier = seat.get("tier", "")
    pick = None
    if seat_id == "controller" and not (model or effort):
        pick = select_model_for_task("controller", tier or "L")
    if pick and config.model_allowed(pick["model"], limits):
        model, effort, tier = pick["model"], pick["effort"], "L"
    elif seat_id == "controller" and (model or effort):
        model = model or raw_str
        if model in codex_models:
            effort = effort or seat.get("effort") or "high"
        else:
            family, _, suffix = model.rpartition("-")
            if suffix in ("low", "medium", "high", "xhigh"):
                effort = effort or suffix
                model = f"{family}-{effort}"
            else:
                effort = effort or "high"
            if model not in config.VALID_AGY_MODELS:
                raise ValueError(f"无效总控模型 {model}")
    elif fallback_quota and is_design:
        model = SPECIALIST_PRESETS["design"]["fallback_model"] if is_codex_seat else config.DESIGN_QUOTA_FALLBACK_MODEL
        effort = "high"
    elif is_codex_seat:
        model = str(raw_model).strip() if str(raw_model).strip() in codex_models else config.DEFAULT_CODEX_MODEL
        effort = str(seat.get("effort") or spec.get("effort") or "high")
    else:
        norm_model = config.normalize_agy_model_id(str(raw_model))
        # Sanitize retired/legacy seat models on rotation (never carry Argon, invalid IDs, or non-UI Opus into new windows)
        needs_upgrade = (
            not norm_model
            or norm_model not in config.VALID_AGY_MODELS
            or "argon" in norm_model
            or (not is_design and norm_model.startswith("claude-"))
        )
        if needs_upgrade:
            model = "gemini-4-neon-xhigh" if is_ctrl else spec["model"]
            effort = "xhigh" if is_ctrl else spec["effort"]
        else:
            model = norm_model
            effort = seat.get("effort") or spec["effort"]
            if model.endswith("-low"):
                effort = "low"
            elif model.endswith("-medium"):
                effort = "medium"
            elif model.endswith("-xhigh"):
                effort = "xhigh"
            elif model.endswith("-high"):
                effort = "high"
    workdir = seat.get("workdir") or ""
    wt_id = seat.get("worktree_id") or ""
    if not dry_run and (not wt_id or not workdir) and old_handle:
        meta = _lookup_orca_terminal_meta(old_handle)
        wt_id = wt_id or meta.get("worktree_id", "")
        workdir = workdir or meta.get("workdir", "")
    handoff_warnings: List[str] = []
    ledger_doc = ""
    sot_dir = _project_sot_dir(proj, workdir)
    if not handoff_doc and seat_id == "controller":
        cand_handoff = os.path.join(sot_dir, "CONTROLLER_HANDOFF.md")
        if os.path.isfile(cand_handoff):
            handoff_doc = cand_handoff
    if seat_id == "controller":
        cand_ledger = os.path.join(sot_dir, "BACKLOG_LEDGER.md")
        if os.path.isfile(cand_ledger):
            ledger_doc = cand_ledger
            if handoff_doc and os.path.isfile(handoff_doc):
                try:
                    with open(handoff_doc, encoding="utf-8") as _hf:
                        _handoff_txt = _hf.read()
                    if "BACKLOG_LEDGER.md" not in _handoff_txt:
                        handoff_warnings.append(
                            f"{handoff_doc} 缺少 BACKLOG_LEDGER.md 总账指向，已在新窗提示中自动补附以防挂起项丢失"
                        )
                except OSError:
                    pass
    ledger_hint = (
        f"（全局挂起/未完结总账在 `{ledger_doc}`，换窗严禁丢弃未核销项）"
        if ledger_doc
        else ""
    )
    doc_hint = (
        f"请仅读取短交接卡 `{handoff_doc}`{ledger_hint}（严禁通读超长历史 progress.md 或翻查 agent-ops 源码）"
        if handoff_doc
        else "请仅读取本任务目录 `progress.md` 末尾 60 行（用 tail -n 60）核对最新状态，严禁通读历史全量 progress.md / task.md / 旧报告或翻查 agent-ops 源码"
    )
    tail_action = (
        "按交接卡核对「1.已验证事实与精确锚点 / 2.已拍板决策与禁区 / 3.未验证项 / 4.下一步」；严禁把标注未验证的内容当事实，用两句话汇报接手状态并继续推进。"
        if handoff_doc
        else "用两句话汇报接手状态并立即待命等待总控派发最新简报（严禁擅自开始大范围读码或空烧上下文）。"
    )
    rotate_prompt = (
        f"你是原位接替上一轮（因达到 AGY {getattr(config, 'AGY_AUTO_COMPACT_OVERRIDE', '85%')} 自动压缩护栏或连续压缩换窗）的全新 0% 上下文席位【{title}】。"
        f"{doc_hint}，{tail_action}"
    )
    if is_ctrl and not close_old and not dry_run:
        return {"spawned": False, "closed_old_terminal": False, "error": "总控保留旧窗时不得启动第二个总控"}
    if not dry_run and _rotation_frame(seat, rotation_since) is None:
        return {"spawned": False, "closed_old_terminal": False, "error": "旧窗未确认空闲，请核对新消息"}
    res = spawn_orca_seat(
        replacing=seat, close_old=close_old, rotation_since=rotation_since, limits=limits,
        tier=tier, task_id=seat.get("task_id", ""), epoch=seat.get("epoch"),
        # spawn_orca_seat preserves restricted Codex workspaces with project network access.
        skip_permissions=(spec.get("sandbox") != "read-only" and seat.get("sandbox") != "read-only"),
        seat_id=seat_id,
        project_id=proj,
        preset=preset,
        title=title,
        model=model,
        effort=effort,
        prompt=rotate_prompt,
        workdir=workdir,
        worktree_id=wt_id,
        focus=focus,
        dry_run=dry_run,
    )
    res["rotated_from_handle"] = old_handle
    if handoff_warnings:
        res["warnings"] = list(res.get("warnings") or []) + handoff_warnings
    if not dry_run and res.get("spawned") and old_handle and old_handle != res.get("handle"):
        _mark_handle_telemetry_rotated(old_handle)
    res["closed_old_terminal"] = bool(close_old and res.get("spawned") and old_handle != res.get("handle"))
    if not dry_run and res.get("spawned"):
        try:
            try:
                from . import events as _events_mod  # type: ignore
            except ImportError:
                import events as _events_mod  # type: ignore
            _events_mod.emit_event(
                proj,
                "seat.auto_rotated",
                {
                    "seat_id": seat_id,
                    "title": title,
                    "old_handle": old_handle,
                    "new_handle": res.get("handle"),
                    "closed_old_terminal": res.get("closed_old_terminal"),
                },
                seat_id=seat_id,
            )
        except Exception:
            pass
    return res


def _mark_handle_telemetry_rotated(handle: str, telem_dir: Optional[str] = None) -> int:
    """将已换出的旧 Orca handle 对应的 agy-*.json telemetry 标记为 rotated_out，防止再次误触发。"""
    if not handle:
        return 0
    if not telem_dir:
        sroot = os.environ.get("AGENT_OPS_STATE_DIR") or str(config.STATE_ROOT)
        telem_dir = os.path.join(os.path.expanduser(sroot), "telemetry")
    if not os.path.isdir(telem_dir):
        return 0
    updated = 0
    now = time.time()
    for fn in os.listdir(telem_dir):
        if not (fn.startswith("agy-") and fn.endswith(".json")):
            continue
        fp = os.path.join(telem_dir, fn)
        try:
            with open(fp, "r", encoding="utf-8") as f:
                td = json.load(f)
        except Exception:
            continue
        if str(td.get("orca_terminal_handle") or "").strip() != handle:
            continue
        if not td.get("needs_rotation") and td.get("rotated_out"):
            continue
        td["needs_rotation"] = False
        td["rotated_out"] = True
        td["rotated_at"] = now
        _write_ar_state(fp, td)
        updated += 1
    return updated


def _seat_needs_rotation_from_telem(seat: Dict[str, Any], telem_dir: str) -> bool:
    """检查 telemetry 目录中与该席位当前窗口绑定的会话是否已触发 needs_rotation。

    严格防止已关闭/已换出的旧窗口历史文件通过 seat_id 串扰当前新窗口：
    - 忽略 `rotated_out=True` 或 `needs_rotation` 为假的记录；
    - 当 seat 与 telemetry 均携带 `orca_terminal_handle` 时，必须严格相等，不等一律跳过；
    - 无 handle 的旧格式记录仅在 `updated_epoch > seat.registered_at` 且距今 <= 600s 时才允许按 `seat_id` 兜底。
    """
    if not os.path.isdir(telem_dir):
        return False
    handle = str(seat.get("handle") or "").strip()
    conv_id = str(seat.get("conversation_id") or "").strip()
    seat_id = str(seat.get("seat_id") or "").strip()
    reg_at = float(seat.get("registered_at") or 0.0)
    now = time.time()
    for fn in os.listdir(telem_dir):
        if not (fn.startswith("agy-") and fn.endswith(".json")):
            continue
        fp = os.path.join(telem_dir, fn)
        try:
            with open(fp, "r", encoding="utf-8") as f:
                td = json.load(f)
        except Exception:
            continue
        if not td.get("needs_rotation") or td.get("rotated_out"):
            continue
        td_handle = str(td.get("orca_terminal_handle") or "").strip()
        td_sid = str(td.get("session_id") or "").strip()
        if handle and td_handle:
            if td_handle != handle:
                continue
            return True
        if conv_id and td_sid == conv_id:
            return True
        if seat_id and not td_handle and td.get("seat_id") == seat_id:
            upd = float(td.get("updated_epoch") or 0.0)
            if upd > 0 and upd > reg_at and (now - upd) <= 600.0:
                return True
    return False


def _project_sot_dir(project_id: str, workdir: str = "") -> str:
    """Resolve task/handoff SOT directory from project config, falling back to `<workdir>/tasks`."""
    try:
        cfg = config.load_project_config(project_id)
        sot = str(cfg.get("sot_dir") or "").strip()
        if sot:
            return os.path.expanduser(sot)
    except Exception:
        pass
    base = workdir or os.environ.get("AGENT_OPS_WORKSPACE") or os.getcwd()
    return os.path.join(base, "tasks")


def _all_project_ids() -> List[str]:
    """Return all configured project IDs from agent-ops/projects/*.json."""
    ids: List[str] = []
    try:
        for p in config.list_projects():
            pid = str(p.get("id") or "").strip()
            if pid and pid not in ids:
                ids.append(pid)
    except Exception:
        pass
    default_id = config.DEFAULT_PROJECT_ID
    if default_id and default_id not in ids:
        ids.append(default_id)
    return ids


def _infer_project_for_workdir(workdir: str) -> str:
    """Match a terminal's worktreePath to the most specific configured project root."""
    if not workdir:
        return ""
    wd_real = os.path.realpath(os.path.expanduser(workdir))
    best_pid = ""
    best_len = -1
    try:
        for p in config.list_projects():
            pid = str(p.get("id") or "").strip()
            root = str(p.get("root") or "").strip()
            if not pid or not root:
                continue
            r_real = os.path.realpath(os.path.expanduser(root))
            try:
                if os.path.commonpath([r_real, wd_real]) == r_real and len(r_real) > best_len:
                    best_pid = pid
                    best_len = len(r_real)
            except ValueError:
                continue
    except Exception:
        pass
    return best_pid


def _adopt_unregistered_orca_handle(
    handle: str,
    project_id: Optional[str],
    projects: List[str],
    dry_run: bool = False,
) -> Optional[Tuple[str, Dict[str, Any]]]:
    """If an Orca handle isn't in seats.json (e.g. manually opened window), match its worktree/workdir to a project seat."""
    if not handle:
        return None
    meta = _lookup_orca_terminal_meta(handle)
    wt_id = str(meta.get("worktree_id") or "")
    workdir = str(meta.get("workdir") or "")
    proj = project_id or _infer_project_for_workdir(workdir)
    if not proj:
        # Fallback: scan known projects for a matching worktree_id
        for candidate in projects:
            try:
                for s in list_seats(candidate):
                    if wt_id and str(s.get("worktree_id") or "") == wt_id:
                        proj = candidate
                        break
            except Exception:
                continue
            if proj:
                break
    if not proj:
        return None

    # Prefer re-binding an existing Orca seat in the same worktree/workdir (e.g. controller-side)
    matched_seat: Optional[Dict[str, Any]] = None
    try:
        for s in list_seats(proj):
            if s.get("mode") != "orca":
                continue
            if wt_id and str(s.get("worktree_id") or "") == wt_id:
                matched_seat = dict(s)
                break
        if matched_seat is None and workdir:
            wd_real = os.path.realpath(os.path.expanduser(workdir))
            for s in list_seats(proj):
                if s.get("mode") != "orca":
                    continue
                sw = str(s.get("workdir") or "")
                if sw and os.path.realpath(os.path.expanduser(sw)) == wd_real:
                    matched_seat = dict(s)
                    break
    except Exception:
        matched_seat = None

    if matched_seat is not None:
        sid = str(matched_seat.get("seat_id") or "")
        extra = {
            k: v
            for k, v in matched_seat.items()
            if k not in ("seat_id", "mode", "handle", "title", "registered_at")
        }
        extra["worktree_id"] = wt_id or str(matched_seat.get("worktree_id") or "")
        extra["workdir"] = workdir or str(matched_seat.get("workdir") or "")
        adopted = {**matched_seat, "handle": handle, **extra}
        if not dry_run:
            adopted = register_seat(
                sid,
                "orca",
                handle,
                title=str(matched_seat.get("title") or sid),
                project_id=proj,
                **extra,
            )
        return proj, adopted

    # No prior seat in this worktree: synthesize an Orca seat for the manually opened window
    sid = f"orca-{handle[-8:]}"
    ctrl_model = "gemini-4-neon-xhigh"
    try:
        pcfg = config.load_project_config(proj)
        cm = str((pcfg.get("swarm_pools") or {}).get("controller") or "").strip()
        if cm:
            ctrl_model = cm
    except Exception:
        pass
    adopted = {
        "seat_id": sid,
        "mode": "orca",
        "handle": handle,
        "title": f"{proj} 席位",
        "preset": "writer",
        "model": ctrl_model,
        "effort": "xhigh" if ctrl_model.endswith("-xhigh") else "high",
        "worktree_id": wt_id,
        "workdir": workdir,
    }
    if not dry_run:
        adopted = register_seat(
            sid,
            "orca",
            handle,
            title=adopted["title"],
            project_id=proj,
            preset=adopted["preset"],
            model=adopted["model"],
            effort=adopted["effort"],
            worktree_id=wt_id,
            workdir=workdir,
        )
    return proj, adopted


@contextmanager
def _try_handle_rotate_lock(telem_dir: str, handle: str, *, dry_run: bool = False) -> Iterator[bool]:
    """非阻塞单句柄排他文件锁（fcntl.flock），防止并发 auto_rotate_patrol 对同一旧窗口双开新窗。"""
    if dry_run or not handle:
        yield True
        return
    os.makedirs(telem_dir, mode=0o700, exist_ok=True)
    lock_path = os.path.join(telem_dir, f".auto-rotate-{handle}.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError:
            yield False
            return
        except OSError:
            yield False
            return
        yield True
    finally:
        try:
            if locked:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _write_ar_state(ar_file: str, payload: Dict[str, Any]) -> None:
    tmp_path = f"{ar_file}.tmp.{os.getpid()}.{time.time_ns()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp_path, ar_file)
    except OSError:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass


AUTO_ROTATE_COOLDOWN_SEC = 300.0


def _seat_cooldown_path(telem_dir: str, project_id: str, seat_id: str) -> str:
    safe_p = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(project_id or "default"))
    safe_s = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(seat_id or "seat"))
    return os.path.join(telem_dir, f".seat-rotate-cooldown-{safe_p}-{safe_s}.json")


def auto_rotate_patrol(
    project_id: Optional[str] = None,
    seat_filter: Optional[str] = None,
    handle_filter: Optional[str] = None,
    wait_sec: float = 0.0,
    include_controller: bool = False,
    dry_run: bool = False,
    cooldown_sec: float = AUTO_ROTATE_COOLDOWN_SEC,
) -> List[Dict[str, Any]]:
    """总控控制面自动换窗闭环：
    当发现已注册的 Orca 执行席位达到换窗线（`⛔建议换新窗` / `needs_rotation`）时：
    1. 若当前席位不在状态 1 (`READY_FOR_INPUT`) 或仍有后台任务/计时器 (`has_background_task`)，绝不打断，等待其自然回到状态 1。
    2. 一旦确认进入状态 1 (`READY_FOR_INPUT`) 且无后台计时器：
       - 若尚未执行落盘回合（无 `.auto-rotate-<handle>.json`），由总控自动向其发送 1 轮 `progress.md` 落盘指令；
       - 若已完成落盘回合且再次回到状态 1 (`READY_FOR_INPUT`)（经 1.2s 双重核验状态 1 无误），总控自动调用 `rotate_orca_seat` 原位开启全新 0% 窗口并关闭旧窗口。
    """
    if wait_sec > 0 and not dry_run:
        time.sleep(min(wait_sec, 10.0))

    sroot = os.environ.get("AGENT_OPS_STATE_DIR") or str(config.STATE_ROOT)
    telem_dir = os.path.join(os.path.expanduser(sroot), "telemetry")
    os.makedirs(telem_dir, mode=0o700, exist_ok=True)
    projects = [project_id] if project_id else _all_project_ids()
    actions: List[Dict[str, Any]] = []

    candidates: List[Tuple[str, Dict[str, Any]]] = []
    for proj in projects:
        try:
            seats_in_proj = list_seats(proj)
        except Exception:
            continue
        for seat in seats_in_proj:
            if seat.get("mode") != "orca":
                continue
            sid = str(seat.get("seat_id") or "")
            handle = str(seat.get("handle") or "")
            if not sid or not handle:
                continue
            if seat_filter and sid != seat_filter:
                continue
            if handle_filter and handle != handle_filter:
                continue
            candidates.append((proj, seat))

    if handle_filter and not candidates and not seat_filter and os.path.isfile(os.path.join(telem_dir, f".auto-rotate-{handle_filter}.json")):
        adopted_pair = _adopt_unregistered_orca_handle(handle_filter, project_id, projects, dry_run=dry_run)
        if adopted_pair is not None:
            candidates.append(adopted_pair)

    for proj, seat in candidates:
        sid = str(seat.get("seat_id") or "")
        handle = str(seat.get("handle") or "")
        is_ctrl = ("controller" in sid.lower() or "总控" in str(seat.get("title") or ""))
        if is_ctrl and not (include_controller or seat_filter == sid or handle_filter == handle):
            continue

        with _try_handle_rotate_lock(telem_dir, handle, dry_run=dry_run) as acquired:
            if not acquired:
                actions.append(
                    {
                        "project_id": proj,
                        "seat_id": sid,
                        "handle": handle,
                        "action": "rotation_in_progress",
                    }
                )
                continue

            ar_file = os.path.join(telem_dir, f".auto-rotate-{handle}.json")
            ar_state: Dict[str, Any] = {}
            if os.path.isfile(ar_file):
                try:
                    with open(ar_file, "r", encoding="utf-8") as f:
                        ar_state = json.load(f)
                except (ValueError, OSError):
                    continue
            if (not isinstance(ar_state, dict) or ar_state.get("phase") in ("rotated", "rotating", "awaiting_ack") or seat.get("pending_handoff")
                    or (ar_state.get("handle") or handle) != handle or (ar_state.get("seat_id") or sid) != sid
                    or (ar_state.get("project_id") or proj) != proj):
                continue

            probe = probe_seat(sid, proj, cache_session=not dry_run)
            needs_rot = (
                bool(probe.get("needs_rotation_on_screen"))
                or bool(ar_state.get("phase"))
                or _seat_needs_rotation_from_telem(seat, telem_dir)
            )
            if not needs_rot:
                continue

            state = probe.get("state")
            has_bg = bool(probe.get("has_background_task"))
            if (state != READY_FOR_INPUT or has_bg or probe.get("pending_input")
                    or probe.get("handle", handle) != handle):
                actions.append(
                    {
                        "project_id": proj,
                        "seat_id": sid,
                        "handle": handle,
                        "action": "waiting_for_state1",
                        "state": state,
                        "has_background_task": has_bg,
                    }
                )
                continue

            now = time.time()
            phase = str(ar_state.get("phase") or "")
            phase_ts = float(ar_state.get("ts") or 0.0)

            # 5 分钟同席位连续换窗熔断：防止异常循环反复拉新窗空烧 Gemini 冷启动额度
            cd_file = _seat_cooldown_path(telem_dir, proj, sid)
            if cooldown_sec > 0 and os.path.isfile(cd_file):
                try:
                    with open(cd_file, "r", encoding="utf-8") as _cf:
                        cd_doc = json.load(_cf)
                except Exception:
                    cd_doc = {}
                last_rot_ts = float(cd_doc.get("last_rotated_at") or 0.0)
                elapsed = now - last_rot_ts
                if last_rot_ts > 0 and 0 <= elapsed < float(cooldown_sec):
                    if not dry_run and not cd_doc.get("alerted_for_handle") == handle:
                        try:
                            try:
                                from . import events as _events_mod  # type: ignore
                            except ImportError:
                                import events as _events_mod  # type: ignore
                            _events_mod.emit_event(
                                proj,
                                "seat.rotate_cooldown_blocked",
                                {
                                    "seat_id": sid,
                                    "handle": handle,
                                    "elapsed_sec": round(elapsed, 1),
                                    "cooldown_sec": float(cooldown_sec),
                                    "last_new_handle": cd_doc.get("new_handle"),
                                },
                                seat_id=sid,
                            )
                        except Exception:
                            pass
                        _write_ar_state(
                            cd_file,
                            {**cd_doc, "alerted_for_handle": handle, "blocked_at": now},
                        )
                    actions.append(
                        {
                            "project_id": proj,
                            "seat_id": sid,
                            "handle": handle,
                            "action": "cooldown_circuit_breaker",
                            "elapsed_sec": round(elapsed, 1),
                            "cooldown_sec": float(cooldown_sec),
                        }
                    )
                    continue

            # 阶段 1：席位已回到状态 1，但还没有做换窗前的交接卡落盘 -> 总控自动下发落盘指令
            if not phase:
                ctrl_handoff = os.path.join(_project_sot_dir(proj, str(seat.get("workdir") or "")), "CONTROLLER_HANDOFF.md")
                if sid == "controller" and os.path.isfile(ctrl_handoff):
                    flush_target = f"`{ctrl_handoff}`（覆盖写 ≤100 行 4 栏硬事实交接卡，必须保留 `BACKLOG_LEDGER.md` 指向；若有批次合入或新挂起项同步更新 `BACKLOG_LEDGER.md`）"
                else:
                    flush_target = "本任务的 `progress.md`"
                flush_msg = (
                    "⚠️ [总控自动换窗落盘] 当前窗口上下文已达换窗线。"
                    f"请立即将当前关键参数、已确认结论与下一步落盘写入 {flush_target}，"
                    "写完直接结束回合（不要启动新的后台计时器）；等你回到状态 1 (READY) 无误后，"
                    "总控将自动为你原位切换到全新 0% 上下文窗口。"
                )
                if not dry_run:
                    send_res = send_to_seat(sid, flush_msg, require_ready=True, project_id=proj, expected_handle=handle)
                    if send_res.get("sent"):
                        _write_ar_state(
                            ar_file,
                            {"phase": "flushing_sent", "ts": now, "handle": handle, "seat_id": sid, "project_id": proj},
                        )
                else:
                    send_res = {"sent": False, "dry_run": True}
                actions.append(
                    {
                        "project_id": proj,
                        "seat_id": sid,
                        "handle": handle,
                        "action": "sent_flush_prompt",
                        "send_result": send_res,
                    }
                )
                continue

            # 阶段 2：已完成落盘回合且再次回到状态 1 (READY_FOR_INPUT) -> 双重核验状态 1 无误后自动原位换窗
            if phase != "flushed_ready_to_rotate":
                actions.append(
                    {
                        "project_id": proj,
                        "seat_id": sid,
                        "handle": handle,
                        "action": "waiting_flush_turn_finish",
                        "phase": phase,
                    }
                )
                continue

            if not dry_run:
                time.sleep(1.2)
                probe2 = probe_seat(sid, proj)
                if (probe2.get("state") != READY_FOR_INPUT or probe2.get("has_background_task")
                        or probe2.get("handle", handle) != handle or probe2.get("tail") != probe.get("tail")
                        or probe2.get("pending_input")):
                    actions.append(
                        {
                            "project_id": proj,
                            "seat_id": sid,
                            "handle": handle,
                            "action": "debounce_recheck_not_ready",
                            "state": probe2.get("state"),
                        }
                    )
                    continue
                _write_ar_state(
                    ar_file,
                    {"phase": "rotating", "ts": time.time(), "handle": handle, "seat_id": sid, "project_id": proj},
                )

            try:
                rot_res = rotate_orca_seat(seat_id=sid, project_id=proj, close_old=True, focus=is_ctrl,
                                            dry_run=dry_run, expected_handle=handle, rotation_since=phase_ts)
            except Exception:
                if not dry_run:
                    _write_ar_state(ar_file, ar_state)
                raise

            if not dry_run and not rot_res.get("spawned"):
                _write_ar_state(ar_file, ar_state)
                actions.append(
                    {
                        "project_id": proj,
                        "seat_id": sid,
                        "old_handle": handle,
                        "action": "rotate_failed",
                        "result": rot_res,
                    }
                )
                continue

            if not dry_run:
                rot_done_ts = time.time()
                _write_ar_state(
                    ar_file,
                    {
                        "phase": "rotated",
                        "ts": rot_done_ts,
                        "handle": handle,
                        "new_handle": rot_res.get("handle"),
                        "seat_id": sid,
                        "project_id": proj,
                    },
                )
                _write_ar_state(
                    _seat_cooldown_path(telem_dir, proj, sid),
                    {
                        "seat_id": sid,
                        "project_id": proj,
                        "last_rotated_at": rot_done_ts,
                        "old_handle": handle,
                        "new_handle": rot_res.get("handle"),
                    },
                )
            actions.append(
                {
                    "project_id": proj,
                    "seat_id": sid,
                    "old_handle": handle,
                    "action": "auto_rotated",
                    "result": rot_res,
                }
            )
    return actions


_PROTECTED_SEAT_PREFIXES = ("design-", "competitor-", "bot-")
_PROTECTED_SEAT_NAMES = frozenset({"controller", "pr-scout", "bot-supervisor"})
_PROTECTED_TITLE_TOKENS = ("总控", "专席", "设计席", "用户专席", "pr-scout", "监督", "预诊")
_IN_FLIGHT_TASK_STATUSES = frozenset({
    "running", "working", "active", "in_progress", "pending",
    "waiting_review", "in_review", "reviewing", "review",
    "blocked", "frozen", "frozen_r2_fail", "waiting_user",
})


def _is_protected_seat_id(seat_id: str) -> bool:
    sid = str(seat_id or "").strip()
    return sid in _PROTECTED_SEAT_NAMES or sid.startswith(_PROTECTED_SEAT_PREFIXES)


def _default_rm_orca_workspace(worktree_id: str) -> Tuple[int, str, str]:
    r = subprocess.run(
        ["orca", "worktree", "rm", "--worktree", f"id:{worktree_id}", "--json"],
        capture_output=True, text=True, timeout=20,
    )
    return r.returncode, r.stdout, r.stderr


def _default_list_orca_terminals() -> Tuple[bool, List[Dict[str, Any]]]:
    try:
        r = subprocess.run(["orca", "terminal", "list", "--json"], capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            return False, []
        raw = json.loads(r.stdout)
        res = raw.get("result", raw)
        terms = res.get("terminals") or res.get("items") or [] if isinstance(res, dict) else (res if isinstance(res, list) else [])
        return True, [t for t in terms if isinstance(t, dict)]
    except Exception:
        return False, []


def gc_project_seats(
    project_id: Optional[str] = None,
    *,
    apply: bool = False,
    min_age_sec: float = 1800.0,
    ps_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    rm_fn: Optional[Callable[[str], Tuple[int, str, str]]] = None,
    term_list_fn: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Safely reclaim finished/dead CLI-created Orca seat workspaces & stale seats.json entries for one project.

    Hard safety boundaries:
      - Only touches `cliCreated=True`, non-main, unpinned `::workspace:` folder workspaces matching `cfg["root"]`.
      - Cross-checks BOTH `orca worktree ps` AND `orca terminal list --json` so newly spawned Codex terminals
        whose `agents` array is temporarily empty in `worktree ps` are NEVER killed or pruned from `seats.json`.
      - Never touches `controller`, `design-*`, `competitor-*`, bots, `专席`/`设计席`, `working`/`waiting` agents,
        or the current `assigned_seat` of any in-flight/waiting_review/reviewing task.
      - Never passes `--force` or `--delete-branch` to `orca worktree rm`, and never deletes Git worktrees or files.
    """
    import store as _store

    project_id = project_id or _default_project()
    now = time.time() if now_ts is None else float(now_ts)
    cfg = config.load_project_config(project_id)
    root = os.path.normpath(str(cfg.get("root") or ""))
    if not root:
        return {"ok": False, "error": "project root missing"}

    ps_res = ps_fn() if ps_fn is not None else orca_worktree_ps(limit=200)
    if not ps_res.get("ok"):
        return {"ok": False, "error": ps_res.get("error") or "orca worktree ps failed"}
    raw_ps = ps_res.get("raw") or {}
    ps_truncated = bool(raw_ps.get("truncated"))
    worktrees = raw_ps.get("worktrees") or []

    terms_ok, live_terms = term_list_fn() if term_list_fn is not None else (
        (True, []) if ps_fn is not None else _default_list_orca_terminals()
    )
    terms_by_wt: Dict[str, List[Dict[str, Any]]] = {}
    live_handles_all: set[str] = set()
    for t in live_terms:
        th = str(t.get("handle") or t.get("id") or "")
        if th:
            live_handles_all.add(th)
        twid = str(t.get("worktreeId") or "")
        if twid:
            terms_by_wt.setdefault(twid, []).append(t)

    reg = _load_registry(project_id)
    seat_by_handle = {str(v.get("handle") or ""): (k, v) for k, v in reg.items() if isinstance(v, dict) and v.get("handle")}
    seat_by_title = {str(v.get("title") or ""): (k, v) for k, v in reg.items() if isinstance(v, dict) and v.get("title")}
    tasks: Dict[str, Dict[str, Any]] = {}
    db_file = config.STATE_ROOT / project_id / "ops.db"
    if db_file.is_file():
        try:
            tasks = {t["task_id"]: t for t in _store.Store(project_id, read_only=True).list_tasks()}
        except Exception:
            tasks = {}

    candidates: List[Dict[str, Any]] = []
    kept: List[Dict[str, Any]] = []

    for w in worktrees:
        if not isinstance(w, dict):
            continue
        agents = w.get("agents") or []
        for a in agents:
            if isinstance(a, dict) and a.get("address"):
                live_handles_all.add(str(a["address"]))
        wid = str(w.get("worktreeId") or "")
        wpath = os.path.normpath(str(w.get("path") or "")) if w.get("path") else ""
        if wpath != root or "::workspace:" not in wid:
            continue
        disp = str(w.get("displayName") or "")
        if not w.get("cliCreated") or w.get("isMainWorktree") or w.get("isPinned"):
            kept.append({"worktree_id": wid, "title": disp, "reason": "non_cli_or_pinned"})
            continue

        # Check protected titles, active/waiting agents, protected seats, or in-flight task ownership
        keep_reason = ""
        if str(w.get("sidebarStatus") or "").lower() == "permission":
            keep_reason = "waiting_permission"
        elif any(tok in disp for tok in _PROTECTED_TITLE_TOKENS):
            keep_reason = "protected_title"

        matched_seats: List[str] = []
        linked_terminal = False
        wt_terms = terms_by_wt.get(wid, [])
        wt_handles = {str(a.get("address") or "") for a in agents if isinstance(a, dict) and a.get("address")}
        wt_handles.update(str(t.get("handle") or t.get("id") or "") for t in wt_terms if t.get("handle") or t.get("id"))

        if not keep_reason:
            for a in agents:
                if not isinstance(a, dict):
                    continue
                astate = str(a.get("state") or "").lower()
                cname = str(a.get("conversationName") or "")
                if astate != "done":
                    keep_reason = f"agent_{astate or 'active'}"
                    break
                if any(tok in cname for tok in _PROTECTED_TITLE_TOKENS):
                    keep_reason = "protected_agent_title"
                    break

        if not keep_reason:
            # Resolve seats by live agent/terminal handles AND displayName fallback
            seat_entries: List[Tuple[str, Dict[str, Any]]] = []
            seen_sids: set[str] = set()
            for h in wt_handles:
                if h in seat_by_handle and seat_by_handle[h][0] not in seen_sids:
                    seat_entries.append(seat_by_handle[h])
                    seen_sids.add(seat_by_handle[h][0])
            if disp and disp in seat_by_title and seat_by_title[disp][0] not in seen_sids:
                seat_entries.append(seat_by_title[disp])
                seen_sids.add(seat_by_title[disp][0])
            for sid, sentry in seat_entries:
                matched_seats.append(sid)
                if _is_protected_seat_id(sid) or sentry.get("pending_handoff"):
                    keep_reason = f"protected_seat:{sid}"
                    break
                tid = str(sentry.get("task_id") or "")
                task = tasks.get(tid) if tid else None
                if task:
                    tst = str(task.get("status") or "").lower()
                    cur_seat = str(task.get("assigned_seat") or "")
                    if tst in _IN_FLIGHT_TASK_STATUSES and (not cur_seat or cur_seat == sid):
                        keep_reason = f"in_flight:{tid}:{tst}"
                        break
                    if tst in _store.TERMINAL_RUN_STATUSES | {"archived", "shelved", "pr_pushed"} or (cur_seat and cur_seat != sid):
                        linked_terminal = True

        # Guard against freshly spawned seats whose `agents` array is not yet populated in `worktree ps`
        if not keep_reason and not agents and int(w.get("liveTerminalCount") or 0) >= 2:
            keep_reason = "unclassified_live_multi_terminal"

        if not keep_reason:
            last_ms = float(w.get("lastActivityAt") or w.get("createdAt") or 0.0)
            age_sec = (now - last_ms / 1000.0) if last_ms > 0 else float("inf")
            if not linked_terminal and agents and age_sec < float(min_age_sec):
                keep_reason = f"too_recent:{int(age_sec)}s"
            elif not linked_terminal and not agents and age_sec < min(600.0, float(min_age_sec)):
                keep_reason = f"empty_recent:{int(age_sec)}s"

        if keep_reason:
            kept.append({"worktree_id": wid, "title": disp, "reason": keep_reason})
            continue

        candidates.append({
            "worktree_id": wid,
            "title": disp,
            "live_terminals": int(w.get("liveTerminalCount") or 0),
            "agents_count": len(agents),
            "seats": matched_seats,
            "handles": sorted(wt_handles),
            "reason": "terminal_or_superseded" if linked_terminal else ("empty_shell_only" if not agents else "done_idle_writer"),
        })

    removed: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    removed_handles: set[str] = set()
    rm_runner = rm_fn or _default_rm_orca_workspace
    if apply:
        for cand in candidates:
            try:
                rc, out, err = rm_runner(cand["worktree_id"])
            except Exception as exc:
                failed.append({**cand, "error": str(exc)})
                continue
            if rc == 0:
                removed.append(cand)
                removed_handles.update(cand["handles"])
            else:
                failed.append({**cand, "rc": rc, "error": (err or out)[:200]})

    # Only prune seats.json when we have a complete (non-truncated) live handle inventory
    surviving_handles = live_handles_all - removed_handles
    stale_registry: List[str] = []
    if terms_ok and not ps_truncated:
        for sid, sentry in sorted(reg.items()):
            if not isinstance(sentry, dict) or _is_protected_seat_id(sid) or sentry.get("pending_handoff"):
                continue
            handle = str(sentry.get("handle") or "")
            if handle and handle in surviving_handles:
                continue
            tid = str(sentry.get("task_id") or "")
            task = tasks.get(tid) if tid else None
            if task and str(task.get("status") or "").lower() in _IN_FLIGHT_TASK_STATUSES and str(task.get("assigned_seat") or "") == sid:
                continue
            stale_registry.append(sid)

    pruned_registry: List[str] = []
    if apply and stale_registry:
        with _seats_lock(project_id):
            cur_reg = _load_registry(project_id)
            for sid in stale_registry:
                sentry = cur_reg.get(sid)
                if isinstance(sentry, dict) and not sentry.get("pending_handoff") and str(sentry.get("handle") or "") not in surviving_handles:
                    cur_reg.pop(sid, None)
                    pruned_registry.append(sid)
            if pruned_registry:
                _save_registry(project_id, cur_reg)

    return {
        "ok": True,
        "project_id": project_id,
        "apply": bool(apply),
        "candidates_count": len(candidates),
        "removed_count": len(removed),
        "failed_count": len(failed),
        "kept_count": len(kept),
        "stale_registry_count": len(stale_registry),
        "pruned_registry_count": len(pruned_registry),
        "candidates": candidates,
        "removed": removed,
        "failed": failed,
        "pruned_registry": pruned_registry,
    }

