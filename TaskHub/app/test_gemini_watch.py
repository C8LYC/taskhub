"""Gemini 監控的測試：python TaskHub/app/test_gemini_watch.py。
在暫存資料夾的小屋副本跑，不動真資料、不開 agy、不呼叫 Gemini（probe／送訊息都換成假的）。
最後一段（有 agy 才跑）會真的開一次 agy acp 查用量，只讀不寫真資料。"""
import sys, os, json, shutil, tempfile, time
from pathlib import Path
SRC = Path(__file__).resolve().parent.parent
REAL_APP = Path(__file__).resolve().parent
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
os.environ["TASKHUB_GEMINI_CLI"] = sys.executable
os.environ["TASKHUB_AUTO_GEMINI_AT"] = "92"  # 起自動交給 Gemini 預設關閉，這裡打開來測交接流程
os.environ["TASKHUB_AUTO_GEMINI_ROLES"] = "pm"
sys.path.insert(0, C + "/app")
import hubcore as hc
import usage
import autopilot as ap
import gemini_watch as gw
assert os.path.normcase(str(gw.F_STATE)).startswith(os.path.normcase(os.path.abspath(C))), gw.F_STATE
n = 0


def ok(c, what):
    global n; n += 1
    print("ok " if c else "FAIL", what)
    if not c:
        sys.exit(1)


NOW = time.time()
CONV = "00000000-0000-4000-8000-000000000001"


def isoz(t): return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def quota_resp(five_rem=1.0, week_rem=0.7, five_reset=NOW + 3600, omit_five=False):
    b5 = {"bucketId": "gemini-5h", "window": "5h", "resetTime": isoz(five_reset)}
    if not omit_five:
        b5["remainingFraction"] = five_rem
    return {"response": {"groups": [
        {"displayName": "Gemini Models", "buckets": [
            {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": week_rem, "resetTime": isoz(NOW + 86400 * 5)}, b5]},
        {"displayName": "Claude and GPT models", "buckets": [
            {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 1}, {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 1}]}]}}


def reset_team(op_names=(), conv=CONV):
    team = json.load(open(hc.F_TEAM, encoding="utf8"))
    for k, a in team["agents"].items():
        for x in ("operator", "usagePause", "autoGemini", "proc", "limit"):
            a.pop(x, None)
        a["state"] = "resting"; a["lastSeen"] = hc.now_iso()
    for name in op_names:
        team["agents"][name]["operator"] = {"by": "Gemini", "at": hc.now_iso(), "actor": "owner", **({"conv": conv} if conv else {})}
        team["agents"][name]["state"] = "working"
    team.pop("autoGeminiState", None)
    hc.write_json(hc.F_TEAM, team)
    hc.write_json(hc.F_MSGS, {"next": 1, "messages": []})
    gw.F_STATE.unlink(missing_ok=True)


# ---- 解析
q = gw.parse_quota(quota_resp(five_rem=0.25, week_rem=0.7))
ok(q["gemini"]["five"]["pct"] == 75.0 and q["gemini"]["week"]["pct"] == 30.0, "parse_quota：剩 25% → 已用 75%、週 30%")
ok(abs(q["gemini"]["five"]["reset"] - (NOW + 3600)) < 2, "parse_quota：重置時間換成 unix 秒")
ok(q["third"]["five"]["pct"] == 0.0 and q["third"]["week"]["reset"] is None, "parse_quota：Claude／GPT 另一組、沒重置時間是 None")
ok(gw.parse_quota(quota_resp(omit_five=True))["gemini"]["five"]["pct"] == 100.0, "parse_quota：protobuf 省略 remainingFraction＝剩 0＝用了 100%")
ok(gw.parse_quota({}) == {} and gw.parse_quota({"response": {}}) == {}, "parse_quota：空回應")
tr = {"trajectorySummaries": {"a": {"status": "CASCADE_RUN_STATUS_RUNNING"}, "b": {"status": "CASCADE_RUN_STATUS_IDLE"},
                              "probe": {"status": "CASCADE_RUN_STATUS_RUNNING"}}}
ok(gw.parse_running(tr, skip="probe") == ["a"], "parse_running：只算 RUNNING、略過小屋自己的 session")
ok(gw.parse_conv_status('{"status":"CASCADE_RUN_STATUS_RUNNING"}') == "running", "對話狀態：RUNNING")
ok(gw.parse_conv_status('x CASCADE_RUN_STATUS_IDLE y') == "idle", "對話狀態：IDLE")
ok(gw.parse_conv_status('{"foo":1}') == "unknown", "對話狀態：看不懂 → unknown")

# ---- refresh：寫狀態檔、對話狀態
reset_team(["qa-1"])
s = gw.refresh(NOW, probe_fn=lambda: {**gw.parse_quota(quota_resp(0.5)), "cli": {"running": []}, "probeSession": "S1"},
               conv_fn=lambda conv: {"status": "running"})
ok(s["ok"] and s["gemini"]["five"]["pct"] == 50.0 and s["probeSession"] == "S1", "refresh：用量寫進 gemini.json")
ok(s["convs"]["qa-1"]["status"] == "running" and s["convs"]["qa-1"]["conv"] == CONV, "refresh：接手中的成員記下對話狀態")


def boom():
    raise RuntimeError("agy 沒有回應 initialize")


s = gw.refresh(NOW + 10, probe_fn=boom, conv_fn=lambda c: {"status": "noapp"})
ok(s["ok"] is False and "initialize" in s["error"] and s["gemini"]["five"]["pct"] == 50.0, "refresh 失敗：記錯誤、保留上一次的數字")
ok(s["okAt"] == int(NOW) and s["probeSession"] == "S1", "refresh 失敗：okAt 不更新、probeSession 保留")
reset_team(["qa-1"], conv=None)
s = gw.refresh(NOW, probe_fn=lambda: {**gw.parse_quota(quota_resp()), "cli": {}, "probeSession": "S"}, conv_fn=lambda c: 1 / 0)
ok(s["convs"]["qa-1"]["status"] == "noconv", "沒有 conv 的接手者 → noconv，不呼叫 agentapi")

# ---- high()
cfg = ap.settings()
ok(cfg["geminiStopAt"] == 90.0 and cfg["geminiWeekStopAt"] == 97.0, "預設收工線 90%／週 97%")
mk = lambda f, w, okAt=NOW, fr=NOW + 3600: {"okAt": okAt, "gemini": {"five": {"pct": f, "reset": fr}, "week": {"pct": w, "reset": NOW + 9e4}}}
ok(gw.high(mk(89.9, 50), cfg, NOW) == {}, "89.9% 不到收工線")
h = gw.high(mk(90, 50), cfg, NOW)
ok(h and h["why"] == "5 小時" and h["key"].startswith("five:"), "5 小時 90% → 收工")
h = gw.high(mk(10, 97.5), cfg, NOW)
ok(h and h["why"] == "每週", "每週 97.5% → 收工（優先看每週）")
ok(gw.high(mk(95, 50, okAt=NOW - 3600), cfg, NOW) == {}, "數字超過 30 分鐘沒更新 → 不算")
ok(gw.high(mk(95, 50, fr=NOW - 60), cfg, NOW) == {}, "已經過了重置時間 → 不算")
os.environ["TASKHUB_GEMINI_STOP_AT"] = "80"
ok(gw.high(mk(85, 50), ap.settings(), NOW), "環境變數改收工線 80%")
del os.environ["TASKHUB_GEMINI_STOP_AT"]

# ---- guard：請接手中的 Gemini 收工
sent = []
reset_team(["qa-1", "dev-1"])
hc.Hub()  # noqa
team = json.load(open(hc.F_TEAM, encoding="utf8")); team["agents"]["dev-1"]["operator"]["conv"] = ""
hc.write_json(hc.F_TEAM, team)
T95 = mk(95, 50)
r = gw.guard(NOW, send=lambda conv, text, title="": sent.append((conv, text, title)) or "{}", s=T95)
ok(len(sent) == 1 and sent[0][0] == CONV and "handback" in sent[0][1] and "task handoff" in sent[0][1], "guard：送進 qa-1 的 Gemini 對話（含交接、handback 步驟）")
msgs = hc.Hub().msgs["messages"]
to_qa = [m for m in msgs if m["to"] == "qa-1"]
ok(len(to_qa) == 1 and to_qa[0]["type"] == "request" and "收工" in to_qa[0]["subject"], "guard：qa-1 信箱也有一封收工請求")
ok(to_qa[0]["id"] in (hc.Hub().agent("qa-1")["operator"].get("pushed") or []), "guard：那封信記成已推過，推信不會重推")
ok(any(m["to"] == "dev-1" for m in msgs), "guard：沒有對話的 dev-1 也收到信")
own = [m for m in msgs if m["to"] == "owner"]
ok(len(own) == 1 and "qa-1：已送進" in own[0]["body"] and "dev-1：沒有記錄到 Gemini 對話" in own[0]["body"], "guard：屋主收到摘要")
r2 = gw.guard(NOW + 60, send=lambda *a, **k: sent.append(a), s=T95)
ok(r2.get("asked") == [] and len(sent) == 1, "guard：同一個窗口不重複請")
S_week = mk(10, 98)
gw.guard(NOW + 120, send=lambda conv, text, title="": sent.append((conv, text)), s=S_week)
ok(len(sent) == 2 and "每週" in sent[1][1], "guard：換成每週線（不同的 key）會再請一次")
reset_team(["qa-1"])
gw.guard(NOW, send=lambda *a, **k: (_ for _ in ()).throw(hc.HubError("連不上 Antigravity")), s=T95)
own = [m for m in hc.Hub().msgs["messages"] if m["to"] == "owner"]
ok(own and "送進 Gemini 對話失敗" in own[-1]["body"], "guard：送不進對話 → 告訴屋主信已放在信箱")
reset_team([])
ok(gw.guard(NOW, send=lambda *a: 1 / 0, s=T95) == {"asked": [], **gw.high(T95, now=NOW)}, "guard：沒人被 Gemini 接手 → 什麼都不做")
ok(gw.guard(NOW, send=lambda *a: 1 / 0, s=mk(50, 50)) == {}, "guard：沒到收工線 → 什麼都不做")

# ---- due()
ok(gw.due({"at": NOW - 130}, cfg, NOW, True) and not gw.due({"at": NOW - 130}, cfg, NOW, False), "due：有人接手 2 分鐘、沒有 10 分鐘")
ok(gw.due({}, cfg, NOW, False), "due：從沒查過 → 要查")

# ---- auto_gemini：Gemini 也快滿時不交
reset_team([])
team = json.load(open(hc.F_TEAM, encoding="utf8"))
team["agents"]["pm-1"]["state"] = "idle"
hc.write_json(hc.F_TEAM, team)
hc.write_json(usage.F_USAGE, {"five_hour": {"pct": 93.0, "resets_at": NOW + 3600, "at": int(NOW)},
                              "seven_day": {"pct": 20.0, "resets_at": NOW + 86400 * 3, "at": int(NOW)}})
hc.write_json(gw.F_STATE, mk(95, 50))
started = []
r = ap.auto_gemini(NOW, start=lambda *a, **k: started.append(a) or "{}", targets=lambda: [("x", "")])
ok(r.get("geminiHigh") == ["pm-1"] and not started and not hc.Hub().agent("pm-1").get("operator"), "auto_gemini：Gemini 快滿 → 不交給 Gemini")
own = [m for m in hc.Hub().msgs["messages"] if m["to"] == "owner"]
ok(len(own) == 1 and "Gemini 也快滿" in own[0]["subject"], "auto_gemini：通知屋主一次")
ap.auto_gemini(NOW + 30, start=lambda *a, **k: started.append(a) or "{}", targets=lambda: [("x", "")])
ok(len([m for m in hc.Hub().msgs["messages"] if m["to"] == "owner"]) == 1, "auto_gemini：同窗口不重複通知")
hc.write_json(gw.F_STATE, mk(20, 50))
r = ap.auto_gemini(NOW + 60, start=lambda *a, **k: started.append(a) or json.dumps({"conversationId": CONV}), targets=lambda: [("x", "")],
                   rows=[])
ok(started and hc.Hub().agent("pm-1").get("operator"), "auto_gemini：Gemini 有額度 → 照常交接")

# ---- server 的面板資料
import server
pub = server.gemini_public(json.dumps({"at": 1, "okAt": 1, "ok": True, "gemini": {"five": {"pct": 1}}, "probeSession": "SECRET",
                                       "convs": {"qa-1": {"conv": CONV, "status": "idle", "at": 1, "raw": "x"}}, "cli": {"running": ["a"]}}).encode())
ok(pub and "probeSession" not in pub and pub["convs"]["qa-1"] == {"status": "idle", "at": 1, "error": None} and pub["cliRunning"] == 1,
   "gemini_public：只給面板需要的欄位（不含 conv id、probeSession）")
ok(server.gemini_public(b"") is None, "gemini_public：沒查過 → None")

# ----：用 agy 終端接手（沒有 conv）：終端還活著 → term；面板 gemLive
import proc
import server
me = proc.info(os.getpid())
live_t = {"launcher": os.getpid(), "launcherT": me["t"], "agy": 999999, "agyT": 1, "at": hc.now_iso()}
dead_t = {"launcher": 999998, "launcherT": 1, "agy": 999999, "agyT": 1, "at": hc.now_iso()}
reset_team(["qa-1", "dev-3"], conv=None)
with hc.transaction() as h:
    h.agent("qa-1")["operator"]["terms"] = [live_t]
    h.agent("dev-3")["operator"]["terms"] = [dead_t]
    h.touch("team")
s = gw.refresh(NOW, probe_fn=lambda: {**gw.parse_quota(quota_resp()), "cli": {}, "probeSession": "S"}, conv_fn=lambda c: 1 / 0)
ok(s["convs"]["qa-1"]["status"] == "term", "agy 終端還活著、沒有 conv → term（不是 noconv）")
ok(s["convs"]["dev-3"]["status"] == "noconv", "agy 終端已經死掉 → 還是 noconv")
ok(server.gem_live(hc.Hub()) == ["qa-1"], "gem_live：只列終端還活著的接手者")
st = server.state()
ok(st["gemLive"] == ["qa-1"], "/api/state 帶 gemLive")
# 補登 之前開的 agy 終端（命令列有 --as <名> takeover）
reset_team(["dev-3"], conv=None)
fake = {"pid": 4242, "ppid": os.getpid(), "cmd": 'agy.exe -i "... python TaskHub/app/hub.py --as dev-3 takeover --operator Gemini --no-open ..."'}
other = {"pid": 4343, "ppid": 1, "cmd": 'agy.exe -i "... --as pm-1 takeover ..."'}  # pm-1 沒被接手：不認
real_info = proc.info
proc.info = lambda pid: {"exe": "agy.exe", "t": 77} if pid in (4242, 4343) else real_info(pid)
try:
    ok(gw.adopt_terms(scan_fn=lambda: [fake, other]) == ["dev-3"], "adopt_terms：認回命令列是 --as dev-3 takeover 的 agy")
    t = hc.Hub().agent("dev-3")["operator"]["terms"]
    ok(len(t) == 1 and t[0]["agy"] == 4242 and t[0]["agyT"] == 77 and t[0]["launcher"] == os.getpid() and t[0]["adopted"], "adopt_terms：記下 agy 與 launcher")
    ok(gw.adopt_terms(scan_fn=lambda: [fake]) == [], "adopt_terms：已經記錄過的不重複")
    ok(not (hc.Hub().agent("pm-1").get("operator")), "adopt_terms：沒被接手的成員不動")
finally:
    proc.info = real_info
ok(gw.adopt_terms(scan_fn=lambda: [{"pid": os.getpid(), "ppid": 1, "cmd": "--as dev-3 takeover"}]) == [], "adopt_terms：不是 agy.exe 的程序不認")
reset_team()
ok(gw.adopt_terms(scan_fn=lambda: 1 / 0) == [], "adopt_terms：沒人接手就不掃描")

# ---- 真的 agy（有裝才跑；只讀用量，不寫真資料：probe 存的 probeSession 在副本裡）
if gw.agy_path():
    try:  # 重用正式小屋查用量的 session，不在 agy 多留一個空對話
        sid = json.load(open(SRC / "app" / "testdata" / "gemini.json", encoding="utf8")).get("probeSession")
        if sid:
            gw._save({"probeSession": sid})
    except (OSError, ValueError):
        pass
    t0 = time.time()
    try:
        r = gw.probe()
        ok("five" in r["gemini"] and 0 <= r["gemini"]["five"]["pct"] <= 100, f"真的 agy：查到 Gemini 用量（{time.time() - t0:.1f} 秒）")
    except RuntimeError as e:
        print("skip 真的 agy 查不到：", e)
else:
    print("skip 沒有 agy")

print(f"\n全部 {n} 項通過")
