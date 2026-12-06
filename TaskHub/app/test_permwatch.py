"""權限詢問偵測的測試：python TaskHub/app/test_permwatch.py。在暫存資料夾的副本跑，不動真資料。"""
import datetime as dt
import json, os, shutil, subprocess, sys, tempfile, time
from pathlib import Path
SRC = Path(__file__).resolve().parent.parent
TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
C = os.path.realpath(TMP.name)
for d in ("app", "config"):
    shutil.copytree(SRC / d, Path(C) / d, ignore=shutil.ignore_patterns("__pycache__"))
os.mkdir(C + "/data")
os.mkdir(C + "/agylog")
sys.stdout.reconfigure(encoding="utf8")
for k in [k for k in os.environ if k.startswith("TASKHUB")]:
    del os.environ[k]
os.environ["TASKHUB_AGY_LOGS"] = C + "/agylog"
Path(C + "/data/team.json").write_text('{"agents": {}, "sessions": {}}', encoding="utf8")
Path(C + "/data/tasks.json").write_text('{"phases": {"1": "x"}, "history": [], "tasks": []}', encoding="utf8")
Path(C + "/data/messages.json").write_text('{"next": 1, "messages": []}', encoding="utf8")
sys.path.insert(0, C + "/app")
import hubcore as hc  # noqa: E402
import autopilot  # noqa: E402
import permwatch as pw  # noqa: E402
import proc  # noqa: E402
assert os.path.normcase(str(hc.DATA)).startswith(os.path.normcase(os.path.abspath(C))), hc.DATA

n = 0


def ok(cond, msg):
    global n
    n += 1
    print(("✓ " if cond else "✗ ") + msg)
    if not cond:
        raise SystemExit(1)


def reset(**states):
    with hc.transaction() as h:
        h.team["agents"].clear()
        h.team["sessions"].clear()
        for nm, extra in states.items():
            nm = nm.replace("_", "-")
            h.join(nm, nm.rsplit("-", 1)[0])
            h.agent(nm).update(extra)
        h.msgs["messages"].clear()
        h.touch("team"); h.touch("msgs")


def msgs():
    return hc.Hub().msgs["messages"]


def ag(nm):
    return hc.Hub().agent(nm)


def hook(event, sid, **data):
    env = dict(os.environ, TASKHUB_AGENT="", TASKHUB_IDLE_WAIT="0")
    p = subprocess.run([sys.executable, C + "/app/hub.py", "hook", event], input=json.dumps({"session_id": sid, **data}).encode(),
                       capture_output=True, env=env, timeout=60)
    assert p.returncode == 0, p.stderr.decode("utf8", "replace")
    errs = Path(C + "/data/logs/hook-errors.log")
    assert not errs.exists(), errs.read_text(encoding="utf8")
    return p.stdout.decode("utf8", "replace")


# ---- 紀錄檔解析
L = "cli-20261129_112314.log"
S = lambda t, tool, step: f'I1129 {t}.000000     622 tool_confirmation_manager.go:237] Surfacing tool confirmation: "{tool}" at step {step}'
R = lambda t, step, a="true": f'I1129 {t}.000000     154 input_loop.go:821] Responding to tool confirmation: convID=x, stepIdx={step}, approved={a}, scope=Y'
STREAM = lambda t: f'I1129 {t}.000000     577 http_helpers.go:787] URL: https://x/v1internal:streamGenerateContent?alt=sse'
NOISE = 'I1129 11:50:00.000000     5 http_helpers.go:787] URL: https://x/v1internal:loadCodeAssist'
pend = lambda *lines: [(p["tool"], p["step"]) for p in pw.parse_log("\n".join(lines), L)["pending"]]
ok(pend(S("11:23:49", "Bash", 8), NOISE) == [("Bash", 8)], "只有詢問（後面是定時請求）＝還在等")
ok(pend(S("11:23:49", "Bash", 8), R("11:24:00", 8)) == [], "回應了＝解除")
ok(pend(S("11:23:49", "Bash", 8), R("11:24:00", 8, "false")) == [], "拒絕也解除")
ok(pend(S("11:23:49", "Bash", 8), "I1129 11:24:00.000000 1 tool_confirmation_manager.go:725] Tool confirmation at step 8 was resolved by another client") == [], "別的客戶端處理掉")
ok(pend(S("11:23:49", "Bash", 8), STREAM("11:24:00")) == [], "模型繼續跑＝解除")
ok(pend(S("11:23:49", "Bash", 8), "I1129 11:24:00.000000 1 server.go:1351] Stream goroutine exited for x") == [], "對話結束＝解除")
ok(pend(S("11:23:49", "Edit", 8), S("11:23:50", "Bash", 9), R("11:24:00", 8)) == [("Bash", 9)], "兩個詢問只回一個，剩下的還在")
r = pw.parse_log(S("11:23:49", "Edit", 8), L)
ok(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["pending"][0]["since"])) == "2026-11-29 11:23:49", "時間從紀錄行首＋檔名年份")
r = pw.parse_log("I0101 00:00:05.000000 1 x] Surfacing tool confirmation: \"Bash\" at step 1", "cli-20261231_235900.log")
ok(time.localtime(r["pending"][0]["since"]).tm_year == 2027, "跨年")


def write_log(name, pid, *lines):
    head = f"I{name[8:12]} {name[13:15]}:{name[15:17]}:{name[17:19]}.000000 19 server.go:2812] Starting language server process with pid {pid}"
    Path(C + "/agylog/" + name).write_text("\n".join([head, *lines]) + "\n", encoding="utf8")


def stamp(ago):
    return dt.datetime.fromtimestamp(time.time() - ago)


def line(ago, kind, *a):
    t = stamp(ago)
    s = {"S": S, "R": R, "STREAM": STREAM}[kind](t.strftime("%H:%M:%S"), *a)
    return "I" + t.strftime("%m%d") + s[5:]


NAME = stamp(3600).strftime("cli-%Y%m%d_%H%M%S.log")
ok(pw.agy_log(999, "") is None, "找不到紀錄檔")
write_log(NAME, 999, line(10, "S", "Bash", 3))
ok(pw.agy_log(999)["pending"][0]["step"] == 3 and not pw.agy_log(999)["shared"], "用 pid 找到紀錄檔")
ok(pw.agy_log(99) is None, "pid 要整個相符")

# ---- agy：tick
alive = {999}
autopilot.live_terms = lambda op: [t for t in (op or {}).get("terms") or [] if t["agy"] in alive]
ROWS = []
proc._process_rows = lambda: list(ROWS)
BUSY = []
proc.busy_children = lambda p, rows=None, key="claude", exe="claude.exe": list(BUSY)
GEM = {"operator": {"by": "Gemini", "terms": [{"agy": 999, "at": ""}]}, "state": "working"}
reset(dev_3=dict(GEM), pm_1={"state": "idle"})
write_log(NAME, 999, line(10, "S", "Bash", 3))
ok(pw.tick() == {} and not ag("dev-3").get("perm"), "剛跳出來（10 秒）先不標")
write_log(NAME, 999, line(30, "S", "Bash", 3))
ok(pw.tick() == {"dev-3": "wait"} and ag("dev-3")["perm"]["tool"] == "Bash", "超過 20 秒標示")
ok(not msgs(), "還沒到 60 秒不寄")
ok("等屋主按權限（Bash" in hc.state_label(ag("dev-3")), "team／brief 的狀態文字")
write_log(NAME, 999, line(90, "S", "Bash", 4))
ok(pw.tick()["dev-3"] == "notify", "超過 60 秒寄通知")
m = msgs()[-1]
ok(m["to"] == "pm-1" and m["type"] == "info" and m.get("urgent") and "agy 終端" in m["body"], "寄給醒著的 pm、會叫醒")
ok(any(x["id"] == m["id"] for x in hc.Hub().wake_mail("pm-1")), "pm 的 wake_mail 有這封")
ok(pw.tick() == {} and len(msgs()) == 1, "同一次詢問只寄一次")
write_log(NAME, 999, line(90, "S", "Bash", 4), line(2, "R", 4))
ok(pw.tick() == {"dev-3": "clear"} and not ag("dev-3").get("perm"), "按掉後解除")
m = msgs()[-1]
ok("pm-1" in m["readBy"] and not hc.Hub().wake_mail("pm-1"), "通知標成已讀、不再叫醒 pm")
write_log(NAME, 999, line(200, "S", "Bash", 4), line(150, "R", 4), line(80, "S", "Edit", 9))
ok(pw.tick()["dev-3"] == "notify" and len(msgs()) == 2, "下一次詢問再寄一次")
write_log(NAME, 999, line(120, "S", "Edit", 10))
ok(pw.tick()["dev-3"] == "notify" and "pm-1" in msgs()[-2]["readBy"] and ag("dev-3")["perm"]["step"] == 10, "換成另一個詢問：舊信標已讀、寄新的")
alive.clear()
ok(pw.tick() == {"dev-3": "clear"}, "終端關掉就解除")
alive.add(999)

# 沒有醒著的 pm → 屋主；pm 自己卡住 → 屋主
reset(dev_3=dict(GEM), pm_1={"state": "resting"})
write_log(NAME, 999, line(90, "S", "Bash", 4))
pw.tick()
ok(msgs()[-1]["to"] == "owner", "pm 沒醒著寄屋主")
write_log(NAME, 999, line(90, "S", "Bash", 4), line(1, "R", 4))
pw.tick()
ok(msgs()[-1].get("handledAt"), "屋主那封解除後算已處理")
reset(pm_1=dict(GEM, state="idle"))
write_log(NAME, 999, line(90, "S", "Bash", 4))
pw.tick()
ok(msgs()[-1]["to"] == "owner", "卡住的是 pm 自己：寄屋主")
reset(dev_3=dict(GEM), pm_1={"state": "idle", "perm": {"source": "claude", "at": hc.now_iso(), "msg": 1}})
write_log(NAME, 999, line(90, "S", "Bash", 4))
pw.tick()
ok([m for m in msgs() if "dev-3" in m["subject"]][-1]["to"] == "owner", "pm 也卡住：寄屋主")

# deaf：沒在等信、信放很久、模型沒動靜
reset(dev_3=dict(GEM), pm_1={"state": "idle"})
with hc.transaction() as h:
    h.send("pm-1", "dev-3", "request", "做事", wake=False)
    h.msgs["messages"][-1]["at"] = (dt.datetime.now().astimezone() - dt.timedelta(seconds=600)).isoformat(timespec="seconds")
write_log(NAME, 999, line(600, "STREAM"))
ok(pw.tick() == {"dev-3": "deaf"} and ag("dev-3")["deaf"]["mails"] == [msgs()[-1]["id"]], "標示沒在等信")
ok(pw.tick() == {}, "沒變化不重寫")
write_log(NAME, 999, line(30, "STREAM"))
pw.tick()
ok(not ag("dev-3").get("deaf"), "模型有在動＝不是沒在等信")
write_log(NAME, 999, line(600, "STREAM"))
ROWS[:] = [(1, 0, "python.exe", "python TaskHub/app/hub.py --as dev-3 wait --timeout 540")]
pw.tick()
ok(not ag("dev-3").get("deaf"), "正在 wait＝不標")
ROWS.clear()
BUSY[:] = [{"pid": 5, "label": "Build"}]
pw.tick()
ok(not ag("dev-3").get("deaf"), "有背景程序＝不標")
BUSY.clear()
pw.tick()
write_log(NAME, 999, line(600, "STREAM"), line(90, "S", "Bash", 4))
pw.tick()
ok(ag("dev-3").get("perm") and not ag("dev-3").get("deaf"), "有權限詢問時只標權限")

# ---- Claude：hooks
T = C + "/transcript.jsonl"
Path(T).write_text('{"type":"assistant","message":{"content":[{"type":"tool_use"}]}}\n', encoding="utf8")
reset(dev_1={"state": "working", "sid": "s1"}, pm_1={"state": "idle"})
with hc.transaction() as h:
    h.bind_session("s1", "dev-1")


def prompt():
    hook("Notification", "s1", notification_type="permission_prompt", message="Claude needs your permission to use Bash", transcript_path=T)


hook("Notification", "s1", notification_type="idle_prompt", message="Claude is waiting")
ok(not ag("dev-1").get("perm"), "其他通知類型不理")
prompt()
p = ag("dev-1")["perm"]
ok(p["source"] == "claude" and p["tool"] == "Bash" and p["size"] > 0, "Notification hook 記下詢問")
first = p["at"]
prompt()
ok(ag("dev-1")["perm"]["at"] == first, "重複通知不重算時間")
ok(pw.tick() == {} and ag("dev-1").get("perm"), "未滿 60 秒、對話紀錄沒變：維持、不寄")
with hc.transaction() as h:
    h.agent("dev-1")["perm"]["at"] = (dt.datetime.now().astimezone() - dt.timedelta(seconds=90)).isoformat(timespec="seconds")
    h.touch("team")
ok(pw.tick() == {"dev-1": "notify"} and msgs()[-1]["to"] == "pm-1" and "Claude Code 視窗" in msgs()[-1]["body"], "超過 60 秒寄通知")
ok(pw.tick() == {} and len(msgs()) == 1, "只寄一次")
prompt()
ok(ag("dev-1")["perm"].get("msg") == msgs()[-1]["id"], "重複通知保留已寄記號")
for ev in ("PostToolUse", "UserPromptSubmit", "Stop", "SessionEnd", "StopFailure", "SessionStart"):
    with hc.transaction() as h:
        h.agent("dev-1").update(state="working", sid="s1", nagged=[]); h.touch("team")
    prompt()
    hook(ev, "s1", tool_name="Bash", tool_input={"command": "ls"}, source="resume", error="x")
    ok(not ag("dev-1").get("perm"), f"{ev} 解除")
ok("pm-1" in msgs()[0]["readBy"], "hook 解除時通知也標已讀")
with hc.transaction() as h:
    h.agent("dev-1").update(state="working", sid="s1"); h.touch("team")
prompt()
with open(T, "a", encoding="utf8") as f:
    f.write('{"type":"queue-operation"}\n')
ok(pw.tick() == {} and ag("dev-1").get("perm"), "紀錄多了別的行：仍在等")
with open(T, "a", encoding="utf8") as f:
    f.write('{"type":"user","message":{"content":[{"type":"tool_result","is_error":true}]}}\n')
ok(pw.tick() == {"dev-1": "clear"}, "拒絕／中斷（出現 tool_result）解除")

# 按了允許、指令還在跑：claude 底下有詢問之後才開、跑超過 10 秒的程序
FT = lambda unix: int((unix + 11644473600) * 1e7)
proc.status = lambda p: {"kind": "ok"}
born = {}
proc.info = lambda pid: {"exe": "x.exe", "t": FT(born[pid])} if pid in born else None
BUSY[:] = [{"pid": 7, "label": "x"}]
for age_prompt, age_kid, cleared, why in ((60, 600, False, "詢問之前就在跑的背景程序不算"), (60, 3, False, "剛開 3 秒的程序不算"), (60, 30, True, "詢問後開、跑超過 10 秒＝已允許")):
    with hc.transaction() as h:
        h.agent("dev-1").update(state="working", sid="s1", proc={"claude": 1}); h.agent("dev-1").pop("perm", None); h.touch("team")
    prompt()
    with hc.transaction() as h:
        h.agent("dev-1")["perm"]["at"] = (dt.datetime.now().astimezone() - dt.timedelta(seconds=age_prompt)).isoformat(timespec="seconds"); h.touch("team")
    born[7] = time.time() - age_kid
    pw.tick()
    ok((not ag("dev-1").get("perm")) == cleared, why)
BUSY.clear()
for change, why in (({"state": "resting"}, "視窗關了"), ({"sid": "s2"}, "換了新對話"), ({"operator": {"by": "Gemini", "terms": []}}, "交給 Gemini")):
    with hc.transaction() as h:
        a = h.agent("dev-1"); a.update(state="working", sid="s1"); a.pop("operator", None); a.pop("proc", None); a.pop("perm", None); h.touch("team")
    prompt()
    with hc.transaction() as h:
        h.agent("dev-1").update(change); h.touch("team")
    pw.tick()
    ok(not ag("dev-1").get("perm"), f"{why}就解除")
hook("Notification", "s1", notification_type="permission_prompt", message="x", transcript_path=T)
ok(not ag("dev-1").get("perm"), "接手中的成員：舊 Claude 視窗的通知不記")
hook("Notification", "nobody", notification_type="permission_prompt", message="x")
ok(True, "不是小屋成員的視窗：什麼都不做")
print(f"全部通過：{n} 項")
