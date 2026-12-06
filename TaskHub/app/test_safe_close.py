""" 安全收工檢查／安全關閉終端 Gemini 收工轉回 Claude 的測試。
在暫存資料夾的小屋副本跑；程序都是複製成 claude.exe／agy.exe 的 ping.exe，不碰任何真的成員視窗。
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
_team = json.loads(Path(C + "/data/team.json").read_text(encoding="utf-8"))
for _a in _team.get("agents", {}).values():  # 清掉真成員的程序紀錄，避免誤碰正式視窗
    for _k in ("proc", "operator", "usagePause", "bg", "geminiReturn", "refresh"):
        _a.pop(_k, None)
_team.pop("closing", None)
Path(C + "/data/team.json").write_text(json.dumps(_team, ensure_ascii=False), encoding="utf-8")

sys.stdout.reconfigure(encoding="utf8")
for k in [k for k in os.environ if k.startswith(("TASKHUB", "ANTIGRAVITY"))]:
    del os.environ[k]
os.environ["TASKHUB_PORT"] = "8794"
os.environ["TASKHUB_GEMINI_CLI"] = str(Path(C) / "no-such-gemini.exe")  # gemini_cli() → None：不會真的呼叫 Gemini
sys.path.insert(0, C + "/app")

import autopilot as ap  # noqa: E402
import hubcore as hc  # noqa: E402
import proc  # noqa: E402
import server  # noqa: E402

assert os.path.normcase(str(hc.DATA)).startswith(os.path.normcase(os.path.abspath(C))), hc.DATA
for a in json.loads(Path(hc.F_TEAM).read_text(encoding="utf8"))["agents"].values():
    assert not a.get("proc"), "副本裡不能有真成員的程序紀錄"

n = 0


def ok(cond, what):
    global n
    n += 1
    print("ok " if cond else "FAIL", what)
    if not cond:
        sys.exit(1)


fake_dir = Path(C) / "fake"
fake_dir.mkdir()
PING = os.environ.get("SystemRoot", r"C:\Windows") + r"\System32\PING.EXE"
shutil.copy(PING, fake_dir / "claude.exe")
shutil.copy(PING, fake_dir / "agy.exe")
SPAWNED = []
SID = "00000000-0000-4000-8000-000000000001"


def spawn(exe):
    p = subprocess.Popen([str(fake_dir / exe), "-n", "300", "127.0.0.1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    SPAWNED.append(p)
    for _ in range(40):
        i = proc.info(p.pid)
        if i:
            return p, i["t"]
        time.sleep(0.05)
    raise RuntimeError("fake 程序沒起來")


def fake_claude():
    p, t = spawn("claude.exe")
    return p, {"claude": p.pid, "claudeT": t, "at": hc.now_iso(), "sid": SID}


def fake_term():
    p, t = spawn("agy.exe")
    return p, {"agy": p.pid, "agyT": t, "at": hc.now_iso()}


def reset():
    db = json.loads(Path(hc.F_TASKS).read_text(encoding="utf8"))
    for t in db["tasks"]:
        if t.get("status") in ("in_progress", "blocked"):
            t["status"] = "todo"
            t.pop("assignee", None)
        t.pop("handoff", None)
    hc.write_json(hc.F_TASKS, db)
    team = json.loads(Path(hc.F_TEAM).read_text(encoding="utf8"))
    for a in team["agents"].values():
        for x in ("operator", "usagePause", "proc", "bg", "geminiReturn", "sid"):
            a.pop(x, None)
        a["state"] = "resting"
        a["lastSeen"] = hc.now_iso()
    team.pop("closing", None)
    hc.write_json(hc.F_TEAM, team)
    hc.write_json(hc.F_MSGS, {"next": 1, "messages": []})


def setag(name, **kw):
    with hc.transaction() as h:
        a = h.agent(name)
        for k, v in kw.items():
            if v is None:
                a.pop(k, None)
            else:
                a[k] = v
        h.touch("team")


def ag(name):
    return hc.Hub().agent(name)


def chk(s, key):
    return next(c for c in s["checks"] if c["key"] == key)


try:
    # ------------------------------------------------------------ safety()
    reset()
    p1, info1 = fake_claude()
    setag("dev-1", state="working", proc=info1)
    rows = [(p1.pid, 1, "claude.exe", "claude.exe")]
    s = hc.Hub().safety("dev-1", rows=rows)
    ok(s["canClose"] and not s["safe"] and s["forceable"], "工作中：可以關但不安全、可強制")
    ok(not chk(s, "turn")["ok"] and chk(s, "turn")["level"] == "block", "工作中：回合檢查 ⛔")
    setag("dev-1", state="idle")
    s = hc.Hub().safety("dev-1", rows=rows)
    ok(s["safe"] and all(c["ok"] for c in s["checks"]), "待命、沒背景、沒任務、沒信：全部通過")
    rows_bg = rows + [(9301, p1.pid, "powershell.exe", "powershell -File Tools/record-play.ps1"),
                      (9302, p1.pid, "python.exe", "python TaskHub/app/hub.py --as dev-1 wait --timeout 540")]
    s = hc.Hub().safety("dev-1", rows=rows_bg)
    ok(not s["safe"] and not s["forceable"] and s["bg"] == ["record-play.ps1"], "背景程序：不安全、不能強制、wait 不算")
    # 交接與信件只提醒
    db = json.loads(Path(hc.F_TASKS).read_text(encoding="utf8"))
    tid = db["tasks"][0]["id"]
    db["tasks"][0].update(status="in_progress", assignee="dev-1",
                          handoff={"by": "dev-1", "at": time.strftime("%Y-%m-%dT%H:%M:%S+08:00", time.localtime(time.time() - 7200))})
    hc.write_json(hc.F_TASKS, db)
    with hc.transaction() as h:
        h.send("pm-1", "dev-1", "question", "問一下", "內容")
    s = hc.Hub().safety("dev-1", rows=rows)
    ok(s["safe"] and not chk(s, "handoff")["ok"] and tid in chk(s, "handoff")["text"], "交接過舊：只提醒，仍可安全關")
    ok(not chk(s, "mail")["ok"] and "1 封沒讀" in chk(s, "mail")["text"] and "1 封待回覆" in chk(s, "mail")["text"], "信件：沒讀＋待回覆提醒")
    setag("dev-1", operator={"by": "Gemini", "at": hc.now_iso(), "actor": "owner"}, state="working")
    s = hc.Hub().safety("dev-1", rows=rows)
    ok(chk(s, "turn")["ok"] and s["operator"] == "Gemini", "Gemini 接手中：舊 Claude 視窗算已停下")
    setag("dev-2", state="idle")
    s = hc.Hub().safety("dev-2")
    ok(not s["canClose"] and not s["safe"], "沒有小屋開的視窗：不能關")

    # ------------------------------------------------------------ safe_close_agent()
    reset()
    p1, info1 = fake_claude()
    setag("dev-1", state="working", proc=info1)
    real_rows = proc._process_rows
    try:
        proc._process_rows = lambda: [(p1.pid, 1, "claude.exe", "claude.exe"), (9301, p1.pid, "Build.exe", "Build.exe -batchmode")]
        try:
            server.safe_close_agent("dev-1", force=True)
            ok(False, "有背景程序時強制也該被擋")
        except hc.HubError as e:
            ok("Build.exe" in str(e), "背景程序：強制也不關，訊息列出名稱")
        ok(proc.alive(p1.pid), "被擋下時程序還活著")
        proc._process_rows = lambda: [(p1.pid, 1, "claude.exe", "claude.exe")]
        try:
            server.safe_close_agent("dev-1")
            ok(False, "工作中沒 force 該被擋")
        except hc.HubError as e:
            ok("還在跑" in str(e), "工作中：不加 force 不關")
        r = server.safe_close_agent("dev-1", force=True)
        time.sleep(0.5)
        ok(not proc.alive(p1.pid) and ag("dev-1")["state"] == "resting" and not ag("dev-1").get("proc"), "強制關閉：程序結束、改回休息")
        # 待命中 → 安全關
        p2, info2 = fake_claude()
        setag("dev-2", state="idle", proc=info2)
        proc._process_rows = lambda: [(p2.pid, 1, "claude.exe", "claude.exe")]
        server.safe_close_agent("dev-2")
        time.sleep(0.5)
        ok(not proc.alive(p2.pid) and ag("dev-2")["state"] == "resting", "待命：安全關閉")
        # Gemini 接手中 → 只關舊終端，狀態不變
        p3, info3 = fake_claude()
        setag("qa-1", state="working", proc=info3, operator={"by": "Gemini", "at": hc.now_iso(), "actor": "owner"})
        proc._process_rows = lambda: [(p3.pid, 1, "claude.exe", "claude.exe")]
        server.safe_close_agent("qa-1")
        time.sleep(0.5)
        a = ag("qa-1")
        ok(not proc.alive(p3.pid) and a["state"] == "working" and a.get("operator") and not a.get("proc"), "接手中：只關舊 Claude 終端，不改狀態")
    finally:
        proc._process_rows = real_rows

    # ------------------------------------------------------------ request_return / takeover 保留 terms / handback
    reset()
    try:
        with hc.transaction() as h:
            h.request_return("pm-1", hc.OWNER)
        ok(False, "沒人接手時該被擋")
    except hc.HubError:
        ok(True, "沒人接手：不能轉回")
    with hc.transaction() as h:
        h.takeover("pm-1", "Gemini", hc.OWNER, force=True)
    tp, tinfo = fake_term()
    with hc.transaction() as h:
        h.agent("pm-1")["operator"]["terms"] = [tinfo]
        h.touch("team")
    with hc.transaction() as h:
        h.takeover("pm-1", "Gemini", "pm-1")  # Gemini 照開工提示再跑一次 takeover --no-open
    ok(ag("pm-1")["operator"].get("terms") == [tinfo], "同一位接手者重跑 takeover：保留 agy 終端紀錄")
    setag("pm-1", sid=SID)
    with hc.transaction() as h:
        m = h.request_return("pm-1", hc.OWNER, resume=False)
    a = ag("pm-1")
    ok(a["geminiReturn"]["msg"] == m["id"] and m["type"] == "request" and "handback" in m["body"], "寄收工信並記號")
    calls = []
    back = lambda n, sid: calls.append((n, sid))  # noqa: E731
    real_waiting = ap.gemini_waiting
    ap.gemini_waiting = lambda n, rows=None: True  # 下面幾項：接手者在 wait
    ok(ap.gemini_return(back) == {"pm-1": "waiting"}, "還沒交還：等待")
    ok(ap.gemini_return(back, now=time.time() + ap.RETURN_NAG + 5) == {"pm-1": "waiting"}, "超過時限：仍等待")
    nag = [x for x in hc.Hub().msgs["messages"] if x["to"] == hc.OWNER and "還沒交還" in x["subject"]]
    ap.gemini_return(back, now=time.time() + ap.RETURN_NAG + 60)
    nag2 = [x for x in hc.Hub().msgs["messages"] if x["to"] == hc.OWNER and "還沒交還" in x["subject"]]
    ok(len(nag) == 1 and len(nag2) == 1, "提醒屋主只寄一次")
    ap.gemini_waiting = real_waiting
    with hc.transaction() as h:
        h.handback("pm-1", "pm-1")
    g = ag("pm-1")["geminiReturn"]
    ok(g.get("handbackAt") and g.get("terms") == [tinfo] and not ag("pm-1").get("operator"), "handback：記下交還時間與 agy 終端")
    ok(ap.gemini_return(back) == {"pm-1": "grace"} and not calls, "交還後先等 Gemini 寫完最後一段")
    real_busy = proc.busy_children
    proc.busy_children = lambda t, rows=None, key="claude", exe="claude.exe": [{"label": "build.cmd"}] if key == "agy" else []
    try:
        ok(ap.gemini_return(back, now=time.time() + 60) == {"pm-1": "busy"}, "agy 底下有背景程序：等，不關")
        ok(ag("pm-1")["bg"] == ["build.cmd"] and proc.alive(tp.pid) and not calls, "面板顯示背景程序、終端還在")
    finally:
        proc.busy_children = real_busy
    ok(ap.gemini_return(back, now=time.time() + 60) == {"pm-1": "woke"}, "沒有背景程序：關終端並叫醒")
    time.sleep(0.5)
    a = ag("pm-1")
    ok(not proc.alive(tp.pid), "agy 終端被關掉")
    ok(calls == [("pm-1", "")], "開新對話（resume=False 不帶 sid）")
    ok(not a.get("geminiReturn") and not a.get("bg"), "清掉記號與背景標示")
    msgs = hc.Hub().msgs["messages"]
    ok(next(x for x in msgs if x["id"] == m["id"])["resolved"], "收工信自動結案（Claude 醒來不會看到舊請求）")
    ok(any(x["to"] == hc.OWNER and "已轉回 Claude" in x["subject"] for x in msgs), "寄摘要給屋主")
    # resume＝True 帶 sid；叫醒失敗要通知
    with hc.transaction() as h:
        h.takeover("pm-1", "Gemini", hc.OWNER, force=True)
        h.request_return("pm-1", hc.OWNER, resume=True)
        h.handback("pm-1", hc.OWNER)  # 屋主直接按「↩ 收回」也走同一條路
    calls.clear()
    ap.gemini_return(back, now=time.time() + 60)
    ok(calls == [("pm-1", SID)], "resume：接回原本的 session")

    def bad(n, sid):
        raise hc.HubError("叫不醒")
    with hc.transaction() as h:
        h.takeover("pm-1", "Gemini", hc.OWNER, force=True)
        h.request_return("pm-1", hc.OWNER)
        h.handback("pm-1", hc.OWNER)
    ok(ap.gemini_return(bad, now=time.time() + 60) == {"pm-1": "fail"}, "叫醒失敗：回報 fail")
    ok(any("叫不醒" in x["body"] for x in hc.Hub().msgs["messages"] if x["to"] == hc.OWNER) and not ag("pm-1").get("geminiReturn"),
       "叫醒失敗：通知屋主並清記號（不會一直重試）")

    # ------------------------------------------------------------ 沒在等信就直接收回
    def rows_of(cmd):
        return [(1, 0, "python.exe", cmd)]
    for cmd, want in (('python TaskHub/app/hub.py --as pm-1 wait --timeout 540', True),
                      ('"C:\\py\\python.exe" "D:\\x\\TaskHub\\app\\hub.py" --as "pm-1" wait', True),
                      ('python TaskHub/app/hub.py --as pm-1 inbox', False),
                      ('python TaskHub/app/hub.py --as pm-10 wait', False),
                      ('python TaskHub/app/hub.py --as qa-1 wait', False)):
        ok(ap.gemini_waiting("pm-1", rows_of(cmd)) is want, f"gemini_waiting {want}：{cmd[-40:]}")
    reset()
    tp6, tinfo6 = fake_term()
    with hc.transaction() as h:
        h.takeover("pm-1", "Gemini", hc.OWNER, force=True)
        h.agent("pm-1")["operator"]["terms"] = [tinfo6]
        h.request_return("pm-1", hc.OWNER)
    real_rows, real_busy = proc._process_rows, proc.busy_children
    proc._process_rows = lambda: []
    try:
        later = time.time() + ap.RETURN_IDLE + 5
        calls.clear()
        ok(ap.gemini_return(back, now=time.time() + 30) == {"pm-1": "waiting"}, "剛寄出收工信：先等")
        setag("pm-1", lastSeen=hc.now_iso())
        proc.busy_children = lambda t, rows=None, key="claude", exe="claude.exe": [{"label": "record-play"}]
        ok(ap.gemini_return(back, now=later) == {"pm-1": "waiting"} and ag("pm-1").get("operator"), "有背景程序：不收回")
        proc.busy_children = real_busy
        proc._process_rows = lambda: rows_of("python TaskHub/app/hub.py --as pm-1 wait --timeout 540")
        ok(ap.gemini_return(back, now=later) == {"pm-1": "waiting"} and ag("pm-1").get("operator"), "正在 wait：不收回")
        proc._process_rows = lambda: None
        ok(ap.gemini_return(back, now=later) == {"pm-1": "waiting"}, "查不到程序清單：不收回")
        proc._process_rows = lambda: []
        ok(ap.gemini_return(back, now=later) == {"pm-1": "reclaimed"} and not ag("pm-1").get("operator"), "沒在等信又沒動靜：直接收回")
        g = ag("pm-1")["geminiReturn"]
        ok(g.get("reclaimed") and g.get("handbackAt") and g.get("terms") == [tinfo6] and proc.alive(tp6.pid), "收回後照樣記終端，緩衝期內先不關")
    finally:
        proc._process_rows, proc.busy_children = real_rows, real_busy
    ok(ap.gemini_return(back, now=time.time() + 60) == {"pm-1": "woke"} and calls == [("pm-1", "")], "接著關終端、叫醒 Claude")
    ok(any("沒在等信" in x["body"] for x in hc.Hub().msgs["messages"] if x["to"] == hc.OWNER), "摘要寫明是直接收回")

    # ------------------------------------------------------------ 推信不開新分頁
    reset()
    os.environ["TASKHUB_GEMINI_BACKEND"] = "agy"
    real_cli, ap.gemini_cli = ap.gemini_cli, lambda: "agy"
    spawned = []
    rec = lambda *a, **k: spawned.append(a) or "{}"  # noqa: E731
    try:
        tp7, tinfo7 = fake_term()
        with hc.transaction() as h:
            h.takeover("pm-1", "Gemini", hc.OWNER, force=True)
            h.agent("pm-1")["operator"].update(terms=[tinfo7], conv=SID)
            h.send(hc.OWNER, "pm-1", "request", "x", "y", wake=False)
        r = ap.push_gemini_mail(now=time.time() + 600, send=rec, start=rec)
        ok(r == {"pm-1": "term"} and not spawned, "終端開著、有 conv（agy）：不 --resume 開新分頁")
        reset()
        with hc.transaction() as h:
            h.takeover("pm-1", "Gemini", hc.OWNER, force=True)
            h.request_return("pm-1", hc.OWNER)
        r = ap.push_gemini_mail(now=time.time() + 600, send=rec, start=rec)
        ok(r == {} and not spawned, "收工中、沒有終端也沒有對話：不為推信開分頁")
    finally:
        ap.gemini_cli = real_cli
        os.environ.pop("TASKHUB_GEMINI_BACKEND", None)

    # ------------------------------------------------------------ 重開接手者的 agy 終端
    reset()
    logs = Path(C) / "agylogs"
    logs.mkdir()
    os.environ["TASKHUB_AGY_LOGS"] = str(logs)
    tp8, tinfo8 = fake_term()
    c1, c2 = "00000000-0000-4000-8000-000000000002", "00000000-0000-4000-8000-000000000003"
    (logs / "cli-20260101_000000.log").write_text(
        f"Starting language server process with pid {tp8.pid}\nCreated conversation {c1} (x)\n", encoding="utf8")
    (logs / "cli-20260101_000001.log").write_text(
        f"with pid 7\nwith pid 8\nCreated conversation {c2} (x)\n", encoding="utf8")
    ok(ap.agy_conv_for(tp8.pid) == c1 and ap.agy_conv_for(7) == "" and ap.agy_conv_for(12345678) == "", "agy_conv_for：混兩個程序或找不到＝空")
    with hc.transaction() as h:
        h.takeover("qa-1", "Gemini", hc.OWNER, force=True)
        h.agent("qa-1")["operator"]["terms"] = [tinfo8]
        h.touch("team")
    started = []
    st = lambda prompt, **k: started.append((prompt, k)) or "{}"  # noqa: E731
    for who in ("qa-1", "dev-1"):
        try:
            ap.restart_gemini("qa-1", who, start=st)
            ok(False, f"{who} 該被擋")
        except hc.HubError:
            ok(True, f"{who} 不能重開 qa-1")
    try:
        ap.restart_gemini("dev-1", "pm-1", start=st)
        ok(False, "沒接手該被擋")
    except hc.HubError:
        ok(True, "沒接手：不能重開")
    real_rows, real_busy = proc._process_rows, proc.busy_children
    proc._process_rows = lambda: []
    try:
        proc.busy_children = lambda t, rows=None, key="claude", exe="claude.exe": [{"label": "build.cmd"}]
        try:
            ap.restart_gemini("qa-1", "pm-1", start=st)
            ok(False, "有背景程序該被擋")
        except hc.HubError as e:
            ok("build.cmd" in str(e) and proc.alive(tp8.pid) and not started, "有背景程序：不關、不開")
        proc.busy_children = real_busy
        r = ap.restart_gemini("qa-1", "pm-1", start=st)
    finally:
        proc._process_rows, proc.busy_children = real_rows, real_busy
    time.sleep(0.5)
    ok(r["conv"] == c1 and not proc.alive(tp8.pid) and len(started) == 1 and started[0][1]["resume"] == c1
       and started[0][1]["title"] == "TaskHub qa-1", "關舊終端、接回原對話、只開一個")
    ok(ag("qa-1")["operator"]["agyConv"] == c1 and not ag("qa-1")["operator"].get("conv"), "記在 agyConv（不影響推信）")
    r = ap.restart_gemini("qa-1", hc.OWNER, start=st)
    ok(r["conv"] == c1 and len(started) == 2, "再重開一次仍接回同一段對話")
    #：在 Antigravity 內部環境（有 LS 位址與 CSRF token）沒有 agentapi 時，gemini_backend 應選 agy，
    # 且 restart_gemini 只看 agy_path()（不因呼叫端後端是 agentapi 就誤擋）
    real_agy, real_api, real_start = hc.agy_path, hc.agentapi_path, ap.agy_start
    old_env = {k: os.environ.get(k) for k in ("TASKHUB_GEMINI_BACKEND", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN")}
    try:
        os.environ.pop("TASKHUB_GEMINI_BACKEND", None)
        os.environ["ANTIGRAVITY_LS_ADDRESS"] = "127.0.0.1:9999"
        os.environ["ANTIGRAVITY_CSRF_TOKEN"] = "tok"
        hc.agy_path = lambda: sys.executable
        hc.agentapi_path = lambda: None
        ok(hc.gemini_backend() == "agy", " 無 agentapi 時即使在 Antigravity 內也選 agy")
        ap.agy_path = lambda: sys.executable
        ap.agy_start = st
        os.environ["TASKHUB_GEMINI_BACKEND"] = "agentapi"
        r2 = ap.restart_gemini("qa-1", "pm-1")
        ok(r2["conv"] == c1 and len(started) == 3, " restart_gemini 只看 agy_path()，不受呼叫端 backend 影響")
        ap.agy_path = lambda: None
        try:
            ap.restart_gemini("qa-1", "pm-1")
            ok(False, " 沒裝 agy 應拒絕")
        except hc.HubError as e:
            ok("只支援 agy" in str(e), " 沒裝 agy 拒絕重開")
    finally:
        hc.agy_path, hc.agentapi_path, ap.agy_path, ap.agy_start = real_agy, real_api, real_agy, real_start
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    #：wt.exe 靜默沒啟動（job_file 沒被讀走）時自動退回 conhost
    real_open, real_agy2 = proc.open_terminal, hc.agy_path
    try:
        hc.agy_path = lambda: sys.executable
        calls = []
        def fake_open_stuck(bat, args, cwd, name, force_conhost=False):
            calls.append(force_conhost)
            if force_conhost:
                (hc.DATA / "agy-jobs" / f"{args[1]}.json").unlink(missing_ok=True)
                return "conhost"
            return "wt"
        proc.open_terminal = fake_open_stuck
        res = json.loads(hc.agy_start("hi", title="TaskHub qa-1"))
        ok(calls == [False, True] and res["terminal"] == "conhost", " wt 靜默沒啟動時退回 conhost")
        calls.clear()
        def fake_open_ok(bat, args, cwd, name, force_conhost=False):
            calls.append(force_conhost)
            (hc.DATA / "agy-jobs" / f"{args[1]}.json").unlink(missing_ok=True)
            return "wt"
        proc.open_terminal = fake_open_ok
        (hc.DATA / "agy-jobs" / ".last-qa-1").unlink(missing_ok=True)  # 防重複的 30 秒窗口
        res2 = json.loads(hc.agy_start("hi", title="TaskHub qa-1"))
        ok(calls == [False] and res2["terminal"] == "wt", " wt 正常讀走 job_file 時不退回")
    finally:
        proc.open_terminal, hc.agy_path = real_open, real_agy2
    os.environ.pop("TASKHUB_AGY_LOGS", None)

    # ------------------------------------------------------------ launcher 記錄 agy 終端
    import launcher
    reset()
    ap5, _t5 = fake_term()
    launcher._record_term("dev-1", ap5.pid)
    ok(not (ag("dev-1").get("operator") or {}).get("terms"), "沒人接手：不記錄 agy 終端")
    with hc.transaction() as h:
        h.takeover("dev-1", "Gemini", hc.OWNER, force=True)
        h.agent("dev-1")["operator"]["terms"] = [{"agy": 1, "agyT": 1.0}]  # 已經死掉的舊紀錄
        h.touch("team")
    launcher._record_term("dev-1", ap5.pid)
    terms = ag("dev-1")["operator"]["terms"]
    ok(len(terms) == 1 and terms[0]["agy"] == ap5.pid and terms[0]["launcher"] == os.getpid() and proc.term_alive(terms[0]),
       "接手中：記下 launcher＋agy，清掉死掉的舊紀錄")

    # ------------------------------------------------------------ HTTP API
    reset()
    srv = server.ThreadingHTTPServer(("127.0.0.1", 8794), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def api(path, body):
        req = urllib.request.Request("http://127.0.0.1:8794" + path, json.dumps(body).encode(), {"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf8"))

    p4, info4 = fake_claude()
    setag("dev-3", state="idle", proc=info4)
    code, j = api("/api/agents/safety", {"name": "dev-3"})
    ok(code == 200 and j["safe"] and j["canClose"], "API safety：待命可安全關")
    code, j = api("/api/agents/safety", {"name": "nobody"})
    ok(code == 400, "API safety：未知成員 400")
    code, j = api("/api/agents/safeclose", {"name": "dev-3"})
    time.sleep(0.5)
    ok(code == 200 and not proc.alive(p4.pid) and ag("dev-3")["state"] == "resting", "API safeclose：關掉")
    code, j = api("/api/agents/safeclose", {"name": "dev-3"})
    ok(code == 400 and "沒有小屋開的終端" in j.get("error", ""), "API safeclose：已經沒視窗 400")
    code, j = api("/api/agents/return", {"name": "dev-3"})
    ok(code == 400, "API return：沒人接手 400")
    with hc.transaction() as h:
        h.takeover("dev-3", "Gemini", hc.OWNER, force=True)
    code, j = api("/api/agents/return", {"name": "dev-3", "resume": True})
    ok(code == 200 and j["msg"] and not j["pushed"] and j["waiting"] is False, "API return：寄信、不開新對話")
    ok(j["msg"] in ag("dev-3")["operator"]["pushed"], "API return：記成推過（之後也不會為這封開分頁）")
    ok(ag("dev-3")["geminiReturn"]["resume"] is True, "API return：記下 resume")
    #：API gemini-restart
    code, j = api("/api/agents/gemini-restart", {"name": "dev-1"})
    ok(code == 400 and "不是 Gemini 接手中" in j.get("error", ""), "API gemini-restart：沒接手 400")
    real_agy3, real_st3 = ap.agy_path, ap.agy_start
    restarted = []
    try:
        ap.agy_path = lambda: sys.executable
        ap.agy_start = lambda prompt, **k: restarted.append(k) or "{}"
        code, j = api("/api/agents/gemini-restart", {"name": "dev-3"})
        ok(code == 200 and len(restarted) == 1 and restarted[0]["title"] == "TaskHub dev-3" and "restart" in j,
           "API gemini-restart：成功開啟 Gemini 終端")
    finally:
        ap.agy_path, ap.agy_start = real_agy3, real_st3
    srv.shutdown()
finally:
    for p in SPAWNED:
        try:
            p.kill()
        except OSError:
            pass

print(f"\n全部 {n} 項通過")
