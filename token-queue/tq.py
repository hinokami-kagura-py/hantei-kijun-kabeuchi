#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tq — 週間トークン枠を余らせないための「低優先度タスク」キュー。

急ぎではない指示（リファクタ、ドキュメント整備、調査など）をキューに積んでおき、
週の枠が余りそうなときだけ `claude -p` でまとめて流す。

    tq add "READMEの誤字を直して" --cwd ~/proj --priority 3
    tq list
    tq status            # 今週の使用量・余り見込み・次に流す予定
    tq tick              # 余りそうなら流す（cron で1時間ごとに呼ぶ想定）
    tq tick --dry-run    # 何が流れるかだけ表示
    tq calibrate 37      # /usage の週間使用率(%)を教えて、週間枠を推定させる

使用量は ~/.claude/projects/**/*.jsonl（Claude Code の対話ログ）から集計する。
ステータスライン経由で週間使用率が取れる場合はそちらを優先する（`tq statusline`）。
依存は Python 3.8+ 標準ライブラリのみ。
"""
import argparse
import datetime as dt
import fcntl
import glob
import json
import os
import shlex
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager

HOME = os.path.expanduser("~")
DATA_DIR = os.environ.get("TQ_DIR", os.path.join(HOME, ".claude", "token-queue"))
PROJECTS_DIR = os.environ.get("TQ_PROJECTS_DIR", os.path.join(HOME, ".claude", "projects"))
QUEUE_FILE = os.path.join(DATA_DIR, "queue.json")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
SNAPSHOT_FILE = os.path.join(DATA_DIR, "ratelimit_snapshot.json")
LOCK_FILE = os.path.join(DATA_DIR, "tick.lock")
RUN_LOG_DIR = os.path.join(DATA_DIR, "runs")

DEFAULT_CONFIG = {
    # 週間枠（重み付きユニット）。`tq calibrate <使用率%>` で推定させるのが楽。
    "weekly_budget_units": None,
    # 週のリセット時刻（ローカル時刻）。0=月曜 … 6=日曜。ステータスラインで resets_at が取れればそちらを優先。
    "reset_weekday": 0,
    "reset_hour": 0,
    # トークン種別ごとの重み（おおよそ API 単価比）。ユニット = Σ tokens × weight
    "weights": {"input": 1.0, "cache_creation": 1.25, "cache_read": 0.1, "output": 5.0},
    # 予備として残しておく割合（この分は絶対に使い切らない）
    "reserve_ratio": 0.08,
    # 「自分で使う分」の見積もりに掛ける安全係数
    "organic_safety_factor": 1.3,
    # 通常利用ペースを測る直近時間
    "organic_lookback_hours": 72,
    # リセットまでこの時間を切ったら放出を始める
    "flush_window_hours": 36,
    # 余り見込みが枠のこの割合を超えていたら、週の途中でも放出する
    "early_release_ratio": 0.35,
    # 5時間枠の使用率(%)がこれ以上なら放出しない（ステータスラインで取れる場合のみ）
    "max_five_hour_pct": 70,
    # 実績がないときのタスク1件の見積もり（ユニット）
    "default_task_estimate_units": 400000,
    # 1回の tick で流す最大件数 / 1タスクのタイムアウト(秒)
    "max_tasks_per_tick": 5,
    "task_timeout_sec": 3600,
    # claude -p に渡す既定オプション
    "claude_bin": "claude",
    "default_permission_mode": "acceptEdits",
    "default_model": None,
    "extra_args": [],
}


# ---------------------------------------------------------------- storage

def ensure_dirs():
    os.makedirs(RUN_LOG_DIR, exist_ok=True)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    ensure_dirs()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    user = load_json(CONFIG_FILE, {})
    cfg.update(user)
    cfg["weights"] = {**DEFAULT_CONFIG["weights"], **user.get("weights", {})}
    return cfg


def load_queue():
    return load_json(QUEUE_FILE, {"tasks": []})


@contextmanager
def queue_lock():
    """queue.json の読み書きを排他にする（add と tick が同時に走っても壊れないように）。"""
    ensure_dirs()
    with open(QUEUE_FILE + ".lock", "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def update_task(task_id, **fields):
    with queue_lock():
        q = load_queue()
        for t in q["tasks"]:
            if t["id"] == task_id:
                t.update(fields)
        save_json(QUEUE_FILE, q)


def now_local():
    return dt.datetime.now().astimezone()


def parse_ts(s):
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return dt.datetime.fromtimestamp(s, tz=dt.timezone.utc)
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


# ---------------------------------------------------------------- usage

def units_of(usage, w):
    return (usage.get("input_tokens", 0) * w["input"]
            + usage.get("cache_creation_input_tokens", 0) * w["cache_creation"]
            + usage.get("cache_read_input_tokens", 0) * w["cache_read"]
            + usage.get("output_tokens", 0) * w["output"])


def scan_usage(since, w):
    """since 以降の assistant メッセージを (timestamp, sessionId, units) のリストで返す。"""
    since_epoch = since.timestamp()
    seen = set()
    out = []
    for path in glob.glob(os.path.join(PROJECTS_DIR, "**", "*.jsonl"), recursive=True):
        try:
            if os.path.getmtime(path) < since_epoch:
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if '"usage"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    msg = d.get("message") or {}
                    usage = msg.get("usage")
                    ts = parse_ts(d.get("timestamp"))
                    if not usage or ts is None or ts < since:
                        continue
                    key = msg.get("id") or d.get("uuid")
                    if key in seen:  # ストリーミングで同じメッセージが複数行に出るので重複排除
                        continue
                    seen.add(key)
                    out.append((ts, d.get("sessionId"), units_of(usage, w)))
        except OSError:
            continue
    return out


def load_snapshot(max_age_hours=3):
    snap = load_json(SNAPSHOT_FILE, None)
    if not snap:
        return None
    t = parse_ts(snap.get("captured_at"))
    if t is None or (now_local() - t).total_seconds() > max_age_hours * 3600:
        return None
    return snap


def week_window(cfg, snap):
    """(週の開始, 次のリセット) を返す。"""
    now = now_local()
    if snap and snap.get("seven_day_resets_at"):
        end = parse_ts(snap["seven_day_resets_at"])
        if end and end > now:
            return end - dt.timedelta(days=7), end
    base = now.replace(hour=cfg["reset_hour"], minute=0, second=0, microsecond=0)
    start = base - dt.timedelta(days=(now.weekday() - cfg["reset_weekday"]) % 7)
    if start > now:
        start -= dt.timedelta(days=7)
    return start, start + dt.timedelta(days=7)


def compute_state(cfg, queue):
    w = cfg["weights"]
    snap = load_snapshot()
    start, end = week_window(cfg, snap)
    now = now_local()
    lookback = now - dt.timedelta(hours=cfg["organic_lookback_hours"])
    records = scan_usage(min(start, lookback), w)

    tq_sessions = {t.get("session_id") for t in queue["tasks"] if t.get("session_id")}
    used = sum(u for ts, _, u in records if ts >= start)
    tq_used = sum(u for ts, s, u in records if ts >= start and s in tq_sessions)
    organic_recent = sum(u for ts, s, u in records if ts >= lookback and s not in tq_sessions)
    lookback_h = max(1.0, min(cfg["organic_lookback_hours"], (now - lookback).total_seconds() / 3600))
    organic_rate = organic_recent / lookback_h  # units / hour

    budget = cfg["weekly_budget_units"]
    source = "logs"
    seven_pct = snap.get("seven_day_pct") if snap else None
    if seven_pct is not None:
        source = "statusline"
        if budget is None and seven_pct > 0 and used > 0:
            budget = used / (seven_pct / 100.0)
        elif budget:
            used = budget * seven_pct / 100.0  # 公式の使用率を正とする

    remaining_h = max(0.0, (end - now).total_seconds() / 3600)
    projected = organic_rate * remaining_h * cfg["organic_safety_factor"]
    surplus = None
    if budget:
        surplus = budget * (1 - cfg["reserve_ratio"]) - used - projected

    return {
        "now": now, "start": start, "end": end, "remaining_h": remaining_h,
        "budget": budget, "used": used, "tq_used": tq_used,
        "organic_rate": organic_rate, "projected": projected, "surplus": surplus,
        "source": source, "snapshot": snap,
    }


def task_estimate(cfg, queue, task):
    if task.get("estimate_units"):
        return task["estimate_units"]
    actuals = sorted(t["actual_units"] for t in queue["tasks"] if t.get("actual_units"))
    if actuals:
        return actuals[len(actuals) // 2] * 1.2  # 過去実績の中央値 + 余裕
    return cfg["default_task_estimate_units"]


def pending_tasks(queue):
    ts = [t for t in queue["tasks"] if t["status"] == "queued"]
    ts.sort(key=lambda t: (-t.get("priority", 3), t["created_at"]))
    return ts


def release_decision(cfg, st):
    """(放出してよいか, 理由) を返す。"""
    if st["budget"] is None:
        return False, "週間枠が未設定（`tq calibrate <使用率%>` か `tq config weekly_budget_units <N>`）"
    snap = st["snapshot"]
    if snap and snap.get("five_hour_pct") is not None and snap["five_hour_pct"] >= cfg["max_five_hour_pct"]:
        return False, f"5時間枠の使用率が {snap['five_hour_pct']:.0f}% で高い"
    if st["surplus"] <= 0:
        return False, "余り見込みなし"
    if st["remaining_h"] <= cfg["flush_window_hours"]:
        return True, f"リセットまで {st['remaining_h']:.1f}h（放出ウィンドウ内）"
    if st["surplus"] >= st["budget"] * cfg["early_release_ratio"]:
        return True, f"余り見込みが枠の {st['surplus'] / st['budget'] * 100:.0f}%（早期放出）"
    return False, f"放出ウィンドウ前（あと {st['remaining_h'] - cfg['flush_window_hours']:.1f}h で開始）"


def plan(cfg, queue, st):
    ok, reason = release_decision(cfg, st)
    chosen = []
    if ok:
        left = st["surplus"]
        for t in pending_tasks(queue):
            if len(chosen) >= cfg["max_tasks_per_tick"]:
                break
            est = task_estimate(cfg, queue, t)
            if est <= left:
                chosen.append((t, est))
                left -= est
    return ok, reason, chosen


# ---------------------------------------------------------------- run

def build_cmd(cfg, task):
    cmd = [cfg["claude_bin"], "-p", task["prompt"], "--output-format", "json",
           "--permission-mode", task.get("permission_mode") or cfg["default_permission_mode"]]
    model = task.get("model") or cfg["default_model"]
    if model:
        cmd += ["--model", model]
    if task.get("allowed_tools"):
        cmd += ["--allowedTools", task["allowed_tools"]]
    cmd += list(cfg.get("extra_args") or [])
    return cmd


def looks_rate_limited(text):
    t = text.lower()
    return any(k in t for k in ("rate limit", "usage limit", "limit reached", "429", "rate_limit"))


def run_task(cfg, task):
    ensure_dirs()
    cmd = build_cmd(cfg, task)
    log_path = os.path.join(RUN_LOG_DIR, f"{task['id']}.log")
    update_task(task["id"], status="running", started_at=now_local().isoformat())
    print(f"▶ [{task['id']}] {task['prompt'][:60]}  (cwd={task['cwd']})")
    try:
        p = subprocess.run(cmd, cwd=task["cwd"], capture_output=True, text=True,
                           timeout=cfg["task_timeout_sec"])
        out, err, rc = p.stdout, p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        out, err, rc = (e.stdout or ""), (e.stderr or "") + "\n[tq] timeout", -1
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
        if isinstance(err, bytes):
            err = err.decode(errors="replace")
    except FileNotFoundError:
        update_task(task["id"], status="queued")
        print(f"  ✗ claude コマンドが見つからない: {cfg['claude_bin']}")
        return "abort"

    with open(log_path, "w", encoding="utf-8") as f:
        f.write("$ " + " ".join(shlex.quote(c) for c in cmd) + "\n\n" + out + "\n--- stderr ---\n" + err)

    result = {}
    try:
        result = json.loads(out.strip().splitlines()[-1]) if out.strip() else {}
    except (json.JSONDecodeError, IndexError):
        pass
    actual = units_of(result.get("usage") or {}, cfg["weights"]) or None
    fields = {"finished_at": now_local().isoformat(), "session_id": result.get("session_id"),
              "actual_units": actual, "cost_usd": result.get("total_cost_usd"), "log": log_path,
              "attempts": task.get("attempts", 0) + 1}

    if rc != 0 or result.get("is_error"):
        if looks_rate_limited(out + err):
            update_task(task["id"], status="queued", **fields)
            print("  ⏸ 利用上限に当たったので中断し、キューに戻した")
            return "abort"
        update_task(task["id"], status="failed", **fields)
        print(f"  ✗ 失敗 (rc={rc})  ログ: {log_path}")
        return "failed"

    update_task(task["id"], status="done", result=(result.get("result") or "")[:2000], **fields)
    print(f"  ✓ 完了  {fmt_units(actual)}  ログ: {log_path}")
    return "done"


# ---------------------------------------------------------------- formatting

def fmt_units(u):
    if u is None:
        return "-"
    if u >= 1e6:
        return f"{u / 1e6:.2f}M"
    if u >= 1e3:
        return f"{u / 1e3:.0f}k"
    return f"{u:.0f}"


def pct(a, b):
    return f"{a / b * 100:.1f}%" if b else "-"


# ---------------------------------------------------------------- commands

def cmd_add(args):
    cfg = load_config()
    task = {
        "id": uuid.uuid4().hex[:8],
        "prompt": args.prompt,
        "cwd": os.path.abspath(os.path.expanduser(args.cwd or os.getcwd())),
        "priority": args.priority,
        "estimate_units": args.estimate,
        "model": args.model,
        "permission_mode": args.permission_mode,
        "allowed_tools": args.allowed_tools,
        "note": args.note,
        "status": "queued",
        "created_at": now_local().isoformat(),
    }
    with queue_lock():
        q = load_queue()
        q["tasks"].append(task)
        save_json(QUEUE_FILE, q)
    print(f"キューに追加: [{task['id']}] p{task['priority']}  見積 {fmt_units(task_estimate(cfg, q, task))}  {task['cwd']}")


def cmd_list(args):
    q = load_queue()
    cfg = load_config()
    tasks = q["tasks"] if args.all else [t for t in q["tasks"] if t["status"] in ("queued", "running", "failed")]
    if not tasks:
        print("（キューは空）")
        return
    order = {t["id"]: i for i, t in enumerate(pending_tasks(q))}
    tasks.sort(key=lambda t: (t["status"] != "queued", order.get(t["id"], 0), t["created_at"]))
    for t in tasks:
        est = fmt_units(t.get("actual_units") if t["status"] == "done" else task_estimate(cfg, q, t))
        print(f"{t['id']}  {t['status']:<7} p{t.get('priority', 3)}  {est:>6}  {t['prompt'][:50]!s:<50}  {t['cwd']}")


def cmd_rm(args):
    with queue_lock():
        q = load_queue()
        before = len(q["tasks"])
        q["tasks"] = [t for t in q["tasks"] if t["id"] not in args.ids]
        save_json(QUEUE_FILE, q)
    print(f"{before - len(q['tasks'])} 件削除")


def cmd_retry(args):
    for i in args.ids:
        update_task(i, status="queued")
    print("再キュー: " + ", ".join(args.ids))


def cmd_status(args):
    cfg = load_config()
    q = load_queue()
    st = compute_state(cfg, q)
    b = st["budget"]
    print(f"週の区間   : {st['start']:%m/%d %H:%M} → {st['end']:%m/%d %H:%M}（残り {st['remaining_h']:.1f}h）")
    print(f"使用量     : {fmt_units(st['used'])} / {fmt_units(b)}  ({pct(st['used'], b)})   [出典: {st['source']}]")
    print(f"  うちtq   : {fmt_units(st['tq_used'])}")
    print(f"通常ペース : {fmt_units(st['organic_rate'])}/h → 残り期間の見込み {fmt_units(st['projected'])}")
    if st["surplus"] is not None:
        print(f"余り見込み : {fmt_units(st['surplus'])}  ({pct(st['surplus'], b)})")
    snap = st["snapshot"]
    if snap and snap.get("five_hour_pct") is not None:
        print(f"5時間枠    : {snap['five_hour_pct']:.0f}%")
    ok, reason, chosen = plan(cfg, q, st)
    print(f"判定       : {'放出する' if ok else '待機'} — {reason}")
    print(f"待機タスク : {len(pending_tasks(q))} 件")
    for t, est in chosen:
        print(f"  → 次に流す [{t['id']}] p{t.get('priority', 3)} {fmt_units(est)}  {t['prompt'][:50]}")


def cmd_tick(args):
    cfg = load_config()
    ensure_dirs()
    with open(LOCK_FILE, "w") as lf:
        try:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("別の tick が実行中")
            return
        stamp = now_local().strftime("%Y-%m-%d %H:%M")
        ran = 0
        while ran < cfg["max_tasks_per_tick"]:
            q = load_queue()
            st = compute_state(cfg, q)
            if args.force:
                pend = pending_tasks(q)
                chosen = [(pend[0], 0)] if pend else []
                ok, reason = bool(chosen), "--force"
            else:
                ok, reason, chosen = plan(cfg, q, st)
            if ran == 0 or not chosen:
                print(f"[{stamp}] {'放出' if ok else '待機'}: {reason}"
                      + (f" / 余り見込み {fmt_units(st['surplus'])}" if st["surplus"] is not None else ""))
            if not chosen:
                if ok and pending_tasks(q):
                    print("  （余りはあるが、見積もりが収まるタスクがない）")
                break
            if args.dry_run:
                for t, est in chosen:
                    print(f"  [dry-run] [{t['id']}] {fmt_units(est)}  {t['prompt'][:60]}")
                break
            # 1件ずつ実行し、毎回使用量を測り直してから次を決める
            res = run_task(cfg, chosen[0][0])
            ran += 1
            if res == "abort":
                break


def cmd_calibrate(args):
    """/usage に出ている週間使用率(%)から、週間枠をユニットで逆算する。"""
    cfg = load_config()
    cfg_tmp = dict(cfg, weekly_budget_units=None)
    snap = load_snapshot()
    start, _ = week_window(cfg_tmp, snap)
    used = sum(u for _, _, u in scan_usage(start, cfg["weights"]))
    if used <= 0 or args.percent <= 0:
        print("今週の使用ログが見つからないため推定できない。少し使ってから再実行して。")
        return
    budget = used / (args.percent / 100.0)
    user = load_json(CONFIG_FILE, {})
    user["weekly_budget_units"] = round(budget)
    save_json(CONFIG_FILE, user)
    print(f"今週のログ集計 {fmt_units(used)} = {args.percent}% → 週間枠 ≈ {fmt_units(budget)} として保存した")


def cmd_config(args):
    user = load_json(CONFIG_FILE, {})
    if args.key is None:
        print(json.dumps({**load_config()}, ensure_ascii=False, indent=2))
        print(f"\n設定ファイル: {CONFIG_FILE}")
        return
    if args.key not in DEFAULT_CONFIG:
        sys.exit(f"不明なキー: {args.key}")
    if args.value is None:
        print(json.dumps(load_config().get(args.key), ensure_ascii=False))
        return
    try:
        val = json.loads(args.value)
    except json.JSONDecodeError:
        val = args.value
    user[args.key] = val
    save_json(CONFIG_FILE, user)
    print(f"{args.key} = {json.dumps(val, ensure_ascii=False)}")


def _find(d, *names):
    for n in names:
        if isinstance(d, dict) and n in d:
            return d[n]
    return None


def cmd_statusline(args):
    """Claude Code の statusLine コマンドとして使う。

    stdin の JSON に rate_limits（週間/5時間の使用率）が含まれていればスナップショットとして保存し、
    1行のステータスを出力する。含まれていなければ待機タスク数だけ表示する。
    """
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        data = {}
    rl = _find(data, "rate_limits", "rateLimits") or {}
    week = _find(rl, "seven_day", "sevenDay", "weekly", "week") or {}
    five = _find(rl, "five_hour", "fiveHour", "session") or {}

    def pct_of(x):
        v = _find(x, "used_percentage", "usedPercentage", "utilization", "used_pct", "percent")
        if v is None:
            return None
        v = float(v)
        return v * 100 if v <= 1.0 and "utilization" in x else v

    snap = {"captured_at": now_local().isoformat(),
            "seven_day_pct": pct_of(week), "seven_day_resets_at": _find(week, "resets_at", "resetsAt"),
            "five_hour_pct": pct_of(five), "five_hour_resets_at": _find(five, "resets_at", "resetsAt")}
    if snap["seven_day_pct"] is not None or snap["five_hour_pct"] is not None:
        save_json(SNAPSHOT_FILE, snap)

    n = len(pending_tasks(load_queue()))
    parts = []
    if snap["seven_day_pct"] is not None:
        parts.append(f"週 {snap['seven_day_pct']:.0f}%")
    if snap["five_hour_pct"] is not None:
        parts.append(f"5h {snap['five_hour_pct']:.0f}%")
    parts.append(f"tq {n}件")
    print(" | ".join(parts))


def cmd_cron(args):
    py = sys.executable or "python3"
    me = os.path.abspath(__file__)
    log = os.path.join(DATA_DIR, "tick.log")
    path_dir = os.path.dirname(subprocess.run(["sh", "-c", "command -v claude"], capture_output=True,
                                               text=True).stdout.strip() or "/usr/local/bin/claude")
    print("# crontab -e に次の1行を追加（1時間ごとに判定・実行）")
    print(f"7 * * * * PATH={path_dir}:/usr/bin:/bin {shlex.quote(py)} {shlex.quote(me)} tick >> {shlex.quote(log)} 2>&1")


def main(argv=None):
    p = argparse.ArgumentParser(prog="tq", description="週間トークン枠を余らせないための低優先度タスクキュー")
    sp = p.add_subparsers(dest="cmd", required=True)

    a = sp.add_parser("add", help="タスクを積む")
    a.add_argument("prompt")
    a.add_argument("--cwd", help="実行ディレクトリ（既定: カレント）")
    a.add_argument("-p", "--priority", type=int, default=3, help="1〜5、大きいほど先に流す（既定3）")
    a.add_argument("-e", "--estimate", type=float, help="見積もりユニット（既定: 過去実績から推定）")
    a.add_argument("--model")
    a.add_argument("--permission-mode", help="claude -p の --permission-mode（既定: config）")
    a.add_argument("--allowed-tools", help='例: "Read,Edit,Bash(git diff:*)"')
    a.add_argument("--note")
    a.set_defaults(func=cmd_add)

    l = sp.add_parser("list", help="キューを表示")
    l.add_argument("-a", "--all", action="store_true", help="完了分も表示")
    l.set_defaults(func=cmd_list)

    r = sp.add_parser("rm", help="タスクを削除")
    r.add_argument("ids", nargs="+")
    r.set_defaults(func=cmd_rm)

    rt = sp.add_parser("retry", help="失敗したタスクを再キュー")
    rt.add_argument("ids", nargs="+")
    rt.set_defaults(func=cmd_retry)

    sp.add_parser("status", help="今週の使用量と放出判定").set_defaults(func=cmd_status)

    t = sp.add_parser("tick", help="余りそうならキューを流す（cron 用）")
    t.add_argument("--dry-run", action="store_true")
    t.add_argument("--force", action="store_true", help="判定を無視して先頭1件を流す")
    t.set_defaults(func=cmd_tick)

    c = sp.add_parser("calibrate", help="/usage の週間使用率(%%)から週間枠を推定")
    c.add_argument("percent", type=float)
    c.set_defaults(func=cmd_calibrate)

    cf = sp.add_parser("config", help="設定の表示・変更")
    cf.add_argument("key", nargs="?")
    cf.add_argument("value", nargs="?")
    cf.set_defaults(func=cmd_config)

    sp.add_parser("statusline", help="statusLine 用（使用率スナップショットを保存）").set_defaults(func=cmd_statusline)
    sp.add_parser("cron", help="crontab 用の行を表示").set_defaults(func=cmd_cron)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
