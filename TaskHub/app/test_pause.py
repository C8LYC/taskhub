"""任務「暫停」狀態的測試：python TaskHub/app/test_pause.py。在暫存資料夾的副本跑，不動真資料。"""
import json, os, shutil, subprocess, sys, tempfile
from pathlib import Path
SRC = Path(__file__).resolve().parent.parent
TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
C = os.path.realpath(TMP.name)
for d in ("app", "config"):
    shutil.copytree(SRC / d, Path(C) / d, ignore=shutil.ignore_patterns("__pycache__"))
os.mkdir(C + "/data")
shutil.copy(SRC / "app" / "testdata" / "team.json", C + "/data/team.json")
sys.stdout.reconfigure(encoding="utf8")
for k in [k for k in os.environ if k.startswith("TASKHUB")]:
    del os.environ[k]
sys.path.insert(0, C + "/app")
import hubcore as hc  # noqa: E402
assert os.path.normcase(str(hc.DATA)).startswith(os.path.normcase(os.path.abspath(C))), hc.DATA


def T(i, st, who=""):
    return {"id": i, "name": "名" + i, "phase": 1, "folder": "f", "deps": [], "desc": "d", "scope": "", "outOfScope": "", "contract": "",
            "gate": "", "acceptance": [{"text": "a", "ok": False}], "status": st, "assignee": who, "role": "dev", "collab": [], "notes": "",
            "startedAt": hc.now_iso()}


Path(C + "/data/tasks.json").write_text(json.dumps({"phases": {"1": "x"}, "history": [], "tasks": [
    T("T51", "blocked", "dev-3"), T("T52", "in_progress", "dev-3"), T("T53", "todo"), T("T54", "review", "dev-3"),
    T("T55", "in_progress", "dev-1")]}, ensure_ascii=False), encoding="utf8")
Path(C + "/data/messages.json").write_text('{"next": 1, "messages": []}', encoding="utf8")
with hc.transaction() as h:
    for n, a in h.team["agents"].items():
        a.pop("operator", None)
        a.update(state="resting")
    h.agent("pm-1").update(state="working", lastSeen=hc.now_iso())
    h.touch("team")
    # T51 受阻時系統寄給 pm 的 blocker
    h.send(hc.SYSTEM, "pm-1", "blocker", "受阻：T51 名T51", "等資源", task="T51")

n = 0


def ok(c, what):
    global n; n += 1
    print("ok " if c else "FAIL", what)
    if not c:
        sys.exit(1)


def cli(who, *a):
    env = {k: v for k, v in os.environ.items() if not k.startswith("TASKHUB")}
    env.update(PYTHONIOENCODING="utf8", PYTHONUTF8="1")
    r = subprocess.run([sys.executable, C + "/app/hub.py", "--as", who, *a], capture_output=True, text=True, encoding="utf8", env=env)
    return r.returncode, (r.stdout + r.stderr).strip()


H = hc.Hub
mails = lambda to=None, **k: [m for m in H().msgs["messages"] if (to is None or m["to"] == to) and all(m.get(x) == y for x, y in k.items())]

# ---- 暫停
c, out = cli("dev-3", "task", "pause", "T51", "--reason", "等資源特效定案", "--until", "資源定案")
ok(c == 0 and "已暫停" in out, f"負責人把受阻的 T51 改成暫停｜{out[-200:]}")
t = H().task("T51")
ok(t["status"] == "paused" and t["pause"]["reason"] == "等資源特效定案" and t["pause"]["until"] == "資源定案" and t["pause"]["by"] == "dev-3",
   "記下原因、恢復條件、誰暫停")
ok("⏸ 暫停：等資源特效定案（恢復條件：資源定案）" in t["notes"], "備註寫進任務")
ok(not mails(type="blocker", resolved=False), "從受阻改暫停：系統寄給 pm 的受阻信自動結案，不再寄 blocker")
ok(any(m["subject"].startswith("⏸ 暫停：T51") and m["type"] == "info" for m in mails("@pm")), "pm 醒著 → 收到 info（不是 blocker）")
c, out = cli("dev-3", "task", "pause", "T52")
ok(c != 0, "沒寫 --reason 不行")
c, out = cli("dev-3", "task", "pause", "T52", "--reason", " ")
ok(c != 0 and "原因" in out, f"原因空白不行｜{out[-120:]}")
c, out = cli("dev-1", "task", "pause", "T52", "--reason", "x")
ok(c != 0 and "權限" in out, "不是負責人也不是 pm：不能暫停")
c, out = cli("pm-1", "task", "pause", "T52", "--reason", "先讓 T55")
ok(c == 0 and H().task("T52")["status"] == "paused", "pm 可以暫停別人的任務")
ok(not any(m["subject"].startswith("⏸ 暫停：T52") for m in mails("@pm")), "pm 自己暫停不寄信給自己")
for tid, st in (("T53", "未開始"), ("T54", "待驗收")):
    c, out = cli("pm-1", "task", "pause", tid, "--reason", "x")
    ok(c != 0 and st in out, f"{st}的任務不能暫停")

# ---- 顯示
c, out = cli("dev-3", "brief")
ok("T51 名T51 [⏸ 暫停（等資源特效定案；恢復條件：資源定案）]" in out, "brief 顯示暫停原因與恢復條件")
c, out = cli("dev-3", "team")
ok("T51⏸" in out and "T52⏸" in out, "team 的任務欄標 ⏸")
c, out = cli("dev-3", "task", "show", "T51")
ok("狀態：⏸ 暫停（等資源特效定案" in out, "task show 顯示暫停")
c, out = cli("dev-3", "task", "list")
ok(c == 0 and "暫停" in out, "task list 顯示暫停")

# ---- 恢復
c, out = cli("dev-3", "task", "resume", "T53")
ok(c != 0 and "不是暫停" in out, "不是暫停中的任務不能 resume")
c, out = cli("dev-3", "task", "resume", "T51")
t = H().task("T51")
ok(c == 0 and t["status"] == "in_progress" and "pause" not in t, "負責人恢復：回到進行中、清掉暫停紀錄")
ok(not any(m["subject"].startswith("▶ 恢復：T51") for m in mails("dev-3")), "自己恢復不寄信給自己")
c, out = cli("pm-1", "task", "resume", "T52", "--notes", "T55 做完了")
ok(c == 0 and any(m["subject"].startswith("▶ 恢復：T52") and m["type"] == "request" for m in mails("dev-3")), "pm 恢復 → 負責人收到恢復通知")

# ---- 屋主
with hc.transaction() as h:
    h.set_status("T52", "paused", hc.OWNER, "屋主先停")
    ok(h.task("T52")["status"] == "paused", "屋主可以暫停")
    h.set_status("T52", "in_progress", hc.OWNER, "")
    ok(h.task("T52")["status"] == "in_progress", "屋主可以恢復")

# ---- 面板整份存檔（apply_owner_edit）
with hc.transaction() as h:
    db = json.loads(json.dumps(h.tasks_db))
    next(t for t in db["tasks"] if t["id"] == "T55")["status"] = "paused"
    h.apply_owner_edit(db)
ok(H().task("T55")["pause"]["by"] == hc.OWNER, "面板改成暫停：補上暫停紀錄（屋主）")
with hc.transaction() as h:
    db = json.loads(json.dumps(h.tasks_db))
    next(t for t in db["tasks"] if t["id"] == "T55")["status"] = "in_progress"
    h.apply_owner_edit(db)
ok("pause" not in H().task("T55") and any(m["subject"].startswith("▶ 恢復：T55") for m in mails("dev-1")), "面板改回進行中：清紀錄、通知負責人")

# ---- pause_label
ok(hc.pause_label({"status": "paused", "pause": {"reason": "r"}}) == "⏸ 暫停（r）", "pause_label 只有原因")
ok(hc.pause_label({"status": "paused"}) == "⏸ 暫停", "pause_label 沒紀錄")
ok(hc.pause_label({"status": "blocked"}) == "", "pause_label 不是暫停 → 空字串")

print(f"\n全部 {n} 項通過")
