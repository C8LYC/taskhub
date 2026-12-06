"""用量自動駕駛：小屋伺服器每 30 秒呼叫一次 tick()。

(a) 預設關閉（：pm 固定用 Claude）。設定了 autoGeminiAt 與 autoGeminiRoles 才會在 5 小時用量到那條線時，
    把指定角色的成員（回合結束後）自動交給 Gemini 接手，並在 Antigravity 開對話送入開工提示。
(b) 用量重置後：因用量暫停的成員（碰到上限，或收到最後一級提醒；標記 agents.<名>.usagePause）自動叫醒。
    任一額度還在他的停工線以上（pm 以外：5 小時 90%、週 95%；pm 97%）就不叫，等重置。做法：
    在等信的寄一封信、視窗停著的用 --resume 開回原本的對話。Gemini 接手中的不動，寄信問屋主要不要收回。
 pm 節省模式（任一額度到一般停工線起）：pm_usage_hold 記 agents.<pm>.usageHold，重置後有排著的信才叫；
    到 97% 時 pm 停著沒在跑，就直接標 usagePause（不為了提醒叫醒他）。
(c) Gemini 接手期間：成員有未讀信超過 pushAfter 秒（代表 Gemini 沒在跑 wait），用 agentapi send-message
    把「有新信，請跑 inbox」推進他的 Antigravity 對話（每封只推一次）；沒有對話就開一段新的。

設定：config/autopilot.json（選用），環境變數優先：
  autoGeminiAt     TASKHUB_AUTO_GEMINI_AT     預設 0＝不自動交給 Gemini（面板「🔁 交給 Gemini」手動照常）
  autoGeminiRoles  TASKHUB_AUTO_GEMINI_ROLES  預設 []
  usageAt／usagePmAt          TASKHUB_USAGE_AT／TASKHUB_USAGE_PM_AT            5 小時：預設 [85, 90]／97（app/usage.py 讀）
  usageWeekAt／usageWeekPmAt  TASKHUB_USAGE_WEEK_AT／TASKHUB_USAGE_WEEK_PM_AT  7 天：預設 [90, 95]／97
  autoWake         TASKHUB_AUTO_WAKE          預設 true；false = 重置後不自動叫醒
  wakeRoles        TASKHUB_WAKE_ROLES         預設 ["pm"]：重置後一定叫醒；其他人要有進行中任務或待回覆的信才叫
  pushAfter        TASKHUB_GEMINI_PUSH_AFTER  預設 90（秒）
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from hubcore import (HOME, HUB_CMD, OWNER, SYSTEM, HubError, Hub, agy_path, agy_start, antigravity_targets, gemini_backend,
                     gemini_cli, gemini_conv_id, gemini_model_for, gemini_send, gemini_start, now_iso, short_time,
                     transaction, ts)
import usage

F_CFG = HOME / "config" / "autopilot.json"
DEFAULTS = {"autoGeminiAt": 0.0, "autoGeminiRoles": [], "autoWake": True, "wakeRoles": ["pm"], "pushAfter": 90,
            # Gemini 監控（app/gemini_watch.py）：用量（已用 %）到這條線就請接手中的 Gemini 收工；查詢間隔（秒）
            "geminiStopAt": 90.0, "geminiWeekStopAt": 97.0, "geminiWatchEvery": 600, "geminiWatchFast": 120}
ENV = {"autoGeminiAt": "TASKHUB_AUTO_GEMINI_AT", "autoGeminiRoles": "TASKHUB_AUTO_GEMINI_ROLES", "autoWake": "TASKHUB_AUTO_WAKE",
       "wakeRoles": "TASKHUB_WAKE_ROLES", "pushAfter": "TASKHUB_GEMINI_PUSH_AFTER",
       "geminiStopAt": "TASKHUB_GEMINI_STOP_AT", "geminiWeekStopAt": "TASKHUB_GEMINI_WEEK_STOP_AT"}
RETRY = 300          # Antigravity 連不上時，隔這麼久再試
IDLE_FRESH = 180     # idle 的成員 lastSeen 在這個秒數內＝Stop hook 真的在背景等信（每 60 秒心跳）


def settings() -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(F_CFG.read_text(encoding="utf-8-sig")) or {})
    except (OSError, ValueError, TypeError):
        pass
    for k, env in ENV.items():
        v = os.environ.get(env)
        if v is None:
            continue
        if k in ("autoGeminiRoles", "wakeRoles"):
            cfg[k] = [x.strip() for x in v.split(",") if x.strip()]
        elif k == "autoWake":
            cfg[k] = v.strip().lower() not in ("0", "false", "no", "off", "")
        else:
            try:
                cfg[k] = float(v)
            except ValueError:
                pass
    return cfg


def raw_usage() -> dict:
    """usage.json 原樣（含已過期的窗口，用來判斷「已經重置」）。"""
    try:
        from hubcore import read_json
        return read_json(usage.F_USAGE, {}) or {}
    except (OSError, ValueError):
        return {}


def pause_reset(a, now) -> float:
    """這位成員因用量暫停，要等到什麼時候（epoch）。標記沒有重置時間時，用記錄到的 5 小時窗口，再不行就暫停後 5 小時。"""
    p = a.get("usagePause") or a.get("usageHold") or {}
    r = p.get("reset")
    if r:
        return float(r)
    at = ts(p.get("at"))
    w = raw_usage().get("five_hour") or {}
    if w.get("resets_at") and at < w["resets_at"] <= at + 5 * 3600 + 300:  # 暫停時所在的那個窗口
        return float(w["resets_at"])
    return at + 5 * 3600


def needs_wake(h, name, cfg) -> bool:
    a = h.agent(name)
    if a["role"] in cfg["wakeRoles"]:
        return True
    if any(t.get("assignee") == name and t["status"] == "in_progress" for t in h.tasks):
        return True
    return any(h.wakes(m) for m in h.inbox(name))  # 還有需要回覆或值得叫醒的信（只有 info 不叫醒）


# ---------------------------------------------------------------- pm 節省模式
def pm_usage_hold(now=None) -> dict:
    """每 30 秒：節省模式中的 Claude pm 記下重置時間。到 pm 停工線而且他沒在跑（待命／休息）→ 直接標 usagePause，
    不花回合提醒；其他情況標 usageHold（重置後有排著的信才叫醒）。"""
    now = now or time.time()
    high, stop = usage.over(None, now), usage.over("pm", now)
    if not high:
        return {}
    plan = {}
    for n, a in Hub().team["agents"].items():
        if (a.get("role") != "pm" or a.get("operator") or a.get("usagePause")
                or a.get("state") not in ("working", "idle", "asleep", "limited") or now - ts(a.get("lastSeen")) >= 6 * 3600):
            continue
        if stop and a.get("state") != "working":
            plan[n] = "pause"
        elif (a.get("usageHold") or {}).get("reset") != usage.reset_of(high):
            plan[n] = "hold"
    if not plan:
        return {}
    with transaction() as h:
        for n, what in plan.items():
            a = h.agent(n)
            if not a or a.get("operator") or a.get("usagePause"):
                continue
            if what == "pause":
                a.pop("usageHold", None)
                a["usagePause"] = {"at": now_iso(), "reset": usage.reset_of(stop), "why": "idle"}
                for win, w in stop.items():
                    h.usage_notice(win, w["pct"], w["resets_at"], usage.lines(win, "pm")[-1])
            else:
                a["usageHold"] = {"at": now_iso(), "reset": usage.reset_of(high)}
            h.touch("team")
    return plan


# ---------------------------------------------------------------- (b) 重置後叫醒
def wake_after_reset(reopen, now=None) -> dict:
    """reopen(name) 由伺服器提供：關掉停住的視窗、用 --resume 開回原本的對話。回傳做了什麼（測試用）。"""
    now = now or time.time()
    cfg = settings()
    hub = Hub()
    due = [n for n, a in hub.team["agents"].items()
           if (a.get("usagePause") or a.get("usageHold")) and now >= pause_reset(a, now) + 60]
    if not due:
        return {}
    # 任一額度還在他的停工線以上就先不叫（標記留著，重置後再處理）
    held = [n for n in due if hub.agent(n).get("usagePause") and usage.over(hub.agent(n).get("role"), now)]
    due = [n for n in due if n not in held]
    week = usage.current(now).get("seven_day")
    stuck = [n for n in held if "seven_day" in usage.over(hub.agent(n).get("role"), now)]
    if stuck:
        with transaction() as h:  # 週額度快滿：每個 7 天窗口只通知一次
            if h.team.get("weekNotified") != int(week["resets_at"]):
                h.team["weekNotified"] = int(week["resets_at"])
                h.touch("team")
                h.send(SYSTEM, OWNER, "info", f"⏳ 5 小時用量已重置，但 7 天用量 {week['pct']:.0f}%，先不叫醒",
                       f"因用量暫停的成員：{'、'.join(h.who(n) for n in stuck)}。7 天額度 {short_time_epoch(week['resets_at'])} 重置後自動叫醒；"
                       "要先用剩下的額度，請到面板叫醒或在他們的視窗輸入「繼續」。")
    if not due:
        return {"week": stuck} if stuck else {}
    done = {"mail": [], "reopen": [], "ask": [], "manual": [], "skip": []}
    import proc
    with transaction() as h:
        for n in due:
            a = h.agent(n)
            if not a or not (a.get("usagePause") or a.get("usageHold")):
                continue
            paused = a.pop("usagePause", None)
            a.pop("usageHold", None)
            h.touch("team")
            if paused:
                a.pop("bg", None)
            elif a.get("operator") or not h.wake_mail(n):
                done["skip"].append(n)  #：pm 只是進過節省模式，沒有排著的信就不用叫
                if not a.get("operator"):  #：不叫醒，但留一封 info，pm 下次醒來／下次使用工具時就知道節省模式已解除
                    h.send(SYSTEM, n, "info", "⏰ 用量已重置，節省模式解除",
                           "用量已重置，pm 節省模式結束：之後的信照常送達（排著的 info 會一起列出），也可以照常叫醒其他成員。", wake=False)
                continue
            if a.get("operator"):
                done["ask"].append(n)
            elif not cfg["autoWake"] or not needs_wake(h, n, cfg):
                done["skip"].append(n)
            elif a.get("state") in ("idle", "working") and now - ts(a.get("lastSeen")) < IDLE_FRESH:
                h.send(SYSTEM, n, "info", "⏰ 用量已重置，請繼續",
                       "用量已經重置。請執行 brief 看看新信與沒做完的事，從交接文件的「下一步」繼續；沒有就待命。",
                       wake=False, urgent=True)
                done["mail"].append(n)
            elif proc.status(a.get("proc"))["kind"] in ("ok", "lost") and (a.get("proc") or {}).get("sid", a.get("sid")):
                done["reopen"].append(n)
            else:
                done["manual"].append(n)
    for n in list(done["reopen"]):
        try:
            reopen(n)
        except Exception as e:  # noqa: BLE001
            done["reopen"].remove(n)
            done["manual"].append(n)
            print(f"[用量] 開回 {n} 失敗：{e}")
    lines = []
    if done["mail"] or done["reopen"]:
        lines.append("已叫醒：" + "、".join(done["mail"] + done["reopen"]))
    if done["ask"]:
        lines.append("Gemini 接手中：" + "、".join(done["ask"]) + "。要收回給 Claude 嗎？要的話在面板成員詳情按「↩ 收回」再叫醒；"
                     "不收回就讓 Gemini 繼續（重置後 Claude 的額度可以給其他成員用）。")
    if done["manual"]:
        lines.append("沒辦法自動叫醒（視窗不是小屋開的，或已經關了）：" + "、".join(done["manual"]) + "。請到他們的視窗輸入「繼續」，或在面板叫醒。")
    if lines:
        with transaction() as h:
            h.send(SYSTEM, OWNER, "info", "⏰ 用量已重置", "\n".join(lines), wake=False)
            h.log("用量重置：" + "；".join(x.split("。")[0] for x in lines))
    return done


def short_time_epoch(t) -> str:
    return time.strftime("%m/%d %H:%M", time.localtime(t))


# ---------------------------------------------------------------- (a) 用量高時自動交給 Gemini
def _should_auto_close(a: dict) -> bool:
    """A1／C1：只關因自動交接、或暫停／收工時交給 Gemini 的 Claude 終端。"""
    op = a.get("operator") or {}
    return bool(op) and (bool(op.get("auto")) or bool(op.get("autoClose")) or bool(a.get("usagePause")))


def close_gemini_terminal(name: str, rows=None) -> dict:
    """B1：交給 Gemini 後，確認 Claude 底下無背景工作子程序才關掉舊 Claude 終端（不把 Gemini 改回 resting）。"""
    import proc
    if os.environ.get("TASKHUB_AGENT") == name:
        return {"status": "self", "bg": []}
    hub = Hub()
    a = hub.agent(name)
    if not a or not _should_auto_close(a):
        return {"status": "skip", "bg": []}
    p = a.get("proc")
    st = proc.status(p)
    if st["kind"] not in ("ok", "lost"):
        if p and st["kind"] in ("dead", "none"):
            with transaction() as h:
                b = h.agent(name)
                if b and b.get("proc") == p:
                    b.pop("proc", None)
                    b.pop("bg", None)
                    h.touch("team")
        return {"status": "no_proc", "bg": []}
    kids = proc.busy_children(p, rows=rows)
    labels = list(dict.fromkeys(k["label"] for k in kids if k.get("label")))
    if kids:
        with transaction() as h:
            b = h.agent(name)
            if b and (b.get("bg") or []) != labels:
                b["bg"] = labels
                h.touch("team")
        return {"status": "busy", "bg": labels}
    old_claude = p.get("claude")
    killed = proc.kill(p)
    with transaction() as h:
        b = h.agent(name)
        if not b or not b.get("operator"):
            return {"status": "skip", "bg": []}
        cur_p = b.get("proc") or {}
        if cur_p.get("claude") != old_claude:
            return {"status": "changed", "bg": []}
        b.pop("proc", None)
        b.pop("bg", None)
        b["operator"]["closedAt"] = now_iso()
        h.touch("team")
        h.log(f"交給 {b['operator'].get('by')} 後自動關掉 {h.who(name)} 的 Claude 終端"
              + (f"（結束 {'、'.join(killed)}）" if killed else ""))
    return {"status": "closed", "killed": killed, "bg": []}


def sync_closing(rows=None) -> dict:
    """每 30 秒檢查：更新暫停／收工中成員的背景程序狀態（B1），並在背景程序結束後自動關掉已交接的 Claude 終端。"""
    import proc
    hub = Hub()
    targets = [n for n, a in hub.team["agents"].items()
               if (a.get("operator") and _should_auto_close(a)) or hub.is_paused_or_closing(n) or a.get("bg")]
    if not targets:
        return {}
    if rows is None:
        need_rows = any(
            proc.status((hub.agent(n) or {}).get("proc"))["kind"] in ("ok", "lost")
            and proc.alive(((hub.agent(n) or {}).get("proc") or {}).get("claude"),
                           ((hub.agent(n) or {}).get("proc") or {}).get("claudeT"), "claude.exe")
            for n in targets
        )
        if need_rows:
            rows = proc._process_rows()
    out: dict = {"closed": [], "busy": {}, "cleared": []}
    for n in targets:
        a = Hub().agent(n)
        if not a:
            continue
        if a.get("operator") and _should_auto_close(a):
            res = close_gemini_terminal(n, rows=rows)
            if res["status"] == "closed":
                out["closed"].append(n)
            elif res["status"] == "busy":
                out["busy"][n] = res["bg"]
            continue
        p = a.get("proc")
        st = proc.status(p)
        if st["kind"] in ("ok", "lost"):
            kids = proc.busy_children(p, rows=rows)
            labels = list(dict.fromkeys(k["label"] for k in kids if k.get("label")))
        else:
            labels = []
        if (a.get("bg") or []) != labels:
            with transaction() as h:
                b = h.agent(n)
                if b:
                    if labels:
                        b["bg"] = labels
                    else:
                        b.pop("bg", None)
                    h.touch("team")
            if labels:
                out["busy"][n] = labels
            else:
                out["cleared"].append(n)
    return {k: v for k, v in out.items() if v}


def auto_gemini(now=None, start=None, targets=None, rows=None) -> dict:
    """start／targets 讓測試替換（預設 gemini_start、antigravity_targets）。"""
    now = now or time.time()
    cfg = settings()
    at = float(cfg["autoGeminiAt"] or 0)
    w = usage.current(now).get("five_hour")
    if at <= 0 or not w or w["pct"] < at or not gemini_cli():
        return {}
    key = int(w["resets_at"])
    hub = Hub()
    cand = [n for n, a in hub.team["agents"].items()
            if a["role"] in cfg["autoGeminiRoles"] and not a.get("operator") and a.get("autoGemini") != key
            and a.get("state") in ("idle", "asleep", "limited") and now - ts(a.get("lastSeen")) < 6 * 3600]
    if not cand:
        return {}
    ag = hub.team.get("autoGeminiState") or {}
    if ag.get("reset") == key and now < ag.get("retryAt", 0):
        return {}
    try:  #：Gemini 自己也快到上限就不交（交了也會馬上被請收工），每個窗口通知屋主一次
        import gemini_watch
        gh = gemini_watch.high(cfg=cfg, now=now)
    except Exception:  # noqa: BLE001 監控壞了不擋原本的流程
        gh = {}
    if gh:
        if ag.get("geminiHigh") != f"{key}|{gh['key']}":
            with transaction() as h:
                h.team["autoGeminiState"] = {**(h.team.get("autoGeminiState") or {}), "geminiHigh": f"{key}|{gh['key']}"}
                h.touch("team")
                h.send(SYSTEM, OWNER, "info", f"🔁 Claude 用量 {w['pct']:.0f}%，但 Gemini 也快滿了，沒有交給 Gemini",
                       f"{'、'.join(h.who(n) for n in cand)} 已經停下。Gemini {gh['why']}用量已用 {gh['pct']:.0f}%"
                       f"（{gemini_watch._hm(gh['reset'])} 重置），所以這次不自動交接；Claude {short_time_epoch(key)} 重置後小屋會自動叫醒。",
                       wake=False)
        return {"geminiHigh": cand}
    start, targets = start or gemini_start, targets or antigravity_targets
    if not os.environ.get("ANTIGRAVITY_LS_ADDRESS") and not targets():
        with transaction() as h:
            first = (h.team.get("autoGeminiState") or {}).get("reset") != key
            h.team["autoGeminiState"] = {"reset": key, "retryAt": now + RETRY}
            h.touch("team")
            if first:
                h.send(SYSTEM, OWNER, "info", f"🔁 用量 {w['pct']:.0f}%：要交給 Gemini，但 Antigravity 沒開",
                       f"{'、'.join(h.who(n) for n in cand)} 已經停下，本來要自動交給 Gemini 接手。請開 Antigravity"
                       f"（小屋每 5 分鐘再試一次），或在面板成員詳情按「🔁 交給 Gemini」；不處理就等 {short_time_epoch(key)} 重置後自動叫醒。",
                       wake=False)
        return {"noAntigravity": cand}
    done = {"ok": [], "fail": []}
    for n in cand:
        with transaction() as h:
            a = h.agent(n)
            if a.get("operator") or a.get("state") not in ("idle", "asleep", "limited"):
                continue  # 這段時間又開始工作，或已經有人接手
            h.takeover(n, "Gemini", SYSTEM, force=True)
            a["operator"]["auto"] = True
            a["operator"]["autoClose"] = True
            a["autoGemini"] = key
            a.setdefault("usagePause", {"at": a["operator"]["at"], "reset": key})
            prompt = h.takeover_prompt(n)
        try:
            out = start(prompt, gemini_model_for(n), f"TaskHub {n}")
        except HubError as e:
            with transaction() as h:
                h.handback(n, SYSTEM)
                h.agent(n)["state"] = "asleep"
                h.send(SYSTEM, OWNER, "info", f"🔁 自動交給 Gemini 失敗：{n}",
                       f"用量 {w['pct']:.0f}%，{h.who(n)} 已經停下，但開 Gemini 對話失敗：{e}\n"
                       f"可以在面板成員詳情按「🔁 交給 Gemini」再試，或等 {short_time_epoch(key)} 重置後自動叫醒。", wake=False)
            done["fail"].append(n)
            continue
        with transaction() as h:
            op = h.agent(n).get("operator") or {}
            op["conv"] = gemini_conv_id(out)
            h.touch("team")
        close_res = close_gemini_terminal(n, rows=rows)
        extra = (
            "並已安全關掉原 Claude 終端。" if close_res.get("status") == "closed"
            else f"原 Claude 終端還有背景程序（{'、'.join(close_res['bg'])}）在執行，等結束後會自動關閉。"
            if close_res.get("status") == "busy"
            else ""
        )
        with transaction() as h:
            h.send(SYSTEM, OWNER, "info", f"🔁 用量 {w['pct']:.0f}%：已自動把 {n} 交給 Gemini",
                   f"{h.who(n)} 的回合已經結束，小屋自動交給 Gemini 接手（Antigravity 對話「TaskHub {n}」）。{extra}"
                   f"他的新信會自動推給 Gemini。{short_time_epoch(key)} 重置後小屋會再問你要不要收回。", wake=False)
        done["ok"].append(n)
    return {k: v for k, v in done.items() if v}


# ---------------------------------------------------------------- (c) 把新信推給接手中的 Gemini
def push_text(name, msgs) -> str:
    heads = "\n".join(f"- #{m['id']} {m['from']}：{m['subject']}" for m in msgs[:8])
    more = f"\n（另外還有 {len(msgs) - 8} 封）" if len(msgs) > 8 else ""
    return (f"📬（TaskHub 自動通知）你接手的 {name} 有 {len(msgs)} 封新信：\n{heads}{more}\n"
            f"請在專案根目錄執行 {HUB_CMD} --as {name} inbox 讀信並處理。處理完照 TaskHub/config/GEMINI.md 的工作循環："
            f"沒事就 status idle，再執行 wait --timeout 540 等信（等信時新信會直接印出來，小屋就不用再推）。")


def live_terms(op) -> list:
    """這位接手者底下還開著的 agy 終端。"""
    import proc
    return [t for t in (op or {}).get("terms") or [] if proc.term_alive(t)]


def gemini_waiting(name, rows=None) -> bool:
    """接手者是不是正在 `hub.py --as <名> wait`（有信會立刻印出來）。查不到程序清單時當成在等（保守：不收回）。"""
    if rows is None:
        import proc
        rows = proc._process_rows()
    if rows is None:
        return True
    pat = re.compile(rf'hub\.py["\']?\s+--as\s+["\']?{re.escape(name)}["\']?\s+wait\b')
    return any(pat.search(cmd or "") for _pid, _ppid, _exe, cmd in rows)


def push_gemini_mail(now=None, send=None, start=None) -> dict:
    now = now or time.time()
    cfg = settings()
    send, start = send or gemini_send, start or gemini_start
    hub = Hub()
    jobs = []
    for n, a in hub.team["agents"].items():
        op = a.get("operator")
        if not op or op.get("by") != "Gemini" or now < op.get("pushRetryAt", 0):
            continue
        pushed = set(op.get("pushed") or [])
        fresh = [m for m in hub.wake_mail(n)  #：只有 info 信不推，等下次有正事時一起帶上
                 if m["id"] not in pushed and now - ts(m["at"]) >= cfg["pushAfter"]]
        if not any(hub.wakes(m) for m in fresh):
            fresh = []
        if fresh:
            live = bool(live_terms(op))  #：agy CLI 終端還開著
            if a.get("geminiReturn") and not op.get("conv") and not live:
                continue  #：收工中而且沒有可送的對話：不為了推信開新分頁，gemini_return 會直接收回
            jobs.append((n, op.get("conv") or "", fresh, hub.takeover_prompt(n), live))
    if not jobs or not gemini_cli():
        return {}
    done = {}
    for n, conv, fresh, prompt, live in jobs:
        text = push_text(n, fresh)
        how, err = "", ""
        try:
            if live and (not conv or gemini_backend() == "agy"):  # agy 的 send 是 --resume，一樣會多開分頁
                #：用 agy CLI 終端接手（沒有 conv id）時，送不進那個終端；以前每推一次就開一個新的 agy 分頁，
                # 變成好幾個 Gemini 同時扮演同一位成員。信已經在信箱，他的 wait 迴圈會收到，這裡只記成推過。
                how = "term"
            elif conv:
                try:
                    send(conv, text, f"TaskHub {n}")
                    how = "send"
                except HubError as e:
                    if "not found" not in str(e).lower():
                        raise
                    conv = ""  # 對話被刪掉了：開一段新的
            if not conv and how != "term":
                conv = gemini_conv_id(start(prompt + "\n\n" + text, gemini_model_for(n), f"TaskHub {n}"))
                how = "new"
        except HubError as e:
            err = str(e)
        with transaction() as h:
            op = (h.agent(n) or {}).get("operator")
            if not op:
                continue
            if err:
                op["pushRetryAt"] = now + RETRY
                h.touch("team")
                print(f"[Gemini] 推信給 {n} 失敗：{err[:200]}")
                done[n] = "fail"
                continue
            op["pushed"] = (list(op.get("pushed") or []) + [m["id"] for m in fresh])[-200:]
            op["pushedAt"] = int(now)
            op.pop("pushRetryAt", None)
            if conv:
                op["conv"] = conv
            h.touch("team")
            if how != "term":
                h.log(f"把 {len(fresh)} 封新信推給接手 {h.who(n)} 的 Gemini（{'#' + '、#'.join(str(m['id']) for m in fresh[:5])}）")
            done[n] = how
    return done


# ---------------------------------------------------------------- Gemini 收工轉回 Claude
RETURN_GRACE = 45     # 交還後先等這麼久，讓 Gemini 把最後一段回覆寫完，再關它的終端
RETURN_NAG = 1800     # 請收工這麼久還沒交還，提醒屋主一次（可以按「↩ 收回」直接收回）
RETURN_IDLE = 180     #：沒在 wait、這麼久沒有任何指令、agy 底下也沒有背景程序＝收不到收工信，小屋直接收回


def _reclaim_idle(n, a, gr, now) -> bool:
    """接手者停在提示字元或權限詢問時收不到收工信：直接收回（等於屋主按「↩ 收回」）。"""
    import proc
    if now - max(ts(gr.get("at")), ts(a.get("lastSeen"))) < RETURN_IDLE:
        return False
    rows = proc._process_rows()
    if rows is None or gemini_waiting(n, rows):
        return False
    if any(proc.busy_children(t, rows=rows, key="agy", exe="agy.exe") for t in live_terms(a.get("operator"))):
        return False
    with transaction() as h:
        b = h.agent(n)
        if not b or not b.get("operator") or not b.get("geminiReturn"):
            return False
        h.log(f"{h.who(n)} 的接手者沒在等信、{RETURN_IDLE // 60} 分鐘沒有動靜也沒有背景程序，小屋直接收回")
        b["geminiReturn"]["reclaimed"] = now_iso()
        h.handback(n, OWNER)
    return True


def gemini_return(back, now=None) -> dict:
    """屋主按「↩ 收工轉回 Claude」後（agents.<名>.geminiReturn）：等接手者 handback → 等 agy 終端底下沒有背景程序
    → 關掉 agy 終端 → back(name, resume) 叫醒 Claude（resume＝接回舊對話）。有背景程序就等，不硬關（同 B1）。"""
    import proc
    now = now or time.time()
    hub = Hub()
    todo = {n: a for n, a in hub.team["agents"].items() if a.get("geminiReturn")}
    if not todo:
        return {}
    out, rows = {}, None
    for n, a in todo.items():
        gr = a["geminiReturn"]
        if a.get("operator"):
            if _reclaim_idle(n, a, gr, now):
                out[n] = "reclaimed"
                continue
            if now - ts(gr.get("at")) > RETURN_NAG and not gr.get("nagged"):
                with transaction() as h:
                    g = (h.agent(n) or {}).get("geminiReturn")
                    if g and not g.get("nagged"):
                        g["nagged"] = now_iso()
                        h.touch("team")
                        h.send(SYSTEM, OWNER, "info", f"↩ {n} 還沒交還給 Claude",
                               f"{gr.get('by') or 'Gemini'} 收到收工請求（#{gr.get('msg')}）已經 {int((now - ts(gr.get('at'))) // 60)} 分鐘，還沒執行 handback。\n"
                               f"可以到他的 Gemini 對話叫他照信做，或在面板 {n} 的詳情按「↩ 收回」直接收回（之後小屋一樣會關終端、叫醒 Claude）。",
                               wake=False)
            out[n] = "waiting"
            continue
        if now - ts(gr.get("handbackAt")) < RETURN_GRACE:
            out[n] = "grace"
            continue
        live = [t for t in gr.get("terms") or [] if proc.term_alive(t)]
        if live and rows is None:
            rows = proc._process_rows()
        busy = []
        for t in live:
            busy += [k.get("label") or "背景程序" for k in proc.busy_children(t, rows=rows, key="agy", exe="agy.exe")]
        busy = list(dict.fromkeys(busy))
        if busy:
            if (a.get("bg") or []) != busy:
                with transaction() as h:
                    b = h.agent(n)
                    if b:
                        b["bg"] = busy
                        h.touch("team")
            out[n] = "busy"
            continue
        killed = []
        for t in live:
            killed += proc.kill_term(t)
        with transaction() as h:
            b = h.agent(n)
            if not b or not b.get("geminiReturn") or b.get("operator"):
                continue
            g = b.pop("geminiReturn")
            b.pop("bg", None)
            sid = b.get("sid") or (b.get("proc") or {}).get("sid") or ""
            if g.get("msg"):
                try:
                    h.resolve(g["msg"], OWNER)
                except HubError:
                    pass
            h.touch("team")
            if killed:
                h.log(f"{g.get('by') or 'Gemini'} 交還 {h.who(n)} 後關掉 agy 終端（結束 {'、'.join(killed)}）")
        err = ""
        try:
            back(n, sid if g.get("resume") else "")
        except Exception as e:  # noqa: BLE001
            err = str(e)
        with transaction() as h:
            how = "接回原本的對話（--resume）" if g.get("resume") and sid else "開新對話（從交接文件接續）"
            h.send(SYSTEM, OWNER, "info", f"↩ {n} 已轉回 Claude" if not err else f"↩ {n} 轉回 Claude 時叫不醒",
                   ((f"{g.get('by') or 'Gemini'} 沒在等信（停在提示字元或權限詢問），小屋直接收回 {n}；交接文件可能沒更新到最後。"
                     if g.get("reclaimed") else f"{g.get('by') or 'Gemini'} 已交還 {n}。") + (f"關掉 agy 終端 {len(killed)} 個。" if killed else "沒有記錄到要關的 agy 終端（或已經關了）。")
                    + (f"已在電腦上叫醒 Claude：{how}。" if not err else f"叫醒 Claude 失敗：{err}\n請在面板按「叫醒 {n}」。")),
                   wake=False)
        out[n] = "woke" if not err else "fail"
    return out


# ---------------------------------------------------------------- 重開接手者的 agy 終端（新的權限設定要重開才生效）
def agy_conv_for(pid) -> str:
    """從 agy 的紀錄檔找這個程序開的對話 id。找不到，或同一個紀錄檔混了兩個程序，回傳空字串。"""
    d = Path(os.environ.get("TASKHUB_AGY_LOGS") or Path.home() / ".gemini" / "antigravity-cli" / "log")
    for f in sorted(d.glob("cli-*.log"), reverse=True)[:100]:
        try:
            s = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not re.search(rf"with pid {int(pid)}\b", s):
            continue
        ids = re.findall(r"Created conversation ([0-9a-f]{8}-[0-9a-f-]{27})", s)
        return ids[-1] if ids and len(re.findall(r"with pid \d+", s)) == 1 else ""
    return ""


def restart_gemini(name, actor, conv="", start=None) -> dict:
    """關掉接手 name 的 agy 終端、用原本的對話開一個新的（只開一個）。有背景程序就拒絕。僅屋主與 pm。"""
    import proc
    hub = Hub()
    a = hub.require_agent(name)
    if actor == name or (actor != OWNER and (hub.agent(actor) or {}).get("role") != "pm"):
        raise HubError("只有屋主或 pm 能重開別人的 Gemini 終端（不能重開自己）")
    op = a.get("operator")
    if not op or op.get("by") != "Gemini":
        raise HubError(f"{name} 目前不是 Gemini 接手中")
    if start is None and not agy_path():
        raise HubError("只支援 agy CLI 終端")
    if conv and not re.fullmatch(r"[0-9a-fA-F-]{36}", conv):
        raise HubError("conversationId 格式不對")
    live = live_terms(op)
    rows = proc._process_rows() if live else []
    busy = [k.get("label") or "背景程序" for t in live for k in proc.busy_children(t, rows=rows, key="agy", exe="agy.exe")]
    if busy:
        raise HubError(f"{name} 的 agy 底下還有背景程序：{'、'.join(dict.fromkeys(busy))}。跑完再重開")
    conv = conv or op.get("agyConv") or (agy_conv_for(live[-1]["agy"]) if live else "")
    prompt = (f"（TaskHub）小屋更新了權限設定並重開你的終端，你仍在接手 {name}。先讀 TaskHub/config/GEMINI.md 的「避免卡在權限詢問」，"
              f"再執行 {HUB_CMD} --as {name} inbox，接著做原本的工作；被中斷的步驟重做。" if conv else hub.takeover_prompt(name))
    killed = []
    for t in live:
        killed += proc.kill_term(t)
    if start:
        start(prompt, model=gemini_model_for(name), title=f"TaskHub {name}", resume=conv)
    else:
        agy_start(prompt, model=gemini_model_for(name), title=f"TaskHub {name}", resume=conv, force=True)  # 舊終端剛被 kill，跳過防重複
    with transaction() as h:
        o = (h.agent(name) or {}).get("operator")
        if o:
            o["agyConv"] = conv
            h.touch("team")
        h.log(f"{h.who(actor)} 重開接手 {h.who(name)} 的 Gemini 終端（{'接回原對話' if conv else '新對話'}"
              + (f"；結束 {'、'.join(killed)}" if killed else "") + "）")
    return {"killed": killed, "conv": conv}


def tick(reopen, back=None) -> None:
    """伺服器的背景執行緒呼叫：三件事各自獨立，一件失敗不影響其他。"""
    import gemini_watch
    import permwatch
    for fn, args in ((gemini_watch.tick, ()), (permwatch.tick, ()), (push_gemini_mail, ()), (auto_gemini, ()), (sync_closing, ()),
                     (pm_usage_hold, ()), (wake_after_reset, (reopen,))) + (((gemini_return, (back,)),) if back else ()):
        try:
            fn(*args)
        except Exception as e:  # noqa: BLE001 檢查失敗不能讓伺服器掛掉，下一輪再試
            print(f"[用量自動] {fn.__name__} 失敗：{e}")
