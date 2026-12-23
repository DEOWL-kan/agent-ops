#!/usr/bin/env python3
"""agent-ops 三宿主（AGY / Claude / Codex）统一硬门禁。

用法（Hook JSON 从 stdin 读入）：
  python3 /path/to/agent-ops/guards.py pre-tool [--host agy|claude|codex]
  python3 /path/to/agent-ops/guards.py stop [--host agy|claude|codex]
"""
from __future__ import annotations

import fcntl
import glob
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import store as _store_mod  # type: ignore
except Exception:
    _store_mod = None
try:
    import config as _config_mod  # type: ignore
except Exception:
    _config_mod = None

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
WORKSPACE_ROOT = os.path.normpath(os.environ.get("AGENT_OPS_WORKSPACE", "")) if os.environ.get("AGENT_OPS_WORKSPACE", "").strip() else ""
SOT_ROOT = (
    os.path.normpath(os.environ.get("AGENT_OPS_SOT_DIR", ""))
    if os.environ.get("AGENT_OPS_SOT_DIR", "").strip()
    else (os.path.join(WORKSPACE_ROOT, "tasks") if WORKSPACE_ROOT else "")
)
STATE_ROOT = os.environ.get("AGENT_OPS_STATE_DIR", os.path.expanduser("~/.local/state/agent-ops"))
REVIEW_SCOPE = os.environ.get("AGENT_OPS_REVIEW_SCOPE", os.path.join(_SCRIPT_DIR, "scripts", "review-scope.sh"))
GATE2_GUARD = os.environ.get("AGENT_OPS_GATE2_GUARD", "")
LEDGER = "review-ledger.md"
MAX_PR_LINES = int(os.environ.get("AGENT_OPS_MAX_PR_LINES", "1000"))
WARN_PR_LINES = int(os.environ.get("AGENT_OPS_WARN_PR_LINES", "600"))
MAX_PR_CHARS = int(os.environ.get("AGENT_OPS_MAX_PR_CHARS", "90000"))

_FORCED_HOST = os.environ.get("AGENT_OPS_HOST", "").strip().lower()

WRITE_TOOLS = {
    "Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch",
    "write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content",
}
TEXT_CMDS = {
    "grep", "rg", "ag", "echo", "printf", "git", "cat", "less", "head", "tail",
    "sed", "awk", "wc", "codex", "claude", "agy", "python", "python3",
}
SEG_SPLIT = re.compile(r"&&|\|\||;|\||\n")
PATCH_FILE_RX = re.compile(
    r"^\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*(.+?)\s*$|^\*\*\*\s+Move to:\s*(.+?)\s*$",
    re.M,
)
PATCH_BLOCK_RX = re.compile(r"\*\*\*\s+Begin Patch\b[\s\S]*?\*\*\*\s+End Patch\b")


# ---------------------------------------------------------------------------- payload / output
def _payload() -> Dict[str, Any]:
    try:
        data = json.load(sys.stdin)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def is_agy(p: Dict[str, Any]) -> bool:
    if _FORCED_HOST:
        return _FORCED_HOST == "agy"
    return isinstance(p.get("toolCall"), dict) or "conversationId" in p or "hookEventName" in p


def is_codex(p: Dict[str, Any]) -> bool:
    if _FORCED_HOST:
        return _FORCED_HOST == "codex"
    if is_agy(p):
        return False
    tp = str(p.get("transcript_path") or "")
    return ".codex" in tp or "turn_id" in p or bool(os.environ.get("CODEX_SANDBOX"))


def extract(p: Dict[str, Any]) -> Tuple[str, str, str, str, List[str]]:
    """返回 (tool_name, command, file_path, cwd, patch_files)。"""
    tc = p.get("toolCall") if isinstance(p.get("toolCall"), dict) else {}
    tool_name = str(p.get("tool_name") or tc.get("name") or "")
    ti = p.get("tool_input") or tc.get("args") or {}
    if isinstance(ti, str):
        ti = {"patch": ti}
    elif not isinstance(ti, dict):
        ti = {}
    cmd = str(ti.get("command") or ti.get("CommandLine") or "")
    fp = str(
        ti.get("file_path")
        or ti.get("Path")
        or ti.get("TargetFile")
        or ti.get("AbsolutePath")
        or ti.get("notebook_path")
        or ""
    )
    cwd = os.path.expanduser(str(ti.get("Cwd") or ti.get("cwd") or p.get("cwd") or os.getcwd()))
    patch_sources = [
        cmd,
        str(ti.get("patch") or ""),
        str(ti.get("input") or ""),
        str(ti.get("diff") or ""),
    ]
    patch_files: List[str] = []
    for src in patch_sources:
        if "*** " in src:
            for m in PATCH_FILE_RX.finditer(src):
                pf = (m.group(1) or m.group(2) or "").strip()
                if pf and pf not in patch_files:
                    patch_files.append(pf)
    return tool_name, cmd, fp, cwd, patch_files


def deny(p: Dict[str, Any], rule: str, reason: str) -> int:
    msg = f"⛔ [agent-ops guard:{rule}] {reason}"
    if is_agy(p):
        out: Dict[str, Any] = {"decision": "deny", "reason": msg}
    else:
        out = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": msg,
            }
        }
    print(json.dumps(out, ensure_ascii=False))
    print(msg, file=sys.stderr)
    return 0 if is_agy(p) else 2


def ask_or_deny_gate2(p: Dict[str, Any], reason: str) -> int:
    """Gate2 需要人工确认时：AGY 与 Claude 弹 ask；Codex PreToolUse 不支持 ask（会被忽略放行）⇒ 转 deny (exit 2)。"""
    if is_codex(p):
        return deny(
            p,
            "gate2-codex-confirm",
            f"Codex Hook 不支持交互式 ask 弹窗，已阻断未预授权的 Gate2 操作：{reason}",
        )
    if is_agy(p):
        out: Dict[str, Any] = {"decision": "ask", "reason": reason}
    else:
        out = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "ask",
                "permissionDecisionReason": reason,
            }
        }
    print(json.dumps(out, ensure_ascii=False))
    print(reason, file=sys.stderr)
    return 0


# ---------------------------------------------------------------------------- command parsing
def _norm(path: str, base: str) -> str:
    path = os.path.expanduser(path.strip().strip("'\""))
    joined = path if os.path.isabs(path) else os.path.join(base, path)
    if _store_mod is not None:
        return _store_mod.normalize_path(joined)
    return os.path.realpath(joined)


def _overlap(path_a: str, path_b: str) -> bool:
    if _store_mod is not None:
        return _store_mod.paths_overlap(path_a, path_b)
    ca = path_a.lower() if sys.platform == "darwin" else os.path.normcase(path_a)
    cb = path_b.lower() if sys.platform == "darwin" else os.path.normcase(path_b)
    ca_c, cb_c = ca.rstrip(os.sep), cb.rstrip(os.sep)
    return ca_c == cb_c or ca_c.startswith(cb_c + os.sep) or cb_c.startswith(ca_c + os.sep)


def segments(cmd: str, cwd: str) -> Iterator[Tuple[str, str]]:
    """按 shell 分隔符切段，并跟踪 `cd X` 推导每段的执行目录。返回 (段, 目录)。"""
    cur = cwd
    for seg in SEG_SPLIT.split(cmd):
        m = re.match(r"^\s*\(?\s*(?:cd|pushd)\s+(\"[^\"]+\"|'[^']+'|\S+)\s*$", seg)
        if m:
            cur = _norm(m.group(1), cur)
            continue
        d = cur
        g = re.search(r"\bgit\s+-C\s+(\"[^\"]+\"|'[^']+'|\S+)", seg)
        if g:
            d = _norm(g.group(1), cur)
        yield seg, d


def _first_token(seg: str) -> str:
    try:
        toks = shlex.split(seg, posix=True)
    except ValueError:
        toks = seg.split()
    for t in toks:
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t) or t in ("sudo", "env", "command", "exec", "time", "nohup"):
            continue
        return os.path.basename(t)
    return ""


def _configured_roots() -> List[Tuple[str, str]]:
    """Return list of (workspace_root, sot_dir) pairs from env and project configs."""
    pairs: List[Tuple[str, str]] = []
    if WORKSPACE_ROOT:
        rn = os.path.realpath(WORKSPACE_ROOT)
        sn = os.path.realpath(SOT_ROOT) if SOT_ROOT else os.path.join(rn, "tasks")
        pairs.append((rn, sn))
    if _config_mod is not None:
        try:
            for pcfg in _config_mod.list_projects():
                r = str(pcfg.get("root") or "").strip()
                s = str(pcfg.get("sot_dir") or "").strip()
                if r:
                    rn = os.path.realpath(os.path.expanduser(r))
                    sn = os.path.realpath(os.path.expanduser(s)) if s else os.path.join(rn, "tasks")
                    if (rn, sn) not in pairs:
                        pairs.append((rn, sn))
        except Exception:
            pass
    return pairs


def in_workspace(path: str) -> bool:
    p = os.path.realpath(path)
    for root, _ in _configured_roots():
        if p == root or p.startswith(root + os.sep):
            return True
    return False


# ---------------------------------------------------------------------------- rules 1/2/5
# 可选白名单：通过环境变量 AGENT_OPS_DISPOSABLE_DEVICES（逗号分隔）指定允许卸载/清数据重装的专用测试机序列号
DISPOSABLE_TEST_DEVICES = frozenset(
    x.strip() for x in os.environ.get("AGENT_OPS_DISPOSABLE_DEVICES", "").split(",") if x.strip()
)


_VAR_REF = re.compile(r"^\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))$")
_ASSIGN_TOK = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_TAINT_VAR = re.compile(r"\b(?:unset|read|for)\s+([A-Za-z_][A-Za-z0-9_]*)")


def _update_const_vars(seg: str, const_vars: Dict[str, Optional[str]]) -> None:
    """在单次命令中安全追踪无重赋值、无动态展开的字面常量变量（如 S="DEVICE_SERIAL_01"）。"""
    for m in _TAINT_VAR.finditer(seg):
        const_vars[m.group(1)] = None
    try:
        toks = shlex.split(seg, posix=True)
    except ValueError:
        return
    if not toks:
        return
    idx = 1 if toks[0] in ("export", "local", "readonly", "declare", "typeset") else 0
    rest = toks[idx:]
    if not rest or not all(_ASSIGN_TOK.match(t) for t in rest):
        return
    for raw_t, parsed_t in zip(seg.split()[idx:] if len(seg.split()) >= len(toks) else rest, rest):
        am = _ASSIGN_TOK.match(parsed_t)
        if not am:
            continue
        name, val = am.group(1), am.group(2)
        if "$" in raw_t or "`" in raw_t or "$" in val or "`" in val:
            const_vars[name] = None
        elif name in const_vars and const_vars[name] != val:
            const_vars[name] = None
        else:
            const_vars[name] = val


def _resolve_serial(tok: str, const_vars: Optional[Dict[str, Optional[str]]]) -> str:
    m = _VAR_REF.match(tok)
    if not m:
        return tok
    if not const_vars:
        return ""
    name = m.group(1) or m.group(2)
    return const_vars.get(name) or ""


def _targets_only_disposable_device(
    seg: str,
    *,
    is_flutter: bool = False,
    const_vars: Optional[Dict[str, Optional[str]]] = None,
) -> bool:
    try:
        toks = shlex.split(seg, posix=True)
    except ValueError:
        return False
    idx = 0
    while idx < len(toks) and (
        re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[idx])
        or toks[idx] in ("sudo", "env", "command", "exec", "time", "nohup")
    ):
        idx += 1
    cmd_toks = toks[idx:]
    if not cmd_toks:
        return False
    head = os.path.basename(cmd_toks[0])
    if not is_flutter:
        if head != "adb":
            return False
        # adb 全局选项 -s <serial> 必须位于子命令之前且仅出现一次
        if len(cmd_toks) < 4 or cmd_toks[1] != "-s":
            return False
        if cmd_toks.count("-s") != 1:
            return False
        return _resolve_serial(cmd_toks[2], const_vars) in DISPOSABLE_TEST_DEVICES
    if head != "flutter":
        return False
    serials: List[str] = []
    i = 1
    while i < len(cmd_toks):
        t = cmd_toks[i]
        if t in ("-d", "--device-id") and i + 1 < len(cmd_toks):
            serials.append(_resolve_serial(cmd_toks[i + 1], const_vars))
            i += 2
            continue
        if t.startswith("--device-id="):
            serials.append(_resolve_serial(t.split("=", 1)[1], const_vars))
            i += 1
            continue
        i += 1
    return len(serials) == 1 and serials[0] in DISPOSABLE_TEST_DEVICES


DEVICE_RULES = [
    (re.compile(r"\badb\b.*\buninstall\b"), "adb uninstall", False),
    (re.compile(r"\bpm\s+(?:clear|uninstall)\b"), "pm clear / pm uninstall", False),
    # 无论是否显式传 -d，只要单台真机在线 Flutter 都会隐式选中并在测试结束时卸载 App
    (re.compile(r"\bflutter\s+test\b.*\bintegration_test\b"), "flutter test integration_test", True),
]
FLUTTER_DRIVE = re.compile(r"\bflutter\s+drive\b")
FLUTTER_TEST = re.compile(r"\bflutter\s+test\b")
CONCURRENCY = re.compile(r"(?:^|\s)(?:-j|--concurrency)(?:=|\s*)(\d+)\b")
GIT_INIT = re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?init\b(.*)$")


def _check_cpu_lease_for_test() -> Optional[Tuple[str, str]]:
    """核验 cpu_heavy 租约：
    1. 当 AGENT_OPS_SEAT 已设置（受控写席）或 AGENT_OPS_REQUIRE_CPU_LEASE=1 时，默认强制持有未过期 cpu_heavy 租约；
    2. 即使未设置 AGENT_OPS_SEAT，只要本机已有任何未过期的 cpu_heavy 租约存在（>=1），无租约会话也禁止抢跑。
    """
    seat = os.environ.get("AGENT_OPS_SEAT", "").strip()
    require = os.environ.get("AGENT_OPS_REQUIRE_CPU_LEASE", "") == "1" or bool(seat)
    now = time.time()
    live_holders: List[str] = []
    seat_holds = False
    for db in sorted(glob.glob(os.path.join(STATE_ROOT, "*", "ops.db"))):
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
            try:
                rows = conn.execute(
                    "SELECT holder_run_id, holder_pid, holder_seat, expires_at FROM leases WHERE resource_id='cpu_heavy'"
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            continue
        for run_id, pid, h_seat, exp in rows:
            if exp is not None and float(exp) < now:
                continue
            if _store_mod is not None and _store_mod.pid_is_dead(pid):
                continue
            if seat and h_seat == seat:
                seat_holds = True
            live_holders.append(f"{h_seat or run_id}(pid={pid})")
    if require and not seat_holds:
        return (
            "cpu-lease-required",
            f"当前席位 `{seat or '未设置 AGENT_OPS_SEAT'}` 未持有 `cpu_heavy` 租约；"
            "请先执行 `ops.py lease acquire --resource cpu_heavy` 再跑 `flutter test`。",
        )
    if not seat_holds and len(live_holders) >= 1:
        return (
            "cpu-lease-required",
            f"本机已有活跃 `cpu_heavy` 租约（持有者：{', '.join(live_holders)}），当前会话未持有租约不得并发抢跑；"
            "请通过 `ops.py lease acquire --resource cpu_heavy` 申请槽位后再跑测试。",
        )
    return None


def check_command(cmd: str, cwd: str) -> Optional[Tuple[str, str]]:
    const_vars: Dict[str, Optional[str]] = {}
    disposable_hint = ", ".join(sorted(DISPOSABLE_TEST_DEVICES)) or "<未配置 AGENT_OPS_DISPOSABLE_DEVICES>"
    for seg, d in segments(cmd, cwd):
        _update_const_vars(seg, const_vars)
        if _first_token(seg) not in TEXT_CMDS:
            for rx, label, is_flutter in DEVICE_RULES:
                if rx.search(seg) and not _targets_only_disposable_device(
                    seg, is_flutter=is_flutter, const_vars=const_vars
                ):
                    return (
                        "real-device-uninstall-data-loss",
                        f"`{label}` 会卸载 / 清空真机 App（即使省略 `-d` 也会隐式选中在线真机并在收尾卸载），"
                        "可能导致本地加密数据或测试数据丢失。"
                        f"若目标为已授权专用测试机（白名单：{disposable_hint}），"
                        "请通过 AGENT_OPS_DISPOSABLE_DEVICES 配置并显式指定 `-s <serial>` / `-d <serial>`；"
                        "其他真机集成测试请用 `flutter drive --use-existing-app`。",
                    )
            if (
                FLUTTER_DRIVE.search(seg)
                and "--use-existing-app" not in seg
                and not _targets_only_disposable_device(seg, is_flutter=True, const_vars=const_vars)
            ):
                return (
                    "real-device-uninstall-data-loss",
                    "`flutter drive` 未带 `--use-existing-app` 会重装 / 卸载真机 App；"
                    f"已授权专用测试机（{disposable_hint}）请显式指定 `-d <serial>`，"
                    "其他真机请加 `--use-existing-app=<observatory-uri>`。",
                )
            if FLUTTER_TEST.search(seg):
                m = CONCURRENCY.search(seg)
                if m is None:
                    return (
                        "flutter-test-concurrency-oom",
                        "`flutter test` 未显式指定 `-j` 时默认按逻辑核数一半高并发运行，多席并行易触发 OOM / SIGKILL；"
                        "请显式加上 `flutter test -j 2`（或 `-j 1`）。",
                    )
                if int(m.group(1)) >= 3:
                    return (
                        "flutter-test-concurrency-oom",
                        f"`flutter test` 并发 {m.group(1)} 会 OOM / 被 SIGKILL（cpu_heavy 两车道并行时更甚）；"
                        "请改用 `flutter test -j 2`。",
                    )
                lease_err = _check_cpu_lease_for_test()
                if lease_err:
                    return lease_err
        g = GIT_INIT.search(seg)
        if g:
            rest = [t for t in g.group(1).split() if not t.startswith("-")]
            target = _norm(rest[0], d) if rest else d
            target_norm = os.path.realpath(target)
            if any(target_norm == r for r, _ in _configured_roots()):
                return (
                    "no-git-init-workspace-root",
                    "工作区根目录是元工作区，⛔ 不许 `git init`；提交只发生在具体子仓库里。",
                )
    return None


# ---------------------------------------------------------------------------- rule 3 file locks
def check_file_lock(file_path: str, cwd: Optional[str] = None) -> Optional[Tuple[str, str]]:
    seat = os.environ.get("AGENT_OPS_SEAT", "")
    if not seat or not file_path:
        return None
    target = _norm(file_path, cwd or os.getcwd())
    for db in sorted(glob.glob(os.path.join(STATE_ROOT, "*", "ops.db"))):
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
            try:
                rows = conn.execute("SELECT file_path, holder_task_id, holder_seat FROM file_locks").fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            continue
        for locked, task_id, holder in rows:
            if not locked or holder == seat:
                continue
            lp = _norm(locked, "/")
            if _overlap(target, lp):
                project = os.path.basename(os.path.dirname(db))
                return (
                    "file-lock-conflict",
                    f"`{target}` 与已锁定路径 `{lp}` 重叠（持有席位 `{holder}`，任务 `{task_id}`，项目 `{project}`）；"
                    f"当前席位 `{seat}` 不得写入。请等待释放或经总控 `ops.py lock` 协调。",
                )
    return None


# ---------------------------------------------------------------------------- rule 4 Gate2
GATE2_PATTERNS = [
    (re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?push\b"), "git push"),
    (re.compile(r"\bgh\s+pr\s+create\b"), "gh pr create"),
    (re.compile(r"\bgh\s+pr\s+merge\b"), "gh pr merge"),
]
GATE2_DELEGATE_ONLY = re.compile(r"\bgh\s+pr\s+ready\b")
GATE2_SAFE = [re.compile(r"--dry-run\b"), re.compile(r"\bgh\s+pr\s+(list|view|status|diff|checks)\b")]
DANGEROUS_GATE2_RX = re.compile(
    r"\bgh\s+pr\s+merge\b"
    r"|\bgit\s+(?:-C\s+\S+\s+)?push\b[^;&|\n]*(?:"
    r"\s-(?:f\b|[A-Za-z]*f)|--force|--delete|--mirror|\s\+[^\s]+|\b(?:develop|staging|main|master)\b"
    r")"
)


_LEDGER_MARKER_FIND_RX = re.compile(r"<!-- (?:agent-ops|[\w-]+)-review-v1 (\{[^\n]*?\}) -->")
_REQUIRED_LEDGER_KEYS = ("gate", "round", "repo", "scope_sha", "verdict", "must_fix", "reviewer", "reviewed_at", "artifact")


def _json_loads_no_dup_keys(raw: str) -> Any:
    def _hook(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"duplicate key: {k}")
            out[k] = v
        return out
    return json.loads(raw, object_pairs_hook=_hook)


def _compute_scope(wt: str) -> Optional[Tuple[str, str]]:
    if not REVIEW_SCOPE or not os.path.isfile(REVIEW_SCOPE):
        return None
    try:
        r = subprocess.run([sys.executable, REVIEW_SCOPE, wt], capture_output=True, text=True, timeout=15)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    try:
        rec = json.loads(r.stdout)
    except Exception:
        return None
    if not isinstance(rec, dict) or rec.get("status") != "ok":
        return None
    sha, repo = str(rec.get("scope_sha") or ""), str(rec.get("repo") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", sha) or not repo:
        return None
    return sha, repo


def _parse_ledger_records(ledger_path: str) -> Tuple[List[Dict[str, Any]], bool]:
    recs: List[Dict[str, Any]] = []
    try:
        lines = open(ledger_path, encoding="utf-8").read().splitlines()
    except OSError:
        return [], False
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "review-v1" not in line:
            continue
        pos = 0
        matched_any = False
        for m in _LEDGER_MARKER_FIND_RX.finditer(line):
            if line[pos:m.start()].strip():
                return [], False
            matched_any = True
            try:
                obj = _json_loads_no_dup_keys(m.group(1))
            except Exception:
                return [], False
            if not isinstance(obj, dict) or any(k not in obj for k in _REQUIRED_LEDGER_KEYS):
                return [], False
            if not re.fullmatch(r"[0-9a-f]{64}", str(obj.get("scope_sha") or "")):
                return [], False
            if obj.get("verdict") not in ("PASS", "FAIL"):
                return [], False
            if type(obj.get("round")) is not int or obj["round"] < 1 or obj["round"] > 2:
                return [], False
            if type(obj.get("must_fix")) is not int or obj["must_fix"] < 0:
                return [], False
            recs.append(obj)
            pos = m.end()
        if not matched_any or line[pos:].strip():
            return [], False
    return recs, True


def _load_legacy():
    if not GATE2_GUARD or not os.path.isfile(GATE2_GUARD):
        return None
    try:
        loader = importlib.machinery.SourceFileLoader("agent_ops_gate2_guard", GATE2_GUARD)
        spec = importlib.util.spec_from_loader("agent_ops_gate2_guard", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        mod.REVIEW_SCOPE = REVIEW_SCOPE
        return mod
    except Exception:
        return None


def task_of(path: str) -> Tuple[Optional[str], Optional[str]]:
    """从 worktree 任意子目录往上找 <sot_dir>/<任务>/<worktree>，返回 (任务目录, worktree 根)。"""
    sot_dirs = {s for _, s in _configured_roots() if s}
    if SOT_ROOT:
        sot_dirs.add(os.path.realpath(SOT_ROOT))
    p = os.path.realpath(path)
    while True:
        parent = os.path.dirname(p)
        if os.path.dirname(parent) in sot_dirs:
            return parent, p
        if parent == p:
            return None, None
        p = parent


def match_ledger(records: List[Dict[str, Any]], repo: str, sha: str) -> Optional[Dict[str, Any]]:
    """#49 修复：只认 **该 repo + 该 scope_sha** 的最新一条记录。"""
    mine = [r for r in records if r.get("repo") == repo and r.get("scope_sha") == sha]
    return mine[-1] if mine else None


_MERGE_BASE_BY_PREFIX = (("release-fix/", "staging"), ("release/", "staging"), ("candidate/", "staging"),
                         ("staging-fix/", "staging"), ("hotfix/", "main"))
_MAX_PURE_MERGE_HOPS = 5


def _clean_git_env() -> Dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GIT_INDEX", "GIT_DIR", "GIT_WORK_TREE", "GIT_OBJECT", "GIT_ALTERNATE", "GIT_COMMON"))
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git_bytes(wt: str, *args: str, env: Dict[str, str]) -> Optional[bytes]:
    try:
        r = subprocess.run(["git", "-C", wt, *args], capture_output=True, timeout=10, env=env)
    except Exception:
        return None
    return r.stdout if r.returncode == 0 else None


def _git_ok(wt: str, *args: str, env: Dict[str, str]) -> bool:
    try:
        r = subprocess.run(["git", "-C", wt, *args], capture_output=True, timeout=10, env=env)
        return r.returncode == 0
    except Exception:
        return False


def _validate_record_pass(r: Dict[str, Any], task: str, ledger: str) -> Optional[str]:
    """核验单条台账记录是否满足 PASS 放行条件；满足返回 None，否则返回拒绝原因。"""
    if r["verdict"] != "PASS" or r["must_fix"] != 0:
        return f"该 scope 最新评审是 {r['verdict']}、must_fix={r['must_fix']}——修完重审 PASS 才进 Gate2。"
    if r["round"] > 2:
        return f"轮次 {r['round']} 超出两轮上限——冻结 diff 交用户裁定。"
    art = os.path.join(task, r["artifact"])
    if not os.path.isfile(art) or os.path.samefile(art, ledger):
        return f"台账指向的产出物 `{r['artifact']}` 不存在或就是台账自身。"
    return None


def _try_pure_disjoint_merge_inherit(
    wt: str,
    repo: str,
    recs: List[Dict[str, Any]],
    task: str,
    ledger: str,
) -> Tuple[Optional[str], Optional[str]]:
    """档位 1 · 零重叠纯洁合流继承父提交 PASS（严格 fail-closed）。

    仅当同时满足全部 6 条数学级硬条件才放行，防借 merge 夹带任何 1 字节私货：
      1) 工作区 100% 干净（无暂存/未暂存/未跟踪文件）；
      2) 当前（及连续链上每跳）是标准 2-parent merge commit (p1, p2)；
      3) p2 是目标长期基线 origin/<base> 的祖先或等于它；
      4) p1 与 p2 存在唯一 merge-base mb，且 PR 文件集 (mb..p1) 与上游新增文件集 (mb..p2) 交集为空；
      5) 逐路径树纯洁校验：`diff-tree --raw --no-renames -z p1 cur == mb p2` 且 `p2 cur == mb p1`；
      6) 命中的祖先 p1 的 scope_sha 在台账中有合法 PASS(must_fix=0, round<=2) 且报告文件有效
         （若链上某个祖先已存在显式 FAIL，立刻终止拒认，绝不越过 FAIL 复活更早 PASS）。
    返回 (state, msg)：('ok', msg) / ('deny', msg) / (None, detail_note)。
    """
    env = _clean_git_env()
    st = _git_bytes(wt, "status", "--porcelain", "--untracked-files=all", env=env)
    if st is None or st.strip():
        return None, None
    branch_b = _git_bytes(wt, "rev-parse", "--abbrev-ref", "HEAD", env=env)
    if not branch_b:
        return None, None
    branch = branch_b.decode("utf-8", errors="replace").strip()
    base_ref = _resolve_base_ref(wt, branch, env)
    if not base_ref:
        return None, None

    cur = "HEAD"
    hops = 0
    while hops < _MAX_PURE_MERGE_HOPS:
        par_b = _git_bytes(wt, "rev-list", "--parents", "-n", "1", cur, env=env)
        if not par_b:
            return None, None
        toks = par_b.decode("ascii", errors="ignore").strip().split()
        if len(toks) != 3:
            return None, None
        cur_sha, p1, p2 = toks
        if not _git_ok(wt, "merge-base", "--is-ancestor", p2, base_ref, env=env):
            return None, f"合流父提交 `{p2[:9]}` 不属于基线 `{base_ref}` 历史，不可自动继承"
        mbs_b = _git_bytes(wt, "merge-base", "--all", p1, p2, env=env)
        if not mbs_b:
            return None, None
        mbs = [x for x in mbs_b.decode("ascii", errors="ignore").splitlines() if x.strip()]
        if len(mbs) != 1:
            return None, "合流存在多个 merge-base，不可自动继承"
        mb = mbs[0].strip()

        pr_b = _git_bytes(wt, "diff", "--name-only", "-z", mb, p1, env=env)
        up_b = _git_bytes(wt, "diff", "--name-only", "-z", mb, p2, env=env)
        if pr_b is None or up_b is None:
            return None, None
        pr_paths = {p for p in pr_b.split(b"\0") if p}
        up_paths = {p for p in up_b.split(b"\0") if p}
        overlap = pr_paths & up_paths
        if overlap:
            sample = ", ".join(p.decode("utf-8", errors="replace") for p in sorted(overlap)[:3])
            return None, f"合流 `{cur_sha[:9]}` 与 `{base_ref}` 存在文件重叠（{sample}），不可自动继承，需按当前 scope 复签"

        dt_p1_cur = _git_bytes(wt, "diff-tree", "-r", "--raw", "--no-renames", "-z", p1, cur_sha, env=env)
        dt_mb_p2 = _git_bytes(wt, "diff-tree", "-r", "--raw", "--no-renames", "-z", mb, p2, env=env)
        dt_p2_cur = _git_bytes(wt, "diff-tree", "-r", "--raw", "--no-renames", "-z", p2, cur_sha, env=env)
        dt_mb_p1 = _git_bytes(wt, "diff-tree", "-r", "--raw", "--no-renames", "-z", mb, p1, env=env)
        if None in (dt_p1_cur, dt_mb_p2, dt_p2_cur, dt_mb_p1):
            return None, None
        if dt_p1_cur != dt_mb_p2 or dt_p2_cur != dt_mb_p1:
            return None, f"合流 `{cur_sha[:9]}` 含非纯洁额外变更，不可自动继承，需按当前 scope 重审"

        p1_tree_b = _git_bytes(wt, "rev-parse", f"{p1}^{{tree}}", env=env)
        if not p1_tree_b:
            return None, None
        p1_tree = p1_tree_b.decode("ascii", errors="ignore").strip()
        if len(p1_tree) != 40 or len(mb) != 40:
            return None, None
        p1_scope = hashlib.sha256(b"rsv1\0" + mb.encode("ascii") + b"\0" + p1_tree.encode("ascii")).hexdigest()
        hops += 1

        r = match_ledger(recs, repo, p1_scope)
        if r is not None:
            err = _validate_record_pass(r, task, ledger)
            if err:
                return "deny", f"合流父提交 `{p1[:9]}`（scope_sha `{p1_scope[:12]}…`）{err}"
            return (
                "ok",
                f"✅ {repo} 零重叠纯洁合流 `{base_ref}`（{hops} 跳），继承父提交 `{p1[:9]}` "
                f"scope_sha `{p1_scope[:12]}…` 第 {r['round']} 轮 PASS（{r['reviewer']}）",
            )
        cur = p1
    return None, None


def _resolve_base_ref(wt: str, branch: str, env: Dict[str, str], explicit_base: str = "") -> Optional[str]:
    if explicit_base:
        ref = explicit_base if "/" in explicit_base else f"origin/{explicit_base}"
        return ref if _git_ok(wt, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", env=env) else None
    env_base = os.environ.get("AGENT_OPS_BASE_BRANCH", "").strip()
    if env_base:
        ref = env_base if "/" in env_base else f"origin/{env_base}"
        return ref if _git_ok(wt, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", env=env) else None
    for prefix, wanted in _MERGE_BASE_BY_PREFIX:
        if branch.startswith(prefix):
            ref = f"origin/{wanted}"
            return ref if _git_ok(wt, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", env=env) else None
    for cand in ("origin/main", "origin/develop", "origin/master"):
        if _git_ok(wt, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}", env=env):
            return cand
    return None


def _pr_size_check(wt: str, base_ref: str, head: str = "HEAD") -> Dict[str, Any]:
    """Pure-git PR size guard (hard limit MAX_PR_LINES / MAX_PR_CHARS, warning at WARN_PR_LINES)."""
    env = _clean_git_env()
    ns_b = _git_bytes(wt, "diff", "--numstat", f"{base_ref}...{head}", env=env)
    raw_b = _git_bytes(wt, "diff", f"{base_ref}...{head}", env=env)
    if ns_b is None or raw_b is None:
        return {"error": f"无法计算 `{base_ref}...{head}` 的 diff 规模"}
    lines = 0
    for row in ns_b.decode("utf-8", errors="replace").splitlines():
        parts = row.split("\t")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            lines += int(parts[0]) + int(parts[1])
    chars = len(raw_b.decode("utf-8", errors="replace"))
    if lines > MAX_PR_LINES or chars > MAX_PR_CHARS:
        return {
            "lines": lines,
            "chars": chars,
            "error": (
                f"PR 规模超出硬上限（{lines} 行 / {chars} 字符；上限 {MAX_PR_LINES} 行 / {MAX_PR_CHARS} 字符），"
                "请先拆分为顺序小 PR。"
            ),
        }
    warning = ""
    if lines > WARN_PR_LINES:
        warning = f"⚠️ PR 规模已达 {lines} 行（超过 {WARN_PR_LINES} 行预警线），建议拆小。"
    return {"lines": lines, "chars": chars, "warning": warning}


def verify_review(wt_hint: str, legacy=None) -> Tuple[str, str]:
    """返回 ('ok'|'deny'|'unknown', 说明)。
    - 结构化 worktree（位于 <sot_dir>/<任务>/<wt>）若无法计算 scope_sha ⇒ 必须 'deny'（fail-closed）。
    - 非结构化路径返回 'unknown'。
    """
    task, wt = task_of(wt_hint)
    if task is None:
        return "unknown", "非结构化布局"
    got = legacy._scope(wt) if legacy is not None and hasattr(legacy, "_scope") else _compute_scope(wt)
    if not got:
        return "deny", f"结构化 worktree `{os.path.basename(wt)}` 无法计算 scope_sha，禁止绕过 Gate2"
    sha, repo = got
    ledger = os.path.join(task, LEDGER)
    if not os.path.isfile(ledger):
        return "deny", f"任务 `{os.path.basename(task)}` 没有 `{LEDGER}`——独立自审未做，不得进 Gate2。"
    recs, trusted = (
        legacy._records(ledger)
        if legacy is not None and hasattr(legacy, "_records")
        else _parse_ledger_records(ledger)
    )
    if not trusted:
        return "deny", f"`{LEDGER}` 含畸形 marker，整本不可信——先修台账。"
    r = match_ledger(recs, repo, sha)
    if r is None:
        inh_state, inh_msg = _try_pure_disjoint_merge_inherit(wt, repo, recs, task, ledger)
        if inh_state in ("ok", "deny") and inh_msg:
            return inh_state, inh_msg
        extra = f"（{inh_msg}）" if inh_msg else ""
        return "deny", (
            f"`{LEDGER}` 里没有 `{repo}` + scope_sha `{sha[:12]}…`（worktree `{os.path.basename(wt)}`）"
            f"的评审记录{extra}——当前内容未审或审后又改，需按当前 scope 重审。"
        )
    err = _validate_record_pass(r, task, ledger)
    if err:
        return "deny", err
    return "ok", f"✅ {repo} scope_sha {sha[:12]}… 第 {r['round']} 轮 PASS（{r['reviewer']}）"


def delegate_gate2(p: Dict[str, Any], cmd: str, cwd: str, note: str) -> int:
    """非结构化路径若有外挂守卫脚本则委托；否则放行或按 Codex 要求确认。"""
    if not GATE2_GUARD or not os.path.isfile(GATE2_GUARD):
        return 0
    run_cwd = cwd if os.path.isdir(cwd) else (WORKSPACE_ROOT or os.getcwd())
    try:
        r = subprocess.run(
            [sys.executable, GATE2_GUARD],
            input=json.dumps({"tool_input": {"command": cmd}}),
            capture_output=True,
            text=True,
            timeout=20,
            cwd=run_cwd,
        )
    except Exception:
        return 0
    out = (r.stdout or "").strip()
    if not out:
        return 0
    try:
        hso = json.loads(out)["hookSpecificOutput"]
    except Exception:
        return 0
    reason = hso.get("permissionDecisionReason", "")
    if note:
        reason = f"{note}\n{reason}"
    decision = hso.get("permissionDecision", "ask")
    if decision == "deny":
        return deny(p, "gate2-guard", reason)
    return ask_or_deny_gate2(p, reason)


def _extract_flag(seg: str, *flags: str) -> str:
    for fl in flags:
        m = re.search(rf"(?:^|\s){re.escape(fl)}(?:=|\s+)([^\s'\"]+|'[^']*'|\"[^\"]*\")", seg)
        if m:
            return m.group(1).strip("'\"")
    return ""


def _pr_head(seg: str) -> str:
    return _extract_flag(seg, "--head", "-H").split(":", 1)[-1]


def check_gate2(p: Dict[str, Any], cmd: str, cwd: str) -> Optional[int]:
    hits: List[Tuple[str, str, str]] = []
    delegate = False
    for seg, d in segments(cmd, cwd):
        if any(rx.search(seg) for rx in GATE2_SAFE):
            continue
        if GATE2_DELEGATE_ONLY.search(seg):
            delegate = True
        for rx, label in GATE2_PATTERNS:
            if rx.search(seg):
                hits.append((label, d, seg))
                break
    override = os.environ.get("AGENT_OPS_TEST_GATE2_WORKTREE", "")
    targets = [(label, override or d, seg) for label, d, seg in hits]
    targets = [(label, d, seg) for label, d, seg in targets if in_workspace(d) or override]
    if not targets and not (delegate and in_workspace(cwd)):
        return None
    legacy = _load_legacy() if targets else None
    notes: List[str] = []
    all_structured_ok = bool(targets) and not delegate
    for label, d, seg in targets:
        state, msg = verify_review(d, legacy)
        if state == "deny":
            return deny(p, "gate2-review", f"`{label}` 被拦：{msg}")
        if state == "ok":
            if label in ("git push", "gh pr create") and os.environ.get("AGENT_OPS_PR_SIZE_GUARD", "1") != "0":
                _, wt = task_of(d)
                env = _clean_git_env()
                branch_b = _git_bytes(wt, "rev-parse", "--abbrev-ref", "HEAD", env=env)
                if not branch_b:
                    return deny(p, "pr-size", "无法核对 PR 基线")
                target = _pr_head(seg) if label == "gh pr create" else ""
                head = target or branch_b.decode("utf-8", errors="replace").strip()
                explicit_base = _extract_flag(seg, "--base", "-B") if label == "gh pr create" else ""
                base_ref = _resolve_base_ref(wt, head, env, explicit_base=explicit_base)
                if not base_ref:
                    return deny(p, "pr-size", "无法定位远端基线分支")
                size = _pr_size_check(wt, base_ref, head=target or "HEAD")
                if size.get("error"):
                    return deny(p, "pr-size", size["error"])
                if size.get("warning"):
                    print(size["warning"], file=sys.stderr)
            notes.append(msg)
        else:
            all_structured_ok = False

    if all_structured_ok:
        auto_switch = os.path.isfile(os.path.expanduser("~/.config/agent-ops/gate2-auto"))
        is_dangerous = bool(DANGEROUS_GATE2_RX.search(cmd))
        if auto_switch and not is_dangerous:
            return 0
        summary = "\n".join(notes) + f"\nGate2 确认：请确认是否允许执行 `{cmd[:120]}`"
        return ask_or_deny_gate2(p, summary)

    return delegate_gate2(p, cmd, (targets[0][1] if targets else cwd), "\n".join(notes))


# ---------------------------------------------------------------------------- stop
PRUNE = {
    ".git", "node_modules", "build", ".dart_tool", "Pods", ".gradle", ".next", ".venv", "venv",
    "__pycache__", "target", "dist", ".turbo", "assets", "connection-guide", ".idea",
}
MARKER_RX = re.compile(r"^\+(?!\+\+).*(?://|#)\s*MUTATION_TEST")


def find_mutation_bak(root: str, budget: float) -> Optional[str]:
    deadline = time.monotonic() + budget
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in PRUNE]
        for f in filenames:
            if f.endswith(".mutation.bak"):
                return os.path.join(dirpath, f)
        if time.monotonic() > deadline:
            return None
    return None


def find_mutation_marker(root: str) -> Optional[str]:
    try:
        top = subprocess.run(
            ["git", "-C", root, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if top.returncode != 0:
            return None
        r = subprocess.run(
            ["git", "-C", root, "diff", "HEAD", "-G", "MUTATION_TEST", "--no-color"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:
        return None
    cur = ""
    for line in r.stdout.splitlines():
        if line.startswith("+++ "):
            cur = line[4:]
        elif MARKER_RX.match(line):
            return f"{cur}: {line[1:].strip()[:120]}"
    return None


_AUTO_ROTATE_TRIGGER_COOLDOWN_SEC = 30.0


def _is_rotate_lock_held(telem_dir: str, handle: str) -> bool:
    """检查 seats.auto_rotate_patrol 是否正持有该 handle 的排他换窗锁。"""
    lock_path = os.path.join(telem_dir, f".auto-rotate-{handle}.lock")
    if not os.path.exists(lock_path):
        return False
    fd = os.open(lock_path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _mark_rotation_flushed_and_trigger(p: Dict[str, Any]) -> None:
    """当席位在换窗护栏续轮中完成 progress.md 落盘并结束回合时，记录 flushed 状态并启动后台监控：
    一旦确认该席位回到状态 1 (READY_FOR_INPUT) 无误，由总控控制面自动原位切换全新 0% 窗口。
    """
    conv_id = str(p.get("conversationId") or p.get("session_id") or "").strip()
    if not conv_id:
        return
    telem_dir = os.path.join(STATE_ROOT, "telemetry")
    handle = os.environ.get("ORCA_TERMINAL_HANDLE") or ""
    seat = os.environ.get("AGENT_OPS_SEAT") or ""
    proj = os.environ.get("AGENT_OPS_PROJECT") or ""
    if not handle and os.path.isfile(os.path.join(telem_dir, f"agy-{conv_id}.json")):
        try:
            with open(os.path.join(telem_dir, f"agy-{conv_id}.json"), "r", encoding="utf-8") as f:
                td = json.load(f)
            handle = str(td.get("orca_terminal_handle") or "")
            seat = seat or str(td.get("seat_id") or "")
            proj = proj or str(td.get("project_id") or "")
        except Exception:
            pass
    reminded = [
        fn for fn in os.listdir(telem_dir)
        if fn.startswith(f".rot-reminded-{conv_id}-")
    ] if os.path.isdir(telem_dir) else []
    if not reminded:
        return
    stage = reminded[-1].replace(f".rot-reminded-{conv_id}-", "")
    flushed_stamp = os.path.join(telem_dir, f".rot-flushed-{conv_id}-{stage}")

    os.makedirs(telem_dir, mode=0o700, exist_ok=True)
    lock_key = handle or f"{conv_id}-{stage}"
    trigger_lock_path = os.path.join(telem_dir, f".auto-rotate-{lock_key}.trigger.lock")
    lock_fd = os.open(trigger_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        now = time.time()
        already_flushed = os.path.exists(flushed_stamp)
        if handle:
            if _is_rotate_lock_held(telem_dir, handle):
                return
            ar_file = os.path.join(telem_dir, f".auto-rotate-{handle}.json")
            if os.path.isfile(ar_file):
                try:
                    with open(ar_file, "r", encoding="utf-8") as f:
                        ar_existing = json.load(f)
                    existing_phase = str(ar_existing.get("phase") or "")
                    existing_ts = float(ar_existing.get("ts") or 0.0)
                    if existing_phase in ("rotated", "rotating", "awaiting_ack"):
                        return
                    if (
                        existing_phase == "flushed_ready_to_rotate"
                        and (now - existing_ts) < _AUTO_ROTATE_TRIGGER_COOLDOWN_SEC
                    ):
                        return
                except Exception:
                    pass
        elif already_flushed:
            return

        try:
            with open(flushed_stamp, "w", encoding="utf-8") as f:
                f.write(str(now))
            if handle:
                ar_file = os.path.join(telem_dir, f".auto-rotate-{handle}.json")
                tmp_path = f"{ar_file}.tmp.{os.getpid()}.{time.time_ns()}"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "phase": "flushed_ready_to_rotate",
                            "ts": now,
                            "conv_id": conv_id,
                            "handle": handle,
                            "seat_id": seat,
                            "project_id": proj,
                        },
                        f,
                        ensure_ascii=False,
                    )
                os.replace(tmp_path, ar_file)
        except OSError:
            pass
        # 启动后台脱钩进程：等待 6s 让当前 AGY 回合彻底退出并回到状态 1 (READY_FOR_INPUT)，核验无误后自动原位换新窗口
        ops_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ops.py")
        if handle and os.path.isfile(ops_script) and os.environ.get("AGENT_OPS_AUTO_ROTATE", "1") != "0":
            argv = [sys.executable, ops_script, "seat", "auto-rotate", "--wait-sec", "6"]
            if proj:
                argv.extend(["--project", proj])
            if seat:
                argv.extend(["--seat", seat])
            argv.extend(["--handle", handle])
            try:
                subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except Exception:
                pass
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def _check_compaction_rotation_on_stop(p: Dict[str, Any]) -> Optional[str]:
    """检测 AGY 会话是否临近自动压缩线或已连续压缩 >=2 次（第一轮拦截落盘 4 栏硬事实交接卡，第二轮进入状态1后自动换窗）。"""
    conv_id = str(p.get("conversationId") or p.get("session_id") or "").strip()
    if not conv_id:
        return None
    telem_dir = os.path.join(STATE_ROOT, "telemetry")
    t_file = os.path.join(telem_dir, f"agy-{conv_id}.json")
    if not os.path.isfile(t_file):
        return None
    try:
        with open(t_file, "r", encoding="utf-8") as f:
            td = json.load(f)
    except Exception:
        return None
    try:
        import config as _cfg_mod  # type: ignore
        rot_pct = float(getattr(_cfg_mod, "AGY_ROTATE_PCT", 78.0))
        post_rot_pct = float(getattr(_cfg_mod, "AGY_POST_COMPACT_ROTATE_PCT", 68.0))
        max_comp = int(getattr(_cfg_mod, "AGY_MAX_COMPACTIONS", 2))
        compact_label = str(getattr(_cfg_mod, "AGY_AUTO_COMPACT_OVERRIDE", "85%") or "85%")
    except Exception:
        rot_pct, post_rot_pct, max_comp, compact_label = 78.0, 68.0, 2, "85%"
    # Legacy sessions started without AGY_CLI_AUTO_COMPACT_OVERRIDE still auto-compact at ~48.8%
    if "auto_compact_override" in td and not str(td.get("auto_compact_override") or "").strip():
        rot_pct, post_rot_pct, compact_label = 44.0, 40.0, "~48.8%/512K"
    elif str(td.get("auto_compact_override") or "").strip():
        compact_label = str(td.get("auto_compact_override")).strip()
    comp = int(td.get("compaction_count") or 0)
    pct = float(td.get("ctx_pct") or 0.0)
    needs_rot = bool(td.get("needs_rotation") or comp >= max_comp or (comp >= 1 and pct >= post_rot_pct) or pct >= rot_pct)
    if not needs_rot:
        return None
    stage = f"c{comp}-rot" if comp >= max_comp else f"c{comp}-p{int(rot_pct)}"
    stamp = os.path.join(telem_dir, f".rot-reminded-{conv_id}-{stage}")
    if os.path.exists(stamp):
        # 已经提醒过落盘，说明本轮就是落盘回合结束 -> 标记 flushed 并触发回到状态 1 后的自动原位换窗
        _mark_rotation_flushed_and_trigger(p)
        return None
    now = time.time()
    try:
        with open(stamp, "w", encoding="utf-8") as f:
            f.write(str(now))
        handle = os.environ.get("ORCA_TERMINAL_HANDLE") or str(td.get("orca_terminal_handle") or "")
        if handle:
            ar_file = os.path.join(telem_dir, f".auto-rotate-{handle}.json")
            with open(ar_file, "w", encoding="utf-8") as f:
                json.dump({"phase": "flushing_hook", "ts": now, "conv_id": conv_id, "handle": handle}, f)
    except OSError:
        pass
    return (
        f"⚠️ [总控上下文自动换窗护栏] 当前窗口上下文已达 {pct:.1f}%（累计已触发 AGY 自动压缩 {comp} 次；"
        f"当前 AGY 自动压缩线为 {compact_label}，连续压缩会造成『摘要套摘要』丢细节并显著抬升幻觉率）。"
        "请在本轮立即按「4 栏硬事实交接卡」写入本任务 `progress.md`："
        "1) 已验证事实与精确 `file:line`/SHA/命令结果；"
        "2) 已拍板决策与禁区；"
        "3) 未验证/待查证项（显式标 `未验证`）；"
        "4) 当前精确下一步。"
        "写完直接结束回合（不要起新后台计时器）；总控控制面检测到本席位回到状态 1 (READY) 无误后，将自动为你原位切换到全新 0% 窗口！"
    )


def cmd_stop() -> int:
    p = _payload()
    # 防止续轮死循环并尊重用户主动取消（兼容 AGY terminationReason=USER_CANCELED 与 Claude/Codex stopReason）
    stop_reason = str(p.get("terminationReason") or p.get("stopReason") or "").lower()
    if stop_reason in ("user_canceled", "user_cancelled", "cancelled", "canceled", "interrupted", "aborted"):
        return 0
    if p.get("stop_hook_active") or p.get("continuationActive"):
        # 如果是上一轮换窗落盘拦截触发的 continuation 回合结束，标记 flushed 并启动回到状态 1 后的自动原位换窗
        _mark_rotation_flushed_and_trigger(p)
        return 0
    root = os.environ.get("AGENT_OPS_STOP_CHECK_DIR") or p.get("cwd") or os.getcwd()
    root = os.path.expanduser(str(root))
    if not os.path.isdir(root):
        return 0
    budget = float(os.environ.get("AGENT_OPS_STOP_SCAN_BUDGET", "4"))
    hit = find_mutation_bak(root, budget) or find_mutation_marker(root)
    if hit:
        reason = (
            "⛔ 检测到未还原的 RED 变异测试残留 (.mutation.bak 或 MUTATION_TEST 标记)，请先还原生产文件再结束回合"
            f"：{hit}"
        )
        if is_agy(p):
            print(json.dumps({"decision": "continue", "reason": reason}, ensure_ascii=False))
            return 0
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
        print(reason, file=sys.stderr)
        return 2
    rot_msg = _check_compaction_rotation_on_stop(p)
    if rot_msg:
        if is_agy(p):
            print(json.dumps({"decision": "continue", "reason": rot_msg}, ensure_ascii=False))
            return 0
        print(json.dumps({"decision": "block", "reason": rot_msg}, ensure_ascii=False))
        print(rot_msg, file=sys.stderr)
        return 2
    return 0


# ---------------------------------------------------------------------------- pre-tool
def cmd_pre_tool() -> int:
    p = _payload()
    tool_name, cmd, fp, cwd, patch_files = extract(p)
    is_native_patch_tool = tool_name == "apply_patch"
    # For shell commands containing embedded '*** Begin Patch ... *** End Patch' blocks, strip only the patch body
    # before running shell command/Gate2 checks so patch content doesn't false-trigger while trailing shell commands are still guarded!
    shell_cmd = "" if is_native_patch_tool else PATCH_BLOCK_RX.sub("", cmd)
    if shell_cmd:
        hit = check_command(shell_cmd, cwd)
        if hit:
            return deny(p, *hit)
    if fp and tool_name in WRITE_TOOLS:
        hit = check_file_lock(fp, cwd)
        if hit:
            return deny(p, *hit)
    for pf in patch_files:
        hit = check_file_lock(pf, cwd)
        if hit:
            return deny(p, *hit)
    if shell_cmd:
        rc = check_gate2(p, shell_cmd, cwd)
        if rc is not None:
            return rc
    return 0


# ---------------------------------------------------------------------------- pre-invocation (adaptive model routing + Gemini anti-hallucination guard)
def cmd_pre_invocation() -> int:
    """AGY PreInvocation Hook：
    1. 按真实模型能力与当前需求自适应切模型（Opus 5.5 专职 UI，Gemini 4 Carbon/Neon/Hydrogen/3.8 Flash 分级承接）；
    2. 仅在 3 个高幻觉时刻对 Gemini 精准注入轻量防幻觉铁律（平时零注入不占上下文）：
       a) 刚发生 AGY 自动压缩（compaction_count 递增）→ 强制重读关键文件与 progress.md，禁止凭压缩摘要脑补；
       b) 上下文跨过 32% 高水位（每个压缩周期仅提示一次）→ 提醒重调研走只读子 agent 减胖 + 先查后说；
       c) 切换模型时顺带附上该模型的真实能力定位，防止再搞混 Hydrogen/Carbon/Argon。
    """
    p = _payload()
    conv_id = str(p.get("conversationId") or p.get("session_id") or "").strip()
    user_input = str(p.get("lastUserInput") or "").strip()
    telem_dir = os.path.join(STATE_ROOT, "telemetry")
    # Record activity before deduplication, including repeated one-word replies. Never store the text.
    if user_input:
        handle = os.environ.get("ORCA_TERMINAL_HANDLE")
        try:
            if not handle and re.fullmatch(r"[\w.-]+", conv_id):
                with open(os.path.join(telem_dir, f"agy-{conv_id}.json")) as f:
                    handle = json.load(f).get("orca_terminal_handle")
            if handle and re.fullmatch(r"[\w.-]+", handle):
                os.makedirs(telem_dir, mode=0o700, exist_ok=True)
                with open(os.path.join(telem_dir, f".last-input-{handle}"), "w"):
                    pass
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    if os.environ.get("AGENT_OPS_ADAPTIVE_MODEL", "1") == "0":
        print("{}")
        return 0
    if not conv_id or not user_input:
        print("{}")
        return 0

    try:
        import config as _cfg_mod  # type: ignore
    except Exception:
        print("{}")
        return 0

    os.makedirs(telem_dir, mode=0o700, exist_ok=True)
    state_file = os.path.join(telem_dir, f".adaptive-last-{conv_id}.json")
    t_file = os.path.join(telem_dir, f"agy-{conv_id}.json")

    input_hash = hashlib.sha1(user_input.encode("utf-8", "replace")).hexdigest()[:16]
    prev_state: Dict[str, Any] = {}
    if os.path.isfile(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                prev_state = json.load(f)
        except Exception:
            prev_state = {}

    # 同一条用户输入只评估/切换一次，防止调用 swarm(action="model") 续跑后重复注入
    if prev_state.get("last_user_input_hash") == input_hash:
        print("{}")
        return 0

    cur_model = str(prev_state.get("current_model") or "")
    cur_effort = ""
    compaction_count = 0
    ctx_pct = 0.0
    td: Dict[str, Any] = {}
    seat_id = os.environ.get("AGENT_OPS_SEAT", "").strip()
    if os.path.isfile(t_file):
        try:
            with open(t_file, "r", encoding="utf-8") as f:
                td = json.load(f)
            cur_model = str(td.get("adaptive_current_model") or td.get("model_id") or td.get("model") or cur_model)
            cur_effort = str(td.get("effort") or "")
            compaction_count = int(td.get("compaction_count") or 0)
            ctx_pct = float(td.get("ctx_pct") or 0.0)
            seat_id = seat_id or str(td.get("seat_id") or "")
        except Exception:
            td = {}
    if not cur_model:
        cur_model = str(p.get("modelName") or "")

    norm_cur = _cfg_mod.normalize_agy_model_id(cur_model, cur_effort)
    route = _cfg_mod.classify_adaptive_model(
        user_input,
        current_model=norm_cur or cur_model,
        ctx_pct=ctx_pct,
        seat_id=seat_id,
    )
    target = str(route.get("target_model") or "")
    disp = str(route.get("display_name") or target)
    cat = str(route.get("category") or "")
    cap_note = str(route.get("capability_note") or "")
    should_switch = bool(route.get("should_switch") and target)
    delegate_ui = bool(route.get("delegate_ui_to_opus"))
    delegate_reason = str(route.get("delegate_reason") or "")
    delegate_codex = bool(route.get("delegate_to_codex"))
    codex_reason = str(route.get("codex_delegate_reason") or "")
    codex_preset = str(route.get("codex_recommended_preset") or "codex-research")
    effective_model = target if (should_switch and os.environ.get("AGENT_OPS_ALLOW_SWARM_MODEL_SWITCH", "0") == "1") else (norm_cur or target)

    prev_comp = int(prev_state.get("last_compaction_count") or 0)
    warned_hw_comp = prev_state.get("high_watermark_warned_comp")
    hw_threshold = float(getattr(_cfg_mod, "GEMINI_HIGH_WATERMARK_PCT", 60.0))
    cp_threshold = float(getattr(_cfg_mod, "AGY_CHECKPOINT_PCT", 70.0))
    compact_label = str(getattr(_cfg_mod, "AGY_AUTO_COMPACT_OVERRIDE", "85%") or "85%")
    if "auto_compact_override" in td and not str(td.get("auto_compact_override") or "").strip():
        hw_threshold, cp_threshold, compact_label = 32.0, 38.0, "~48.8%"
    elif str(td.get("auto_compact_override") or "").strip():
        compact_label = str(td.get("auto_compact_override")).strip()
    is_gem = bool(_cfg_mod.is_gemini_model(effective_model)) if hasattr(_cfg_mod, "is_gemini_model") else ("gemini" in effective_model)

    just_compacted = compaction_count > prev_comp and compaction_count >= 1
    hit_high_watermark = (
        is_gem
        and ctx_pct >= hw_threshold
        and warned_hw_comp != compaction_count
        and not just_compacted
    )

    notices: List[str] = []
    # 普通独立 Orca 单窗口不是 /swarm 成员，调用 swarm(action="model") 必报 `no swarm member named ""`。
    # 仅在显式开启 AGENT_OPS_ALLOW_SWARM_MODEL_SWITCH=1（确认处于 /swarm 会话）时才下发 swarm 热切指令；
    # 普通单窗口只做真正有效的动作：UI/工程分流引导、明确点名/极限 Carbon 时的轻量人工 /model 或分席提示（零无效工具调用）。
    allow_swarm_switch = os.environ.get("AGENT_OPS_ALLOW_SWARM_MODEL_SWITCH", "0") == "1"
    if should_switch and allow_swarm_switch:
        cur_disp = _cfg_mod.MODEL_DISPLAY_NAMES.get(norm_cur, norm_cur or "当前默认")
        cap_suffix = f"（定位：{cap_note}）" if cap_note else ""
        gem_tip = "；引用文件路径/行号/参数/模型档位前必须实读实跑核对，未查证须标 `未验证`" if is_gem else ""
        notices.append(
            f"⚡ [agent-ops 自适应模型路由·Swarm 热切] 识别到本轮需求属于【{cat}】"
            f"（当前：`{cur_disp}` → 目标：`{disp}` / `{target}`{cap_suffix}）。"
            f"请在本轮第一步立即调用 `swarm(action=\"model\", model=\"{target}\")` 无损切至 `{target}`，"
            f"生效后在回复首行注明 `*(⚡ 已按需求自适应切换至 {disp})*`{gem_tip}。"
        )
    elif should_switch and not delegate_ui:
        # 普通独立单窗口：绝不催促调用会报错的 swarm(action="model")；仅在跨池/极限档/显式点名时给一行建议提示
        is_explicit = cat.startswith("用户指定")
        is_major_mismatch = (
            target == "claude-opus-5-5-high"
            or target == "gemini-4-carbon-high"
            or (norm_cur.startswith("claude-") and not target.startswith("claude-"))
        )
        if is_explicit or is_major_mismatch:
            cur_disp = _cfg_mod.MODEL_DISPLAY_NAMES.get(norm_cur, norm_cur or "当前模型")
            notices.append(
                f"💡 [agent-ops 模型提示] 本轮需求偏向【{cat}】（建议：`{disp}`，当前：`{cur_disp}`）。"
                "普通单窗口不可调用 `swarm(action=\"model\")`（非 /swarm 会话必报错）；"
                "请直接用当前模型响应，或在回复末尾用一句话提醒用户可手动 `/model` 切换或委派给对应常驻席位。"
            )
    if delegate_ui:
        notices.append(
            f"🎨 [UI/工程分流保护] 检测到本需求涉及 UI/HTML 原型，但{delegate_reason}；"
            f"为避免在重上下文工程窗原地切 Claude Opus 5.5 引发冷缓存重读浪费周额度，本窗继续使用 `{disp}` 完成逻辑/Schema 与精炼 `ui-brief.md`（模块、字段、脱敏样例、交互状态），"
            "纯 UI 设计稿 / `prototype.html` 交由独立 0% 上下文的【设计席（Claude Opus 5.5 High）】产出或供用户直接对话微调（可用 `ops.py seat spawn --preset design` 拉起常驻设计席）。"
        )
    if delegate_codex:
        notices.append(
            f"⚙️ [Codex 协同分流] {codex_reason}；"
            f"可用 `ops.py seat spawn --preset {codex_preset}` 或 `ops.py seat route --role writer --repo <repo> --task-kind <kind> --pair` 自动分配给 Codex (`gpt-6.2-sol`)，"
            "执行产出通过 `review.py cmd --provider auto --author-family codex` 自动切 AGY Gemini 做异构独立审查。"
        )
    if just_compacted:
        notices.append(
            f"🛡️ [压后防失忆校验] 检测到本窗口刚触发 AGY 自动压缩（累计 {compaction_count} 次），历史工具输出与行号已被摘要化。"
            "本轮引用任何文件路径/行号/配置值/模型档位/分支 SHA 或旧结论前，必须重新实读文件或实跑命令核对（优先核对 `progress.md`），"
            "严禁凭压缩摘要脑补；未核实信息必须标 `未验证`。"
        )
    elif hit_high_watermark:
        notices.append(
            f"🛡️ [高水位防幻觉与上下文减胖] 当前上下文已达 {ctx_pct:.0f}%（接近 {compact_label} 自动压缩线）。"
            "大范围搜代码/读多文件请优先委派 `research` 只读子 agent 避免脏日志灌爆主窗；"
            f"所有路径/参数/测试结果必须实证，未查证须标 `未验证`，临近 {cp_threshold:.0f}% 请写 4 栏硬事实交接卡至 `progress.md`。"
        )

    now = time.time()
    new_hw_comp = compaction_count if (hit_high_watermark or warned_hw_comp == compaction_count) else None
    try:
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "last_user_input_hash": input_hash,
                    "current_model": effective_model,
                    "previous_model": norm_cur,
                    "category": cat,
                    "switched": should_switch,
                    "last_compaction_count": compaction_count,
                    "high_watermark_warned_comp": new_hw_comp,
                    "ts": now,
                },
                f,
                ensure_ascii=False,
            )
    except OSError:
        pass

    if not notices:
        print("{}")
        return 0

    print(
        json.dumps(
            {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": "\n".join(notices),
                        }
                    }
                ]
            },
            ensure_ascii=False,
        )
    )
    return 0


def main(argv: List[str]) -> int:
    global _FORCED_HOST
    args = list(argv[1:])
    mode = ""
    i = 0
    while i < len(args):
        if args[i] == "--host" and i + 1 < len(args):
            _FORCED_HOST = args[i + 1].strip().lower()
            i += 2
        elif args[i].startswith("--host="):
            _FORCED_HOST = args[i].split("=", 1)[1].strip().lower()
            i += 1
        elif not mode:
            mode = args[i]
            i += 1
        else:
            i += 1
    if mode not in ("pre-tool", "stop", "pre-invocation"):
        print("usage: guards.py pre-tool|stop|pre-invocation [--host agy|claude|codex]", file=sys.stderr)
        return 0
    try:
        if mode == "pre-tool":
            return cmd_pre_tool()
        if mode == "pre-invocation":
            return cmd_pre_invocation()
        return cmd_stop()
    except Exception as e:
        print(f"[agent-ops guard] internal error, fail-open: {type(e).__name__}: {e}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
