"""叫醒通知的測試：python TaskHub/app/test_wake.py。在暫存資料夾的小屋副本跑，不動真資料。"""
import sys, os, json, shutil, subprocess, tempfile
from pathlib import Path
SRC = Path(__file__).resolve().parent.parent
TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
C = os.path.realpath(TMP.name)
for d in ("app", "config"):
    shutil.copytree(SRC / d, Path(C) / d, ignore=shutil.ignore_patterns("__pycache__"))
os.mkdir(C + "/data")
for f in ("tasks.json", "team.json"):
    shutil.copy(SRC / "app" / "testdata" / f, C + "/data")
sys.stdout.reconfigure(encoding="utf8")
sys.path.insert(0, C + "/app")
import hubcore as hc
assert os.path.normcase(str(hc.DATA)).startswith(os.path.normcase(os.path.abspath(C))), hc.DATA
n = 0
def ok(c, what):
    global n; n += 1
    print("ok " if c else "FAIL", what)
    if not c: sys.exit(1)
TASK = None
def reset(**st):
    """全部 resting，指定的設成別的狀態；信箱清空"""
    global TASK
    db = json.load(open(hc.F_TASKS, encoding="utf8"))
    t = db["tasks"][0]; TASK = t["id"]
    t.update(status="in_progress", assignee="dev-1", startedAt="2020-01-01T00:00:00", role="dev", deps=[])
    t.pop("provisional", None)
    t["handoff"] = {"by": "dev-1", "at": hc.now_iso()}
    db["policy"] = {"autoAccept": True}
    hc.write_json(hc.F_TASKS, db)
    team = json.load(open(hc.F_TEAM, encoding="utf8"))
    for k, a in team["agents"].items():
        a["state"] = st.get(k.replace("-", "_"), "resting"); a["lastSeen"] = hc.now_iso()
    hc.write_json(hc.F_TEAM, team)
    hc.write_json(hc.F_MSGS, {"next": 1, "messages": []})
def msgs(): return hc.Hub().msgs["messages"]
def wakes(): return [m for m in msgs() if m.get("wake")]
def opending(): return [m for m in msgs() if hc.Hub.owner_pending(m)]
def cli(who, *a):
    env = {k: v for k, v in os.environ.items() if not k.startswith("TASKHUB")}
    env["PYTHONIOENCODING"] = "utf8"
    r = subprocess.run([sys.executable, C + "/app/hub.py", "--as", who, *a], capture_output=True, text=True, encoding="utf8", env=env)
    assert r.returncode == 0, r.stderr + r.stdout
    return r.stdout
def ask(frm="dev-1", to="qa-1", typ="question"):
    return cli(frm, "send", "--to", to, "--type", typ, "--subject", "測試", "--body", "x")

reset(pm_1="idle", dev_1="working"); o = ask()
ok([m["to"] for m in wakes()] == ["@pm"] and not opending(), "pm 醒著（待命）→ 通知 pm，屋主沒信")
ok("任務管理（pm）去叫醒" in o, "CLI 提示：通知 pm")
cli("qa-1", "inbox")
w = wakes()[0]; ok(w["wake"].get("doneAt") and "pm-1" in w["readBy"], "收件人讀信 → pm 的通知自動處理")

reset(dev_1="working"); o = ask()
ok([m["to"] for m in wakes()] == ["owner"] and len(opending()) == 1, "pm 沒醒 → 寄屋主")
ok("已自動通知屋主去叫醒" in o, "CLI 提示：通知屋主")
cli("qa-1", "reply", "1", "--body", "好")
ok(not opending() and wakes()[0].get("handledAt"), "原信回覆結案 → 屋主那封自動已處理")

reset(dev_1="working"); ask()
with hc.transaction() as h: h.resolve(1, "dev-1")
ok(not opending(), "只結案、沒讀 → 也自動處理")

reset(pm_1="asleep", dev_1="working", qa_1="asleep"); ask()
ok(len(opending()) == 1, "pm 視窗開著但沒在等信 → 寄屋主")
reset(pm_1="limited", dev_1="working"); ask()
ok(len(opending()) == 1, "pm 用量上限 → 寄屋主")
reset(dev_1="working"); ask(to="pm-1"); ok(len(opending()) == 1, "等的就是 pm → 寄屋主")

reset(pm_1="working"); o = ask(frm="pm-1")
ok(len(msgs()) == 1 and "請你自己叫醒" in o, "pm 自己寄信 → 沒有通知信，輸出有提示")
reset(pm_1="working"); o = cli("pm-1", "task", "assign", TASK, "dev-2")
ok(not wakes() and not opending() and "請你自己叫醒" in o, "pm 分派 → 沒有通知信，輸出有提示")

reset(pm_1="idle", dev_1="working"); cli("dev-1", "task", "submit", TASK, "--notes", "好")
ok(any(m["to"] == "@qa" and m["type"] == "request" for m in msgs()) and [m["to"] for m in wakes()] == ["@pm"] and not opending(), "提交：QA 休息、pm 醒 → QA 信箱＋通知 pm")
reset(dev_1="working"); cli("dev-1", "task", "submit", TASK, "--notes", "好")
ok(len(opending()) == 1 and opending()[0]["wake"], "提交：QA、pm 都休息 → 屋主一封通知")
cli("owner", "task", "verify", TASK, "--fail", "--notes", "不行")
ok(not opending() and all(m["resolved"] for m in msgs() if m["subject"].startswith("請驗收")), "屋主自己驗收 → 請驗收與通知都結束")
reset(qa_1="working", pm_1="idle", dev_1="working"); cli("dev-1", "task", "submit", TASK, "--notes", "好"); ok(not wakes(), "QA 醒著 → 沒有叫醒通知")
with hc.transaction() as h: h.team["agents"]["dev-1"]["state"] = "resting"; h.touch("team")
cli("qa-1", "task", "verify", TASK, "--fail", "--notes", "x")
ok([m["to"] for m in wakes()] == ["@pm"] and not opending(), "退回但負責人休息 → 通知 pm")
reset(qa_1="working", dev_1="working"); cli("dev-1", "task", "submit", TASK, "--notes", "好"); cli("qa-1", "task", "verify", TASK, "--pass", "--check", "all")
ok(any("待您複核" in m["subject"] for m in opending()), "自動驗收複核信照樣寄屋主，且沒被自動處理")

reset(pm_1="idle", dev_1="working"); ask(to="owner"); cli("dev-1", "send", "--to", "owner", "--type", "info", "--subject", "已收工", "--body", "x")
ok(len(opending()) == 2, "一般寄屋主的信、收工信不受影響")
with hc.transaction() as h: h.send(hc.SYSTEM, hc.OWNER, "info", "⏳ 5 小時用量", "x")
ok(len(opending()) == 3, "用量通知不受影響")

reset(pm_1="idle", dev_1="working"); ask()
with hc.transaction() as h: h.team["agents"]["pm-1"]["state"] = "limited"; h.touch("team")
ok(len(opending()) == 1, "pm 還沒讀就不在了 → 改給屋主")
reset(pm_1="idle", dev_1="working"); ask(); cli("pm-1", "inbox")
with hc.transaction() as h: h.team["agents"]["pm-1"]["state"] = "asleep"; h.touch("team")
ok(not opending(), "pm 讀過再休息 → 不重複給屋主")
reset(dev_1="working"); ask()
with hc.transaction() as h: h.resolve(1, "dev-1")
with hc.transaction() as h: h.set_handled({2}, done=False)
ok(len(opending()) == 1, "屋主手動放回待處理 → 不會又被自動處理")
reset(dev_1="working"); ask()
cli("dev-1", "inbox"); ok(len(opending()) == 1, "寄件人自己讀信不算")
reset(dev_1="working"); ask(to="@qa"); cli("qa-1", "inbox"); ok(not opending(), "寄給角色：成員讀了就處理")
reset(pm_1="idle", dev_1="working"); o = cli("dev-1", "send", "--to", "qa-1", "--type", "info", "--subject", "s", "--body", "x"); ok(not wakes(), "info 不觸發")

# 屋主寄信
import server
def owner(to="qa-1", typ="info"):
    with hc.transaction() as h: return h.send(hc.OWNER, to, typ, "測試", "x")
def flagged(): return [m["id"] for m in msgs() if m.get("ownerWake")]
for typ in hc.TYPES:
    reset(pm_1="idle"); owner(typ=typ); ok([m["to"] for m in wakes()] == ["@pm"] and not opending() and not flagged(), f"屋主寄 {typ} 給休息的人 → 通知 pm")
for st in ("asleep", "limited"):
    reset(pm_1="idle", qa_1=st); owner(); ok([m["to"] for m in wakes()] == ["@pm"], f"收件人 {st} → 通知 pm")
reset(pm_1="idle"); owner(to="@qa"); ok([m["to"] for m in wakes()] == ["@pm"], "寄給角色 → 通知 pm")
cli("qa-1", "inbox"); ok(wakes()[0]["wake"].get("doneAt") and "pm-1" in wakes()[0]["readBy"], "收件人讀了 → pm 的通知自動處理")
reset(pm_1="idle", qa_1="idle"); owner(); owner(to="@qa", typ="request"); ok(not wakes() and not flagged(), "收件人醒著 → 不寄")
for st in ("resting", "asleep", "limited"):
    reset(pm_1=st); owner(); ok(len(msgs()) == 1 and flagged() == [1], f"pm {st} → 不寄信，信上記 ownerWake")
reset(); owner(to="@pm"); ok(len(msgs()) == 1 and flagged() == [1], "寄給休息的 pm → 面板提示")
reset(pm_1="working"); owner(to="pm-1"); owner(to="all"); ok(not wakes() and not flagged(), "寄給醒著的 pm、全體 → 不寄")
reset(pm_1="idle", dev_1="working"); cli("dev-1", "send", "--to", "owner", "--type", "question", "--subject", "s", "--body", "x")
with hc.transaction() as h: h.team["agents"]["dev-1"]["state"] = "resting"; h.touch("team")
with hc.transaction() as h: h.reply(hc.OWNER, 1, "好")
ok([m["to"] for m in wakes()] == ["@pm"], "屋主回覆給已休息的人 → 通知 pm")
reset(pm_1="idle"); owner()
with hc.transaction() as h: h.team["agents"]["pm-1"]["state"] = "resting"; h.touch("team")
ok(len(opending()) == 1, "pm 還沒讀就不在了 → 改給屋主")
reset(pm_1="idle", dev_1="waiting", qa_1="working")
with hc.transaction() as h: r = server.start_closing(h)
ok("dev-1" in r and not wakes() and not flagged(), "收工信不觸發")
reset(pm_1="idle")
with hc.transaction() as h: h.assign(TASK, "dev-1", hc.OWNER, force=True) if h.task(TASK)["status"] != "in_progress" else (h.task(TASK).update(assignee=""), h.task(TASK).update(status="todo"), h.assign(TASK, "dev-1", hc.OWNER))
ok(any(m["subject"].startswith("新任務") for m in msgs()) and not wakes() and not flagged(), "屋主面板分派（另外會問）不觸發")
reset(pm_1="idle"); o = cli("owner", "send", "--to", "qa-1", "--subject", "s", "--body", "x"); ok("任務管理（pm）去叫醒" in o, "CLI 屋主：提示通知 pm")
reset(); o = cli("owner", "send", "--to", "qa-1", "--subject", "s", "--body", "x"); ok("pm）也沒醒著" in o, "CLI 屋主：pm 沒醒的提示")
# 正式的伺服器 import
ok(True, "server 可載入")
print(n, "項全部通過")
