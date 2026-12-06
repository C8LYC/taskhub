"""／：看出哪位成員卡在權限詢問。

記在 team.agents.<名>.perm = {source, at, tool, …, msg?}，面板、team、brief 都看它；只偵測與通知，不替任何人按。

- Claude Code：Notification hook（notification_type=permission_prompt，詢問停了約 6 秒才觸發）呼叫 claude_prompt()。
  解除：下一次 PostToolUse／Stop／UserPromptSubmit 等 hook（hub.py 呼叫 clear()）；另外 tick() 看對話紀錄有沒有新的
  tool_result（拒絕或中斷時沒有 hook），以及 claude 底下有沒有詢問之後才開的程序（按了允許、指令還在跑）。
- agy（Gemini 接手）：讀 ~/.gemini/antigravity-cli/log/cli-*.log。出現「Surfacing tool confirmation」而之後沒有回應、
  沒有新的模型請求、對話沒有結束＝還在等。順便標出「終端開著、沒在等信、新信放很久沒讀、模型也沒在動」（a.deaf）。
"""
import datetime as dt
import os
import re
import time
from pathlib import Path

from hubcore import OWNER, SYSTEM, Hub, HubError, now_iso, transaction, ts

AGY_SHOW = 20      # agy 的詢問停這麼久才標示（剛跳出來就按掉的不閃一下）
NOTIFY_AFTER = 60  # 停這麼久才寄通知（人就在旁邊按掉的不寄）
DEAF_AFTER = 300   # agy 沒在等信、新信這麼久沒讀、模型也這麼久沒動靜＝提示「沒在等信」

SURFACE = re.compile(r'Surfacing tool confirmation: "(.*?)" at step (\d+)')
ANSWERED = re.compile(r"Responding to tool confirmation:.*?stepIdx=(\d+)|Tool confirmation at step (\d+) was resolved")
MOVED_ON = ("streamGenerateContent", "Stream goroutine exited")  # 模型繼續跑或對話結束：先前的詢問一定處理掉了
STAMP = re.compile(r"^[IWEF](\d\d)(\d\d) (\d\d):(\d\d):(\d\d)")


# ---------------------------------------------------------------- agy 紀錄檔
def log_dir() -> Path:
    return Path(os.environ.get("TASKHUB_AGY_LOGS") or Path.home() / ".gemini" / "antigravity-cli" / "log")


def _when(line, name) -> float:
    """紀錄行首的「I1129 11:30:04」→ 本機時間；年份取自檔名（cli-YYYYMMDD_…），跨年時加一。"""
    m = STAMP.match(line)
    f = re.search(r"cli-(\d{4})(\d\d)", name)
    if not m or not f:
        return 0.0
    mon, day, hh, mm, ss = (int(x) for x in m.groups())
    year = int(f.group(1)) + (1 if mon < int(f.group(2)) else 0)
    try:
        return dt.datetime(year, mon, day, hh, mm, ss).timestamp()
    except ValueError:
        return 0.0


def parse_log(text, name) -> dict:
    """{"pending": [{tool, step, since}]（舊到新）, "stream": 最後一次模型請求的時間, "pids": 這個檔裡的程序數}"""
    open_, stream, pids = {}, 0.0, set()
    for line in text.splitlines():
        if "tool confirmation" in line or "Tool confirmation" in line:
            m = SURFACE.search(line)
            if m:
                open_[int(m.group(2))] = {"tool": m.group(1), "step": int(m.group(2)), "since": _when(line, name)}
                continue
            m = ANSWERED.search(line)
            if m:
                open_.pop(int(m.group(1) or m.group(2)), None)
            continue
        if any(k in line for k in MOVED_ON):
            open_.clear()
            if MOVED_ON[0] in line:
                stream = _when(line, name) or stream
        elif "with pid " in line:
            pids.update(re.findall(r"with pid (\d+)", line))
    return {"pending": sorted(open_.values(), key=lambda x: x["since"]), "stream": stream, "pids": len(pids)}


_LOG_OF: dict = {}  # (紀錄資料夾, pid, 終端記錄時間) → 紀錄檔


def agy_log(pid, started="") -> dict | None:
    """pid 這個 agy 程序的紀錄解析結果；找不到紀錄檔回 None。同一秒開的兩個程序會寫同一個檔（shared）。"""
    d = log_dir()
    key = (str(d), int(pid), str(started))
    f = _LOG_OF.get(key)
    if not f or not f.is_file():
        f = None
        since = ts(started) - 600 if started else 0
        for cand in sorted(d.glob("cli-*.log"), reverse=True)[:100]:
            try:
                if cand.stat().st_mtime < since:
                    continue
                if re.search(rf"with pid {int(pid)}\b", cand.read_text(encoding="utf-8", errors="replace")):
                    f = _LOG_OF[key] = cand
                    break
            except OSError:
                continue
        if not f:
            return None
    try:
        res = parse_log(f.read_text(encoding="utf-8", errors="replace"), f.name)
    except OSError:
        return None
    res["shared"] = res["pids"] > 1
    return res


# ---------------------------------------------------------------- 記錄與解除
def claude_prompt(h, name, data) -> None:
    """Notification hook：這個 Claude 視窗停在權限詢問。同一次詢問（還沒解除）重複通知只更新內容。"""
    a = h.agent(name)
    if not a or a.get("operator"):
        return
    msg = str(data.get("message") or "")
    m = re.search(r"permission to use (.+?)\.?$", msg)
    old = a.get("perm") or {}
    path = str(data.get("transcript_path") or "")
    try:
        size = os.path.getsize(path) if path else 0
    except OSError:
        size = 0
    perm = {"source": "claude", "at": old.get("at") or now_iso(), "tool": (m.group(1) if m else "")[:60],
            "message": msg[:200], "sid": data.get("session_id") or "", "transcript": path, "size": size}
    if old.get("msg"):
        perm["msg"] = old["msg"]
    a["perm"] = perm
    h.touch("team")
    if not old:
        h.log(f"{h.who(name)} 停在權限詢問" + (f"（{perm['tool']}）" if perm["tool"] else ""))


def clear(h, name) -> bool:
    """詢問已經處理掉：拿掉標記，之前寄的通知標成已讀／已處理，不用再為它叫醒人。"""
    a = h.agent(name)
    perm = a.pop("perm", None) if a else None
    if not perm:
        return False
    h.touch("team")
    if perm.get("msg"):
        try:
            m = h.message(perm["msg"])
            if m["to"] == OWNER:
                h.resolve(m["id"], OWNER)  # 屋主的信：標成已處理
            else:
                h.mark_read(m["to"], [m])  # info 信本來就不用回；標成已讀，pm 不會再為它醒來
        except HubError:
            pass  # 信已經被清掉
    return True


def claude_resolved(a, rows) -> bool:
    """沒有 hook 可以告訴我們的情況：拒絕／中斷（對話紀錄多了 tool_result）、按了允許但指令還在跑、視窗沒了。"""
    perm = a.get("perm") or {}
    if a.get("operator") or a.get("state") == "resting":
        return True
    if perm.get("sid") and a.get("sid") and perm["sid"] != a["sid"]:
        return True
    try:
        if perm.get("transcript") and perm.get("size"):
            with open(perm["transcript"], "rb") as f:
                f.seek(perm["size"])
                if b'"tool_result"' in f.read(2_000_000):
                    return True
    except OSError:
        pass
    import proc
    p = a.get("proc")
    if p and proc.status(p)["kind"] == "dead":
        return True
    if p and rows is not None:
        for kid in proc.busy_children(p, rows=rows):
            i = proc.info(kid["pid"]) if kid.get("pid") else None
            # 跑超過 10 秒的才算（Claude 自己偶爾開的 git 之類一下就結束；短指令結束時本來就有 PostToolUse）
            if i and ts(perm.get("at")) < _unix(i["t"]) < time.time() - 10:
                return True
    return False


def _unix(filetime) -> float:
    """Windows FILETIME（1601 年起、100 奈秒）→ Unix 秒。"""
    return filetime / 1e7 - 11644473600


def notice(h, name) -> tuple:
    perm = h.agent(name)["perm"]
    since = time.strftime("%H:%M", time.localtime(ts(perm["at"])))
    tool = perm.get("tool") or "工具"
    if perm["source"] == "agy":
        where = f"電腦上標題「TaskHub {name}」的 agy 終端（電腦面板點他 →「🖥 跳到終端機」）"
    else:
        where = f"他的 Claude Code 視窗（或手機 Claude App 裡的「TaskHub {name}」）"
    body = (f"{h.who(name)} 從 {since} 起停在權限詢問（{tool}），按掉之前不會繼續做事、也收不到信。\n"
            f"要請屋主到{where}按允許或拒絕；小屋和其他成員都不能代按。"
            + ("\n（兩個 agy 終端寫同一個紀錄檔，這個判斷可能認錯人，請看一下畫面。）" if perm.get("shared") else "")
            + "\n解除後面板標示會自動消失，這封不用回。")
    return f"🔐 {name} 卡在權限詢問（{tool}，{since} 起）", body


def send_notice(h, name) -> None:
    """同一次詢問只寄一次：寄給醒著、自己沒卡住的 pm；沒有這樣的人就寄屋主（手機推播收得到）。"""
    pms = [n for n in h.active_of("pm") if n != name and not h.agent(n).get("perm") and not h.operator_of(n)
           and not h.saving(n)]  #：節省模式的 pm 收不到 info，改寄屋主
    pms += [n for n in h.agents_of("pm") if n != name and h.operator_of(n) and not h.agent(n).get("perm")
            and h.agent(n).get("state") in ("working", "idle")]
    subject, body = notice(h, name)
    m = h.send(SYSTEM, pms[0] if pms else OWNER, "info", subject, body, wake=False, urgent=True)
    h.agent(name)["perm"]["msg"] = m["id"]
    h.touch("team")


# ---------------------------------------------------------------- 伺服器背景檢查
def _agy_state(hub, name, a, now, rows_fn) -> tuple:
    """Gemini 接手中的成員：回傳 (perm 或 None, deaf 或 None)。"""
    import autopilot
    op = a.get("operator") or {}
    live = autopilot.live_terms(op)
    logs = [(t, agy_log(t["agy"], t.get("at"))) for t in live if t.get("agy")]
    logs = [(t, r) for t, r in logs if r]
    waits = [(w, t, r) for t, r in logs for w in r["pending"] if w["since"] and now - w["since"] >= AGY_SHOW]
    if waits:
        w, t, r = min(waits, key=lambda x: x[0]["since"])
        perm = {"source": "agy", "at": dt.datetime.fromtimestamp(w["since"]).astimezone().isoformat(timespec="seconds"),
                "tool": w["tool"], "pid": t["agy"], "step": w["step"]}
        if r["shared"]:
            perm["shared"] = True
        return perm, None
    if not logs or any(r["pending"] for _t, r in logs):
        return None, None
    old = [m for m in hub.wake_mail(name) if now - ts(m["at"]) >= DEAF_AFTER]
    if not old or any(now - r["stream"] < DEAF_AFTER for _t, r in logs if r["stream"]):
        return None, None
    import proc
    rows = rows_fn()
    if rows is None or autopilot.gemini_waiting(name, rows):
        return None, None
    if any(proc.busy_children(t, rows=rows, key="agy", exe="agy.exe") for t in live):
        return None, None
    return None, {"mails": [m["id"] for m in old][:20]}


def tick(now=None) -> dict:
    """autopilot 每輪呼叫。回傳 {成員: "wait"|"clear"|"notify"|"deaf"}（測試用）。"""
    now = now or time.time()
    hub = Hub()
    cache = {}

    def rows_fn():
        if "rows" not in cache:
            import proc
            cache["rows"] = proc._process_rows()
        return cache["rows"]

    plan = {}
    for name, a in hub.team["agents"].items():
        perm = a.get("perm")
        gem = (a.get("operator") or {}).get("by") == "Gemini"
        if gem:
            want, deaf = _agy_state(hub, name, a, now, rows_fn)
        else:
            want, deaf = perm, None
            if perm:
                if perm.get("source") != "claude" or claude_resolved(a, rows_fn()):
                    want = None
        same = bool(perm) and bool(want) and all(perm.get(k) == want.get(k) for k in ("source", "pid", "step"))
        due = bool(want) and not (same and perm.get("msg")) and now - ts(want["at"]) >= NOTIFY_AFTER
        had_deaf = a.get("deaf")
        if (perm and not same) or (want and not perm) or due or (had_deaf or {}).get("mails") != (deaf or {}).get("mails"):
            plan[name] = (perm, want, same, due, deaf)
    if not plan:
        return {}
    out = {}
    with transaction() as h:
        for name, (seen, want, same, due, deaf) in plan.items():
            a = h.agent(name)
            if not a:
                continue
            cur = a.get("perm")
            if (cur or {}).get("at") != (seen or {}).get("at"):
                continue  # 檢查期間 hook 改過了，下一輪再看
            if cur and not same:
                clear(h, name)
                out[name] = "clear"
            if want and not same:
                a["perm"] = dict(want)
                a["perm"].pop("msg", None)
                h.touch("team")
                h.log(f"{h.who(name)} 停在權限詢問（{want.get('tool') or '工具'}）")
                out[name] = "wait"
            if due and a.get("perm") and not a["perm"].get("msg"):
                send_notice(h, name)
                out[name] = "notify"
            if deaf:
                if (a.get("deaf") or {}).get("mails") != deaf["mails"]:
                    a["deaf"] = {"at": (a.get("deaf") or {}).get("at") or now_iso(), **deaf}
                    h.touch("team")
                    out.setdefault(name, "deaf")
            elif a.pop("deaf", None):
                h.touch("team")
    return out
