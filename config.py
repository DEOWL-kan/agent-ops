"""Central configuration and multi-pool model routing for agent-ops.

Supports 4 orthogonal model quota pools calibrated against verified `agy models`
IDs and official model capabilities (preventing element-codename inversion):
1. AGY Gemini 4 Pool:
   - gemini-4-carbon-high: Flagship deepest reasoning (L-tier complex Flutter state machine/deadlock/audit; NO xhigh in AGY)
   - gemini-4-neon-xhigh / high: Core engineering, cross-module architecture/planning, multimodal workhorse (XHigh excels at long-chain planning & complex concurrency alongside Carbon High)
   - gemini-helium-xhigh / high / medium / low: New fast, high-efficiency workhorse (replaces Hydrogen/3.8 Flash; High matches Hydrogen top intelligence with >40% fewer output tokens, up to 2x faster coding turns)
   - gemini-4-hydrogen-high / medium / low: Legacy fast workhorse (retained in whitelist for backward compatibility)
   - gemini-pro-orchestrator-neon: Optional native Neon-planner + Hydrogen-executor pair
   - gemini-4-argon-*: Legacy early frontier model (same price tier as Carbon; retired from default routing)
2. AGY Built-in Claude Opus 5.5 Pool (UI/UX design ONLY — strictly Opus 5.5, no Sonnet):
   - claude-opus-5-5-high, claude-opus-5-5-medium
3. AGY Built-in GPT Pool:
   - gpt-oss-120b-medium
4. External Codex CLI Pool:
   - gpt-6.2-sol (heterogeneous gate reviewer + non-UI research/backend/test executor, paired bidirectionally with AGY Gemini)
"""
from __future__ import annotations

import fnmatch
import json
import os
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

AGENT_OPS_ROOT = Path(os.environ.get("AGENT_OPS_ROOT", Path(__file__).resolve().parent)).resolve()
PROJECTS_DIR = AGENT_OPS_ROOT / "projects"
STATE_ROOT = Path(os.environ.get("AGENT_OPS_STATE_DIR", os.path.expanduser("~/.local/state/agent-ops"))).resolve()
TELEMETRY_DIR = STATE_ROOT / "telemetry"
BOARD_HOST = "127.0.0.1"
BOARD_PORT = int(os.environ.get("AGENT_OPS_PORT", "18900"))
DEFAULT_PROJECT_ID = os.environ.get("AGENT_OPS_PROJECT", "default")

DEFAULT_CODEX_MODEL = "gpt-6.3-astra"
GOVERNANCE_CHECK_NAMES = frozenset(
    x.strip().lower()
    for x in os.environ.get("AGENT_OPS_GOVERNANCE_CHECKS", "").split(",")
    if x.strip()
)

# Unified AGY context-window watermarks (Plan B: AGY_CLI_AUTO_COMPACT_OVERRIDE=85% / ~891K)
AGY_AUTO_COMPACT_OVERRIDE = "85%"    # Exported into all spawned/rotated AGY seats via seats.py
AGY_AUTO_COMPACT_PCT = 85.0          # Native AGY auto-compaction ceiling under AGY_AUTO_COMPACT_OVERRIDE
AGY_CHECKPOINT_PCT = 70.0            # ~734K: write structured 4-block handoff checkpoint
AGY_ROTATE_PCT = 78.0                # ~818K: rotate cleanly before native 85% auto-compaction
AGY_POST_COMPACT_ROTATE_PCT = 68.0   # After 1st compaction, rotate before 2nd ("summary of summary")
AGY_MAX_COMPACTIONS = 2              # >=2 compactions always requires clean 0% rotation
GEMINI_HIGH_WATERMARK_PCT = 60.0     # Inject lightweight grounding reminder once above 60%
OPUS_INPLACE_MAX_CTX_PCT = 15.0      # Above ~150K on non-design seats, delegate UI to clean Opus seat instead of cold-cache switching

# Exact whitelist verified from `agy models` (prevents invalid IDs like non-existent `gemini-4-carbon-xhigh`)
VALID_AGY_MODELS: FrozenSet[str] = frozenset({
    "gemini-4-carbon-high",
    "gemini-4-carbon-medium",
    "gemini-4-carbon-low",
    "gemini-4-neon-xhigh",
    "gemini-4-neon-high",
    "gemini-4-neon-medium",
    "gemini-4-neon-low",
    "gemini-helium-xhigh",
    "gemini-helium-high",
    "gemini-helium-medium",
    "gemini-helium-low",
    "gemini-4-hydrogen-xhigh",
    "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-low",
    "gemini-4-argon-high",
    "gemini-4-argon-medium",
    "gemini-4-argon-low",
    "gemini-pro-orchestrator",
    "gemini-pro-orchestrator-neon",
    "gemini-pro-orchestrator-argon",
    "claude-opus-5-5-high",
    "claude-opus-5-5-medium",
    "claude-opus-5-5-low",
    "claude-sonnet-5-5-high",
    "claude-sonnet-5-5-medium",
    "claude-sonnet-5-5-low",
    "gpt-oss-120b-medium",
})

# Ground-truth capability manifest (SOT for all future sessions & routing checks)
MODEL_CAPABILITY_SPECS: Dict[str, Dict[str, Any]] = {
    "gemini-4-carbon": {
        "tier": "flagship_reasoning",
        "supported_efforts": ["low", "medium", "high"],  # NO xhigh in AGY
        "cost_tier": "premium",
        "best_for": "极限 L 档架构、跨仓全链路根因、并发死锁、安全/深度审计",
        "avoid_for": "日常杂活、简单调度、补单测（成本高且速度慢）",
    },
    "gemini-4-neon": {
        "tier": "core_engineering",
        "supported_efforts": ["low", "medium", "high", "xhigh"],
        "cost_tier": "mid_high",
        "best_for": "核心代码研发（High 日常主力）、跨模块架构/长链路重构/复杂并发方案（XHigh 与 Carbon High 互补）、产品规划、多模态看图看视频",
        "avoid_for": "纯机械改词/低耗时心跳巡检",
    },
    "gemini-helium": {
        "tier": "fast_workhorse",
        "supported_efforts": ["low", "medium", "high", "xhigh"],
        "cost_tier": "low",
        "best_for": "S 档文案/局部样式/机械小改（Low/Medium）、高频单模块 M 档开发/补单测/文档脚本/快修（High/XHigh）、并行子代理与 Orchestrator 执行器（全面替代 Hydrogen，省 >40% 输出 token）",
        "avoid_for": "根因不明的极限 L 档复杂架构、跨仓死锁排查与 L 档异构终审（禁止倒挂）",
    },
    "gemini-4-hydrogen": {
        "tier": "fast_workhorse",
        "supported_efforts": ["low", "medium", "high", "xhigh"],
        "cost_tier": "low",
        "best_for": "S 档文案/局部样式/机械小改（Low/Medium，承接已下线的 3.8 Flash）、M 档单模块开发/补单测/文档脚本（High）、总控席位调度巡检、常规运营文案",
        "avoid_for": "根因不明的极限 L 档复杂架构与跨仓死锁排查（禁止倒挂）",
    },
    "gemini-4-argon": {
        "tier": "legacy_frontier",
        "supported_efforts": ["low", "medium", "high"],  # NO xhigh in AGY
        "cost_tier": "premium",
        "best_for": "仅保留用户口头显式指定兼容",
        "avoid_for": "默认路由与高速调度（早期重推理模型，定价同 Carbon，已被 Carbon+Neon 覆盖）",
    },
    "gemini-pro-orchestrator-neon": {
        "tier": "native_orchestrator",
        "supported_efforts": ["high"],
        "cost_tier": "hybrid",
        "best_for": "方案已过 Gate1 定稿的大批量多文件实现（Neon 规划 + Hydrogen 执行）",
        "avoid_for": "总控短对话交互与根因不明的开放排查",
    },
    "gemini-3.8-flash": {
        "tier": "ultra_fast_utility",
        "supported_efforts": ["low", "medium", "high"],
        "cost_tier": "ultra_low",
        "best_for": "S 档轻量机械小改、格式化、改错别字、查路径（默认 low 避免空烧思考 Token）",
        "avoid_for": "复杂逻辑推理；简单文本任务不要开 high",
    },
    "claude-opus-5-5": {
        "tier": "ui_design_specialist",
        "supported_efforts": ["low", "medium", "high"],
        "cost_tier": "premium",
        "best_for": "UI/UX 视觉设计、HTML 原型、去 AI 味精修、配色排版（UI 专职，仅用 Opus）",
        "avoid_for": "非 UI 后端/常规开发/调度巡检（保护周额度）",
    },
    "gpt-oss-120b": {
        "tier": "orthogonal_fallback",
        "supported_efforts": ["medium"],
        "cost_tier": "low",
        "best_for": "独立池 S 档兜底与异构预审备选",
        "avoid_for": "重度 L 档架构设计",
    },
    "gpt-6.3-astra": {
        "tier": "codex_flagship_reasoning",
        "supported_efforts": ["high", "xhigh", "max", "ultra", "persistent"],
        "cost_tier": "external_codex",
        "best_for": "交互原型、跨仓根因分析、复杂状态机与后端、L 档异构终审（high 及以上全部 effort 可用）",
        "avoid_for": "高频巡检与同源自审",
    },
    "gpt-6.2-astra": {
        "tier": "codex_flagship_reasoning",
        "supported_efforts": ["high", "xhigh"],
        "cost_tier": "external_codex",
        "best_for": "L 档高危并发/状态机/协议/同步/DB迁移/支付认证写码、根因深诊、L 档异构 Gate 审查",
        "avoid_for": "轻型只读巡检 Bot（用 gpt-6-luna）、同源自审（Codex 写必由 AGY Carbon High / Neon XHigh 审）",
    },
    "gpt-6.2-sol": {
        "tier": "codex_engineering_and_review",
        "supported_efforts": ["high", "xhigh"],
        "cost_tier": "external_codex",
        "best_for": "M/S 档常规写码、小 PR 拆分移植、单测与变异测试、后端逻辑、M/S 常规审与 R2 增量复审（high 起步，必要 xhigh）",
        "avoid_for": "UI/UX 视觉设计与截图审美、高频日常聊天总控调度、同源自审（Codex 写必由 AGY Carbon High / Neon XHigh 审）",
    },
    "gpt-6-luna": {
        "tier": "codex_light_bot",
        "supported_efforts": ["low", "medium", "high"],
        "cost_tier": "external_codex_low",
        "best_for": "高频轻量只读 Bot（pr-scout PR 盯盘、bot:监督 席位/租约/磁盘健康巡检、日志摘录与早报汇总）",
        "avoid_for": "L 档架构设计与 Gate 独立深度审查（评审仍用 gpt-6.2-sol xhigh）",
    },
}

# Multi-pool routing table across AGY Swarm & CLI hosts
MODEL_POOLS: Dict[str, Dict[str, Any]] = {
    "agy_gemini": {
        "label": "AGY Gemini 4 实战池 (Carbon/Neon/Helium/Hydrogen)",
        "provider": "agy",
        "models": [
            "gemini-4-carbon-high",
            "gemini-4-neon-xhigh",
            "gemini-4-neon-high",
            "gemini-helium-xhigh",
            "gemini-helium-high",
            "gemini-helium-medium",
            "gemini-helium-low",
            "gemini-4-hydrogen-high",
            "gemini-4-hydrogen-medium",
            "gemini-4-hydrogen-low",
            "gemini-pro-orchestrator-neon",
        ],
    },
    "agy_claude": {
        "label": "AGY Claude Opus 5.5 池 (UI设计专职·只用Opus)",
        "provider": "agy",
        "models": [
            "claude-opus-5-5-high",
            "claude-opus-5-5-medium",
        ],
    },
    "agy_gpt": {
        "label": "AGY GPT-OSS 池",
        "provider": "agy",
        "models": [
            "gpt-oss-120b-medium",
        ],
    },
    "codex_cli": {
        "label": "Codex 池 (gpt-6.3-astra / gpt-6.2-astra / gpt-6.2-sol / gpt-6-luna)",
        "provider": "codex",
        "models": [
            "gpt-6.3-astra",
            "gpt-6.2-astra",
            "gpt-6.2-sol",
            "gpt-6-luna",
        ],
    },
}

# Role + Tier -> Ordered candidate models across the 4 pools
# Policy:
# - Claude Opus 5.5 ONLY for UI/UX design & visual prototyping (no Sonnet, no non-UI spend).
# - Gemini 4 Carbon (High) for hardest L-tier reasoning; Neon (XHigh/High) for core engineering & multimodal;
#   Hydrogen (High/Medium/Low) for M-tier single-module coding, ops & fast dispatch; 3.8 Flash (Low) for S-tier mechanical edits.
# - Argon is retired from default routing; Codex gpt-6.2-sol remains primary heterogeneous gate reviewer.
ROLE_MODEL_ROUTING: Dict[str, Dict[str, List[Dict[str, str]]]] = {
    "bot": {t: [{"pool": "codex_cli", "model": "gpt-6-luna", "effort": "low"}] for t in ("S", "M", "L")},
    "design": {
        "L": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "high"},
            {"pool": "agy_claude", "model": "claude-opus-5-5-high", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
        "M": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "high"},
            {"pool": "agy_claude", "model": "claude-opus-5-5-high", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
        "S": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "high"},
            {"pool": "agy_claude", "model": "claude-opus-5-5-high", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
    },
    "controller": {
        "L": [
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
            {"pool": "agy_gemini", "model": "gemini-4-carbon-high", "effort": "high"},
        ],
        "M": [
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
            {"pool": "agy_gemini", "model": "gemini-4-carbon-high", "effort": "high"},
        ],
        "S": [
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
            {"pool": "agy_gemini", "model": "gemini-4-carbon-high", "effort": "high"},
        ],
    },
    "writer": {
        "L": [
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
            {"pool": "agy_gemini", "model": "gemini-4-carbon-high", "effort": "high"},
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "xhigh"},
        ],
        "M": [
            {"pool": "agy_gemini", "model": "gemini-4-neon-high", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
            {"pool": "agy_gemini", "model": "gemini-helium-xhigh", "effort": "xhigh"},
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "high"},
        ],
        "S": [
            {"pool": "agy_gemini", "model": "gemini-helium-high", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-hydrogen-high", "effort": "high"},
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "high"},
        ],
    },
    "pre_review": {
        "L": [
            {"pool": "agy_gemini", "model": "gemini-4-carbon-high", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
        "M": [
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
            {"pool": "agy_gemini", "model": "gemini-4-carbon-high", "effort": "high"},
        ],
        "S": [
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
            {"pool": "agy_gemini", "model": "gemini-4-carbon-high", "effort": "high"},
        ],
    },
    "gate_review": {
        "L": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "xhigh"},
            {"pool": "agy_gemini", "model": "gemini-4-carbon-high", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
        "M": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
            {"pool": "agy_gemini", "model": "gemini-4-carbon-high", "effort": "high"},
        ],
        "S": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
    },
    "research": {
        "L": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "xhigh"},
            {"pool": "agy_gemini", "model": "gemini-4-carbon-high", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
        "M": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
        "S": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
    },
    "backend_writer": {
        "L": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "xhigh"},
            {"pool": "agy_gemini", "model": "gemini-4-carbon-high", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
        "M": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
        "S": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
    },
    "test_engineer": {
        "L": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "xhigh"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
        "M": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
        "S": [
            {"pool": "codex_cli", "model": "gpt-6.3-astra", "effort": "high"},
            {"pool": "agy_gemini", "model": "gemini-4-neon-xhigh", "effort": "xhigh"},
        ],
    },
}

CODEX_PREFERRED_REPOS = frozenset(
    x.strip()
    for x in os.environ.get("AGENT_OPS_CODEX_REPOS", "").split(",")
    if x.strip()
)
CODEX_PREFERRED_TASK_KINDS = frozenset(
    {
        "research",
        "triage",
        "audit",
        "backend",
        "backend_scoped",
        "backend_small",
        "state_machine",
        "concurrency",
        "r2_escalation",
        "contract_test",
        "mutation_test",
        "test_engineer",
        "plan_redteam",
    }
)
CODEX_MIN_REMAINING_QUOTA_PCT = 15.0

# Option B / Reverse heterogeneous review routing:
# Strictly Carbon High (L) & Neon XHigh (M/S) — NEVER Hydrogen, NEVER Opus 5.5.
REVIEW_FALLBACK_ROUTING: Dict[str, Dict[str, str]] = {
    "claude": {
        "L": "gemini-4-carbon-high",
        "M": "gemini-4-neon-xhigh",
        "S": "gemini-4-neon-xhigh",
    },
    "gemini": {
        "L": "gemini-4-carbon-high",
        "M": "gemini-4-neon-xhigh",
        "S": "gemini-4-neon-xhigh",
    },
    "codex": {
        "L": "gemini-4-carbon-high",
        "M": "gemini-4-neon-xhigh",
        "S": "gemini-4-neon-xhigh",
    },
}

# Fallback model when Claude Opus 5.5 (UI Design pool) exhausts quota
DESIGN_QUOTA_FALLBACK_MODEL = "gemini-4-neon-high"


def ensure_state_dirs(project_id: str | None = None) -> Path:
    os.makedirs(STATE_ROOT, mode=0o700, exist_ok=True)
    os.makedirs(TELEMETRY_DIR, mode=0o700, exist_ok=True)
    if project_id:
        pdir = STATE_ROOT / project_id
        os.makedirs(pdir, mode=0o700, exist_ok=True)
        return pdir
    return STATE_ROOT


def load_project_config(project_id: str) -> Dict[str, Any]:
    path = PROJECTS_DIR / f"{project_id}.json"
    if not path.is_file():
        raise FileNotFoundError(f"Project config not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def list_projects() -> List[Dict[str, Any]]:
    if not PROJECTS_DIR.is_dir():
        return []
    out: List[Dict[str, Any]] = []
    for p in sorted(PROJECTS_DIR.glob("*.json")):
        if p.name == "template.json":
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                out.append(json.load(f))
        except Exception:
            continue
    return out


ROLE_ALIASES = {"backend": "backend_writer", "review": "gate_review"}


def _fixed_provider(data):
    value = data.get("provider", "")
    if not isinstance(value, str):
        raise ValueError("provider 应为字符串")
    value = value.strip().lower()
    return "" if value == "auto" else value


def task_limits(*paths, inherited=None, providers=(), models=()):
    """Read only dispatch restrictions. Task notes and other metadata do not change routing."""
    limits = {"exclude_providers": [], "exclude_models": [], "task_configs": []}
    if inherited is None:
        inherited = {}
    if not isinstance(inherited, dict):
        raise ValueError("任务策略应为对象")
    sources = [inherited, {"exclude_providers": list(providers), "exclude_models": list(models)}]
    for raw in (*inherited.get("task_configs", []), os.getenv("AGENT_OPS_TASK_CONFIG"), *paths):
        if not raw:
            continue
        path = str(Path(raw).expanduser().resolve())
        if path in limits["task_configs"]:
            continue
        try:
            sources.append(json.loads(Path(path).read_text()))
        except OSError as exc:
            raise ValueError(f"任务策略不可读 {path}") from exc
        limits["task_configs"].append(path)
    for source in sources:
        if not isinstance(source, dict):
            raise ValueError("任务策略应为对象")
        constraints = source.get("constraints")
        if constraints is not None and not isinstance(constraints, dict):
            if not isinstance(constraints, list) or not all(isinstance(v, str) for v in constraints):
                raise ValueError("constraints 应为对象或字符串列表")
            constraints = None
        for data in (source, constraints or {}):
            for key in ("exclude_providers", "exclude_models"):
                values = data.get(key, [])
                if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
                    raise ValueError(f"{key} 应为字符串列表")
                limits[key].extend(v.strip().lower() for v in values)
            provider = _fixed_provider(data)
            if provider:
                if provider != limits.get("provider", provider):
                    raise ValueError("任务指定执行方冲突")
                limits["provider"] = provider
    for key in ("exclude_providers", "exclude_models"):
        limits[key] = sorted(set(limits[key]))
    return limits


def model_allowed(model, limits, *, review=False):
    fixed = _fixed_provider(limits)
    if not model:
        return not (fixed or limits.get("exclude_providers") or limits.get("exclude_models"))
    provider = "codex" if model in MODEL_POOLS["codex_cli"]["models"] else "agy"
    family = provider if provider == "codex" else ("gpt-oss" if model.startswith("gpt-oss-") else model.split("-")[0])
    if not review and fixed and fixed not in (provider, family):
        return False
    names = (model, f"{provider}:{model}", f"{family}:{model}")
    return not ({provider, family} & set(limits.get("exclude_providers", ())) or
                any(fnmatch.fnmatchcase(name, pattern) for pattern in limits.get("exclude_models", ()) for name in names))


def select_worker_model(role: str = "writer", tier: str = "L", shard_index: int = 0) -> Dict[str, str]:
    """Selects a model across the 4 pools; shard_index load-balances parallel workers across pools."""
    role_map = ROLE_MODEL_ROUTING.get(ROLE_ALIASES.get(role, role)) or ROLE_MODEL_ROUTING["writer"]
    candidates = role_map.get(tier.upper()) or role_map["L"]
    return candidates[shard_index % len(candidates)]


def exhausted_review_providers(policy: dict) -> set:
    """Only confirmed, unexpired zero readings. The AGY Claude/GPT pool is separate."""
    empty = set()
    if policy.get("same_family_on_quota") is True:
        if agy_limits().get("gemini", {}).get("remaining_pct") == 0:
            empty.add("agy")
        if native_remaining("codex") == 0:
            empty.add("codex")
    return empty


def select_execution_and_review_pair(
    role: str = "writer",
    tier: str = "L",
    repo: str = "",
    task_kind: str = "",
    shard_index: int = 0,
    exclude_providers: Tuple[str, ...] = (),
    codex_quota_pct: Optional[float] = None,
    limits: Optional[dict] = None,
) -> Dict[str, Any]:
    """Choose the executor and independent reviewer, preserving explicit task bans."""
    t = (tier or "L").upper()
    if t not in ("S", "M", "L"):
        t = "L"
    policy = (limits or {}).get("review_policy", {})
    limits = task_limits(inherited=limits, providers=exclude_providers)
    excl = limits["exclude_providers"]
    exhausted = policy.get("exhausted", ())
    codex_available = ("codex" not in excl and "codex" not in exhausted) and (
        codex_quota_pct is None or float(codex_quota_pct) >= CODEX_MIN_REMAINING_QUOTA_PCT
    )
    kind_l = (task_kind or "").strip().lower()

    effective_role = (role or "writer").strip().lower()
    effective_role = ROLE_ALIASES.get(effective_role, effective_role)
    auto_promoted_reason = ""
    if effective_role == "writer" and (codex_available or "codex" in exhausted):
        if kind_l in ("research", "triage", "audit", "plan_redteam"):
            effective_role = "research"
            auto_promoted_reason = f"task_kind={kind_l} 自动路由至 Codex 只读调研/预诊池"
        elif kind_l in ("contract_test", "mutation_test", "test_engineer"):
            effective_role = "test_engineer"
            auto_promoted_reason = f"task_kind={kind_l} 按缺口路由至 Codex 专项测试池"
        elif kind_l in ("backend", "backend_scoped", "backend_small", "state_machine", "concurrency", "r2_escalation"):
            effective_role = "backend_writer"
            auto_promoted_reason = f"复杂状态机/并发/R2攻坚或明确划界后端(task_kind={kind_l}) 路由至 Codex gpt-6.3-astra 写席"

    role_map = ROLE_MODEL_ROUTING.get(effective_role) or ROLE_MODEL_ROUTING["writer"]
    raw_cands = role_map.get(t) or role_map["L"]
    eligible: List[Dict[str, str]] = []
    for c in raw_cands:
        pool_meta = MODEL_POOLS.get(c.get("pool", ""), {})
        prov = str(pool_meta.get("provider") or "")
        if "agy" in exhausted and c["model"].startswith("gemini-"):
            continue
        if prov == "codex" and not codex_available:
            continue
        if not model_allowed(c["model"], limits):
            continue
        eligible.append({**c, "provider": prov, "pool_label": str(pool_meta.get("label") or "")})
    if not eligible:
        raise ValueError("无符合任务约束的执行模型")
    executor = dict(eligible[shard_index % len(eligible)])
    exec_prov = executor["provider"]
    exec_family = (
        "codex"
        if exec_prov == "codex"
        else ("claude" if executor["model"].startswith("claude-") else "gemini")
    )

    if exec_family == "codex" and "agy" not in exhausted:
        rev_model = REVIEW_FALLBACK_ROUTING["codex"][t]
        reviewer = {
            "provider": "agy",
            "pool": "agy_gemini",
            "model": rev_model,
            "effort": "xhigh" if rev_model.endswith("-xhigh") else "high",
            "reviewer_family": "gemini",
        }
        policy_note = "双向异构：Codex 执行 → AGY Gemini (Carbon High / Neon XHigh) 独立只读审查（绝不自审、禁 Hydrogen、不动用 Opus）"
    elif codex_available:
        rev_model = "gpt-6.3-astra" if t == "L" else DEFAULT_CODEX_MODEL
        rev_effort = "xhigh" if t == "L" else "high"
        reviewer = {
            "provider": "codex",
            "pool": "codex_cli",
            "model": rev_model,
            "effort": rev_effort,
            "reviewer_family": "codex",
        }
        policy_note = f"双向异构：AGY 执行 → Codex {rev_model} ({rev_effort}) 独立只读审查"
    else:
        rev_model = REVIEW_FALLBACK_ROUTING.get(exec_family, REVIEW_FALLBACK_ROUTING["gemini"])[t]
        reviewer = {
            "provider": "agy",
            "pool": "agy_gemini",
            "model": rev_model,
            "effort": "xhigh" if rev_model.endswith("-xhigh") else "high",
            "reviewer_family": "gemini",
        }
        policy_note = "Codex 不可用/受限：回退至 AGY Gemini (Carbon High / Neon XHigh) 零上下文只读审查"

    if not model_allowed(reviewer["model"], limits, review=True):
        raise ValueError("任务禁用所需评审模型，未派发")
    heterogeneous = reviewer["reviewer_family"] != exec_family
    if exhausted and ("agy" if exec_family == "codex" else "codex") in exhausted:
        if not policy.get("cross_model_fallback_enabled", True):
            raise ValueError("首选审查席无额度且回退已关闭")
        preferred = (REVIEW_FALLBACK_ROUTING["codex"][t] if exec_family == "codex"
                     else "gpt-6.3-astra" if t == "L" else DEFAULT_CODEX_MODEL)
        if not model_allowed(preferred, limits, review=True):
            raise ValueError("任务禁用首选评审模型，未派发")
        policy_note = "首选评审池耗尽，改用独立进程零上下文只读审查"
    if reviewer["provider"] in exhausted:
        raise ValueError("评审池额度耗尽")
    return {
        "requested_role": role,
        "effective_role": effective_role,
        "tier": t,
        "repo": repo,
        "task_kind": task_kind,
        "auto_promoted_reason": auto_promoted_reason,
        "executor": executor,
        "author_family": exec_family,
        "reviewer": reviewer,
        "heterogeneous": heterogeneous,
        "policy_note": policy_note,
    }


# --- Read-only dashboard helpers (for collect.py / operations.py / serve.py) ---

def native_remaining(provider: str, now: Optional[float] = None) -> Optional[float]:
    root = Path.home() / "promote-rule"
    now = time.time() if now is None else now
    try:
        ttl = json.loads((root / "policy.json").read_text())["quota_ttl_seconds"]
        data = json.loads((root / ".state" / f"{provider}-quota.json").read_text())
        if data.get("source") != f"{provider}-native":
            return None
        fresh = 0 <= now - data["observed_at"] <= ttl
        values = []
        for window in data.get("windows", []):
            used, reset = window.get("used"), window.get("reset")
            if isinstance(used, (int, float)) and used >= 100 and (reset is None or reset > now):
                return 0
            if fresh and isinstance(used, (int, float)) and 0 <= used < 100 and isinstance(reset, (int, float)) and reset > now:
                values.append(100 - used)
        return min(values, default=None)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def parse_agy_usage(response: str) -> List[Dict[str, Any]]:
    groups = {"Gemini Models": "gemini", "Claude and GPT models": "claude_gpt"}
    windows: List[Dict[str, Any]] = []
    for line in (response or "").splitlines():
        fields = [p.strip() for p in line.split("\t")]
        if len(fields) != 4 or fields[0] not in groups or not fields[2].endswith("%"):
            continue
        try:
            pct = float(fields[2][:-1])
            stamp = datetime.fromisoformat(fields[3].replace("Z", "+00:00"))
        except ValueError:
            continue
        if stamp.tzinfo and 0 <= pct <= 100:
            windows.append({"group": groups[fields[0]], "remaining": pct, "reset": stamp.timestamp()})
    return windows


def agy_limits(refresh: bool = False, now: Optional[float] = None, *, persist: bool = True, state_root: Optional[Path] = None) -> Dict[str, Any]:
    now = time.time() if now is None else now
    path = (Path(state_root) if state_root is not None else STATE_ROOT) / "agy-usage.json"
    try:
        data = json.loads(path.read_text())
        observed = float(data["observed_at"])
        windows = data["windows"] if isinstance(data.get("windows"), list) else []
    except (OSError, ValueError, KeyError, TypeError):
        observed, windows = 0.0, []
    if refresh and not 0 <= now - observed < 300:
        tmp = None
        try:
            proc = subprocess.run(["agy", "usage", "--json"], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=15)
            current = parse_agy_usage(json.loads(proc.stdout)["response"])
            if current:
                covered = {r["group"] for r in current}
                windows = current + [r for r in windows if isinstance(r, dict) and r.get("group") not in covered and r.get("remaining") == 0]
                observed = now
                if persist:
                    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
                        tmp = Path(out.name)
                        json.dump({"observed_at": observed, "windows": windows}, out)
                    os.replace(tmp, path)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
            if tmp:
                tmp.unlink(missing_ok=True)
    result: Dict[str, Any] = {}
    for row in windows:
        try:
            group, pct, reset = row["group"], float(row["remaining"]), float(row["reset"])
            if group not in ("gemini", "claude_gpt") or not 0 <= pct <= 100 or not now < reset < float("inf"):
                continue
            if pct and not 0 <= now - observed < 300:
                continue
            cand = {"remaining_pct": pct, "reset_at": reset, "observed_at": observed}
            if group not in result or (pct, -reset) < (result[group]["remaining_pct"], -result[group]["reset_at"]):
                result[group] = cand
        except (ValueError, KeyError, TypeError):
            continue
    return result


def configured_role(project: dict, role: str, tier: str, shard: int = 0) -> Tuple[str, str]:
    pools = (project or {}).get("swarm_pools", {})
    dep = (project or {}).get("codex_delegation", {})
    if dep.get("complex_model"):
        if role == "controller" and pools.get("controller"):
            m = pools["controller"]
            return m, m.rsplit("-", 1)[-1] if "-" in m else "high"
        if role == "design" and pools.get("design"):
            return pools["design"][0], "high"
        if role == "writer" and pools.get("writers_" + tier):
            choices = pools["writers_" + tier]
            m = choices[shard % len(choices)]
            return m, m.rsplit("-", 1)[-1] if "-" in m else "high"
        if role in ("test_engineer", "research", "backend_writer", "gate_review"):
            cfg = project.get("review", dep) if role == "gate_review" else dep
            return (cfg["complex_model"], "xhigh") if tier == "L" else (cfg.get("model", DEFAULT_CODEX_MODEL), "high")
    choice = select_worker_model(role, tier, shard)
    return choice["model"], choice["effort"]


def role_matrix(project: Optional[dict] = None) -> Dict[str, Any]:
    if not (project or {}).get("codex_delegation", {}).get("complex_model"):
        return ROLE_MODEL_ROUTING
    result: Dict[str, Any] = {}
    for role in ROLE_MODEL_ROUTING:
        result[role] = {}
        for tier in ("S", "M", "L"):
            slots = len(project.get("swarm_pools", {}).get("writers_" + tier, [])) if role == "writer" else 1
            cands = []
            for shard in range(max(1, slots)):
                model, effort = configured_role(project, role, tier, shard)
                pool = next((k for k, v in MODEL_POOLS.items() if model in v["models"]), "agy_gemini")
                cands.append({"pool": pool, "model": model, "effort": effort})
            result[role][tier] = cands
    return result


MODEL_DISPLAY_NAMES: Dict[str, str] = {
    "gpt-6.3-astra": "Codex GPT-6.3 Astra",
    "gpt-6.2-astra": "Codex GPT-6.2-astra",
    "gpt-6.2-sol": "Codex GPT-6.2-sol",
    "claude-opus-5-5-high": "Claude Opus 5.5 (High)",
    "claude-opus-5-5-medium": "Claude Opus 5.5 (Medium)",
    "claude-opus-5-5-low": "Claude Opus 5.5 (Low)",
    "claude-sonnet-5-5-high": "Claude Sonnet 5.5 (High)",
    "claude-sonnet-5-5-medium": "Claude Sonnet 5.5 (Medium)",
    "claude-sonnet-5-5-low": "Claude Sonnet 5.5 (Low)",
    "gemini-4-carbon-high": "Gemini 4 Carbon (High)",
    "gemini-4-carbon-medium": "Gemini 4 Carbon (Medium)",
    "gemini-4-carbon-low": "Gemini 4 Carbon (Low)",
    "gemini-4-neon-xhigh": "Gemini 4 Neon (XHigh)",
    "gemini-4-neon-high": "Gemini 4 Neon (High)",
    "gemini-4-neon-medium": "Gemini 4 Neon (Medium)",
    "gemini-4-neon-low": "Gemini 4 Neon (Low)",
    "gemini-helium-xhigh": "Gemini Helium (XHigh)",
    "gemini-helium-high": "Gemini Helium (High)",
    "gemini-helium-medium": "Gemini Helium (Medium)",
    "gemini-helium-low": "Gemini Helium (Low)",
    "gemini-4-hydrogen-xhigh": "Gemini 4 Hydrogen (XHigh)",
    "gemini-4-hydrogen-high": "Gemini 4 Hydrogen (High)",
    "gemini-4-hydrogen-medium": "Gemini 4 Hydrogen (Medium)",
    "gemini-4-hydrogen-low": "Gemini 4 Hydrogen (Low)",
    "gemini-4-argon-high": "Gemini 4 Argon (High)",
    "gemini-4-argon-medium": "Gemini 4 Argon (Medium)",
    "gemini-4-argon-low": "Gemini 4 Argon (Low)",
    "gemini-pro-orchestrator": "Orchestrator (Carbon)",
    "gemini-pro-orchestrator-neon": "Orchestrator (Neon)",
    "gemini-pro-orchestrator-argon": "Orchestrator (Argon)",
    "gpt-oss-120b-medium": "GPT-OSS 120B (Medium)",
}


def get_model_capability_note(model_id: str) -> str:
    """Return a concise one-line ground-truth capability note for a canonical model ID."""
    mid = (model_id or "").strip().lower()
    if mid.startswith("gemini-pro-orchestrator-neon"):
        return str(MODEL_CAPABILITY_SPECS["gemini-pro-orchestrator-neon"]["best_for"])
    for prefix, spec in MODEL_CAPABILITY_SPECS.items():
        if mid == prefix or mid.startswith(prefix + "-"):
            return str(spec["best_for"])
    return ""


def is_gemini_model(model_id: str) -> bool:
    s = (model_id or "").strip().lower()
    return s.startswith("gemini-") or "gemini" in s or "orchestrator" in s


def normalize_agy_model_id(raw_model: str, effort: str = "") -> str:
    """Normalize an AGY display name or model string into a canonical valid `agy models` ID."""
    s = (raw_model or "").strip().lower()
    eff = (effort or "").strip().lower()
    if not s or s in ("auto", "agy", "unknown"):
        return ""
    if s in VALID_AGY_MODELS:
        return s
    for k, disp in MODEL_DISPLAY_NAMES.items():
        if s == disp.lower():
            return k
    if "orchestrator" in s:
        if "neon" in s:
            return "gemini-pro-orchestrator-neon"
        if "argon" in s:
            return "gemini-pro-orchestrator-argon"
        return "gemini-pro-orchestrator"
    if "sonnet" in s:
        if "medium" in s or eff == "medium":
            return "claude-sonnet-5-5-medium"
        if "low" in s or eff == "low":
            return "claude-sonnet-5-5-low"
        return "claude-sonnet-5-5-high"
    if "opus" in s or "claude" in s:
        if "medium" in s or eff == "medium":
            return "claude-opus-5-5-medium"
        if "low" in s or eff == "low":
            return "claude-opus-5-5-low"
        return "claude-opus-5-5-high"
    if "carbon" in s:
        # Carbon has NO xhigh in AGY; clamp xhigh/high safely to high
        if "medium" in s or eff == "medium":
            return "gemini-4-carbon-medium"
        if "low" in s or eff == "low":
            return "gemini-4-carbon-low"
        return "gemini-4-carbon-high"
    if "neon" in s:
        if "xhigh" in s or eff == "xhigh":
            return "gemini-4-neon-xhigh"
        if "medium" in s or eff == "medium":
            return "gemini-4-neon-medium"
        if "low" in s or eff == "low":
            return "gemini-4-neon-low"
        return "gemini-4-neon-high"
    if "helium" in s:
        if "xhigh" in s or eff == "xhigh":
            return "gemini-helium-xhigh"
        if "medium" in s or eff == "medium":
            return "gemini-helium-medium"
        if "low" in s or eff == "low":
            return "gemini-helium-low"
        return "gemini-helium-high"
    if "hydrogen" in s:
        if "xhigh" in s or eff == "xhigh":
            return "gemini-4-hydrogen-xhigh"
        if "medium" in s or eff == "medium":
            return "gemini-4-hydrogen-medium"
        if "low" in s or eff == "low":
            return "gemini-4-hydrogen-low"
        return "gemini-4-hydrogen-high"
    if "argon" in s:
        # Argon has NO xhigh in AGY; clamp safely to high
        if "medium" in s or eff == "medium":
            return "gemini-4-argon-medium"
        if "low" in s or eff == "low":
            return "gemini-4-argon-low"
        return "gemini-4-argon-high"
    if "flash" in s:
        # Gemini 3.8 Flash retired from local `agy models`; map seamlessly to Gemini Helium
        if "xhigh" in s or eff == "xhigh":
            return "gemini-helium-xhigh"
        if "high" in s or eff == "high":
            return "gemini-helium-high"
        if "medium" in s or eff == "medium":
            return "gemini-helium-medium"
        return "gemini-helium-low"
    if "gpt-oss" in s or "120b" in s:
        return "gpt-oss-120b-medium"
    return ""


def classify_adaptive_model(
    user_text: str,
    current_model: str = "",
    claude_quota_pct: float = 44.0,
    ctx_pct: float = 0.0,
    seat_id: str = "",
) -> Dict[str, Any]:
    """根据用户当前对话内容与真实模型能力，自动判定最佳 AGY 模型与思考档位：
    - Claude Opus 5.5 专职 UI/UX 视觉设计、HTML 原型与前端审美精修（只用 Opus）；
      当非设计席上下文 >= 15%（~150K）或单轮混杂后端/SQL 工程 + UI 原型时，不把大工程窗原地切去 Opus（避免冷缓存浪费），
      而是留在 Gemini 4 完成逻辑与 ui-brief.md，并返回 `delegate_ui_to_opus=True` 提示委派给独立 0% 上下文的 Opus 设计席；
    - Gemini 4 Carbon (High，AGY 最高档无 xhigh) 扛极限 L 档架构/跨仓根因/死锁/深度审计；
    - Gemini 4 Neon (XHigh/High) 扛复杂重构、开发计划、核心研发与多模态看图看视频；
    - Gemini 4 Hydrogen (High/Medium/Low) 扛 M 档单模块开发/单测/脚本、增长运营与高速调度巡检；
    - Gemini 3.8 Flash (Low) 扛 S 档轻量机械杂活（默认 low 避免空烧思考 Token）；
    - Gemini 4 Argon 退出默认路由，仅保留口头显式点名兼容。
    """
    import re

    text = (user_text or "").strip()
    norm_cur = normalize_agy_model_id(current_model)
    low = text.lower()

    # 1. 用户自然语言显式点名切模型（所有目标必须落在 VALID_AGY_MODELS 白名单内）
    # 防误触发：否定/抱怨/质疑语境（如"这里还搞错了还用opus"、"别用opus"、"为什么还在用argon"）绝不视为显式切换指令！
    neg_or_complaint_rx = re.compile(
        r"(?:不|别|勿|禁|非|没|还|仍|还在|仍在|干嘛|为什么|为何|怎么|咋|搞错|居然|竟然|又)\s*(?:要|再|在)?\s*(?:切到|换到|改用|使用|用)\s*(?:claude|opus|carbon|neon|helium|hydrogen|argon|flash|gpt|120b|gemini|orchestrator|编排器|xhigh|ultra)"
    )
    explicit_rules = [
        (r"(?:切到|换到|改用|使用|用)\s*(claude|opus)\s*medium", "claude-opus-5-5-medium", "用户指定 Claude Opus 5.5 (Medium)"),
        (r"(?:切到|换到|改用|使用|用)\s*(claude|opus)", "claude-opus-5-5-high", "用户指定 Claude Opus 5.5 (High)"),
        (r"(?:切到|换到|改用|使用|用)\s*carbon\s*medium", "gemini-4-carbon-medium", "用户指定 Gemini 4 Carbon (Medium)"),
        (r"(?:切到|换到|改用|使用|用)\s*carbon(?:\s*(?:xhigh|high))?", "gemini-4-carbon-high", "用户指定 Gemini 4 Carbon (High)"),
        (r"(?:切到|换到|改用|使用|用)\s*(neon\s*xhigh|xhigh|ultra)", "gemini-4-neon-xhigh", "用户指定 Gemini 4 Neon (XHigh)"),
        (r"(?:切到|换到|改用|使用|用)\s*(gemini|neon)", "gemini-4-neon-high", "用户指定 Gemini 4 Neon (High)"),
        (r"(?:切到|换到|改用|使用|用)\s*helium\s*low", "gemini-helium-low", "用户指定 Gemini Helium (Low)"),
        (r"(?:切到|换到|改用|使用|用)\s*helium\s*medium", "gemini-helium-medium", "用户指定 Gemini Helium (Medium)"),
        (r"(?:切到|换到|改用|使用|用)\s*helium\s*xhigh", "gemini-helium-xhigh", "用户指定 Gemini Helium (XHigh)"),
        (r"(?:切到|换到|改用|使用|用)\s*helium", "gemini-helium-high", "用户指定 Gemini Helium (High)"),
        (r"(?:切到|换到|改用|使用|用)\s*hydrogen\s*low", "gemini-4-hydrogen-low", "用户指定 Gemini 4 Hydrogen (Low)"),
        (r"(?:切到|换到|改用|使用|用)\s*hydrogen\s*medium", "gemini-4-hydrogen-medium", "用户指定 Gemini 4 Hydrogen (Medium)"),
        (r"(?:切到|换到|改用|使用|用)\s*hydrogen\s*xhigh", "gemini-4-hydrogen-xhigh", "用户指定 Gemini 4 Hydrogen (XHigh)"),
        (r"(?:切到|换到|改用|使用|用)\s*hydrogen", "gemini-4-hydrogen-high", "用户指定 Gemini 4 Hydrogen (High)"),
        (r"(?:切到|换到|改用|使用|用)\s*(orchestrator|编排器)", "gemini-pro-orchestrator-neon", "用户指定 Orchestrator (Neon)"),
        (r"(?:切到|换到|改用|使用|用)\s*argon", "gemini-4-argon-high", "用户指定 Gemini 4 Argon (High)"),
        (r"(?:切到|换到|改用|使用|用)\s*flash\s*high", "gemini-helium-high", "3.8 Flash 已下线，自动映射至 Gemini Helium (High)"),
        (r"(?:切到|换到|改用|使用|用)\s*flash\s*medium", "gemini-helium-medium", "3.8 Flash 已下线，自动映射至 Gemini Helium (Medium)"),
        (r"(?:切到|换到|改用|使用|用)\s*flash", "gemini-helium-low", "3.8 Flash 已下线，自动映射至 Gemini Helium (Low)"),
        (r"(?:切到|换到|改用|使用|用)\s*(gpt|120b)", "gpt-oss-120b-medium", "用户指定 GPT-OSS 120B"),
    ]
    if not neg_or_complaint_rx.search(low):
        for pat, target, label in explicit_rules:
            if re.search(pat, low):
                return {
                    "target_model": target,
                    "display_name": MODEL_DISPLAY_NAMES[target],
                    "category": label,
                    "capability_note": get_model_capability_note(target),
                    "should_switch": bool(norm_cur != target),
                    "current_model": norm_cur,
                }

    # 2. 防频繁乱跳：短确认/追问（<=10字，如"好的"、"继续"、"认可"、"1"）保持当前模型不变
    if len(text) <= 10:
        keep = norm_cur or "gemini-4-neon-high"
        return {
            "target_model": keep,
            "display_name": MODEL_DISPLAY_NAMES.get(keep, keep),
            "category": "短追问保持当前模型",
            "capability_note": get_model_capability_note(keep),
            "should_switch": False,
            "current_model": norm_cur,
        }

    # 3. 意图特征打分（严格按真实模型能力映射；Opus 5.5 仅限 UI 设计）
    ui_design_hits = len(
        re.findall(
            r"ui\s*设计|ux\s*设计|界面设计|交互设计|视觉设计|页面设计|设计稿|原型图|html\s*原型|app-design|去\s*ai\s*味|审美|配色|排版|动效|卡片样式|页面美化|看板美化|前端样式|figma|设计系统|视觉精修",
            low,
        )
    )
    carbon_hard_hits = len(
        re.findall(
            r"跨仓|全链路|全面排查|深度梳理|全量审计|安全审计|死锁|竞态|高风险|xhigh|ultra|底层重构|疑难根因|复杂架构|长程重构",
            low,
        )
    )
    neon_hits = len(
        re.findall(
            r"开发计划|计划|方案|规划|排期|取舍|需求|prd|gate1|讨论|分析|架构|根因|代码|bug|缺陷|修复|接口|契约|截图|看图|图片|视频|镜头|样片|帧率|拍二|口型|动画|画面|colab|gpu|显存|出片|comfy|wan\s*2|qwen|veo|flow|浏览器|赛璐璐",
            low,
        )
    )
    hydrogen_dev_hits = len(
        re.findall(
            r"单测|单元测试|补测试|测试覆盖|常规开发|单模块|整理文档|写文档|脚本|迁移|契约测试",
            low,
        )
    )
    hydrogen_ops_hits = len(
        re.findall(
            r"运营|获客|发帖|社媒|reddit|推特|邮件|种子用户|作者招募|增长|文案",
            low,
        )
    )
    hydrogen_dispatch_hits = len(
        re.findall(
            r"派活|派给|拉起|席位|看板|进度|状态|巡检|换窗|合一下|合并",
            low,
        )
    )
    eng_backend_hits = len(
        re.findall(
            r"sql|建表|数据表|数据库|schema|sqlite|接口|契约|后端|服务端|权限|鉴权|状态流|安全设计|审批队列|限频|埋点|代码|重构|迁移",
            low,
        )
    )
    flash_hits = len(
        re.findall(
            r"格式化|改个词|错别字|批量替换|小改|顺手改|简单查一下|查一下路径",
            low,
        )
    )
    codex_triage_hits = len(
        re.findall(
            r"bug-triage|批量预诊|只读预诊|根因预诊|只读排查|同类隐患|跨仓契约|漂移审计",
            low,
        )
    )
    codex_backend_hits = len(
        re.findall(
            r"spring\s*boot|fastapi|java\s*后端|python\s*服务|backend|microservice",
            low,
        )
    )
    codex_test_hits = len(
        re.findall(
            r"变异测试|mutation|契约测试|并发竞态单测",
            low,
        )
    )

    seat_low = (seat_id or "").strip().lower()
    is_design_seat = ("design" in seat_low) or ("设计" in seat_low)
    is_heavy_ctx = float(ctx_pct or 0.0) >= OPUS_INPLACE_MAX_CTX_PCT
    is_mixed_eng_ui = ui_design_hits >= 1 and (carbon_hard_hits >= 1 or eng_backend_hits >= 1)
    delegate_ui_to_opus = False
    delegate_reason = ""
    delegate_to_codex = False
    codex_delegate_reason = ""
    codex_recommended_preset = ""
    if ui_design_hits == 0 and not is_design_seat:
        if codex_triage_hits >= 1:
            delegate_to_codex = True
            codex_recommended_preset = "codex-research"
            codex_delegate_reason = "跨仓只读根因预诊/隐患体检适合委派 Codex (gpt-6.2-sol read-only)，零风险且盘活 Codex 充裕周额度"
        elif codex_test_hits >= 1:
            delegate_to_codex = True
            codex_recommended_preset = "codex-test"
            codex_delegate_reason = "变异/契约/并发边界单测适合委派 Codex (gpt-6.2-sol)，写完后由 AGY Gemini 异构审查"
        elif codex_backend_hits >= 1:
            delegate_to_codex = True
            codex_recommended_preset = "codex-backend"
            codex_delegate_reason = "边界清晰、已定位的后端单点修复可按需委派 Codex (codex-backend，写死防过度防御边界)；大范围复杂需求仍建议 codex-research 定位 + Gemini 写 + Codex 审"

    if ui_design_hits >= 1:
        if claude_quota_pct < 10.0:
            target = DESIGN_QUOTA_FALLBACK_MODEL
            cat = "UI/UX 视觉设计与原型（Opus 5.5 额度不足，自动回退 Neon High）"
        elif (not is_design_seat) and (is_heavy_ctx or is_mixed_eng_ui):
            delegate_ui_to_opus = True
            reasons = []
            if is_mixed_eng_ui:
                reasons.append("本轮同时含后端工程/数据设计与 UI 原型")
            if is_heavy_ctx:
                reasons.append(f"当前非设计席上下文已达 {float(ctx_pct):.0f}%（≥{OPUS_INPLACE_MAX_CTX_PCT:.0f}%）")
            delegate_reason = "且".join(reasons)
            if carbon_hard_hits >= 2:
                target = "gemini-4-carbon-high"
                cat = "工程与 UI 混合任务（Carbon High 做架构 + 独立 Opus 设计席出 UI）"
            elif carbon_hard_hits == 1:
                target = "gemini-4-neon-xhigh"
                cat = "工程与 UI 混合任务（Neon XHigh 做架构 + 独立 Opus 设计席出 UI）"
            else:
                target = "gemini-4-neon-high"
                cat = "工程与 UI 分流（Neon High 写逻辑与 ui-brief + 独立 Opus 设计席出 UI）"
        else:
            target = "claude-opus-5-5-high"
            cat = "UI/UX 视觉设计与原型（Opus 5.5 专职）"
    elif carbon_hard_hits >= 2:
        target = "gemini-4-carbon-high"
        cat = "极限 L 档架构 / 跨仓死锁与深度审计（Carbon High）"
    elif carbon_hard_hits == 1:
        target = "gemini-4-neon-xhigh"
        cat = "高难度架构 / 复杂工程排查（Neon XHigh）"
    elif neon_hits >= 1 and neon_hits >= max(hydrogen_dev_hits, hydrogen_ops_hits, hydrogen_dispatch_hits):
        target = "gemini-4-neon-high"
        cat = "开发计划讨论 / 核心研发 / 多模态实验（Neon High）"
    elif hydrogen_dev_hits >= 1 and hydrogen_dev_hits >= max(hydrogen_ops_hits, hydrogen_dispatch_hits):
        target = "gemini-helium-high"
        cat = "常规 M 档单模块开发 / 补单测 / 文档脚本（Helium High）"
    elif hydrogen_ops_hits >= 1 and hydrogen_ops_hits >= hydrogen_dispatch_hits:
        target = "gemini-helium-medium"
        cat = "增长策划 / 运营文案 / 社媒获客（Helium Medium）"
    elif hydrogen_dispatch_hits >= 1:
        target = "gemini-helium-low"
        cat = "总控席位调度 / 进度巡检 / 看板（Helium Low）"
    elif flash_hits >= 1:
        target = "gemini-helium-low"
        cat = "S 档轻量机械小改 / 极速查询（Helium Low）"
    else:
        keep = norm_cur or "gemini-4-neon-high"
        return {
            "target_model": keep,
            "display_name": MODEL_DISPLAY_NAMES.get(keep, keep),
            "category": "保持当前模型",
            "capability_note": get_model_capability_note(keep),
            "should_switch": False,
            "delegate_ui_to_opus": False,
            "delegate_reason": "",
            "current_model": norm_cur,
        }

    should_switch = bool(norm_cur and norm_cur != target)
    return {
        "target_model": target,
        "display_name": MODEL_DISPLAY_NAMES.get(target, target),
        "category": cat,
        "capability_note": get_model_capability_note(target),
        "should_switch": should_switch,
        "delegate_ui_to_opus": delegate_ui_to_opus,
        "delegate_reason": delegate_reason,
        "delegate_to_codex": delegate_to_codex,
        "codex_delegate_reason": codex_delegate_reason,
        "codex_recommended_preset": codex_recommended_preset,
        "current_model": norm_cur,
    }
