# 磁盘、Worktree 与健康巡检自动化指南（0-Token Precheck）

`supervisor.py` 与 `ops.py health` 是 `agent-ops` 里最轻量、最容易独立吸收的模块——**不依赖任何业务代码**，核心思路是「**本机确定性脚本预检（0 token）+ 仅在新增异常时唤醒轻量 Bot**」。

---

## 1. 巡检覆盖的 6 类问题

执行 `python3 ops.py health check --project <id>` 时，脚本在本地纯只读检查以下项目：

1. **控制面守护进程存活**：`serve.py` 是否仍在运行（可加 `--no-serve-check` 关闭）。
2. **工作区磁盘占用**：默认 `>= 80%` 触发 `medium`，`>= 90%` 触发 `high`（每跨越 5% 档位才重新告警，防刷屏）。
3. **卡死 / 过期租约**：持有 PID 已死、已过 TTL、或持有超时的 `cpu_heavy` 等资源租约。
4. **无心跳卡死任务**：`active` run 心跳静默超过 45 分钟（`--stale-run-sec` 可调）。
5. **换窗交接超时 & 双卡总账完整性**：
   - `pending_handoff` 超过 20 分钟未确认；
   - 若存在 `CONTROLLER_HANDOFF.md` 与 `BACKLOG_LEDGER.md`，自动核对短交接卡是否丢了总账引用，以及是否存在未登记的冲突 PR。
6. **已完结任务的残留 Worktree**：扫描 `status=done` 的任务对应的 Git worktree，标注是否为 linked worktree、工作树是否干净、是否有未推送提交。

同时，每次 `health check` 会自动执行一次安全的 `seat gc`（回收已完成/空置的 CLI 创建 Orca 席位；不碰总控、设计席、进行中任务；可加 `--no-seat-gc` 关闭）。

---

## 2. 防刷屏与 0-Token 机制

- 退出码约定（专为 Orca Automation `--precheck` 设计）：
  - **无新增异常 ⇒ `rc = 1`（`changed=false`）** → Orca 直接跳过 LLM 调用，**消耗 0 token**；
  - **出现新异常 ⇒ `rc = 0`（`changed=true`）** → 写入 `~/.local/state/agent-ops/<project>/supervisor-delta.json` 并唤醒轻量 Bot 汇总汇报；
  - 同一异常在下一轮不会重复唤醒（状态去重持久化在 `supervisor-state.json`）。
- 首次启用可先跑一次 `--seed` 建立静默基线：
  ```bash
  python3 ops.py health check --project my-project --workspace /path/to/workspace --seed
  ```

---

## 3. 在 Orca 中配成定时 `bot:监督`

在 Orca 中创建一个每 20 分钟运行一次的只读 Automation，把 precheck 设为：

```bash
python3 /abs/path/to/agent-ops/ops.py health check --project my-project --workspace /abs/path/to/workspace --no-serve-check
```

- 推荐模型：`gpt-6-luna`（`effort=low`）或任意轻量只读模型。
- Bot 提示词约束：**只读读取 `supervisor-delta.json`，简明汇报新增异常与建议命令，严禁自动删除文件或强杀进程**。

---

## 4. 安全清理 Worktree 与死租约（`ops.py health clean`）

磁盘告急或批次收尾后，使用 `ops.py health clean` 安全回收空间：

```bash
# 第一步：默认 dry-run 预览（显示每个 worktree 占用 MB 与跳过原因，零删除）
python3 ops.py health clean --project my-project --workspace /path/to/workspace --release-dead-leases

# 第二步：确认无误后加 --apply 执行清理
python3 ops.py health clean --project my-project --workspace /path/to/workspace --release-dead-leases --apply
```

### 硬安全护栏（代码级强制，不可绕过）

`health clean --apply` 只会移除**同时满足全部 5 条**的目录，任一不满足自动跳过并在 JSON `skipped` 里写明原因：
1. 所属任务在台账中已是 `done`；
2. 该任务当前没有任何活跃 `run`（`active_run_exists` 则跳过）；
3. 目标目录必须是 **Git linked worktree**（`.git` 为普通文件而非目录 —— 绝对不会误删主仓库克隆，`not_linked_worktree` 则跳过）；
4. `git status --porcelain` 必须完全干净（无未提交改动、无未跟踪文件，`dirty_or_unreadable` 则跳过）；
5. 若配置了上游跟踪分支，必须没有未推送的本地提交（`unpushed_commits` 则跳过）。

底层严格调用 `git worktree remove <path>`（**绝不加 `--force`**），移除后自动执行 `git worktree prune` 并向 `events.jsonl` 写入 `supervisor.worktree_cleaned` 审计事件。
