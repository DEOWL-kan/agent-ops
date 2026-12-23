"""Read-only board metrics. Never send Orca prompts, terminal snapshots or raw errors to the board."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time

import config
import pr_watch


def quality(root, now=None):
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=14)
    grouped = defaultdict(list)
    invalid = first = passed = records = 0
    for path in Path(root).glob("*/review-ledger.md"):
        if path.is_symlink() or path.parent.is_symlink():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (UnicodeError, OSError):
            invalid += 1
            continue
        for line in lines:
            if "agent-ops-review-v1" not in line and "review-v1" not in line:
                continue
            try:
                m = re.fullmatch(r"<!-- (?:agent-ops|[\w-]+)-review-v1 (\{.*\}) -->", line)
                if not m:
                    raise ValueError
                row = json.loads(m[1])
                stamp = datetime.fromisoformat(row["reviewed_at"].replace("Z", "+00:00"))
                if not cutoff <= stamp <= cutoff + timedelta(days=14):
                    continue
                rnd, verdict = row["round"], row["verdict"]
                if (type(rnd) is not int or rnd not in (1,2) or verdict not in ("PASS","FAIL")
                    or type(row["gate"]) is not int or not isinstance(row["repo"],str)):
                    raise ValueError
                grouped[path.parent.name,row["repo"],row["gate"]].append((stamp,rnd,verdict))
                records += 1
                if rnd == 1:
                    first += 1
                    passed += verdict == "PASS"
            except (KeyError, ValueError, TypeError, AttributeError):
                invalid += 1
    pairs = 0
    failed = Counter()
    for key, values in grouped.items():
        v = sorted(values)
        if len(v)==2 and v[0][1:]==(1,"FAIL") and v[1][1]==2:
            pairs += 1
            if v[1][2]=="FAIL":
                failed[key[0]] += 1
    return dict(first=first,passed=passed,invalid=invalid,records=records,pairs=pairs,failed=sum(failed.values()),
                top=[dict(task=k,count=n) for k,n in failed.most_common(5)])


def health(state, tasks, db, seats):
    unfinished = [r for r in db["runs"] if r.get("finished_at") is None]
    stale = sum(r.get("epoch")!=tasks.get(r.get("task_id"),{}).get("epoch") for r in unfinished)
    orphans = sum(tasks.get(r.get("task_id"),{}).get("status") in {"merged","done","completed","succeeded","cancelled","canceled"} for r in unfinished)
    delta = pr_watch._read_json(state/"bug-triage-delta.json",{}) or {}
    receipt = pr_watch.triage_receipt(state.name,state,delta) if isinstance(delta,dict) else "verify"
    refs = []
    if receipt in {"verify","pending"} and isinstance(delta,dict) and isinstance(delta.get("issues"),list):
        refs = [str(delta.get("repo",""))+"#"+str(i["number"]) for i in delta["issues"] if isinstance(i,dict) and "number" in i]
    return dict(orphaned=orphans,older_epoch=stale,expired=sum(bool(r.get("expired")) for r in db["leases"]),
                pending_refs=refs,unconfirmed=len(refs),receipt=receipt,
                handoffs=[k for k,v in seats.items() if v.get("pending_handoff")])


def routes(cfg):
    if not cfg.get("codex_delegation",{}).get("complex_model"):
        return []
    roles = [("总控","controller","M"),("原型设计","design","L"),("高风险调研 / 写席","research","L"),
             ("常规后端 / 测试","backend_writer","M"),("Gemini 写码后的 L 档审查","gate_review","L")]
    result = [dict(role=label,model=config.configured_role(cfg,k,t)[0]) for label,k,t in roles]
    result.extend(dict(role="Codex 写码后的 "+t+" 档审查",model=m) for t,m in
                  cfg["codex_delegation"]["heterogeneous_reviewer_for_codex_code"].items())
    return result


def _orca(*args):
    binary = shutil.which("orca") or "/opt/homebrew/bin/orca"
    proc = subprocess.run([binary,"automations",*args,"--json"],stdin=subprocess.DEVNULL,capture_output=True,
                          timeout=6,text=True,check=True)
    data = json.loads(proc.stdout)
    if data.get("ok") is not True or not isinstance(data.get("result"),dict):
        raise ValueError("Orca unavailable")
    return data["result"]


BOT_NAMES = {"pr-scout":("scout","PR 盯盘"),"bot:监督":("supervisor","席位监督"),
             "bot-supervisor":("supervisor","席位监督"),"triage":("triage","缺陷预诊"),"audit":("audit","契约体检")}
SCHEDULES = {"*/20 * * * *":"每 20 分钟","*/3 * * * *":"每 3 分钟",
             "FREQ=WEEKLY;BYDAY=TU,FR;BYHOUR=9;BYMINUTE=30":"周二 / 五 09:30",
             "FREQ=WEEKLY;BYDAY=SA;BYHOUR=10;BYMINUTE=0":"周六 10:00"}
ATTENTION = {"precheck_timeout":"预检超时，检查依赖和耗时", "precheck_failed":"预检异常，核对依赖", "dispatch_failed":"派发失败，核对回执",
             "failed":"执行失败，查看运行记录","disabled":"已停用","unknown":"运行状态未确认"}


def _status(run):
    status = run.get("status")
    pre = run.get("precheckResult") or {}
    if status in {"dispatch_failed","skipped_precheck"} and (
            pre.get("timedOut") or str(run.get("error") or "").startswith("Precheck did not exit within ")):
        return "precheck_timeout"
    if status=="skipped_precheck":
        if (pre.get("exitCode")!=1 or pre.get("error")
            or run.get("error") not in (None,"","Precheck exited with code 1.")):
            return "precheck_failed"
        text = str(pre.get("stdout") or "").strip()
        if not text:
            return "precheck_failed"
        try:
            payload = json.loads(text)
        except ValueError:
            # Orca truncates long supervisor output at 4 KB.
            return status if pre.get("stdoutTruncated") and not pre.get("stderr") else "precheck_failed"
        if not isinstance(payload,dict) or payload.get("changed") is not False or payload.get("error") or payload.get("errors"):
            return "precheck_failed"
        return status
    return status if status in {*ATTENTION,"dispatching","running","completed","cancelled"} else "unknown"


def bot_summary(job, runs, kind, title):
    runs = sorted(runs,key=lambda r:r.get("startedAt") or r.get("scheduledFor") or 0,reverse=True)[:100]
    latest = runs[0] if runs else {}
    counts = Counter(_status(r) for r in runs)
    status = _status(latest) if job.get("enabled") else "disabled"
    success = next((r for r in runs if _status(r)=="completed"),{})
    usage = next((r.get("usage") or {} for r in runs if _status(r) in {"completed","failed"}),{})
    model = str(usage.get("model") or "")
    attention = ATTENTION.get(status,"")
    if status=="dispatch_failed" and "Orca couldn't start this chat under its background service" in str(latest.get("error")):
        attention = "后台启动失败，本轮未执行"
    if not attention and status=="skipped_precheck":
        last_work = next((_status(r) for r in runs if _status(r)!="skipped_precheck"), None)
        if last_work in {"dispatch_failed","failed"}:
            attention = "上次异常后暂无完成记录"
    schedule = str(job.get("rrule") or "")[:90]
    return dict(kind=kind,name=title,status=status,last_at=latest.get("startedAt") or latest.get("scheduledFor"),
                schedule=SCHEDULES.get(schedule,schedule),next_at=job.get("nextRunAt"),attention=attention,
                last_success=success.get("startedAt"),total=len(runs),completed=counts["completed"],
                history=[dict(status=_status(r),at=r.get("startedAt") or r.get("scheduledFor")) for r in reversed(runs[:24])],
                failed=sum(counts[k] for k in ("failed","dispatch_failed","precheck_failed","precheck_timeout")),
                skipped=counts["skipped_precheck"],model=model if re.fullmatch(r"[\w.-]{1,64}",model) else None)


class BotCache:
    """A snapshot request can start one bounded read every three minutes, never a scheduled run."""

    def __init__(self,native=False,project_prefix=""):
        self.native = native
        self.project_prefix = project_prefix
        self.limits = {}
        self.next_read = 0
        self.snapshot = {"items":[],"error":"正在读取"}
        self.lock = threading.Lock()

    def read(self):
        if time.monotonic()>=self.next_read and self.lock.acquire(blocking=False):
            self.next_read = time.monotonic()+180
            threading.Thread(target=self._refresh,daemon=True).start()
        return self.snapshot

    def _refresh(self):
        items, failed = [], False
        try:
            for job in _orca("list")["automations"]:
                name = str(job.get("name") or "")
                if self.project_prefix and not name.startswith(self.project_prefix):
                    continue
                pair = next((v for k,v in BOT_NAMES.items() if k in name),None)
                if not pair or len(items)>=8:
                    continue
                try:
                    data = _orca("runs","--id",job["id"])["runs"]
                    items.append(bot_summary(job,data,*pair))
                except (OSError,subprocess.SubprocessError,ValueError,KeyError,TypeError,AttributeError):
                    failed = True
            self.snapshot = dict(items=items,observed_at=time.time(),
                                 error="部分运行记录不可用" if failed else "" if items else "未读取到匹配的任务")
        except (OSError,subprocess.SubprocessError,ValueError,KeyError,TypeError,AttributeError):
            self.snapshot = {**self.snapshot,"error":"读取失败，未取得新状态"}
        finally:
            try:
                if self.native:
                    self.limits = config.agy_limits(refresh=True,persist=False)
            finally:
                self.lock.release()
