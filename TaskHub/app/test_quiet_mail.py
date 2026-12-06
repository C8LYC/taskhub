"""／／ 的測試：python TaskHub/app/test_quiet_mail.py。在暫存資料夾的副本跑。
info 信不叫醒、15 萬 token 換新提醒、換新沒進展偵測、輸出精簡、角色信認領。"""
import json, os, shutil, subprocess, sys, tempfile
from pathlib import Path
SRC = Path(__file__).resolve().parent.parent
TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
C = os.path.realpath(TMP.name)
for d in ("app", "config"):
    shutil.copytree(SRC / d, Path(C) / d, ignore=shutil.ignore_patterns("__pycache__"))
if (Path(C) / "config/roles.default.json").exists():
    shutil.copy(Path(C) / "config/roles.default.json", C + "/config/roles.json")
os.mkdir(C + "/data")
ROLES = json.load(open(C + "/config/roles.json", encoding="utf8"))["roles"]
WHO = ROLES[1]["id"] + "-1"  # 不是 pm 的成員
Path(C + "/data/tasks.json").write_text(json.dumps({"history": [], "tasks": [{"id": "T01", "name": "測試", "role": WHO[:-2], "status": "in_progress",
    "assignee": WHO, "startedAt": "2020-01-01T00:00:00+08:00", "deps": [], "acceptance": [{"text": "x", "ok": False}, {"text": "y", "ok": False}],
    "notes": "\n".join(f"[n{i}] 備註{i}" for i in range(9))}]}, ensure_ascii=False), encoding="utf8")
sys.stdout.reconfigure(encoding="utf8")
for k in list(os.environ):
    if k.startswith("TASKHUB"):
        del os.environ[k]
sys.path.insert(0, C + "/app")
import hubcore as hc  # noqa: E402
assert os.path.normcase(str(hc.DATA)).startswith(os.path.normcase(os.path.abspath(C))), hc.DATA
n = 0


def ok(c, what):
    global n
    n += 1
    print("ok " if c else "FAIL", what)
    if not c:
        sys.exit(1)


SID = "quiet-1"


def transcript(tokens):
    p = C + f"/t{tokens}.jsonl"
    Path(p).write_text(json.dumps({"message": {"usage": {"input_tokens": tokens}}}) + "\n")
    return p


def env_of(who):
    env = {k: v for k, v in os.environ.items() if not k.startswith("TASKHUB")}
    env.update(TASKHUB_AGENT=who, TASKHUB_ROLE=who.rsplit("-", 1)[0], TASKHUB_IDLE_WAIT="0", PYTHONIOENCODING="utf8")
    return env


def hook(event, who=WHO, **data):
    r = subprocess.run([sys.executable, C + "/app/hub.py", "hook", event], input=json.dumps({"session_id": SID, **data}),
                       capture_output=True, text=True, encoding="utf8", env=env_of(who))
    return r.stdout + r.stderr


def cli(who, *a):
    r = subprocess.run([sys.executable, C + "/app/hub.py", "--as", who, *a], capture_output=True, text=True, encoding="utf8", env=env_of(who))
    return r.returncode, (r.stdout + r.stderr).strip()


def send(*a, **kw):
    with hc.transaction() as h:
        return h.send(*a, **kw)["id"]


def unread(who=WHO):
    return [m["id"] for m in hc.Hub().inbox(who, unread_only=True)]


with hc.transaction() as h:
    h.touch("team")
hook("SessionStart", source="startup")
with hc.transaction() as h:
    h.mark_read(WHO, h.msgs["messages"])

# ---- B：info 信不叫醒
i1 = send("pm-1", WHO, "info", "已認領 X")
ok(not hc.Hub().wakes(hc.Hub().message(i1)), "成員之間的 info 不算要叫醒")
ok(hook("Stop", transcript_path=transcript(1000)).strip() == "" and i1 in unread(), "Stop：只有 info 信不擋，信留著沒讀")
ok(hook("PostToolUse", tool_input={"command": "ls"}).strip() == "" and i1 in unread(), "PostToolUse：info 不打斷")
r1 = send("pm-1", WHO, "question", "問一下")
o = hook("Stop", transcript_path=transcript(1000))
ok("問一下" in o and "已認領 X" in o and not unread(), "有提問時一起列出排著的 info")
for frm, typ, kw, what in (("owner", "info", {}, "屋主的 info"), (hc.SYSTEM, "info", {"urgent": True}, "系統標 urgent 的 info"),
                           ("gemini", "info", {}, "Gemini 交回的成果")):
    mid = send(frm, WHO, typ, what, **kw)
    ok(hc.Hub().wakes(hc.Hub().message(mid)), f"{what} 要叫醒")
    with hc.transaction() as h:
        h.mark_read(WHO, h.msgs["messages"])
old = send(hc.SYSTEM, "pm-1", "info", "T09 已完成，解鎖 T10")
ok(hc.Hub().wakes(hc.Hub().message(old)), "沒有標記的舊「已完成，解鎖」仍叫醒 pm")
with hc.transaction() as h:
    t = h.task("T01")
    t.update(status="review")
    h.notify_transition(t, "review", "done", "owner")
ok(any(m.get("urgent") for m in hc.Hub().msgs["messages"] if "已完成" in m["subject"]), "新的解鎖信標 urgent")
with hc.transaction() as h:
    h.task("T01").update(status="in_progress")
    h.touch("tasks")
    h.mark_read(WHO, h.msgs["messages"])
send("pm-1", WHO, "info", "純通知")
c, out = cli(WHO, "wait", "--timeout", "4")
ok("沒有新信件" in out, "wait：只有 info 不回來")
c, out = cli(WHO, "wait", "--timeout", "4", "--all")
ok("純通知" in out, "wait --all：info 也回來")

# ----：角色信認領
mates = [r for r in ROLES if len(r.get("members") or []) >= 2]
if mates:
    rid = mates[0]["id"]
    a, b = f"{rid}-1", f"{rid}-2"
    with hc.transaction() as h:
        for x in (a, b):
            h.join(x, rid) if not h.agent(x) else None
    mid = send("owner", f"@{rid}", "request", "改一下面板")
    c, out = cli(a, "inbox")
    ok("claim" in out, "角色信提示先 claim")
    c, out = cli(a, "claim", str(mid))
    ok(c == 0 and hc.Hub().message(mid)["claimedBy"] == a, "第一位認領成功")
    c, out = cli(b, "claim", str(mid))
    ok(c != 0 and "已由" in out, "第二位認領失敗")
    ok(mid not in [m["id"] for m in hc.Hub().inbox(b)], "第二位的信箱不再列出")
    c, out = cli(b, "reply", str(mid), "--body", "我來做")
    ok(c != 0 and "已由" in out, "第二位也不能回「我來做」")
    c, out = cli(a, "reply", str(mid), "--body", "好")
    ok(c == 0 and hc.Hub().message(mid)["resolved"], "認領者回覆結案")
    m2 = send("owner", f"@{rid}", "request", "另一件")
    c, out = cli(b, "reply", str(m2), "--keep-open", "--body", "我接")
    ok(c == 0 and hc.Hub().message(m2)["claimedBy"] == b, "直接 reply 也會認領")
else:
    print("（沒有兩位成員的角色，略過認領測試）")

# ----：輸出精簡
long_id = send("pm-1", WHO, "info", "長信", "字" * 900)
c, out = cli(WHO, "thread", str(long_id))
ok("加 --full 看全文" in out and out.count("字") < 400, "thread 預設截斷")
c, out = cli(WHO, "thread", str(long_id), "--full")
ok(out.count("字") >= 900, "thread --full 看全文")
c, out = cli(WHO, "task", "show", "T01")
ok("前面還有 4 則" in out and "備註8" in out and "備註0" not in out, "task show 的 notes 只留最後 5 則")
c, out = cli(WHO, "task", "show", "T01", "--full")
ok("備註0" in out, "task show --full 看全部")
c, out = cli(WHO, "brief")
ok("休息中（brief --full" in out or "另有" in out, "brief：休息中的成員只列人數")

# ---- C：15 萬 token 換新提醒
with hc.transaction() as h:
    h.mark_read(WHO, h.msgs["messages"])
    for m in h.inbox(WHO):
        h.resolve(m["id"], WHO)
    h.agent(WHO).pop("ctxNag", None)
    h.touch("team")
ok(hook("Stop", transcript_path=transcript(120_000)).strip() == "", "12 萬：不提醒")
o = hook("Stop", transcript_path=transcript(160_000))
ok("160k" in o and "refresh" in o, "16 萬：段落點提醒換新")
ok(hook("Stop", transcript_path=transcript(170_000)).strip() == "", "同一級只提醒一次")
ok("refresh" in hook("Stop", transcript_path=transcript(410_000)), "40% 上限照樣提醒")

# ---- C：換手沒有進展 → blocker 給 pm、停止自動換新
HO = "## 目前狀態\n做到一半。\n## 如何驗證\n跑測試。\n## 下一步\n1. 寫 A\n" + "說明" * 60


def shift():
    with hc.transaction() as h:
        return h.note_shift(h.task("T01"), WHO, "refresh")


hc.HANDOFF_DIR.mkdir(exist_ok=True)
for s in hc.HANDOFF_REQUIRED if hasattr(hc, "HANDOFF_REQUIRED") else ():
    if f"## {s}" not in HO:
        HO += f"\n## {s}\n補充內容。\n"
with hc.transaction() as h:
    h.write_handoff("T01", WHO, HO)
ok(shift()["progress"] is None, "第一筆沒得比")
ok(shift()["progress"] is False and hc.Hub().task("T01")["stall"] == 1, "第二筆沒進展 → 停滯 1")
with hc.transaction() as h:
    h.task("T01")["acceptance"][0]["ok"] = True
    h.touch("tasks")
ok(shift()["progress"] is True and hc.Hub().task("T01")["stall"] == 0, "勾了驗收項 → 有進展，歸零")
shift()
with hc.transaction() as h:
    h.write_handoff("T01", WHO, HO.replace("1. 寫 A", "1. 寫 B"))
ok(shift()["progress"] is True, "交接「下一步」變了 → 有進展")
shift()
shift()
t = hc.Hub().task("T01")
blk = [m for m in hc.Hub().msgs["messages"] if m["type"] == "blocker" and "任務可能過大" in m["subject"]]
ok(t.get("tooBig") and len(blk) == 1 and t["stall"] == 2, "連續 2 次沒進展 → 寄 blocker 給 pm，標 tooBig")
shift()
ok(len([m for m in hc.Hub().msgs["messages"] if "任務可能過大" in m["subject"]]) == 1, "已標記就不重複寄")
c, out = cli(WHO, "team")
ok("換手" in out and "⚠過大" in out, "team 顯示換手次數與過大")
c, out = cli(WHO, "brief")
ok("換手" in out and "可能過大" in out, "brief 顯示換手次數與過大")
with hc.transaction() as h:
    h.agent(WHO).pop("ctxNag", None)
    h.touch("team")
ok(hook("Stop", transcript_path=transcript(160_000)).strip() == "", "等 pm 拆分中：15 萬不再提醒換新")
ok("refresh" in hook("Stop", transcript_path=transcript(610_000)), "60% 上限仍提醒")
with hc.transaction() as h:
    h.resolve(blk[0]["id"], "pm-1")
    ok(h.too_big(h.task("T01")) is None and h.task("T01")["stall"] == 0, "pm 結案 blocker → 解除並重新計數")

# ---- 任務內容改動叫醒負責人
import taskedit  # noqa: E402
with hc.transaction() as h:
    e = {"id": 1, "by": "pm-1", "kind": "edit", "task": "T01", "reason": "r", "before": {"name": "舊"}, "after": {"name": "新"}}
    taskedit._announce(h, e, "owner")
ch = {m["to"]: m for m in hc.Hub().msgs["messages"] if m["subject"].startswith("任務內容有改")}
ok(ch[WHO].get("urgent") and not ch.get("@qa", {}).get("urgent"), "任務內容有改：只叫醒負責人")

# ---- 認領者結案後
if mates:
    m3 = send("pm-1", f"@{rid}", "request", "第三件")
    cli(a, "reply", str(m3), "--body", "做完")
    c, out = cli(b, "reply", str(m3), "--body", "我也來")
    ok(c != 0 and "已由" in out, "認領者結案後，另一位仍不能回覆")

# ---- 背景工作通知不算屋主打字
for prompt in ("<task-notification>\n<task-id>x</task-id>", "<agent-message from=\"a\">hi</agent-message>"):
    hook("UserPromptSubmit", prompt=prompt)
ok("humanAt" not in hc.Hub().agent(WHO), "背景工作通知、別的對話傳話不算屋主打字")
hook("UserPromptSubmit", prompt="好，繼續")
ok(hc.Hub().agent(WHO).get("humanAt"), "屋主打字照樣記下")

# ---- git 進展（多個資料夾、新檔）
if shutil.which("git"):
    probe = Path(C) / "repo"
    (probe / "A").mkdir(parents=True)
    (probe / "B").mkdir()
    subprocess.run(["git", "init", "-q"], cwd=probe, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "i"], cwd=probe, check=True)
    hc.HOME = probe / "TaskHub"
    (probe / "A/x.txt").write_text("1")
    s1 = hc.git_state("A/、B/、（說明文字）")
    (probe / "B/new.txt").write_text("22")
    s2 = hc.git_state("A/、B/、（說明文字）")
    ok(s1.get("dirty") and s1["dirty"] != s2.get("dirty"), "git_state：多個資料夾、未追蹤的新檔算有變化")
    ok(hc.git_state("（建置設定）") == {}, "git_state：不是資料夾就略過")

print(f"\n全部通過：{n} 項")
