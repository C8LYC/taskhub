"""／（A1／B1／C1）測試：#closingBox 用量收尾進度＋安全自動交接與關終端。
在暫存資料夾的小屋副本跑；使用複製成 claude.exe 的 ping.exe，不碰任何真的成員視窗。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent
TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
C = os.path.realpath(TMP.name)
for d in ("app", "config"):
    shutil.copytree(SRC / d, Path(C) / d, ignore=shutil.ignore_patterns("__pycache__"))
os.mkdir(C + "/data")
for f in ("tasks.json", "team.json"):
    shutil.copy(SRC / "app" / "testdata" / f, C + "/data")

# 清掉所有真成員的 proc，避免誤碰正式程序
_team_init = json.loads(Path(C + "/data/team.json").read_text(encoding="utf-8"))
for _a in _team_init.get("agents", {}).values():
    _a.pop("proc", None)
    _a.pop("operator", None)
    _a.pop("usagePause", None)
    _a.pop("bg", None)
Path(C + "/data/team.json").write_text(json.dumps(_team_init, ensure_ascii=False), encoding="utf-8")

sys.stdout.reconfigure(encoding="utf8")
for k in [k for k in os.environ if k.startswith(("TASKHUB", "ANTIGRAVITY"))]:
    del os.environ[k]
os.environ["TASKHUB_PORT"] = "8793"
os.environ["TASKHUB_GEMINI_CLI"] = sys.executable
os.environ["TASKHUB_AUTO_GEMINI_AT"] = "92"  # 起自動交給 Gemini 預設關閉，這裡打開來測交接流程
os.environ["TASKHUB_AUTO_GEMINI_ROLES"] = "pm"
sys.path.insert(0, C + "/app")

import autopilot as ap
import hubcore as hc
import proc
import server
import usage

assert os.path.normcase(str(hc.DATA)).startswith(os.path.normcase(os.path.abspath(C))), hc.DATA

n = 0
def ok(cond, what):
    global n
    n += 1
    print("ok " if cond else "FAIL", what)
    if not cond:
        sys.exit(1)

NOW = time.time()
def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S+08:00", time.localtime(t))

fake_dir = Path(C) / "fake"
fake_dir.mkdir()
FAKE_CLAUDE = fake_dir / "claude.exe"
shutil.copy(os.environ.get("SystemRoot", r"C:\Windows") + r"\System32\PING.EXE", FAKE_CLAUDE)

SPAWNED = []
def start_fake_claude():
    p = subprocess.Popen([str(FAKE_CLAUDE), "-n", "300", "127.0.0.1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    SPAWNED.append(p)
    for _ in range(20):
        info = proc.info(p.pid)
        if info:
            return p, {"claude": p.pid, "claudeT": info["t"], "at": iso(NOW - 600), "sid": "00000000-0000-4000-8000-000000000001"}
        time.sleep(0.05)
    raise RuntimeError("fake claude 沒起來")

def reset(pct=93.0, **st):
    db = json.loads(Path(hc.F_TASKS).read_text(encoding="utf8"))
    for t in db["tasks"]:
        if t.get("status") in ("in_progress", "blocked"):
            t["status"] = "todo"
            t.pop("assignee", None)
        t.pop("handoff", None)
    hc.write_json(hc.F_TASKS, db)
    team = json.loads(Path(hc.F_TEAM).read_text(encoding="utf8"))
    for k, a in team["agents"].items():
        for x in ("operator", "usagePause", "autoGemini", "proc", "limit", "useNag", "bg"):
            a.pop(x, None)
        a["state"] = st.get(k.replace("-", "_"), "resting")
        a["lastSeen"] = hc.now_iso()
    for x in ("autoGeminiState", "weekNotified", "usageNotified", "closing"):
        team.pop(x, None)
    hc.write_json(hc.F_TEAM, team)
    hc.write_json(hc.F_MSGS, {"next": 1, "messages": []})
    hc.write_json(usage.F_USAGE, {
        "five_hour": {"pct": pct, "resets_at": NOW + 3600, "at": int(NOW)},
        "seven_day": {"pct": 20.0, "resets_at": NOW + 86400 * 3, "at": int(NOW)},
    })

def ag(name):
    return hc.Hub().agent(name)

def owner_mail():
    return [m for m in hc.Hub().msgs["messages"] if m["to"] == "owner"]

CONV = "00000000-0000-4000-8000-000000000002"
def fake_start(prompt, model="pro", title=""):
    return json.dumps({"response": {"newConversation": {"conversationId": CONV}}})

try:
    # ------------------------------------------------------------ 1. proc.busy_children 與 label
    live_rows = proc._process_rows()
    ok(isinstance(live_rows, list) and any(r[0] == os.getpid() for r in live_rows), "真實 _process_rows 可列出目前程序")

    p_fake, pinfo = start_fake_claude()
    cpid = p_fake.pid
    # 純 hook Stop + bash 外殼 + conhost + statusline passthrough → 應回傳 []
    rows_hook = [
        (cpid, 1, "claude.exe", "claude.exe"),
        (9001, cpid, "bash.exe", '"C:\\Program Files\\Git\\bin\\bash.exe" -c "python \\"$CLAUDE_PROJECT_DIR/TaskHub/app/hub.py\\" hook Stop"'),
        (9002, 9001, "conhost.exe", "\\??\\C:\\Windows\\system32\\conhost.exe 0x4"),
        (9003, 9001, "bash.exe", '"C:\\Program Files\\Git\\bin\\..\\usr\\bin\\bash.exe" -c "python \\"$CLAUDE_PROJECT_DIR/TaskHub/app/hub.py\\" hook Stop"'),
        (9004, 9003, "python.exe", '"C:\\Program Files (x86)\\python.exe" D:/x/TaskHub/app/hub.py hook Stop'),
        (9005, cpid, "bash.exe", "-c \"'python.exe' 'D:/x/TaskHub/app/usage.py' statusline\""),
        (9006, 9005, "python.exe", "python.exe D:/x/TaskHub/app/usage.py statusline"),
        (9007, 9006, "cmd.exe", "cmd.exe /c C:\\home\\x\\.orca\\agent-hooks\\claude-statusline.cmd"),
        (9008, 9007, "node.exe", "node.exe statusline.js"),
        (9009, cpid, "python.exe", "python.exe TaskHub/app/hub.py --as pm-1 wait --timeout 540"),
    ]
    ok(proc.busy_children(pinfo, rows=rows_hook) == [], "hook Stop／wait／statusline 子樹＋bash＋conhost 全數排除")

    # 帶實際背景子程序：record-play.ps1、build.cmd + Build.exe、test_autopilot.py
    rows_busy = rows_hook + [
        (9100, cpid, "bash.exe", '-c "powershell -File Tools/record-play.ps1"'),
        (9101, 9100, "powershell.exe", 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "D:\\proj\\Tools\\record-play.ps1" -Game x'),
        (9102, cpid, "cmd.exe", 'cmd.exe /c "D:\\proj\\Tools\\build.cmd" test'),
        (9103, 9102, "Build.exe", '"C:\\Program Files\\Build\\Editor\\Build.exe" -batchmode -quit'),
        (9104, cpid, "python.exe", "python.exe TaskHub/app/test_autopilot.py"),
    ]
    kids = proc.busy_children(pinfo, rows=rows_busy)
    labels = [k["label"] for k in kids]
    ok(sorted(labels) == sorted(["record-play.ps1", "build.cmd", "Build.exe", "test_autopilot.py"]), f"偵測背景工作並取對名稱：{labels}")

    # WMI 查詢失敗（rows=None）時，對活著的 claude.exe 保守回傳非空，避免誤殺
    _orig_rows = proc._process_rows
    proc._process_rows = lambda: None
    try:
        fail_kids = proc.busy_children(pinfo)
        ok(bool(fail_kids) and fail_kids[0]["label"] == "無法確認子程序", "查詢程序失敗時保守擋下不誤殺")
    finally:
        proc._process_rows = _orig_rows

    # ------------------------------------------------------------ 2. hubcore 三條件與 claude_alive / C1
    reset(pm_1="idle", dev_2="working", qa_1="idle")
    with hc.transaction() as h:
        h.agent("pm-1")["proc"] = pinfo
        h.agent("qa-1")["proc"] = pinfo
        h.agent("qa-1")["usagePause"] = {"at": iso(NOW - 60), "reset": int(NOW + 3600), "why": "alert"}
        h.agent("dev-2")["usagePause"] = {"at": iso(NOW - 60), "reset": int(NOW + 3600), "why": "alert"}
        h.touch("team")

    _orig_rows = proc._process_rows
    proc._process_rows = lambda: rows_hook
    try:
        h = hc.Hub()
        ok(h.claude_alive("pm-1") is True, "沒 usagePause／closing 時即使 idle 仍視為視窗開著")
        ok(h.claude_alive("dev-2") is True, "有 usagePause 但還在 working → 仍視為工作中")
        ok(h.closing_ready("qa-1")[0] is True and h.claude_alive("qa-1") is False, "三條件全過 → claude_alive 視為已停下")

        proc._process_rows = lambda: rows_busy
        ready, k2 = hc.Hub().closing_ready("qa-1")
        ok(not ready and len(k2) == 4 and hc.Hub().claude_alive("qa-1") is True, "有背景子程序 → 不算收尾完成")
        try:
            with hc.transaction() as h:
                h.takeover("qa-1", "Gemini", "owner", force=False)
            ok(False, "有背景程序時不應免確認通過")
        except hc.HubError as e:
            ok("還開著" in str(e) and "record-play.ps1" in str(e), "有背景程序時錯誤訊息明確列出程序名稱")
        # 舊收工紀錄（> 12 小時）即使沒有 proc.at 也不算進行中收工
        with hc.transaction() as h:
            h.team["closing"] = {"at": iso(NOW - 13 * 3600), "agents": ["pm-1"]}
            h.touch("team")
        ok(hc.Hub().in_closing("pm-1") is False, "超過 12 小時的舊 closing 不算收尾中")
        with hc.transaction() as h:
            h.team.pop("closing", None)
            h.touch("team")
    finally:
        proc._process_rows = _orig_rows

    # ------------------------------------------------------------ 3. autopilot：A1＋B1＋auto_gemini＋sync_closing
    reset(pct=93.0, pm_1="idle", dev_2="idle")
    p_pm, info_pm = start_fake_claude()
    p_u2, info_u2 = start_fake_claude()
    with hc.transaction() as h:
        h.agent("pm-1")["proc"] = info_pm
        h.agent("dev-2")["proc"] = info_u2
        h.agent("dev-2")["usagePause"] = {"at": iso(NOW - 60), "reset": int(NOW + 3600), "why": "alert"}
        h.touch("team")

    # (a) auto_gemini 遇到 pm-1 無背景程序 → 立即安全關掉 pm-1 終端（A1：不動 dev-2）
    rows_empty_all = [
        (p_pm.pid, 1, "claude.exe", "claude.exe"),
        (p_u2.pid, 1, "claude.exe", "claude.exe"),
    ]
    r = ap.auto_gemini(now=NOW, start=fake_start, targets=lambda: [1], rows=rows_empty_all)
    time.sleep(0.2)
    a_pm = ag("pm-1")
    ok(r == {"ok": ["pm-1"]} and p_pm.poll() is not None, "auto_gemini 無背景程序 → 自動關掉 pm-1 終端")
    ok("proc" not in a_pm and a_pm["operator"].get("closedAt") and a_pm["state"] == "working", "清掉 proc、記 closedAt、保留 Gemini working 狀態")
    ok("並已安全關掉原 Claude 終端" in owner_mail()[-1]["body"], "通知屋主已關終端")
    ok(p_u2.poll() is None and "proc" in ag("dev-2"), "A1：未交給 Gemini 的 dev-2 終端不關")

    # (b) B1：有背景子程序時不硬關，30 秒 sync_closing 更新 bg；結束後自動關
    reset(pct=93.0, pm_1="idle", dev_2="idle")
    p_pm2, info_pm2 = start_fake_claude()
    p_u2b, info_u2b = start_fake_claude()
    with hc.transaction() as h:
        h.agent("pm-1")["proc"] = info_pm2
        h.agent("dev-2")["proc"] = info_u2b
        h.agent("dev-2")["usagePause"] = {"at": iso(NOW - 60), "reset": int(NOW + 3600), "why": "alert"}
        h.touch("team")
    rows_bg_pm_u2 = [
        (p_pm2.pid, 1, "claude.exe", "claude.exe"),
        (9201, p_pm2.pid, "powershell.exe", 'powershell.exe -File Tools/record-play.ps1'),
        (p_u2b.pid, 1, "claude.exe", "claude.exe"),
        (9202, p_u2b.pid, "Build.exe", "Build.exe -batchmode"),
    ]
    r = ap.auto_gemini(now=NOW, start=fake_start, targets=lambda: [1], rows=rows_bg_pm_u2)
    ok(r == {"ok": ["pm-1"]} and p_pm2.poll() is None and ag("pm-1").get("bg") == ["record-play.ps1"], "B1：有 record-play.ps1 時交接但不關終端，記下 bg")
    ok("等結束後會自動關閉" in owner_mail()[-1]["body"], "通知屋主等待背景程序")
    # sync_closing 再檢一次（背景程序還在）
    s1 = ap.sync_closing(rows=rows_bg_pm_u2)
    ok(p_pm2.poll() is None and p_u2b.poll() is None and ag("dev-2").get("bg") == ["Build.exe"], "sync_closing 更新非 Gemini 成員的 bg、不關任何終端")
    # 背景程序結束後
    rows_done_all = [(p_pm2.pid, 1, "claude.exe", "claude.exe"), (p_u2b.pid, 1, "claude.exe", "claude.exe")]
    s2 = ap.sync_closing(rows=rows_done_all)
    time.sleep(0.2)
    ok(s2.get("closed") == ["pm-1"] and p_pm2.poll() is not None and ag("pm-1")["operator"].get("closedAt"), "背景程序結束後 sync_closing 自動關掉 pm-1 終端")
    ok("bg" not in ag("pm-1") and "bg" not in ag("dev-2") and p_u2b.poll() is None, "bg 清掉、A1 仍不關 dev-2")

    # ------------------------------------------------------------ 4. server HTTP API：C1 手動交給 Gemini
    reset(pct=93.0, qa_1="idle", dev_1="idle")
    p_qa, info_qa = start_fake_claude()
    p_u1, info_u1 = start_fake_claude()
    with hc.transaction() as h:
        h.agent("qa-1")["proc"] = info_qa
        h.agent("qa-1")["usagePause"] = {"at": iso(NOW - 60), "reset": int(NOW + 3600), "why": "alert"}
        h.agent("dev-1")["proc"] = info_u1
        h.touch("team")

    srv = server.ThreadingHTTPServer(("127.0.0.1", 8793), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def api(path, body):
        req = urllib.request.Request("http://127.0.0.1:8793" + path, json.dumps(body).encode(), {"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf8"))

    _orig_rows = proc._process_rows
    proc._process_rows = lambda: [(p_qa.pid, 1, "claude.exe", "claude.exe"), (p_u1.pid, 1, "claude.exe", "claude.exe")]
    try:
        # dev-1 沒 usagePause → 仍跳「還開著」阻擋（不免確認）
        code, res = api("/api/agents/takeover", {"name": "dev-1", "operator": "Gemini", "force": False, "open": False})
        ok(code == 400 and "還開著" in res.get("error", ""), "未暫停的成員仍會阻擋要求二次確認")
        # qa-1 符合三條件 → 免二次確認、直接交接並關掉終端
        code, res = api("/api/agents/takeover", {"name": "qa-1", "operator": "Gemini", "force": False, "open": False})
        time.sleep(0.2)
        ok(code == 200 and res.get("closed") is True and p_qa.poll() is not None and ag("qa-1")["operator"].get("closedAt"),
           "C1：符合三條件時 API 免 force 直接交接並自動關終端")
    finally:
        proc._process_rows = _orig_rows

    # ------------------------------------------------------------ 5. CLI takeover／leave／SessionEnd 防護
    reset(pct=93.0, pm_1="idle")
    p_cli, info_cli = start_fake_claude()
    with hc.transaction() as h:
        h.agent("pm-1")["proc"] = info_cli
        h.agent("pm-1")["usagePause"] = {"at": iso(NOW - 60), "reset": int(NOW + 3600), "why": "alert"}
        h.touch("team")
    # 執行真實 CLI takeover（對 fake claude 無子程序，應跳過 --force 並自動關）
    env = {k: v for k, v in os.environ.items() if not k.startswith("TASKHUB")}
    env.update(PYTHONIOENCODING="utf8", TASKHUB_GEMINI_CLI=sys.executable)
    r_cli = subprocess.run([sys.executable, C + "/app/hub.py", "--as", "pm-1", "takeover", "--operator", "Gemini", "--no-open"],
                           capture_output=True, text=True, encoding="utf8", env=env)
    time.sleep(0.2)
    ok(r_cli.returncode == 0 and "已安全關掉原本的 Claude 終端" in r_cli.stdout and p_cli.poll() is not None,
       "CLI takeover 符合三條件時免 --force 並自動關掉假 claude 終端")
    # SessionEnd 與 launcher leave 不應把 Gemini 接手中的成員改成 resting
    env_claude = {**env, "TASKHUB_AGENT": "pm-1"}
    subprocess.run([sys.executable, C + "/app/hub.py", "hook", "SessionEnd"], input=json.dumps({"session_id": "s1"}),
                   capture_output=True, text=True, encoding="utf8", env=env_claude)
    ok(ag("pm-1")["state"] == "working", "SessionEnd 在接手中不把狀態改成 resting")
    subprocess.run([sys.executable, C + "/app/hub.py", "--as", "pm-1", "leave"],
                   capture_output=True, text=True, encoding="utf8", env=env_claude)
    ok(ag("pm-1")["state"] == "working", "launcher leave 在接手中不把狀態改成 resting")

    # ------------------------------------------------------------ 6. closing_due 保護背景程序＋不碰已交給 Gemini 的成員
    reset(pct=10.0, qa_1="idle", pm_1="idle")
    p_c, info_c = start_fake_claude()
    with hc.transaction() as h:
        server.start_closing(h, auto_close=True)
        h.agent("qa-1")["proc"] = info_c
        h.send("qa-1", hc.OWNER, "info", "已收工", "done")
    rows_c_busy = [(p_c.pid, 1, "claude.exe", "claude.exe"), (9301, p_c.pid, "powershell.exe", "powershell -File Tools/record-play.ps1")]
    ok("qa-1" not in server.closing_due(hc.Hub(), rows=rows_c_busy), "收工自動關視窗遇到背景程序也不誤殺")
    rows_c_idle = [(p_c.pid, 1, "claude.exe", "claude.exe")]
    ok("qa-1" in server.closing_due(hc.Hub(), rows=rows_c_idle), "收工自動關視窗無背景程序才關")

    # ------------------------------------------------------------ 7. 無頭 Edge 驗證 #closingBox 五種狀態與重置隱藏
    reset(pct=93.0, dev_2="working", dev_3="idle", hub_2="limited", qa_1="working", pm_1="working")
    p_q, info_q = start_fake_claude()
    with hc.transaction() as h:
        # 1) dev-2: ⏳ 收尾中
        h.agent("dev-2")["usagePause"] = {"at": iso(NOW - 300), "reset": int(NOW + 3600), "why": "alert"}
        # 2) dev-3: ✔ 已停下（已寫交接）
        h.agent("dev-3")["usagePause"] = {"at": iso(NOW - 300), "reset": int(NOW + 3600), "why": "alert"}
        h.tasks[0].update(assignee="dev-3", status="in_progress", handoff={"by": "dev-3", "at": iso(NOW - 60)})
        # 3) hub-2: ⏸ 等背景程序結束（build.cmd）
        h.agent("hub-2")["usagePause"] = {"at": iso(NOW - 300), "reset": int(NOW + 3600), "why": "alert"}
        h.agent("hub-2")["bg"] = ["build.cmd"]
        # 4) qa-1: 🔁 已交給 Gemini・⏸ 等背景程序結束（record-play.ps1）
        h.agent("qa-1")["usagePause"] = {"at": iso(NOW - 300), "reset": int(NOW + 3600), "why": "alert"}
        h.agent("qa-1")["operator"] = {"by": "Gemini", "at": iso(NOW - 120), "actor": "owner", "autoClose": True}
        h.agent("qa-1")["proc"] = info_q
        h.agent("qa-1")["bg"] = ["record-play.ps1"]
        # 5) pm-1: 🔁 已交給 Gemini・🚪 已關終端
        h.agent("pm-1")["usagePause"] = {"at": iso(NOW - 300), "reset": int(NOW + 3600), "why": "alert"}
        h.agent("pm-1")["operator"] = {"by": "Gemini", "at": iso(NOW - 120), "actor": "taskhub", "auto": True, "autoClose": True, "closedAt": iso(NOW - 90)}
        h.touch("tasks", "team")

    edge = shutil.which("msedge") or r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    if os.path.exists(edge):
        r_edge = subprocess.run(
            [edge, "--headless=new", "--disable-gpu", "--virtual-time-budget=4000", "--dump-dom", "http://127.0.0.1:8793/"],
            capture_output=True, text=True, encoding="utf8", timeout=25,
        )
        dom = r_edge.stdout
        ok('<div id="closingBox"><div class="closing" id="usageClosingCard">' in dom and "⏳ 用量收尾進度" in dom, "Edge 渲染 #closingBox 用量收尾進度卡")
        ok("⏳ 收尾中" in dom, "狀態 1：⏳ 收尾中")
        ok("✔ 已停下（已寫交接）" in dom, "狀態 2：✔ 已停下（已寫交接）")
        ok("⏸ 等背景程序結束（build.cmd）" in dom, "狀態 3：⏸ 等背景程序結束（附名稱）")
        ok("🔁 已交給 Gemini・⏸ 等背景程序結束（record-play.ps1）" in dom, "狀態 4：🔁 已交給 Gemini・⏸ 等背景程序")
        ok("🔁 已交給 Gemini・🚪 已關終端" in dom, "狀態 5：🔁 已交給 Gemini・🚪 已關終端")
        # 模擬重置後 wake_after_reset 清光 usagePause → 進度區自動消失
        with hc.transaction() as h:
            for a in h.team["agents"].values():
                a.pop("usagePause", None)
                a.pop("bg", None)
            h.touch("team")
        r_edge2 = subprocess.run(
            [edge, "--headless=new", "--disable-gpu", "--virtual-time-budget=4000", "--dump-dom", "http://127.0.0.1:8793/"],
            capture_output=True, text=True, encoding="utf8", timeout=25,
        )
        ok('<div id="closingBox"></div>' in r_edge2.stdout, "重置後 usagePause 清除 → 用量收尾進度區自動消失")
    else:
        print("skip Edge headless check (msedge not found)")

    srv.shutdown()
    print(f"\n全部 {n} 項通過")
finally:
    for p in SPAWNED:
        try:
            if p.poll() is None:
                p.terminate()
        except Exception:
            pass
