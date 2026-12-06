"""TaskHub 本機伺服器：提供面板與 API（只用標準函式庫）。

  python server.py            只有這台電腦能連（http://127.0.0.1:8765）
  python server.py --mobile   也允許「已配對」的手機從同一個 Wi-Fi 或 Tailscale 連線

資安設計：
- 預設只聽 127.0.0.1，外部完全連不到。
- 手機模式下，非本機的請求一律要帶「裝置金鑰」cookie，否則只能看到配對頁。
- 裝置金鑰透過電腦面板產生的 6 位數配對碼取得：配對碼 5 分鐘失效、錯 5 次作廢；同一 IP 錯太多次會被暫時封鎖。
- 伺服器只存金鑰的 SHA-256；每台裝置都能在電腦面板上撤銷。
- 本機信任會檢查 Host 標頭（防 DNS rebinding）；寫入請求檢查 Origin 必須等於 Host（防 CSRF），cookie 設為 HttpOnly + SameSite=Lax。
  為什麼是 Lax 不是 Strict：Strict 時從其他 App（Claude App、LINE、主畫面捷徑等）點連結打開小屋，
  第一個請求不會帶 cookie，手機就會看到配對頁、被迫重新配對。Lax 只在「頂層 GET 導覽」帶 cookie，
  跨站的 POST／fetch 仍然不帶；所有寫入另外檢查 Origin＝Host 且必須是 application/json，防 CSRF 的強度不變。
- 已配對裝置每次載入面板會延長 cookie 期限（90 天滑動）；配對頁會記下「這次為什麼沒認出來」（有沒有帶 cookie、
  cookie 是否已撤銷或不認得、Sec-Fetch-Site），存到新裝置的 pairedVia 方便查原因，不記錄金鑰本身。
- 叫醒／開回來／關掉成員（手機也能按）：只接受已知的成員名字；session id 只收 UUID 格式；只結束 launcher 記錄過、而且建立時間與執行檔名相符的程序（不會殺到 pid 被重複使用的別的程式）。
- 安全關閉終端（/api/agents/safety、/api/agents/safeclose）：只接受已知成員；關之前伺服器端重新檢查，底下有背景程序一律不關（強制也不行）。
  轉回 Claude（/api/agents/return）：只對接手中的成員寄收工信並記號，交還後由伺服器自己關「launcher 記錄過」的 agy 終端、叫醒 Claude。手機也能用（同叫醒）。
  重開 Gemini 終端（/api/agents/gemini-restart）：只對 Gemini 接手中的已知成員呼叫 autopilot.restart_gemini（關掉 launcher 記錄過的舊 agy 終端並重開一個；底下有背景程序會拒絕）。手機可用（同叫醒）。
- 改模型（/api/agents/model）：只接受已知成員與固定代號（sonnet／opus／flash_lite／flash／pro／default），只寫 team.json，下次開新對話才生效。手機可用。
- 手機不能做的事：產生配對碼、管理裝置、修改推播設定、
  把成員的終端機視窗帶到前面（/api/agents/focus：只對 launcher 記錄過、還活著的 Claude／agy 終端操作，在手機上按沒有意義）。
- 信件搜尋／整串（GET /api/messages/search、/api/messages/<id>/thread）：唯讀，跟 /api/state 一樣要先通過授權；手機可用，因為 /api/state 本來就會給已配對的手機看信件。
- 信件附圖：上傳只收 PNG／JPEG／GIF／WebP（看檔頭）、單張 8 MB；下載只接受伺服器產生的檔名格式，回應加 CSP sandbox，不會當成網頁執行。
"""
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import notify as nt  # noqa: E402
import proc  # noqa: E402
import taskedit  # noqa: E402
import usage  # noqa: E402
from hubcore import (  # noqa: E402
    APP, DATA, LAUNCH, F_MSGS, F_TASKS, F_TEAM, IMAGE_TYPES, MAX_IMAGE_BYTES, MSG_KEEP_DAYS, OWNER, Hub, HubError, gemini_backend, gemini_cli, gemini_conv_id, gemini_model_for, gemini_send, gemini_start, image_file, save_image, etag, file_lock, now_iso, read_bytes, read_json, transaction, ts, write_json,
)

INDEX = APP / "index.html"
PORT = int(os.environ.get("TASKHUB_PORT", "8765"))
MOBILE = "--mobile" in sys.argv
F_DEVICES = DATA / "devices.json"
LOCAL_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}", f"[::1]:{PORT}"}
COOKIE = "th_device"
COOKIE_AGE = 7776000            # 90 天；每次載入面板會重新計算
PAIR_SEEN: dict[str, dict] = {}  # ip -> 最近一次看到配對頁時的診斷
PAIR = {"code": None, "expires": 0.0, "fails": 0}
FAILS: dict[str, list] = {}      # ip -> [連續失敗次數, 封鎖到何時]
SEC_LOCK = threading.Lock()


BAT = APP.parent / "TaskHub.bat"
STALE_SECONDS = 6 * 3600   # 狀態不是「休息」但這麼久沒動靜，視為視窗已經不在（例如當機）


def procs(hub) -> dict:
    """每位成員的 Claude Code 程序狀態（launcher 有記錄的才有）：ok／lost（視窗關了、程序還在）／dead（程序已結束）。"""
    out = {}
    for n, a in hub.team["agents"].items():
        st = proc.status(a.get("proc"))
        if st["kind"] != "none":
            st["sid"] = st.get("sid") or a.get("sid")
            out[n] = st
    return out


def gem_live(hub) -> list:
    """：operator.terms 裡還有活著的 agy 終端的成員。"""
    return [n for n, a in hub.team["agents"].items()
            if a.get("operator") and any(proc.term_alive(t) for t in a["operator"].get("terms") or [])]


def kill_agent(name: str) -> list:
    """「關掉」：結束殘留的 launcher／claude（連同背景等信的 hub.py），成員改回休息。"""
    hub = Hub()
    a = hub.agent(name)
    if not a:
        raise HubError(f"找不到成員 {name}")
    killed = proc.kill(a.get("proc"))
    with transaction() as h:
        b = h.agent(name)
        b.pop("proc", None)
        b.pop("bg", None)
        h.heartbeat(name, state="resting", force=True)
        h.log(f"{'收工後自動' if (h.team.get('closing') or {}).get('autoClose') else '屋主從小屋'}關掉 {h.who(name)}" + (f"（結束 {'、'.join(killed)}）" if killed else "（程序已經不在，只改回休息）"))
    return killed


def safe_close_agent(name: str, force: bool = False) -> dict:
    """「安全關閉終端」：伺服器端重新檢查一次（不信任面板上的舊結果）才關。
    有背景程序一律不關（連強制都不行，避免誤殺 建置／測試）；回合還在跑要 force。
    由 Gemini 接手中的成員只關舊 Claude 終端，狀態留給 Gemini（不改回休息）。"""
    hub = Hub()
    s = hub.safety(name)
    if not s["canClose"]:
        raise HubError(f"{name} 沒有小屋開的終端機視窗可以關（或程序已經結束）")
    if s["bg"]:
        raise HubError(f"{name} 底下還有背景程序（{'、'.join(s['bg'])}），現在關會一起結束它們。請等它跑完再關。")
    if not s["safe"] and not force:
        raise HubError("還不能安全關閉：" + "；".join(c["text"] for c in s["checks"] if c["level"] == "block" and not c["ok"]))
    a = hub.agent(name)
    if not s["operator"]:
        killed = kill_agent(name)
    else:
        old = dict(a.get("proc") or {})
        killed = proc.kill(old)
        with transaction() as h:
            b = h.agent(name)
            if (b.get("proc") or {}).get("claude") == old.get("claude"):
                b.pop("proc", None)
            h.touch("team")
    with transaction() as h:
        warn = [c["text"] for c in s["checks"] if not c["ok"]]
        h.log(f"屋主確認後{'強制' if not s['safe'] else '安全'}關閉 {h.who(name)} 的終端" + (f"（提醒：{'；'.join(warn)}）" if warn else ""))
    return {"killed": killed, "safety": s}


def return_to_claude(name: str, resume: str = "") -> None:
    """：接手者交還後叫醒 Claude。resume＝舊 session id（接回原本對話），空字串＝開新對話讀交接文件。
    舊的 Claude 視窗還開著就先關掉，免得同一位成員兩個視窗。"""
    a = Hub().agent(name)
    if not a:
        raise HubError(f"找不到成員 {name}")
    old = dict(a.get("proc") or {})
    remote = old.get("remote", True) is not False
    if old:
        proc.kill(old)
        for _ in range(20):
            if not proc.status(old).get("claude"):
                break
            time.sleep(0.25)
        with transaction() as h:
            h.agent(name).pop("proc", None)
            h.touch("team")
    if resume and not re.fullmatch(r"[0-9a-fA-F-]{36}", resume):
        resume = ""
    wake_agent(a["role"], name, remote=remote, force=True, resume=resume)


def focus_agent(name: str) -> str:
    """「跳到終端機」：把成員的終端機視窗帶到最前面。回傳 front（成功）或 flash（Windows 不讓搶前景，改閃工作列）。
    Gemini 接手中、agy 終端還開著時跳到 agy 終端：正在等屋主按權限的那個優先，否則最新開的。"""
    a = Hub().agent(name)
    if not a:
        raise HubError(f"找不到成員 {name}")
    terms = [t for t in (a.get("operator") or {}).get("terms") or [] if proc.term_alive(t)]
    if terms:
        perm = a.get("perm") or {}
        waiting = perm.get("pid") if perm.get("source") == "agy" else None
        terms.sort(key=lambda t: waiting is not None and t.get("agy") == waiting)  # 穩定排序：等權限的排到最後
        for t in reversed(terms):
            hwnd = proc.term_window(t)
            if hwnd:
                return proc.focus_window(hwnd)
        raise HubError(f"找不到 {name} 的 agy 終端機視窗")
    p = a.get("proc")
    if proc.status(p)["kind"] != "ok":
        raise HubError(f"{name} 沒有開著的終端機視窗（或不是用 TaskHub.bat／小屋叫醒的）")
    hwnd = proc.find_window(p)
    if not hwnd:
        raise HubError(f"找不到 {name} 的終端機視窗")
    return proc.focus_window(hwnd)


def reopen_agent(name: str, why: str = "") -> str:
    """「開回來」：結束殘留的程序，在新視窗用 claude --resume 接回這位成員最後一個 session。"""
    hub = Hub()
    a = hub.agent(name)
    if not a:
        raise HubError(f"找不到成員 {name}")
    sid = (a.get("proc") or {}).get("sid") or a.get("sid") or ""
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", sid):
        raise HubError(f"沒有 {name} 的對話紀錄（session id），只能用「叫醒」開新對話")
    remote = (a.get("proc") or {}).get("remote", True) is not False
    proc.kill(a.get("proc"))
    for _ in range(20):  # 等舊程序真的結束，避免兩個視窗同時接同一個對話
        if not proc.status(a.get("proc")).get("claude"):
            break
        time.sleep(0.25)
    with transaction() as h:
        h.agent(name).pop("proc", None)
        h.heartbeat(name, state="resting", force=True)
    wake_agent(a["role"], name, remote=remote, force=True, resume=sid, why=why)
    return sid


def wake_gemini(name: str, force: bool = False) -> bool:
    """：預設交給 Gemini 的角色（roles.json defaultOperator＝gemini，例如 docs）叫醒時改由 Gemini 接手，不開 Claude 視窗。
    開不出 Gemini 對話就收回、回傳 False，由呼叫端退回開 Claude。"""
    with transaction() as h:
        h.takeover(name, "Gemini", OWNER, force=force)
        prompt = h.takeover_prompt(name)
    try:
        conv = gemini_conv_id(gemini_start(prompt, gemini_model_for(name), f"TaskHub {name}"))
    except HubError as e:
        with transaction() as h:
            h.handback(name, OWNER)
            h.log(f"{name} 預設交給 Gemini，但開不出 Gemini 對話（{str(e)[:120]}），改開 Claude")
        return False
    with transaction() as h:
        op = (h.agent(name) or {}).get("operator")
        if op and conv:
            op["conv"] = conv
        h.log(f"叫醒 {name}：依角色設定交給 Gemini（{gemini_model_for(name)}）")
        h.touch("team")
    return True


def wake_agent(role: str, name: str = "", remote: bool = True, force: bool = False, resume: str = "", why: str = "",
               claude: bool = False) -> str:
    """在這台電腦開一個新的終端機視窗叫醒 agent（等同執行 TaskHub.bat agent <角色> <名字>）。

    手機也能呼叫（已配對的裝置本來就能分派任務、寄信）；視窗開在電腦上，手機再用 Claude App 遠端對話。
    只接受已知的角色 id 與 agent 名字，不會把任意文字交給命令列。"""
    hub = Hub()
    if not hub.role(role):
        raise HubError(f"未知的角色 {role}")
    if name:
        a = hub.agent(name)
        if not a or a.get("role") != role:
            raise HubError(f"{name} 不是 {role} 的成員")
    else:
        name = hub.next_name(role)
    if not re.fullmatch(r"[\w\-]{1,40}", name):
        raise HubError("名字只能用英數字、底線與連字號")
    a = hub.agent(name)
    if a and a.get("state") not in (None, "resting") and not force:
        if time.time() - ts(a.get("lastSeen")) < STALE_SECONDS:
            raise HubError(f"{name} 的 Claude Code 視窗可能還開著（{a.get('state')}），直接在那個視窗或手機 Claude App 跟他說話就好。"
                           f"確定視窗已經關了，再按一次「仍要叫醒」。")
    if os.name != "nt":
        raise HubError(f"這個系統不能從面板開視窗，請在終端機執行：{LAUNCH} agent {role} {name}".rstrip())
    live = proc.claude_sessions(name, fresh=True)  #：不只看 team.json 的 proc，~/.claude/sessions 有同名活著的對話就不再開新的
    if live:
        hint = "idle 的對話可以直接在那個視窗說話，或用 SendMessage 傳話。" if live[0]["status"] == "idle" else "請在那個視窗或手機 Claude App 跟他說話。"
        raise HubError(f"{name} 已經有活著的 Claude 對話（pid {'、'.join(str(x['pid']) for x in live)}，{live[0]['status'] or '狀態未知'}），不再開新的。{hint}")
    if why not in ("", "reset"):
        raise HubError("未知的開回原因")
    if (a and not resume and not why and not claude and not a.get("operator")
            and hub.model_info(name)["operator"] == "gemini" and gemini_cli() and wake_gemini(name, force)):
        return name
    args = ["agent" if remote else "agent-local", role, name] + (["--resume", resume] if resume else []) + (["--why", why] if why else [])
    if resume and not re.fullmatch(r"[\w\-]{1,80}", resume):
        raise HubError("session id 格式不對")
    # 新的終端機視窗獨立執行，關掉小屋也不影響它。：有 Windows Terminal 就用它（TaskHub Agent 設定檔，
    # 程序結束分頁就關），沒有就退回 conhost（ cmd /c LineWrap=0 的固定標題）。細節見 proc.open_terminal。
    kind = proc.open_terminal(str(BAT), args, str(APP.parent.parent), name)
    with transaction() as h:
        h.log(f"{'用量重置，小屋自動' if why == 'reset' else '屋主從小屋'}{'開回' if resume else '叫醒'} {name}"
              f"（{'遠端控制' if remote else '只在電腦'}{'・Windows Terminal' if kind == 'wt' else ''}）")
    return name


CLOSING_BODY = """屋主要離開了，請收工：
1. 正在做的事做到一個安全的段落就停下（不要開始新的大工作、不要做到一半就停）。
2. 手上有進行中的任務：用 task handoff 更新交接文件（從「下一步」能直接接續）。
3. 用 status 寫下你現在的狀況。
4. 寄一封很短的信給 owner，主旨就寫「已收工」（type info），內容一兩句：做到哪、下次從哪開始。
5. 然後結束這個回合。不要再開始新的工作；之後收到的信等屋主回來再處理。"""


def start_closing(hub, auto_close=False) -> list:
    """請所有醒著的 agent 收工。已經在休息（視窗開著但沒在跑）的不寄，他們本來就是安全的。
    auto_close：收工完（回了「已收工」而且回合已結束）就關掉小屋開的視窗；本來就停著的視窗也一起關。"""
    running = [n for n, a in hub.team["agents"].items()
               if a.get("state") in ("working", "idle", "waiting", "blocked") and time.time() - ts(a.get("lastSeen")) < STALE_SECONDS]
    running += [n for n in gem_live(hub) if n not in running]  # Gemini 接手中、終端還開著的也要收工
    for n in running:
        hub.send(OWNER, n, "info", "🌙 收工：屋主要離開了", CLOSING_BODY, wake=False)
    hub.team["closing"] = {"at": now_iso(), "agents": running}
    if auto_close:
        hub.team["closing"].update(autoClose=True, closed=[], dozing=[
            n for n, a in hub.team["agents"].items() if n not in running and proc.status(a.get("proc"))["kind"] in ("ok", "lost")])
    hub.touch("team")
    hub.log(f"屋主請大家收工：{'、'.join(running) or '（沒有人醒著）'}")
    return running


STOPPED = ("idle", "asleep", "limited", "resting")  # 回合已結束（idle＝Stop hook 在背景等信，不在跑模型）


def closing_due(hub, rows=None) -> list:
    """自動關視窗：哪些成員已經可以關。要同時符合：回了「已收工」（或本來就停著）、回合已結束、視窗是小屋開的、底下無背景子程序。"""
    c = hub.team.get("closing") or {}
    if not c.get("autoClose"):
        return []
    since = ts(c["at"])
    said = {m["from"] for m in hub.msgs["messages"] if m["to"] == OWNER and "收工" in m["subject"] and ts(m["at"]) >= since}
    due = []
    for n in c.get("agents", []) + c.get("dozing", []):
        a = hub.agent(n)
        if not a or a.get("operator") or n in c.get("closed", []) or a.get("state") not in STOPPED:
            continue
        if n in c.get("agents", []) and n not in said and a.get("state") != "resting":
            continue
        if proc.status(a.get("proc"))["kind"] in ("ok", "lost") and not proc.busy_children(a.get("proc"), rows=rows):
            due.append(n)
    return due


def closing_gemini_due(hub, rows=None) -> list:
    """屋主：Gemini 接手中的成員收工後也要自動關終端。條件：回了「已收工」、agy 終端還開著、底下沒有背景程序。
    只關 agy 終端（kill_term），接手狀態保留，不叫醒 Claude。"""
    c = hub.team.get("closing") or {}
    if not c.get("autoClose"):
        return []
    since = ts(c["at"])
    said = {m["from"] for m in hub.msgs["messages"] if m["to"] == OWNER and "收工" in m["subject"] and ts(m["at"]) >= since}
    out = []
    for n in c.get("agents", []):
        a = hub.agent(n)
        op = (a or {}).get("operator")
        if not op or n in c.get("closedGemini", []) or n not in said:
            continue
        terms = [t for t in op.get("terms") or [] if proc.term_alive(t)]
        if terms and not any(proc.busy_children(t, rows=rows, key="agy", exe="agy.exe") for t in terms):
            out.append(n)
    return out


def close_gemini_terms(name) -> list:
    with transaction() as h:
        c = h.team["closing"]
        if name in c.setdefault("closedGemini", []):
            return []
        c["closedGemini"].append(name)
        h.touch("team")
        terms = [t for t in (h.agent(name).get("operator") or {}).get("terms") or []]
    killed = []
    for t in terms:
        killed += proc.kill_term(t)
    with transaction() as h:
        h.log(f"收工後自動關掉 {h.who(name)} 的 Gemini 終端" + (f"（結束 {'、'.join(killed)}）" if killed else ""))
    return killed


def refresh_due(hub) -> list:
    """申請換新對話（hub.py refresh）而且回合已結束的成員。視窗不是小屋開的就關不掉，跳過。"""
    out = []
    for n, a in hub.team["agents"].items():
        r = a.get("refresh")
        if r and a.get("state") in ("idle", "asleep") and r.get("sid") == a.get("sid") and proc.status(a.get("proc"))["kind"] in ("ok", "lost"):
            out.append(n)
    return out


def refresh_agent(name):
    """關掉舊視窗，開一個新對話（不 --resume）。新對話會從簡報與交接文件接續。"""
    with transaction() as h:
        if name not in refresh_due(h):
            return
        a = h.agent(name)
        r, remote = a.pop("refresh"), (a.get("proc") or {}).get("remote", True) is not False
        h.touch("team")
        role, old = a["role"], dict(a.get("proc") or {})
    proc.kill(old)
    for _ in range(20):  # 等舊程序真的結束
        if not proc.status(old).get("claude"):
            break
        time.sleep(0.25)
    with transaction() as h:
        h.agent(name).pop("proc", None)
        h.heartbeat(name, state="resting", force=True)
        h.log(f"{h.who(name)} 換新對話（{r.get('reason') or '省 token'}）")
    wake_agent(role, name, remote=remote, force=True)


def watch_closing():
    """每 5 秒檢查：收工完的成員關掉視窗；申請換新對話的成員關掉並開新對話（伺服器重啟後照樣接續）。
    每 2 分鐘再清一次舊版 cmd /K 留下的空殼視窗。"""
    last_sweep = 0.0
    while True:
        time.sleep(5)
        if time.time() - last_sweep > 120:
            last_sweep = time.time()
            try:
                if gone := proc.close_stray_shells():
                    with transaction() as h:
                        h.log(f"關掉 {len(gone)} 個只剩提示字元的成員終端機視窗（舊版叫醒留下的）")
            except Exception as e:  # noqa: BLE001
                print(f"[視窗] 清理空殼視窗失敗：{e}")
        try:
            hub_now = Hub()
            for n in refresh_due(hub_now):
                refresh_agent(n)
            c = hub_now.team.get("closing") or {}
            rows = None
            if c.get("autoClose"):
                cands = [n for n in c.get("agents", []) + c.get("dozing", [])
                         if n not in c.get("closed", []) and (hub_now.agent(n) or {}).get("state") in STOPPED
                         and not (hub_now.agent(n) or {}).get("operator")]
                if any(proc.status((hub_now.agent(n) or {}).get("proc"))["kind"] in ("ok", "lost")
                       and proc.alive(((hub_now.agent(n) or {}).get("proc") or {}).get("claude"),
                                      ((hub_now.agent(n) or {}).get("proc") or {}).get("claudeT"), "claude.exe")
                       for n in cands):
                    rows = proc._process_rows()
            for n in closing_due(hub_now, rows=rows):
                with transaction() as h:  # 再確認一次（這 5 秒內可能又開始工作）
                    if n not in closing_due(h, rows=rows):
                        continue
                    h.team["closing"].setdefault("closed", []).append(n)
                    h.touch("team")
                kill_agent(n)
            if c.get("autoClose"):
                for n in closing_gemini_due(hub_now):
                    close_gemini_terms(n)
        except Exception as e:  # noqa: BLE001 檢查失敗不能讓伺服器掛掉，下一輪再試
            print(f"[收工] 自動關視窗失敗：{e}")


def watch_autopilot():
    """每 30 秒：用量高時自動交給 Gemini、重置後叫醒、把新信推給接手中的 Gemini（app/autopilot.py）。
    呼叫 Antigravity 可能要幾十秒，所以跟收工檢查分開跑。"""
    while True:
        time.sleep(30)
        try:
            import autopilot
            autopilot.tick(lambda n: reopen_agent(n, why="reset"), back=return_to_claude)
        except Exception as e:  # noqa: BLE001
            print(f"[用量自動] 失敗：{e}")


def gemini_public(raw: bytes) -> dict | None:
    """data/gemini.json 給面板的部分（不含 probeSession、原始回應）。沒有 agy 或沒查過回 None。"""
    try:
        s = json.loads(raw.decode("utf-8-sig")) if raw.strip() else {}
    except ValueError:
        return None
    if not s.get("at"):
        return None
    import autopilot
    cfg = autopilot.settings()
    return {"at": s.get("at"), "okAt": s.get("okAt"), "ok": s.get("ok"), "error": s.get("error") or "",
            "gemini": s.get("gemini"), "convs": {n: {k: c.get(k) for k in ("status", "at", "error")} for n, c in (s.get("convs") or {}).items()},
            "cliRunning": len(((s.get("cli") or {}).get("running")) or []),
            "stopAt": cfg.get("geminiStopAt"), "weekStopAt": cfg.get("geminiWeekStopAt")}


def lan_urls() -> list[dict]:
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:  # 取得預設路由的 IP
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    out = []
    for ip in sorted(ips):
        a = ipaddress.ip_address(ip)
        if a.is_loopback or a.is_link_local:
            continue
        kind = "Tailscale（加密，外出也能用）" if a in ipaddress.ip_network("100.64.0.0/10") else "區域網路（同一個 Wi-Fi）"
        out.append({"url": f"http://{ip}:{PORT}", "kind": kind})
    return out


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def load_devices() -> dict:
    return read_json(F_DEVICES, {"devices": []}) or {"devices": []}


def state() -> dict:
    with file_lock():
        raw_tasks, raw_team, raw_msgs = read_bytes(F_TASKS), read_bytes(F_TEAM), read_bytes(F_MSGS)
        raw_usage = read_bytes(usage.F_USAGE)
        import gemini_watch
        raw_gem = read_bytes(gemini_watch.F_STATE)
        hub = Hub()
    live = gem_live(hub)
    return {
        "tasks": {"etag": etag(raw_tasks), "data": hub.tasks_db},
        "roles": hub.roles_db,
        "team": hub.team,
        "messages": recent_messages(hub),
        "sig": etag(raw_tasks + raw_team + raw_msgs + raw_usage + raw_gem + ",".join(live).encode()) + build_id(),
        "usage": {"levels": usage.lines(), "weekLevels": usage.lines("seven_day"), **usage.current()},
        "caps": {"wake": os.name == "nt", "launch": LAUNCH},  # 這個系統能做的事（見 docs/PORTING_MAC.md）
        "build": build_id(),
        "procs": procs(hub),
        "models": {n: hub.model_info(n) for n in hub.team["agents"]},  # 每位成員目前生效的模型與來源
        "gemLive": live,  #：Gemini 用 agy 終端接手、終端還活著的成員（沒有 hooks，lastSeen 不會更新）
        "gemini": bool(gemini_cli()),  # 選用：這台電腦有 Antigravity 才顯示「交給 Gemini」
        "geminiUsage": gemini_public(raw_gem),  #：agy CLI 查到的 Gemini 用量與接手中的對話狀態
        "dupes": proc.dupes(hub.team["agents"]),  # 同名重複的 Claude 對話
        "msgKeepDays": MSG_KEEP_DAYS, "msgTotal": len(hub.msgs["messages"]), "msgPruned": hub.msgs.get("prunedTotal", 0),
    }


def recent_messages(hub, n=400) -> list:
    """最近 n 封，再補上更早但屋主還沒處理的信，以及留存（📌）的信和它的整串往來（不然會從面板消失）。"""
    ms = hub.msgs["messages"]
    old = ms[:-n]
    keep = set()
    if any(m.get("keptAt") for m in old):
        by_id = {m["id"]: m for m in ms}
        def root(m):
            seen = set()
            while m.get("replyTo") in by_id and m["id"] not in seen:
                seen.add(m["id"]); m = by_id[m["replyTo"]]
            return m["id"]
        roots = {root(m) for m in ms if m.get("keptAt")}
        keep = {m["id"] for m in old if root(m) in roots}
    return [m for m in old if m["id"] in keep or hub.owner_pending(m)] + ms[-n:]


# ---------------------------------------------------------------- 熱更新
# 面板：index.html 或角色設定改了，build 就會變，面板會自己重新整理（正在打字時改成提示）。
# 伺服器：Python 程式改了，先確認能編譯，再以結束碼 RESTART_CODE 結束，由 launcher.py 重新啟動。
RESTART_CODE = 3
RESTART = threading.Event()
WATCH_PY = [APP / "server.py", APP / "hubcore.py", APP / "notify.py", APP / "proc.py", APP / "usage.py", APP / "taskedit.py", APP / "autopilot.py", APP / "gemini_watch.py", APP / "permwatch.py"]


def build_id() -> str:
    from hubcore import F_ROLES
    m = 0.0
    for f in (INDEX, F_ROLES):
        try:
            m = max(m, f.stat().st_mtime)
        except OSError:
            pass
    return f"{m:.0f}"


def _py_mtimes() -> dict:
    out = {}
    for f in WATCH_PY:
        try:
            out[f] = f.stat().st_mtime
        except OSError:
            out[f] = 0
    return out


def watch_code(server):
    seen, warned = _py_mtimes(), None
    while True:
        time.sleep(2)
        now = _py_mtimes()
        if now == seen:
            continue
        time.sleep(1)  # 等編輯器寫完
        now = _py_mtimes()
        try:
            for f in WATCH_PY:
                compile(f.read_text(encoding="utf-8"), str(f), "exec")  # 只檢查語法，不寫快取檔
        except (SyntaxError, ValueError, OSError) as e:
            if warned != now:
                print(f"\n⚠ 程式有更新，但有錯誤，先不重新啟動（小屋照常運作）：\n{e}")
                warned = now
            continue
        if os.environ.get("TASKHUB_LAUNCHER") != "1":
            if warned != now:
                print("\n程式有更新。這個視窗不是從 TaskHub.bat 開的，請手動重新啟動才會生效。")
                warned = now
            seen = now
            continue
        print("\n🔄 偵測到小屋程式更新，重新啟動中…", flush=True)
        RESTART.set()        # 主執行緒看到這個旗標，會以 RESTART_CODE 結束
        server.shutdown()    # 讓 serve_forever() 返回
        return


PAIR_PAGE = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>TaskHub 配對</title><style>
:root{--bg:#f4ead9;--panel:#fffaf0;--text:#3b2a1e;--muted:#8a7259;--accent:#c0612f;--line:#e2d0b2}
@media (prefers-color-scheme: dark){:root{--bg:#1d1712;--panel:#29211a;--text:#f1e6d6;--muted:#b9a58e;--accent:#f0955e;--line:#463829}}
body{margin:0;background:var(--bg);color:var(--text);font:16px/1.6 system-ui,"Microsoft JhengHei",sans-serif;display:flex;min-height:100vh;align-items:center;justify-content:center;padding:16px;box-sizing:border-box}
.card{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:24px;max-width:360px;width:100%}
h1{font-size:20px;margin:0 0 8px}p{color:var(--muted);font-size:14px}
input{width:100%;box-sizing:border-box;font-size:18px;padding:10px;border-radius:10px;border:1px solid var(--line);background:var(--bg);color:var(--text);margin:6px 0 12px}
#code{font-size:28px;letter-spacing:8px;text-align:center}
button{width:100%;padding:12px;font-size:16px;border:0;border-radius:10px;background:var(--accent);color:#fff}
.err{color:#d64545;min-height:1.4em;font-size:14px}</style></head><body><form class="card" id="f">
<h1>🏠 TaskHub 小屋</h1><p>這台裝置還沒配對。請在電腦的小屋面板按「📱 手機」→「產生配對碼」，再輸入下面。</p>
<label>配對碼<input id="code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" pattern="[0-9]{6}" required></label>
<label>裝置名稱<input id="name" maxlength="40" placeholder="例如：我的 iPhone" required></label>
<div class="err" id="err"></div><button>配對</button>
<p>以前配對過還看到這頁？配對是記在「這個網址＋這個瀏覽器」：請用同一個網址、同一個瀏覽器的一般分頁開啟（不要用無痕分頁，也不要從其他 App 內建的瀏覽器開），可以加書籤或釘選分頁。重新配對後，可到電腦面板的裝置清單按「只保留這台」清掉舊紀錄。</p></form>
<script>
document.getElementById("name").value = /iPhone|iPad/.test(navigator.userAgent) ? "iPhone" : /Android/.test(navigator.userAgent) ? "Android 手機" : "行動裝置";
document.getElementById("f").onsubmit = async (e) => {
  e.preventDefault();
  const r = await fetch("/api/pair", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({code: document.getElementById("code").value, name: document.getElementById("name").value})});
  const j = await r.json().catch(() => ({}));
  if (r.ok) location.replace("/"); else document.getElementById("err").textContent = j.error || "配對失敗";
};
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "TaskHub"
    sys_version = ""

    # ---------------------------------------------------------------- 回應
    def _send(self, code, body, ctype="application/json; charset=utf-8", headers=None):
        if not isinstance(body, (bytes, str)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if "Cache-Control" not in (headers or {}):
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code, msg):
        self._send(code, {"error": msg})

    # ---------------------------------------------------------------- 身分
    def _ip(self) -> str:
        return self.client_address[0]

    def _is_local(self) -> bool:
        try:
            loop = ipaddress.ip_address(self._ip()).is_loopback
        except ValueError:
            return False
        return loop and self.headers.get("Host", "") in LOCAL_HOSTS

    def _device(self):
        self._tok, self._why = None, "沒有帶 cookie"
        raw = self.headers.get("Cookie")
        if not raw or not MOBILE:
            return None
        try:
            tok = SimpleCookie(raw).get(COOKIE)
        except Exception:  # noqa: BLE001
            return None
        if not tok or not tok.value:
            return None
        h = sha(tok.value)
        db = load_devices()
        self._why = "cookie 不認得"
        for d in db["devices"]:
            if d.get("revoked") and hmac.compare_digest(d["hash"], h):
                self._why = f"cookie 屬於已撤銷的裝置 {d['id']}"
        for d in db["devices"]:
            if not d.get("revoked") and hmac.compare_digest(d["hash"], h):
                self._tok, self._why = tok.value, ""
                if time.time() - d.get("_seen", 0) > 300:  # 最多 5 分鐘記一次最後使用時間
                    with SEC_LOCK, file_lock():
                        cur = load_devices()
                        for x in cur["devices"]:
                            if x["id"] == d["id"]:
                                x.update(lastSeen=now_iso(), lastIp=self._ip(), _seen=time.time())
                        write_json(F_DEVICES, cur)
                return d
        return None

    @staticmethod
    def _cookie(token: str) -> str:
        return f"{COOKIE}={token}; Path=/; Max-Age={COOKIE_AGE}; HttpOnly; SameSite=Lax"

    def _authorized(self) -> bool:
        return self._is_local() or self._device() is not None

    def _locked_out(self) -> bool:
        rec = FAILS.get(self._ip())
        return bool(rec and rec[1] > time.time())

    def _fail(self):
        rec = FAILS.setdefault(self._ip(), [0, 0])
        rec[0] += 1
        if rec[0] >= 8:
            rec[0], rec[1] = 0, time.time() + 900

    def _json_body(self):
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host", ""):
            raise PermissionError("來源不符，拒絕請求")
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            raise ValueError("需要 application/json")
        length = int(self.headers.get("Content-Length", "0"))
        if length > 5_000_000:
            raise ValueError("內容太大")
        return json.loads(self.rfile.read(length).decode("utf-8") or "{}")

    def _guard(self, fn):
        try:
            fn()
        except PermissionError as e:
            self._error(403, str(e))
        except HubError as e:
            self._error(400, str(e))
        except (ValueError, KeyError) as e:
            self._error(400, f"格式錯誤：{e}")
        except Exception as e:  # noqa: BLE001
            self._error(500, f"{type(e).__name__}: {e}")

    def _state(self):
        st = state()
        st["client"] = {"local": self._is_local(), "mobile": MOBILE}
        return st

    # ---------------------------------------------------------------- GET
    def do_GET(self):
        path = self.path.split("?")[0]
        if not self._authorized():
            if path in ("/", "/index.html", "/pair") and MOBILE:
                PAIR_SEEN[self._ip()] = {"why": getattr(self, "_why", ""), "fetchSite": self.headers.get("Sec-Fetch-Site", ""),
                                         "host": self.headers.get("Host", ""), "ua": (self.headers.get("User-Agent") or "")[:160], "at": now_iso()}
                return self._send(200, PAIR_PAGE, "text/html; charset=utf-8")
            return self._error(401, "需要配對")
        if path in ("/", "/index.html"):
            tok = getattr(self, "_tok", None)
            extra = {"Set-Cookie": self._cookie(tok)} if tok else None
            return self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8", headers=extra)
        if path == "/api/state":
            return self._guard(lambda: self._send(200, self._state()))
        if path == "/api/mobile":
            if not self._is_local():
                return self._error(403, "只能在電腦上查看")
            devs = [{k: v for k, v in d.items() if k not in ("hash", "_seen")} for d in load_devices()["devices"] if not d.get("revoked")]
            left = int(PAIR["expires"] - time.time()) if PAIR["code"] else 0
            return self._send(200, {"enabled": MOBILE, "urls": lan_urls() if MOBILE else [], "devices": devs,
                                    "pair": {"code": PAIR["code"], "expiresIn": left} if left > 0 else None})
        if path == "/api/messages/search":  # 信件搜尋：含已結案、不在面板 400 封內的舊信
            q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}

            def run():
                r = Hub().search_messages(q.get("q", ""), limit=min(int(q.get("limit", 60)), 200))
                self._send(200, r)
            return self._guard(run)
        m = re.fullmatch(r"/api/messages/(\d+)/thread", path)
        if m:  # 整串往來（大視窗打開不在 /api/state 裡的舊信時用）
            return self._guard(lambda: self._send(200, {"messages": Hub().thread(int(m.group(1)))}))
        m = re.fullmatch(r"/api/attachments/([\w.-]+)", path)
        if m:
            def run():
                p = image_file(m.group(1))
                self._send(200, p.read_bytes(), IMAGE_TYPES[p.suffix[1:]],
                           headers={"Content-Security-Policy": "default-src 'none'; sandbox", "Cache-Control": "private, max-age=604800, immutable"})
            return self._guard(run)
        if path == "/api/notify":
            if not self._is_local():
                return self._error(403, "只能在電腦上查看")
            return self._send(200, nt.public(nt.load()))
        m = re.fullmatch(r"/api/handoff/([\w-]+)", path)
        if m:
            def run():
                text, meta = Hub().read_handoff(m.group(1))
                self._send(200, {"text": text, "meta": meta})
            return self._guard(run)
        m = re.fullmatch(r"/api/taskcard/([\w-]+)", path)
        if m:
            agent = parse_qs(urlparse(self.path).query).get("agent", [None])[0]
            return self._guard(lambda: self._send(200, {"text": Hub().task_card(m.group(1), agent)}))
        self._error(404, "not found")

    # ---------------------------------------------------------------- PUT
    def do_PUT(self):
        if not self._authorized():
            return self._error(401, "需要配對")
        if self.path.split("?")[0] != "/api/tasks":
            return self._error(404, "not found")

        def run():
            data = self._json_body()
            if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
                raise ValueError("缺少 tasks 陣列")
            with transaction() as hub:
                if self.headers.get("If-Match") != etag(read_bytes(F_TASKS)):
                    hub.dirty.clear()
                    return self._send(409, {"error": "conflict"})
                hub.apply_owner_edit(data)
            self._send(200, self._state())
        self._guard(run)

    # ---------------------------------------------------------------- POST
    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/pair":
            return self._guard(self._pair)
        if not self._authorized():
            return self._error(401, "需要配對")
        local_only = path in ("/api/pair/new", "/api/messages/prune", "/api/notify", "/api/agents/focus", "/api/agents/dedupe") or path.startswith("/api/devices/")
        if local_only and not self._is_local():
            return self._error(403, "這個操作只能在電腦上進行")
        if path == "/api/attachments":  # 上傳一張附圖（原始位元組），回傳檔名，寄信時放進 images
            return self._guard(self._upload)

        def run():
            body = self._json_body()
            if path == "/api/pair/new":
                PAIR.update(code=f"{secrets.randbelow(10**6):06d}", expires=time.time() + 300, fails=0)
                return self._send(200, {"code": PAIR["code"], "expiresIn": 300})
            if (m := re.fullmatch(r"/api/devices/(\w+)/revoke", path)):
                with SEC_LOCK, file_lock():
                    db = load_devices()
                    hit = [d for d in db["devices"] if d["id"] == m.group(1)]
                    if not hit:
                        raise HubError("找不到裝置")
                    hit[0].update(revoked=True, revokedAt=now_iso())
                    write_json(F_DEVICES, db)
                with transaction() as hub:
                    hub.log(f"撤銷手機裝置：{hit[0]['name']}")
                return self._send(200, {"ok": True})
            if (m := re.fullmatch(r"/api/devices/(\w+)/keep-only", path)):  # 清掉重複紀錄
                with SEC_LOCK, file_lock():
                    db = load_devices()
                    if not any(d["id"] == m.group(1) and not d.get("revoked") for d in db["devices"]):
                        raise HubError("找不到裝置")
                    others = [d for d in db["devices"] if d["id"] != m.group(1) and not d.get("revoked")]
                    if not body.get("dryRun"):
                        for d in others:
                            d.update(revoked=True, revokedAt=now_iso())
                        write_json(F_DEVICES, db)
                names = [f"{d['name']}（{d['id']}）" for d in others]
                if not body.get("dryRun") and others:
                    with transaction() as hub:
                        hub.log(f"清掉重複的手機裝置：{'、'.join(names)}")
                return self._send(200, {"ok": True, "revoked": names, "dryRun": bool(body.get("dryRun"))})
            if path == "/api/closing":
                with transaction() as hub:
                    start_closing(hub, auto_close=bool(body.get("autoClose")))
                return self._send(200, self._state())
            if path == "/api/agents/wake":
                name = wake_agent(str(body.get("role", "")), str(body.get("name", "")), remote=body.get("remote", True) is not False,
                                  force=bool(body.get("force")), claude=bool(body.get("claude")))
                st = self._state()
                st["woke"] = name
                st["via"] = Hub().operator_of(name) or "Claude"
                return self._send(200, st)
            if path == "/api/agents/model":  # 改成員的 Claude／Gemini 模型（下次開新對話生效）
                with transaction() as hub:
                    res = hub.set_model(str(body.get("name", "")), OWNER, claude=body.get("claude"), gemini=body.get("gemini"),
                                        reason="屋主在面板改")
                st = self._state()
                st["done"] = res
                return self._send(200, st)
            if path == "/api/agents/focus":  # 跳到成員的終端機視窗（只能在電腦上）
                return self._send(200, {"result": focus_agent(str(body.get("name", "")))})
            if path in ("/api/agents/reopen", "/api/agents/kill"):  # 孤兒 session：開回來／關掉（只接受已知成員）
                name = str(body.get("name", ""))
                res = reopen_agent(name) if path.endswith("reopen") else kill_agent(name)
                st = self._state()
                st["done"] = res
                return self._send(200, st)
            if path == "/api/agents/dedupe":  # 關掉同名重複（非登記）的對話，只能在電腦上
                try:
                    msg = proc.kill_dupe(str(body.get("name", "")), int(body.get("pid", 0)), Hub().team["agents"])
                except ValueError as e:
                    raise HubError(str(e))
                with transaction() as h:
                    h.log(msg)
                st = self._state()
                st["done"] = [msg]
                return self._send(200, st)
            if path == "/api/agents/safety":  # 安全收工檢查（只讀）
                return self._send(200, Hub().safety(str(body.get("name", ""))))
            if path == "/api/agents/safeclose":  # 確認安全後關掉終端（伺服器端重新檢查）
                res = safe_close_agent(str(body.get("name", "")), force=bool(body.get("force")))
                st = self._state()
                st["done"] = res["killed"]
                return self._send(200, st)
            if path == "/api/agents/return":  # 請接手的 Gemini 收工，交還後小屋自動關 agy 終端、叫醒 Claude
                name = str(body.get("name", ""))
                with transaction() as hub:
                    m = hub.request_return(name, OWNER, resume=bool(body.get("resume")))
                    conv = ((hub.agent(name) or {}).get("operator") or {}).get("conv") or ""
                import autopilot
                pushed, push_error = False, ""
                live = autopilot.live_terms((Hub().agent(name) or {}).get("operator"))
                #：絕不為了送收工信開新的 agy 分頁。只有沒有開著的終端、又有 agentapi 對話時才直接送；
                # 其他情況信在信箱裡，他在 wait 就會收到，沒在 wait 由 gemini_return 收回。
                if conv and not (live and gemini_backend() == "agy") and gemini_cli():  # 在鎖外面呼叫
                    try:
                        gemini_send(conv, autopilot.push_text(name, [m]), f"TaskHub {name}")
                        pushed = True
                    except HubError as e:
                        push_error = str(e)
                if not push_error:
                    with transaction() as hub:
                        op = (hub.agent(name) or {}).get("operator")
                        if op:
                            op["pushed"] = (list(op.get("pushed") or []) + [m["id"]])[-200:]
                            hub.touch("team")
                st = self._state()
                st.update(msg=m["id"], pushed=pushed, push_error=push_error,
                          waiting=bool(live) and autopilot.gemini_waiting(name))
                return self._send(200, st)
            if path == "/api/agents/gemini-restart":  #：面板直接開啟／重開 Gemini（agy）終端
                name = str(body.get("name", ""))
                import autopilot
                res = autopilot.restart_gemini(name, OWNER)
                st = self._state()
                st["restart"] = res
                return self._send(200, st)
            if path in ("/api/agents/takeover", "/api/agents/handback"):  # 交給 Gemini 接手／收回（hub.py takeover／handback）
                name = str(body.get("name", ""))
                with transaction() as hub:
                    if path.endswith("takeover"):
                        hub.takeover(name, str(body.get("operator") or "Gemini"), OWNER, force=bool(body.get("force")))
                        prompt = hub.takeover_prompt(name)
                        ag = hub.agent(name) or {}
                        op = ag.get("operator") or {}
                        auto_close = bool(op.get("auto") or op.get("autoClose") or ag.get("usagePause"))
                    else:
                        hub.handback(name, OWNER)
                        prompt, auto_close = "", False
                opened, open_error = False, ""
                if prompt and body.get("open") and gemini_cli():  # 在鎖外面呼叫：agentapi 可能要幾秒
                    try:
                        conv = gemini_conv_id(gemini_start(prompt, gemini_model_for(name), f"TaskHub {name}"))
                        opened = True
                        if conv:  # 之後新信用 send-message 推進同一段對話（autopilot.push_gemini_mail）
                            with transaction() as hub:
                                op = (hub.agent(name) or {}).get("operator")
                                if op:
                                    op["conv"] = conv
                                    hub.touch("team")
                    except HubError as e:
                        open_error = str(e)
                close_res = {}
                if auto_close:
                    import autopilot
                    close_res = autopilot.close_gemini_terminal(name)
                st = self._state()
                st["prompt"] = prompt
                st["opened"] = opened
                st["open_error"] = open_error
                if close_res:
                    st["closed"] = close_res.get("status") == "closed"
                    st["bg"] = close_res.get("bg") or []
                return self._send(200, st)
            if path == "/api/notify":  # 推播設定（只能在電腦上）
                if body.get("test"):
                    nt.desktop_test() if body["test"] == "desktop" else nt.test()
                    return self._send(200, nt.public(nt.load()))
                return self._send(200, nt.public(nt.update(body)))
            if path == "/api/messages/prune":  # 刪除過時信件（只能在電腦上；dryRun 只回報數量）
                days, dry = float(body.get("days", MSG_KEEP_DAYS)), bool(body.get("dryRun"))
                with transaction() as hub:
                    ids = hub.prune_messages(max(0.0, days), dry_run=dry)
                    if ids and not dry:
                        hub.log(f"屋主刪除了 {len(ids)} 封過時信件（整串已結案、超過 {days:g} 天）")
                st = self._state()
                st["pruned"] = ids
                return self._send(200, st)
            with transaction() as hub:
                if path == "/api/assign":
                    hub.assign(body["task"], body["agent"], OWNER, note=body.get("note", ""), force=bool(body.get("force")))
                elif path == "/api/messages":
                    imgs = body.get("images") or []
                    if not isinstance(imgs, list):
                        raise ValueError("images 必須是陣列")
                    if body.get("replyTo"):
                        hub.reply(OWNER, body["replyTo"], body.get("body", ""), mtype=body.get("type", "info"), images=imgs)
                    else:
                        hub.send(OWNER, body["to"], body.get("type", "info"), body.get("subject", ""), body.get("body", ""),
                                 task=body.get("task") or None, images=imgs)
                elif path == "/api/messages/read":
                    ids = set(body.get("ids", []))
                    hub.mark_read(OWNER, [m for m in hub.msgs["messages"] if m["id"] in ids])
                elif path == "/api/messages/handled":  # 屋主標記已處理／改回待處理 {ids, done}
                    ids = body.get("ids")
                    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
                        raise ValueError("ids 必須是整數陣列")
                    hub.set_handled(set(ids), done=body.get("done", True) is not False)
                elif path == "/api/messages/kept":  # 📌 留存／取消留存 {ids, keep}
                    ids = body.get("ids")
                    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
                        raise ValueError("ids 必須是整數陣列")
                    hub.set_kept(set(ids), keep=body.get("keep", True) is not False)
                elif re.fullmatch(r"/api/messages/\d+/resolve", path):
                    hub.resolve(int(path.split("/")[3]), OWNER)
                elif (m := re.fullmatch(r"/api/edits/(\d+)/(apply|reject|undo)", path)):  # 任務內容修改：屋主同意／退回／還原
                    if m[2] == "undo":
                        taskedit.undo(hub, OWNER, m[1])
                    else:
                        taskedit.decide(hub, m[1], m[2] == "apply", str(body.get("note") or ""))
                elif (m := re.fullmatch(r"/api/tasks/([\w-]+)/confirm", path)):
                    hub.confirm(m.group(1), OWNER)
                else:
                    hub.dirty.clear()
                    return self._error(404, "not found")
            self._send(200, self._state())
        self._guard(run)

    def _upload(self):
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host", ""):
            raise PermissionError("來源不符，拒絕請求")
        if not (self.headers.get("Content-Type") or "").startswith("image/"):
            raise ValueError("需要圖片")
        length = int(self.headers.get("Content-Length", "0"))
        if length > MAX_IMAGE_BYTES:
            raise HubError(f"圖片太大（上限 {MAX_IMAGE_BYTES // 1_000_000} MB）")
        name = save_image(self.rfile.read(length))
        self._send(200, {"name": name})

    def _pair(self):
        if not MOBILE:
            return self._error(403, "手機連線模式沒有開啟")
        if self._locked_out():
            return self._error(429, "嘗試太多次，請 15 分鐘後再試")
        body = self._json_body()
        code, name = str(body.get("code", "")), str(body.get("name", "")).strip()[:40] or "行動裝置"
        with SEC_LOCK:
            valid = PAIR["code"] and time.time() < PAIR["expires"] and hmac.compare_digest(code, PAIR["code"])
            if not valid:
                self._fail()
                if PAIR["code"]:
                    PAIR["fails"] += 1
                    if PAIR["fails"] >= 5:
                        PAIR.update(code=None, expires=0)
                return self._error(403, "配對碼錯誤或已過期，請在電腦上重新產生")
            PAIR.update(code=None, expires=0)  # 配對碼只能用一次
            FAILS.pop(self._ip(), None)
            token = secrets.token_urlsafe(32)
            with file_lock():
                db = load_devices()
                db["devices"].append({"id": secrets.token_hex(4), "name": name, "hash": sha(token), "createdAt": now_iso(),
                                      "lastSeen": now_iso(), "lastIp": self._ip(), "revoked": False,
                                      "pairedVia": PAIR_SEEN.pop(self._ip(), None)})
                write_json(F_DEVICES, db)
        with transaction() as hub:
            hub.log(f"新的手機裝置配對：{name}（{self._ip()}）")
        self._send(200, {"ok": True}, headers={"Set-Cookie": self._cookie(token)})

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    if not F_TASKS.exists():
        raise SystemExit(f"找不到 {F_TASKS}")
    host = "0.0.0.0" if MOBILE else "127.0.0.1"
    try:
        server = ThreadingHTTPServer((host, PORT), Handler)
    except OSError:
        raise SystemExit(f"連接埠 {PORT} 已被使用：小屋可能已經開著了。")
    print(f"TaskHub 已啟動：http://127.0.0.1:{PORT}")
    if MOBILE:
        print("手機連線模式：開啟（只有配對過的裝置能進入）")
        for u in lan_urls():
            print(f"  手機開啟 {u['url']}   {u['kind']}")
        print("在電腦面板按「📱 手機」→「產生配對碼」。Windows 防火牆詢問時，只勾選「私人網路」。")
    print("（關閉這個視窗即結束小屋）")
    threading.Thread(target=watch_code, args=(server,), daemon=True).start()
    threading.Thread(target=watch_closing, daemon=True).start()
    threading.Thread(target=watch_autopilot, daemon=True).start()
    NOTIFY_STOP = threading.Event()
    threading.Thread(target=nt.loop, args=(NOTIFY_STOP,), daemon=True).start()
    if nt.load().get("enabled"):
        print("手機推播：開啟（寄給屋主的信會推播到 ntfy）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.server_close()
    if RESTART.is_set():
        sys.exit(RESTART_CODE)
