"""Gemini（Antigravity）監控：用 agy CLI 查 Gemini 用量、看接手中的 Gemini 對話在不在跑，
Gemini 用量快滿時讓接手中的成員安全收工。只用標準函式庫；這台電腦沒有 agy 時整個功能安靜關閉。

查用量的方式（2026-11-28 實測，agy 1.5.19）：
- `agy -p "/usage"` 不行：print 模式不會展開 /usage，會被當成提示詞送給模型（白花一次用量）。
- `agy acp`（Agent Client Protocol，stdin/stdout 的 JSON-RPC）送 initialize＋session/new（或 session/load）後，
  agy 內建的語言伺服器會在 127.0.0.1 開一個 HTTPS 埠和一個 HTTP 埠。HTTP 埠的
  `exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary`（Connect 協定、JSON、body {}）
  不用 token 就回傳帳號用量：Gemini 群組的 5 小時／每週剩餘比例與重置時間（Claude／GPT 另一組）。
  `GetAllCascadeTrajectories` 回傳 agy 自己的對話與狀態（CASCADE_RUN_STATUS_IDLE／RUNNING）。
- 整個過程不呼叫模型、不花用量（usage_update used=0）。session/new 會留下一個空對話檔，所以第一次之後都用
  session/load 重用同一個（id 記在 data/gemini.json 的 probeSession），工作目錄是 data/agy-probe。
- 用量是帳號層級的：Antigravity 桌面版、agy CLI 共用同一份額度，所以接手用的桌面版對話也適用。
- 接手中的 Gemini 對話（桌面版 Antigravity 開的）是否在跑：用 agentapi get-conversation-metadata 查（需要 Antigravity 開著）。

data/gemini.json：{"at", "ok", "error", "gemini": {"five": {"pct", "reset"}, "week": {...}}, "third": {...},
                   "cli": {"running": [...]}, "convs": {成員: {"conv", "status", "at", "error"}}, "probeSession"}
pct 是「已用」百分比（跟 Claude 的用量顯示一致）；reset 是 unix 秒。
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request

from hubcore import DATA, HubError, Hub, OWNER, SYSTEM, agentapi_call, gemini_send, now_iso, read_json, transaction, write_json

F_STATE = DATA / "gemini.json"
PROBE_DIR = DATA / "agy-probe"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
QUOTA_RPC = "/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
TRAJ_RPC = "/exa.language_server_pb.LanguageServerService/GetAllCascadeTrajectories"
_LOCK = threading.Lock()  # 同時只跑一個 agy


def agy_path() -> str | None:
    for p in (os.environ.get("TASKHUB_AGY"), os.path.expandvars(r"%LOCALAPPDATA%\agy\bin\agy.exe"), shutil.which("agy")):
        if p and os.path.isfile(p):
            return p
    return None


def state() -> dict:
    try:
        return read_json(F_STATE, {}) or {}
    except (OSError, ValueError):
        return {}


def _save(update: dict) -> dict:
    s = state()
    s.update(update)
    try:
        write_json(F_STATE, s)
    except (OSError, HubError):
        pass
    return s


# ---------------------------------------------------------------- 解析

def _epoch(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        from datetime import datetime
        return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def parse_quota(resp: dict) -> dict:
    """RetrieveUserQuotaSummary 的回應 → {"gemini": {"five", "week"}, "third": {...}}。
    protobuf 的 JSON 會省略 0：沒有 remainingFraction＝剩 0（已用 100%）。"""
    out = {}
    for g in ((resp or {}).get("response") or {}).get("groups") or []:
        for b in g.get("buckets") or []:
            bid = b.get("bucketId") or ""
            grp = "gemini" if bid.startswith("gemini") else "third" if bid.startswith("3p") else None
            win = {"5h": "five", "weekly": "week"}.get(b.get("window") or "")
            if not grp or not win:
                continue
            rem = float(b.get("remainingFraction") or 0.0)
            out.setdefault(grp, {})[win] = {"pct": round(max(0.0, min(1.0, 1 - rem)) * 100, 1), "reset": _epoch(b.get("resetTime"))}
    return out


def parse_running(resp: dict, skip: str = "") -> list:
    """GetAllCascadeTrajectories → 正在跑的 agy 對話 id（不含小屋自己查用量用的那個）。"""
    res = []
    for cid, t in ((resp or {}).get("trajectorySummaries") or {}).items():
        if cid != skip and "RUNNING" in str(t.get("status") or ""):
            res.append(cid)
    return res


def parse_conv_status(out: str) -> str:
    """agentapi get-conversation-metadata 的輸出 → running／idle／done／unknown（格式還沒實際看過，寬鬆比對）。"""
    m = re.search(r"CASCADE_RUN_STATUS_([A-Z_]+)", out or "") or re.search(r'"(?:status|runStatus)"\s*:\s*"([A-Za-z_]+)"', out or "")
    if not m:
        return "unknown"
    v = m.group(1).upper()
    return "running" if "RUNNING" in v or "BUSY" in v else "idle" if "IDLE" in v or "WAIT" in v else v.lower()


# ---------------------------------------------------------------- agy acp

def _listen_ports(pid: int) -> list:
    out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True,
                         encoding="utf-8", errors="replace", creationflags=NO_WINDOW).stdout or ""
    ports = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3] == "LISTENING" and parts[4] == str(pid):
            m = re.match(r"127\.0\.0\.1:(\d+)$", parts[1])
            if m:
                ports.append(int(m.group(1)))
    return ports


def _rpc_http(port: int, path: str, timeout=8) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=b"{}",
                                 headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 只連本機
        return json.loads(r.read().decode("utf-8", "replace"))


def probe(timeout: float = 40) -> dict:
    """開一個 agy acp、查用量與 agy 對話狀態、關掉。回傳 {"gemini", "third", "cli", "probeSession"}；失敗丟 RuntimeError。"""
    exe = agy_path()
    if not exe:
        raise RuntimeError("這台電腦沒有 agy（Antigravity CLI）")
    PROBE_DIR.mkdir(parents=True, exist_ok=True)
    sid = state().get("probeSession") or ""
    with _LOCK:
        p = subprocess.Popen([exe, "acp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             cwd=str(PROBE_DIR), creationflags=NO_WINDOW)
        replies: "queue.Queue[dict]" = queue.Queue()

        def reader():
            for line in p.stdout:
                try:
                    msg = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if "id" in msg:
                    replies.put(msg)
        threading.Thread(target=reader, daemon=True).start()
        end = time.time() + timeout

        def call(i, method, params):
            p.stdin.write((json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n").encode())
            p.stdin.flush()
            while time.time() < end:
                try:
                    msg = replies.get(timeout=max(0.1, end - time.time()))
                except queue.Empty:
                    break
                if msg.get("id") == i:
                    return msg
            raise RuntimeError(f"agy 沒有回應 {method}")

        try:
            call(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
            sess = {"cwd": str(PROBE_DIR), "mcpServers": []}
            if not sid or "error" in call(2, "session/load", {"sessionId": sid, **sess}):
                r = call(3, "session/new", sess)
                if "error" in r:
                    raise RuntimeError(f"agy 開不了 session：{str(r['error'])[:200]}")
                sid = (r.get("result") or {}).get("sessionId") or ""
                if sid:
                    _save({"probeSession": sid})
            quota = traj = None
            while time.time() < end and quota is None:
                for port in _listen_ports(p.pid):
                    try:
                        quota = _rpc_http(port, QUOTA_RPC)
                    except (OSError, ValueError, urllib.error.URLError):
                        continue  # HTTPS 埠用 http 打會 400，換下一個
                    try:
                        traj = _rpc_http(port, TRAJ_RPC)
                    except (OSError, ValueError, urllib.error.URLError):
                        traj = None
                    break
                else:
                    time.sleep(0.5)
            if quota is None:
                raise RuntimeError("agy 的語言伺服器沒有回應用量查詢")
        finally:
            try:
                p.kill()
            except OSError:
                pass
    q = parse_quota(quota)
    if not q.get("gemini"):
        raise RuntimeError("用量回應裡沒有 Gemini 的資料")
    return {**q, "cli": {"running": parse_running(traj or {}, sid)}, "probeSession": sid}


# ---------------------------------------------------------------- 接手中的 Gemini 對話

def gemini_operated(hub) -> dict:
    """{成員: operator}，只算 Gemini 接手中的。"""
    return {n: a["operator"] for n, a in hub.team["agents"].items()
            if (a.get("operator") or {}).get("by", "").lower().startswith("gemini")}


def live_terms(op: dict | None) -> list:
    """：接手者記錄的 agy 終端（operator.terms）裡還活著的。"""
    import proc
    return [t for t in (op or {}).get("terms") or [] if proc.term_alive(t)]


def scan_agy() -> list:
    """：目前在跑的 agy.exe（{pid, ppid, cmd}）。一次 WMI 查詢，查不到回 []。"""
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command",
                            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-CimInstance Win32_Process -Filter \"Name='agy.exe'\" | "
                            "Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        rows = json.loads(r.stdout or "[]")
    except Exception:  # noqa: BLE001
        return []
    rows = rows if isinstance(rows, list) else [rows]
    return [{"pid": x.get("ProcessId"), "ppid": x.get("ParentProcessId"), "cmd": x.get("CommandLine") or ""} for x in rows if x]


_AS_TAKEOVER = re.compile(r"--as\s+([\w.-]+)\s+takeover\b")


def adopt_terms(scan_fn=None) -> list:
    """： 之前開的 agy 終端沒記在 operator.terms，面板會當成睡著、轉回 Claude 時也關不掉。
    從 agy 命令列裡的「--as <成員> takeover」認回來（只認 Gemini 接手中、還沒記錄過的程序）。回傳補登的成員。"""
    import proc
    ops = gemini_operated(Hub())
    if not ops:
        return []
    known = {t.get("agy") for op in ops.values() for t in op.get("terms") or []}
    found = []
    for r in (scan_fn or scan_agy)():
        m = _AS_TAKEOVER.search(r["cmd"])
        if not m or m.group(1) not in ops or r["pid"] in known:
            continue
        kid, par = proc.info(r["pid"]), proc.info(r["ppid"])
        if not kid or kid["exe"] != "agy.exe":
            continue
        t = {"agy": r["pid"], "agyT": kid["t"], "at": now_iso(), "adopted": True}
        if par and par["exe"] == "python.exe":
            t.update(launcher=r["ppid"], launcherT=par["t"])
        found.append((m.group(1), t))
    if not found:
        return []
    with transaction() as h:
        for name, t in found:
            op = (h.agent(name) or {}).get("operator")
            if op and str(op.get("by", "")).lower().startswith("gemini"):
                op["terms"] = ([x for x in op.get("terms") or [] if proc.term_alive(x)] + [t])[-8:]
        h.touch("team")
    return [n for n, _ in found]


def conv_status(conv: str, call=None) -> dict:
    call = call or agentapi_call
    try:
        out = call(["get-conversation-metadata", conv], timeout=30)
    except HubError as e:
        msg = str(e)
        return {"status": "noapp" if "沒有開著" in msg else "error", "error": msg[:200]}
    st = parse_conv_status(out)
    return {"status": st, **({"raw": out[:300]} if st == "unknown" else {})}


# ---------------------------------------------------------------- 定時更新＋安全收工

def settings() -> dict:
    import autopilot
    return autopilot.settings()


def refresh(now=None, probe_fn=None, conv_fn=None) -> dict:
    """查一次用量與接手中的對話狀態，寫進 data/gemini.json。probe_fn／conv_fn 讓測試替換。"""
    now = now or time.time()
    upd = {"at": int(now)}
    try:
        r = (probe_fn or probe)()
        upd.update(ok=True, error="", gemini=r.get("gemini"), third=r.get("third"), cli=r.get("cli"),
                   probeSession=r.get("probeSession") or state().get("probeSession"), okAt=int(now))
    except Exception as e:  # noqa: BLE001 查不到就記錯誤，面板顯示上一次的數字
        upd.update(ok=False, error=str(e)[:300])
    ops = gemini_operated(Hub())
    convs = {}
    for n, op in ops.items():
        convs[n] = {"conv": op.get("conv"), "at": int(now),
                    **((conv_fn or conv_status)(op["conv"]) if op.get("conv")
                       else {"status": "term"} if live_terms(op) else {"status": "noconv"})}
    upd["convs"] = convs
    return _save(upd)


def high(s: dict | None = None, cfg: dict | None = None, now=None) -> dict:
    """Gemini 用量是否到了收工線。回傳 {"key", "why", "pct", "reset"} 或 {}（數字太舊、已過重置時間都不算）。"""
    s = s if s is not None else state()
    cfg = cfg or settings()
    now = now or time.time()
    if not s.get("okAt") or now - s["okAt"] > 30 * 60:
        return {}
    g = s.get("gemini") or {}
    for win, lim, label in (("week", cfg.get("geminiWeekStopAt", 97), "每週"), ("five", cfg.get("geminiStopAt", 90), "5 小時")):
        b = g.get(win) or {}
        lim = float(lim or 0)
        if lim > 0 and b.get("pct", 0) >= lim and (not b.get("reset") or b["reset"] > now):
            return {"key": f"{win}:{b.get('reset')}", "why": label, "pct": b["pct"], "reset": b.get("reset")}
    return {}


def _hm(epoch) -> str:
    return time.strftime("%m/%d %H:%M", time.localtime(epoch)) if epoch else "（不明）"


def stop_text(name: str, h: dict) -> str:
    return (f"⛔ Gemini {h['why']}用量已用 {h['pct']:.0f}%（{_hm(h['reset'])} 重置），快到上限了。你正在接手 {name}，請立刻安全收工：\n"
            f"1. 手上的事做到能安全停下的段落（不要開始新的工作，也不要停在一半）。\n"
            f"2. 有進行中的任務：用 python TaskHub/app/hub.py --as {name} task handoff <任務id> --file - 更新交接文件（修改中的檔案、卡點、下一步）。\n"
            f"3. python TaskHub/app/hub.py --as {name} status idle --doing \"Gemini 用量快滿已停下：<做到哪、下一步>\"\n"
            f"4. python TaskHub/app/hub.py --as {name} handback\n"
            f"5. 然後停止，不要再執行任何指令，也不要再等信。")


def guard(now=None, send=None, s=None) -> dict:
    """Gemini 用量到收工線：請每位 Gemini 接手中的成員安全收工（每個窗口只請一次），並通知屋主。"""
    now = now or time.time()
    h = high(s, now=now)
    if not h:
        return {}
    send = send or gemini_send
    hub = Hub()
    todo = [n for n, op in gemini_operated(hub).items() if op.get("quotaStop") != h["key"]]
    done = []
    for n in todo:
        text = stop_text(n, h)
        with transaction() as t:
            op = (t.agent(n) or {}).get("operator")
            if not op or op.get("quotaStop") == h["key"]:
                continue
            op["quotaStop"], op["quotaStopAt"] = h["key"], now_iso()
            mid = t.send(SYSTEM, n, "request", f"⛔ Gemini 用量 {h['pct']:.0f}%：請安全收工", text, wake=False)
            mid = mid.get("id") if isinstance(mid, dict) else mid
            if mid:  # 下面直接送進對話了，別讓推信再推一次
                op["pushed"] = (list(op.get("pushed") or []) + [mid])[-200:]
            conv = op.get("conv")
            t.touch("team")
        pushed = ""
        if conv:
            try:
                send(conv, text, f"TaskHub {n}")
                pushed = "已送進他的 Gemini 對話"
            except HubError as e:
                pushed = f"送進 Gemini 對話失敗（{str(e)[:120]}），信已放在他的信箱"
        else:
            pushed = "沒有記錄到 Gemini 對話，信已放在他的信箱"
        done.append(f"{n}：{pushed}")
    if done:
        with transaction() as t:
            t.send(SYSTEM, OWNER, "info", f"⛔ Gemini {h['why']}用量 {h['pct']:.0f}%：已請接手中的成員收工",
                   "小屋請 Gemini 寫交接、status、handback 後停下：\n" + "\n".join(f"- {x}" for x in done) +
                   f"\nGemini {_hm(h['reset'])} 重置。Claude 有額度的話，可以在面板叫醒這些成員接續。", wake=False)
    return {"asked": done, **h}


def due(s: dict, cfg: dict, now: float, operated: bool) -> bool:
    every = float(cfg.get("geminiWatchFast", 120) if operated else cfg.get("geminiWatchEvery", 600))
    return every > 0 and now - float(s.get("at") or 0) >= every


def tick(now=None) -> dict:
    """autopilot 每 30 秒呼叫：到時間才查（有 Gemini 接手時 2 分鐘一次，否則 10 分鐘），然後檢查收工線。"""
    now = now or time.time()
    if not agy_path():
        return {}
    cfg = settings()
    s = state()
    if due(s, cfg, now, bool(gemini_operated(Hub()))):
        try:
            adopt_terms()
        except Exception:  # noqa: BLE001 補登失敗不影響查用量
            pass
        s = refresh(now)
    return guard(now, s=s)
