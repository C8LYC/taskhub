"""成員的 Claude Code 程序：記錄、偵測「孤兒 session」、結束（只用標準函式庫，只在 Windows 有作用）。

背景（2026-11-22 查證）：
- 終端機的 conhost.exe 當掉或被強制結束時，視窗消失，但裡面的程序（launcher.py、claude.exe）不會收到
  CTRL_CLOSE_EVENT，會繼續跑：手機的遠端控制還連得上，但主控台已經死了。
- 之後 claude 每次跑 hook／Bash 工具都要開 bash.exe、python.exe 這種主控台程式，它們連 DLL 初始化都過不了
  （0xc0000142），Windows 還會跳出「python.exe - 應用程式錯誤」的視窗。這發生在 Python 開始執行之前，
  hub.py 裡的 try/except 接不到。
- 解法：launcher 啟動 claude 前呼叫 SetErrorMode，錯誤模式會被子孫程序繼承，失敗就安靜地回傳錯誤碼；
  launcher 自己用 GetConsoleWindow 監看主控台，死掉就把成員記成「視窗已關」，讓面板提供「開回來／關掉」。

team.json 的 agents[name]["proc"]：
  {"claude": pid, "claudeT": 建立時間, "launcher": pid, "launcherT": 建立時間, "sid": 最後的 session id,
   "remote": bool, "at": 啟動時間, "lostAt": 主控台死掉的時間（沒有就是正常）}
建立時間用來避免 pid 被別的程序重複使用時誤判。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

WIN = os.name == "nt"
NO_WINDOW = 0x08000000 if WIN else 0   # CREATE_NO_WINDOW：子程序不需要主控台，主控台死掉也能啟動
SEM_QUIET = 0x0001 | 0x0002 | 0x8000   # FAILCRITICALERRORS | NOGPFAULTERRORBOX | NOOPENFILEERRORBOX

if WIN:
    import ctypes
    from ctypes import wintypes
    _k = ctypes.WinDLL("kernel32", use_last_error=True)
    _k.OpenProcess.restype = wintypes.HANDLE
    _k.GetConsoleWindow.restype = wintypes.HWND


def quiet_errors():
    """之後啟動的程序（含孫程序）在主控台死掉時安靜失敗，不跳錯誤視窗。"""
    if WIN:
        _k.SetErrorMode(SEM_QUIET)


def console_alive() -> bool:
    """這個程序的主控台還在嗎？（conhost 死掉後 GetConsoleWindow 會回 0、GetConsoleProcessList 失敗）"""
    if not WIN:
        return True
    if not _k.GetConsoleWindow():
        return False
    buf = (wintypes.DWORD * 4)()
    return _k.GetConsoleProcessList(buf, 4) > 0


def _open(pid):
    return _k.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION


def info(pid) -> dict | None:
    """{"exe": 小寫檔名, "t": 建立時間}；程序不存在或已結束回 None。"""
    if not WIN or not pid:
        return None
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    h = _open(pid)
    if not h:
        return None
    try:
        code = wintypes.DWORD()
        if not _k.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        _k.GetProcessTimes(h, *[ctypes.byref(t) for t in times])
        created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        exe = buf.value if _k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) else ""
        return {"exe": os.path.basename(exe).lower(), "t": created}
    finally:
        _k.CloseHandle(h)


def alive(pid, created=None, exe=None) -> bool:
    i = info(pid)
    if not i:
        return False
    if exe and i["exe"] != exe:
        return False
    return created is None or i["t"] == created


def status(p: dict | None) -> dict:
    """面板用：{"kind": ok|lost|dead|none, "claude": bool, "launcher": bool}
    lost＝視窗已經關掉（主控台死掉或 launcher 不在了），claude 還在跑；dead＝claude 已經結束。"""
    if not p or not p.get("claude"):
        return {"kind": "none"}
    c = alive(p["claude"], p.get("claudeT"), "claude.exe")
    lch = alive(p.get("launcher"), p.get("launcherT"), "python.exe")
    if not c:
        kind = "dead"
    elif p.get("lostAt") or not lch:
        kind = "lost"
    else:
        kind = "ok"
    return {"kind": kind, "claude": c, "launcher": lch, "lostAt": p.get("lostAt"), "sid": p.get("sid")}


CONSOLE_TITLE = "TaskHub Agent"  # 成員視窗的主控台設定鍵：HKCU\Console\TaskHub Agent


def console_settings() -> bool:
    """成員視窗不要「調整大小時重排文字」（LineWrap=0）。
（2026-11-28 查證）：Windows 10 conhost（10.0.19041）視窗寬度改變時會重排緩衝區，遇到被蓋掉一半的
    全形字（Claude Code 重畫中文介面時常見）會在 TextBuffer::_PrepareForDoubleByteSequence 自我中止
    （0xc0000409），整個視窗消失、claude 變成孤兒。觸發點：拉視窗、最大化、螢幕／底座配置改變、還原時尺寸被調整。
    關掉 LineWrap 後改走不重排的 ResizeTraditional，同樣的內容改寬度 180 次都不會當。
    只寫這個標題專用的子機碼，不影響屋主其他主控台視窗。"""
    if not WIN:
        return False
    try:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Console\\" + CONSOLE_TITLE) as k:
            winreg.SetValueEx(k, "LineWrap", 0, winreg.REG_DWORD, 0)
        return True
    except OSError:
        return False


if WIN:
    class _SI(ctypes.Structure):  # STARTUPINFOW
        _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                    ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                    ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                    ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD), ("lpReserved2", ctypes.c_void_p),
                    ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]

    class _PI(ctypes.Structure):
        _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                    ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


def new_console(cmdline: str, cwd: str, title: str = CONSOLE_TITLE) -> int:
    """在新的主控台視窗執行 cmdline，回傳 pid。
    用 CreateProcessW 指定 lpTitle：conhost 依「標題」讀 HKCU\\Console\\<標題> 的設定（subprocess 不能設標題，
    沒標題時是用 exe 路徑當鍵，等於改到屋主所有的 cmd 視窗）。標題之後會被 launcher／claude 改掉，不影響設定。"""
    console_settings()
    si = _SI()
    si.cb = ctypes.sizeof(_SI)
    si.lpTitle = title
    pi = _PI()
    buf = ctypes.create_unicode_buffer(cmdline)
    flags = 0x10 | 0x200 | 0x400  # CREATE_NEW_CONSOLE | CREATE_NEW_PROCESS_GROUP | CREATE_UNICODE_ENVIRONMENT
    if not _k.CreateProcessW(None, buf, None, None, False, flags, None, cwd, ctypes.byref(si), ctypes.byref(pi)):
        raise OSError(ctypes.get_last_error(), "CreateProcessW 失敗")
    _k.CloseHandle(pi.hThread)
    _k.CloseHandle(pi.hProcess)
    return int(pi.dwProcessId)


def console_hwnd() -> int:
    """這個程序所在主控台視窗的 hwnd（launcher 啟動時記下來，面板「跳到終端機」用）。"""
    return int(_k.GetConsoleWindow() or 0) if WIN else 0


# ---- Windows Terminal（屋主：成員視窗預設用新版終端機；找不到 wt 時退回 conhost）
# 2026-11-28 實測（WT 1.25.3131）：
# - wt 會自己重新解析命令列，`cmd /d /s /c ""bat" args"` 這種雙引號包法會失敗；`cmd /d /c call "bat" args` 可以（路徑有空白也行）。
# - 預設的 closeOnExit（automatic）在程序被強制結束、或結束碼不是 0 時會把分頁留著，等於又多一個空殼視窗。
#   所以用 WT 的「Fragments」擴充加一個隱藏的「TaskHub Agent」設定檔（closeOnExit: always），不動屋主自己的 settings.json。
# - `-w taskhub-<名字>` 讓每位成員一個具名視窗；WT 裡 GetConsoleWindow 是看不到的假視窗，
#   所以 launcher 改記 CASCADIA_HOSTING_WINDOW_CLASS 的真視窗（用標題找），「跳到終端機」才帶得到前面。
# - WT 用自己的 OpenConsole（新版） 的 conhost 重排當機不會發生。
WT_PROFILE = "TaskHub Agent"
WT_CLASS = "CASCADIA_HOSTING_WINDOW_CLASS"


def wt_path() -> str | None:
    """Windows Terminal 的 wt.exe；沒裝或屋主關掉（TASKHUB_TERMINAL=conhost）回 None。"""
    if not WIN or os.environ.get("TASKHUB_TERMINAL", "").lower() in ("conhost", "cmd", "classic", "off"):
        return None
    import shutil
    for p in (shutil.which("wt.exe"), os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WindowsApps\wt.exe")):
        if p and os.path.exists(p):
            return p
    return None


def wt_profile() -> bool:
    """寫入（或更新）WT Fragments 的 TaskHub Agent 設定檔。成功回 True。"""
    import json
    try:
        d = os.path.join(os.environ["LOCALAPPDATA"], "Microsoft", "Windows Terminal", "Fragments", "TaskHub")
        f = os.path.join(d, "taskhub.json")
        data = {"profiles": [{"name": WT_PROFILE, "commandline": "cmd.exe", "closeOnExit": "always", "hidden": True}]}
        text = json.dumps(data, ensure_ascii=False, indent=1)
        if not (os.path.exists(f) and open(f, encoding="utf-8").read() == text):
            os.makedirs(d, exist_ok=True)
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(text)
        return True
    except (OSError, KeyError):
        return False


def open_terminal(bat: str, args: list, cwd: str, name: str, force_conhost: bool = False) -> str:
    """開新的終端機視窗執行 `<bat> args`。有 Windows Terminal 就用它（回傳 "wt"），否則用 conhost（"conhost"）。
    args 與 name 必須是呼叫端檢查過的安全字元（不含空白、引號、分號；wt 會把 ; 當成子命令分隔）。"""
    if any(re.search(r'[\s";&|<>^%]', str(x)) for x in [*args, name]):
        raise ValueError("參數含有不允許的字元")
    wt = None if force_conhost else wt_path()
    if wt and wt_profile():
        line = (f'"{wt}" -w taskhub-{name} new-tab -p "{WT_PROFILE}" --title "TaskHub {name}" -d "{cwd}" '
                f'cmd /d /c call "{bat}" {" ".join(args)}')
        try:
            subprocess.Popen(line, cwd=cwd)
            return "wt"
        except OSError:
            pass
    #：cmd /c（launcher 結束時視窗跟著關）；：固定標題，套用 LineWrap=0
    new_console(f'cmd /d /s /c ""{bat}" {" ".join(args)}"', cwd)
    return "conhost"


def _is_wt(hwnd) -> bool:
    if not WIN or not hwnd or not _u.IsWindow(hwnd):
        return False
    cls = ctypes.create_unicode_buffer(64)
    _u.GetClassNameW(hwnd, cls, 64)
    return cls.value == WT_CLASS


def terminal_hwnd(title: str = "", wait: float = 3.0) -> int:
    """launcher 啟動時記下自己的終端機視窗。在 Windows Terminal 裡（有 WT_SESSION）用標題找 WT 的真視窗，
    找不到（標題還沒更新、或多個同名）就退回主控台 hwnd。"""
    if not WIN:
        return 0
    if os.environ.get("WT_SESSION") and title:
        import time
        end = time.time() + wait
        while True:
            found = []

            @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def cb(hw, _l):
                if _is_wt(hw):
                    buf = ctypes.create_unicode_buffer(256)
                    _u.GetWindowTextW(hw, buf, 256)
                    if buf.value == title:
                        found.append(int(hw))
                return True
            _u.EnumWindows(cb, 0)
            if len(found) == 1:
                return found[0]
            if time.time() >= end:
                break
            time.sleep(0.2)
    return console_hwnd()


if WIN:
    _u = ctypes.WinDLL("user32", use_last_error=True)
    _u.GetForegroundWindow.restype = wintypes.HWND
    _u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _u.GetWindowThreadProcessId.restype = wintypes.DWORD

    class _FLASH(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND), ("dwFlags", wintypes.DWORD),
                    ("uCount", wintypes.UINT), ("dwTimeout", wintypes.DWORD)]

    class _PE(ctypes.Structure):  # PROCESSENTRY32W
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]
    _k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE


def _parent(pid) -> int:
    snap = _k.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        return 0
    try:
        e = _PE()
        e.dwSize = ctypes.sizeof(_PE)
        ok = _k.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            if e.th32ProcessID == int(pid):
                return int(e.th32ParentProcessID)
            ok = _k.Process32NextW(snap, ctypes.byref(e))
    finally:
        _k.CloseHandle(snap)
    return 0


def _wpid(hwnd) -> int:
    pid = wintypes.DWORD()
    _u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _is_console(hwnd) -> bool:
    if not hwnd or not _u.IsWindow(hwnd):
        return False
    cls = ctypes.create_unicode_buffer(64)
    _u.GetClassNameW(hwnd, cls, 64)
    return cls.value == "ConsoleWindowClass"


def find_window(p: dict | None) -> int:
    """成員終端機視窗的 hwnd；找不到回 0。
    先用 launcher 記下的 hwnd（確認還是主控台視窗）；舊記錄沒有 hwnd 時，
    主控台視窗回報的 pid 是視窗裡第一個程序（start 開的 cmd.exe＝launcher 的父程序），用它找。
    標題不可靠：claude 會把終端機標題改成對話名稱。"""
    if not WIN or not p or not alive(p.get("launcher"), p.get("launcherT"), "python.exe"):
        return 0
    h = int(p.get("hwnd") or 0)
    if _is_console(h) or _is_wt(h):
        return h
    owners = {int(p["launcher"]), _parent(p["launcher"])} - {0}
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hw, _l):
        if _wpid(hw) in owners and _is_console(hw):
            found.append(int(hw))
            return False
        return True
    _u.EnumWindows(cb, 0)
    return found[0] if found else 0


# 在子程序裡接上對方的主控台問出真視窗（小屋伺服器自己不能 FreeConsole／AttachConsole）
_CONSOLE_PROBE = """
import ctypes, sys
from ctypes import wintypes
k, u = ctypes.WinDLL("kernel32"), ctypes.WinDLL("user32")
k.GetConsoleWindow.restype = wintypes.HWND
u.GetAncestor.restype = wintypes.HWND
u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
k.FreeConsole()
if k.AttachConsole(int(sys.argv[1])):
    h = k.GetConsoleWindow()
    if h:
        print(int(u.GetAncestor(h, 3) or h))
"""


def console_window(pid) -> int:
    """pid 這個程序所在終端機的真視窗；查不到回 0。
    conhost 直接是主控台視窗；Windows Terminal 裡 GetConsoleWindow 是假視窗，它的 root owner（GA_ROOTOWNER）
    才是 WT 視窗。不靠標題（agy、claude 都會改標題），launcher 沒記 hwnd 的舊終端也找得到。"""
    if not WIN or not pid:
        return 0
    try:
        r = subprocess.run([sys.executable, "-I", "-c", _CONSOLE_PROBE, str(int(pid))],
                           capture_output=True, timeout=10, creationflags=NO_WINDOW)
        h = int((r.stdout or b"").split()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return 0
    return h if _is_console(h) or _is_wt(h) else 0


def term_window(t: dict | None) -> int:
    """Gemini 的 agy 終端（operator.terms 的一筆）所在視窗；程序都結束或查不到回 0。只問建立時間相符的程序。"""
    for key, exe in (("launcher", "python.exe"), ("agy", "agy.exe")):
        pid = (t or {}).get(key)
        if pid and alive(pid, t.get(key + "T"), exe):
            h = console_window(pid)
            if h:
                return h
    return 0


def focus_window(hwnd: int) -> str:
    """把視窗帶到最前面。回傳 "front"（成功）、"flash"（Windows 不讓背景程序搶前景，改閃爍工作列）
    或 "gone"（視窗在切換過程中消失：通常是 conhost 還原尺寸時當掉，見 console_settings）。

    Windows 的前景鎖定：只有前景程序（或剛收到使用者輸入的程序）能呼叫 SetForegroundWindow。
    小屋伺服器是背景程序（使用者點的是瀏覽器），所以依序試：
    1. 直接 SetForegroundWindow；2. AttachThreadInput 掛到目前前景視窗的執行緒；
    3. 模擬按放一次 Alt（系統會把「最後輸入」算給我們，解除鎖定）。都失敗就 FlashWindowEx。"""
    if not WIN or not (_is_console(hwnd) or _is_wt(hwnd)):
        return ""
    if _u.IsIconic(hwnd):
        _u.ShowWindow(hwnd, 9)  # SW_RESTORE

    def ok():  # 切換是非同步的，等一下再判斷（實測立刻讀會誤判成失敗）
        import time
        for _ in range(6):
            if int(_u.GetForegroundWindow() or 0) == int(hwnd):
                return True
            time.sleep(0.05)
        return False

    if not _u.IsWindow(hwnd):
        return "gone"
    _u.SetForegroundWindow(hwnd)
    if ok():
        return "front"
    fg = _u.GetForegroundWindow()
    me = _k.GetCurrentThreadId()
    ft = _u.GetWindowThreadProcessId(fg, None) if fg else 0
    if ft and ft != me and _u.AttachThreadInput(me, ft, True):
        try:
            _u.BringWindowToTop(hwnd)
            _u.SetForegroundWindow(hwnd)
        finally:
            _u.AttachThreadInput(me, ft, False)
        if ok():
            return "front"
    _u.keybd_event(0x12, 0, 0, 0)       # VK_MENU 按下
    _u.keybd_event(0x12, 0, 0x0002, 0)  # 放開
    _u.SetForegroundWindow(hwnd)
    if ok():
        return "front"
    if not _u.IsWindow(hwnd):
        return "gone"
    f = _FLASH(ctypes.sizeof(_FLASH), hwnd, 0x3 | 0xC, 0, 0)  # FLASHW_ALL | FLASHW_TIMERNOFG：閃到使用者點它為止
    _u.FlashWindowEx(ctypes.byref(f))
    return "flash"


def kill(p: dict | None) -> list:
    """結束這位成員殘留的程序（連同底下的 bash、背景等信的 hub.py）。只殺記錄裡、建立時間相符的程序。"""
    done = []
    if not p:
        return done
    shell = agent_shell(p)  # 要在 launcher 死掉前查（之後就找不到父程序了）
    for key, exe in (("launcher", "python.exe"), ("claude", "claude.exe")):
        pid = p.get(key)
        if pid and alive(pid, p.get(key + "T"), exe):
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))], capture_output=True, creationflags=NO_WINDOW)
            done.append(f"{exe}({pid})")
    if shell and alive(*shell, "cmd.exe"):
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(shell[0])], capture_output=True, creationflags=NO_WINDOW)
        done.append(f"cmd.exe({shell[0]})")
    if done and (r := close_leftover_window(p.get("hwnd"))):
        done.append(r)
    return done


def close_leftover_window(hwnd, wait: float = 3.0) -> str:
    """：程序都結束後，這位成員記錄的終端機視窗（WT 具名視窗／conhost）若還在，等一下再送 WM_CLOSE。
    回 ""（本來就關了）、"視窗已隨之關閉"（等一下自己關了，不用補）、"補關視窗(hwnd)"（補關過）、"視窗仍在(hwnd)"（關不掉，留給人工）。
    只處理 TaskHub 登記過的視窗，而且必須是 WT／主控台視窗類別，避免 hwnd 被別的程式重用時誤關。"""
    if not WIN or not hwnd or not (_is_console(hwnd) or _is_wt(hwnd)):
        return ""
    import time
    end = time.time() + wait
    while time.time() < end:
        if not _u.IsWindow(hwnd):
            return "視窗已隨之關閉"
        time.sleep(0.2)
    _u.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
    for _ in range(10):
        time.sleep(0.2)
        if not _u.IsWindow(hwnd):
            return f"補關視窗({hwnd})"
    return f"視窗仍在({hwnd})"


def term_alive(t: dict | None) -> bool:
    """Gemini 的 agy 終端（launcher.gemini 記錄的 {launcher, launcherT, agy, agyT}）還有程序在跑。"""
    return bool(t) and (alive(t.get("launcher"), t.get("launcherT"), "python.exe")
                        or alive(t.get("agy"), t.get("agyT"), "agy.exe"))


def kill_term(t: dict | None) -> list:
    """：關掉 Gemini 的 agy 終端（launcher 連同底下的 agy）。只殺記錄裡、建立時間與執行檔相符的程序。"""
    done = []
    for key, exe in (("launcher", "python.exe"), ("agy", "agy.exe")):
        pid = (t or {}).get(key)
        if pid and alive(pid, t.get(key + "T"), exe):
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))], capture_output=True, creationflags=NO_WINDOW)
            done.append(f"{exe}({pid})")
    return done


def _cmdline(pid) -> str:
    """程序的命令列（用 PowerShell 查 WMI；查不到回空字串）。"""
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command",
                            f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
                           capture_output=True, text=True, timeout=15, creationflags=NO_WINDOW)
        return (r.stdout or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _process_rows() -> list[tuple[int, int, str, str]] | None:
    """列出目前 Windows 程序：[(pid, ppid, exe_name, cmdline)]；失敗回 None。"""
    if not WIN:
        return []
    ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
          "Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId)`t$($_.ParentProcessId)`t$($_.Name)`t$($_.CommandLine)\" }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30, creationflags=NO_WINDOW)
    except Exception:  # noqa: BLE001
        return None
    if r.returncode:
        return None
    rows = []
    for ln in (r.stdout or "").splitlines():
        f = ln.split("\t", 3)
        if len(f) == 4 and f[0].isdigit() and f[1].isdigit():
            rows.append((int(f[0]), int(f[1]), f[2], f[3]))
    return rows


_SHELLS = {"conhost.exe", "bash.exe", "sh.exe", "dash.exe", "zsh.exe"}
_SCRIPT_RE = re.compile(r'([^\s"\'\\/:;]+?\.(?:ps1|cmd|bat|py|sh|js|ts))(?=$|[\s"\';,])', re.I)


def _is_taskhub_internal(name: str, cmd: str) -> bool:
    """小屋自己的 hook／wait／statusline（含屋主原本的 statusline passthrough），不算背景工作。"""
    low_name = (name or "").lower()
    low = (cmd or "").lower()
    if "claude-statusline" in low:
        return True
    if low_name in ("python.exe", "python3.exe", "pythonw.exe"):
        if re.search(r'hub\.py["\']?(?:\s+--as\s+\S+)?\s+(hook|wait)\b', low):
            return True
        if re.search(r'usage\.py["\']?\s+statusline\b', low):
            return True
    if low_name == "cmd.exe" and "&" not in low and "|" not in low:
        if re.search(r'hub\.py["\']?(?:\s+--as\s+\S+)?\s+(hook|wait)\b', low) or re.search(r'usage\.py["\']?\s+statusline\b', low):
            return True
    return False


def label(name: str, cmd: str) -> str:
    """把子程序轉成屋主一眼看得懂的名稱（例如 build.cmd、node.exe）。"""
    for m in _SCRIPT_RE.finditer(cmd or ""):
        cand = os.path.basename(m.group(1))
        if cand:
            return cand
    return name or "背景程序"


def busy_children(p: dict | None, rows: list | None = None, key: str = "claude", exe: str = "claude.exe") -> list[dict]:
    """列出 claude.exe 底下還在跑的背景工作子孫程序（排除小屋 hook／wait、conhost、bash 外殼）。
    無記錄或 claude.exe 已結束回 []；若查詢程序失敗則回傳一筆保守占位，避免誤殺背景工作。
    key／exe：換成別的根程序（：Gemini 的 agy 終端 {"agy": pid, "agyT": t}，exe="agy.exe"）。"""
    if not WIN or not p or not p.get(key):
        return []
    if not alive(p[key], p.get(key + "T"), exe):
        return []
    if rows is None:
        rows = _process_rows()
    if rows is None:
        return [{"pid": 0, "name": "", "label": "無法確認子程序", "cmd": ""}]
    kids_map: dict[int, list[tuple[int, str, str]]] = {}
    for pid, ppid, name, cmd in rows:
        kids_map.setdefault(ppid, []).append((pid, name, cmd))
    root = int(p[key])
    queue, seen, out = [root], {root}, []
    while queue:
        cur = queue.pop(0)
        for cpid, cname, ccmd in kids_map.get(cur, ()):
            if cpid in seen:
                continue
            seen.add(cpid)
            if _is_taskhub_internal(cname, ccmd):
                continue  # hook／statusline 整棵子樹跳過
            queue.append(cpid)
            if cname.lower() in _SHELLS:
                continue
            out.append({"pid": cpid, "name": cname, "label": label(cname, ccmd), "cmd": ccmd[:200]})
    return out


def stray_shells() -> list:
    """launcher 已經結束、只剩提示字元的成員 cmd 視窗（舊版 cmd /K 留下的）：[(pid, 命令列)]。
    條件：命令列含 TaskHub.bat 與 agent，而且底下除了 conhost.exe 沒有任何子程序。"""
    rows = _process_rows()
    if not rows:
        return []
    busy = {pp for pid, pp, name, _ in rows if name.lower() != "conhost.exe"}
    out = []
    for pid, _pp, name, line in rows:
        low = line.lower()
        if name.lower() == "cmd.exe" and "taskhub.bat" in low and " agent" in low and pid not in busy:
            out.append((pid, line))
    return out


def close_stray_shells() -> list:
    out = []
    for pid, _line in stray_shells():
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, creationflags=NO_WINDOW)
        out.append(pid)
    return out


def agent_shell(p: dict | None):
    """launcher 外層「專門為這位成員開的」cmd 視窗：(pid, 建立時間)；沒有回 None。
：舊版用 `start "標題" TaskHub.bat` 叫醒，Windows 實際跑的是 `cmd /K TaskHub.bat agent …`，
    launcher 結束後視窗停在提示字元，看起來像同一個成員開了兩個終端機。關掉成員時要連它一起關。
    只認命令列含 TaskHub.bat 與 agent 的 cmd（start／小屋開的）；屋主自己開的 cmd 裡手動執行 TaskHub.bat 不會被關。"""
    if not WIN or not p or not alive(p.get("launcher"), p.get("launcherT"), "python.exe"):
        return None
    ppid = _parent(p["launcher"])
    i = info(ppid) if ppid else None
    if not i or i["exe"] != "cmd.exe":
        return None
    line = _cmdline(ppid).lower()
    if "taskhub.bat" in line and " agent" in line:
        return (ppid, i["t"])
    return None


# ---------------------------------------------------------------- 同名 Claude 對話重複
SESSIONS_DIR = os.path.join(os.path.expanduser("~"), ".claude", "sessions")
_SESS_CACHE: dict = {"at": 0.0, "rows": []}


def claude_sessions(name: str | None = None, fresh: bool = False, root: str | None = None) -> list[dict]:
    """~/.claude/sessions/*.json 裡還活著的 interactive 對話：[{pid,name,sid,status}]。name 給了就只要同名的。
    約 8 秒快取（面板每 2 秒輪詢）；fresh=True 重新掃（叫醒前用）。root 只給測試用。"""
    import json
    import time
    d = root or SESSIONS_DIR
    now = time.time()
    if root is None and not fresh and now - _SESS_CACHE["at"] < 8:
        rows = _SESS_CACHE["rows"]
    else:
        rows = []
        try:
            files = [f for f in os.listdir(d) if f.endswith(".json")]
        except OSError:
            files = []
        for f in files:
            try:
                with open(os.path.join(d, f), encoding="utf-8") as fh:
                    j = json.load(fh)
            except (OSError, ValueError):
                continue
            if not isinstance(j, dict) or j.get("kind") != "interactive" or not j.get("name") or not alive(j.get("pid"), None, "claude.exe"):
                continue
            rows.append({"pid": int(j["pid"]), "name": j["name"], "sid": j.get("sessionId"), "status": j.get("status") or ""})
        if root is None:
            _SESS_CACHE.update(at=now, rows=rows)
    return [r for r in rows if name is None or r["name"] == name]


def dupes(agents: dict, rows: list | None = None) -> dict:
    """同名而且活著的對話超過一個的成員：{name: [{pid,sid,status,registered}]}；registered＝team.json 登記的 claude pid。"""
    rows = claude_sessions() if rows is None else rows
    by: dict = {}
    for r in rows:
        if r["name"] in agents:
            by.setdefault(r["name"], []).append(r)
    out = {}
    for n, lst in by.items():
        if len(lst) > 1:
            reg = (agents[n].get("proc") or {}).get("claude")
            out[n] = [{**r, "registered": bool(reg) and int(reg) == r["pid"]} for r in lst]
    return out


def kill_dupe(name: str, pid: int, agents: dict, rows: list | None = None) -> str:
    """關掉同名重複的非登記對話：必須在 dupes 名單、不是登記的 pid、底下沒有背景子程序才關。不能關丟 ValueError。"""
    d = dupes(agents, rows).get(name) or []
    t = next((x for x in d if x["pid"] == int(pid)), None)
    if not t:
        raise ValueError(f"{name} 沒有 pid {pid} 的重複對話")
    if t["registered"]:
        raise ValueError(f"pid {pid} 是小屋登記的 {name}，不能當重複關掉")
    kids = busy_children({"claude": pid})
    if kids:
        raise ValueError(f"pid {pid} 底下還有背景程序（{'、'.join(k['label'] for k in kids)}），不關")
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))], capture_output=True, creationflags=NO_WINDOW)
    _SESS_CACHE["at"] = 0.0
    return f"已關掉 {name} 的重複對話 pid {pid}（{t['status'] or '狀態未知'}）"
