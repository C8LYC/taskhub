"""TaskHub 多小屋入口（方案 A）：一頁看所有小屋的狀態、開啟面板、啟動沒開的小屋。只用標準函式庫。

  python portal.py                      啟動入口（http://127.0.0.1:8760），第一次會自動登錄這間小屋
  python portal.py list                 列出登錄的小屋
  python portal.py add <TaskHub 資料夾> [--name 名稱] [--port 埠]
  python portal.py remove <名稱>

設計：
- 各小屋完全不改：各自用獨立埠（TASKHUB_PORT，或分享版的 config/project.json 的 port）。
- 登錄檔：%USERPROFILE%\\.taskhub\\huts.json（TASKHUB_HUTS 可改位置）：{"huts": [{"name", "path", "port"}]}。
  path 是小屋的 TaskHub 資料夾（裡面有 TaskHub.bat 和 app/server.py）。
- 入口由伺服器端去讀各小屋的 /api/state、/api/mobile（127.0.0.1，小屋視為本機請求），瀏覽器不必跨埠，不需要替小屋開 CORS。
- 啟動小屋：在新視窗執行該小屋的 TaskHub.bat open（或 mobile），用環境變數 TASKHUB_PORT 帶入登錄的埠。

資安：
- 只聽 127.0.0.1，不提供手機模式（手機請直接連各小屋已配對的網址，入口頁有列出）。
- 檢查 Host 標頭必須是本機＋入口埠（防 DNS rebinding）。
- 寫入（登錄、移除、啟動）必須是 POST、application/json、Origin 等於 Host，且 Sec-Fetch-Site 不可是 cross-site（防 CSRF）。
- 只會啟動「登錄檔裡、資料夾內確實有 TaskHub.bat 與 app/server.py」的小屋；名稱與埠都檢查格式，啟動時不經過殼層字串組合。
"""
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

sys.dont_write_bytecode = True
APP = Path(__file__).resolve().parent
HOME = APP.parent                      # 這間小屋的 TaskHub 資料夾
PAGE = APP / "portal.html"
PORT = int(os.environ.get("TASKHUB_PORTAL_PORT", "8760"))
LOCAL_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
DEFAULT_HUT_PORT = 8765
NAME_RE = re.compile(r"[^\x00-\x1f<>\"'`&\\/]{1,40}")
LOCK = threading.Lock()
STARTED: dict[str, float] = {}          # 小屋名稱 -> 最近一次從入口啟動的時間（避免連按開出好幾個視窗）
AWAKE = ("working", "idle")            # idle＝回合結束、在背景等信


class PortalError(Exception):
    pass


# ---------------------------------------------------------------- 登錄檔
def huts_file() -> Path:
    env = os.environ.get("TASKHUB_HUTS")
    return Path(env) if env else Path.home() / ".taskhub" / "huts.json"


def load() -> dict:
    f = huts_file()
    try:
        db = json.loads(f.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {"huts": []}
    except (OSError, ValueError) as e:
        raise PortalError(f"登錄檔 {f} 讀不到或格式錯誤：{e}") from e
    if not isinstance(db, dict) or not isinstance(db.get("huts"), list):
        raise PortalError(f"登錄檔 {f} 格式錯誤：需要 {{\"huts\": [...]}}")
    return db


def save(db: dict):
    f = huts_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(db, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, f)


def hut_home(path: str) -> Path:
    """接受小屋的 TaskHub 資料夾，或它的上一層（專案根目錄）。"""
    p = Path(os.path.expandvars(os.path.expanduser(str(path).strip().strip('"')))).resolve()
    for cand in (p, p / "TaskHub"):
        if (cand / "TaskHub.bat").is_file() and (cand / "app" / "server.py").is_file():
            return cand
    raise PortalError(f"{p} 不是小屋：找不到 TaskHub.bat 與 app/server.py")


def project_port(home: Path) -> int:
    """分享版的 config/project.json 有 port 就用它，否則 8765。"""
    try:
        port = json.loads((home / "config" / "project.json").read_text(encoding="utf-8-sig")).get("port")
    except (OSError, ValueError, AttributeError):
        port = None
    return port if isinstance(port, int) and 1024 <= port <= 65535 else DEFAULT_HUT_PORT


def project_name(home: Path) -> str:
    try:
        name = json.loads((home / "data" / "tasks.json").read_text(encoding="utf-8-sig")).get("project")
    except (OSError, ValueError, AttributeError):
        name = None
    return (name if isinstance(name, str) and name.strip() else home.parent.name)[:40]


def check_port(port) -> int:
    try:
        port = int(port)
    except (TypeError, ValueError) as e:
        raise PortalError(f"埠必須是數字：{port}") from e
    if not 1024 <= port <= 65535:
        raise PortalError("埠必須在 1024～65535")
    if port == PORT:
        raise PortalError(f"{port} 是入口自己的埠")
    return port


def check_name(name) -> str:
    name = str(name or "").strip()
    if not NAME_RE.fullmatch(name):
        raise PortalError("名稱要 1～40 字，不能有引號、斜線、< > & 等符號")
    return name


def add(path, name=None, port=None) -> dict:
    home = hut_home(path)
    with LOCK:
        db = load()
        port = check_port(port) if port not in (None, "") else None
        if port is None:  # 沒指定：用專案設定；被別間佔了就往後找
            used = {h.get("port") for h in db["huts"]}
            port = project_port(home)
            while port in used or port == PORT:
                port += 1
        name = check_name(name or project_name(home))
        for h in db["huts"]:
            if Path(h.get("path", "")).resolve() == home:
                raise PortalError(f"這間小屋已經登錄為「{h.get('name')}」")
            if h.get("name") == name:
                raise PortalError(f"已經有叫「{name}」的小屋")
            if h.get("port") == port:
                raise PortalError(f"埠 {port} 已經給「{h.get('name')}」用了")
        hut = {"name": name, "path": str(home), "port": port}
        db["huts"].append(hut)
        save(db)
    return hut


def remove(name) -> dict:
    with LOCK:
        db = load()
        for i, h in enumerate(db["huts"]):
            if h.get("name") == name:
                db["huts"].pop(i)
                save(db)
                return h
    raise PortalError(f"找不到小屋「{name}」")


def find(name) -> dict:
    for h in load()["huts"]:
        if h.get("name") == name:
            return h
    raise PortalError(f"找不到小屋「{name}」")


def ensure_self():
    """登錄檔是空的（第一次用）就登錄入口所在的這間小屋。"""
    try:
        if not load()["huts"]:
            add(HOME, port=int(os.environ.get("TASKHUB_PORT") or project_port(HOME)))
    except PortalError:
        pass


# ---------------------------------------------------------------- 讀各小屋狀態
def listening(port: int, timeout=0.6) -> bool:
    """埠上有沒有人在聽。Windows 連到沒開的本機埠要等約 2 秒才回拒絕，所以先用短逾時探一下。"""
    try:
        socket.create_connection(("127.0.0.1", port), timeout=timeout).close()
        return True
    except OSError:
        return False


def fetch(port: int, path: str, timeout=4.0):
    if not listening(port):
        raise ConnectionRefusedError(f"埠 {port} 沒有人在聽")
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 只連本機
        return json.loads(r.read().decode("utf-8"))


def summarize(st: dict) -> dict:
    agents = (st.get("team") or {}).get("agents") or {}
    roles = {r.get("id"): r for r in (st.get("roles") or {}).get("roles") or [] if isinstance(r, dict)}
    counts: dict[str, int] = {}
    awake = []
    for n, a in agents.items():
        s = a.get("state") or "resting"
        counts[s] = counts.get(s, 0) + 1
        if s in AWAKE or s == "limited":
            awake.append({"name": n, "state": s, "doing": (a.get("doing") or "")[:80],
                          "role": roles.get(a.get("role"), {}).get("title") or a.get("role", "")})
    msgs = st.get("messages") or []
    needs = ("question", "request", "handoff", "blocker")
    open_n = sum(1 for m in msgs if m.get("type") in needs and not m.get("resolved"))
    owner = sum(1 for m in msgs if m.get("to") == "owner" and m.get("from") != "owner" and not m.get("handledAt")
                and (m.get("type") not in needs or not m.get("resolved")))
    tasks = ((st.get("tasks") or {}).get("data") or {})
    tcount: dict[str, int] = {}
    for t in tasks.get("tasks") or []:
        tcount[t.get("status", "todo")] = tcount.get(t.get("status", "todo"), 0) + 1
    usage = {k: round(v.get("pct", 0)) for k, v in (st.get("usage") or {}).items() if isinstance(v, dict) and "pct" in v}
    return {"project": tasks.get("project") or "", "agents": counts, "awake": awake, "members": len(agents),
            "openMail": open_n, "ownerMail": owner, "tasks": tcount, "usage": usage}


def status(hut: dict) -> dict:
    out = {"name": hut.get("name"), "port": hut.get("port"), "path": hut.get("path"), "url": f"http://127.0.0.1:{hut.get('port')}/"}
    try:
        home = hut_home(hut.get("path", ""))
        out["valid"] = True
        out["bat"] = str(home / "TaskHub.bat")
    except PortalError as e:
        out["valid"], out["problem"] = False, str(e)
    started = STARTED.get(hut.get("name"), 0)
    try:
        st = fetch(hut["port"], "/api/state")
        out["online"] = True
        out.update(summarize(st))
    except urllib.error.HTTPError as e:
        out["online"], out["problem"] = False, f"埠 {hut['port']} 有回應但不是這間小屋（HTTP {e.code}）"
        return out
    except (OSError, ValueError) as e:  # 連不上＝沒開
        out["online"] = False
        if time.time() - started < 45:
            out["starting"] = True
        elif not isinstance(e, (ConnectionError, TimeoutError, urllib.error.URLError)):
            out["problem"] = f"讀不到狀態：{type(e).__name__}"
        return out
    try:
        mob = fetch(hut["port"], "/api/mobile")
        out["mobile"] = {"enabled": bool(mob.get("enabled")), "urls": mob.get("urls") or [],
                         "devices": len(mob.get("devices") or [])}
    except (OSError, ValueError):
        out["mobile"] = None
    return out


def all_status() -> dict:
    db = load()
    huts = db["huts"]
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(huts)))) as ex:
        res = list(ex.map(status, huts)) if huts else []
    return {"huts": res, "file": str(huts_file()), "port": PORT, "self": str(HOME), "canStart": os.name == "nt"}


# ---------------------------------------------------------------- 啟動小屋
def start(name, mobile=False) -> dict:
    hut = find(name)
    home = hut_home(hut["path"])
    port = check_port(hut["port"])
    try:
        fetch(port, "/api/state", timeout=1.0)
        return {"already": True, "url": f"http://127.0.0.1:{port}/"}
    except (OSError, ValueError):
        pass
    if time.time() - STARTED.get(name, 0) < 20:
        raise PortalError("剛剛已經啟動過了，請稍等小屋視窗出現")
    if os.name != "nt":
        raise PortalError(f"這台電腦不是 Windows：請在終端機執行 TASKHUB_PORT={port} {home}/taskhub.sh open")
    env = dict(os.environ, TASKHUB_PORT=str(port))
    env.pop("TASKHUB_LAUNCHER", None)
    title = f"TaskHub {name}"
    subprocess.Popen(["cmd", "/c", "start", title, str(home / "TaskHub.bat"), "mobile" if mobile else "open"],
                     cwd=str(home.parent), env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    STARTED[name] = time.time()
    return {"started": True, "url": f"http://127.0.0.1:{port}/"}


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "TaskHubPortal"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass  # 瀏覽器已經關掉或換頁

    def _error(self, code, msg):
        self._send(code, {"error": msg})

    def _local(self) -> bool:
        return self.client_address[0] in ("127.0.0.1", "::1") and self.headers.get("Host", "") in LOCAL_HOSTS

    def do_GET(self):
        if not self._local():
            return self._error(403, "入口只給這台電腦使用")
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/huts":
            try:
                return self._send(200, all_status())
            except PortalError as e:
                return self._error(500, str(e))
        return self._error(404, "找不到")

    def do_POST(self):
        if not self._local():
            return self._error(403, "入口只給這台電腦使用")
        origin = self.headers.get("Origin")
        if not origin or urlparse(origin).netloc != self.headers.get("Host", ""):
            return self._error(403, "來源不符，拒絕請求")
        if self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            return self._error(403, "來源不符，拒絕請求")
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._error(400, "需要 application/json")
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n > 20000:
                raise PortalError("內容太大")
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            if not isinstance(body, dict):
                raise PortalError("格式錯誤")
            path = self.path.split("?")[0]
            if path == "/api/huts/add":
                return self._send(200, {"hut": add(body.get("path", ""), body.get("name") or None, body.get("port"))})
            if path == "/api/huts/remove":
                return self._send(200, {"hut": remove(str(body.get("name", "")))})
            if path == "/api/huts/start":
                return self._send(200, start(str(body.get("name", "")), mobile=bool(body.get("mobile"))))
            return self._error(404, "找不到")
        except PortalError as e:
            return self._error(400, str(e))
        except (ValueError, KeyError) as e:
            return self._error(400, f"格式錯誤：{e}")
        except Exception as e:  # noqa: BLE001
            return self._error(500, f"{type(e).__name__}: {e}")


def serve(open_browser=True):
    ensure_self()
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"連接埠 {PORT} 已被使用：入口可能已經開著了，直接開啟 http://127.0.0.1:{PORT}")
        if open_browser:
            webbrowser.open(f"http://127.0.0.1:{PORT}")
        return 1
    print(f"TaskHub 小屋入口：http://127.0.0.1:{PORT}（登錄檔 {huts_file()}）。關掉這個視窗就會停止。")
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(f"http://127.0.0.1:{PORT}")).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def main(argv) -> int:
    cmd = argv[0] if argv else "serve"
    try:
        if cmd == "serve":
            return serve(open_browser="--no-browser" not in argv)
        if cmd == "list":
            huts = load()["huts"]
            print(f"登錄檔：{huts_file()}")
            if not huts:
                print("（還沒有登錄任何小屋）")
            for s in all_status()["huts"]:
                mark = "● 開著" if s.get("online") else "○ 沒開"
                print(f"{mark}  {s['name']}  埠 {s['port']}  {s['path']}" + (f"  ⚠ {s['problem']}" if s.get("problem") else ""))
            return 0
        if cmd == "add" and len(argv) >= 2:
            rest = argv[2:]
            opt = {rest[i]: rest[i + 1] for i in range(0, len(rest) - 1, 2)}
            h = add(argv[1], opt.get("--name"), opt.get("--port"))
            print(f"已登錄「{h['name']}」：埠 {h['port']}，{h['path']}")
            return 0
        if cmd == "remove" and len(argv) >= 2:
            h = remove(argv[1])
            print(f"已移除「{h['name']}」（只移除登錄，小屋檔案不動）")
            return 0
        print(__doc__)
        return 2
    except PortalError as e:
        print(f"錯誤：{e}")
        return 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main(sys.argv[1:]))
