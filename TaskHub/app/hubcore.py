"""TaskHub 共用邏輯：檔案鎖、資料讀寫、任務流程、訊息。server.py 與 hub.py 共用，只用標準函式庫。"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import tempfile
import time
from pathlib import Path

APP = Path(__file__).resolve().parent      # 程式
HOME = APP.parent                           # TaskHub/
DATA = HOME / "data"                        # 會變動的資料
CONFIG = HOME / "config"                    # 角色與規則
DATA.mkdir(exist_ok=True)
F_TASKS = DATA / "tasks.json"
F_TEAM = DATA / "team.json"
F_MSGS = DATA / "messages.json"
F_ROLES = CONFIG / "roles.json"
LOCK = DATA / ".lock"

OWNER = "owner"
SYSTEM = "taskhub"
# 外部協作者：不是小屋成員，只能寄 info 信（例如成員用 hub.py gemini 呼叫的 Gemini 回報結果）
EXTERNAL = {"gemini": "Gemini（外部協作）"}
TYPES = {"info": "資訊", "question": "提問", "request": "請求", "handoff": "交接", "blocker": "受阻"}
NEEDS_REPLY = {"question", "request", "handoff", "blocker"}
STATUS = {"todo": "未開始", "in_progress": "進行中", "review": "待驗收", "done": "已完成", "blocked": "受阻", "paused": "暫停"}
VIEW = {"ready": "可分派", "waiting": "等待依賴", **{k: v for k, v in STATUS.items() if k != "todo"}}


def git_state(folder) -> dict:
    """負責資料夾（多個用「、」分開）的最後 commit，和未提交修改（含新檔）的摘要；沒有 git 或資料夾就回空的。"""
    import subprocess
    root = HOME.parent
    dirs = [d for d in (x.strip() for x in re.split("[、,，]", folder or "")) if d and (root / d).exists()]
    if not dirs:
        return {}
    kw = dict(cwd=str(root), capture_output=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def git(*a):
        r = subprocess.run(["git", "-c", "core.quotepath=false", *a, "--", *dirs], **kw)
        return r.stdout.decode("utf-8", "replace").strip() if r.returncode == 0 else None

    out = {}
    try:
        commit = git("log", "-1", "--format=%H")
        if commit is not None:
            out["commit"] = commit[:12]
        diff, new = git("diff", "HEAD", "--numstat"), git("ls-files", "--others", "--exclude-standard")
        if diff is not None and new is not None:
            for f in new.splitlines()[:500]:
                with contextlib.suppress(OSError):
                    diff += f"\n{f} {(root / f).stat().st_size}"
            out["dirty"] = hashlib.sha1(diff.encode("utf-8")).hexdigest()[:10] if diff.strip() else ""
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return out


def pause_label(t) -> str:
    """：暫停中的任務 →「⏸ 暫停（原因；恢復條件：…）」，不是暫停回空字串。"""
    if t.get("status") != "paused":
        return ""
    p = t.get("pause") or {}
    why = "；".join(x for x in (p.get("reason") or "", f"恢復條件：{p['until']}" if p.get("until") else "") if x)
    return "⏸ 暫停" + (f"（{why}）" if why else "")
AGENT_STATES = {"working": "工作中", "idle": "待命中", "asleep": "休息中（視窗開著）", "limited": "⛔ 用量上限", "resting": "休息中"}
STOPPED_STATES = ("idle", "asleep", "limited", "resting")  # 回合已結束（idle＝Stop hook 在背景等信，不在跑模型）
LIMIT_TEXT = re.compile(r"usage limit|limit reached|hit your limit|rate.?limit|too many requests|\b429\b", re.I)
ACTIVE_SECONDS = 1200  # 超過這麼久沒有動靜，就視為回去休息
MAX_MESSAGES = 2000
# 過時信件：整串都已結案、而且最後一次動靜超過這麼多天，就會自動刪除（每天檢查一次）
MSG_KEEP_DAYS = int(os.environ.get("TASKHUB_MSG_DAYS") or 14)
LAUNCH = "TaskHub\\TaskHub.bat" if os.name == "nt" else "sh TaskHub/taskhub.sh"
PY_CMD = "python" if os.name == "nt" else "python3"  # 給 agent 看的指令
HUB_CMD = PY_CMD + " TaskHub/app/hub.py"
HANDOFF_DIR = DATA / "handoffs"
STALL_LIMIT = int(os.environ.get("TASKHUB_STALL_LIMIT") or 2)  # 連續幾次換手沒進展就請 pm 拆任務
KIND_LABEL = {"refresh": "換新對話", "reassign": "改派", "takeover": "交給 Gemini"}
ATTACH_DIR = DATA / "attachments"           # 信件附圖（不進版本庫）
ATTACH_REL = "TaskHub/data/attachments"     # 給 agent 看的路徑（相對於專案根目錄）
MAX_IMAGE_BYTES = 8_000_000
MAX_IMAGES = 6
IMAGE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
IMAGE_NAME = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{12}\.(png|jpg|gif|webp)")
HANDOFF_REQUIRED = ["目前狀態", "已完成", "未完成", "如何驗證", "下一步"]
HANDOFF_TEMPLATE = """# {tid} {name} 交接文件

## 目前狀態
（一兩句話：做到哪裡、能不能動）

## 已完成
-

## 未完成
-

## 關鍵決策與理由
- （為什麼這樣做；放棄了哪些做法）

## 改過的檔案
-

## 如何驗證
```
（可以直接執行的指令，以及預期結果）
```

## 已知問題與風險
-

## 下一步
1.

## 相關信件
- #
"""


HANDOFF_WARN = 4096      # 交接文件超過這個位元組數，儲存時警告精簡
HANDOFF_INJECT = 8000    # SessionStart／新任務單最多注入這麼多字元
_HANDOFF_KEEP = ("下一步", "如何驗證", "卡點", "已知問題", "目前狀態", "未完成")  # 先保留；其餘（已完成、決策、檔案、信件）依序補到額度滿


def handoff_compact(text: str, limit: int = HANDOFF_INJECT) -> str:
    """交接文件注入對話前的縮減：沒超過 limit 原文照給；超過就整段取捨（不從尾端硬切，免得「下一步」被切掉）：
    優先保留「下一步」「如何驗證」「卡點／已知問題」「目前狀態」「未完成」，其餘段落在額度內依原順序補，放不下的整段省略並註明。"""
    if len(text) <= limit:
        return text
    parts = re.split(r"(?m)^(?=## )", text)
    head, secs = (parts[0], parts[1:]) if parts and not parts[0].startswith("## ") else ("", parts)
    if not secs:  # 沒有「## 」段落可以取捨：只能硬切（保留開頭）
        return head[:limit] + "\n…（無段落可省略，已截斷）\n"
    budget = limit - 160
    keep, used = set(), len(head)

    def title(i):
        return secs[i].split("\n", 1)[0]

    for key in _HANDOFF_KEEP:  # 第一輪：優先段落（放不下時截斷該段，不整段丟）
        for i in range(len(secs)):
            if i in keep or key not in title(i):
                continue
            if used + len(secs[i]) > budget:
                room = budget - used
                if room < 200:
                    continue
                secs[i] = secs[i][:room].rstrip() + "\n…（此段太長，已截斷）\n"
            keep.add(i)
            used += len(secs[i])
    for i in range(len(secs)):  # 第二輪：其餘段落依原順序補
        if i not in keep and used + len(secs[i]) <= budget:
            keep.add(i)
            used += len(secs[i])
    dropped = [title(i).strip() for i in range(len(secs)) if i not in keep]
    out = head + "".join(secs[i] for i in sorted(keep))
    if dropped:
        out = out.rstrip() + f"\n\n（為省 token 省略：{'、'.join(dropped)}；全文在 TaskHub/data/handoffs/）\n"
    return out


class HubError(Exception):
    pass


# ---------------------------------------------------------------- 信件附圖
def sniff_image(data: bytes) -> str | None:
    """只認得 PNG／JPEG／GIF／WebP（看檔頭，不信任副檔名）；SVG 等可執行內容一律拒絕。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def save_image(data: bytes) -> str:
    """存一張附圖，回傳檔名（之後在 send 的 images 參數裡引用）。"""
    if not data:
        raise HubError("圖片是空的")
    if len(data) > MAX_IMAGE_BYTES:
        raise HubError(f"圖片太大（上限 {MAX_IMAGE_BYTES // 1_000_000} MB）")
    ext = sniff_image(data)
    if not ext:
        raise HubError("只接受 PNG、JPEG、GIF、WebP 圖片")
    ATTACH_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(6)}.{ext}"
    (ATTACH_DIR / name).write_bytes(data)
    return name


def image_file(name: str) -> Path:
    if not isinstance(name, str) or not IMAGE_NAME.fullmatch(name):
        raise HubError(f"附圖名稱不正確：{name}")
    p = ATTACH_DIR / name
    if not p.is_file():
        raise HubError(f"找不到附圖 {name}（可能已被清理）")
    return p


AGY_MODELS = {
    "pro": "gemini-4-neon-medium",
    "flash": "gemini-4-hydrogen-medium",
    "flash_lite": "gemini-4-hydrogen-low",
}
# Claude Code 的 --model。代號寫在 roles.json 的 model、tasks[].model、team.agents.<名>.model
CLAUDE_MODELS = {"sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5"}
MODEL_RANK = ["sonnet", "opus"]  # 由便宜到貴：任務指定多個時取最貴的；本人往上升級時通知 pm
DEFAULT_CLAUDE_MODEL = "opus"     # roles.json 沒寫時


def agy_path() -> str | None:
    """Antigravity CLI（agy.exe）。TASKHUB_AGY 可指定路徑。"""
    for p in (os.environ.get("TASKHUB_AGY"), os.path.expandvars(r"%LOCALAPPDATA%\agy\bin\agy.exe"), shutil.which("agy")):
        if p and os.path.isfile(p):
            return p
    return None


def agentapi_path() -> str | None:
    """Antigravity 桌面版的 agentapi（不含 agy.exe）。TASKHUB_GEMINI_CLI 可指定路徑。"""
    env = os.environ.get("TASKHUB_GEMINI_CLI")
    if env:
        return env if os.path.exists(env) or shutil.which(env) else None
    base = Path.home() / ".gemini" / "antigravity" / "bin"
    for c in (base / "agentapi.bat", base / "agentapi"):
        if c.exists():
            return str(c)
    return shutil.which("agentapi")


def gemini_backend() -> str:
    """Gemini 啟動後端：'agy'（官方 CLI，方案 A，不靠桌面版 CSRF token）或 'agentapi'（桌面版 RPC）。
    從 Antigravity 內部啟動（同時有 LS 位址與 CSRF token 且本機真的有 agentapi）且未強制指定時可用 agentapi；否則優先用 agy。"""
    forced = (os.environ.get("TASKHUB_GEMINI_BACKEND") or "").strip().lower()
    if forced in ("agy", "agentapi"):
        return forced
    if os.environ.get("ANTIGRAVITY_LS_ADDRESS") and os.environ.get("ANTIGRAVITY_CSRF_TOKEN") and agentapi_path():
        return "agentapi"
    if agy_path():
        return "agy"
    return "agentapi"


def gemini_cli() -> str | None:
    """Gemini 啟動入口（選用功能：沒裝 Gemini 就回 None）。優先用 agy CLI，其次退回 agentapi。
    TASKHUB_GEMINI_CLI 可以指定路徑。"""
    env = os.environ.get("TASKHUB_GEMINI_CLI")
    if env:
        return env if os.path.exists(env) or shutil.which(env) else None
    return agy_path() or agentapi_path()


def agentapi_cmd(cli) -> list:
    """agentapi.bat 只是轉呼叫 language_server.exe agentapi；多行的需求經過 .bat 會被 cmd 切壞，所以直接呼叫 exe。"""
    if cli.lower().endswith((".bat", ".cmd")):
        try:
            m = re.search(r'"([^"]+\.exe)"\s+agentapi', open(cli, encoding="utf-8", errors="replace").read(), re.I)
        except OSError:
            m = None
        if m and os.path.exists(m.group(1)):
            return [m.group(1), "agentapi"]
    return [cli]


def antigravity_targets() -> list:
    """Gemini 後端是否就緒：走 agy CLI 時只要有 agy.exe 即可，不需 Antigravity 桌面版開著；
    走 agentapi 時掃描 language_server 在本機聽的位址與 CSRF token：[("127.0.0.1:埠", token), …]。"""
    if gemini_backend() == "agy" and agy_path():
        return [("agy", "")]
    import subprocess
    import proc  # noqa: F401（同資料夾）
    ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
          "@(Get-CimInstance Win32_Process -Filter \"Name='language_server.exe'\" | ForEach-Object { [pscustomobject]@{pid=$_.ProcessId;cmd=$_.CommandLine} }) | ConvertTo-Json -Compress")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=30, creationflags=proc.NO_WINDOW)
        data = json.loads(r.stdout.decode("utf-8", "replace").strip() or "[]")
        data = [data] if isinstance(data, dict) else data
        if not data:
            return []
        r = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, timeout=15, creationflags=proc.NO_WINDOW)
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError):
        return []
    tokens = {}
    for d in data:
        m = re.search(r"--csrf_token[= ](\S+)", d.get("cmd") or "")
        tokens[str(d.get("pid"))] = m.group(1) if m else ""
    out = []
    for ln in r.stdout.decode("utf-8", "replace").splitlines():
        m = re.match(r"\s*TCP\s+127\.0\.0\.1:(\d+)\s+\S+\s+LISTENING\s+(\d+)", ln)
        if m and m.group(2) in tokens:
            t = (f"127.0.0.1:{m.group(1)}", tokens[m.group(2)])
            if t not in out:
                out.append(t)
    return out


def antigravity_project() -> str:
    """Antigravity 新對話要帶的專案 id：讀它的 app_storage.json（上次選的專案，否則第一個專案）。"""
    if os.environ.get("ANTIGRAVITY_PROJECT_ID"):
        return os.environ["ANTIGRAVITY_PROJECT_ID"]
    try:
        d = json.loads((Path(os.environ.get("APPDATA") or Path.home()) / "Antigravity" / "app_storage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    order = d.get("projectsOrder") or []
    for pid in (d.get("new-convo-last-selected-project"), *order, d.get("lastCreatedProjectId")):
        if isinstance(pid, str) and pid:
            return pid
    return ""


def agentapi_call(args, timeout=120) -> str:
    """呼叫 Antigravity 的 agentapi（選用功能）。回傳輸出；失敗丟 HubError。
    Claude 的終端機沒有 Antigravity 的環境變數：位址、CSRF token（屋主 2026-11-28 准許，只在本機用、不印出）與專案 id 都自己找。"""
    import subprocess
    cli = agentapi_path()
    if not cli:
        raise HubError("這台電腦沒有設定 Gemini（選用功能）：找不到 Antigravity 的 agentapi。"
                       "沒有 Gemini 的話，需要的話請寄信給 @pm 安排。")
    if os.environ.get("ANTIGRAVITY_LS_ADDRESS"):  # 從 Antigravity 的終端機執行：環境變數都有了
        targets = [(os.environ["ANTIGRAVITY_LS_ADDRESS"], os.environ.get("ANTIGRAVITY_CSRF_TOKEN", ""))]
    else:
        targets = antigravity_targets()
    if not targets:
        raise HubError("Antigravity 沒有開著，agentapi 連不到它。請寄信給 owner 請屋主開 Antigravity，"
                       "或把同一段需求寄給 @pm 安排。")
    project = antigravity_project()
    cmd = agentapi_cmd(cli) + list(args)
    out = err = ""
    for addr, token in targets:  # 自己找的連接埠可能有好幾個：連不上就換下一個
        env = {**os.environ, "ANTIGRAVITY_LS_ADDRESS": addr}
        if token:
            env["ANTIGRAVITY_CSRF_TOKEN"] = token
        if project:
            env["ANTIGRAVITY_PROJECT_ID"] = project
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError) as e:
            raise HubError(f"呼叫 Gemini 失敗：{e}")
        out = (r.stdout or b"").decode("utf-8", "replace").strip()
        err = (r.stderr or b"").decode("utf-8", "replace").strip()
        if token:  # 保險：錯誤訊息裡萬一帶到 token 也不外流
            out, err = out.replace(token, "***"), err.replace(token, "***")
        if not (r.returncode or '"error"' in out):
            return out
        if not re.search(r"Unavailable|connection|dial tcp|EOF|transport|http2|malformed", out + err, re.I):
            raise HubError(f"Gemini 回傳錯誤：{(out or err)[:500]}")
    raise HubError(f"連不上 Antigravity（試了 {', '.join(a for a, _ in targets)}）：{(out or err)[:300]}")


def _log_launch_diag(msg: str) -> None:
    """：記錄 agy 終端啟動異常（wt 靜默失敗或 launcher.py 啟動失敗），方便事後追查。"""
    try:
        log = DATA / "logs" / "launch-errors.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write(f"[{now_iso()}] {msg}\n")
    except OSError:
        pass


AGY_DEDUP_SECONDS = 30  # 同一位成員這麼久內剛開過 agy 終端（launcher 可能還沒登記 terms），不再開第二個


def _agy_dup_guard(title, jobs_dir, force=False) -> None:
    """：同一位成員（title＝「TaskHub <名字>」）已經有開著的 agy 終端、或剛剛才開過，就不再多開一個分頁。
    要重開請先關掉舊的（restart_gemini 會先 kill 再 force）。"""
    m = re.fullmatch(r"TaskHub ([\w\-]{1,40})", str(title or ""))
    if not m or force:
        return
    name = m.group(1)
    try:
        import proc
        op = (Hub().agent(name) or {}).get("operator") or {}
        if any(proc.term_alive(t) for t in op.get("terms") or []):
            raise HubError(f"{name} 已經有開著的 Gemini 終端機視窗，不再多開分頁（要重開請在面板按「重開 Gemini 終端」）。")
    except HubError:
        raise
    except Exception:  # noqa: BLE001 查不到就不擋，維持原本行為
        pass
    stamp = jobs_dir / f".last-{name}"
    try:
        if stamp.exists() and time.time() - stamp.stat().st_mtime < AGY_DEDUP_SECONDS:
            raise HubError(f"{name} 的 Gemini 終端機 {AGY_DEDUP_SECONDS} 秒內才剛開過，不再重複開（避免同一位成員出現多個分頁）。")
    except OSError:
        pass


def agy_start(prompt, model="pro", title="TaskHub", resume="", force=False) -> str:
    """用官方 agy CLI 在獨立終端機視窗啟動（或接續）Gemini 對話。
    把多行中文提示寫成暫存 JSON 檔，透過 TaskHub.bat gemini <job_id> 開新視窗執行 agy -i，避免 cmd 引號截斷。"""
    import proc
    if not agy_path():
        raise HubError("這台電腦沒有安裝 agy（Antigravity CLI），無法啟動 Gemini。")
    env_model = (os.environ.get("TASKHUB_AGY_MODEL") or "").strip()
    agy_model = env_model if (env_model and model == "pro") else AGY_MODELS.get(model, model or AGY_MODELS["pro"])
    jobs_dir = DATA / "agy-jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    _agy_dup_guard(title, jobs_dir, force)
    _m = re.fullmatch(r"TaskHub ([\w\-]{1,40})", str(title or ""))
    if _m:
        try:
            (jobs_dir / f".last-{_m.group(1)}").write_text(now_iso(), encoding="utf-8")
        except OSError:
            pass
    job_id = f"{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(4)}"
    job_file = jobs_dir / f"{job_id}.json"
    job_file.write_text(json.dumps({
        "prompt": str(prompt or ""),
        "model": agy_model,
        "title": str(title or "TaskHub Gemini"),
        "resume": str(resume or ""),
    }, ensure_ascii=False), encoding="utf-8")
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", str(title or "").replace("TaskHub", "").strip()).strip("-")
    tab_name = f"gemini-{slug}" if slug else "gemini"
    try:
        kind = proc.open_terminal(str(HOME / "TaskHub.bat"), ["gemini", job_id], str(HOME.parent), tab_name)
        #：WindowsTerminal.exe 卡死時 wt.exe 會靜默回 0 卻不開視窗；launcher.gemini 一啟動就會刪掉 job_file，
        # 等最多 3 秒確認有被讀走，沒有就自動退回 conhost 避免靜默失敗。
        if kind == "wt" and os.name == "nt":
            deadline = time.time() + 3.0
            while job_file.exists() and time.time() < deadline:
                time.sleep(0.2)
            if job_file.exists():
                _log_launch_diag(f"wt 未於 3 秒內讀走 {job_id}（{tab_name}），退回 conhost")
                kind = proc.open_terminal(str(HOME / "TaskHub.bat"), ["gemini", job_id], str(HOME.parent), tab_name,
                                          force_conhost=True)
                deadline2 = time.time() + 3.0
                while job_file.exists() and time.time() < deadline2:
                    time.sleep(0.2)
                if job_file.exists():
                    _log_launch_diag(f"conhost 也未於 3 秒內讀走 {job_id}（{tab_name}）：請檢查 launcher.py 在系統預設 python（TaskHub.bat）是否可正常啟動")
    except Exception as e:  # noqa: BLE001
        job_file.unlink(missing_ok=True)
        raise HubError(f"啟動 agy 終端機失敗：{e}")
    return json.dumps({"backend": "agy", "terminal": kind, "job": job_id, "title": title, "model": agy_model}, ensure_ascii=False)


def gemini_start(prompt, model="pro", title="TaskHub") -> str:
    """啟動一段 Gemini 對話：優先走 agy CLI（開終端機），否則退回 agentapi。"""
    if gemini_backend() == "agy":
        return agy_start(prompt, model=model, title=title)
    return agentapi_call(["new-conversation", f"--model={model}", f"--title={title}", prompt])


def gemini_conv_id(out) -> str:
    """從 new-conversation 的輸出取出 conversationId；沒有就回傳空字串。"""
    m = re.search(r'"conversationId"\s*:\s*"([0-9a-fA-F-]{8,64})"', str(out or ""))
    return m.group(1) if m else ""


def gemini_model_for(name) -> str:
    """ 成員的 Gemini 模型代號（flash_lite／flash／pro）；讀不到設定就用 pro。"""
    try:
        return Hub().gemini_model(name) if name else "pro"
    except Exception:  # noqa: BLE001
        return "pro"


def gemini_send(conv, text, title="TaskHub") -> str:
    """把訊息送進一段已經存在的 Gemini 對話（走 agy CLI 時用 --resume 開啟，否則用 agentapi send-message）。
    title 是「TaskHub <成員>」時，agy 用那位成員的 Gemini 模型。"""
    if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", str(conv or "")):
        raise HubError("conversationId 格式不對")
    if gemini_backend() == "agy":
        m = re.fullmatch(r"TaskHub ([\w\-]{1,40})", str(title or ""))
        return agy_start(text, model=gemini_model_for(m.group(1) if m else ""), title=title, resume=conv)
    return agentapi_call(["send-message", f"--title={title}", conv, text])


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def parse_reset(text, now=None):
    """從用量上限的錯誤訊息抓重置時間（本機時間 ISO）。抓不到回傳 None。
    認得：「…|1750000000」（Unix 秒）、「resets 2am」「resets 2:30pm」「reset at 14:00」「重置 14:00」。"""
    text = str(text or "")
    now = now or dt.datetime.now().astimezone()
    m = re.search(r"\|\s*(1\d{9})\b", text)
    if m:
        return dt.datetime.fromtimestamp(int(m.group(1))).astimezone().isoformat(timespec="seconds")
    m = re.search(r"(?:resets?|重置)\D{0,24}?(\d{1,2})(?::(\d{2}))?\s*([ap])?\.?m?\b", text, re.I)
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if ap == "p" and h < 12:
        h += 12
    elif ap == "a" and h == 12:
        h = 0
    if h > 23 or mi > 59 or (not ap and not m.group(2)):  # 單獨一個數字又沒有 am/pm，太容易誤判
        return None
    t = now.replace(hour=h, minute=mi, second=0, microsecond=0)
    if t <= now:
        t += dt.timedelta(days=1)
    return t.isoformat(timespec="seconds")


def state_label(a) -> str:
    """成員狀態的文字；卡在權限詢問優先，用量上限時附上重置時間。"""
    perm = (a or {}).get("perm")
    if perm:
        since = time.strftime("%H:%M", time.localtime(ts(perm.get("at"))))
        return f"🔐 等屋主按權限（{perm.get('tool') or '工具'}，{since} 起）"
    st = (a or {}).get("state")
    if st == "limited":
        reset = ((a or {}).get("limit") or {}).get("resetAt")
        try:
            return f"⛔ 用量上限（約 {dt.datetime.fromisoformat(reset).strftime('%H:%M')} 重置）" if reset else "⛔ 用量上限"
        except ValueError:
            return "⛔ 用量上限"
    return AGENT_STATES.get(st, st or "")


def ts(s) -> float:
    try:
        return dt.datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return 0.0


def short_time(s) -> str:
    try:
        return dt.datetime.fromisoformat(s).strftime("%m/%d %H:%M")
    except (TypeError, ValueError):
        return ""


def etag(raw: bytes) -> str:
    return hashlib.sha1(raw).hexdigest()


# ---------------------------------------------------------------- 檔案 I/O

@contextlib.contextmanager
def file_lock(timeout: float = 15.0):
    """跨程序鎖：伺服器與每個 agent 的 hub.py 都透過它寫檔。"""
    start = time.time()
    while True:
        try:
            os.mkdir(LOCK)
            break
        except FileExistsError:
            try:
                if time.time() - LOCK.stat().st_mtime > 20:  # 前一個程序當掉留下的鎖
                    os.rmdir(LOCK)
                    continue
            except OSError:
                pass
            if time.time() - start > timeout:
                raise HubError("TaskHub 檔案鎖逾時，請稍後再試")
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            os.rmdir(LOCK)
        except OSError:
            pass


def read_bytes(path: Path) -> bytes:
    for _ in range(40):
        try:
            return path.read_bytes() if path.exists() else b""
        except PermissionError:
            time.sleep(0.05)
    return path.read_bytes()


def read_json(path: Path, default):
    raw = read_bytes(path)
    if not raw.strip():
        return default
    return json.loads(raw.decode("utf-8-sig"))


def dump(data) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_json(path: Path, data, backup: bool = False):
    if backup and path.exists():
        shutil.copyfile(path, path.with_name(path.name + ".bak"))
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    with os.fdopen(fd, "wb") as f:
        f.write(dump(data))
    for _ in range(60):  # Windows 上檔案被讀取時 replace 會短暫失敗
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05)
    os.remove(tmp)
    raise HubError(f"無法寫入 {path.name}（檔案被占用）")


@contextlib.contextmanager
def transaction():
    with file_lock():
        hub = Hub()
        yield hub
        hub.auto_prune()
        hub.commit()


# ---------------------------------------------------------------- Hub

class Hub:
    def __init__(self):
        self.tasks_db = read_json(F_TASKS, None)
        if not isinstance(self.tasks_db, dict) or not isinstance(self.tasks_db.get("tasks"), list):
            raise HubError("tasks.json 不存在或格式錯誤")
        self.tasks_db.setdefault("history", [])
        self.team = read_json(F_TEAM, {}) or {}
        self.team.setdefault("agents", {})
        self.team.setdefault("sessions", {})
        self.msgs = read_json(F_MSGS, {}) or {}
        self.msgs.setdefault("next", 1)
        self.msgs.setdefault("messages", [])
        self.roles_db = read_json(F_ROLES, {"roles": []})
        self.dirty: set[str] = set()
        self.wake_sent: dict[int, str] = {}   # 這次寄出的叫醒通知：{等的信: 收件人}
        self.wake_hints: list[str] = []       # pm 自己下的指令：不寄信，由 hub.py 印在輸出裡
        for r in self.roles():  # 每個角色都有常駐成員（roles.json 的 members 有幾個名字就幾位，至少一位），沒有視窗時在小屋裡休息
            want, k = max(1, len(r.get("members") or [])), 1
            while len(self.agents_of(r["id"])) < want:
                while f"{r['id']}-{k}" in self.team["agents"]:
                    k += 1
                self.team["agents"][f"{r['id']}-{k}"] = {"role": r["id"], "joinedAt": now_iso(), "state": "resting", "resident": True}
                self.touch("team")
        for a in self.team["agents"].values():
            if a.get("state") == "offline":
                a["state"] = "resting"

    # ---- 存檔
    def touch(self, *names):
        self.dirty.update(names)

    def commit(self):
        if self.dirty & {"msgs", "team"}:
            self.settle_wakes()
        if "tasks" in self.dirty:
            write_json(F_TASKS, self.tasks_db, backup=True)
        if "team" in self.dirty:
            write_json(F_TEAM, self.team)
        if "msgs" in self.dirty:
            extra = len(self.msgs["messages"]) - MAX_MESSAGES
            if extra > 0:  # 保險上限：只丟最舊的已結案信，待處理的信一定留著
                drop = {m["id"] for m in self.msgs["messages"] if not self.is_open(m) and not m.get("keptAt")}
                drop = set(sorted(drop)[:extra])
                self.msgs["messages"] = [m for m in self.msgs["messages"] if m["id"] not in drop]
            write_json(F_MSGS, self.msgs)
        self.dirty.clear()

    def log(self, text: str):
        self.tasks_db["history"].insert(0, {"at": now_iso(), "text": text})
        del self.tasks_db["history"][300:]
        self.touch("tasks")

    # ---- 查詢
    @property
    def tasks(self) -> list:
        return self.tasks_db["tasks"]

    def task(self, tid: str) -> dict:
        for t in self.tasks:
            if t["id"].upper() == str(tid).upper():
                return t
        raise HubError(f"找不到任務 {tid}")

    def live_task(self, tid):
        """任務還在就回傳代號；被刪除了回傳 None（舊信仍可回覆）。"""
        return tid if any(t["id"] == tid for t in self.tasks) else None

    def roles(self) -> list:
        return self.roles_db.get("roles", [])

    def role(self, rid):
        return next((r for r in self.roles() if r["id"] == rid), None)

    def agent(self, name):
        return self.team["agents"].get(name)

    def require_agent(self, name) -> dict:
        a = self.agent(name)
        if not a:
            raise HubError(f"{name} 尚未加入小屋，請先執行：{HUB_CMD} join <角色id> --name {name}")
        return a

    def agents_of(self, rid) -> list:
        return [n for n, a in self.team["agents"].items() if a.get("role") == rid]

    def is_active(self, name) -> bool:
        a = self.agent(name)
        return bool(a) and a.get("state") in ("working", "idle") and time.time() - ts(a.get("lastSeen")) < ACTIVE_SECONDS

    def active_of(self, rid) -> list:
        return [n for n in self.agents_of(rid) if self.is_active(n)]

    def role_of(self, name):
        a = self.agent(name)
        return a.get("role") if a else None

    # ---- 模型：角色預設（roles.json model／geminiModel）＜任務指定（tasks[].model）＜成員覆寫（team.agents.<名>.model）
    def model_info(self, name) -> dict:
        """回傳 {claude, claudeFrom, claudeId, gemini, geminiFrom, geminiId, operator}；from＝member／task:<id>／role／default。"""
        a = self.agent(name) or {}
        r = self.role(a.get("role")) or {}
        if a.get("model") in CLAUDE_MODELS:
            cl, cf = a["model"], "member"
        else:
            tm = [t for t in self.tasks if t.get("assignee") == name and t["status"] in ("in_progress", "blocked")
                  and t.get("model") in CLAUDE_MODELS]
            tm.sort(key=lambda t: MODEL_RANK.index(t["model"]), reverse=True)
            if tm:
                cl, cf = tm[0]["model"], f"task:{tm[0]['id']}"
            elif r.get("model") in CLAUDE_MODELS:
                cl, cf = r["model"], "role"
            else:
                cl, cf = DEFAULT_CLAUDE_MODEL, "default"
        if a.get("geminiModel") in AGY_MODELS:
            gm, gf = a["geminiModel"], "member"
        elif r.get("geminiModel") in AGY_MODELS:
            gm, gf = r["geminiModel"], "role"
        else:
            gm, gf = "pro", "default"
        return {"claude": cl, "claudeFrom": cf, "claudeId": CLAUDE_MODELS[cl], "gemini": gm, "geminiFrom": gf,
                "geminiId": AGY_MODELS[gm], "operator": r.get("defaultOperator") or "claude"}

    def claude_model(self, name) -> str:
        return self.model_info(name)["claudeId"]

    def gemini_model(self, name) -> str:
        return self.model_info(name)["gemini"]

    def set_model(self, name, actor, claude=None, gemini=None, task=None, reason="") -> str:
        """改模型。claude／gemini：代號或 'default'（清掉覆寫）。task：改這個任務的 Claude 模型（任務結束就不再影響）。
        本人、pm、屋主可以改；本人改成較貴的模型時寄 info 給 @pm（不叫醒）。回傳說明文字。"""
        a = self.require_agent(name)
        if actor != name and not self.is_pm(actor):
            raise HubError("只有本人、pm 或屋主可以改模型")
        if claude is not None and claude != "default" and claude not in CLAUDE_MODELS:
            raise HubError(f"Claude 模型只能是 {'／'.join(CLAUDE_MODELS)}／default")
        if gemini is not None and gemini != "default" and gemini not in AGY_MODELS:
            raise HubError(f"Gemini 模型只能是 {'／'.join(AGY_MODELS)}／default")
        before = self.model_info(name)
        done = []
        if task:
            t = self.task(task)
            if claude is None:
                raise HubError("--task 要搭配 Claude 模型（sonnet／opus／default）")
            if actor != OWNER and not self.is_pm(actor) and t.get("assignee") != name:
                raise HubError(f"{t['id']} 不是 {name} 的任務")
            if claude == "default":
                t.pop("model", None)
            else:
                t["model"] = claude
            self.add_note(t, actor, f"Claude 模型：{claude}" + (f"（{reason}）" if reason else ""))
            self.touch("tasks")
            done.append(f"{t['id']} 的 Claude 模型 → {claude}")
        elif claude is not None:
            if claude == "default":
                a.pop("model", None)
            else:
                a["model"] = claude
            done.append(f"Claude 模型 → {claude}")
        if gemini is not None:
            if gemini == "default":
                a.pop("geminiModel", None)
            else:
                a["geminiModel"] = gemini
            done.append(f"Gemini 模型 → {gemini}")
        if not done:
            raise HubError("沒有要改的模型（指定 sonnet／opus／default，或 --gemini）")
        self.touch("team")
        after = self.model_info(name)
        text = f"{name}：" + "、".join(done) + f"（目前生效：Claude {after['claude']}、Gemini {after['gemini']}）"
        self.log(f"{self.who(actor)} 改模型 {text}" + (f"：{reason}" if reason else ""))
        if actor == name and MODEL_RANK.index(after["claude"]) > MODEL_RANK.index(before["claude"]):
            self.send(name, "@pm", "info", f"{name} 升級為 {after['claude']}",
                      f"{text}\n理由：{reason or '（未寫）'}\n下次開新對話（refresh／叫醒）才生效；任務結束後任務指定的模型自動失效。", wake=False)
        return text

    def who(self, name) -> str:
        if name == OWNER:
            return "屋主"
        if name == SYSTEM:
            return "TaskHub"
        if name in EXTERNAL:
            return EXTERNAL[name]
        if name == "all":
            return "全體"
        if isinstance(name, str) and name.startswith("@"):
            r = self.role(name[1:])
            return f"@{r['title']}" if r else name
        r = self.role(self.role_of(name))
        return f"{name}（{r['title']}）" if r else name

    def policy(self) -> dict:
        return self.tasks_db.get("policy", {})

    def set_auto_accept(self, on: bool, actor):
        """自動驗收模式（屋主不在時）：QA 通過即暫時完成並解鎖下游，任務標 provisional 待屋主複核。"""
        if not self.is_pm(actor):
            raise HubError("只有屋主或 pm 可以切換自動驗收")
        self.tasks_db.setdefault("policy", {})["autoAccept"] = bool(on)
        self.touch("tasks")
        self.log(f"自動驗收模式：{'開啟' if on else '關閉'}（{self.who(actor)}）")

    def set_peer_review(self, on: bool, actor):
        """互相驗收：qa 以外的成員也能驗收別人的任務（不能驗收自己的）。"""
        if not self.is_pm(actor):
            raise HubError("只有屋主或 pm 可以切換互相驗收")
        self.tasks_db.setdefault("policy", {})["peerReview"] = bool(on)
        self.touch("tasks")
        self.log(f"互相驗收：{'開啟' if on else '關閉'}（{self.who(actor)}）")

    def confirm(self, tid, actor):
        """屋主複核自動驗收的任務：清掉 provisional 標記。"""
        if actor != OWNER:
            raise HubError("只有屋主可以複核")
        t = self.task(tid)
        if not t.get("provisional"):
            raise HubError(f"{t['id']} 不是自動驗收（待複核）的任務")
        t.pop("provisional")
        self.add_note(t, actor, "屋主複核通過（自動驗收 → 正式完成）")
        self.touch("tasks")
        self.log(f"{t['id']} 屋主複核通過")

    def view(self, t) -> str:
        if t["status"] != "todo":
            return t["status"]
        st = {x["id"]: x["status"] for x in self.tasks}
        return "ready" if all(st.get(d) == "done" for d in t.get("deps", [])) else "waiting"

    def children(self, tid) -> list:
        return [t for t in self.tasks if tid in t.get("deps", [])]

    # ---- 成員
    def next_name(self, rid) -> str:
        if not self.role(rid):
            raise HubError(f"未知的角色 {rid}")
        # 優先叫醒正在休息的成員（手上有任務或信件的先）
        resting = [n for n in self.agents_of(rid) if not self.is_active(n)]
        if resting:
            def load(n):
                return (sum(1 for t in self.tasks if t.get("assignee") == n and t["status"] in ("in_progress", "review", "blocked", "paused"))
                        + len(self.inbox(n)))
            return sorted(resting, key=lambda n: (-load(n), n))[0]
        n = 1
        while f"{rid}-{n}" in self.team["agents"]:
            n += 1
        return f"{rid}-{n}"

    def join(self, name, rid) -> dict:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", name or ""):
            raise HubError("名字只能用小寫英文、數字、- 與 _（例如 dev-1）")
        if name in (OWNER, SYSTEM, "all") or name in EXTERNAL:
            raise HubError(f"{name} 是保留名稱")
        if not self.role(rid):
            raise HubError(f"未知的角色 {rid}，可用：{', '.join(r['id'] for r in self.roles())}")
        a = self.agent(name)
        if a and a["role"] != rid:
            raise HubError(f"{name} 已經是 {a['role']} 角色，請換一個名字")
        if not a:
            a = {"role": rid, "joinedAt": now_iso()}
            self.team["agents"][name] = a
            self.log(f"{self.who(name)} 搬進小屋")
        a.update(state="working", lastSeen=now_iso(), nagged=[])
        self.touch("team")
        return a

    def heartbeat(self, name, state=None, doing=None, force=False) -> bool:
        a = self.agent(name)
        if not a:
            return False
        changed = False
        if state and a.get("state") != state:
            a["state"] = state
            if state != "limited":
                a.pop("limit", None)
            changed = True
        if doing is not None and a.get("doing") != doing:
            a["doing"] = doing
            changed = True
        if changed or force or time.time() - ts(a.get("lastSeen")) > 30:
            a["lastSeen"] = now_iso()
            changed = True
        if changed:
            self.touch("team")
        return changed

    def bind_session(self, sid, name) -> bool:
        if not sid or self.team["sessions"].get(sid) == name:
            return False
        self.team["sessions"][sid] = name
        if len(self.team["sessions"]) > 200:  # 只保留最近的
            for k in list(self.team["sessions"])[:-200]:
                del self.team["sessions"][k]
        self.touch("team")
        return True

    # ---- 接手（非 Claude 的隊友用現有成員名操作，例如 Claude 用量不足時由 Gemini 接手 pm-1）
    def operator_of(self, name) -> str | None:
        """接手者的顯示名稱（例如 Gemini）；沒有人接手時是 None。"""
        a = self.agent(name)
        return ((a or {}).get("operator") or {}).get("by")

    def in_closing(self, name) -> bool:
        """這位成員目前在進行中的「🌙 收工」名單內，且尚未關掉或重開。"""
        c = self.team.get("closing") or {}
        if not c or name in (c.get("closed") or []):
            return False
        if name not in (c.get("agents") or []) and name not in (c.get("dozing") or []):
            return False
        c_at = ts(c.get("at"))
        if not c_at or time.time() - c_at > 12 * 3600:
            return False
        a = self.agent(name) or {}
        proc_at = ts((a.get("proc") or {}).get("at"))
        return not proc_at or proc_at <= c_at + 5

    def is_paused_or_closing(self, name) -> bool:
        a = self.agent(name) or {}
        return bool(a.get("usagePause")) or self.in_closing(name)

    def closing_ready(self, name, rows=None) -> tuple[bool, list]:
        """「確實收尾完成」三條件：(1) usagePause 或 closing、(2) 狀態在 STOPPED、(3) claude 底下無背景工作子程序。"""
        a = self.agent(name) or {}
        if not self.is_paused_or_closing(name) or a.get("state") not in STOPPED_STATES:
            return False, []
        try:
            import proc
            kids = proc.busy_children(a.get("proc"), rows=rows)
        except Exception:
            kids = []
        return (not kids), kids

    def claude_alive(self, name) -> bool:
        """這位成員的 Claude Code 視窗還開著（符合收尾完成三條件時視為已停下）。"""
        a = self.agent(name) or {}
        try:
            ready, _ = self.closing_ready(name)
            if ready:
                return False
        except Exception:
            pass
        try:
            import proc
            if proc.status(a.get("proc")).get("kind") in ("ok", "lost"):
                return True
        except Exception:  # 非 Windows 或查不到程序：只看狀態
            pass
        return a.get("state") in ("working", "idle", "asleep") and time.time() - ts(a.get("lastSeen")) < ACTIVE_SECONDS

    def takeover(self, name, by, actor, force=False) -> dict:
        a = self.require_agent(name)
        by = (by or "").strip()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9 ._-]{0,23}", by):
            raise HubError("接手者名稱只能用英文、數字、空白、. _ -（例如 Gemini）")
        cur = self.operator_of(name)
        if cur and cur != by and not force:
            raise HubError(f"{name} 已經由 {cur} 接手。確定要換人時加 --force")
        if not cur and self.claude_alive(name) and not force:
            if self.is_paused_or_closing(name) and a.get("state") in STOPPED_STATES:
                try:
                    import proc
                    kids = proc.busy_children(a.get("proc"))
                except Exception:
                    kids = []
                if kids:
                    names = "、".join(dict.fromkeys(k.get("label") or k.get("name") or "背景程序" for k in kids))
                    raise HubError(f"{name} 的 Claude Code 回合已停下，但視窗還開著且底下還有背景程序（{names}）。"
                                   f"確定要現在交給 {by} 嗎？（背景程序會繼續跑，結束後小屋會自動關掉舊終端）")
            raise HubError(f"{name} 的 Claude Code 視窗看起來還開著（{state_label(a)}，最後活動 {short_time(a.get('lastSeen'))}）。"
                           "兩邊同時操作會打架：請先讓他收尾（交接、status idle、結束回合），或確定視窗已經關了再加 --force")
        was_stopped = a.get("state") in STOPPED_STATES
        auto_close = not cur and self.is_paused_or_closing(name) and (was_stopped or force)
        try:  # 已經結束的 Claude 程序紀錄會讓面板顯示「👻 程序已停止」，接手時清掉
            import proc
            if a.get("proc") and proc.status(a["proc"]).get("kind") in ("dead", "none"):
                a.pop("proc", None)
        except Exception:
            pass
        keep = {k: v for k, v in (a.get("operator") or {}).items()
                if k in ("auto", "conv", "pushed", "autoClose", "closedAt", "terms")} if cur == by else {}
        if not cur:
            for t in self.tasks:  #：交給 Gemini 也算一次換手
                if t.get("assignee") == name and t["status"] in ("in_progress", "blocked"):
                    self.note_shift(t, name, "takeover")
        a["operator"] = {"by": by, "at": now_iso(), "actor": actor, **keep}
        if auto_close:
            a["operator"]["autoClose"] = True
        a.update(state="working", lastSeen=now_iso())
        self.touch("team")
        if not cur:
            self.log(f"{by} 接手 {self.who(name)}")
        return a

    def handback(self, name, actor) -> str | None:
        a = self.require_agent(name)
        op = a.pop("operator", None)
        if not op:
            return None
        a.pop("bg", None)
        if a.get("geminiReturn"):  #：轉回 Claude 進行中，記下交還時間與 agy 終端，小屋接著關終端、叫醒 Claude
            a["geminiReturn"].update(handbackAt=now_iso(), by=op.get("by"), terms=op.get("terms") or [])
        if a.get("state") in ("working", "idle"):
            a["state"] = "resting"
        a["lastSeen"] = now_iso()
        self.touch("team")
        self.log(f"{op.get('by')} 把 {self.who(name)} 交還（{self.who(actor) if actor != name else '本人'}操作）")
        return op.get("by")

    # ----：單一成員「能不能安全關掉終端」檢查
    SAFE_HANDOFF_FRESH = 3600  # 交接文件這麼久之內更新過才算新

    def safety(self, name, rows=None) -> dict:
        """回傳 {proc, canClose, safe, forceable, bg, checks:[{key, ok, level, text}]}。
        level：block＝沒過就不能關（bg 連強制都不行）、warn＝只提醒。只讀，不改資料。"""
        import proc
        a = self.require_agent(name)
        kind = proc.status(a.get("proc"))["kind"]
        op = (a.get("operator") or {}).get("by")
        checks = []
        if op:
            checks.append({"key": "turn", "ok": True, "level": "block", "text": f"已交給 {op} 接手，這個 Claude 視窗不再處理信件"})
        elif a.get("state") in STOPPED_STATES:
            checks.append({"key": "turn", "ok": True, "level": "block", "text": f"回合已結束（{state_label(a)}）"})
        else:
            checks.append({"key": "turn", "ok": False, "level": "block",
                           "text": f"還在跑（{state_label(a)}，最後活動 {short_time(a.get('lastSeen'))}）：請先讓他收尾、結束回合"})
        kids = proc.busy_children(a.get("proc"), rows=rows) if kind in ("ok", "lost") else []
        bg = list(dict.fromkeys(k.get("label") or k.get("name") or "背景程序" for k in kids))
        checks.append({"key": "bg", "ok": not bg, "level": "block",
                       "text": f"底下還有背景程序：{'、'.join(bg)}（關掉會一起被結束，請等它跑完）" if bg else "沒有背景工作程序（建置、測試、錄影等）"})
        stale = []
        mine = [t for t in self.tasks if t.get("assignee") == name and t["status"] in ("in_progress", "blocked")]
        for t in mine:
            at = (t.get("handoff") or {}).get("at")
            if not at or time.time() - ts(at) > self.SAFE_HANDOFF_FRESH:
                stale.append(f"{t['id']}（{'沒有交接文件' if not at else '上次更新 ' + short_time(at)}）")
        checks.append({"key": "handoff", "ok": not stale, "level": "warn",
                       "text": ("交接文件要更新：" + "、".join(stale)) if stale
                       else (f"交接文件都是新的（{'、'.join(t['id'] for t in mine)}）" if mine else "沒有進行中的任務")})
        box = self.inbox(name)
        unread = [m for m in box if name not in m["readBy"]]
        pend = [m for m in box if m["type"] in NEEDS_REPLY and not m["resolved"]]
        checks.append({"key": "mail", "ok": not (unread or pend), "level": "warn",
                       "text": "信件都處理完了" if not (unread or pend) else
                       "、".join(x for x in (f"{len(unread)} 封沒讀" if unread else "", f"{len(pend)} 封待回覆" if pend else "") if x)
                       + "（關掉後信會留著，下次叫醒再處理）"})
        blocks = [c for c in checks if c["level"] == "block" and not c["ok"]]
        return {"name": name, "proc": kind, "canClose": kind in ("ok", "lost"), "safe": not blocks and kind in ("ok", "lost"),
                "forceable": not bg, "bg": bg, "operator": op or "", "checks": checks, "at": now_iso()}

    # ----：Gemini 接手中的成員收工並轉回 Claude
    def request_return(self, name, actor, resume=False) -> dict:
        """請接手者收工交還；之後由小屋（autopilot.gemini_return）關 agy 終端、叫醒 Claude。回傳寄出的信。"""
        a = self.require_agent(name)
        by = self.operator_of(name)
        if not by:
            raise HubError(f"{name} 目前沒有人接手，直接叫醒就好")
        tasks = [t["id"] for t in self.tasks if t.get("assignee") == name and t["status"] in ("in_progress", "blocked")]
        body = (f"屋主要把 {name} 轉回 Claude，請收工並交還：\n"
                "1. 正在做的事做到安全的段落就停（不要開始新工作）。\n"
                + (f"2. 用 task handoff 更新進行中任務 {'、'.join(tasks)} 的交接文件（下一步要寫到 Claude 能直接接續）。\n" if tasks
                   else "2. 沒有進行中的任務，不用寫交接文件。\n")
                + f"3. {HUB_CMD} --as {name} status idle --doing \"（一句話：做到哪、下一步）\"\n"
                f"4. {HUB_CMD} --as {name} handback\n"
                "5. 然後停下，不要再執行任何指令。交還後小屋會自動關掉你的終端，並叫醒 Claude 從交接文件接續。")
        m = self.send(OWNER, name, "request", "↩ 收工轉回 Claude", body, wake=False)
        a["geminiReturn"] = {"at": now_iso(), "actor": actor, "resume": bool(resume), "msg": m["id"], "by": by}
        self.touch("team")
        self.log(f"屋主請 {by} 收工，把 {self.who(name)} 轉回 Claude（#{m['id']}）")
        return m

    def takeover_prompt(self, name) -> str:
        """屋主貼給 Gemini（Antigravity）的開工提示。"""
        a = self.require_agent(name)
        by = self.operator_of(name) or "Gemini"
        tasks = [t["id"] for t in self.tasks if t.get("assignee") == name and t["status"] in ("in_progress", "blocked")]
        return (f"你是 TaskHub 小屋的外部隊友，現在要接手成員 {name}（角色 {a['role']}）。"
                f"請在專案根目錄 {HOME.parent} 工作：先讀 TaskHub/config/GEMINI.md，"
                f"再執行 {HUB_CMD} --as {name} takeover --operator {by} --no-open"
                + (f"，然後讀進行中任務 {'、'.join(tasks)} 的交接文件，從「下一步」繼續。" if tasks else "，然後照輸出的信件與角色說明工作。")
                + "回覆屋主一律使用繁體中文。指令輸出只看摘要，不要把整份 log／xml／原始碼印出來；對話太長時照 GEMINI.md 更新交接後換新對話。")

    # ---- 訊息
    def validate_recipient(self, to):
        if to in (OWNER, "all") or to in self.team["agents"]:
            return
        if isinstance(to, str) and to.startswith("@") and self.role(to[1:]):
            return
        raise HubError(f"未知的收件人 {to}。可用：agent 名稱、@角色id（例如 @dev）、owner、all")

    def dozing(self, name) -> bool:
        """視窗開著，但 Stop hook 已經等完、沒在等信（asleep）。信要等有人在那個視窗輸入訊息才會送到。"""
        a = self.agent(name)
        return bool(a) and a.get("state") in ("asleep", "limited")

    def mark_failure(self, name, error, detail="") -> str:
        """StopFailure：回合因 API 錯誤結束（不會跑 Stop）。用量上限 → limited；其他錯誤 → asleep（視窗開著、沒在等信）。"""
        a = self.agent(name)
        if not a:
            return ""
        error, detail = str(error or "unknown"), str(detail or "")
        if error == "rate_limit" or LIMIT_TEXT.search(detail):
            reset = parse_reset(detail)
            self.heartbeat(name, state="limited", force=True)
            a["limit"] = {"at": now_iso(), "resetAt": reset, "error": error, "detail": detail[:300]}
            a["usagePause"] = {"at": now_iso(), "reset": int(ts(reset)) or None, "why": "limit"}
            self.touch("team")
            self.log(f"{self.who(name)} 碰到用量上限" + (f"，約 {short_time(reset)} 重置" if reset else ""))
            return "limited"
        a["lastError"] = {"at": now_iso(), "error": error, "detail": detail[:300]}
        self.heartbeat(name, state="asleep", force=True)
        return "asleep"

    def dozing_for(self, to) -> list:
        """寄給 to 的信，會卡在「視窗開著但沒在等信」的成員：@角色只在沒人醒著時才算。"""
        if not isinstance(to, str) or to in (OWNER, SYSTEM):
            return []
        if to == "all":
            return [n for n in self.team["agents"] if self.dozing(n)]
        if to.startswith("@"):
            rid = to[1:]
            return [] if self.active_of(rid) else [n for n in self.agents_of(rid) if self.dozing(n)]
        return [to] if self.dozing(to) else []

    def doze_hint(self, names, why="") -> str:
        """給屋主看的叫醒方式（視窗還開著的情況）：不要開新視窗，到原本的視窗打字就好。
        刻意不含 TaskHub.bat 指令，面板就不會出現「叫醒」按鈕（那會多開一個視窗）。"""
        if not names:
            return ""
        out = []
        lim = [n for n in names if (self.agent(n) or {}).get("state") == "limited"]
        doze = [n for n in names if n not in lim]
        if doze:
            who = "、".join(self.who(n) for n in doze)
            where = "、".join(f"「TaskHub {n}」" for n in doze)
            them = "他們" if len(doze) > 1 else "他"
            out.append(f"▶ {who}的視窗開著但沒在等信：請到該視窗輸入任何訊息，叫醒{them}{why}"
                       f"（手機 Claude App 裡的{where}也可以），不用開新視窗")
        for n in lim:
            out.append(f"▶ {self.who(n)}{state_label(self.agent(n))}：重置後到他的視窗（或手機 Claude App 的「TaskHub {n}」）"
                       f"輸入任何訊息（例如「繼續」），叫醒他{why}；重置前輸入也會失敗")
        return "\n".join(out)

    def wake_hint(self, rid, why="", name=None) -> str:
        """收件人沒醒著時，回傳給屋主看的叫醒方式；醒著（信會自動送到）就回傳空字串。
        分兩種：視窗開著但沒在等信（asleep）→ 到那個視窗打字；沒有視窗（resting）→ 開新視窗。
        name 有給就只看這位成員，否則看整個角色（有任何一位醒著就不用叫）。"""
        if not rid:
            return ""
        if name:
            if self.is_active(name):
                return ""
            if self.dozing(name):
                return self.doze_hint([name], why)
        else:
            if self.active_of(rid):
                return ""
            dz = [n for n in self.agents_of(rid) if self.dozing(n)]
            if dz:
                return self.doze_hint(dz, why)
        r = self.role(rid) or {}
        nick = (r.get("nickname", "").split("・") + [""])[1] or r.get("title", rid)
        return (f"▶ 叫醒{r.get('title', rid)}（{nick}）{why}：他沒有開著的視窗，在小屋面板按這封信下面的「叫醒」按鈕"
                f"（或點小屋裡的{nick}）；也可以在終端機執行 TaskHub\\TaskHub.bat agent {rid}")

    def route(self, rid) -> str:
        """該角色有人醒著就寄給角色，否則交給屋主（由你決定要叫醒誰），避免流程卡住。"""
        return f"@{rid}" if self.active_of(rid) else OWNER

    def message(self, mid) -> dict:
        for m in self.msgs["messages"]:
            if m["id"] == int(mid):
                return m
        raise HubError(f"找不到訊息 #{mid}")

    def addressed(self, m, name) -> bool:
        if m["from"] == name:
            return False
        to = m["to"]
        if to == name or to == "all":
            return True
        return to.startswith("@") and self.role_of(name) == to[1:]

    def send(self, frm, to, mtype, subject, body="", task=None, reply_to=None, images=None, wake=True, urgent=False) -> dict:
        """wake=False：收件人沒醒著也不通知（收工信、面板分派等已另外處理的情況）。
        urgent=True：info 信也要叫醒收件人（：系統的解鎖、改派、叫醒通知、用量重置）。"""
        if mtype not in TYPES:
            raise HubError(f"未知的訊息類型 {mtype}，可用：{', '.join(TYPES)}")
        self.validate_recipient(to)
        if not (subject or "").strip():
            raise HubError("主旨不能空白")
        if task:
            task = self.task(task)["id"]
        images = list(dict.fromkeys(images or []))
        if len(images) > MAX_IMAGES:
            raise HubError(f"一封信最多附 {MAX_IMAGES} 張圖")
        for n in images:
            image_file(n)
        m = {
            "id": self.msgs["next"], "at": now_iso(), "from": frm, "to": to, "type": mtype,
            "task": task, "subject": subject.strip()[:200], "body": (body or "").strip(),
            "replyTo": reply_to, "readBy": [frm],
            "resolved": mtype not in NEEDS_REPLY, "resolvedBy": None, "resolvedAt": None,
        }
        if images:
            m["images"] = images
        if urgent:
            m["urgent"] = True
        if self.operator_of(frm):
            m["via"] = self.operator_of(frm)
        self.msgs["next"] += 1
        self.msgs["messages"].append(m)
        self.touch("msgs")
        if frm == OWNER and wake:
            self.owner_wake(m)
        elif frm not in (OWNER, SYSTEM) and to not in (OWNER, "all") and mtype in NEEDS_REPLY:
            rid = to[1:] if to.startswith("@") else self.role_of(to)
            hint = self.wake_hint(rid, "來回覆", name=None if to.startswith("@") else to)
            self.wake_notice(frm, m, hint, f"{self.who(frm)} 在等{self.who(to)}回覆：{m['subject']}",
                             f"#{m['id']} 的收件人正在休息，信會先放著。")
        return m

    def owner_wake(self, m):
        """屋主寄信（任何類型）給沒醒著的成員／角色：pm 醒著就通知 pm 去叫醒；pm 沒醒著不另外寄信，
        在信上記 ownerWake，面板在那封信上顯示提示與「叫醒」按鈕，直到有收件人讀了。"""
        to = m["to"]
        if to in (OWNER, SYSTEM, "all"):
            return
        hint = self.wake_hint(to[1:], "讀信") if to.startswith("@") else self.wake_hint(self.role_of(to), "讀信", name=to)
        if not hint:
            return
        if any(not self.saving(n) for n in self.active_of("pm")):  #：節省模式的 pm 不叫醒成員，改在面板提示屋主
            self.wake_notice(OWNER, m, hint, f"屋主寄信給{self.who(to)}，但對方沒醒著：{m['subject']}",
                             f"#{m['id']}（{TYPES[m['type']]}）的收件人是 {to}，信會先放著，請你去叫醒。")
        else:
            m["ownerWake"] = True

    def wake_notice(self, actor, ref, hint, subject, body):
        """收件人（ref 這封信的）沒醒著時，通知能叫醒他的人。pm 醒著就寄 @pm；沒有 pm 醒著才寄屋主；
        pm 自己下的指令不寄信，提示放進 wake_hints 讓 hub.py 印出來。"""
        if not hint:
            return
        if self.role_of(actor) == "pm":
            self.wake_hints.append(hint)
            return
        to = "@pm" if self.active_of("pm") else OWNER
        n = self.send(SYSTEM, to, "info", subject, f"{body}\n{hint}", task=ref.get("task"), urgent=True)
        n["wake"] = {"for": ref["id"]}
        self.wake_sent[ref["id"]] = to

    def settle_wakes(self):
        """叫醒通知等的原信結案（或已刪除）、或收件人讀了信 → 通知自動標記已處理。
        寄給 pm 的通知還沒人讀、pm 卻都不在了（視窗被關、用量上限）→ 改給屋主，避免卡住。"""
        by_id = None
        for n in self.msgs["messages"]:
            w = n.get("wake")
            if not w or w.get("doneAt"):
                continue
            if by_id is None:
                by_id = {m["id"]: m for m in self.msgs["messages"]}
            ref, pms = by_id.get(w["for"]), self.agents_of("pm")
            read = ref and any(self.addressed(ref, r) for r in ref["readBy"] if self.agent(r))
            if ref is None or read or (ref["type"] in NEEDS_REPLY and ref["resolved"]):
                w["doneAt"] = now_iso()
                if n["to"] == OWNER:
                    n.setdefault("handledAt", now_iso())
                for p in [OWNER] if n["to"] == OWNER else pms:
                    self.mark_read(p, [n])
                self.touch("msgs")
            elif n["to"] == "@pm" and not self.active_of("pm") and not any(p in n["readBy"] for p in pms):
                n["to"] = OWNER
                self.touch("msgs")

    def inbox(self, name, unread_only=False) -> list:
        out = []
        for m in self.msgs["messages"]:
            if not self.addressed(m, name):
                continue
            if m.get("claimedBy") and m["claimedBy"] != name:
                continue  #：寄給整個角色的信，同角色的另一位已經認領
            unread = name not in m["readBy"]
            pending = m["type"] in NEEDS_REPLY and not m["resolved"]
            if unread or (pending and not unread_only):
                out.append(m)
        return out

    @staticmethod
    def wakes(m) -> bool:
        """ 省 token：這封信值得叫醒／打斷收件人嗎？
        要：需要回覆的類型、屋主的信、外部協作（Gemini 交回的成果）、系統標 urgent 的（分派、解鎖、改派、叫醒通知、用量重置）。
        不要：其他 info（「已認領」「更正」「已上線」…）。先排著，下次因為別的事醒來時一起列出。"""
        if m["type"] in NEEDS_REPLY or m["from"] == OWNER or m["from"] in EXTERNAL or m.get("urgent") or m.get("wake"):
            return True
        # 改版前的舊信沒有 urgent 標記：系統寄的「已完成，解鎖」仍要叫醒 pm
        return m["from"] == SYSTEM and "已完成" in (m.get("subject") or "")

    # ---- pm 節省模式：任一額度到一般停工線（5 小時 90%、週 95%）起到重置，pm 只收屋主的信、需要處理的信、Gemini 交回的成果
    def saving(self, name) -> bool:
        a = self.agent(name)
        if not a or a.get("role") != "pm" or a.get("operator"):  # Gemini 接手中不花 Claude 用量
            return False
        import usage  # usage 引用本模組，這裡才引用
        return usage.saving()

    @staticmethod
    def critical(m) -> bool:
        """節省模式下仍要送給 pm 的信。成員與系統的 info（回報、解鎖、叫醒通知…）先排著。"""
        return m["from"] == OWNER or m["from"] in EXTERNAL or m["type"] in NEEDS_REPLY

    def attention(self, name, msgs) -> list:
        """現在要拿給這位成員看的信：節省模式的 pm 只留要處理的，其他人原樣。沒給的信保持未讀，重置後照常送。"""
        return [m for m in msgs if self.critical(m)] if self.saving(name) else list(msgs)

    def wake_mail(self, name) -> list:
        """有值得叫醒的未讀信時，回傳全部未讀信（排著的 info 一起列出）；只有 info 就回傳空清單。
        節省模式的 pm 只回傳要處理的那幾封。"""
        new = self.inbox(name, unread_only=True)
        if self.saving(name):
            return self.attention(name, new)
        return new if any(self.wakes(m) for m in new) else []

    def usage_notice(self, window, pct, reset, line) -> None:
        """某個額度到某條線時寄屋主一封（每個窗口每條線一次）。要在 transaction 裡呼叫。"""
        import usage
        key, field = int(reset), "usageNotified" if window == "five_hour" else "usageNotifiedWeek"
        seen = self.team.get(field) or {}
        if seen.get("reset") == key and seen.get("level", 0) >= line:
            return
        self.team[field] = {"reset": key, "level": line}
        self.touch("team")
        stop, pm_stop = usage.lines(window), usage.lines(window, "pm")
        if len(pm_stop) > 1 and line >= pm_stop[-1]:
            body = "pm 的停工線：寫交接、停下，重置後小屋自動叫醒。"
        elif len(stop) > 1 and line >= stop[-1]:
            body = (f"pm 以外的成員：寫交接、停下（重置後自動叫醒）。pm 改成節省模式：照常處理您的信與要回覆的信，"
                    f"不叫醒 Claude 成員，急的或適合的工作改叫 Gemini；到 {pm_stop[-1]:.0f}% 才停。")
        else:
            body = "正在跑的成員會收到提醒。這級只是提醒，大家照常工作。"
        at = time.strftime("%H:%M" if window == "five_hour" else "%m/%d %H:%M", time.localtime(key))
        self.send(SYSTEM, OWNER, "info", f"⏳ {usage.LABELS[window]}用量已到 {pct:.0f}%（{at} 重置）", body)

    def claim_mail(self, mid, name) -> dict:
        """：寄給整個角色（@role）的信由一位成員認領，同角色的其他人信箱就不再列出，避免重複接工。
        在檔案鎖裡執行，所以兩人同時認領只會有一人成功。"""
        m = self.message(mid)
        if not (m["to"].startswith("@") and self.addressed(m, name)):
            raise HubError(f"#{mid} 不是寄給你所屬角色（@角色）的信，不需要認領")
        if m.get("claimedBy") and m["claimedBy"] != name:
            raise HubError(f"#{mid} 已由 {self.who(m['claimedBy'])} 認領（{short_time(m.get('claimedAt'))}），你不用處理")
        if m["resolved"] and m["type"] in NEEDS_REPLY:
            raise HubError(f"#{mid} 已經結案（{self.who(m.get('resolvedBy'))}）")
        if m.get("claimedBy") != name:
            m.update(claimedBy=name, claimedAt=now_iso())
            self.log(f"{self.who(name)} 認領 #{mid}：{m['subject']}")
        self.mark_read(name, [m])
        self.touch("msgs")
        return m

    def mark_read(self, name, messages):
        for m in messages:
            if name not in m["readBy"]:
                m["readBy"].append(name)
                self.touch("msgs")

    def resolve(self, mid, by) -> dict:
        m = self.message(mid)
        if not m["resolved"]:
            m.update(resolved=True, resolvedBy=by, resolvedAt=now_iso())
            if by not in m["readBy"]:
                m["readBy"].append(by)
            self.touch("msgs")
        if by == OWNER and m["to"] == OWNER and not m.get("handledAt"):
            m["handledAt"] = now_iso()
            self.touch("msgs")
        return m

    def withdraw(self, mid, by, note="") -> dict:
        """：寄件者撤回自己寄出、已經不需要回答的信（結案並記下 withdrawnAt／withdrawnNote）。"""
        m = self.message(mid)
        if m["from"] != by:
            raise HubError(f"#{mid} 不是你寄出的信，不能撤回")
        if not m["resolved"]:
            m["withdrawnAt"] = now_iso()
            if note:
                m["withdrawnNote"] = str(note)[:500]
            self.resolve(mid, by)
        return m

    def waiting_on(self, name) -> dict:
        """：name 寄出、還沒結案的提問在等誰：{"owner": [編號], "members": {收件人: [編號]}}。"""
        res = {"owner": [], "members": {}}
        for m in self.msgs["messages"]:
            if m["from"] == name and m["type"] == "question" and not m["resolved"]:
                if m["to"] == OWNER:
                    res["owner"].append(m["id"])
                else:
                    res["members"].setdefault(m["to"], []).append(m["id"])
        return res

    @staticmethod
    def owner_pending(m) -> bool:
        """寄給屋主、屋主還沒按「已處理」的信（包含 info）。需要回覆的信被結案也算處理完。"""
        return m["to"] == OWNER and m["from"] != OWNER and not m.get("handledAt") and (
            m["type"] not in NEEDS_REPLY or not m["resolved"])

    def set_handled(self, ids, done=True) -> list[int]:
        """屋主把寄給自己的信標記為已處理（done=False 改回待處理）。回傳有變動的編號。"""
        changed = []
        for m in self.msgs["messages"]:
            if m["id"] not in ids or m["to"] != OWNER:
                continue
            if done and self.owner_pending(m):
                if m["type"] in NEEDS_REPLY and not m["resolved"]:
                    m.update(resolved=True, resolvedBy=OWNER, resolvedAt=now_iso())
                m["handledAt"] = now_iso()
            elif not done and not self.owner_pending(m):
                m.pop("handledAt", None)
                if m["type"] in NEEDS_REPLY:
                    m.update(resolved=False, resolvedBy=None, resolvedAt=None)
            else:
                continue
            if OWNER not in m["readBy"]:
                m["readBy"].append(OWNER)
            changed.append(m["id"])
        if changed:
            self.touch("msgs")
        return changed

    def set_kept(self, ids, keep=True, by=OWNER) -> list[int]:
        """📌 留存：重要的信（路徑、帳號設定、規範…）標記後不會被過時清理刪掉，面板有「留存」分類。
        keep=False 取消留存。回傳有變動的編號。"""
        changed = []
        for m in self.msgs["messages"]:
            if m["id"] not in ids or bool(m.get("keptAt")) == keep:
                continue
            if keep:
                m["keptAt"], m["keptBy"] = now_iso(), by
            else:
                m.pop("keptAt", None); m.pop("keptBy", None)
            changed.append(m["id"])
        if changed:
            self.touch("msgs")
        return changed

    def reply(self, frm, mid, body, mtype="info", keep_open=False, images=None) -> dict | None:
        orig = self.message(mid)
        if frm != OWNER and not self.addressed(orig, frm) and orig["from"] != frm:
            raise HubError(f"#{mid} 不是寄給你的訊息")
        if (orig["to"].startswith("@") and frm != OWNER and self.addressed(orig, frm)
                and (not orig["resolved"] or orig.get("claimedBy") not in (None, frm))):
            self.claim_mail(mid, frm)  #：同角色的另一位已經認領會丟錯，避免兩人都回「我來做」
        self.mark_read(frm, [orig])
        out = None
        if orig["from"] != SYSTEM and orig["from"] != frm:
            subj = orig["subject"] if orig["subject"].startswith("Re:") else f"Re: {orig['subject']}"
            out = self.send(frm, orig["from"], mtype, subj, body, task=self.live_task(orig.get("task")), reply_to=orig["id"], images=images)
        elif images:
            raise HubError("這封信不能附圖回覆（系統通知或自己寄的信）")
        if not keep_open:
            self.resolve(mid, frm)
        return out

    def auto_resolve(self, name, tid):
        """agent 對任務做出回應（提交、驗收…）時，自動結案寄給他的該任務請求。"""
        for m in self.msgs["messages"]:
            if not m["resolved"] and m.get("task") == tid and self.addressed(m, name):
                self.resolve(m["id"], name)

    @staticmethod
    def is_open(m) -> bool:
        return m["type"] in NEEDS_REPLY and not m["resolved"]

    def stale_threads(self, days: float = MSG_KEEP_DAYS) -> list[list[dict]]:
        """過時的信件串：整串都已結案、沒有留存（📌）的信、寄給屋主的信屋主都看過也處理過，而且最後一次動靜（寄出或結案）超過 days 天。"""
        by_id = {m["id"]: m for m in self.msgs["messages"]}
        def root(m):
            seen = set()
            while m.get("replyTo") in by_id and m["id"] not in seen:
                seen.add(m["id"])
                m = by_id[m["replyTo"]]
            return m["id"]
        groups: dict[int, list] = {}
        for m in self.msgs["messages"]:
            groups.setdefault(root(m), []).append(m)
        cutoff = time.time() - days * 86400
        out = []
        for ms in groups.values():
            if any(self.is_open(m) or self.owner_pending(m) or m.get("keptAt") or (m["to"] == OWNER and OWNER not in m["readBy"]) for m in ms):
                continue
            if max(max(ts(m["at"]), ts(m.get("resolvedAt"))) for m in ms) < cutoff:
                out.append(ms)
        return out

    def prune_messages(self, days: float = MSG_KEEP_DAYS, dry_run=False) -> list[int]:
        ids = sorted(m["id"] for ms in self.stale_threads(days) for m in ms)
        if ids and not dry_run:
            gone = set(ids)
            for m in self.msgs["messages"]:
                if m["id"] in gone:
                    for n in m.get("images") or []:
                        with contextlib.suppress(OSError, HubError):
                            image_file(n).unlink()
            self.msgs["messages"] = [m for m in self.msgs["messages"] if m["id"] not in gone]
            self.msgs["prunedTotal"] = int(self.msgs.get("prunedTotal") or 0) + len(ids)
            self.touch("msgs")
        return ids

    def auto_prune(self):
        """每天最多一次：寫入資料時順便刪除過時信件，讓 messages.json 不會無限變大。"""
        if time.time() - ts(self.msgs.get("prunedAt")) < 86400:
            return
        self.prune_messages()
        self.prune_attachments()
        self.msgs["prunedAt"] = now_iso()
        self.touch("msgs")

    def prune_attachments(self, max_age: float = 86400) -> int:
        """刪除沒有任何信件引用、而且超過 max_age 秒的附圖（例如貼上了卻沒寄出）。"""
        used = {n for m in self.msgs["messages"] for n in m.get("images") or []}
        n = 0
        if ATTACH_DIR.is_dir():
            for p in ATTACH_DIR.iterdir():
                with contextlib.suppress(OSError):
                    if p.is_file() and p.name not in used and time.time() - p.stat().st_mtime > max_age:
                        p.unlink()
                        n += 1
        return n

    def thread(self, mid) -> list:
        m = self.message(mid)
        while m.get("replyTo"):
            try:
                m = self.message(m["replyTo"])
            except HubError:
                break
        ids, out = {m["id"]}, [m]
        for x in self.msgs["messages"]:
            if x.get("replyTo") in ids:
                ids.add(x["id"])
                out.append(x)
        return out

    def _search_alias(self, name) -> str:
        """搜尋用的別名：成員名字（roles.json members，例如 dev-1 → 小開）與角色暱稱、id。"""
        if not isinstance(name, str):
            return ""
        if name == OWNER:
            return "owner"
        mt = re.fullmatch(r"@?([\w-]+?)(?:-(\d+))?", name)
        if not mt:
            return ""
        r = self.role(mt.group(1)) or {}
        out = [r.get("nickname", ""), r.get("id", "")]
        members = r.get("members") or []
        if mt.group(2) and 0 < int(mt.group(2)) <= len(members):
            out.append(members[int(mt.group(2)) - 1])
        return " ".join(x for x in out if x)

    def search_messages(self, q: str, limit: int = 50) -> dict:
        """信件搜尋：編號（590／）直接找那封；其他字串拆成關鍵字，全部出現在
        編號、主旨、內文、寄件人、收件人（含暱稱與角色名）或任務代號裡才算命中（不分大小寫）。
        已結案的信也搜得到。排序：主旨命中優先，再依新到舊。回傳 {exact, total, items}。"""
        q = (q or "").strip()
        ms = self.msgs["messages"]
        exact = None
        mt = re.fullmatch(r"#?\s*(\d+)", q)
        if mt:
            exact = next((m for m in ms if m["id"] == int(mt.group(1))), None)
        words = [w.lower() for w in q.split() if w]
        if not words:
            return {"exact": exact, "total": 0, "items": []}
        who_cache: dict = {}

        def who(n):
            if n not in who_cache:
                who_cache[n] = f"{n} {self.who(n)} {self._search_alias(n)}".lower()
            return who_cache[n]

        hits = []
        for m in ms:
            subj = (m.get("subject") or "").lower()
            hay = " ".join((f"#{m['id']}", subj, (m.get("body") or "").lower(), who(m["from"]), who(m["to"]), (m.get("task") or "").lower()))
            if all(w in hay for w in words):
                hits.append((all(w in subj for w in words), m["id"], m))
        hits.sort(key=lambda h: (h[0], h[1]), reverse=True)
        items = [h[2] for h in hits if not exact or h[2]["id"] != exact["id"]][:max(1, limit)]
        return {"exact": exact, "total": len(hits), "items": items}

    def format_message(self, m, viewer=None, limit=None) -> str:
        """limit：內文最多幾個字（thread／search 預設截斷，省 token；）。"""
        via = f"（via {m['via']}）" if m.get("via") else ""
        head = f"#{m['id']} [{TYPES.get(m['type'], m['type'])}] {self.who(m['from'])}{via} → {self.who(m['to'])}"
        if m.get("task"):
            head += f" · {m['task']}"
        head += f" · {short_time(m['at'])}"
        if m.get("replyTo"):
            head += f" · 回覆 #{m['replyTo']}"
        lines = [head, f"主旨：{m['subject']}"]
        body = m.get("body") or ""
        if limit and len(body) > limit:
            body = body[:limit].rstrip() + f"…（還有 {len(m['body']) - limit} 字，加 --full 看全文）"
        if body:
            lines += ["  " + ln for ln in body.splitlines()]
        for n in m.get("images") or []:
            lines.append(f"  📎 附圖：{ATTACH_REL}/{n}（用 Read 工具開啟）")
        if viewer and m["type"] in NEEDS_REPLY and not m["resolved"]:
            if m["from"] == SYSTEM:
                lines.append(f"→ 照內容處理即可；處理完或不需處理時：{HUB_CMD} --as {viewer} ack {m['id']}")
            else:
                lines.append(f"→ 需要回覆：{HUB_CMD} --as {viewer} reply {m['id']} --body \"…\"")
            if m["to"].startswith("@") and viewer != OWNER:
                lines.append(f"→ 寄給整個角色：{'已由 ' + self.who(m['claimedBy']) + ' 認領' if m.get('claimedBy') else '要接就先執行 ' + HUB_CMD + ' --as ' + viewer + ' claim ' + str(m['id']) + '（失敗代表同角色的人已經接了，不用處理；reply 也會自動認領）'}")
        return "\n".join(lines)

    # ---- 任務流程
    def is_pm(self, actor) -> bool:
        return actor == OWNER or self.role_of(actor) == "pm"

    def add_note(self, t, actor, text):
        if text and text.strip():
            via = f"・via {self.operator_of(actor)}" if self.operator_of(actor) else ""
            stamp = f"[{short_time(now_iso())} {self.who(actor)}{via}] "
            t["notes"] = ((t.get("notes") or "").rstrip() + "\n" + stamp + text.strip()).strip()
            self.touch("tasks")

    def assign(self, tid, agent_name, actor, note="", force=False) -> list[str]:
        if not self.is_pm(actor):
            raise HubError("只有屋主或任務管理（pm）可以分派任務")
        t = self.task(tid)
        a = self.require_agent(agent_name)
        warnings = []
        if t["status"] == "done":
            raise HubError(f"{t['id']} 已完成")
        if self.view(t) == "waiting":
            missing = [d for d in t["deps"] if self.task(d)["status"] != "done"]
            if not force:
                raise HubError(f"{t['id']} 的依賴尚未完成（{'、'.join(missing)}），確定要分派請加 --force")
            warnings.append(f"依賴尚未完成：{'、'.join(missing)}")
        if t.get("role") and t["role"] != a["role"]:
            warnings.append(f"建議角色是 {t['role']}，但 {agent_name} 是 {a['role']}")
        prev = t.get("assignee")
        if prev and prev != agent_name and t["status"] in ("in_progress", "blocked"):
            self.note_shift(t, prev, "reassign")  #：改派也算一次換手，看有沒有進展
        t.update(status="in_progress", assignee=agent_name, startedAt=now_iso())
        self.add_note(t, actor, f"分派給 {agent_name}" + (f"：{note}" if note else ""))
        self.log(f"{t['id']} {t['name']} 由 {self.who(actor)} 分派給 {agent_name}")
        body = self.task_card(t["id"], agent_name)
        if note:
            body += f"\n\n### 分派備註\n{note}"
        if warnings:
            body += "\n\n### 注意\n" + "\n".join(f"- {w}" for w in warnings)
        # 只有屋主或 pm 能分派：屋主在面板會被問要不要叫醒，pm 由 send → wake_notice 把提示放進 wake_hints
        self.send(actor, agent_name, "request", f"新任務：{t['id']} {t['name']}", body, task=t["id"], wake=False)
        if prev and prev != agent_name and self.agent(prev):
            self.send(actor, prev, "info", f"{t['id']} 已改派給 {agent_name}", "請停止這個任務並把進度交接給新負責人。", task=t["id"], wake=False, urgent=True)
        return warnings

    def claim(self, tid, name):
        if not self.policy().get("selfClaim"):
            raise HubError("目前規則不允許自行認領任務。請寄信給 @pm 或 owner 詢問（tasks.json 的 policy.selfClaim 可開啟）")
        t = self.task(tid)
        a = self.require_agent(name)
        if self.view(t) != "ready":
            raise HubError(f"{t['id']} 目前不是可分派狀態（{VIEW[self.view(t)]}）")
        if t.get("role") and t["role"] != a["role"]:
            raise HubError(f"{t['id']} 建議由 {t['role']} 角色負責")
        t.update(status="in_progress", assignee=name, startedAt=now_iso())
        self.add_note(t, name, "自行認領")
        self.log(f"{t['id']} 由 {name} 自行認領")
        self.send(SYSTEM, self.route("pm"), "info", f"{name} 認領了 {t['id']} {t['name']}", "", task=t["id"])

    def set_status(self, tid, new, actor, note="", auto=False, until=""):
        """auto=True 只由 verify() 在「自動驗收」模式下使用：QA 通過即暫時完成（待屋主複核）。
        new="paused"：刻意暫停，note＝原因、until＝恢復條件；不算受阻、不寄 blocker。"""
        t = self.task(tid)
        old = t["status"]
        if new not in STATUS:
            raise HubError(f"未知的狀態 {new}")
        if old == new:
            raise HubError(f"{t['id']} 已經是 {STATUS[new]}")
        if new == "paused" and old not in ("in_progress", "blocked"):
            raise HubError(f"只有進行中或受阻的任務能暫停（{t['id']} 目前是 {STATUS[old]}）")
        if new == "paused" and not (note or "").strip():
            raise HubError("暫停要寫原因：--reason \"…\"（恢復條件用 --until \"…\"）")
        assignee = actor == t.get("assignee")
        role = self.role_of(actor)
        if new == "review" and actor != OWNER and not self.handoff_fresh(t):
            raise HubError(f"提交前請先寫交接文件：{HUB_CMD} --as {actor} task handoff {t['id']} --file -"
                           f"（格式：{HUB_CMD} task handoff {t['id']} --template）")
        allowed = {
            "review": assignee or self.is_pm(actor),
            "done": actor == OWNER or auto,
            "blocked": assignee or self.is_pm(actor),
            "paused": assignee or self.is_pm(actor) or actor == OWNER,
            "in_progress": assignee or self.is_pm(actor) or role == "qa" or (old == "paused" and actor == OWNER),
            "todo": self.is_pm(actor),
        }[new]
        if not allowed:
            hint = "只有屋主能標記完成（在面板按「驗收通過」）" if new == "done" else "你沒有權限做這個變更"
            raise HubError(hint)
        t["status"] = new
        if new == "done":
            t["doneAt"] = now_iso()
        elif t.pop("provisional", None):
            note = (note + "；" if note else "") + "取消自動驗收（待複核）標記"
        if new == "todo":
            t["assignee"] = ""
        if new == "paused":
            t["pause"] = {"reason": note.strip(), "until": (until or "").strip(), "by": actor, "at": now_iso()}
            note = f"⏸ 暫停：{note.strip()}" + (f"（恢復條件：{until.strip()}）" if (until or "").strip() else "")
        else:
            t.pop("pause", None)
        self.add_note(t, actor, note)
        self.log(f"{t['id']} 狀態：{STATUS[old]} → {STATUS[new]}（{self.who(actor)}）")
        if new in ("review", "done"):
            self.auto_resolve(actor, t["id"])
        self.notify_transition(t, old, new, actor, note)

    # ---- 換手紀錄（：辨認「任務本身太大」）
    def progress_of(self, t) -> dict:
        """任務目前的進展快照：驗收項勾選數、交接文件「下一步」、負責資料夾的最後 commit 與未提交的修改。"""
        text, _ = self.read_handoff(t["id"])
        m = re.search(r"^## 下一步\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
        nxt = hashlib.sha1(re.sub(r"\s+", " ", m.group(1) if m else "").strip().encode("utf-8")).hexdigest()[:10]
        return {"ok": sum(1 for a in t.get("acceptance", []) if a.get("ok")), "next": nxt, **git_state(t.get("folder"))}

    def note_shift(self, t, who, kind) -> dict:
        """換新對話／改派／交給 Gemini 時記一筆，和上一筆比較有沒有進展。連續 STALL_LIMIT 次沒有進展 →
        寄 blocker 給 pm（任務可能過大，建議拆分），並標 tooBig 停止自動換新；pm 回覆或結案那封信就解除。"""
        snap = {"at": now_iso(), "by": who, "kind": kind, **self.progress_of(t)}
        hist = t.setdefault("shifts", [])
        prev = hist[-1] if hist else None
        if prev is None:
            snap["progress"] = None  # 第一筆沒得比，不算停滯
        else:
            snap["progress"] = bool(snap["ok"] > prev.get("ok", 0) or snap["next"] != prev.get("next")
                                or (snap.get("commit") and snap["commit"] != prev.get("commit"))
                                or (snap.get("dirty") and snap["dirty"] != prev.get("dirty")))
        t["stall"] = 0 if snap["progress"] is not False else t.get("stall", 0) + 1
        t["shiftCount"] = t.get("shiftCount", 0) + 1
        hist.append(snap)
        del hist[:-20]
        self.touch("tasks")
        if t["stall"] >= STALL_LIMIT and not self.too_big(t):
            rows = [f"- {short_time(x['at'])} {KIND_LABEL.get(x['kind'], x['kind'])}（{x['by']}）：驗收 {x['ok']}/{len(t.get('acceptance', []))}、"
                    + {None: "第一筆", True: "有進展", False: "沒有進展"}[x.get("progress")] for x in hist[-(STALL_LIMIT + 1):]]
            m = self.send(SYSTEM, self.route("pm"), "blocker", f"任務可能過大，建議拆分：{t['id']} {t['name']}",
                          f"{t['id']} 已經換手 {t['shiftCount']} 次，最近連續 {t['stall']} 次都沒有進展"
                          "（驗收項勾選數、交接文件「下一步」、負責資料夾的 commit／修改都沒變）：\n" + "\n".join(rows)
                          + f"\n\n小屋已停止 {who} 的自動換新。請拆分任務（task add／task edit）或調整做法，"
                          "處理完回覆或 ack 這封信就會解除。", task=t["id"])
            t["tooBig"] = {"at": now_iso(), "msg": m["id"]}
            self.log(f"{t['id']} 連續 {t['stall']} 次換手沒有進展，已請 pm 評估拆分（#{m['id']}）")
        return snap

    def too_big(self, t) -> dict | None:
        """任務被標成「可能過大」而且 pm 還沒處理（那封 blocker 還開著）→ 回傳標記；處理完就清掉並重新計數。"""
        tb = t.get("tooBig")
        if not tb:
            return None
        try:
            m = self.message(tb["msg"])
        except HubError:
            m = None
        if m and not m["resolved"]:
            return tb
        t.pop("tooBig", None)
        t["stall"] = 0
        self.touch("tasks")
        return None

    # ---- 交接
    def read_handoff(self, tid):
        t = self.task(tid)
        p = HANDOFF_DIR / f"{t['id']}.md"
        return (p.read_text(encoding="utf-8") if p.exists() else ""), (t.get("handoff") or {})

    def handoff_fresh(self, t) -> bool:
        h = t.get("handoff") or {}
        return bool(h.get("at")) and ts(h["at"]) >= ts(t.get("startedAt")) - 1

    def write_handoff(self, tid, actor, text):
        t = self.task(tid)
        if not (actor == t.get("assignee") or self.is_pm(actor)):
            raise HubError("只有負責人、pm 或屋主可以寫這個任務的交接文件")
        text = (text or "").strip()
        missing = [s for s in HANDOFF_REQUIRED if f"## {s}" not in text]
        if missing:
            raise HubError("交接文件缺少必填段落：" + "、".join(f"## {s}" for s in missing)
                           + f"\n格式請看：{HUB_CMD} task handoff {t['id']} --template")
        if len(text) < 120:
            raise HubError("交接文件太短，請具體寫出狀態、驗證方式與下一步")
        HANDOFF_DIR.mkdir(exist_ok=True)
        p = HANDOFF_DIR / f"{t['id']}.md"
        if p.exists():  # 保留舊版
            hist = HANDOFF_DIR / "history"
            hist.mkdir(exist_ok=True)
            stamp = (t.get("handoff") or {}).get("at", now_iso()).replace(":", "").replace("-", "")[:15]
            shutil.copyfile(p, hist / f"{t['id']}-{stamp}.md")
        tmp = p.with_suffix(".tmp")
        tmp.write_text(text + "\n", encoding="utf-8")
        os.replace(tmp, p)
        t["handoff"] = {"by": actor, "at": now_iso()}
        self.touch("tasks")
        self.log(f"{t['id']} 交接文件更新（{self.who(actor)}）")

    def verify(self, tid, actor, passed, note="", checks=None):
        t = self.task(tid)
        peer = self.policy().get("peerReview") and self.agent(actor) and actor != t.get("assignee")
        if not (self.role_of(actor) == "qa" or actor == OWNER or peer):
            raise HubError("只有測試驗收（qa）或屋主可以驗收" +
                           ("（互相驗收模式下，不能驗收自己的任務）" if self.policy().get("peerReview") else ""))
        if t["status"] != "review":
            raise HubError(f"{t['id']} 目前不是待驗收狀態")
        acc = t.get("acceptance", [])
        if checks == "all":
            idx = range(len(acc))
        else:
            idx = [int(i) - 1 for i in (checks or [])]
        for i in idx:
            if not 0 <= i < len(acc):
                raise HubError(f"驗收項目編號 {i + 1} 不存在（共 {len(acc)} 項）")
            acc[i]["ok"] = True
        t["qa"] = {"by": actor, "at": now_iso(), "passed": bool(passed)}
        self.touch("tasks")
        self.auto_resolve(actor, t["id"])
        if passed:
            left = [a["text"] for a in acc if not a.get("ok")]
            self.add_note(t, actor, "QA 驗收通過" + (f"：{note}" if note else ""))
            self.log(f"{t['id']} QA 驗收通過（{self.who(actor)}）")
            body = (note or "") + ("\n\n尚未勾選（需屋主人工確認）：\n" + "\n".join(f"- {x}" for x in left) if left else "")
            if self.policy().get("autoAccept") and actor != OWNER:
                # 自動驗收模式：QA 通過就暫時完成，讓下游解鎖；屋主之後用 task confirm 複核
                t["provisional"] = {"by": actor, "at": now_iso(), "unchecked": left}
                self.set_status(t["id"], "done", actor, "自動驗收（QA 通過）：暫時完成，待屋主複核", auto=True)
                self.send(actor, OWNER, "info", f"自動驗收：{t['id']} {t['name']} 已暫時完成，待您複核",
                          body.strip() + f"\n\n下游已解鎖。複核：在面板查看後執行 {HUB_CMD} --as owner task confirm {t['id']}"
                          f"（有問題就請 pm 退回）。", task=t["id"])
                return
            self.send(actor, OWNER, "request", f"QA 驗收通過，請最終確認：{t['id']} {t['name']}",
                      body.strip() + "\n\n請在 TaskHub 面板按「驗收通過」。", task=t["id"])
        else:
            self.set_status(t["id"], "in_progress", actor, f"QA 驗收未通過：{note}")

    def notify_transition(self, t, old, new, actor, note=""):
        tid, label = t["id"], f"{t['id']} {t['name']}"
        if old == "review":  # 不管是誰驗收的，請驗收的請求都結束了
            for m in self.msgs["messages"]:
                if not m["resolved"] and m.get("task") == tid and m["from"] == SYSTEM and m["subject"].startswith("請驗收："):
                    self.resolve(m["id"], actor)
        if new == "review":
            acc = "\n".join(f"{i + 1}. {'[x]' if a.get('ok') else '[ ]'} {a['text']}" for i, a in enumerate(t.get("acceptance", [])))
            body = (f"{self.who(actor)} 已提交 {label}。\n\n驗收標準：\n{acc}\n\n最近的回報：\n{(t.get('notes') or '')[-1200:]}\n\n"
                    f"驗收後執行：{HUB_CMD} --as <你的名字> task verify {tid} --pass --check all --notes \"…\"\n"
                    f"未通過：{HUB_CMD} --as <你的名字> task verify {tid} --fail --notes \"原因\"")
            hint = self.wake_hint("qa", "來驗收")
            if self.agents_of("qa"):  # 在休息也放進 QA 的信箱，另外通知 pm／屋主叫醒
                m = self.send(SYSTEM, "@qa", "request", f"請驗收：{label}", body, task=tid)
                self.wake_notice(actor, m, hint, f"{label} 等待驗收，但測試驗收正在休息",
                                 f"#{m['id']} 請驗收的信已經放在他的信箱（屋主也可以在面板自己驗收）。")
            else:
                self.send(SYSTEM, OWNER, "request", f"請驗收：{label}",
                          (hint + "（或由你自己驗收）\n\n" if hint else "") + body, task=tid)
            if self.active_of("pm"):
                self.send(SYSTEM, "@pm", "info", f"{label} 已提交驗收", note, task=tid)
        elif new == "done":
            for m in self.msgs["messages"]:  # 任務完成：結案所有跟它有關的系統請求
                if not m["resolved"] and m.get("task") == tid and m["from"] == SYSTEM:
                    self.resolve(m["id"], actor)
            unlocked = [c for c in self.children(tid) if self.view(c) == "ready"]
            if t.get("assignee") and self.agent(t["assignee"]):
                self.send(SYSTEM, t["assignee"], "info", f"✔ {label} 驗收通過", "辛苦了！可以休息，等待下一個任務。", task=tid)
            lines = [f"- {c['id']} {c['name']}（建議角色：{c.get('role') or '未定'}）" for c in unlocked]
            if self.route("pm") == OWNER and unlocked:  # 沒有 pm 醒著：由屋主分派，附上要叫醒的角色
                hints = {self.wake_hint(c.get("role"), f"做 {c['id']}") for c in unlocked if c.get("role")}
                lines += ["", "分派後要叫醒的人："] + sorted(h for h in hints if h)
            self.send(SYSTEM, self.route("pm"), "info",
                      f"{label} 已完成" + (f"，解鎖 {'、'.join(c['id'] for c in unlocked)}" if unlocked else ""),
                      "\n".join(lines), task=tid, urgent=True)
            if self.role("docs"):  # 不急，排進文件管理的信箱，醒來時處理
                self.send(SYSTEM, "@docs", "request", f"文件同步：{label} 已完成",
                          f"請在設計文件記錄 {tid} 的完成狀態，並確認 {t.get('folder', '')} 的 README 已列入文件索引。", task=tid)
        elif new == "paused":  #：刻意暫停，不寄 blocker；從受阻改暫停時，結案系統寄給 pm 的受阻信
            for m in self.msgs["messages"]:
                if not m["resolved"] and m.get("task") == tid and m["from"] == SYSTEM and m["type"] == "blocker":
                    self.resolve(m["id"], actor)
            if not self.is_pm(actor) and self.active_of("pm"):
                p = t.get("pause") or {}
                self.send(SYSTEM, "@pm", "info", f"⏸ 暫停：{label}",
                          f"{self.who(actor)} 暫停 {tid}：{p.get('reason', '')}" + (f"\n恢復條件：{p['until']}" if p.get("until") else ""), task=tid)
        elif old == "paused" and new == "in_progress":
            if t.get("assignee") and actor != t["assignee"] and self.agent(t["assignee"]):
                self.send(SYSTEM, t["assignee"], "request", f"▶ 恢復：{label}",
                          f"{self.who(actor)} 把 {tid} 從暫停恢復成進行中" + (f"：{note}" if note else "") + "。請讀交接文件，從「下一步」繼續。", task=tid)
        elif new == "blocked":
            hint = self.wake_hint("pm", "來協調")
            self.send(SYSTEM, self.route("pm"), "blocker", f"受阻：{label}",
                      f"{self.who(actor)} 回報受阻：\n{note}" + (f"\n\n{hint}（或由你直接處理）" if hint else ""), task=tid)
        elif old == "review" and new == "in_progress" and t.get("assignee") and self.agent(t["assignee"]):
            m = self.send(SYSTEM, t["assignee"], "request", f"驗收退回：{label}", f"{self.who(actor)} 退回：\n{note}", task=tid)
            if actor != OWNER:
                self.wake_notice(actor, m, self.wake_hint(self.role_of(t["assignee"]), "修正", name=t["assignee"]),
                                 f"{label} 被退回，但 {t['assignee']} 正在休息", f"#{m['id']} 退回的信已經放在他的信箱。")

    def apply_owner_edit(self, new_db):
        """面板以 PUT 整份 tasks.json 時：比對狀態與負責人變化，觸發與 CLI 相同的通知。"""
        old = {t["id"]: dict(t) for t in self.tasks}
        if "policy" not in new_db and self.tasks_db.get("policy"):
            new_db["policy"] = self.tasks_db["policy"]  # 匯入舊檔時不要蓋掉自動驗收等規則
        for k in ("edits", "editNext"):  # 內容修改紀錄不被面板整份存檔或匯入蓋掉
            new_db.pop(k, None)
            if k in self.tasks_db:
                new_db[k] = self.tasks_db[k]
        self.tasks_db = new_db
        self.tasks_db.setdefault("history", [])
        self.touch("tasks")
        for t in self.tasks:
            o = old.get(t["id"])
            if not o:
                continue
            if o["status"] != t["status"]:
                if t["status"] == "paused" and not t.get("pause"):
                    t["pause"] = {"reason": "屋主在面板設成暫停", "until": "", "by": OWNER, "at": now_iso()}
                elif t["status"] != "paused":
                    t.pop("pause", None)
                if o["status"] == "done" and t.pop("provisional", None):
                    self.add_note(t, OWNER, "屋主退回自動驗收的任務（取消待複核標記）")
                if t["status"] in ("review", "done"):
                    self.auto_resolve(OWNER, t["id"])
                self.notify_transition(t, o["status"], t["status"], OWNER)
            if t.get("assignee") and t.get("assignee") != o.get("assignee") and t["status"] == "in_progress" and self.agent(t["assignee"]):
                self.send(OWNER, t["assignee"], "request", f"新任務：{t['id']} {t['name']}", self.task_card(t["id"], t["assignee"]), task=t["id"])

    # ---- 任務單
    def task_card(self, tid, agent_name=None) -> str:
        t = self.task(tid)
        me = agent_name or "<你的名字>"
        deps = "；".join(f"{d} {self.task(d)['name']}（{self.task(d).get('folder', '')}）" for d in t.get("deps", [])) or "無"
        collab = "、".join(t.get("collab", [])) or "無"
        lines = [
            f"## 任務：{t['id']} {t['name']}",
            f"- 目標：{t.get('desc', '')}",
            f"- 範圍（要做）：{t.get('scope', '')}",
            f"- 非範圍（不要做）：{t.get('outOfScope', '')}",
            f"- 模組資料夾：{t.get('folder', '')}",
            f"- 相依介面（只讀，不可修改）：{deps}",
            f"- 輸入與輸出契約：{t.get('contract', '')}",
            f"- 協作角色：{collab}",
            "- 驗收測試（必須通過）：",
            *[f"  - [ ] {a['text']}" for a in t.get("acceptance", [])],
            "- 完成定義：測試通過、無編譯警告、附 README 說明用法",
            "- 回報格式：做了什麼、沒做什麼、遇到的問題、建議的下一步",
        ]
        if t.get("gate"):
            lines.append(f"- 注意：{t['gate']}")
        lines += [
            "",
            "### 共用規則",
            "- 只修改自己模組的資料夾；需要改別的模組或契約時，先寄信詢問，不要自行修改。",
            "- 不新增第三方套件，除非任務單明確允許。",
            "- 邏輯類別不得使用場景物件或 MonoBehaviour 單例，方便測試。",
            "- 每個公開介面都要有測試與簡短說明。",
            "",
            "### TaskHub 指令",
            f"- 開始：{HUB_CMD} --as {me} status working --doing \"{t['id']}：正在做什麼\"",
            f"- 提問：{HUB_CMD} --as {me} send --to @角色 --type question --task {t['id']} --subject \"…\" --body \"…\"",
            f"- 完成：{HUB_CMD} --as {me} task submit {t['id']} --notes \"做了什麼／沒做什麼／問題／下一步\"",
            f"- 卡住：{HUB_CMD} --as {me} task block {t['id']} --reason \"…\"",
            f"- 交接：{HUB_CMD} --as {me} task handoff {t['id']} --file -（提交前必須更新；格式用 --template 查看）",
        ]
        text, meta = self.read_handoff(t["id"])
        if text:
            lines += ["", f"### 目前的交接文件（{self.who(meta.get('by'))}，{short_time(meta.get('at'))}）",
                      "接手前請先讀完；你的工作從「下一步」開始。", "", handoff_compact(text)]
        return "\n".join(lines)

    def brief(self, name, full=False) -> str:
        a = self.require_agent(name)
        r = self.role(a["role"]) or {}
        mine = [t for t in self.tasks if t.get("assignee") == name and t["status"] != "done"]
        ready = [t for t in self.tasks if self.view(t) == "ready" and t.get("role") == a["role"]]
        inbox = self.inbox(name)
        out = [f"== TaskHub 簡報：{name}（{r.get('title', a['role'])}）=="]
        if a.get("operator"):
            out.append(f"⚠ 目前由 {a['operator']['by']} 接手（{short_time(a['operator'].get('at'))} 起）。"
                       f"接手者照 TaskHub/config/GEMINI.md 工作；要交還時：{HUB_CMD} --as {name} handback")
        out.append("我的任務：" + ("" if mine else "無"))
        out += [f"  {t['id']} {t['name']} [{pause_label(t) or STATUS[t['status']]}]　交接文件："
                + (f"{short_time(t['handoff']['at'])} 更新" if t.get("handoff") else "尚未建立")
                + (f"　換手 {t['shiftCount']} 次" if t.get("shiftCount") else "")
                + ("　⚠ 可能過大，等 pm 拆分（先不要換新）" if self.too_big(t) else "") for t in mine]
        if ready:
            out.append("我的角色可接的任務（需 pm／屋主分派）：" + "、".join(f"{t['id']} {t['name']}" for t in ready))
        out.append(f"信箱：{len(inbox)} 封待處理" if inbox else "信箱：沒有待處理信件")
        for m in inbox:
            out.append(self.format_message(m, viewer=name))
            out.append("")
        self.mark_read(name, inbox)
        others = {n: x for n, x in self.team["agents"].items() if n != name}
        awake = {n: x for n, x in others.items() if full or x.get("operator") or x.get("state") in ("working", "idle")}
        team = [f"{n}（{self.role(x['role'])['title'] if self.role(x['role']) else x['role']}）{state_label(x)}"
                + (f"・{x['operator']['by']} 接手" if x.get("operator") else "") for n, x in awake.items()]
        rest = len(others) - len(awake)
        out.append("小屋成員：" + ("、".join(team) if team else ("目前只有你" if not others else "沒有人醒著"))
                   + (f"；另有 {rest} 人休息中（brief --full 或 team 看全部）" if rest else ""))
        out.append(f"（規則細節：需要時用 {HUB_CMD} help <主題> 查，不加主題列出全部）")
        return "\n".join(out).rstrip()
