"""Claude 用量（5 小時／7 天）紀錄與安全線。

資料來源：Claude Code 的 statusline 輸入 JSON 有 rate_limits.five_hour／seven_day 的 used_percentage 與 resets_at
（官方文件 code.claude.com/docs/en/statusline：只有 claude.ai 訂閱者、且該對話第一次 API 回應之後才有）。
hooks 的輸入沒有這些欄位，所以由 launcher 用 --settings 把 statusline 換成這支：先記錄，再執行屋主原本的 statusline。
用量是整個帳號共用的，任何一個視窗記到，所有成員的 hook 都能用。

  python usage.py statusline     （Claude Code 呼叫；stdin 是 statusline JSON）
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from hubcore import DATA, HOME, read_json, write_json  # noqa: E402

F_USAGE = DATA / "usage.json"
WINDOWS = ("five_hour", "seven_day")
SAME = 300  # resets_at 相差在這個秒數內視為同一個窗口


LABELS = {"five_hour": "5 小時", "seven_day": "7 天（週）"}
# 窗口 → (一般門檻的設定名, 環境變數, pm 停工線的設定名, 環境變數)。設定寫在 config/autopilot.json，環境變數優先。
KEYS = {"five_hour": ("usageAt", "TASKHUB_USAGE_AT", "usagePmAt", "TASKHUB_USAGE_PM_AT"),
        "seven_day": ("usageWeekAt", "TASKHUB_USAGE_WEEK_AT", "usageWeekPmAt", "TASKHUB_USAGE_WEEK_PM_AT")}
DEFAULT_AT = {"five_hour": (85.0, 90.0), "seven_day": (90.0, 95.0)}  #：週額度其他人 95% 才停
DEFAULT_PM_AT = 97.0


def _setting(key, env, default):
    v = os.environ.get(env)
    if v is None:
        try:
            v = json.loads((HOME / "config" / "autopilot.json").read_text(encoding="utf-8-sig")).get(key)
        except (OSError, ValueError, AttributeError):
            v = None
    if v is None:
        return default
    try:
        if isinstance(default, tuple):
            return tuple(sorted(float(x) for x in (v.split(",") if isinstance(v, str) else v) if str(x).strip()))
        return float(v)
    except (ValueError, TypeError):
        return default


def lines(window="five_hour", role=None) -> tuple:
    """這個窗口、這個角色的提醒門檻；最後一個是停工線（只有一個門檻時只提醒、不停工）。
    預設 5 小時 85、90，週 90、95；pm 多一個 97（一般的停工線改成節省模式，97 才停工）。"""
    at_key, at_env, pm_key, pm_env = KEYS[window]
    at = _setting(at_key, at_env, DEFAULT_AT[window])
    if role != "pm":
        return at
    pm = _setting(pm_key, pm_env, DEFAULT_PM_AT)
    return tuple(x for x in at if x < pm) + (pm,)


def current(now=None) -> dict:
    """還在有效窗口內的用量；沒有資料或已重置就不含那一項。數字是最後一次回報，可能偏低。"""
    now = now or time.time()
    try:
        d = read_json(F_USAGE, {}) or {}
    except (OSError, ValueError):
        return {}
    return {k: d[k] for k in WINDOWS if isinstance(d.get(k), dict) and d[k].get("resets_at", 0) > now}


def level(now=None, role=None, window="five_hour"):
    """（第幾級，這個窗口的資料）。0 = 還沒到安全線，或沒有資料。"""
    w = current(now).get(window)
    return (sum(1 for x in lines(window, role) if w["pct"] >= x), w) if w else (0, None)


def over(role=None, now=None) -> dict:
    """已經到這個角色停工線的窗口：{窗口: 資料}。role=None 用一般成員的線（預設 5 小時 90%、週 95%）。"""
    out = {}
    for k, w in current(now).items():
        at = lines(k, role)
        if len(at) > 1 and w["pct"] >= at[-1]:
            out[k] = w
    return out


def saving(now=None) -> bool:
    """：任一額度到一般成員的停工線起，到它重置為止＝pm 節省模式。"""
    return bool(over(None, now))


def reset_of(windows: dict) -> int:
    """這些窗口全部重置的時間（epoch）。"""
    return int(max(w["resets_at"] for w in windows.values()))


def record(payload: dict, now=None) -> bool:
    now = now or time.time()
    rl = payload.get("rate_limits")
    if not isinstance(rl, dict):
        return False
    try:
        d = read_json(F_USAGE, {}) or {}
    except (OSError, ValueError):
        d = {}
    changed = False
    for k in WINDOWS:
        try:
            pct, reset = float(rl[k]["used_percentage"]), float(rl[k]["resets_at"])
        except (TypeError, KeyError, ValueError):
            continue
        if reset <= now:
            continue
        old = d.get(k) or {}
        o_reset = old.get("resets_at", 0)
        if o_reset - reset > SAME:
            continue  # 閒置視窗帶來的舊窗口資料
        if abs(o_reset - reset) <= SAME:
            if pct <= old.get("pct", 0):
                continue
            reset = o_reset
        d[k] = {"pct": pct, "resets_at": reset, "at": int(now)}
        changed = True
    if changed:
        write_json(F_USAGE, d)
    return changed


def _bash():
    b = shutil.which("bash")
    if b and "system32" not in b.lower() and "windowsapps" not in b.lower():
        return b  # system32／WindowsApps 的 bash 是 WSL，不能用
    p = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"
    return str(p) if p.exists() else None


def passthrough(raw: bytes):
    """執行屋主原本的 statusline（~/.claude/settings.json），畫面維持原樣。"""
    cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
    try:
        sl = json.loads(cfg.read_text(encoding="utf-8-sig")).get("statusLine") or {}
    except (OSError, ValueError, AttributeError):
        return
    cmd, sh = sl.get("command"), _bash()
    if not cmd or not sh or "usage.py" in cmd:
        return
    r = subprocess.run([sh, "-c", cmd], input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
    sys.stdout.buffer.write(r.stdout)


def statusline_settings() -> str:
    """給 launcher 的 claude --settings：只換 statusline。路徑用正斜線（Claude Code 在 Windows 用 Git Bash 執行）。"""
    py, me = str(sys.executable).replace("\\", "/"), str(Path(__file__).resolve()).replace("\\", "/")
    return json.dumps({"statusLine": {"type": "command", "command": f"'{py}' '{me}' statusline"}})


def main():
    raw = sys.stdin.buffer.read()
    try:
        record(json.loads(raw.decode("utf-8", "replace")))
    except Exception:  # noqa: BLE001 記錄失敗不能影響狀態列
        pass
    try:
        passthrough(raw)
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":
    main()
