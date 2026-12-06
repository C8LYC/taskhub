"""換新對話（refresh）的測試：python TaskHub/app/test_refresh.py。在暫存資料夾的副本跑；要關的程序是複製成 claude.exe 的 ping，不碰真的視窗。"""
import json, os, shutil, subprocess, sys, tempfile, time
from pathlib import Path
SRC = Path(__file__).resolve().parent.parent
TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
C = os.path.realpath(TMP.name)
for d in ("app", "config"):
    shutil.copytree(SRC / d, Path(C) / d, ignore=shutil.ignore_patterns("__pycache__"))
if (Path(C) / "config/roles.default.json").exists():
    shutil.copy(Path(C) / "config/roles.default.json", C + "/config/roles.json")
os.mkdir(C + "/data")
WHO = json.load(open(C + "/config/roles.json", encoding="utf8"))["roles"][1]["id"] + "-1"  # 不是 pm 的成員
Path(C + "/data/tasks.json").write_text(json.dumps({"history": [], "tasks": [{"id": "T01", "name": "測試", "role": WHO[:-2], "status": "in_progress", "assignee": WHO,
    "startedAt": "2020-01-01T00:00:00+08:00", "deps": [], "acceptance": [{"text": "x", "ok": False}], "notes": ""}]}, ensure_ascii=False), encoding="utf8")
sys.stdout.reconfigure(encoding="utf8")
for k in list(os.environ):
    if k.startswith("TASKHUB"): del os.environ[k]
sys.path.insert(0, C + "/app")
import hubcore as hc, proc, server
assert os.path.normcase(str(hc.DATA)).startswith(os.path.normcase(os.path.abspath(C))), hc.DATA
n = 0
def ok(c, what):
    global n; n += 1
    print("ok " if c else "FAIL", what)
    if not c: sys.exit(1)
with hc.transaction() as h: h.touch("team")
assert not any(a.get("proc") for a in hc.Hub().team["agents"].values())
SID = "test-session-1"
def transcript(pct):
    p = C + f"/t{pct}.jsonl"
    Path(p).write_text(json.dumps({"message": {"usage": {"input_tokens": int(pct * 1_000_000)}}}) + "\n")
    return p
def hook(event, **data):
    env = {k: v for k, v in os.environ.items() if not k.startswith("TASKHUB")}
    env.update(TASKHUB_AGENT=WHO, TASKHUB_ROLE=WHO[:-2], TASKHUB_IDLE_WAIT="0", PYTHONIOENCODING="utf8")
    r = subprocess.run([sys.executable, C + "/app/hub.py", "hook", event], input=json.dumps({"session_id": SID, **data}), capture_output=True, text=True, encoding="utf8", env=env)
    return r.stdout + r.stderr
def cli(*a, env_who=WHO):
    env = {k: v for k, v in os.environ.items() if not k.startswith("TASKHUB")}
    env.update(PYTHONIOENCODING="utf8", **({"TASKHUB_AGENT": env_who} if env_who else {}))
    return subprocess.run([sys.executable, C + "/app/hub.py", "--as", WHO, *a], capture_output=True, text=True, encoding="utf8", env=env)
def A(): return hc.Hub().agent(WHO)
def setst(**kw):
    with hc.transaction() as h:
        a = h.agent(WHO)
        for k, v in kw.items():
            if v is None: a.pop(k, None)
            else: a[k] = v
        h.touch("team")

hook("SessionStart", source="startup"); ok(A()["sid"] == SID, "SessionStart 記下 session")
hook("UserPromptSubmit", prompt=f"你是 TaskHub 小屋的 {WHO}。請先執行 python TaskHub/app/hub.py --as {WHO} brief"); ok("humanAt" not in A(), "啟動器的第一句不算屋主")
o = hook("Stop", transcript_path=transcript(0.45)); ok("直接執行" in o and "task handoff T01" in o and "refresh" in o, "40%、屋主沒在講話 → 收尾交接後直接換")
ok(hook("Stop", transcript_path=transcript(0.45)).strip() == "", "同一級只提醒一次")
o = hook("Stop", transcript_path=transcript(0.62)); ok("直接執行" in o, "60% 再提醒一次")
setst(ctxNag=None); hook("UserPromptSubmit", prompt="好，繼續做"); ok(A().get("humanAt"), "屋主打字有記下")
o = hook("Stop", transcript_path=transcript(0.45)); ok("先問屋主" in o, "屋主正在講話 → 先問屋主")

# refresh 指令
fake = C + "/fake"; os.mkdir(fake); shutil.copy(os.environ.get("SystemRoot", r"C:\Windows") + r"\System32\PING.EXE", fake + "/claude.exe")
p = subprocess.Popen([fake + "/claude.exe", "-n", "300", "127.0.0.1"], stdout=subprocess.DEVNULL); time.sleep(0.5)
r = cli("refresh", "--reason", "x"); ok(r.returncode == 1 and "不是小屋開的" in r.stderr, "沒有小屋的視窗紀錄 → 擋下")
setst(proc={"claude": p.pid, "claudeT": proc.info(p.pid)["t"], "remote": True})
ok(cli("refresh", env_who=None).returncode == 1, "沒有 TASKHUB_AGENT（不是自己的視窗）→ 擋下")
r = cli("refresh", "--reason", "x"); ok(r.returncode == 1 and "交接文件" in r.stderr, "有進行中任務、交接沒更新 → 擋下")
with hc.transaction() as h: h.task("T01")["handoff"] = {"by": WHO, "at": hc.now_iso()}; h.touch("tasks")
with hc.transaction() as h: h.send(hc.OWNER, WHO, "info", "新信", "x")
r = cli("refresh", "--reason", "x"); ok(r.returncode == 1 and "沒讀的信" in r.stderr, "有未讀信 → 擋下")
with hc.transaction() as h: h.mark_read(WHO, h.msgs["messages"])
r = cli("refresh", "--reason", "40%"); ok(r.returncode == 0 and A()["refresh"]["sid"] == SID, "申請成功")
ok(server.refresh_due(hc.Hub()) == [], "回合還沒結束 → 不關")
with hc.transaction() as h: h.send(hc.OWNER, WHO, "info", "後來的信", "x")
ok(hook("Stop", transcript_path=transcript(0.45)).strip() == "" and A()["state"] == "idle", "回合結束：不送信、進待命")
ok(server.refresh_due(hc.Hub()) == [WHO], "可以換了")
woke = []
server.wake_agent = lambda role, name, remote=True, force=False, resume="": woke.append((role, name, remote, force, resume)) or name
server.refresh_agent(WHO)
time.sleep(0.5)
ok(p.poll() is not None, "舊視窗（假 claude）被關掉")
ok(woke == [(WHO[:-2], WHO, True, True, "")], "開新對話：同名、遠端控制、不 resume")
a = A(); ok("refresh" not in a and "proc" not in a and a["state"] == "resting", "記號清掉、改回休息")
ok(WHO not in [m for m in hc.Hub().msgs["messages"] if m["subject"] == "後來的信"][0]["readBy"], "後來的信還是未讀，新對話會收到")
# 換 session 之後舊記號不作用
setst(refresh={"at": hc.now_iso(), "sid": "舊"}, state="idle", proc={"claude": 999999})
ok(server.refresh_due(hc.Hub()) == [], "舊對話的記號不作用")
setst(refresh=None, proc=None)
# 提交任務後
with hc.transaction() as h:
    h.task("T01").update(status="in_progress"); h.mark_read(WHO, h.msgs["messages"]); h.agent(WHO)["ctxNag"] = None; h.touch("tasks", "team")
r = cli("task", "submit", "T01", "--notes", "好"); ok(r.returncode == 0 and A().get("taskDone") == SID, "提交時做記號")
ok("任務已提交" in hook("Stop", transcript_path=transcript(0.2)), "提交後 context 20% → 建議換")
setst(taskDone=SID, ctxNag=None)
o = hook("Stop", transcript_path=transcript(0.1)); ok("任務已提交" not in o, "context 10% → 不用換")
print(n, "項全部通過")
