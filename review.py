#!/usr/bin/env python3
"""agent-ops 独立只读评审封装：默认 Codex `gpt-6.2-sol`，三态 PASS / FAIL / UNUSABLE。

子命令：
  classify-output --rc N --timeout 0|1 --output-file F --log-file L
      → stdout JSON {"state","reason","must_fix"}；rc 0=PASS 1=FAIL 3=UNUSABLE
  cmd --mode plan|gate --worktree WT --task-dir DIR [--effort high|xhigh|max|ultra|persistent] [--model gpt-6.2-sol]
      [--pack PACK.md] [--base SHA] [--section 节名] [--gate N] [--round N] [--out-name NAME]
      [--project <id>] [--task-id ID] [--epoch N] [--dry-run]
  route --role pre_review|gate_review|writer|controller --tier S|M|L
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime
import fcntl
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import config  # type: ignore
    DEFAULT_MODEL = config.DEFAULT_CODEX_MODEL
    ALLOWED_MODELS = list(config.MODEL_POOLS["codex_cli"]["models"])
except Exception:
    config = None
    DEFAULT_MODEL = "gpt-6.3-astra"
    ALLOWED_MODELS = [DEFAULT_MODEL]

try:
    import store as _store_mod  # type: ignore
except Exception:
    _store_mod = None

WORKSPACE_ROOT = os.environ.get("AGENT_OPS_WORKSPACE", os.getcwd())
REVIEW_SCOPE = os.environ.get(
    "AGENT_OPS_REVIEW_SCOPE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "review-scope.sh"),
)
MARKER_HEAD, MARKER_TAIL = "<!-- agent-ops-review-v1 ", " -->"
MARKER_RX = re.compile(r"^<!-- agent-ops-review-v1 \{.*\} -->$", re.M)
QUOTA_RX = re.compile(
    r"usage limit|quota (?:exceeded|reached)|resource_exhausted|rate limit|rate_limit|insufficient_quota|too many requests"
    r"|(?:http(?:/\d(?:\.\d)?)?\s+|status(?:[\s_]+code)?[:=\s]+)429\b",
    re.I,
)
CLI_ERR_LINE_RX = re.compile(
    r"^\s*(?:\d{4}-\d{2}-\d{2}\S*\s+)?(?:(?:stream|api|http|request)\s+)?(?:error|fatal)\b",
    re.I,
)
# 只认明确的顶层结论行（排除“子审小结”、“单元测试 PASS”等局部描述）
VERDICT_LINE_RX = re.compile(
    r"^\s*(?:#+\s*)?(?:1[\.\、\s]+)?(?:结论|评审结论|最终结论|verdict|Verdict|VERDICT)\s*(?:[:：]|\*\*)?\s*\**(PASS|FAIL)\**\b",
    re.M,
)
RC = {"PASS": 0, "FAIL": 1, "UNUSABLE": 3}
REQUIRED_MARKER_KEYS = (
    "gate", "round", "repo", "scope_sha", "verdict", "must_fix", "reviewer", "reviewed_at", "artifact",
)


# ---------------------------------------------------------------------------- classify
def _read(path: Optional[str]) -> str:
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def parse_marker(text: str) -> Optional[Dict[str, Any]]:
    found = MARKER_RX.findall(text)
    if not found:
        return None
    try:
        rec = json.loads(found[-1][len(MARKER_HEAD) : -len(MARKER_TAIL)])
        return rec if isinstance(rec, dict) else None
    except Exception:
        return None


def validate_marker(
    rec: Dict[str, Any],
    expected_gate: Optional[int] = None,
    expected_round: Optional[int] = None,
    expected_repo: Optional[str] = None,
    expected_sha: Optional[str] = None,
    expected_art: Optional[str] = None,
) -> Optional[str]:
    """完整校验 9 字段 agent-ops-review-v1 marker，返回 None 表示合法，否则返回不合法原因。"""
    for k in REQUIRED_MARKER_KEYS:
        if k not in rec:
            return f"marker 缺少必填字段 `{k}`"
    gate, rnd, mf = rec.get("gate"), rec.get("round"), rec.get("must_fix")
    if not isinstance(gate, int) or isinstance(gate, bool) or gate < 1:
        return "marker `gate` 必须为正整数"
    if not isinstance(rnd, int) or isinstance(rnd, bool) or rnd < 1 or rnd > 2:
        return "marker `round` 必须为 1 或 2"
    if not isinstance(mf, int) or isinstance(mf, bool) or mf < 0:
        return "marker `must_fix` 必须为非负整数"
    verdict = rec.get("verdict")
    if verdict not in ("PASS", "FAIL"):
        return "marker `verdict` 必须为 PASS 或 FAIL"
    repo = rec.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        return "marker `repo` 不能为空"
    sha = rec.get("scope_sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        return "marker `scope_sha` 必须为 64 位小写十六进制"
    reviewer = rec.get("reviewer")
    if not isinstance(reviewer, str) or not reviewer.strip():
        return "marker `reviewer` 不能为空"
    reviewed_at = rec.get("reviewed_at")
    if not isinstance(reviewed_at, str) or not reviewed_at.strip():
        return "marker `reviewed_at` 不能为空"
    art = rec.get("artifact")
    if (
        not isinstance(art, str)
        or not art.strip()
        or "/" in art
        or "\\" in art
        or art == "review-ledger.md"
    ):
        return "marker `artifact` 必须为合法报告文件名且不能为 review-ledger.md"
    if expected_gate is not None and gate != expected_gate:
        return f"marker `gate` ({gate}) 与本轮参数 ({expected_gate}) 不符"
    if expected_round is not None and rnd != expected_round:
        return f"marker `round` ({rnd}) 与本轮参数 ({expected_round}) 不符"
    if expected_repo is not None and repo != expected_repo:
        return f"marker `repo` ({repo}) 与本轮 scope ({expected_repo}) 不符"
    if expected_sha is not None and sha != expected_sha:
        return f"marker `scope_sha` 与本轮 scope 不符"
    if expected_art is not None and art != expected_art:
        return f"marker `artifact` ({art}) 与本轮参数 ({expected_art}) 不符"
    return None


def classify(rc: int, timeout: bool, output: str, log: str, require_marker: bool = False) -> Dict[str, Any]:
    def unusable(why: str) -> Dict[str, Any]:
        return {"state": "UNUSABLE", "reason": why, "must_fix": None}

    if timeout:
        return unusable("评审超时（不计入 2 轮上限，不落 marker）")
    failed = rc != 0 or not output.strip()
    scan = log if failed else "\n".join(
        l for l in log.splitlines()
        if not re.match(r"^\s*\d+\t", l) and CLI_ERR_LINE_RX.search(l)
    )
    m = QUOTA_RX.search(scan)
    if m:
        return unusable(f"额度 / 限流：日志命中 `{m.group(0)}`（不计入 2 轮上限）")
    if rc != 0:
        return unusable(f"评审进程非零退出 rc={rc}（不计入 2 轮上限，不落 marker）")
    if not output.strip():
        return unusable("评审产出为空")
    has_marker_tag = "<!-- agent-ops-review-v1" in output
    rec = parse_marker(output)
    if rec is not None or has_marker_tag or require_marker:
        if rec is None:
            return unusable("marker JSON 语法畸形或缺失")
        err = validate_marker(rec)
        if err:
            return unusable(f"marker 校验失败：{err}")
        mf = int(rec["must_fix"])
        state = "PASS" if rec["verdict"] == "PASS" and mf == 0 else "FAIL"
        return {"state": state, "reason": f"marker verdict={rec['verdict']} must_fix={mf}", "must_fix": mf}
    vl = VERDICT_LINE_RX.search(output)
    if vl:
        return {"state": vl.group(1), "reason": f"结论行：{vl.group(0).strip()[:80]}", "must_fix": None}
    return unusable("产出里找不到明确的顶层结论行或合法 9 字段 marker（可能只回了子审小结）")


def _marker_dedupe_key(rec: Optional[Dict[str, Any]]) -> Optional[Tuple[Any, ...]]:
    if not isinstance(rec, dict):
        return None
    return (
        rec.get("gate"),
        rec.get("round"),
        rec.get("repo"),
        rec.get("scope_sha"),
        rec.get("verdict"),
        rec.get("must_fix"),
        rec.get("reviewer"),
        rec.get("artifact"),
    )


def append_ledger_marker(
    ledger_path: str,
    mk: str,
    rec: Optional[Dict[str, Any]] = None,
) -> bool:
    """安全追加 review-ledger.md：排他锁 + 缺末尾换行自动补齐（防 --><!-- 粘连）+ 末条同轮去重。"""
    with _locked_ledger(ledger_path) as fd:
        return _append_locked_marker(fd, mk, rec)


@contextmanager
def _locked_ledger(ledger_path):
    os.makedirs(os.path.dirname(os.path.abspath(ledger_path)), exist_ok=True)
    fd = os.open(ledger_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _append_locked_marker(fd, mk, rec):
    with os.fdopen(fd, "r+b", closefd=False) as f:
        raw = f.read()
        needs_nl = len(raw) > 0 and not raw.endswith(b"\n")
        new_key = _marker_dedupe_key(rec if rec is not None else parse_marker(mk))
        if new_key is not None and raw:
            text = raw.decode("utf-8", errors="replace")
            # 兼容既有粘连行，提取台账末条合法 marker 做同轮去重
            last_rec = None
            for m in re.finditer(r"<!-- agent-ops-review-v1 \{[^\n]*?\} -->", text):
                parsed = parse_marker(m.group(0))
                if parsed is not None:
                    last_rec = parsed
            if last_rec is not None and _marker_dedupe_key(last_rec) == new_key:
                if needs_nl:
                    f.seek(0, os.SEEK_END)
                    f.write(b"\n")
                    f.flush()
                    os.fsync(fd)
                return False
        f.seek(0, os.SEEK_END)
        prefix = b"\n" if needs_nl else b""
        f.write(prefix + (mk.strip() + "\n").encode("utf-8"))
        f.flush()
        os.fsync(fd)
        return True


def cmd_classify(a: argparse.Namespace) -> int:
    res = classify(a.rc, bool(a.timeout), _read(a.output_file), _read(a.log_file))
    print(json.dumps(res, ensure_ascii=False))
    return RC[res["state"]]


# ---------------------------------------------------------------------------- scope / git
def scope(wt: str) -> Optional[Dict[str, Any]]:
    try:
        r = subprocess.run([REVIEW_SCOPE, wt], capture_output=True, text=True, timeout=30)
        rec = json.loads(r.stdout) if r.returncode == 0 else None
    except Exception:
        return None
    if (
        isinstance(rec, dict)
        and rec.get("version") == "rsv1"
        and rec.get("status") == "ok"
        and (rec.get("repo") or "").strip()
        and re.fullmatch(r"[0-9a-f]{64}", rec.get("scope_sha") or "")
    ):
        return rec
    return None


def _git(wt: str, *args: str) -> str:
    r = subprocess.run(["git", "-C", wt, *args], capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise ValueError(f"无法核验 git {args[0]}，拒绝用空 diff 签发")
    return r.stdout


def gate_diff(wt: str, base: str, pack: Optional[str]) -> str:
    parts: List[str] = [_git(wt, "diff", "--stat", f"{base}...HEAD"), _git(wt, "diff", f"{base}...HEAD")]
    if pack:
        parts.append(_read(pack))
    parts += [
        _git(wt, "diff", "--cached"),
        _git(wt, "diff"),
        _git(wt, "status", "--porcelain", "--untracked-files=all"),
    ]
    return "\n".join(parts)


def artifact_name(day: str, gate: int, rnd: int) -> str:
    return f"review-{day}" + (f"-g{gate}" if gate > 1 else "") + (f"-r{rnd}" if rnd > 1 else "") + ".md"


# ---------------------------------------------------------------------------- prompts
PTL = "重点排查过度工程、冗余抽象与与范围无关的改动"


def _format_exemptions_block(exemptions: Sequence[str]) -> str:
    items = [x.strip() for x in exemptions if x and x.strip()]
    if not items:
        return ""
    lines = "\n".join(f"- {x}" for x in items)
    return f"已拍板豁免与硬边界（⛔ 严禁重议、推翻或据此判 must_fix）：\n{lines}\n"


def plan_prompt(task_dir: str, section: str, rnd: int, exemptions: Sequence[str] = ()) -> str:
    ex_block = _format_exemptions_block(exemptions)
    return (
        f"你是独立方案审查者（零上下文、只读）。⛔ 不要假设作者的判断是对的；起点是「这份方案大概率有问题」。"
        f"最高优先级是需求被正确实现。本轮 = 第 {rnd} 轮（方案评审硬上限 1 个 gate / 最多 2 轮）。\n"
        f"审什么：{task_dir}/task.md 的「{section}」节；同目录已有 review-*.md 是前几轮评审（第 1 轮时没有，跳过闭合表），"
        f"逐条核是否闭合（CLOSED / PARTIAL / OPEN）。规则参考工作区 `{WORKSPACE_ROOT}/AGENTS.md`（若存在）。\n"
        f"{ex_block}"
        "怎么审：业务仓代码只用 git -C <主仓> show <ref>:<path> 读（ref 以方案写明的基线为准，未写明则用 origin/develop）；"
        "⛔ 不要 checkout、不要写文件；凡要联网的结论标「未复核」。现场核所有 file:line 与数字。用户已裁定的决策 ⛔ 不要重议。"
        "分级红线：must_fix 仅限架构错误、跨仓契约破坏、数据丢失/并发竞态风险或不可逆决策缺口；编码行级实现细节与措辞润色一律归 should_fix / suggestion，严禁拿细枝末节判 FAIL。"
        f"{PTL}。\n"
        "输出（中文）：1 结论 PASS / FAIL（任一 must_fix 即 FAIL）；2 前轮闭合表；3 must_fix / should_fix / suggestion"
        "（问题 + 证据 + 影响）；4 实际执行的命令、覆盖与未覆盖。\n"
    )


def gate_prompt(
    task_dir: str,
    s0: Dict[str, Any],
    gate: int,
    rnd: int,
    art: str,
    diff: str,
    pack: bool,
    reviewer_label: str = "codex",
    exemptions: Sequence[str] = (),
    r2_full_rescan: bool = False,
) -> str:
    stack = (
        "合流增量评审：下方包含完整 diff 与补充评审包，请自己 git show / git diff 核每个集成提交与冲突文件；"
        "报告开头写明覆盖与未覆盖。\n"
    ) if pack else ""
    ex_block = _format_exemptions_block(exemptions)
    r2_block = (
        f"第 {rnd} 轮聚焦约束（防滚雪球）：本轮只核验「前轮 must_fix 是否彻底闭合」以及「本轮增量改动是否引入新回归/新缺陷」；"
        "⛔ 严禁满仓重扫本轮未改动的既有旧文件再挖新静态边界来制造新 must_fix（顺带观察到的历史隐患一律归 should_fix / suggestion 留痕）。\n"
    ) if (rnd >= 2 and not r2_full_rescan) else ""
    ident = json.dumps(s0, ensure_ascii=False)
    return (
        "你是独立审查者。只看下面这份 diff 和仓库现状，不要假设作者的意图是对的。\n"
        f"参考工作区 `{WORKSPACE_ROOT}/AGENTS.md`（若存在）按独立评审工作流审查；本次是 controller-supplied scope "
        "模式：身份见下，⛔ 自己不跑 scope helper、不自算。⛔ 自己审完，不许再派给别的进程或子 agent。"
        "只读审席不持 cpu_heavy 租约，禁止重复跑全量单测或整仓静态分析，直接核验源码 diff、上下游调用链与写席 artifacts/*/report.md 绑定证据。"
        "未跟踪文件（porcelain 段 ?? 行）要逐个读正文。\n"
        f"改动意图与验收标准见 {task_dir}/task.md 里当前有效的方案节。\n{stack}{ex_block}{r2_block}"
        f"评审身份（照抄，⛔ 不许自己算）：{ident}\n"
        f"台账参数（controller 传入，⛔ 不许自己编）：gate={gate} round={rnd} artifact={art}\n"
        "分级红线：must_fix 仅限生产功能/逻辑错误、安全隐私漏洞、真实回归/未批准契约破坏或缺失核心路径验证；"
        "以下情形一律归 should_fix / suggestion，⛔ 严禁判 must_fix："
        "(a) 测试桩/视觉采样脚本写法美化、文档措辞微调、风格偏好；"
        "(b) 根因位于本 PR 范围外或已被明确要求 0 diff 保护的既有基线文件（且本 PR 未恶化该路径），请标注建议转独立小 PR；"
        "(c) 仅靠静态源码推演的极窄毫秒级跨链路交错（无数据丢失、无崩溃、无安全/隐私/权限风险，且有自然刷新/重试兜底），请注明触发概率与兜底机制归 should_fix。\n"
        f"输出：must_fix / should_fix / suggestion 三级，每条 file:line 证据；正确性自己审，{PTL}；报告写完整 64 位 scope_sha；"
        f"最后给「是否建议进入 Gate2」；末行恰一行 marker（9 字段，verdict 按 must_fix 定、reviewer=\"{reviewer_label}\"、"
        "reviewed_at ISO8601、repo/scope_sha 抄身份、artifact 填 basename）：\n"
        f'{MARKER_HEAD}{{"gate":{gate},"round":{rnd},"repo":"…","scope_sha":"<64hex>","verdict":"PASS","must_fix":0,'
        f'"reviewer":"{reviewer_label}","reviewed_at":"…","artifact":"{art}"}}{MARKER_TAIL}\n'
        "⛔ 身份 UNKNOWN 或台账参数缺任一 ⇒ 不产 marker，直接说「Gate2 不可声称」\n\n" + diff
    )


def select_fallback_model(author_family: str = "gemini", tier: str = "L") -> str:
    """Option B fallback when Codex (`gpt-6.2-sol`) exhausts quota: never touches Opus 5.5."""
    t = (tier or "L").upper()
    fam = (author_family or "gemini").lower()
    if config is not None and hasattr(config, "REVIEW_FALLBACK_ROUTING"):
        fam_map = config.REVIEW_FALLBACK_ROUTING.get(fam) or config.REVIEW_FALLBACK_ROUTING.get("gemini") or {}
        picked = fam_map.get(t) or fam_map.get("L")
        if picked:
            return str(picked)
    return {"L": "gemini-4-carbon-high", "M": "gemini-4-neon-xhigh", "S": "gemini-4-neon-xhigh"}.get(t, "gemini-4-carbon-high")


def codex_argv(model: str, effort: str, cwd: str, out_file: str) -> List[str]:
    return [
        "codex", "exec", "-m", model, "-c", f'model_reasoning_effort="{effort}"', "-C", cwd,
        "-s", "read-only", "--skip-git-repo-check", "--ephemeral", "--disable", "memories", "-o", out_file, "-",
    ]


def agy_argv(model: str, prompt: Optional[str] = None) -> List[str]:
    """Zero-context read-only AGY sandbox invocation for Codex-quota fallback or explicit AGY review."""
    argv = ["agy", "--sandbox", "--dangerously-skip-permissions", "--model", model, "--output-format", "text"]
    if prompt is not None:
        argv += ["-p", prompt]
    return argv


def run_codex(argv: List[str], prompt_file: str, log_file: str, timeout: int) -> Tuple[int, bool]:
    try:
        with open(prompt_file, encoding="utf-8") as fin, open(log_file, "w", encoding="utf-8") as flog:
            try:
                proc = subprocess.Popen(argv, stdin=fin, stdout=flog, stderr=subprocess.STDOUT)
            except OSError as exc:
                flog.write(f"error: failed to spawn codex: {exc}\n")
                return 127, False
            try:
                return proc.wait(timeout=timeout), False
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                return -9, True
    except OSError as exc:
        try:
            with open(log_file, "a", encoding="utf-8") as flog:
                flog.write(f"error: io failure launching review: {exc}\n")
        except OSError:
            pass
        return 127, False


def _agy_run_cwd(cwd: str) -> str:
    """Use WORKSPACE_ROOT when worktree sits inside it so `--sandbox` can read rules, task_dir, and worktree."""
    try:
        real_cwd = os.path.realpath(cwd)
        real_root = os.path.realpath(WORKSPACE_ROOT)
        if os.path.isdir(real_root) and (real_cwd == real_root or real_cwd.startswith(real_root + os.sep)):
            return real_root
    except OSError:
        pass
    return cwd


def run_agy(argv: List[str], prompt_file: str, out_file: str, log_file: str, cwd: str, timeout: int) -> Tuple[int, bool]:
    """Run zero-context read-only `agy --sandbox -p <prompt>`, writing stdout to `out_file` and stderr to `log_file`."""
    try:
        prompt_text = _read(prompt_file)
        if not prompt_text.strip():
            with open(log_file, "w", encoding="utf-8") as ferr:
                ferr.write("error: empty prompt file for agy review\n")
            return 2, False
        if len(prompt_text.encode("utf-8")) <= 96 * 1024:
            full_argv = list(argv) + ["-p", prompt_text]
        else:
            full_argv = list(argv) + [
                "-p",
                f"请严格只读地完整读取 `{prompt_file}` 中的全部评审指令与 diff，按其中全部要求完成独立审查并直接输出结果。",
            ]
        run_cwd = _agy_run_cwd(cwd)
        with open(out_file, "w", encoding="utf-8") as fout, open(log_file, "w", encoding="utf-8") as ferr:
            try:
                proc = subprocess.Popen(full_argv, stdin=subprocess.DEVNULL, stdout=fout, stderr=ferr, cwd=run_cwd)
            except OSError as exc:
                ferr.write(f"error: failed to spawn agy: {exc}\n")
                return 127, False
            try:
                return proc.wait(timeout=timeout), False
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                return -9, True
    except OSError as exc:
        try:
            with open(log_file, "a", encoding="utf-8") as ferr:
                ferr.write(f"error: io failure launching agy review: {exc}\n")
        except OSError:
            pass
        return 127, False


def _is_quota_failure(res: Dict[str, Any], log_text: str) -> bool:
    if res.get("state") != "UNUSABLE":
        return False
    return bool(QUOTA_RX.search(str(res.get("reason") or "")) or QUOTA_RX.search(log_text or ""))


# A bare 429, disk quota or a failed usage query cannot authorize a same-family review.
AGY_QUOTA = re.compile(
    r"^[ \t]*(?:error:[ \t]*)?(?:generating and executing: )?transport error "
    r"\(ResourceExhausted, HTTP 429\): (?P<signal>Individual quota reached)"
    r"(?:[.!](?: Please upgrade your subscription[^\n]*)?)?[ \t]*$", re.I | re.M)


def _observed_model(log):
    models = {line.partition(":")[2].strip() for line in log.splitlines()
              if line.lstrip().lower().startswith("model:")}
    if len(models) > 1 or "" in models:
        return "conflicting-model-identities"
    return next(iter(models), None)


@contextmanager
def _signing_epoch(a):
    if not a.task_id:
        yield
        return
    # Serialize the final epoch check and publication with AgentOps task updates.
    with _store_mod.Store(a.project)._tx() as conn:
        if not conn.execute("SELECT 1 FROM tasks WHERE task_id=? AND epoch=?", (a.task_id, a.epoch)).fetchone():
            raise ValueError("评审签发前任务代次已变化，不落台账")
        yield


def _check_task_epoch(project_id: str, task_id: Optional[str], expected_epoch: Optional[int]) -> Optional[str]:
    if not task_id and expected_epoch is None:
        return None
    if not task_id or expected_epoch is None or _store_mod is None:
        return "任务与代次需成对提供且存储可用"
    try:
        _store_mod.Store(project_id, read_only=True).assert_current_epoch(task_id, int(expected_epoch))
        return None
    except Exception as exc:
        return f"任务代次校验失败（{exc}）：旧代次评审作废，不落台账"


# ---------------------------------------------------------------------------- cmd
def cmd_cmd(a: argparse.Namespace) -> int:
    raw_provider = getattr(a, "provider", "auto") or "auto"
    author_family = (getattr(a, "author_family", "gemini") or "gemini").lower()
    allow_same_family = bool(getattr(a, "allow_same_family", False))
    fallback_mode = getattr(a, "fallback", "auto") or "auto"
    def _load_proj(pid: str) -> Dict[str, Any]:
        if config is None:
            return {}
        try:
            return config.load_project_config(pid)
        except (FileNotFoundError, ValueError, OSError):
            return {}

    if not a.project:
        a.project = os.environ.get("AGENT_OPS_PROJECT") or (config.DEFAULT_PROJECT_ID if config is not None else "default")
    project = _load_proj(a.project)
    policy = dict(project.get("review", {}))
    if not policy.get("cross_model_fallback_enabled", True):
        fallback_mode = "off"
    def limits(project=project):
        paths = [Path(a.task_dir) / "dispatch-policy.json"]
        if a.task_id and project.get("sot_dir"):
            if Path(a.task_id).name != a.task_id or a.task_id in (".", ".."):
                raise ValueError("无效任务 ID")
            paths.append(Path(project["sot_dir"]) / a.task_id / "dispatch-policy.json")
        return config.task_limits(a.task_config, *(path for path in paths if path.exists()),
                                  providers=a.exclude_provider, models=a.exclude_model)

    def check_policy(target, fallback):
        current = _load_proj(a.project)
        active = current.get("review", {})
        if fallback and (not active.get("cross_model_fallback_enabled", True)
                         or (policy.get("same_family_on_quota") is True and active.get("same_family_on_quota") is not True)):
            raise ValueError("项目已关闭评审回退")
        allowed = limits(current)
        if not all(config.model_allowed(m, allowed, review=True) for m in (requested_model, target)):
            raise ValueError("任务已禁用评审模型")

    inferred_tier = "L" if (a.effort in ("xhigh", "max", "ultra", "persistent") or a.mode == "plan") else "M"
    tier = (getattr(a, "tier", None) or inferred_tier).upper()
    effort = a.effort or ("xhigh" if tier == "L" else "high")
    if effort in ("low", "medium"):
        effort = "high"
    fallback_model = select_fallback_model(author_family, tier)

    # Bidirectional heterogeneous auto-pairing:
    # - AGY (gemini/claude) author -> Codex gpt-6.3-astra (L: xhigh; M/S: high)
    # - Codex author -> AGY Gemini (Carbon High for L / Neon XHigh for M/S; NEVER Hydrogen, NEVER Opus 5.5)
    if raw_provider == "auto":
        provider = "agy" if author_family == "codex" else "codex"
    else:
        provider = raw_provider

    if (provider, author_family) in (("codex", "codex"), ("agy", "gemini")) and not allow_same_family:
        print(
            json.dumps(
                {
                    "state": "UNUSABLE",
                    "reason": "禁止同源自审，使用 --provider auto 选择独立评审者",
                },
                ensure_ascii=False,
            )
        )
        return 3

    default_codex_for_tier = "gpt-6.3-astra" if tier == "L" else DEFAULT_MODEL
    model = a.model or (default_codex_for_tier if provider == "codex" else fallback_model)
    valid_agy = set(getattr(config, "VALID_AGY_MODELS", ())) if config is not None else set()
    if provider == "codex":
        if model not in ALLOWED_MODELS or model == "gpt-6-luna":
            print(
                json.dumps(
                    {"state": "UNUSABLE", "reason": f"Codex 评审模型固定 {ALLOWED_MODELS}；切换需用户新决定或改用 --provider agy"},
                    ensure_ascii=False,
                )
            )
            return 3
        supported = ((getattr(config, "MODEL_CAPABILITY_SPECS", {}) or {}).get(model) or {}).get("supported_efforts") or ()
        if supported and effort not in supported:
            print(
                json.dumps(
                    {"state": "UNUSABLE", "reason": f"模型 {model} 不支持 effort={effort}（允许：{', '.join(supported)}）"},
                    ensure_ascii=False,
                )
            )
            return 3
    else:
        if model not in ("gemini-4-carbon-high", "gemini-4-neon-xhigh"):
            print(
                json.dumps(
                    {"state": "UNUSABLE", "reason": f"禁止使用 `{model}` 审查代码：AGY 审查仅限 gemini-4-carbon-high / gemini-4-neon-xhigh"},
                    ensure_ascii=False,
                )
            )
            return 3
        if valid_agy and model not in valid_agy:
            print(
                json.dumps(
                    {"state": "UNUSABLE", "reason": f"AGY 评审模型 `{model}` 不在 VALID_AGY_MODELS 白名单内"},
                    ensure_ascii=False,
                )
            )
            return 3

    restrictions = limits()
    if not config.model_allowed(model, restrictions, review=True):
        raise ValueError(f"任务禁用评审模型 {model}")
    requested_model = model
    fallback_provider = "agy" if provider == "codex" else "codex"
    if provider == "agy":
        if not (policy.get("same_family_on_quota") is True and raw_provider == "auto" and author_family == "codex"):
            fallback_mode = "off"
        fallback_model = default_codex_for_tier
        effort = model.rsplit("-", 1)[-1]
    fallback_effort = ("xhigh" if tier == "L" else "high") if fallback_provider == "codex" else fallback_model.rsplit("-", 1)[-1]
    exhausted = config.exhausted_review_providers(policy)
    if fallback_provider in exhausted or not config.model_allowed(fallback_model, restrictions, review=True):
        fallback_mode = "off"
    fallback_reason = ""
    if provider in exhausted:
        if fallback_mode == "off":
            raise ValueError("首选评审池额度耗尽，回退已关闭、被禁用或同样耗尽")
        fallback_reason = f"{provider} 原生额度为零"
        provider, model, effort = fallback_provider, fallback_model, fallback_effort
    epoch_err = _check_task_epoch(a.project, a.task_id, a.epoch)
    if epoch_err:
        print(json.dumps({"state": "UNUSABLE", "reason": epoch_err, "must_fix": None}, ensure_ascii=False))
        return 3

    day = datetime.date.today().isoformat()
    task_dir = os.path.abspath(a.task_dir)
    wt = os.path.abspath(a.worktree)
    tmp = tempfile.mkdtemp(prefix=f"agent-ops-review-{a.mode}-")
    prompt_file, out_file, log_file = (os.path.join(tmp, n) for n in ("prompt.md", "out.md", f"{provider}.log"))

    s0: Optional[Dict[str, Any]] = None
    art = a.out_name or ""
    diff = ""
    exemptions = [x.strip() for x in (getattr(a, "exemption", None) or []) if x and x.strip()]
    r2_full_rescan = bool(getattr(a, "r2_full_rescan", False))
    r2_focused = (a.mode == "gate" and a.round >= 2 and not r2_full_rescan)
    reviewer_label = "codex" if provider == "codex" else f"agy:{model}"
    if a.mode == "gate":
        s0 = scope(wt)
        if s0 is None and not a.dry_run:
            print(json.dumps({"state": "UNUSABLE", "reason": f"scope 身份 UNKNOWN：{wt}"}, ensure_ascii=False))
            return 3
        art = a.out_name or artifact_name(day, a.gate, a.round)
        if s0:
            base = s0.get("merge_base")
            if not re.fullmatch(r"[0-9a-f]{40,64}", base or ""):
                raise ValueError("评审身份缺少 merge_base")
            if a.base and (a.base.startswith("-") or _git(wt, "merge-base", "HEAD", a.base).strip() != base):
                raise ValueError("指定基线与评审身份不一致")
            diff = gate_diff(wt, base, a.pack)
        else:
            diff = "未绑定 Git 范围的预览，不可签发。\n" + _read(a.pack)
        prompt = gate_prompt(
            task_dir,
            s0 or {"status": "UNKNOWN(dry-run)"},
            a.gate,
            a.round,
            art,
            diff,
            bool(a.pack),
            reviewer_label=reviewer_label,
            exemptions=exemptions,
            r2_full_rescan=r2_full_rescan,
        )
        cwd = wt
    else:
        art = a.out_name or f"review-{day}-plan-r{a.round}.md"
        prompt = plan_prompt(task_dir, a.section or "<被审节名>", a.round, exemptions=exemptions)
        cwd = WORKSPACE_ROOT
    with open(prompt_file, "w", encoding="utf-8") as f:
        f.write(prompt)
    argv = codex_argv(model, effort, cwd, out_file) if provider == "codex" else agy_argv(model)
    planned_reviewer_family = "codex" if provider == "codex" else ("claude" if model.startswith("claude-") else "gemini")
    fb_out = os.path.join(tmp, "out-fallback.md")
    fb_argv = (codex_argv(fallback_model, fallback_effort, cwd, fb_out)
               if fallback_provider == "codex" else agy_argv(fallback_model))
    info = {
        "mode": a.mode, "provider": provider, "model": model, "effort": effort, "tier": tier,
        "author_family": author_family, "heterogeneous": (planned_reviewer_family != author_family),
        "fallback_mode": fallback_mode,
        "fallback_model": fallback_model, "fallback_argv": fb_argv,
        "fallback_used": bool(fallback_reason), "fallback_reason": fallback_reason, "requested_model": requested_model,
        "argv": argv, "prompt_file": prompt_file,
        "output_file": out_file, "log_file": log_file, "artifact": art, "task_dir": task_dir,
        "scope": s0, "task_id": a.task_id, "epoch": a.epoch,
        "exemptions": exemptions, "r2_focused": r2_focused,
    }
    if a.dry_run:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    if a.mode == "plan" and not a.section:
        print(json.dumps({"state": "UNUSABLE", "reason": "plan 模式执行需 --section"}, ensure_ascii=False))
        return 3

    used_provider = provider
    used_model = model
    fallback_used = bool(fallback_reason)
    active_out = out_file
    active_log = log_file

    if a.mode == "gate" and a.task_id and _store_mod is not None:
        try:
            st = _store_mod.Store(a.project)
            task = st.get_task(a.task_id)
            if task and str(task.get("status") or "").lower() not in _store_mod.TERMINAL_RUN_STATUSES | {"archived"}:
                st.upsert_task(
                    a.task_id,
                    status="reviewing",
                    expected_epoch=a.epoch,
                    meta={
                        "phase": "heterogeneous_review" if info["heterogeneous"] else "independent_review",
                        "reviewer_actor": "AGY 席" if provider == "agy" else "Codex 席",
                    },
                )
        except Exception:
            pass

    if provider == "codex":
        rc, to = run_codex(argv, prompt_file, log_file, a.timeout)
    else:
        rc, to = run_agy(argv, prompt_file, out_file, log_file, cwd, a.timeout)
    output, log = _read(active_out), _read(active_log)
    res = classify(rc, to, output, log, require_marker=(a.mode == "gate"))
    retry_reason = ""
    if (not fallback_used and fallback_mode == "auto" and not to and res["state"] == "UNUSABLE"
            and _observed_model(log) in (None, model) and not (parse_marker(output) or VERDICT_LINE_RX.search(output))):
        if provider == "codex" and _is_quota_failure(res, log):
            retry_reason = f"codex {res['reason']}"
        elif provider == "agy" and rc != 0 and (hit := AGY_QUOTA.search(log)):
            retry_reason = f"AGY Gemini {hit['signal']}"
    if retry_reason:
        check_policy(fallback_model, True)
        if fallback_provider in config.exhausted_review_providers(policy):
            raise ValueError("回退评审池已无额度")
        epoch_err = _check_task_epoch(a.project, a.task_id, a.epoch)
        if epoch_err:
            raise ValueError(epoch_err)
        fallback_used = True
        fallback_reason = retry_reason
        used_provider = fallback_provider
        used_model = fallback_model
        reviewer_label = "codex" if used_provider == "codex" else f"agy:{used_model}"
        fb_prompt = os.path.join(tmp, "prompt-fallback.md")
        active_out = fb_out
        active_log = os.path.join(tmp, f"{used_provider}-fallback.log")
        if a.mode == "gate":
            p_text = gate_prompt(
                task_dir,
                s0 or {},
                a.gate,
                a.round,
                art,
                diff,
                bool(a.pack),
                reviewer_label=reviewer_label,
                exemptions=exemptions,
                r2_full_rescan=r2_full_rescan,
            )
        else:
            p_text = prompt
        with open(fb_prompt, "w", encoding="utf-8") as f:
            f.write(p_text)
        if used_provider == "codex":
            rc, to = run_codex(fb_argv, fb_prompt, active_log, a.timeout)
        else:
            rc, to = run_agy(fb_argv, fb_prompt, active_out, active_log, cwd, a.timeout)
        res = classify(rc, to, _read(active_out), _read(active_log), require_marker=(a.mode == "gate"))

    reviewer_family = "codex" if used_provider == "codex" else ("claude" if used_model.startswith("claude-") else "gemini")
    heterogeneous = reviewer_family != author_family
    res.update({
        "provider": used_provider,
        "model": used_model,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
        "heterogeneous": heterogeneous,
        "output_file": active_out,
        "log_file": active_log,
    })

    observed = _observed_model(_read(active_log))
    res.update(requested_model=requested_model, observed_model=observed or "unknown")
    if observed and observed != used_model:
        res.update(state="UNUSABLE", reason="评审模型与实际观测不一致", must_fix=None)
    if not config.model_allowed(used_model, limits(), review=True):
        res.update(state="UNUSABLE", reason="任务已禁用该评审模型", must_fix=None)
    post_epoch_err = _check_task_epoch(a.project, a.task_id, a.epoch)
    if post_epoch_err:
        res.update(state="UNUSABLE", reason=post_epoch_err, must_fix=None)

    rel_tag = "异构审查" if heterogeneous else "同族独立审查（零上下文只读）"
    fb_note = f"；回退原因：{fallback_reason}" if fallback_used else ""

    if res["state"] != "UNUSABLE" and a.mode == "gate":
        s1 = scope(wt)
        if not s1 or s1["scope_sha"] != s0["scope_sha"]:
            res.update(state="UNUSABLE", reason="scope_sha 前后不同：审查期间树在动，本轮作废重审")
        else:
            rec = parse_marker(_read(active_out))
            m_err = (
                "报告缺合法 marker"
                if rec is None
                else validate_marker(
                    rec,
                    expected_gate=a.gate,
                    expected_round=a.round,
                    expected_repo=s0["repo"],
                    expected_sha=s0["scope_sha"],
                    expected_art=art,
                )
            )
            if m_err:
                res.update(state="UNUSABLE", reason=f"{m_err}，不落台账")
            else:
                rec["verdict"] = res["state"]
                rec["reviewer"] = reviewer_label
                rec["reviewed_at"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
                mk = MARKER_HEAD + json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + MARKER_TAIL
                apath = os.path.join(task_dir, art)
                if used_provider == "codex":
                    model_line = next((l for l in _read(active_log).splitlines() if l.startswith("model:")), used_model)
                    rev_desc = f"Codex（`{model_line}`，codex exec -s read-only，{rel_tag}{fb_note}）"
                else:
                    rev_desc = f"AGY（`{used_model}`，agy -p --sandbox，{rel_tag}{fb_note}）"
                ex_header = (
                    "- 已拍板豁免：" + "；".join(exemptions) + "\n"
                    if exemptions
                    else ""
                )
                def check_signing():
                    if (scope(wt) or {}).get("scope_sha") != s0["scope_sha"]:
                        raise ValueError("等待签发时内容已变化，不落台账")
                    check_policy(used_model, fallback_used)

                ledger = os.path.join(task_dir, "review-ledger.md")
                # Preserve rejection before creating a first ledger. Never wait for it under the host lock.
                if not os.path.exists(ledger):
                    with _signing_epoch(a):
                        check_signing()
                with _locked_ledger(ledger) as fd, _signing_epoch(a):
                    check_signing()
                    if not os.path.samefile(fd, ledger):
                        raise ValueError("等待签发时台账已被替换，不落台账")
                    with open(apath, "a", encoding="utf-8") as f:
                        if f.tell() == 0:
                            f.write(f"# /self-review（{day}）\n")
                        f.write(
                            f"\n## {s0['repo']} · gate {a.gate} · round {a.round}\n\n- 审查者：{rev_desc}"
                            f" · 评审身份 `{json.dumps(s0, ensure_ascii=False)}`\n{ex_header}\n"
                        )
                        f.write(_read(active_out))
                    _append_locked_marker(fd, mk, rec)
                res.update(artifact=apath, marker=mk)
                if a.task_id and _store_mod is not None:
                    try:
                        st = _store_mod.Store(a.project)
                        task = st.get_task(a.task_id)
                        if task and str(task.get("status") or "").lower() not in _store_mod.TERMINAL_RUN_STATUSES | {"archived"}:
                            verdict = res["state"]
                            next_status = "waiting" if verdict == "PASS" else ("frozen_r2_fail" if a.round >= 2 else "running")
                            next_phase = "waiting_gate2" if verdict == "PASS" else ("frozen_r2_fail" if a.round >= 2 else "needs_fix")
                            st.upsert_task(
                                a.task_id,
                                status=next_status,
                                expected_epoch=a.epoch,
                                scope_sha=s0["scope_sha"],
                                meta={
                                    "review_verdict": verdict,
                                    "must_fix": res["must_fix"],
                                    "round": a.round,
                                    "gate": a.gate,
                                    "reviewer_actor": "AGY 席" if used_provider == "agy" else "Codex 席",
                                    "phase": next_phase,
                                },
                            )
                    except Exception:
                        pass
    elif res["state"] != "UNUSABLE":
        apath = os.path.join(task_dir, art)
        rev_desc = (
            f"Codex（`{used_model}`，codex exec -s read-only，{rel_tag}{fb_note}）"
            if used_provider == "codex"
            else f"AGY（`{used_model}`，agy -p --sandbox，{rel_tag}{fb_note}）"
        )
        ex_header = (
            "- 已拍板豁免：" + "；".join(exemptions) + "\n"
            if exemptions
            else ""
        )
        with _signing_epoch(a):
            check_policy(used_model, fallback_used)
            with open(apath, "w", encoding="utf-8") as f:
                f.write(
                    f"# 方案评审 r{a.round} · {a.section}（{day}）\n\n- 审查者：{rev_desc}\n{ex_header}\n---\n\n"
                )
                f.write(_read(active_out))
        res.update(artifact=apath)
    print(json.dumps(res, ensure_ascii=False))
    return RC[res["state"]]


def cmd_route(a: argparse.Namespace) -> int:
    if config is None:
        print(json.dumps({"error": "config.py 不可导入"}, ensure_ascii=False))
        return 3
    role = config.ROLE_MODEL_ROUTING.get(a.role) or {}
    cands = role.get(a.tier.upper()) or []
    print(
        json.dumps(
            {
                "role": a.role,
                "tier": a.tier.upper(),
                "candidates": cands,
                "pick": config.select_worker_model(a.role, a.tier, a.shard),
            },
            ensure_ascii=False,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="review.py", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="sub", required=True)
    c = sub.add_parser("classify-output")
    c.add_argument("--rc", type=int, required=True)
    c.add_argument("--timeout", type=int, choices=[0, 1], default=0)
    c.add_argument("--output-file", required=True)
    c.add_argument("--log-file", default="")
    c.set_defaults(func=cmd_classify)
    m = sub.add_parser("cmd")
    m.add_argument("--mode", choices=["plan", "gate"], required=True)
    m.add_argument("--worktree", required=True)
    m.add_argument("--task-dir", required=True)
    m.add_argument("--effort", choices=["medium", "high", "xhigh", "max", "ultra", "persistent"])
    m.add_argument("--provider", choices=["auto", "codex", "agy"], default="auto")
    m.add_argument("--model", default=None)
    m.add_argument("--tier", choices=["S", "M", "L"])
    m.add_argument("--author-family", choices=["gemini", "claude", "codex"], default="gemini")
    m.add_argument("--allow-same-family", action="store_true", help="explicitly permit same-family independent review")
    m.add_argument("--fallback", choices=["auto", "off"], default="auto")
    m.add_argument("--pack")
    m.add_argument("--base")
    m.add_argument("--section")
    m.add_argument("--gate", type=int, default=1)
    m.add_argument("--round", type=int, default=1)
    m.add_argument("--out-name")
    m.add_argument("--project", default=None)
    m.add_argument("--task-id", dest="task_id")
    m.add_argument("--epoch", type=int)
    m.add_argument("--task-config", default="")
    m.add_argument("--exclude-provider", action="append", default=[])
    m.add_argument("--exclude-model", action="append", default=[])
    m.add_argument(
        "--exemption",
        action="append",
        default=[],
        help="repeatable user-approved exemption/boundary that reviewer must honor without re-litigating",
    )
    m.add_argument(
        "--r2-full-rescan",
        action="store_true",
        help="disable default Round 2 incremental-focus constraint when a full rescan is explicitly wanted",
    )
    m.add_argument("--timeout", type=int, default=2700)
    m.add_argument("--dry-run", action="store_true")
    m.set_defaults(func=cmd_cmd)
    r = sub.add_parser("route")
    r.add_argument("--role", default="pre_review")
    r.add_argument("--tier", default="M")
    r.add_argument("--shard", type=int, default=0)
    r.set_defaults(func=cmd_route)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    a = build_parser().parse_args(argv)
    try:
        return a.func(a)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"state": "UNUSABLE", "reason": str(exc), "must_fix": None}, ensure_ascii=False))
        return 3


if __name__ == "__main__":
    sys.exit(main())
