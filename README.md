# agent-ops

零第三方运行时依赖（纯 Python 标准库 + SQLite）的多 Agent 研发控制面，面向 **Orca + Codex / Claude / AGY** 协作工作流。

你可以按需**单拎其中任意一块积木**吸收，不需要全盘接入：

| 积木 | 核心文件 | 解决什么问题 |
|---|---|---|
| **① 磁盘 / Worktree 健康巡检与安全清理** | `supervisor.py`、`ops.py health` | 80% 磁盘告警、卡死 run/死进程租约发现、`done` 任务残留 worktree 只读盘点与安全清理（`--dry-run` / `--apply`），健康时 0 token 跳过 |
| **② 并发租约、文件写锁与任务台账** | `store.py`、`events.py`、`ops.py` | 多席位并行跑测试防 OOM（`cpu_heavy` 双槽租约）、共享文件写锁、task/run 代次防脑裂（epoch fencing） |
| **③ Orca 总控自动化 & 席位编排** | `seats.py`、`codex_window.py` | Orca 侧边栏按预设拉起专席、终端状态识别、上下文触线自动落盘并原位换新窗、空闲 CLI 席位自动回收（`seat gc`） |
| **④ 异构独立审查 & 三宿主门禁** | `review.py`、`guards.py`、`scripts/review-scope.sh` | 零上下文异构只读审查（防同源自审）、内容寻址 `scope_sha` 账本、零重叠纯洁合流自动继承 PASS、大 PR 行数拦截与多宿主 PreToolUse/Stop 护栏 |
| **⑤ 零 Token PR 盯盘与本地状态看板** | `pr_watch.py`、`collect.py`、`live_board.py`、`serve.py`、`static/index.html` | `gh` 增量去噪监听 CI / Review / 合并冲突，纯本地 `127.0.0.1:18900` SSE 实时看板 |

---

## 环境要求

- Python `>= 3.10`（运行零依赖；跑单测只需 `pytest`，推荐 `uv run pytest`）
- 可选：`git`、`gh`（用于 PR 监听）、`orca` CLI（用于 Orca 侧边栏席位自动化与定时 Bot）、`codex` / `agy` CLI（用于异构审查）

---

## 5 分钟快速上手

### 1. 配置一个项目

复制模板并填入你的工作区路径：

```bash
cp projects/template.json projects/my-project.json
# 编辑 projects/my-project.json：填入 id、root、sot_dir、repos
export AGENT_OPS_PROJECT=my-project
```

> 即使不创建 `projects/<id>.json`，核心命令（`health`、`lease`、`lock`、`review.py`、`seat route`）也支持零配置直接运行（默认 `cpu_heavy` 容量为 2）。

### 2. 先试最轻量的磁盘与 Worktree 巡检 / 清理

```bash
# 1) 跑一次健康巡检（磁盘阈值、死进程租约、无心跳 run、已完成任务残留 worktree）
python3 ops.py health check --project my-project --workspace /path/to/workspace --force

# 2) 仅盘点可回收的已完成任务 worktree（含占用空间 MB）
python3 ops.py health worktrees --project my-project --workspace /path/to/workspace

# 3) 预览安全清理（默认 dry-run，绝不删文件）
python3 ops.py health clean --project my-project --workspace /path/to/workspace --release-dead-leases

# 4) 确认预览无误后执行安全清理（仅删 done 任务 + linked worktree + git status 干净 + 无未推送提交）
python3 ops.py health clean --project my-project --workspace /path/to/workspace --release-dead-leases --apply
```

详见 [docs/supervisor-disk-hygiene.md](docs/supervisor-disk-hygiene.md)。

### 3. 启用 Orca 总控席位自动化

```bash
# 按角色与复杂度路由执行 + 异构审查配对
python3 ops.py seat route --project my-project --role writer --tier L --pair

# 预览在 Orca 侧边栏拉起专席（先 --dry-run）
python3 ops.py seat spawn --project my-project --seat w1 --preset writer --workdir /path/to/worktree --dry-run

# 预览空闲 CLI 席位自动回收（不碰总控/设计席/进行中任务）
python3 ops.py seat gc --project my-project

# 上下文触线自动换窗巡检
python3 ops.py seat auto-rotate --project my-project --dry-run
```

详见 [docs/controller-playbook.md](docs/controller-playbook.md)。

### 4. 启动本地实时看板（可选）

```bash
python3 serve.py --port 18900
# 浏览器打开 http://127.0.0.1:18900/
```

macOS 常驻守护进程模板见 [templates/com.agent-ops.dashboard.plist.example](templates/com.agent-ops.dashboard.plist.example)。

---

## 运行测试

```bash
uv run pytest -q
# 或已安装 pytest 时直接：
python3 -m pytest -q
```

---

## 目录说明

```text
agent-ops/
├── ops.py                  # 统一 CLI 入口（status/task/run/lease/lock/event/seat/pr/health）
├── supervisor.py           # 磁盘/租约/卡死任务巡检 + 安全 worktree 清理（bot:监督 precheck）
├── seats.py                # Orca 席位路由、拉起、自动换窗、状态探测与 seat gc
├── codex_window.py         # Codex 总控上下文水位预算检查
├── store.py / events.py    # SQLite 状态台账（WAL + epoch fencing）与事件流
├── review.py               # 零上下文异构独立审查（Codex <-> AGY 双向配对与额度回退）
├── guards.py               # 三宿主（AGY/Claude/Codex）PreToolUse / Stop / PreInvocation 护栏
├── pr_watch.py             # 去噪 GitHub PR 监听与零 token precheck
├── collect.py / live_board.py / operations.py / serve.py
├── static/index.html       # 零构建单页实时看板
├── scripts/review-scope.sh # 只读内容寻址 scope_sha 计算器
├── adapters/__init__.py    # 通用项目快照适配器（支持 register_adapter 扩展）
├── projects/template.json  # 项目配置样板
├── templates/              # LaunchAgent 示例
├── docs/                   # 总控自动化与磁盘巡检手册
└── tests/                  # 单元测试套件
```
