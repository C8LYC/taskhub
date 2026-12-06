"""多小屋入口的測試：python TaskHub/app/test_portal.py。
登錄檔放在暫存資料夾（TASKHUB_HUTS），不碰 %USERPROFILE%\\.taskhub；另外開一份真小屋副本確認 /api/state 讀得懂。"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.dont_write_bytecode = True
SRC = Path(__file__).resolve().parent.parent
TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
T = Path(os.path.realpath(TMP.name))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


PPORT, FAKE, REAL = free_port(), free_port(), free_port()
os.environ["TASKHUB_HUTS"] = str(T / "reg" / "huts.json")
os.environ["TASKHUB_PORTAL_PORT"] = str(PPORT)
os.environ.pop("TASKHUB_PORT", None)
sys.stdout.reconfigure(encoding="utf8")
sys.path.insert(0, str(SRC / "app"))
import portal as P  # noqa: E402

n = 0


def ok(c, what):
    global n
    n += 1
    print("ok  " if c else "FAIL", what)
    if not c:
        sys.exit(1)


def raises(fn, text, what):
    try:
        fn()
    except P.PortalError as e:
        return ok(text in str(e), f"{what}（{e}）")
    ok(False, what + "：沒有擋下")


def fake_hut(root: Path, project="", port=None) -> Path:
    h = root / "TaskHub"
    (h / "app").mkdir(parents=True)
    (h / "TaskHub.bat").write_text("@echo off\r\n", encoding="ascii")
    (h / "app" / "server.py").write_text("", encoding="utf-8")
    if project:
        (h / "data").mkdir()
        (h / "data" / "tasks.json").write_text(json.dumps({"project": project}), encoding="utf-8")
    if port:
        (h / "config").mkdir()
        (h / "config" / "project.json").write_text(json.dumps({"port": port}), encoding="utf-8")
    return h


# ---------------------------------------------------------------- 登錄檔
A = fake_hut(T / "遊戲 A", project="測試專案 A")
B = fake_hut(T / "b", port=8899)
C = fake_hut(T / "c")
(T / "nothut").mkdir()

ok(P.load() == {"huts": []}, "沒有登錄檔時是空的")
P.ensure_self()
ok([h["path"] for h in P.load()["huts"]] == [str(SRC)], "第一次啟動自動登錄入口所在的小屋")
ok(P.load()["huts"][0]["port"] == 8765, "自己這間沒有 project.json → 8765")
P.ensure_self()
ok(len(P.load()["huts"]) == 1, "再啟動一次不重複登錄")
P.remove(P.load()["huts"][0]["name"])

h = P.add(str(T / "遊戲 A"))
ok(h["path"] == str(A) and h["name"] == "測試專案 A" and h["port"] == 8765, "給專案根目錄也找得到 TaskHub、名稱用專案名稱（路徑含空白與中文）")
h = P.add(str(B))
ok(h["port"] == 8899 and h["name"] == "b", "有 config/project.json 的 port 就用它；沒專案名稱用資料夾名")
h = P.add(str(C))
ok(h["port"] == 8766, "預設 8765 被用了 → 自動往後找 8766")
ok(len(P.load()["huts"]) == 3, "登錄檔寫出")
ok(json.loads(Path(os.environ["TASKHUB_HUTS"]).read_text(encoding="utf-8"))["huts"][0]["name"] == "測試專案 A", "登錄檔是 UTF-8 JSON")
P.remove("c")
huts = P.load()["huts"]
raises(lambda: P.add(str(T / "nothut")), "不是小屋", "不是小屋的資料夾")
raises(lambda: P.add(str(T / "不存在")), "不是小屋", "不存在的資料夾")
raises(lambda: P.add(str(A), name="別名"), "已經登錄", "同一間小屋不能登錄兩次")
raises(lambda: P.add(str(C), name="b"), "已經有叫", "名稱重複")
raises(lambda: P.add(str(C), port=8899), "已經給", "埠重複")
raises(lambda: P.add(str(C), port=80), "1024", "埠太小")
raises(lambda: P.add(str(C), port="abc"), "數字", "埠不是數字")
raises(lambda: P.add(str(C), port=PPORT), "入口自己", "不能用入口的埠")
for bad in ('<b>', 'a"b', "a/b", "x" * 41):
    raises(lambda: P.add(str(C), name=bad), "名稱", f"名稱格式不對：{bad[:8]}")
raises(lambda: P.remove("沒有這間"), "找不到", "移除不存在的小屋")
Path(os.environ["TASKHUB_HUTS"]).write_text("{壞掉", encoding="utf-8")
raises(P.load, "格式錯誤", "登錄檔壞掉時回報檔名，不會當成空的覆蓋掉")
Path(os.environ["TASKHUB_HUTS"]).write_text(json.dumps({"huts": huts}, ensure_ascii=False), encoding="utf-8")

# ---------------------------------------------------------------- 假小屋（看 summarize）
STATE = {
    "team": {"agents": {
        "pm-1": {"role": "pm", "state": "working", "doing": "派工"},
        "dev-1": {"role": "dev", "state": "idle"},
        "qa-1": {"role": "qa", "state": "limited"},
        "docs-1": {"role": "docs", "state": "resting"},
        "hub-1": {"state": "asleep"},
    }},
    "roles": {"roles": [{"id": "pm", "title": "任務管理"}, {"id": "dev", "title": "開發"}]},
    "messages": [
        {"id": 1, "type": "question", "resolved": False, "to": "pm-1", "from": "dev-1"},
        {"id": 2, "type": "info", "resolved": False, "to": "owner", "from": "pm-1"},
        {"id": 3, "type": "info", "resolved": False, "to": "owner", "from": "pm-1", "handledAt": "x"},
        {"id": 4, "type": "request", "resolved": False, "to": "owner", "from": "qa-1"},
        {"id": 5, "type": "request", "resolved": True, "to": "owner", "from": "qa-1"},
        {"id": 6, "type": "info", "resolved": False, "to": "pm-1", "from": "owner"},
    ],
    "tasks": {"data": {"project": "假小屋", "tasks": [{"status": "in_progress"}, {"status": "review"}, {"status": "review"}, {"status": "done"}]}},
    "usage": {"five_hour": {"pct": 41.6, "resets_at": 0}},
}
s = P.summarize(STATE)
ok(s["agents"] == {"working": 1, "idle": 1, "limited": 1, "resting": 1, "asleep": 1} and s["members"] == 5, "成員狀態計數")
ok([a["name"] for a in s["awake"]] == ["pm-1", "dev-1", "qa-1"] and s["awake"][0]["role"] == "任務管理", "醒著（含上限）的人與職稱")
ok(s["openMail"] == 2, "待回覆＝需要回覆且沒結案")
ok(s["ownerMail"] == 2, "給屋主待處理＝沒按已處理的 info＋沒結案的請求")
ok(s["tasks"] == {"in_progress": 1, "review": 2, "done": 1} and s["project"] == "假小屋", "任務計數")
ok(s["usage"] == {"five_hour": 42}, "用量取整數")
ok(P.summarize({})["members"] == 0, "空的 state 不會丟錯")


class FakeHut(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = {"/api/state": STATE, "/api/mobile": {"enabled": True, "urls": [{"url": "http://100.64.1.2:1", "kind": "Tailscale"}], "devices": [{}, {}]}}.get(self.path)
        data = json.dumps(body or {"error": "x"}).encode()
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


fake = ThreadingHTTPServer(("127.0.0.1", FAKE), FakeHut)
threading.Thread(target=fake.serve_forever, daemon=True).start()
db = P.load()
OFF = free_port()
db["huts"][0]["port"] = OFF   # A → 沒人在聽的埠（8765 可能是正式小屋）
db["huts"][1]["port"] = FAKE  # b → 假小屋
P.save(db)

st = {h["name"]: h for h in P.all_status()["huts"]}
ok(st["b"]["online"] and st["b"]["ownerMail"] == 2 and st["b"]["mobile"] == {"enabled": True, "urls": [{"url": "http://100.64.1.2:1", "kind": "Tailscale"}], "devices": 2}, "開著的小屋：狀態與手機網址")
ok(not st["測試專案 A"]["online"] and not st["測試專案 A"].get("problem"), "沒開的小屋：online=false、不算錯誤")

# ---------------------------------------------------------------- 入口 HTTP 與資安
portal = ThreadingHTTPServer(("127.0.0.1", PPORT), P.Handler)
threading.Thread(target=portal.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{PPORT}"


def req(path, body=None, headers=None, method=None):
    h = {"Origin": BASE, "Content-Type": "application/json"} if body is not None else {}
    h.update(headers or {})
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, headers={k: v for k, v in h.items() if v is not None}, method=method)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


code, body, hd = req("/")
ok(code == 200 and b"TaskHub" in body and "frame-ancestors 'none'" in hd.get("Content-Security-Policy", ""), "首頁與 CSP")
code, body, _ = req("/api/huts")
ok(code == 200 and len(json.loads(body)["huts"]) == 2, "GET /api/huts")
ok(req("/api/huts", headers={"Host": f"evil.example:{PPORT}"})[0] == 403, "Host 不是本機（DNS rebinding）→ 403")
ok(req("/api/huts/remove", {"name": "b"}, headers={"Origin": None})[0] == 403, "POST 沒有 Origin → 403")
ok(req("/api/huts/remove", {"name": "b"}, headers={"Origin": "http://evil.example"})[0] == 403, "POST Origin 不同 → 403")
ok(req("/api/huts/remove", {"name": "b"}, headers={"Origin": f"http://127.0.0.1:{FAKE}"})[0] == 403, "別的小屋面板（不同埠）也不能操作入口")
ok(req("/api/huts/remove", {"name": "b"}, headers={"Sec-Fetch-Site": "cross-site"})[0] == 403, "Sec-Fetch-Site cross-site → 403")
ok(req("/api/huts/remove", {"name": "b"}, headers={"Content-Type": "text/plain"})[0] == 400, "不是 application/json → 400")
ok(len(P.load()["huts"]) == 2, "被擋下的請求都沒有改到登錄檔")
code, body, _ = req("/api/huts/add", {"path": str(C), "name": "", "port": None})
ok(code == 200 and json.loads(body)["hut"]["name"] == "c", "POST add")
code, body, _ = req("/api/huts/add", {"path": str(T / "nothut")})
ok(code == 400 and "不是小屋" in json.loads(body)["error"], "POST add 錯誤訊息")
ok(req("/api/huts/remove", {"name": "c"})[0] == 200 and len(P.load()["huts"]) == 2, "POST remove")
code, body, _ = req("/api/huts/start", {"name": "b"})
ok(code == 200 and json.loads(body).get("already"), "啟動開著的小屋 → 只回網址，不開視窗")

calls = []
real_popen = P.subprocess.Popen
P.subprocess.Popen = lambda args, **kw: calls.append((args, kw))
code, body, _ = req("/api/huts/start", {"name": "測試專案 A", "mobile": True})
P.subprocess.Popen = real_popen
if os.name == "nt":
    args, kw = calls[0]
    ok(code == 200 and args[:3] == ["cmd", "/c", "start"] and args[3] == "TaskHub 測試專案 A" and args[4] == str(A / "TaskHub.bat") and args[5] == "mobile",
       "啟動沒開的小屋：start 新視窗執行它的 TaskHub.bat mobile（不經過殼層字串）")
    ok(kw["env"]["TASKHUB_PORT"] == str(OFF) and "TASKHUB_LAUNCHER" not in kw["env"] and kw["cwd"] == str(A.parent), "帶入登錄的埠、在專案根目錄執行")
    code, body, _ = req("/api/huts/start", {"name": "測試專案 A"})
    ok(code == 400 and "剛剛已經啟動" in json.loads(body)["error"], "20 秒內連按不會開第二個視窗")
    st = {h["name"]: h for h in json.loads(req("/api/huts")[1])["huts"]}
    ok(st["測試專案 A"].get("starting"), "剛啟動、還連不上時顯示「啟動中」")
else:
    ok(code == 400, "非 Windows 改提示指令")
ok(req("/api/huts/start", {"name": "沒有"})[0] == 400, "啟動沒登錄的小屋 → 400")

# ---------------------------------------------------------------- 真小屋副本：/api/state 讀得懂
R = T / "real" / "TaskHub"
for d in ("app", "config"):
    shutil.copytree(SRC / d, R / d, ignore=shutil.ignore_patterns("__pycache__"))
(R / "data").mkdir()
for f in ("tasks.json", "team.json", "messages.json"):
    if (SRC / "app" / "testdata" / f).exists():
        shutil.copy(SRC / "app" / "testdata" / f, R / "data" / f)
shutil.copy(SRC / "TaskHub.bat", R / "TaskHub.bat")
env = dict(os.environ, TASKHUB_PORT=str(REAL), PYTHONIOENCODING="utf-8")
env.pop("TASKHUB_LAUNCHER", None)
srv = subprocess.Popen([sys.executable, str(R / "app" / "server.py")], cwd=str(R.parent), env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
try:
    h = P.add(str(R), name="真小屋副本", port=REAL)
    for _ in range(60):
        s = P.status(h)
        if s.get("online"):
            break
        time.sleep(0.25)
    team = json.loads((R / "data" / "team.json").read_text(encoding="utf-8"))
    ok(s.get("online") and s["members"] == len(team["agents"]), f"真小屋副本：online、成員 {s.get('members')} 位")
    ok(s["project"] and isinstance(s["tasks"], dict) and sum(s["tasks"].values()) > 0, f"真小屋副本：專案「{s['project']}」、任務 {s['tasks']}")
    ok(s["mobile"] == {"enabled": False, "urls": [], "devices": 0} or (s["mobile"] or {}).get("enabled") is False, "真小屋副本：/api/mobile 以本機身分讀得到")
finally:
    srv.kill()

portal.shutdown()
fake.shutdown()
print(f"\n全部 {n} 項通過")
