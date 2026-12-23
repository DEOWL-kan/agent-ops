# Orca 总控自动化与多席位协作手册

本文说明如何把 `agent-ops` 的总控调度、Orca 侧边栏席位管理、自动换窗接力、并发租约与异构审查串成一条稳定流水线。

---

## 1. 核心架构：总控 + 可见专席 + 独立审查

- **总控席（Controller）**：负责拆任务、登记台账、派发写席、把关 Gate 与换窗交接；同一 Git worktree 同时只允许一个写席操作。
- **可见专席（Orca Sidebar Seats）**：通过 `ops.py seat spawn` 在 Orca 侧边栏创建独立终端/会话（内置预设：`writer`、`codex-research`、`codex-state`、`codex-backend`、`codex-test`、`design`、`pm`、`ops`），用户随时可见可介入。
- **双向异构审查（Anti-Self-Review）**：Gemini/Claude 写的代码默认交 Codex 只读审查；Codex 写的代码默认交 AGY Gemini 只读审查，禁止同源模型自审。

---

## 2. 常用总控命令流

### 2.1 任务台账与并发租约

```bash
# 登记或升级任务代次（epoch）
python3 ops.py task upsert --project my-project --id feat-auth --title "Auth refactor" --tier L --worktree /path/to/wt --bump-epoch

# 启动一次受 epoch 保护的 run
python3 ops.py run start --project my-project --task-id feat-auth --seat w1 --model gemini-4-neon-xhigh

# 跑重构建/单测前申请 cpu_heavy 双槽租约（进程退出后死 PID 会自动回收）
python3 ops.py lease acquire --project my-project --resource cpu_heavy --run-id <run-id> --pid $$ --seat w1
# 跑完立即释放
python3 ops.py lease release --project my-project --resource cpu_heavy --run-id <run-id>

# 多席位共享目录防冲突文件锁
python3 ops.py lock acquire --project my-project --file src/shared/router.ts --task-id feat-auth --seat w1
```

### 2.2 席位路由、拉起与通信

```bash
# 自动配对执行模型与异构审查模型（可结合任务级 dispatch-policy.json 禁用特定模型）
python3 ops.py seat route --project my-project --role writer --tier L --pair

# 在 Orca 侧边栏拉起写席（去掉 --dry-run 真正创建）
python3 ops.py seat spawn --project my-project --seat w1 --preset writer --workdir /path/to/wt --dry-run

# 检查席位屏幕状态（READY_FOR_INPUT / BUSY_RUNNING / WAITING_APPROVAL）
python3 ops.py seat probe --project my-project --seat w1

# 仅在席位空闲时安全投递下一批指令
python3 ops.py seat send --project my-project --seat w1 --text "请开始处理步骤 2"

# 等待终端回到空闲状态（免去手写 sleep 轮询）
python3 ops.py seat wait --project my-project --seat w1 --wait-for tui-idle --timeout 180
```

### 2.3 上下文触线自动换窗（双卡防遗漏）

在 `sot_dir`（默认 `<workspace>/tasks`）下维护两张 Markdown 卡：
1. `CONTROLLER_HANDOFF.md`（≤100 行热态短交接卡，包含：已验证事实与精确锚点 / 已拍板决策与禁区 / 未验证项 / 下一步，顶部保留 `BACKLOG_LEDGER.md` 引用）
2. `BACKLOG_LEDGER.md`（跨窗口永久未完结总账，防止换窗静默丢失挂起任务或冲突 PR）

当席位上下文接近自动压缩水位时：
- Stop Hook（`guards.py stop`）先拦住并要求当前窗口落盘交接卡；
- 落盘完毕回到空闲状态后，后台 `ops.py seat auto-rotate` 原位拉起全新 0% 上下文窗口，带上交接卡路径接力继续，并安全关闭旧终端。

也可手动触发总控原位换窗：

```bash
python3 ops.py seat rotate --project my-project --seat controller --dry-run
```

---

## 3. 零上下文异构独立审查与内容寻址 `scope_sha`

```bash
# 计算当前 worktree 待审内容的 64 位内容寻址指纹（只读，不改动 index）
python3 scripts/review-scope.sh /path/to/wt

# 启动零上下文异构审查（dry-run 查看实际命令与模型配对）
python3 review.py cmd --mode gate --project my-project \
  --worktree /path/to/wt --task-dir /path/to/tasks/feat-auth \
  --author-family gemini --tier L --dry-run
```

`guards.py pre-tool` 会在 `git push` / `gh pr create` 前自动核对：
- `review-ledger.md` 中该仓库 + 当前 `scope_sha` 的最新记录是否为 `PASS`（`must_fix=0`、`round<=2`）；
- 若仅与基线分支做了**零文件重叠的纯洁 2-parent merge**，自动沿祖先链继承父提交 PASS，避免为无关上游提交重复复审；
- 默认拦截超过 `AGENT_OPS_MAX_PR_LINES`（默认 1000 行）或 `AGENT_OPS_MAX_PR_CHARS`（默认 90,000 字符）的超大 PR。

---

## 4. 挂接宿主 Hook（可选）

以 Claude Code / AGY 为例，在对应配置中挂接 `guards.py`：

```json
{
  "PreToolUse": [
    { "type": "command", "command": "AGENT_OPS_WORKSPACE=/abs/path/to/workspace python3 /abs/path/to/agent-ops/guards.py pre-tool" }
  ],
  "Stop": [
    { "type": "command", "command": "python3 /abs/path/to/agent-ops/guards.py stop" }
  ]
}
```

常用环境变量：
- `AGENT_OPS_WORKSPACE`：元工作区根目录（受保护，禁止在其根目录直接 `git init`）
- `AGENT_OPS_SOT_DIR`：任务文档与 worktree 父目录（默认 `<workspace>/tasks`）
- `AGENT_OPS_BASE_BRANCH`：显式指定默认基线分支（不设时自动探测 `origin/HEAD` → `main` → `develop` → `master`）
- `AGENT_OPS_MAX_PR_LINES` / `AGENT_OPS_WARN_PR_LINES`：PR 行数阻断/预警阈值（默认 `1000` / `600`）
- `AGENT_OPS_DISPOSABLE_DEVICES`：允许测试卸载/清数据的专用 Android 测试机序列号白名单（逗号分隔，默认空）
