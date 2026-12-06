"""TaskHub 小屋入口（TaskHub.bat 會呼叫這支）。

TaskHub.bat 只放英文：cmd 在 Windows 10 讀含中文的 UTF-8 批次檔、又在檔案裡切換 chcp 時，
會把行切錯，把中文說明當成指令執行。所以選單、提示與叫醒流程都放在這裡。

  python launcher.py                   選單
  python launcher.py open              開啟小屋面板（只有這台電腦）
  python launcher.py mobile            開啟小屋面板＋允許已配對的手機連線
  python launcher.py agent <角色> [名字]  叫醒 agent（可從 Claude App 遠端對話）
  python launcher.py agent-local <角色>  叫醒 agent（不開遠端控制）
  python launcher.py agent <角色> <名字> --resume <session id>  在新視窗接回原本的對話（面板「開回來」）
  python launcher.py help              打開說明
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import proc  # noqa: E402

APP = Path(__file__).resolve().parent
HOME = APP.parent              # TaskHub/
ROOT = HOME.parent             # 專案根目錄
PY = sys.executable
HUB = str(APP / "hub.py")



# agy（Gemini 接手，選用）的權限規則：只放行 hub.py 與唯讀 git，其餘照 agy 預設詢問。
# 想放行更多（建置腳本、唯讀查詢…）就在 allow 加規則；deny 一律 .* 開頭。
AGY_SETTINGS = {
    "permissions": {
        "allow": [
            "command(python TaskHub/app/hub.py)",
            r"command(regex:^[ \t]*python3?[ \t]+TaskHub[/\\]app[/\\]hub\.py(?:[ \t]+[^;&|<>`$(){}\r\n]+)*[ \t]*$)",
            "command(git status)",
            "command(git diff)",
            "command(git log)",
        ],
        "deny": [
            "command(regex:.*\\brm\\s+-(rf|fr)\\b.*)",
            "command(regex:.*[Rr]emove-[Ii]tem.*)",
            "command(regex:.*\\bgit\\s+push\\b.*)",
            "command(regex:.*\\bgit\\s+reset\\s+--hard\\b.*)",
        ],
    }
}
# agy 直接寫文件不詢問的資料夾（write_file 規則只認相對專案根目錄的資料夾或單一檔案）
DOC_DIRS = ("TaskHub/docs/",)
SCRIPT_DIRS = ()


def agy_doc_files(root: Path = ROOT) -> list[str]:
    """資料夾以外可以直接寫的文件：專案根目錄的 README.md。"""
    return [f for f in ("README.md",) if (root / f).is_file()]


def agy_settings(root: Path = ROOT) -> dict:
    """開 agy 時寫進 data/agy-settings.json 的內容：固定的指令規則＋目前的文件、錄影腳本寫入規則。"""
    p = AGY_SETTINGS["permissions"]
    writes = [f"write_file({x})" for x in (*DOC_DIRS, *SCRIPT_DIRS, *agy_doc_files(root))]
    return {"permissions": {"allow": p["allow"] + writes, "deny": list(p["deny"])}}

def hub(*args, capture=False):
    # capture 時不需要主控台：視窗被關掉（主控台已死）之後也能執行，例如結束時的 leave
    return subprocess.run([PY, HUB, *args], cwd=ROOT, text=True, encoding="utf-8",
                          capture_output=capture, creationflags=proc.NO_WINDOW if capture else 0)


def pause():
    try:
        input("\n按 Enter 關閉…")
    except EOFError:
        pass


def open_panel(mobile=False):
    port = os.environ.get("TASKHUB_PORT", "8765")
    threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    env = dict(os.environ, TASKHUB_LAUNCHER="1")
    try:
        while True:  # 熱更新：伺服器偵測到程式更新會以結束碼 3 結束，這裡馬上重新啟動
            rc = subprocess.run([PY, str(APP / "server.py"), *(["--mobile"] if mobile else [])], cwd=ROOT, env=env).returncode
            if rc != 3:
                break
    except KeyboardInterrupt:
        pass
    pause()


def show_help():
    p = HOME / "docs" / "README.md"
    if hasattr(os, "startfile"):
        os.startfile(str(p))  # noqa: Windows
    else:
        webbrowser.open(p.as_uri())


def _record(name, **fields):
    """直接在這個程序裡寫 team.json（不開子程序：主控台死掉後開不了 python.exe）。"""
    from hubcore import transaction
    try:
        with transaction() as h:
            a = h.agent(name)
            if not a:
                return False
            p = a.get("proc") or {}
            if fields.pop("_only_mine", False) and p.get("launcher") != os.getpid():
                return False  # 已經被「開回來」的新視窗接手了，不要蓋掉
            if fields.pop("_clear", False):
                a.pop("proc", None)
            else:
                p.update(fields)
                a["proc"] = p
            if fields.get("lostAt"):
                h.log(f"{h.who(name)} 的視窗被關掉了，但 Claude Code 還在跑（工具與 hooks 會失敗）。請到小屋面板按「開回來」或「關掉」")
            h.touch("team")
            return True
    except Exception:  # noqa: BLE001 監看失敗不能影響 agent
        return False


def _watch_console(name, claude_proc):
    """主控台（終端機視窗）死掉時記下來。只記一次；claude 結束就停。"""
    from hubcore import now_iso
    while claude_proc.poll() is None:
        time.sleep(3)
        if not proc.console_alive():
            _record(name, lostAt=now_iso(), _only_mine=True)
            return


def _on_close(name):
    """按視窗右上角 X：Windows 給 5 秒收尾，先記下「視窗已關」。"""
    if os.name != "nt":
        return None
    import ctypes
    from hubcore import now_iso

    @ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)
    def handler(event):
        if event in (2, 5, 6):  # CTRL_CLOSE / LOGOFF / SHUTDOWN
            _record(name, lostAt=now_iso(), _only_mine=True)
        return 0  # 交給下一個處理器（預設會結束程序）
    ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, True)
    return handler  # 呼叫端要保留參考，否則會被回收


def _replace_old(name):
    """ 每位成員只開一個視窗：這位成員已經有小屋開的視窗（程序還在）時，先關掉舊的，由這個視窗接手。
    小屋面板叫醒時已經問過「仍要叫醒嗎」；「開回來」「換新對話」本來就會先關。"""
    try:
        from hubcore import Hub
        old = (Hub().agent(name) or {}).get("proc")
        if not old or old.get("launcher") == os.getpid() or proc.status(old)["kind"] not in ("ok", "lost"):
            return
        print(f"{name} 已經有一個視窗開著，先把舊的關掉（每位成員只開一個視窗）…")
        proc.kill(old)
        for _ in range(20):
            if not proc.status(old).get("claude"):
                break
            time.sleep(0.25)
    except Exception as e:  # noqa: BLE001 關不掉也要能叫醒
        print(f"（關掉舊視窗失敗：{e}）")


def agent(role: str, name: str = "", remote: bool = True, resume: str = "", why: str = "") -> int:
    if not name:
        r = hub("nextname", role, capture=True)
        name = (r.stdout or "").strip()
    if not name:
        print("角色 id 不正確，請重新執行。")
        pause()
        return 1
    r = hub("join", role, "--name", name, capture=True)
    if r.returncode:
        print((r.stderr or r.stdout).strip())
        pause()
        return 1
    _replace_old(name)
    claude = shutil.which("claude")
    if not claude:
        print("找不到 claude 指令，請確認 Claude Code 已安裝並在 PATH 裡。")
        hub("--as", name, "leave", capture=True)
        pause()
        return 1
    # 從另一個 Claude Code 對話裡啟動時，會繼承 CLAUDE_CODE_CHILD_SESSION、CLAUDE_CODE_MESSAGING_SOCKET 等變數，
    # 新對話會被當成子對話，不會出現在其他對話的 ListAgents 名單上（2026-11-23 實測）。一律清掉。
    env = {k: v for k, v in os.environ.items() if not (k.startswith("CLAUDE") or k.startswith("TASKHUB_"))}
    env.update(TASKHUB_AGENT=name, TASKHUB_ROLE=role)
    if os.name == "nt":
        os.system(f"title TaskHub - {name}")
    # 終端機視窗（「跳到終端機」用）：要在 claude 改標題前找；Windows Terminal 裡用這個標題找真視窗
    hwnd = proc.terminal_hwnd(f"TaskHub - {name}")
    # --name：對話名稱＝成員名字。官方文件（cross-session-messaging）：「A session answers to the name you set with
    # the /rename command or the --name flag」，所以 pm 可以用 SendMessage 直接寄給 dev-1；也會顯示在終端機標題。
    if resume and why == "reset":
        prompt = (f"（TaskHub）你是 {name}。5 小時用量已經重置，小屋用 --resume 在新視窗接回這個對話。"
                  f"請執行 python TaskHub/app/hub.py --as {name} brief 看看新信與沒做完的事，從交接文件的「下一步」繼續；沒有就待命。")
        cmd = [claude, "--resume", resume, "--name", name, prompt]
    elif resume:
        prompt = (f"（TaskHub）你是 {name}。你原本的終端機視窗被關掉了，現在用 --resume 在新視窗接回這個對話。"
                  f"請執行 python TaskHub/app/hub.py --as {name} brief 看看有沒有新信或沒做完的事，接著做；沒有就待命。")
        cmd = [claude, "--resume", resume, "--name", name, prompt]
    else:
        prompt = (f"你是 TaskHub 小屋的 {name}。角色說明與協作規則已經在對話開頭提供。"
                  f"請先執行 python TaskHub/app/hub.py --as {name} brief 查看任務與信件，然後依照你的角色開始工作；"
                  f"如果沒有任務，就回報待命。")
        cmd = [claude, "--name", name, prompt]
    model = ""
    try:  # 依角色／任務／成員設定選模型（hubcore.Hub.model_info）；TASKHUB_CLAUDE_MODEL=none 不帶 --model
        from hubcore import Hub
        if (os.environ.get("TASKHUB_CLAUDE_MODEL") or "").strip().lower() != "none":
            model = Hub().claude_model(name)
    except Exception:  # noqa: BLE001 讀不到設定也要能叫醒（用 Claude Code 自己的預設）
        model = ""
    if model:
        cmd += ["--model", model]
    print(f"{name} " + ("回來了，正在接回原本的對話…" if resume else "醒來了，正在啟動 Claude Code…")
          + (f"（模型：{model}）" if model else ""))
    try:  # 用量安全線：狀態列先記下 5 小時用量，再顯示屋主原本的狀態列（app/usage.py）
        import usage
        cmd += ["--settings", usage.statusline_settings()]
    except Exception:  # noqa: BLE001 沒有安全線也要能叫醒
        pass
    if remote:
        print(f"遠端控制：開啟。在手機的 Claude App 或 claude.ai/code 找「TaskHub {name}」就能跟他對話。")
        cmd += ["--remote-control", f"TaskHub {name}"]
    # 視窗被關掉、主控台死掉後，claude 底下的 bash／python 會啟動失敗；這行讓它們安靜失敗，不跳「應用程式錯誤」視窗
    proc.quiet_errors()
    rc = 1
    try:
        p = subprocess.Popen(cmd, cwd=ROOT, env=env)
        me_, cl = proc.info(os.getpid()) or {}, proc.info(p.pid) or {}
        _record(name, _clear=True)
        _record(name, claude=p.pid, claudeT=cl.get("t"), launcher=os.getpid(), launcherT=me_.get("t"),
                remote=remote, at=time.strftime("%Y-%m-%dT%H:%M:%S"), hwnd=hwnd, model=model)
        keep = _on_close(name)  # noqa: F841 保留 callback 參考
        threading.Thread(target=_watch_console, args=(name, p), daemon=True).start()
        while True:
            try:
                rc = p.wait()
                break
            except KeyboardInterrupt:  # Ctrl+C 交給 claude 自己處理
                continue
    finally:
        if _record(name, _clear=True, _only_mine=True):  # 被新視窗接手時不要把人改成休息
            hub("--as", name, "leave", capture=True)
    return rc


def gemini(job_id: str) -> int:
    """用官方 agy CLI 在獨立終端機視窗啟動（或接續）Gemini 對話（由 hubcore.agy_start 呼叫）。"""
    import json
    import re
    from hubcore import DATA, agy_path
    if not job_id or not re.fullmatch(r"[A-Za-z0-9_-]+", job_id):
        print("無效的 Gemini 任務編號。")
        pause()
        return 1
    job_file = DATA / "agy-jobs" / f"{job_id}.json"
    if not job_file.is_file():
        print(f"找不到 Gemini 啟動檔：{job_file}")
        pause()
        return 1
    try:
        job = json.loads(job_file.read_text(encoding="utf-8"))
    finally:
        try:
            job_file.unlink(missing_ok=True)
        except OSError:
            pass
    exe = agy_path()
    if not exe:
        print("找不到 agy 指令，請確認 Antigravity CLI 已安裝。")
        pause()
        return 1
    title = str(job.get("title") or "TaskHub Gemini")
    model = str(job.get("model") or "")
    prompt = str(job.get("prompt") or "")
    resume = str(job.get("resume") or "")
    if os.name == "nt":
        os.system(f"title {title}")
    env = {k: v for k, v in os.environ.items() if not (k.startswith("CLAUDE") or k.startswith("ANTIGRAVITY_") or k.startswith("TASKHUB_"))}
    cmd = [exe]
    if resume:
        cmd += ["--resume", resume]
    if model:
        cmd += ["--model", model]
    mode = (os.environ.get("TASKHUB_AGY_MODE") or "auto").strip()
    if mode and mode.lower() != "none":
        cmd += ["--mode", mode]
    settings_file = DATA / "agy-settings.json"
    try:
        settings_text = json.dumps(agy_settings(ROOT), ensure_ascii=False, indent=2)
        if not (settings_file.is_file() and settings_file.read_text(encoding="utf-8") == settings_text):
            settings_file.write_text(settings_text, encoding="utf-8")
        cmd += ["--settings", str(settings_file)]
    except OSError:
        pass
    if os.environ.get("TASKHUB_AGY_REMOTE", "").strip().lower() in ("1", "true", "yes", "on"):
        cmd += ["--remote-control"]
    if prompt:
        cmd += ["-i", prompt]
    print(f"正在使用 agy CLI 啟動「{title}」" + (f"（模型：{model}）" if model else "") + "…")
    proc.quiet_errors()
    try:
        p = subprocess.Popen(cmd, cwd=ROOT, env=env)
    except OSError as e:
        print(f"啟動 agy 失敗：{e}")
        pause()
        return 1
    m = re.fullmatch(r"TaskHub ([\w\-]{1,40})", title)
    if m:
        _record_term(m.group(1), p.pid)
    while True:
        try:
            return p.wait()
        except KeyboardInterrupt:  # Ctrl+C 交給 agy 自己處理
            continue


def _record_term(name, agy_pid):
    """：把這個 agy 終端記在接手者底下（operator.terms），轉回 Claude 時小屋才關得掉它。
    只記給「目前由人接手中」的成員；死掉的舊紀錄順手清掉。"""
    from hubcore import now_iso, transaction
    me, kid = proc.info(os.getpid()), proc.info(agy_pid)
    if not me or not kid:
        return
    try:
        with transaction() as h:
            op = (h.agent(name) or {}).get("operator")
            if not op:
                return
            terms = [t for t in op.get("terms") or [] if proc.term_alive(t)]
            terms.append({"launcher": os.getpid(), "launcherT": me["t"], "agy": agy_pid, "agyT": kid["t"], "at": now_iso()})
            op["terms"] = terms[-8:]
            h.touch("team")
    except Exception:  # noqa: BLE001 記錄失敗不能影響 Gemini
        pass


def ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        return "0"


def agent_menu() -> int:
    hub("roles")
    print()
    role = ask("要叫醒哪個角色？請輸入角色 id： ")
    if not role or role == "0":
        return 0
    remote = ask("要開啟遠端控制，讓你能從 Claude App 跟他對話嗎？(Y/n)： ").lower() != "n"
    return agent(role, "", remote)


def menu() -> int:
    while True:
        print("""
  ==============================
    TaskHub 小屋
  ==============================
    1. 開啟小屋面板（只有這台電腦能看）
    2. 開啟小屋面板＋手機連線（同一個 Wi-Fi 或 Tailscale）
    3. 叫醒 agent
    4. 打開說明
    0. 離開
""")
        c = ask("請選擇： ")
        if c == "1":
            return open_panel() or 0
        if c == "2":
            return open_panel(mobile=True) or 0
        if c == "3":
            return agent_menu()
        if c == "4":
            show_help()
            return 0
        if c == "0":
            return 0


def load_port():
    """config/project.json 的 port（環境變數 TASKHUB_PORT 優先）。"""
    import json
    try:
        port = json.loads((HOME / "config" / "project.json").read_text(encoding="utf-8-sig")).get("port")
    except (OSError, ValueError, AttributeError):
        return
    if isinstance(port, int) and 1024 <= port <= 65535:
        os.environ.setdefault("TASKHUB_PORT", str(port))


def main(argv: list[str]) -> int:
    os.chdir(ROOT)
    load_port()
    cmd = argv[0].lower() if argv else ""
    if cmd == "open":
        open_panel()
    elif cmd == "mobile":
        open_panel(mobile=True)
    elif cmd in ("agent", "agent-local"):
        if len(argv) < 2:
            return agent_menu()
        rest = argv[1:]
        resume = ""
        if "--resume" in rest:  # 面板的「開回來」：接回這位成員最後一個 session
            i = rest.index("--resume")
            resume = rest[i + 1] if i + 1 < len(rest) else ""
            rest = rest[:i] + rest[i + 2:]
        why = ""
        if "--why" in rest:  # 小屋自動開回的原因（reset＝用量重置）
            i = rest.index("--why")
            why = rest[i + 1] if i + 1 < len(rest) else ""
            rest = rest[:i] + rest[i + 2:]
        return agent(rest[0], rest[1] if len(rest) > 1 else "", remote=(cmd == "agent"), resume=resume, why=why)
    elif cmd == "gemini":
        if len(argv) < 2:
            print("用法：launcher.py gemini <job_id>")
            return 1
        return gemini(argv[1])
    elif cmd == "help":
        show_help()
    else:
        return menu()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
