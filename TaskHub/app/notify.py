"""寄給屋主的信 → 電腦通知（Windows 右下角）＋手機推播（ntfy）。只用標準函式庫，由 server.py 的背景執行緒呼叫。

設計：
- 只推「收件人剛好是 owner」的信；@角色、all、agent 之間的信都不推。
- 推播只放「寄件人＋類型＋主旨＋信件編號」，不放內文與附圖。
- 設定與進度存在 data/notify.json（本機檔案，不進版本庫），topic 不寫在程式裡。
- 伺服器負責推播（agent 的 hub.py 不連網），所以小屋面板要開著才會推。
- 小屋關著期間的信，下次開小屋時補推；一次超過 PACK 封就合併成一則，避免手機被洗版。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from xml.sax.saxutils import escape

from hubcore import DATA, OWNER, TYPES, Hub, file_lock, now_iso, read_json, ts, write_json
from proc import NO_WINDOW

F_NOTIFY = DATA / "notify.json"
DEFAULT = {"enabled": False, "server": "https://ntfy.sh", "topic": "", "clickUrl": "", "lastId": 0,
           "lastSentAt": None, "lastError": None, "lastErrorAt": None, "sent": 0,
           "desktop": True, "desktopLastId": None, "desktopError": None, "desktopErrorAt": None}
TOPIC_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")
PACK = 4               # 一次超過幾封就合併
MAX_AGE = 2 * 86400    # 超過兩天的舊信不補推
LOCK = threading.Lock()


def load() -> dict:
    cfg = dict(DEFAULT)
    cfg.update(read_json(F_NOTIFY, {}) or {})
    return cfg


def save(cfg: dict):
    write_json(F_NOTIFY, {k: cfg.get(k, v) for k, v in DEFAULT.items()})


def new_topic() -> str:
    # 約 80 bits 的亂數：topic 等於密碼，猜得到就收得到推播
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "taskhub-" + "".join(secrets.choice(alphabet) for _ in range(16))


def public(cfg: dict) -> dict:
    return {k: cfg.get(k) for k in ("enabled", "server", "topic", "clickUrl", "lastSentAt", "lastError", "lastErrorAt", "sent",
                                    "desktop", "desktopError", "desktopErrorAt")}


def update(body: dict) -> dict:
    """面板（只限電腦）修改設定。"""
    with LOCK:
        cfg = load()
        if "server" in body:
            s = str(body["server"]).strip().rstrip("/")
            if not re.fullmatch(r"https://[\w.\-]+(:\d+)?(/[\w.\-/]*)?", s):
                raise ValueError("推播伺服器必須是 https:// 開頭的網址")
            cfg["server"] = s
        if body.get("newTopic"):
            cfg["topic"] = new_topic()
        elif "topic" in body:
            t = str(body["topic"]).strip()
            if t and not TOPIC_RE.fullmatch(t):
                raise ValueError("topic 只能用英數字、底線、連字號，長度 8–64")
            cfg["topic"] = t
        if "clickUrl" in body:
            u = str(body["clickUrl"]).strip()
            if u and not re.fullmatch(r"https?://[^\s\"'<>]{1,200}", u):
                raise ValueError("點推播要開的網址格式不正確")
            cfg["clickUrl"] = u
        if "desktop" in body:
            on = bool(body["desktop"])
            if on and not cfg["desktop"]:  # 重新開啟：不補關閉期間的信
                cfg.update(desktopLastId=_max_id(), desktopError=None, desktopErrorAt=None)
            cfg["desktop"] = on
        if "enabled" in body:
            on = bool(body["enabled"])
            if on and not cfg["topic"]:
                raise ValueError("請先產生 topic")
            if on and not cfg["enabled"]:  # 剛開啟：從現在開始推，不補推以前的信
                cfg["lastId"] = _max_id()
                cfg["lastError"] = None
            cfg["enabled"] = on
        save(cfg)
        return cfg


def _max_id() -> int:
    with file_lock():
        msgs = Hub().msgs["messages"]
    return max((m["id"] for m in msgs), default=0)


def publish(cfg: dict, title: str, message: str, tags=None, priority: int = 3):
    payload = {"topic": cfg["topic"], "title": title, "message": message, "priority": priority}
    if tags:
        payload["tags"] = tags
    if cfg.get("clickUrl"):
        payload["click"] = cfg["clickUrl"]
    req = urllib.request.Request(cfg["server"] + "/", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json", "User-Agent": "TaskHub"}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310（網址已在 update() 限制為 https）
        r.read()


def test(cfg: dict | None = None):
    cfg = cfg or load()
    if not cfg["topic"]:
        raise ValueError("請先產生 topic")
    try:
        publish(cfg, "TaskHub 測試推播", "看到這則就代表設定成功了。之後寄給你的信會這樣通知你。", tags=["house"])
    except (urllib.error.URLError, OSError) as e:
        raise ValueError(f"推播失敗：{e}")


def _label(hub: Hub, m: dict) -> tuple[str, str]:
    who = hub.who(m["from"])
    return f"📬 {who} #{m['id']}", f"[{TYPES.get(m['type'], m['type'])}] {m['subject']}"


def pending(cfg: dict, msgs: list, last: int | None = None) -> list:
    cutoff = time.time() - MAX_AGE
    last = cfg["lastId"] if last is None else last
    return [m for m in msgs if m["id"] > last and m["to"] == OWNER and m["from"] != OWNER and ts(m["at"]) > cutoff]


def tick():
    """檢查一次有沒有要推的信。失敗時不前進 lastId，下次再試。"""
    cfg = load()
    if not cfg["enabled"] or not cfg["topic"]:
        return
    if cfg.get("lastErrorAt") and time.time() - ts(cfg["lastErrorAt"]) < 60:  # 失敗後等一分鐘再試
        return
    with file_lock():
        hub = Hub()
    msgs = hub.msgs["messages"]
    todo = pending(cfg, msgs)
    top = max((m["id"] for m in msgs), default=0)
    if not todo:
        if top > cfg["lastId"]:
            with LOCK:
                cur = load()
                cur["lastId"] = max(cur["lastId"], top)
                save(cur)
        return
    try:
        if len(todo) > PACK:
            lines = [f"#{m['id']} {hub.who(m['from'])}：{m['subject']}" for m in todo[-PACK:]]
            publish(cfg, f"📬 你有 {len(todo)} 封新信", "\n".join(["（最新幾封）", *lines]), priority=3)
        else:
            for m in todo:
                title, body = _label(hub, m)
                publish(cfg, title, body, priority=4 if m["type"] in ("blocker", "question", "request") else 3)
        err = None
    except (urllib.error.URLError, OSError, ValueError) as e:
        err = f"{type(e).__name__}: {e}"
    with LOCK:
        cur = load()
        if err:
            cur.update(lastError=err[:300], lastErrorAt=now_iso())
        else:
            cur.update(lastId=max(cur["lastId"], top), lastSentAt=now_iso(), lastError=None, lastErrorAt=None,
                       sent=int(cur.get("sent") or 0) + len(todo))
        save(cur)


# ------------------------------------------------------------ 電腦通知（Windows 右下角）
# 腳本是固定字串，信件內容經 XML 跳脫後用環境變數傳入，不會被當成指令。
TOAST_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType = WindowsRuntime] | Out-Null
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app)
$st = "$($notifier.Setting)"
if ($st -and $st -ne 'Enabled') { [Console]::Error.Write("Windows 通知被關閉（$st）"); exit 3 }
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($env:TASKHUB_TOAST_XML)
$notifier.Show([Windows.UI.Notifications.ToastNotification]::new($xml))
"""


def toast_xml(title: str, message: str) -> str:
    def clean(s: str, limit: int) -> str:
        s = "".join(c for c in s if c in "\n\t" or (c >= " " and not "\ud800" <= c <= "\udfff" and c not in "\ufffe\uffff"))
        return escape(s[:limit], {'"': "&quot;"})

    url = f"http://127.0.0.1:{int(os.environ.get('TASKHUB_PORT') or 8765)}/"
    return (f'<toast activationType="protocol" launch="{url}"><visual><binding template="ToastGeneric">'
            f"<text>{clean(title, 120)}</text><text>{clean(message, 300)}</text>"
            '<text placement="attribution">TaskHub 小屋</text></binding></visual></toast>')


def toast(title: str, message: str):
    """跳一則 Windows 通知；失敗丟 OSError。"""
    if sys.platform != "win32":
        raise OSError("電腦通知只支援 Windows")
    exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), r"System32\WindowsPowerShell\v1.0\powershell.exe")
    try:
        r = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", TOAST_PS], capture_output=True, timeout=20,
                           env=dict(os.environ, TASKHUB_TOAST_XML=toast_xml(title, message)), creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise OSError("跳通知逾時")
    if r.returncode:
        raise OSError(r.stderr.decode("utf-8", "replace").strip()[:200] or f"powershell 結束碼 {r.returncode}")


def desktop_test():
    try:
        toast("TaskHub 測試通知", "看到這則就代表電腦通知可以用。之後寄給你的信會這樣通知你。")
    except OSError as e:
        raise ValueError(f"跳通知失敗：{e}")


def desktop_tick():
    """寄給屋主的新信跳電腦通知。進度和手機推播分開記；失敗時不前進，一分鐘後再試。"""
    cfg = load()
    if not cfg["desktop"]:
        return
    if cfg.get("desktopErrorAt") and time.time() - ts(cfg["desktopErrorAt"]) < 60:
        return
    with file_lock():
        hub = Hub()
    msgs = hub.msgs["messages"]
    top = max((m["id"] for m in msgs), default=0)
    last = cfg["desktopLastId"]
    todo = [] if last is None else pending(cfg, msgs, last)  # None＝第一次啟用：從現在開始，不補舊信
    err = None
    try:
        if len(todo) > PACK:
            lines = [f"#{m['id']} {hub.who(m['from'])}：{m['subject']}" for m in todo[-3:]]
            toast(f"📬 你有 {len(todo)} 封新信", "\n".join(lines))
        else:
            for m in todo:
                toast(*_label(hub, m))
    except OSError as e:
        err = str(e)
    if not todo and last is not None and top <= last:
        return
    with LOCK:
        cur = load()
        if err:
            cur.update(desktopError=err[:300], desktopErrorAt=now_iso())
        else:
            cur.update(desktopLastId=max(cur["desktopLastId"] or 0, top), desktopError=None, desktopErrorAt=None)
        save(cur)


def loop(stop: threading.Event, every: float = 5.0):
    while not stop.wait(every):
        for step in (desktop_tick, tick):  # 其中一邊失敗不影響另一邊
            try:
                step()
            except Exception:  # noqa: BLE001  背景執行緒不能讓伺服器掛掉
                pass
