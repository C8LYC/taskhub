"""依角色選模型的測試：python TaskHub/app/test_models.py。在暫存資料夾的副本跑，不動真資料。"""
import json, os, shutil, sys, tempfile
from pathlib import Path
SRC = Path(__file__).resolve().parent.parent
TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
C = os.path.realpath(TMP.name)
for d in ("app", "config"):
    shutil.copytree(SRC / d, Path(C) / d, ignore=shutil.ignore_patterns("__pycache__"))
os.mkdir(C + "/data")
_rp = Path(C) / "config" / "roles.json"; _rd = json.loads(_rp.read_text(encoding="utf-8"))
[r.update(defaultOperator="gemini") for r in _rd["roles"] if r["id"] == "docs"]  # 測「角色預設交給 Gemini」
_rp.write_text(json.dumps(_rd, ensure_ascii=False), encoding="utf-8")
shutil.copy(SRC / "app" / "testdata" / "team.json", C + "/data/team.json")
sys.stdout.reconfigure(encoding="utf8")
for k in [k for k in os.environ if k.startswith("TASKHUB")]:
    del os.environ[k]
sys.path.insert(0, C + "/app")
import hubcore as hc  # noqa: E402
assert os.path.normcase(str(hc.DATA)).startswith(os.path.normcase(os.path.abspath(C))), hc.DATA


def T(i, st, who="", role="dev"):
    return {"id": i, "name": "名" + i, "phase": 1, "folder": "f", "deps": [], "desc": "d", "scope": "", "outOfScope": "", "contract": "",
            "gate": "", "acceptance": [{"text": "a", "ok": False}], "status": st, "assignee": who, "role": role, "collab": [], "notes": ""}


Path(C + "/data/tasks.json").write_text(json.dumps({"phases": {"1": "x"}, "history": [], "tasks": [
    T("M1", "in_progress", "hub-1", "hub"), T("M2", "todo", "", "hub"), T("M3", "done", "hub-1", "hub")]}, ensure_ascii=False), encoding="utf8")
Path(C + "/data/messages.json").write_text('{"next": 1, "messages": []}', encoding="utf8")
with hc.transaction() as h:
    for nm, a in h.team["agents"].items():
        for k in ("operator", "model", "geminiModel", "proc"):
            a.pop(k, None)
        a.update(state="resting")
    h.touch("team")

n = 0


def ok(cond, msg):
    global n
    n += 1
    print(("✓ " if cond else "✗ ") + msg)
    if not cond:
        raise SystemExit(1)


def err(fn, text):
    try:
        fn()
    except hc.HubError as e:
        return text in str(e)
    return False


h = hc.Hub()
# 角色預設
for nm, cl, gm in (("pm-1", "sonnet", "flash"), ("docs-1", "sonnet", "flash"), ("hub-1", "sonnet", "pro"),
                   ("dev-1", "opus", "pro"), ("qa-1", "opus", "pro")):
    i = h.model_info(nm)
    ok(i["claude"] == cl and i["gemini"] == gm and i["claudeFrom"] == "role", f"{nm} 角色預設 {cl}/{gm}")
ok(h.model_info("docs-1")["operator"] == "gemini" and h.model_info("pm-1")["operator"] == "claude", "docs 預設交給 Gemini")
ok(h.claude_model("pm-1") == "claude-sonnet-5-5" and h.claude_model("dev-1") == "claude-opus-5-5", "claude_model 給完整 id")

# 權限與驗證
with hc.transaction() as h:
    ok(err(lambda: h.set_model("hub-1", "dev-1", claude="opus"), "只有本人"), "別人不能改")
    ok(err(lambda: h.set_model("hub-1", "hub-1", claude="haiku"), "只能是"), "不認得的 Claude 模型")
    ok(err(lambda: h.set_model("hub-1", "hub-1", gemini="ultra"), "只能是"), "不認得的 Gemini 模型")
    ok(err(lambda: h.set_model("hub-1", "hub-1"), "沒有要改"), "沒指定要改什麼")
    ok(err(lambda: h.set_model("hub-1", "hub-1", task="M2", claude="opus"), "不是 hub-1 的任務"), "不能改別人的任務")

# 任務指定：任務結束自動失效
with hc.transaction() as h:
    h.set_model("hub-1", "hub-1", claude="opus", task="M1", reason="難")
h = hc.Hub()
ok(h.model_info("hub-1")["claudeFrom"] == "task:M1" and h.model_info("hub-1")["claude"] == "opus", "任務指定 opus 生效")
ok(any("hub-1 升級為 opus" in m["subject"] and m["to"] == "@pm" and m["type"] == "info" for m in h.msgs["messages"]), "本人升級寄 info 給 @pm")
with hc.transaction() as h:
    h.task("M1")["status"] = "done"
    h.touch("tasks")
ok(hc.Hub().model_info("hub-1")["claude"] == "sonnet", "任務完成後回到角色預設")

# 成員覆寫優先於任務；default 清掉
with hc.transaction() as h:
    h.task("M1")["status"] = "in_progress"
    h.touch("tasks")
    h.set_model("hub-1", hc.OWNER, claude="sonnet", gemini="flash_lite")
i = hc.Hub().model_info("hub-1")
ok(i["claude"] == "sonnet" and i["claudeFrom"] == "member" and i["gemini"] == "flash_lite", "成員覆寫優先")
cnt = len(hc.Hub().msgs["messages"])
with hc.transaction() as h:
    h.set_model("hub-1", "pm-1", claude="default", gemini="default")
i = hc.Hub().model_info("hub-1")
ok(i["claudeFrom"] == "task:M1" and i["geminiFrom"] == "role", "default 清掉覆寫（pm 可改）")
ok(len(hc.Hub().msgs["messages"]) == cnt, "pm／屋主改不寄信")
ok(hc.gemini_model_for("docs-1") == "flash" and hc.gemini_model_for("nobody") == "pro", "gemini_model_for")

# gemini_send 用 title 認成員的模型
calls = []
hc.gemini_backend = lambda: "agy"
hc.agy_start = lambda text, model="pro", title="", resume="": calls.append((model, title, resume)) or "{}"
hc.gemini_send("12345678-aaaa", "hi", "TaskHub docs-1")
hc.gemini_send("12345678-aaaa", "hi", "TaskHub")
ok(calls == [("flash", "TaskHub docs-1", "12345678-aaaa"), ("pro", "TaskHub", "12345678-aaaa")], "gemini_send 依成員選模型")

# 叫醒：docs 預設交給 Gemini；失敗退回 Claude；claude=True 直接開 Claude
import server as sv  # noqa: E402
sv.proc.claude_sessions = lambda *a, **k: []  # 不看這台電腦上真的 Claude 對話（~/.claude/sessions），否則同名成員正在跑時叫醒會被擋
opened, started = [], []
sv.proc.open_terminal = lambda bat, args, cwd, name: opened.append(args) or "wt"
sv.os.name = "nt"
sv.gemini_cli = lambda: "agy"
sv.gemini_start = lambda prompt, model, title: started.append((model, title)) or '{"conversationId": "abcdef12-3456"}'
ok(sv.wake_agent("docs", "docs-1") == "docs-1" and not opened and started == [("flash", "TaskHub docs-1")], "docs 叫醒 → Gemini（flash）")
a = hc.Hub().agent("docs-1")
ok(a["operator"]["by"] == "Gemini" and a["operator"].get("conv") == "abcdef12-3456", "接手並記下 conv")
with hc.transaction() as h:
    h.handback("docs-1", hc.OWNER)
sv.wake_agent("docs", "docs-1", claude=True)
ok(opened and opened[-1][1:3] == ["docs", "docs-1"] and not hc.Hub().agent("docs-1").get("operator"), "claude=True 開 Claude")
opened.clear()


def boom(*a):
    raise hc.HubError("Antigravity 沒開")


sv.gemini_start = boom
with hc.transaction() as h:
    h.heartbeat("docs-1", state="resting", force=True)
sv.wake_agent("docs", "docs-1")
ok(opened and not hc.Hub().agent("docs-1").get("operator"), "Gemini 開不起來 → 收回並開 Claude")
opened.clear()
sv.gemini_cli = lambda: None
sv.wake_agent("docs", "docs-1", force=True)
ok(opened, "沒有 Gemini → 開 Claude")
opened.clear()
sv.gemini_cli = lambda: "agy"
sv.wake_agent("pm", "pm-1", force=True)
ok(opened, "pm 照常開 Claude")
st = sv.state()
ok(st["models"]["dev-1"]["claude"] == "opus" and st["models"]["docs-1"]["operator"] == "gemini", "/api/state 有 models")

# CLI：model 指令與 task assign --model
import subprocess  # noqa: E402
env = dict(os.environ, PYTHONIOENCODING="utf-8")


def cli(*args):
    r = subprocess.run([sys.executable, C + "/app/hub.py", *args], capture_output=True, text=True, encoding="utf-8", env=env)
    return r.returncode, r.stdout + r.stderr


rc, out = cli("--as", "pm-1", "task", "assign", "M2", "hub-1", "--model", "opus")
t = hc.Hub().task("M2")
ok(rc == 0 and t.get("model") == "opus" and t["assignee"] == "hub-1", "task assign --model")
ok(any("指定 Claude 模型：opus" in m["body"] for m in hc.Hub().msgs["messages"] if m["subject"].startswith("新任務：M2")), "任務單寫上模型")
rc, out = cli("--as", "hub-1", "model")
ok(rc == 0 and "任務 M2 指定" in out or "任務 M1 指定" in out, "model 顯示來源")
rc, out = cli("--as", "hub-1", "model", "--gemini", "pro")
ok(rc == 0 and hc.Hub().agent("hub-1").get("geminiModel") == "pro", "model --gemini")
rc, out = cli("--as", "dev-1", "model", "opus", "--for", "hub-1")
ok(rc != 0 and "只有本人" in out, "CLI 擋別人改")
rc, out = cli("--as", "hub-1", "model", "opus", "--now")
ok(rc != 0 and "自己的視窗" in out, "--now 走 refresh 的檢查")
print(f"\n全部 {n} 項通過")
