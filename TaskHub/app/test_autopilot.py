"""用量自動駕駛的測試：python TaskHub/app/test_autopilot.py。在暫存資料夾的小屋副本跑，不動真資料，也不會真的呼叫 Gemini。"""
import sys, os, json, shutil, subprocess, tempfile, time
from pathlib import Path
SRC = Path(__file__).resolve().parent.parent
TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
C = os.path.realpath(TMP.name)
for d in ("app", "config"):
    shutil.copytree(SRC / d, Path(C) / d, ignore=shutil.ignore_patterns("__pycache__"))
(Path(C) / "config" / "autopilot.json").unlink(missing_ok=True)
os.mkdir(C + "/data")
for f in ("tasks.json", "team.json"):
    shutil.copy(SRC / "app" / "testdata" / f, C + "/data")
sys.stdout.reconfigure(encoding="utf8")
for k in [k for k in os.environ if k.startswith(("TASKHUB", "ANTIGRAVITY"))]:
    del os.environ[k]
os.environ["TASKHUB_GEMINI_CLI"] = sys.executable  # 讓 gemini_cli() 有值；真正的呼叫都換成假的
sys.path.insert(0, C + "/app")
import hubcore as hc
import usage
import autopilot as ap
assert os.path.normcase(str(hc.DATA)).startswith(os.path.normcase(os.path.abspath(C))), hc.DATA
n = 0
def ok(c, what):
    global n; n += 1
    print("ok " if c else "FAIL", what)
    if not c: sys.exit(1)
NOW = time.time()
def iso(t): return time.strftime("%Y-%m-%dT%H:%M:%S+08:00", time.localtime(t))
def reset(pct=93.0, week=20.0, **st):
    db = json.load(open(hc.F_TASKS, encoding="utf8"))
    for t in db["tasks"]:
        if t.get("status") in ("in_progress", "blocked"):
            t["status"] = "todo"; t.pop("assignee", None)
    hc.write_json(hc.F_TASKS, db)
    team = json.load(open(hc.F_TEAM, encoding="utf8"))
    for k, a in team["agents"].items():
        for x in ("operator", "usagePause", "usageHold", "autoGemini", "proc", "limit", "useNag", "useNagWeek"):
            a.pop(x, None)
        a["state"] = st.get(k.replace("-", "_"), "resting"); a["lastSeen"] = hc.now_iso()
    for x in ("autoGeminiState", "weekNotified", "usageNotified"):
        team.pop(x, None)
    hc.write_json(hc.F_TEAM, team)
    hc.write_json(hc.F_MSGS, {"next": 1, "messages": []})
    hc.write_json(usage.F_USAGE, {"five_hour": {"pct": pct, "resets_at": NOW + 3600, "at": int(NOW)},
                                  "seven_day": {"pct": week, "resets_at": NOW + 86400 * 3, "at": int(NOW)}})
def team(): return hc.Hub().team
def ag(name): return hc.Hub().agent(name)
def owner_mail(): return [m for m in hc.Hub().msgs["messages"] if m["to"] == "owner"]
def give_task(name):
    db = json.load(open(hc.F_TASKS, encoding="utf8"))
    t = db["tasks"][0]; t.update(status="in_progress", assignee=name)
    hc.write_json(hc.F_TASKS, db)
CONV = "00000000-0000-4000-8000-000000000001"
calls = []
def fake_start(prompt, model="pro", title=""):
    calls.append(("start", title, prompt)); return json.dumps({"response": {"newConversation": {"conversationId": CONV}}})
def fake_send(conv, text, title=""):
    calls.append(("send", conv, text)); return "{}"
def bad_start(*a, **k): raise hc.HubError("連不上 Antigravity")
def notfound_send(*a, **k): raise hc.HubError("Gemini 回傳錯誤：trajectory not found: x")

# ---- 設定
cfg = ap.settings()
ok(cfg["autoGeminiAt"] == 0 and cfg["autoGeminiRoles"] == [] and cfg["autoWake"] and cfg["wakeRoles"] == ["pm"], " 預設不自動交給 Gemini、重置後叫醒")
ok(usage.lines() == usage.lines(role="dev") == (85.0, 90.0) and usage.lines(role="pm") == (85.0, 90.0, 97.0), "5 小時：一般 85／90、pm 85／90／97")
ok(usage.lines("seven_day") == (90.0, 95.0) and usage.lines("seven_day", "pm") == (90.0, 95.0, 97.0), "週：一般 90／95、pm 90／95／97")
(Path(C) / "config" / "autopilot.json").write_text('{"usageAt": [80, 88], "usageWeekPmAt": 99}', encoding="utf8")
ok(usage.lines() == (80.0, 88.0) and usage.lines("seven_day", "pm") == (90.0, 95.0, 99.0), "門檻可在 config/autopilot.json 調整")
(Path(C) / "config" / "autopilot.json").unlink()
reset(pm_1="idle"); ok(ap.auto_gemini(start=fake_start, targets=lambda: [1]) == {} and not ag("pm-1").get("operator"), "預設設定：93% 不交給 Gemini")
os.environ["TASKHUB_AUTO_GEMINI_ROLES"] = "pm,qa"; os.environ["TASKHUB_AUTO_GEMINI_AT"] = "0"
ok(ap.settings()["autoGeminiRoles"] == ["pm", "qa"] and ap.settings()["autoGeminiAt"] == 0, "環境變數覆寫")
del os.environ["TASKHUB_AUTO_GEMINI_ROLES"]
reset(pm_1="idle"); ok(ap.auto_gemini(start=fake_start, targets=lambda: [1]) == {}, "設 0 → 不自動交")
del os.environ["TASKHUB_AUTO_GEMINI_AT"]
(Path(C) / "config" / "autopilot.json").write_text('{"autoGeminiAt": 95}', encoding="utf8")
ok(ap.settings()["autoGeminiAt"] == 95, "config/autopilot.json 覆寫")
(Path(C) / "config" / "autopilot.json").unlink()
# (a) 是選用功能：以下用設定檔打開它再測
(Path(C) / "config" / "autopilot.json").write_text('{"autoGeminiAt": 92, "autoGeminiRoles": ["pm"]}', encoding="utf8")

# ---- (a) 自動交給 Gemini
reset(pct=80, pm_1="idle"); ok(ap.auto_gemini(start=fake_start, targets=lambda: [1]) == {}, "80% 不交")
reset(pm_1="working"); ok(ap.auto_gemini(start=fake_start, targets=lambda: [1]) == {}, "pm 還在跑 → 等他結束回合")
reset(pm_1="resting"); ok(ap.auto_gemini(start=fake_start, targets=lambda: [1]) == {}, "pm 沒開視窗 → 不交")
reset(pm_1="idle", dev_1="idle"); calls.clear()
r = ap.auto_gemini(start=fake_start, targets=lambda: [1])
op = ag("pm-1").get("operator") or {}
ok(r == {"ok": ["pm-1"]} and op.get("by") == "Gemini" and op.get("auto") and op.get("conv") == CONV, "93% pm 待命 → 接手、記下對話 id")
ok(not ag("dev-1").get("operator"), "dev 不交（程式留給 Claude）")
ok(calls and calls[0][1] == "TaskHub pm-1" and "takeover --operator Gemini --no-open" in calls[0][2], "開工提示送進 Antigravity")
ok(any("已自動把 pm-1 交給 Gemini" in m["subject"] for m in owner_mail()), "通知屋主")
ok(ag("pm-1").get("usagePause"), "標記因用量暫停（重置後問屋主）")
ok(ap.auto_gemini(start=fake_start, targets=lambda: [1]) == {}, "已接手 → 不重複")
with hc.transaction() as h: h.takeover("pm-1", "Gemini", "pm-1")
op = ag("pm-1")["operator"]
ok(op.get("conv") == CONV and op.get("auto") and op["actor"] == "pm-1", "Gemini 照提示再 takeover 一次 → 保留 conv／auto")
with hc.transaction() as h: h.handback("pm-1", "owner"); h.agent("pm-1")["state"] = "idle"; h.touch("team")
ok(ap.auto_gemini(start=fake_start, targets=lambda: [1]) == {}, "屋主同一窗口收回 → 不再自動交")

reset(pm_1="limited")
r = ap.auto_gemini(start=fake_start, targets=lambda: [])
ok(r == {"noAntigravity": ["pm-1"]} and not ag("pm-1").get("operator"), "Antigravity 沒開 → 不接手")
ok(len(owner_mail()) == 1 and "Antigravity 沒開" in owner_mail()[0]["subject"], "寄屋主一封")
ok(ap.auto_gemini(start=fake_start, targets=lambda: []) == {}, "5 分鐘內不再試")
ok(ap.auto_gemini(now=NOW + 400, start=fake_start, targets=lambda: []) == {"noAntigravity": ["pm-1"]} and len(owner_mail()) == 1, "5 分鐘後再試，不重複寄信")
ok(ap.auto_gemini(now=NOW + 800, start=fake_start, targets=lambda: [1]) == {"ok": ["pm-1"]}, "Antigravity 開了 → 接手")

reset(pm_1="asleep")
r = ap.auto_gemini(start=bad_start, targets=lambda: [1])
ok(r == {"fail": ["pm-1"]} and not ag("pm-1").get("operator") and ag("pm-1")["state"] == "asleep", "開對話失敗 → 交還、維持休息")
ok(any("自動交給 Gemini 失敗" in m["subject"] for m in owner_mail()), "失敗通知屋主")

# ---- (c) 推信給接手中的 Gemini
reset(pm_1="idle"); ap.auto_gemini(start=fake_start, targets=lambda: [1])
with hc.transaction() as h:
    m = h.send("dev-2", "pm-1", "question", "T29 要誰做", "x")
    m2 = h.send("dev-2", "pm-1", "info", "剛寄的", "y")
calls.clear()
ok(ap.push_gemini_mail(send=fake_send, start=fake_start) == {}, "剛寄的信先不推（給 wait 時間）")
r = ap.push_gemini_mail(now=NOW + 200, send=fake_send, start=fake_start)
ok(r == {"pm-1": "send"} and calls[0][0] == "send" and calls[0][1] == CONV, "超過 90 秒 → send-message 進同一段對話")
ok(f"#{m['id']} dev-2：T29" in calls[0][2] and "--as pm-1 inbox" in calls[0][2] and "wait --timeout 540" in calls[0][2], "推的內容：信件清單＋inbox＋工作循環")
ok(set(ag("pm-1")["operator"]["pushed"]) == {m["id"], m2["id"]}, "記下推過的信")
calls.clear(); ok(ap.push_gemini_mail(now=NOW + 300, send=fake_send, start=fake_start) == {} and not calls, "同一封不重推")
with hc.transaction() as h: h.send("qa-1", "@pm", "request", "看一下", "z")
r = ap.push_gemini_mail(now=NOW + 400, send=notfound_send, start=fake_start)
ok(r == {"pm-1": "new"} and calls[-1][0] == "start" and "takeover" in calls[-1][2], "對話不見了 → 開新對話（附開工提示）")
with hc.transaction() as h: h.send("qa-1", "pm-1", "request", "再一封", "z")
calls.clear()
with hc.transaction() as h: h.agent("pm-1")["operator"].pop("conv"); h.touch("team")
r = ap.push_gemini_mail(now=NOW + 600, send=fake_send, start=bad_start)
ok(r == {"pm-1": "fail"} and ag("pm-1")["operator"].get("pushRetryAt"), "沒有對話又開不成 → 5 分鐘後再試")
ok(ap.push_gemini_mail(now=NOW + 700, send=fake_send, start=fake_start) == {}, "重試前不動")
ok(ap.push_gemini_mail(now=NOW + 1000, send=fake_send, start=fake_start) == {"pm-1": "new"}, "時間到 → 再試成功")
with hc.transaction() as h: h.mark_read("pm-1", h.inbox("pm-1", unread_only=True))
with hc.transaction() as h: h.send("qa-1", "pm-1", "info", "讀過的", "z"); h.mark_read("pm-1", h.inbox("pm-1", unread_only=True))
ok(ap.push_gemini_mail(now=NOW + 2000, send=fake_send, start=fake_start) == {}, "Gemini 自己讀過（wait／inbox）→ 不推")
#：agy CLI 終端接手（沒有 conv）而且終端還活著 → 不開新的 agy 分頁，只記成推過
import proc as _proc
_me = _proc.info(os.getpid())
with hc.transaction() as h:
    h.agent("pm-1")["operator"].pop("conv", None)
    h.agent("pm-1")["operator"]["terms"] = [{"launcher": os.getpid(), "launcherT": _me["t"], "agy": 1, "agyT": 1}]
    h.touch("team")
    m3 = h.send("qa-1", "pm-1", "request", "終端開著", "z")
calls.clear()
r = ap.push_gemini_mail(now=NOW + 3000, send=fake_send, start=fake_start)
ok(r == {"pm-1": "term"} and not calls and m3["id"] in ag("pm-1")["operator"]["pushed"], "agy 終端還開著、沒有 conv → 不開新分頁（等他 wait 收信）")
with hc.transaction() as h:
    h.agent("pm-1")["operator"]["terms"] = [{"launcher": 999999, "launcherT": 1, "agy": 999998, "agyT": 1}]
    h.touch("team")
    h.send("qa-1", "pm-1", "request", "終端關了", "z")
r = ap.push_gemini_mail(now=NOW + 4000, send=fake_send, start=fake_start)
ok(r == {"pm-1": "new"} and calls and calls[-1][0] == "start", "agy 終端都關了 → 照舊開新的")

# ---- (b) 重置後叫醒
def pause(name, state, reset_at=NOW - 120, **extra):
    with hc.transaction() as h:
        a = h.agent(name); a["state"] = state; a["usagePause"] = {"at": iso(NOW - 3600), "reset": reset_at, **extra}
        h.touch("team")
reset(pct=5)
pause("pm-1", "idle"); pause("dev-1", "asleep"); give_task("dev-1"); pause("dev-2", "idle"); pause("qa-1", "idle", reset_at=NOW + 600)
reopened = []
r = ap.wake_after_reset(lambda n: reopened.append(n))
ok(r["mail"] == ["pm-1"] and r["skip"] == ["dev-2"] and r["manual"] == ["dev-1"], "pm 在等信 → 寄信；dev-2 沒事 → 不叫；dev-1 視窗不是小屋開的 → 請屋主")
ok(any(m["to"] == "pm-1" and "用量已重置" in m["subject"] for m in hc.Hub().msgs["messages"]), "寄給 pm-1 的叫醒信")
ok(ag("qa-1").get("usagePause") and not ag("pm-1").get("usagePause"), "還沒到重置時間的不動；叫過的清掉標記")
om = owner_mail()[-1]
ok("已叫醒：pm-1" in om["body"] and "dev-1" in om["body"], "通知屋主結果")
ok(ap.wake_after_reset(lambda n: reopened.append(n)) == {}, "不重複")

reset(pct=5)
pause("dev-1", "limited"); give_task("dev-1")
with hc.transaction() as h:
    h.agent("dev-1")["proc"] = {"pid": os.getpid(), "sid": "00000000-0000-4000-8000-000000000002"}; h.touch("team")
import proc as _proc
_orig = _proc.status; _proc.status = lambda p: {"kind": "ok"} if p else {"kind": "none"}
try:
    r = ap.wake_after_reset(lambda n: reopened.append(n))
finally:
    _proc.status = _orig
ok(r["reopen"] == ["dev-1"] and reopened == ["dev-1"], "碰到上限、視窗停著 → --resume 開回")

reset(pct=5)
pause("pm-1", "working")
with hc.transaction() as h: h.takeover("pm-1", "Gemini", "taskhub", force=True)
r = ap.wake_after_reset(lambda n: reopened.append(n))
ok(r["ask"] == ["pm-1"] and ag("pm-1").get("operator") and "要收回給 Claude 嗎" in owner_mail()[-1]["body"], "Gemini 接手中 → 不動，問屋主要不要收回")

reset(pct=5, week=99)
pause("pm-1", "idle")
r = ap.wake_after_reset(lambda n: reopened.append(n))
ok(r == {"week": ["pm-1"]} and ag("pm-1").get("usagePause") and "7 天用量" in owner_mail()[-1]["subject"], "7 天用量 99% → 先不叫醒，通知屋主")
ap.wake_after_reset(lambda n: reopened.append(n)); ok(len(owner_mail()) == 1, "7 天通知只寄一次")

reset(pct=5)
with hc.transaction() as h: h.agent("pm-1")["usagePause"] = {"at": iso(NOW - 6 * 3600), "reset": None}; h.agent("pm-1")["state"] = "idle"; h.touch("team")
ok(ap.wake_after_reset(lambda n: None).get("mail") == ["pm-1"], "沒有重置時間 → 暫停 5 小時後叫醒")

# ---- hubcore／hub.py 的標記與 hooks
reset(pct=50)
with hc.transaction() as h: h.mark_failure("dev-1", "rate_limit", "You've hit your limit · resets 2am")
ok((ag("dev-1").get("usagePause") or {}).get("why") == "limit", "碰到用量上限 → 標記暫停")

def hook(event, who, payload=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("TASKHUB")}
    env.update(PYTHONIOENCODING="utf8", TASKHUB_AGENT=who, TASKHUB_IDLE_WAIT="0", TASKHUB_GEMINI_CLI=sys.executable)
    return subprocess.run([sys.executable, C + "/app/hub.py", "hook", event], input=json.dumps(payload or {"session_id": "s-" + who}),
                          capture_output=True, text=True, encoding="utf8", env=env, timeout=60)

reset(pct=98, pm_1="working"); give_task("pm-1")
r = hook("UserPromptSubmit", "pm-1")
ok("用量安全線" in r.stdout and "自動把你交給 Gemini" in r.stdout and "自動叫醒你" in r.stdout, "有開自動交接：pm 最後一級提醒會寫自動交給 Gemini")
(Path(C) / "config" / "autopilot.json").unlink()  # 以下都是預設設定

# ----：90% 其他人停工、pm 節省模式、97% pm 停工
reset(pct=86, dev_1="working"); give_task("dev-1")
r = hook("UserPromptSubmit", "dev-1")
ok("只是提醒" in r.stdout and "不要因此停下" in r.stdout and "到 90%" in r.stdout and "status idle" not in r.stdout and not ag("dev-1").get("usagePause"), "85% 只是提醒、不要求停下")
reset(pct=86, dev_1="working"); give_task("dev-1")
r = hook("Stop", "dev-1")
ok("用量" not in r.stdout, "85% 時 Stop 不為提醒多花一個回合")
reset(pct=90, dev_1="working"); give_task("dev-1")
r = hook("UserPromptSubmit", "dev-1")
ok("用量安全線" in r.stdout and "status idle" in r.stdout and "屋主或 pm 可能把你交給 Gemini" in r.stdout and "有進行中任務或待回覆的信時" in r.stdout
   and (ag("dev-1").get("usagePause") or {}).get("why") == "alert", "90%：pm 以外的成員寫交接停下、標記暫停")
ok(any("pm 以外的成員" in m["body"] for m in owner_mail()), "90% 屋主通知寫明 pm 節省模式")
reset(pct=89, dev_1="working"); give_task("dev-1")
ok("用量安全線" not in hook("UserPromptSubmit", "dev-1").stdout, "89% 還不停")

reset(pct=86, pm_1="working")
r = hook("UserPromptSubmit", "pm-1")
ok("只是提醒" in r.stdout and "到 90% 改成節省模式" in r.stdout and "Gemini" not in r.stdout, "pm 85%：只是提醒，說明 90／97")
reset(pct=93, pm_1="working")
with hc.transaction() as h:
    info = h.send("dev-1", "pm-1", "info", "已認領", "x")
    unl = h.send(hc.SYSTEM, "pm-1", "info", "T98 已完成，解鎖", "x", urgent=True)
hh = hc.Hub()
ok(hh.saving("pm-1") and not hh.saving("dev-1") and hh.wake_mail("pm-1") == [], "節省模式：成員的 info、系統回報不叫醒 pm")
r = hook("PostToolUse", "pm-1")
ok("節省模式" in r.stdout and "不叫醒 Claude 成員" in r.stdout and '需求' in r.stdout and "takeover" in r.stdout and "已認領" not in r.stdout
   and not ag("pm-1").get("usagePause"), "pm 93%：節省模式提醒（寫明叫 Gemini 的做法）、不送 info、不標記停工")
r = hook("UserPromptSubmit", "pm-1")
ok("另有 2 封 info 先排著" in r.stdout and "已認領" not in r.stdout, "屋主打字時只說排著幾封")
with hc.transaction() as h:
    boss = h.send(hc.OWNER, "pm-1", "info", "屋主的話", "x")
    req = h.send("dev-1", "pm-1", "request", "白名單卡住了", "x")
    gem = h.send("gemini", "pm-1", "info", "Gemini 回覆：做完了", "x")
want = [boss["id"], req["id"], gem["id"]]
ok([m["id"] for m in hc.Hub().wake_mail("pm-1")] == want, "屋主的信、要回覆的信、Gemini 交回的成果照樣叫醒，只帶這些")
r = hook("Stop", "pm-1")
ok("屋主的話" in r.stdout and "白名單卡住了" in r.stdout and "已認領" not in r.stdout, "Stop 送要處理的信")
ok(all("pm-1" not in hc.Hub().message(m["id"])["readBy"] for m in (info, unl)), "排著的 info 保持未讀")
# pm 用得到 Gemini 指令：休息中、因用量停下的成員可直接 takeover
with hc.transaction() as h:
    h.agent("dev-2")["state"] = "resting"
    h.agent("dev-3").update(state="idle", usagePause={"at": hc.now_iso(), "reset": int(NOW + 3600), "why": "alert"})
    h.touch("team")
    h.takeover("dev-2", "Gemini", "pm-1")
    h.takeover("dev-3", "Gemini", "pm-1")
ok(ag("dev-2").get("operator") and ag("dev-3").get("operator"), "休息中、因用量停下的成員：不用 --force 就能交給 Gemini")
# 屋主寄給休息中的成員：不通知節省中的 pm，面板提示屋主
with hc.transaction() as h:
    h.agent("dev-2")["state"] = "resting"; h.touch("team")
    m = h.send(hc.OWNER, "dev-2", "question", "在嗎", "x")
ok(m.get("ownerWake") and not any(x.get("wake") and x["wake"]["for"] == m["id"] for x in hc.Hub().msgs["messages"]), "節省中：屋主的信不叫 pm 去叫人，改在面板提示")
import permwatch
with hc.transaction() as h:
    h.agent("dev-1")["perm"] = {"source": "claude", "at": hc.now_iso(), "tool": "Bash"}; h.touch("team")
    permwatch.send_notice(h, "dev-1")
ok(hc.Hub().msgs["messages"][-1]["to"] == "owner", "節省中：權限卡住改通知屋主")
with hc.transaction() as h:
    h.takeover("pm-1", "Gemini", "owner", force=True)
ok(not hc.Hub().saving("pm-1"), "Gemini 接手中的 pm 不套用節省模式")
reset(pct=50, pm_1="idle")
with hc.transaction() as h: h.send("dev-1", "pm-1", "request", "一般請求", "x")
ok(not hc.Hub().saving("pm-1") and len(hc.Hub().wake_mail("pm-1")) == 1, "用量正常時照舊叫醒")

reset(pct=97, pm_1="working")
r = hook("UserPromptSubmit", "pm-1")
ok("用量安全線" in r.stdout and "待屋主決定的事" in r.stdout and "status idle" in r.stdout and "重置後小屋會自動叫醒你，" in r.stdout
   and "自動把你交給 Gemini" not in r.stdout and (ag("pm-1").get("usagePause") or {}).get("why") == "alert", "pm 97%：寫交接停下、重置後叫醒、不自動交 Gemini")
ok(ap.auto_gemini(start=fake_start, targets=lambda: [1]) == {}, "97% 也不自動交給 Gemini")
reset(pct=98, pm_1="working")
r = hook("Stop", "pm-1")
ok(r.returncode == 0 and "用量安全線" not in r.stdout, "沒有任務的 pm：Stop 不為提醒多花回合")
ok(ap.pm_usage_hold() == {"pm-1": "pause"} and ag("pm-1")["usagePause"]["why"] == "idle" and any("停工線" in m["body"] for m in owner_mail()),
   "97% pm 停著 → 小屋直接標停工並通知屋主")
reset(pct=93, pm_1="idle", dev_1="idle")
ok(ap.pm_usage_hold() == {"pm-1": "hold"} and ag("pm-1")["usageHold"]["reset"] == int(NOW + 3600) and not ag("pm-1").get("usagePause")
   and ap.pm_usage_hold() == {}, "93% → 只記 usageHold（一次）")
pause("dev-1", "idle"); give_task("dev-1")
ok(ap.wake_after_reset(lambda n: None) == {} and ag("dev-1").get("usagePause"), "用量還在 90% 以上 → 不叫醒停下的成員")
with hc.transaction() as h: h.send("dev-1", "pm-1", "request", "排著的", "x")
hc.write_json(usage.F_USAGE, {"five_hour": {"pct": 5, "resets_at": NOW + 9 * 3600, "at": int(NOW)}})
r = ap.wake_after_reset(lambda n: None, now=NOW + 3700)
ok(r.get("mail") == ["dev-1"] or "dev-1" in r.get("manual", []), "5 小時重置後才叫醒停下的成員")
reset(pct=5, pm_1="idle")
with hc.transaction() as h:
    h.agent("pm-1")["usageHold"] = {"at": iso(NOW - 3600), "reset": NOW - 120}; h.touch("team")
    h.send("dev-1", "pm-1", "request", "排著的", "x")
r = ap.wake_after_reset(lambda n: None)
ok(r["mail"] == ["pm-1"] and not ag("pm-1").get("usageHold"), "重置後：節省模式的 pm 有排著的信 → 叫醒")
reset(pct=5, pm_1="asleep")
with hc.transaction() as h: h.agent("pm-1")["usageHold"] = {"at": iso(NOW - 3600), "reset": NOW - 120}; h.touch("team")
r = ap.wake_after_reset(lambda n: None)
ok(r["skip"] == ["pm-1"] and not owner_mail() and not ag("pm-1").get("usageHold"), "重置後沒有排著的信 → 不叫、不寄屋主")
ok(any(m["to"] == "pm-1" and "節省模式解除" in m["subject"] for m in hc.Hub().msgs["messages"]), "：仍留 info 給 pm 告知節省模式解除")


# ----：週額度
reset(pct=10, week=91, dev_1="working"); give_task("dev-1")
r = hook("UserPromptSubmit", "dev-1")
ok("7 天（週）用量約 91%" in r.stdout and "只是提醒" in r.stdout and "5 小時" not in r.stdout and not ag("dev-1").get("usagePause"), "週 90%：只是提醒，寫明是週額度")
reset(pct=10, week=89, dev_1="working"); give_task("dev-1")
ok("用量" not in hook("UserPromptSubmit", "dev-1").stdout, "週 89%：還不提醒")
reset(pct=10, week=95, dev_1="working"); give_task("dev-1")
r = hook("UserPromptSubmit", "dev-1")
p = ag("dev-1").get("usagePause") or {}
ok("用量安全線" in r.stdout and "7 天（週）用量約 95%" in r.stdout and "週額度重置後" in r.stdout and p.get("reset") == int(NOW + 86400 * 3), "週 95%：停下，重置時間記週額度")
ok(any("7 天（週）用量已到 95%" in m["subject"] and "pm 以外的成員" in m["body"] for m in owner_mail()), "週額度屋主通知")
ok("用量" not in hook("UserPromptSubmit", "dev-1").stdout, "同一級不重複提醒")
d = json.load(open(usage.F_USAGE, encoding="utf8")); d["five_hour"]["pct"] = 86; hc.write_json(usage.F_USAGE, d)
ok("照常工作" not in hook("UserPromptSubmit", "dev-1").stdout, "週已停工時，5 小時 85% 不會叫他照常工作")
with hc.transaction() as h: h.agent("dev-1")["state"] = "idle"; h.touch("team")
ok(ap.wake_after_reset(lambda n: None, now=NOW + 7200) == {}, "5 小時重置了、週還沒 → 不叫醒")
ok(ap.wake_after_reset(lambda n: None, now=NOW + 86400 * 3 + 120).get("manual") == ["dev-1"] or ag("dev-1").get("usagePause") is None, "週重置後才叫醒")
reset(pct=10, week=94, pm_1="working")
r = hook("UserPromptSubmit", "pm-1")
ok("pm 節省模式" not in r.stdout and "到 95% 改成節省模式" in r.stdout and not hc.Hub().saving("pm-1"), "週 94%：pm 還沒進節省模式")
reset(pct=10, week=96, pm_1="working")
r = hook("UserPromptSubmit", "pm-1")
ok("節省模式" in r.stdout and "7 天（週）用量約 96%" in r.stdout and hc.Hub().saving("pm-1"), "週 95～97：pm 節省模式")
pause("pm-1", "idle")
ok(ap.wake_after_reset(lambda n: None).get("mail") == ["pm-1"], "5 小時重置、週 96% → pm 仍叫醒（未到 pm 停工線）")
reset(pct=10, week=97, pm_1="working")
r = hook("UserPromptSubmit", "pm-1")
ok("用量安全線" in r.stdout and (ag("pm-1").get("usagePause") or {}).get("reset") == int(NOW + 86400 * 3), "週 97%：pm 停下，等週重置")

reset(pct=10, pm_1="working")
with hc.transaction() as h:
    h.takeover("pm-1", "Gemini", "taskhub", force=True)
    h.send("dev-2", "pm-1", "question", "被接手時寄的", "x")
r = hook("UserPromptSubmit", "pm-1")
ok("接手中" in r.stdout and "被接手時寄的" not in r.stdout, "被接手時 Claude 視窗：只提醒，不送信")
r = hook("PostToolUse", "pm-1")
r2 = hook("Stop", "pm-1")
ok(r2.returncode == 0 and "被接手時寄的" not in r2.stdout + r.stdout, "PostToolUse／Stop 也不送信")
ok("pm-1" not in hc.Hub().msgs["messages"][-1]["readBy"] and ag("pm-1")["state"] == "working", "信保持未讀、狀態不被 Claude 改掉")
with hc.transaction() as h: h.handback("pm-1", "owner")
r = hook("UserPromptSubmit", "pm-1")
ok("被接手時寄的" in r.stdout, "收回後 Claude 視窗照常收信")

print(f"\n全部 {n} 項通過")
