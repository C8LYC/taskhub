"""TaskHub 指令列：agent 之間收發信件、更新任務狀態，以及 Claude Code hooks 的進入點。

常用：
  python TaskHub/app/hub.py --as dev-1 brief
  python TaskHub/app/hub.py --as dev-1 inbox
  python TaskHub/app/hub.py --as dev-1 send --to @dev --type question --task T02 --subject "…" --body "…"
  python TaskHub/app/hub.py --as dev-1 reply 12 --body "…"
  python TaskHub/app/hub.py --as dev-1 task submit T03 --notes "…"
完整說明：TaskHub/config/PROTOCOL.md
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import traceback

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import permwatch  # noqa: E402
import usage  # noqa: E402
from hubcore import SYSTEM  # noqa: E402
from hubcore import (  # noqa: E402
    AGENT_STATES, CONFIG, DATA, EXTERNAL, MSG_KEEP_DAYS, gemini_cli, gemini_conv_id, gemini_start, NEEDS_REPLY, now_iso, OWNER, TYPES, VIEW, Hub, HubError, pause_label, save_image, short_time, state_label, transaction, ts,
)

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

IDLE_WAIT = int(os.environ.get("TASKHUB_IDLE_WAIT", "1500"))    # 沒事時在背景等信的秒數（不消耗 token；hook timeout 1800）；0 = 不等
from hubcore import now_iso, handoff_compact, HANDOFF_WARN, HANDOFF_INJECT  # noqa: E402
POLL = 3
# 交接提醒依 context 使用量，不依時間（屋主習慣在 40% 左右才交接，太早重讀交接文件反而浪費 token）
CTX_WINDOW = int(os.environ.get("TASKHUB_CONTEXT_WINDOW", "1000000"))  # 屋主用 1M context；用 20 萬的模型請設 200000
HANDOFF_AT = (0.40, 0.60)                                             # 上限：依序各提醒一次（每個對話）
# 換新對話：對話超過約 15 萬 token、又剛好在段落點（結束回合＝提交、寄出交接、等信前）就提醒換新。
# 依據：每輪重讀 13～19 萬的對話，新對話重讀交接只要 2～3 萬。40%／60% 保留當上限。
REFRESH_TOKENS = int(os.environ.get("TASKHUB_REFRESH_TOKENS", "150000"))
from hubcore import STALL_LIMIT  # noqa: E402
HUMAN_RECENT = 1800       # 屋主這麼久之內在這個對話打過字＝正在跟他講話，換新對話要先問屋主
HANDOFF_RECENT = 1800     # 換新對話前，交接文件要在這麼久之內更新過
LAUNCH_PROMPT = re.compile(r"hub\.py --as \S+ brief")  # 啟動器自動送的第一句話，不算屋主打字


# 背景工作完成、其他對話傳話也會觸發 UserPromptSubmit，同樣不是屋主打字
SYSTEM_PROMPT = re.compile(r"^\s*(<(task-notification|agent-message|cross-session-message|teammate-message)\b|\[SYSTEM NOTIFICATION)")


def transcript_size(transcript_path) -> int:
    try:
        return os.path.getsize(transcript_path) if transcript_path else -1
    except OSError:
        return -1


def queued_input(transcript_path, offset: int) -> bool:
    """：Stop hook 等信時，屋主在視窗打的字（或背景工作完成的通知）會被 Claude Code 排進佇列（Queued），
    要等 hook 結束才處理。佇列一有東西，Claude Code 會立刻在對話紀錄寫一行
    {"type":"queue-operation","operation":"enqueue",...}；看到 offset 之後出現這一行就該結束等信。"""
    if offset < 0:
        return False
    try:
        with open(transcript_path, "rb") as f:
            f.seek(offset)
            new = f.read()
    except OSError:
        return False
    return b'"queue-operation"' in new and b'"enqueue"' in new


def context_usage(transcript_path) -> float | None:
    """context 使用比例；讀不到就回傳 None。"""
    used = context_tokens(transcript_path)
    return None if used is None else used / max(CTX_WINDOW, used)


def refresh_marks() -> list:
    """換新提醒的門檻（token 數，由小到大）：15 萬、40%、60%。"""
    return sorted({REFRESH_TOKENS, *(int(CTX_WINDOW * x) for x in HANDOFF_AT)})


def context_tokens(transcript_path) -> int | None:
    """從對話紀錄最後一個回合的 token 用量估算目前 context 的 token 數；讀不到就回傳 None。"""
    try:
        with open(transcript_path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 400_000))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError):
        return None
    for line in reversed(lines):
        if '"usage"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("isSidechain"):
            continue
        u = (d.get("message") or {}).get("usage")
        if not isinstance(u, dict):
            continue
        return sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens",
                                                "cache_read_input_tokens", "output_tokens"))
    return None
HUB = "python TaskHub/app/hub.py"


NAG_FIELD = {"five_hour": "useNag", "seven_day": "useNagWeek"}


def due_windows(a) -> list:
    """這位成員還沒收到提醒的窗口：[(窗口, 第幾級, 用量資料)]。不寫檔。"""
    out = []
    for win, field in NAG_FIELD.items():
        lv, w = usage.level(role=(a or {}).get("role"), window=win)
        nag = (a or {}).get(field) or {}
        if lv and not (nag.get("reset") == int(w["resets_at"]) and nag.get("level", 0) >= lv):
            out.append((win, lv, w))
    return out


def usage_due(a) -> bool:
    """不寫檔的快速判斷：這位成員有沒有還沒收到的用量提醒。"""
    return bool(due_windows(a))


def usage_text(win, w) -> str:
    at = time.strftime("%H:%M" if win == "five_hour" else "%m/%d %H:%M", time.localtime(int(w["resets_at"])))
    return f"{usage.LABELS[win]}用量約 {w['pct']:.0f}%（{at} 重置）"


def usage_alert(h, name, final_only=False):
    """5 小時或 7 天用量到安全線時要給 agent 的提醒（每個窗口每一級一次）；不用提醒回傳 None。要在 transaction 裡呼叫。
    只有最後一級（pm 以外 90%、pm 97%）要求停下；前面的級數只是提醒、照常工作。
：pm 在 90%～97% 之間改成節省模式（不叫醒 Claude 成員，急的或適合的工作叫 Gemini）。
    final_only：Stop hook／待命迴圈用，前面的級數不值得多花一個回合，留給下一次工具呼叫再提醒。"""
    a = h.agent(name)
    if not a:
        return None
    role = a.get("role")
    due = []  # (窗口, 資料, 這一級的門檻, 是不是停工線)
    for win, lv, w in due_windows(a):
        at = usage.lines(win, role)
        due.append((win, w, at[lv - 1], len(at) > 1 and lv >= len(at), lv))
    if final_only:
        due = [d for d in due if d[3]]
    if not due:
        return None
    for win, w, line, _last, lv in due:
        a[NAG_FIELD[win]] = {"reset": int(w["resets_at"]), "level": lv}
        h.usage_notice(win, w["pct"], w["resets_at"], line)
    h.touch("team")
    blocked = usage.over(role)
    final = any(d[3] for d in due)
    if blocked and not final:
        return None  # 另一個額度早就到停工線、也講過了，不要再說「照常工作」
    auto = {}
    try:
        import autopilot
        auto = autopilot.settings()
    except Exception:  # noqa: BLE001
        pass
    to_gemini = bool(gemini_cli() and auto.get("autoGeminiAt") and role in auto.get("autoGeminiRoles", []))
    notes = "進行中任務與負責人、等誰回覆、待屋主決定的事、下一批要派的任務"
    if not final:
        high = usage.over()
        if role == "pm" and high:
            call = (f"- 適合 Gemini 或比較急的工作（例如不修就卡住進度的權限白名單修正）直接叫 Gemini：單次工作 "
                    f"{HUB} --as {name} gemini \"需求\"；整個交給他 {HUB} --as <成員> takeover（休息中、或因用量停下的成員可直接執行；"
                    "被拒絕代表視窗還開著，確認他沒在跑之前不要加 --force）。Gemini 改權限設定仍會跳詢問要屋主按。\n"
                    if gemini_cli() else "- 這台沒有可用的 Gemini：急事寄給 owner。\n")
            return ("⏳ TaskHub 用量提醒（pm 節省模式）：帳號的 " + "、".join(usage_text(k, v) for k, v in high.items()) + "。到重置為止：\n"
                    "- 照常處理屋主的信與對話、要回覆的信；其他 info／回報先排著不叫醒你，重置後再看。\n"
                    "- 不叫醒 Claude 成員（SendMessage、面板叫醒、task assign 後叫人都不要）。\n"
                    + call +
                    f"- 趁現在寫下交接重點（{notes}）：{HUB} --as {name} status working --doing \"…\"。\n"
                    f"- 到 {usage.lines('five_hour', role)[-1]:.0f}%（週 {usage.lines('seven_day', role)[-1]:.0f}%）小屋會通知你停下。")
        then = []
        for win, _w, _line, _last, _lv in due:
            at, stop = usage.lines(win, role), usage.lines(win)
            if role == "pm" and len(stop) > 1:
                then.append(f"{usage.LABELS[win]}到 {stop[-1]:.0f}% 改成節省模式，到 {at[-1]:.0f}% 才寫交接停下")
            else:
                then.append(f"{usage.LABELS[win]}到 {at[-1]:.0f}% 小屋會再通知你寫交接並停下")
        return ("⏳ TaskHub 用量提醒：帳號的 " + "、".join(usage_text(d[0], d[1]) for d in due) +
                "。這只是提醒，請照常工作，不要因此停下；交接文件隨時保持最新。" + "；".join(then)
                + ("（之後會自動交給 Gemini）。" if to_gemini else "。"))
    reset = usage.reset_of(blocked) if blocked else int(max(d[1]["resets_at"] for d in due if d[3]))
    a["usagePause"] = {"at": now_iso(), "reset": reset, "why": "alert"}  # 重置後小屋自動叫醒（autopilot.wake_after_reset）
    a.pop("usageHold", None)
    mine = [t for t in h.tasks if t.get("assignee") == name and t["status"] in ("in_progress", "blocked")]
    shown = blocked or {d[0]: d[1] for d in due if d[3]}
    out = ["⏳ TaskHub 用量安全線：帳號的 " + "、".join(usage_text(k, v) for k, v in shown.items()) + "。快用完了，請立刻停在安全的地方。"]
    out += [f"- 更新 {t['id']} 的交接文件：{HUB} --as {name} task handoff {t['id']} --file -（格式：--template）" for t in mine]
    what = f"（pm：{notes}）" if role == "pm" else ""
    out.append(f'- 寫下現況{what}：{HUB} --as {name} status idle --doing "做到哪、下次從哪開始"，然後結束回合；重置後再繼續。')
    out.append("- 已經更新過交接、手上沒有未完成的事，就直接結束回合。屋主另有指示時以屋主為準。")
    if to_gemini:
        out.append("- 你結束回合後，小屋會自動把你交給 Gemini 接手：交接文件要寫到別人能直接接（修改中的檔案、介面、卡點、下一步）；"
                   "不要執行 refresh。重置後小屋會問屋主要不要收回。")
    elif gemini_cli():
        out.append("- 屋主或 pm 可能把你交給 Gemini 接手：交接文件要寫到別人能直接接（修改中的檔案、介面、卡點、下一步）；"
                   "交接後不要執行 refresh，停下等重置。")
    if auto.get("autoWake"):
        wake = "" if role in auto.get("wakeRoles", []) else "（有進行中任務或待回覆的信時）"
        when = "週額度重置後" if "seven_day" in shown else "重置後"
        out.append(f"- {when}小屋會自動叫醒你{wake}，從交接文件接續。")
    return "\n".join(out)


def me(args) -> str:
    name = args.as_ or os.environ.get("TASKHUB_AGENT")
    if not name:
        raise HubError("不知道你是誰：請在指令加上 --as <你的名字>（例如 --as dev-1）")
    return name


def images_of(args) -> list:
    """--image 檔案路徑（可重複）：複製到 TaskHub/data/attachments/，回傳檔名。"""
    out = []
    for p in getattr(args, "image", None) or []:
        try:
            data = open(p, "rb").read()
        except OSError as e:
            raise HubError(f"讀不到圖片 {p}：{e}")
        out.append(save_image(data))
    return out


def body_of(args) -> str:
    if getattr(args, "body", None) == "-":
        return sys.stdin.read()
    return getattr(args, "body", None) or ""


# ---------------------------------------------------------------- 指令

def cmd_roles(args):
    hub = Hub()
    for r in hub.roles():
        names = hub.agents_of(r["id"])
        print(f"{r['id']:<13} {r['title']}（{r['nickname']}）  成員：{'、'.join(names) or '—'}")


def cmd_nextname(args):
    print(Hub().next_name(args.role))


def cmd_join(args):
    with transaction() as hub:
        name = args.name or args.as_ or hub.next_name(args.role)
        hub.join(name, args.role)
        text = hub.brief(name)
    print(f"已加入小屋：{name}\n之後每個指令都請加上 --as {name}\n")
    print(role_context(args.role))
    print()
    print(text)


def cmd_leave(args):
    name = me(args)
    with transaction() as hub:
        if os.environ.get("TASKHUB_AGENT") == name and hub.operator_of(name):
            print(f"{name} 目前由 {hub.operator_of(name)} 接手中，不改為休息")
            return
        hub.heartbeat(name, state="resting", force=True)
    print(f"{name} 回去休息了")


def is_self(name) -> bool:
    """--as 是不是本人。沒有 TASKHUB_AGENT（不是啟動器開的視窗）時無法分辨，照舊當成本人。"""
    env = os.environ.get("TASKHUB_AGENT")
    return not env or env == name


def cmd_brief(args):
    name = me(args)
    if not is_self(name):  # 看別人的簡報：不改他的心跳
        print(Hub().brief(name, full=args.full))
        return
    with transaction() as hub:
        hub.heartbeat(name)
        print(hub.brief(name, full=args.full))


def cmd_help(args):
    d = CONFIG / "help"
    files = sorted(d.glob("*.md")) if d.is_dir() else []
    if not args.topic:
        print("可用主題（python TaskHub/app/hub.py help <主題>）：")
        for f in files:
            first = f.read_text(encoding="utf-8").splitlines()[0].lstrip("# ").strip()
            print(f"  {f.stem:<10} {first}")
        return
    f = d / f"{args.topic}.md"
    if not f.exists():
        raise HubError(f"沒有主題「{args.topic}」。可用：{'、'.join(x.stem for x in files) or '（無）'}")
    print(f.read_text(encoding="utf-8").rstrip())


def cmd_inbox(args):
    name = me(args)
    with transaction() as hub:
        hub.require_agent(name) if name != OWNER else None
        items = hub.inbox(name)
        if args.all:
            items = [m for m in hub.msgs["messages"] if hub.addressed(m, name) or m["from"] == name][-20:]
        if not items:
            print("信箱沒有待處理的信件。")
        for m in items:
            print(hub.format_message(m, viewer=name))
            print()
        if is_self(name):  # 看別人的信箱不能標成已讀，否則他本人收不到
            hub.mark_read(name, items)


def cmd_send(args):
    name = me(args)
    imgs = images_of(args)
    with transaction() as hub:
        if name in EXTERNAL:  # 外部協作者（例如被 CLI 呼叫的 Gemini）：只能寄資訊給成員
            if args.type != "info" or args.to in ("all",) or str(args.to).startswith("@"):
                raise HubError(f"{EXTERNAL[name]} 只能寄 info 給單一成員或 owner")
        elif name != OWNER:
            hub.require_agent(name)
            hub.heartbeat(name)
        m = hub.send(name, args.to, args.type, args.subject, body_of(args), task=args.task, images=imgs)
        note = doze_note(hub, name, args.to, m)
    print(f"已寄出 #{m['id']} → {args.to}" + (f"（附圖 {len(imgs)} 張）" if imgs else "") + note)


def wake_lines(hub) -> str:
    """pm 自己下的指令：叫醒提示直接印出來（不寄信）。"""
    hints = list(dict.fromkeys(hub.wake_hints))
    if hints and usage.saving():  #
        return "\n（用量節省中：不要叫醒 Claude 成員，信會排著；急的或適合的工作改用 gemini 指令或讓 Gemini 接手）"
    return ("\n" + "\n".join(hints) + "\n（請你自己叫醒：視窗開著的可用 SendMessage 傳話給同名對話，"
            "沒有視窗的用面板「叫醒」；沒有另外寄信給屋主）") if hints else ""


def doze_note(hub, frm, to, m) -> str:
    """收件人沒在等信時，提醒寄件人：信會先放著，以及系統通知了誰。"""
    if hub.wake_hints:
        return wake_lines(hub)
    sent = hub.wake_sent.get(m["id"])
    hint = hub.doze_hint(hub.dozing_for(to))
    if m.get("ownerWake"):
        return "\n" + (hint or "收件人正在休息，信會先放著；可在面板按「叫醒」") + "\n（任務管理（pm）也沒醒著或正在節省用量，沒有另外通知）"
    if sent == "@pm" and usage.saving():
        return "\n收件人正在休息，信會先放著\n（pm 用量節省中，叫醒通知先排著；急的話寄 request 給 @pm，pm 可以請 Gemini 處理）"
    if sent:
        return ("\n" + (hint or "收件人正在休息，信會先放著")
                + f"\n（已自動通知{'屋主' if sent == OWNER else '任務管理（pm）'}去叫醒）")
    if not hint:
        return ""
    if frm == OWNER:
        tail = ""
    elif hub.role_of(frm) == "pm":
        tail = "\n（信會先放著；急的話請你自己叫醒他）"
    else:
        tail = "\n（信會先放著；急的話寄給 @pm 請他叫醒，pm 沒醒著再寄 owner）"
    return "\n" + hint + tail


def cmd_reply(args):
    name = me(args)
    imgs = images_of(args)
    with transaction() as hub:
        m = hub.reply(name, args.id, body_of(args), mtype=args.type, keep_open=args.keep_open, images=imgs)
        note = doze_note(hub, name, m["to"], m) if m else ""
    print(f"已回覆 #{args.id}" + (f"（新訊息 #{m['id']}）" if m else "") + ("" if args.keep_open else "，並結案") + note)


def cmd_ack(args):
    name = me(args)
    with transaction() as hub:
        if args.note and hub.message(args.id)["from"] == name and name != OWNER:
            hub.withdraw(args.id, name, args.note)
            print(f"#{args.id} 已撤回並結案")
            return
        if args.note:
            hub.reply(name, args.id, args.note)
        else:
            orig = hub.message(args.id)
            if name != OWNER and orig["from"] == name and not hub.addressed(orig, name):
                hub.withdraw(args.id, name)  #：寄件者結案自己寄出的信＝撤回
                print(f"#{args.id} 已撤回並結案")
                return
            if name != OWNER and not hub.addressed(orig, name):
                raise HubError(f"#{args.id} 不是寄給你的訊息")
            hub.resolve(args.id, name)
    print(f"#{args.id} 已結案")


def cmd_withdraw(args):
    """：撤回自己寄出、已經不需要回答的信（提問、請求等），對方的待回覆就會消失。"""
    name = me(args)
    with transaction() as hub:
        hub.withdraw(args.id, name, args.note or "")
    print(f"#{args.id} 已撤回並結案")


BODY_LIMIT = 300  # thread／search 每封內文預設最多顯示幾個字，--full 看全文


def cmd_claim(args):
    """：認領寄給整個角色的信，同角色的其他人就不會再收到。"""
    name = me(args)
    with transaction() as h:
        h.require_agent(name)
        m = h.claim_mail(args.id, name)
    print(f"已認領 #{m['id']}：{m['subject']}（同角色的其他人信箱不再列出這封）")


def cmd_thread(args):
    hub = Hub()
    for m in hub.thread(args.id):
        print(hub.format_message(m, limit=None if args.full else BODY_LIMIT))
        print("    （已結案）" if m["resolved"] else "    （待回覆）")
        print()


def cmd_search(args):
    hub = Hub()
    q = " ".join(args.query)
    r = hub.search_messages(q, limit=args.limit)
    if r["exact"]:
        print(f"== #{r['exact']['id']} 整串對話 ==")
        for m in hub.thread(r["exact"]["id"]):
            print(hub.format_message(m, limit=None if args.full else BODY_LIMIT))
            print("    （已結案）" if m["resolved"] else "    （待回覆）")
            print()
    elif re.fullmatch(r"#?\s*\d+", q.strip()):
        print(f"找不到信件 #{q.strip().lstrip('#').strip()}（可能已被過時清理刪除），改用關鍵字搜尋：")
    items = r["items"]
    if not items:
        if not r["exact"]:
            print(f"沒有符合「{q}」的信。")
        return
    more = r["total"] - len(items) - (1 if r["exact"] else 0)
    print(f"== 符合「{q}」的信：{r['total']} 封（新到舊，主旨命中優先）==")
    for m in items:
        state = "已結案" if m["resolved"] or m["type"] not in NEEDS_REPLY else "待回覆"
        print(f"#{m['id']} [{TYPES.get(m['type'], m['type'])}] {hub.who(m['from'])} → {hub.who(m['to'])}"
              f"{' · ' + m['task'] if m.get('task') else ''} · {short_time(m['at'])} · {state}{' · 📌' if m.get('keptAt') else ''}")
        print(f"  主旨：{m['subject']}")
        snip = snippet(m.get("body") or "", args.query)
        if snip:
            print(f"  …{snip}…")
    if more > 0:
        print(f"（還有 {more} 封沒列出，加 --limit 或更多關鍵字縮小範圍）")
    print("看整串：hub.py thread <編號>")


def snippet(body, words, width=60) -> str:
    low = body.lower()
    pos = min((p for p in (low.find(w.lower()) for w in words) if p >= 0), default=-1)
    if pos < 0:
        return ""
    s = max(0, pos - width // 3)
    return body[s:s + width].replace("\n", " ")


def cmd_keep(args):
    name = me(args)
    with transaction() as hub:
        for i in args.ids:
            hub.message(i)  # 不存在就報錯
        changed = hub.set_kept(set(args.ids), keep=not args.off, by=name)
        if changed:
            hub.log(f"{hub.who(name)} {'取消留存' if args.off else '留存'}了信件 " + "、".join(f"#{i}" for i in changed))
    if args.off:
        print("已取消留存：" + ("、".join(f"#{i}" for i in changed) or "（沒有變動）"))
    else:
        print("📌 已留存（不會被過時清理刪除，面板「📌 留存」分類找得到）：" + ("、".join(f"#{i}" for i in changed) or "（本來就已留存）"))


def cmd_kept(args):
    hub = Hub()
    ms = [m for m in hub.msgs["messages"] if m.get("keptAt")]
    if not ms:
        print("沒有留存的信。用 hub.py keep <編號> 留存重要的信。")
    for m in ms:
        print(hub.format_message(m))
        print()


def cmd_prune(args):
    name = me(args)
    with transaction() as hub:
        if name != OWNER and hub.role_of(name) not in ("hub", "pm"):
            raise HubError("只有屋主、任務管理或小屋修繕可以刪除信件")
        ids = hub.prune_messages(args.days, dry_run=args.dry_run)
        if ids and not args.dry_run:
            hub.log(f"{hub.who(name)} 刪除了 {len(ids)} 封過時信件（整串已結案、超過 {args.days:g} 天）")
    if not ids:
        print(f"沒有過時信件（條件：整串已結案、超過 {args.days:g} 天沒有動靜）")
    else:
        print(("會刪除" if args.dry_run else "已刪除") + f" {len(ids)} 封：" + "、".join(f"#{i}" for i in ids))


def cmd_status(args):
    name = me(args)
    with transaction() as hub:
        hub.require_agent(name)
        hub.heartbeat(name, state=args.state, doing=args.doing, force=True)
    print(f"{name}：{AGENT_STATES[args.state]}" + (f"｜{args.doing}" if args.doing else ""))


def cmd_team(args):
    hub = Hub()
    if not hub.team["agents"]:
        print("小屋裡還沒有人。")
    for n, a in hub.team["agents"].items():
        r = hub.role(a["role"]) or {}
        tasks = [t["id"] + ("⏸" if t["status"] == "paused" else "") + (f"(換手{t['shiftCount']})" if t.get("shiftCount") else "")
                 + ("⚠過大" if t.get("tooBig") else "") for t in hub.tasks if t.get("assignee") == n and t["status"] != "done"]
        print(f"{n:<16} {r.get('title', a['role']):<12} {state_label(a):<4} "
              f"最後活動 {short_time(a.get('lastSeen'))}  任務 {','.join(tasks) or '—'}  {a.get('doing') or ''}"
              + (f"  【{a['operator']['by']} 接手】" if a.get("operator") else "") + wait_note(hub, n))


def wait_note(hub, n) -> str:
    """：等屋主回覆／等成員回覆（等誰），跟面板一致。"""
    w = hub.waiting_on(n)
    if w["owner"]:
        return "  【等屋主回覆 " + " ".join(f"#{i}" for i in w["owner"]) + "】"
    if w["members"]:
        return "  【等成員回覆：" + "、".join(f"{t} " + " ".join(f"#{i}" for i in ids) for t, ids in w["members"].items()) + "】"
    return ""


def cmd_wait(args):
    name = me(args)
    deadline = time.time() + args.timeout
    beat = 0.0
    while time.time() < deadline:
        hub = Hub()
        if hub.operator_of(name) and is_self(name) and time.time() - beat >= 60:
            with transaction() as h:  # 接手者（例如 Gemini）沒有 Stop hook：等信時顯示待命，不會被當成休息
                h.heartbeat(name, state="idle", force=True)
            beat = time.time()
        if hub.wake_mail(name) or (args.all and hub.inbox(name, unread_only=True)):
            return cmd_inbox(argparse.Namespace(as_=name, all=False))  # 排著的 info 一起列出
        time.sleep(POLL)
    print(f"{args.timeout} 秒內沒有新信件。")


def cmd_takeover(args):
    name = me(args)
    actor = os.environ.get("TASKHUB_AGENT") or name
    with transaction() as hub:
        prev = hub.operator_of(name)
        hub.takeover(name, args.operator, actor, force=args.force)
        a = hub.agent(name)
        op = a.get("operator") or {}
        auto_close = bool(op.get("auto") or op.get("autoClose") or a.get("usagePause"))
        tasks = [t for t in hub.tasks if t.get("assignee") == name and t["status"] in ("in_progress", "blocked")]
        text = hub.brief(name)
        prompt = hub.takeover_prompt(name)
    opened = ""
    if not args.no_open and gemini_cli():
        try:
            conv = gemini_conv_id(gemini_start(prompt, Hub().gemini_model(name), f"TaskHub {name}"))
            if conv:
                with transaction() as hub:
                    op = hub.agent(name).get("operator")
                    if op:
                        op["conv"] = conv
                        hub.touch("team")
            opened = f"已在 Antigravity 開出「TaskHub {name}」對話並送入開工提示。"
        except HubError as e:
            opened = f"⚠ 沒能自動開 Gemini 對話（{e}）。請把下面的開工提示貼到 Antigravity 新對話：\n{prompt}"
    closed_msg = ""
    if auto_close and os.environ.get("TASKHUB_AGENT") != name:
        try:
            import autopilot
            cr = autopilot.close_gemini_terminal(name)
            if cr.get("status") == "closed":
                closed_msg = "已安全關掉原本的 Claude 終端。"
            elif cr.get("status") == "busy":
                closed_msg = f"原本的 Claude 終端還有背景程序（{'、'.join(cr['bg'])}），會在結束後自動關閉。"
        except Exception:
            pass
    print(f"{args.operator} 接手 {name}（{a['role']}）" + ("" if not prev or prev == args.operator else f"，取代 {prev}"))
    print(f"之後每個指令都加 --as {name}；工作規則：TaskHub/config/GEMINI.md；角色：TaskHub/config/roles/{a['role']}.md")
    for t in tasks:
        print(f"進行中任務 {t['id']}：先讀交接文件（{HUB} --as {name} task handoff {t['id']}）")
    if opened:
        print(opened)
    if closed_msg:
        print(closed_msg)
    print()
    print(text)


def cmd_handback(args):
    name = me(args)
    actor = os.environ.get("TASKHUB_AGENT") or name
    with transaction() as hub:
        by = hub.handback(name, actor)
    print(f"{by} 已把 {name} 交還，{name} 回到休息；Claude 叫醒後會從交接文件接續。" if by else f"{name} 目前沒有被接手。")


def cmd_gemini_restart(args):
    import autopilot
    r = autopilot.restart_gemini(args.member, me(args), conv=args.conv or "")
    print(f"已重開接手 {args.member} 的 Gemini 終端（{'接回對話 ' + r['conv'] if r['conv'] else '新對話，從交接文件接續'}）"
          + (f"；結束 {'、'.join(r['killed'])}" if r["killed"] else "；原本沒有開著的終端"))


GEMINI_MODELS = ("flash_lite", "flash", "pro")


def cmd_gemini(args):
    """請 Gemini（Antigravity）開一段新對話做事，例如生成音效、看錄影。結果由 Gemini 照提示回寄小屋信。"""
    name = me(args)
    prompt = sys.stdin.read() if args.prompt == "-" else args.prompt
    if not (prompt or "").strip():
        raise HubError("需求不能空白")
    if not args.raw:  # 讓 Gemini 知道是誰請的、做完要回報到哪裡
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        prompt = (f"{prompt.strip()}\n\n---\n這是 TaskHub 小屋成員 {name} 透過 CLI 的請求（專案根目錄：{root}）。"
                  f"請先讀 TaskHub/config/GEMINI.md 的「被成員用 CLI 呼叫時」，做完把結果（檔案路徑、摘要、問題）寄回："
                  f"{HUB} --as gemini send --to {name} --type info --subject \"Gemini 回覆：…\" --body -")
    title = args.title or f"TaskHub {name}"
    out = gemini_start(prompt, args.model, title)
    print(out or "已送出。")
    print(f"（Gemini 會在 Antigravity 的「{title}」對話裡處理，做完會寄信給你。）")


MODEL_FROM = {"member": "成員設定", "role": "角色預設", "default": "小屋預設"}


def model_line(info) -> str:
    cf = info["claudeFrom"]
    src = f"任務 {cf[5:]} 指定" if cf.startswith("task:") else MODEL_FROM.get(cf, cf)
    return (f"Claude：{info['claude']}（{info['claudeId']}，{src}）｜Gemini：{info['gemini']}（{info['geminiId']}，"
            f"{MODEL_FROM.get(info['geminiFrom'], info['geminiFrom'])}）" + ("｜叫醒時預設交給 Gemini" if info["operator"] == "gemini" else ""))


def cmd_model(args):
    """ 看／改模型。新設定在下次開新對話（refresh、叫醒）才生效。"""
    name = me(args)
    target = args.who or name
    if args.claude is None and args.gemini is None:
        h = Hub()
        h.require_agent(target)
        print(f"{target} 的模型：" + model_line(h.model_info(target)))
        print(f"改：{HUB} --as {name} model opus [--task <id>] [--reason …] [--now]；Gemini：--gemini flash_lite|flash|pro；"
              f"清掉覆寫：model default")
        return
    with transaction() as hub:
        if name != OWNER:
            hub.require_agent(name)
        text = hub.set_model(target, name, claude=args.claude, gemini=args.gemini, task=args.task, reason=args.reason or "")
        cur = hub.agent(target).get("proc") or {}
        live = cur.get("model")
    print(text)
    if args.claude is not None:
        if args.now and target == name:
            args.reason = args.reason or f"改用 {args.claude}"
            return cmd_refresh(args)
        print("下次開新對話才生效" + (f"（目前視窗是 {live}）" if live else "") + "。"
              + (f"要現在換：先更新交接文件，再執行 {HUB} --as {name} model {args.claude}"
                 + (f" --task {args.task}" if args.task else "") + " --now" if target == name else ""))


def cmd_task_edit(args):
    import taskedit as te
    a = args.action
    if a == "edits":
        for e in [e for e in te.edits(Hub()) if not args.id or e["task"].upper() == args.id.upper()][:args.limit]:
            print(f"E{e['id']} {short_time(e['at'])} {e['state']}{'（已還原）' if e.get('undoneBy') else ''} {te.KIND[e['kind']]} {e['task']} {e.get('name', '')}｜{e['by']}｜{e['reason']}")
            print("  " + te.diff_text(e).replace("\n", "\n  "))
        return
    name = me(args)
    if not is_self(name):
        raise HubError("不能用別人的名字新增或修改任務")
    data = None
    if a in ("add", "edit"):
        try:
            data = json.loads(sys.stdin.read() if args.file == "-" else open(args.file, encoding="utf-8-sig").read())
        except (ValueError, OSError) as ex:
            raise HubError(f"讀不到 JSON：{ex}")
    with transaction() as hub:
        hub.require_agent(name)
        hub.heartbeat(name)
        if a == "add":
            es = te.add(hub, name, data, args.reason)
        elif a == "edit":
            es = [te.edit(hub, name, args.id, data, args.rev, args.reason)]
        elif a == "delete":
            es = [te.delete(hub, name, args.id, args.rev, args.reason)]
        elif a == "withdraw":
            es = [te.withdraw(hub, name, args.id)]
        else:
            es = [te.undo(hub, name, args.id, args.reason)]
    for e in es:
        s = {"applied": "已生效，已通知屋主", "pending": f"等屋主在面板同意（{'、'.join(e.get('why', []))}）", "withdrawn": "已撤回"}[e["state"]]
        print(f"E{e['id']} {te.KIND[e['kind']]} {e['task']}：{s}")


def cmd_task(args):
    name = args.as_ or os.environ.get("TASKHUB_AGENT")
    a = args.action
    if a == "handoff" and (args.template or args.show or not args.file):
        hub = Hub()
        t = hub.task(args.id)
        if args.show or (not args.template and not args.file):
            text, meta = hub.read_handoff(t["id"])
            print(text or f"{t['id']} 還沒有交接文件。格式：{HUB} task handoff {t['id']} --template")
        else:
            from hubcore import HANDOFF_TEMPLATE
            print(HANDOFF_TEMPLATE.format(tid=t["id"], name=t["name"]))
        return
    if a == "changes":
        return cmd_changes(args)
    if a in ("add", "edit", "delete", "withdraw", "undo", "edits"):
        return cmd_task_edit(args)
    if a in ("list", "show", "card"):
        hub = Hub()
        if a == "list":
            role = args.role or (hub.role_of(name) if args.role_mine else None)
            for t in hub.tasks:
                v = hub.view(t)
                if args.ready and v != "ready":
                    continue
                if args.mine and t.get("assignee") != name:
                    continue
                if role and t.get("role") != role:
                    continue
                mark = "*" if t.get("provisional") else " "
                print(f"{t['id']:<5} {t['name']:<18} {VIEW[v]:<5}{mark}角色 {t.get('role') or '—':<13} 負責 {t.get('assignee') or '—':<14} 依賴 {','.join(t.get('deps', [])) or '—'}")
        elif a == "show":
            t = hub.task(args.id)
            if not args.full:  #：notes／換手紀錄只顯示最後幾則，--full 看全部
                t = dict(t)
                for k, keep in (("notes", 5), ("shifts", 3)):
                    v = t.get(k)
                    rows = v.splitlines() if isinstance(v, str) else v
                    if isinstance(rows, list) and len(rows) > keep:
                        rows = [f"…（前面還有 {len(rows) - keep} 則，加 --full 看全部）"] + rows[-keep:]
                        t[k] = "\n".join(rows) if isinstance(v, str) else rows
            print(json.dumps(t, ensure_ascii=False, indent=2))
            import taskedit
            print(f"\n狀態：{pause_label(t) or VIEW[hub.view(t)]}\n版本（task edit／delete 的 --rev）：{taskedit.rev(t)}")
        else:
            print(hub.task_card(args.id, name))
        return
    name = me(args)
    with transaction() as hub:
        if name != OWNER:
            hub.require_agent(name)
            hub.heartbeat(name)
        if a == "assign":
            note = args.note or ""
            if args.model:  # 這個任務用哪個 Claude 模型（任務結束就失效）
                hub.set_model(args.agent, name, claude=args.model, task=args.id, reason="分派時指定")
                note = (note + "\n" if note else "") + f"這個任務指定 Claude 模型：{args.model}（下次開新對話生效）"
            warns = hub.assign(args.id, args.agent, name, note=note, force=args.force)
            print(f"{args.id} 已分派給 {args.agent}，任務單已寄出" + "".join(f"\n注意：{w}" for w in warns)
                  + wake_lines(hub))
        elif a == "claim":
            hub.claim(args.id, name)
            print(f"已認領 {args.id}")
        elif a == "submit":
            hub.set_status(args.id, "review", name, args.notes)
            if hub.agent(name):  # 結束回合時建議換新對話（context 超過 REFRESH_AFTER_TASK 才會）
                hub.agent(name)["taskDone"] = hub.agent(name).get("sid")
                hub.touch("team")
            print(f"{args.id} 已提交驗收" + wake_lines(hub))
        elif a == "block":
            hub.set_status(args.id, "blocked", name, args.reason)
            print(f"{args.id} 已標記受阻，已通知任務管理")
        elif a == "unblock":
            hub.set_status(args.id, "in_progress", name, args.notes or "解除受阻")
            print(f"{args.id} 恢復進行")
        elif a == "pause":
            hub.set_status(args.id, "paused", name, args.reason, until=args.until or "")
            print(f"{args.id} 已暫停（不算受阻、不通知 pm 協調）。恢復：{HUB} --as {name} task resume {args.id}")
        elif a == "resume":
            if hub.task(args.id)["status"] != "paused":
                raise HubError(f"{args.id} 不是暫停中的任務")
            hub.set_status(args.id, "in_progress", name, args.notes or "從暫停恢復")
            print(f"{args.id} 恢復進行：讀交接文件，從「下一步」繼續")
        elif a == "note":
            hub.add_note(hub.task(args.id), name, args.text)
            print("已加入備註")
        elif a == "handoff":
            text = sys.stdin.read() if args.file == "-" else open(args.file, encoding="utf-8-sig").read()
            hub.write_handoff(args.id, name, text)
            print(f"{args.id} 交接文件已更新（data/handoffs/{hub.task(args.id)['id']}.md）")
            if (n := len(text.encode("utf-8"))) > HANDOFF_WARN:
                print(f"⚠ 交接文件 {n} 位元組，超過約 {HANDOFF_WARN}：每次開新對話都要整份載入，請精簡（已完成的條列、舊決策、長 log 刪掉，只留下一步／如何驗證／卡點）。超過 {HANDOFF_INJECT} 字元時注入會整段省略次要段落。")
        elif a == "verify":
            checks = "all" if args.check == "all" else [c for c in re.split(r"[,\s]+", args.check or "") if c]
            hub.verify(args.id, name, args.passed, args.notes or "", checks)
            if args.passed and hub.task(args.id).get("provisional"):
                print(f"{args.id} 驗收通過（自動驗收模式）：已暫時完成、下游解鎖，待屋主複核")
            else:
                print(f"{args.id} 驗收{'通過，已請屋主最終確認' if args.passed else '未通過，已退回負責人'}" + wake_lines(hub))
        elif a == "done":
            hub.set_status(args.id, "done", name, args.notes or "")
            print(f"{args.id} 已完成")
        elif a == "autoaccept":
            if args.mode != "status":
                hub.set_auto_accept(args.mode == "on", name)
            on = hub.policy().get("autoAccept")
            print(f"自動驗收：{'開啟（QA 通過即暫時完成、下游解鎖，待屋主複核）' if on else '關閉（需屋主按驗收通過）'}")
            wait = [t["id"] for t in hub.tasks if t.get("provisional")]
            if wait:
                print("待屋主複核：" + "、".join(wait))
        elif a == "peerreview":
            if args.mode != "status":
                hub.set_peer_review(args.mode == "on", name)
            print(f"互相驗收：{'開啟（qa 以外的成員也能驗收別人的任務）' if hub.policy().get('peerReview') else '關閉（只有 qa／屋主）'}")
        elif a == "confirm":
            hub.confirm(args.id, name)
            print(f"{args.id} 已複核，正式完成")


def cmd_changes(args):
    from hubcore import HOME
    hub = Hub()
    t = hub.task(args.id)
    since = ts(t.get("startedAt"))
    if not since:
        raise HubError(f"{t['id']} 還沒有開始時間")
    project = HOME.parent
    allowed = [x.strip().strip("/").replace("\\", "/") for x in re.split(r"[、，,；;→]", t.get("folder", "")) if "/" in x or "." in x.strip()]
    skip = {".git", "Library", "Temp", "Logs", "obj", "UserSettings", "node_modules", ".vs"}
    inside, outside = [], []
    for dirpath, dirnames, filenames in os.walk(project):
        rel_dir = os.path.relpath(dirpath, project).replace("\\", "/")
        dirnames[:] = [d for d in dirnames if d not in skip and not (rel_dir == "TaskHub" and d == "data")]
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            try:
                if os.path.getmtime(full) <= since:
                    continue
            except OSError:
                continue
            rel = os.path.relpath(full, project).replace("\\", "/")
            (inside if any(rel.startswith(a.split(" ")[0]) for a in allowed) else outside).append(rel)
    print(f"{t['id']} 開始於 {short_time(t.get('startedAt'))}；負責資料夾：{', '.join(allowed) or '（未設定路徑）'}")
    print(f"資料夾內改過 {len(inside)} 個檔案")
    for f in inside[:40]:
        print("  ✔", f)
    print(f"資料夾外改過 {len(outside)} 個檔案" + ("（請確認是否經過對方同意，並寫進交接文件）" if outside else ""))
    for f in outside[:40]:
        print("  ⚠", f)


# ---------------------------------------------------------------- hooks

def role_context(rid) -> str:
    parts = []
    for p in (CONFIG / "roles" / f"{rid}.md", CONFIG / "PROTOCOL.md"):
        if p.exists():
            parts.append(p.read_text(encoding="utf-8"))
    return "\n\n".join(parts)


def emit(event, text):
    if text:  # stdout 已經斷掉（視窗關了）時 print 會丟 OSError，由 run_hook 記 log 後安靜結束
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}, ensure_ascii=False))


def block(text):
    print(json.dumps({"decision": "block", "reason": text}, ensure_ascii=False))


def mail_text(hub, name, items, title="📬 TaskHub 新信件") -> str:
    head = f"{title}（你是 {hub.who(name)}，指令請加 --as {name}）"
    return head + "\n\n" + "\n\n".join(hub.format_message(m, viewer=name) for m in items)


def identity(hub, data):
    name = os.environ.get("TASKHUB_AGENT") or hub.team["sessions"].get(data.get("session_id") or "")
    return name if name and hub.agent(name) else None


def hook(event):
    raw = sys.stdin.buffer.read().decode("utf-8", "replace") if not sys.stdin.isatty() else ""
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        data = {}
    sid = data.get("session_id")
    hub = Hub()

    # 沒有用啟動器開的視窗：只有在這個視窗明確執行「hub.py join」成功後，才把它綁定成那位成員
    # （只是帶 --as 的指令不會綁定，避免一般視窗被誤認成小屋成員）
    if event == "PostToolUse" and not os.environ.get("TASKHUB_AGENT"):
        cmd = str((data.get("tool_input") or {}).get("command", ""))
        out = json.dumps(data.get("tool_response", ""), ensure_ascii=False)
        m = re.search(r"已加入小屋：([a-z0-9][a-z0-9_-]*)", out)
        if sid and m and re.search(r"hub\.py\S*\s.*\bjoin\b", cmd) and hub.agent(m.group(1)):
            with transaction() as h:
                if h.bind_session(sid, m.group(1)):
                    h.heartbeat(m.group(1), state="working")
                    emit(event, f"（TaskHub）已確認你的身分是 {h.who(m.group(1))}。以下是你的角色說明與協作規則：\n\n"
                         + role_context(h.role_of(m.group(1))))
                    return
            hub = Hub()

    name = identity(hub, data)
    if not name and event == "SessionStart" and os.environ.get("TASKHUB_AGENT") and os.environ.get("TASKHUB_ROLE"):
        with transaction() as h:  # 啟動器指定了身分但還沒註冊：自動加入
            h.join(os.environ["TASKHUB_AGENT"], os.environ["TASKHUB_ROLE"])
        hub = Hub()
        name = identity(hub, data)
    if not name:
        return  # 一般的 Claude Code 視窗，不做任何事

    #：除了 Notification 以外的 hook 有跑，代表權限詢問已經處理掉了
    if event != "Notification" and hub.agent(name).get("perm") and not hub.operator_of(name):
        with transaction() as h:
            permwatch.clear(h, name)
        hub = Hub()

    if event == "Notification":  #：Claude Code 停在權限詢問（matcher permission_prompt）
        if data.get("notification_type", "permission_prompt") == "permission_prompt":
            with transaction() as h:
                permwatch.claude_prompt(h, name, data)

    elif event == "SessionStart":
        with transaction() as h:
            h.bind_session(sid, name)
            a = h.agent(name)
            a.update(nagged=[])
            if sid:
                a["sid"] = sid  # 視窗被關掉時，面板的「開回來」用它 claude --resume
            if data.get("source") == "compact" and a.get("state") in ("asleep", "idle"):
                pass  # 閒置時自動壓縮（Compacted while idle）不是真的開工，保持原狀態
            else:
                h.heartbeat(name, state="working", force=True)
            text = h.brief(name)
            op = a.get("operator")
            if op:
                text = (f"⚠ 你（{name}）目前由 {op['by']} 接手中（{short_time(op.get('at'))} 起）。兩邊同時操作會打架："
                        f"先問屋主要不要收回。屋主同意後執行 {HUB} --as {name} handback，再讀交接文件接續；"
                        f"屋主不在就寄信給 owner 問，收回前不要動任務與信件。\n\n") + text
            for t in h.tasks:
                if t.get("assignee") == name and t["status"] in ("in_progress", "blocked"):
                    ho, meta = h.read_handoff(t["id"])
                    if ho:
                        text += f"\n\n=== {t['id']} 的交接文件（{short_time(meta.get('at'))}）：從「下一步」繼續 ===\n{handoff_compact(ho)}"
            emit(event, role_context(a["role"]) + "\n\n" + text)

    elif event in ("UserPromptSubmit", "PostToolUse") and hub.operator_of(name):  # Gemini 沒有 hooks，跑到這裡的一定是 Claude 視窗
        if event == "UserPromptSubmit":
            emit(event, f"⚠ {name} 目前由 {hub.operator_of(name)} 接手中，信件會送給他，這個視窗收不到。"
                        f"要收回的話先問屋主，同意後執行 {HUB} --as {name} handback；屋主只是要你做別的事就照做，但不要動任務與信件。")
        return

    elif event == "UserPromptSubmit":
        with transaction() as h:
            h.heartbeat(name, state="working", force=True)
            prompt = str(data.get("prompt") or "")
            if not LAUNCH_PROMPT.search(prompt) and not SYSTEM_PROMPT.search(prompt):
                h.agent(name)["humanAt"] = now_iso()  # 屋主（或手機）在這個對話打字
            unread = h.inbox(name, unread_only=True)
            new = h.attention(name, unread)  #：節省模式的 pm 不送 info
            parts = []
            if new:
                h.mark_read(name, new)
                parts.append(mail_text(h, name, new))
            if len(unread) > len(new):
                parts.append(f"📭 用量節省中：另有 {len(unread) - len(new)} 封 info 先排著（重置後處理；屋主問到時才用 inbox 看）。")
            alert = usage_alert(h, name)
            if alert:
                parts.append(alert)
            if parts:
                emit(event, "\n\n".join(parts))

    elif event == "PostToolUse":
        a = hub.agent(name)
        stale = a.get("state") != "working" or time.time() - ts(a.get("lastSeen")) > 30
        if not stale and not hub.wake_mail(name) and not usage_due(a):
            return  # 快速路徑：不用寫檔（只有 info 信也不打斷）
        with transaction() as h:
            h.heartbeat(name, state="working")
            new = h.wake_mail(name)
            parts = []
            if new:
                h.mark_read(name, new)
                parts.append(mail_text(h, name, new, "📬 TaskHub 工作中收到新信件（先判斷是否需要立刻處理）"))
            alert = usage_alert(h, name)
            if alert:
                parts.append(alert)
            if parts:
                emit(event, "\n\n".join(parts))

    elif event == "Stop":
        hook_stop(name, sid, data.get("transcript_path"))

    elif event == "StopFailure":  # 回合因 API 錯誤（含用量上限）結束：不會跑 Stop，否則狀態會一直停在「工作中」
        detail = " ".join(str(data.get(k) or "") for k in ("error_details", "last_assistant_message")).strip()
        with transaction() as h:
            h.mark_failure(name, data.get("error"), detail)

    elif event == "SessionEnd":
        with transaction() as h:
            if not h.operator_of(name):
                h.heartbeat(name, state="resting", force=True)


def refresh_text(h, name, used, mine, after_task) -> str:
    """對話超過約 15 萬 token（或 40%／60% 上限、提交任務後）：收尾、交接，然後換新對話。屋主正在跟他講話時要先問屋主。"""
    a = h.agent(name)
    talking = time.time() - ts(a.get("humanAt")) < HUMAN_RECENT
    size = f"約 {used / 1000:.0f}k token（{used / max(CTX_WINDOW, used):.0%}）"
    head = (f"✅ 任務已提交，這個對話的 context {size}。" if after_task else
            f"📝 這個對話的 context 已經 {size}，請把手上的事收尾到安全段落（不要開始新的大工作）。")
    save = (f"更新交接文件：{HUB} --as {name} task handoff {mine[0]['id']} --file -（格式：--template）" if mine else
            f"用 status 寫下接下來要接著做的事（沒寫進信或交接文件的約定、待辦都要寫）：{HUB} --as {name} status working --doing \"…\"")
    go = f"{HUB} --as {name} refresh --reason \"…\""
    if talking:
        step = f"屋主最近在這個對話跟你說話：寫好之後先問屋主「要換新對話省 token 嗎？」，屋主同意再執行 {go}；不同意就繼續。"
    else:
        step = f"寫好之後直接執行 {go}（屋主已把工作交給大家，不用等他決定）。"
    return (f"{head}\n換新對話可以省 token：舊對話每次呼叫都要重送整段 context。\n1. {save}\n2. {step}\n"
            f"執行後結束回合，小屋會在幾秒內關掉這個視窗、開一個新對話，從交接文件接續（信件不會漏）。")


def cmd_refresh(args):
    """申請換新對話：檢查交接後做記號；回合結束、Stop hook 進入待命時，小屋伺服器會關掉視窗並開新對話。"""
    name = me(args)
    if not is_self(name) or os.environ.get("TASKHUB_AGENT") != name:
        raise HubError("只能在自己的視窗（用 TaskHub.bat 或面板叫醒的）申請換新對話")
    import proc
    with transaction() as h:
        a = h.require_agent(name)
        if proc.status(a.get("proc"))["kind"] not in ("ok", "lost"):
            raise HubError("這個視窗不是小屋開的，小屋關不掉；請屋主在視窗輸入 /clear")
        if h.wake_mail(name):  # 排著的 info 不擋：新對話的 brief 會列出來
            raise HubError("還有沒讀的信，先處理（或確認新對話接手沒問題）再申請")
        mine = [t for t in h.tasks if t.get("assignee") == name and t["status"] in ("in_progress", "blocked")]
        for t in mine:
            at = (t.get("handoff") or {}).get("at")
            if not at or time.time() - ts(at) > HANDOFF_RECENT:
                raise HubError(f"請先更新 {t['id']} 的交接文件（{HANDOFF_RECENT // 60} 分鐘內），新對話要靠它接續")
        big = [t["id"] for t in mine if h.too_big(t)]
        if big and not args.force:
            raise HubError(f"{'、'.join(big)} 已標成「可能過大」，正在等 pm 拆分，先不要換新對話（換了也只是重讀交接、沒有進展）。"
                           "照常工作或待命等 pm 回覆；context 真的到上限（60%）才加 --force")
        stalled = []
        for t in mine:
            h.note_shift(t, name, "refresh")
            if h.too_big(t) and t["id"] not in big:
                stalled.append(t["id"])
        if stalled and not args.force:
            h.commit()  # 換手紀錄與寄給 pm 的 blocker 要留下來（下面丟錯會讓 transaction 不存檔）
            raise HubError(f"{'、'.join(stalled)} 連續 {STALL_LIMIT} 次換新都沒有進展（驗收項、交接「下一步」、commit 都沒變），"
                           "小屋已寄 blocker 給 pm 建議拆分，並停止自動換新。這次先不換：照常工作或待命等 pm 回覆")
        a["refresh"] = {"at": now_iso(), "reason": (args.reason or "").strip()[:200], "sid": a.get("sid")}
        h.touch("team")
        h.log(f"{h.who(name)} 申請換新對話：{a['refresh']['reason'] or '（未寫理由）'}")
    print("已申請換新對話：請現在結束回合，不要再做別的。小屋會在幾秒內關掉這個視窗、開新對話（遠端控制名稱不變）。")


def hook_stop(name, sid=None, transcript=None):
    """agent 準備結束回合時：
    1. 有新信或沒回覆的信 → 讓他處理（這是真正的工作）。
    2. 否則安靜地在背景等信，最長 IDLE_WAIT 秒。等待時不呼叫模型，不消耗 token。
    3. 時間到還沒有信 → 直接結束回合，回去休息。不會為了「回報待命」再叫醒模型。
    4. 等信時屋主在視窗打字（或背景工作完成）→ 立刻結束等待，讓 Claude Code 處理排隊的訊息。
    """
    tsize = transcript_size(transcript)  # 從這裡之後的 enqueue 才算（之前的已經在這個回合處理過）
    with transaction() as h:
        a = h.agent(name)
        if a.get("operator"):  # 被 Gemini 接手中：信歸接手者，這個視窗直接結束回合
            return
        if (a.get("refresh") or {}).get("sid") == sid:  # 已申請換新對話：不送信（新對話會收到），等小屋關掉這個視窗
            h.heartbeat(name, state="idle", force=True)
            return
        new = h.wake_mail(name)  # 只有 info 信就不擋，下次醒來一起列出
        if new:
            h.mark_read(name, new)
            h.heartbeat(name, state="working", force=True)
            return block(mail_text(h, name, new, "📬 結束前收到新信件，請處理"))
        nagged = set(a.get("nagged", []))
        pending = [m for m in h.attention(name, h.inbox(name))
                   if m["id"] not in nagged and h.is_open(m)]  # 只催需要回覆的信，未讀 info 不算
        if pending:
            a["nagged"] = (list(nagged) + [m["id"] for m in pending])[-200:]
            h.touch("team")
            return block(mail_text(h, name, pending, "⚠ 你還有需要回覆的信件尚未結案（回覆、處理完後 ack，或說明為何稍後處理）"))
        mine = [t for t in h.tasks if t.get("assignee") == name and t["status"] == "in_progress"]
        alert = usage_alert(h, name, final_only=True) if mine else None  # 沒有進行中的任務就讓他直接停，不多花一個回合
        if alert:
            return block(alert)
        used = context_tokens(transcript)
        if used is not None:
            nag = a.get("ctxNag") or {}
            done = nag.get("level", 0) if nag.get("sid") == sid else 0  # 換了對話就重新計算
            marks = refresh_marks()
            level = sum(1 for x in marks if used >= x)
            if level < len(marks) and any(h.too_big(t) for t in mine):
                level = min(level, done)  # 任務等 pm 拆分中：停止自動換新，只留最後的上限提醒
            after_task = a.get("taskDone") == sid and used >= REFRESH_TOKENS and not mine
            if level > done or after_task:
                a["ctxNag"] = {"sid": sid, "level": max(level, done)}
                a.pop("taskDone", None)
                h.touch("team")
                return block(refresh_text(h, name, used, mine, after_task))
        if IDLE_WAIT <= 0:
            h.heartbeat(name, state="asleep", force=True)
            return
        h.heartbeat(name, state="idle", force=True)  # 待命：不消耗 token

    deadline, last_hb = time.time() + IDLE_WAIT, time.time()
    while time.time() < deadline:
        time.sleep(POLL)
        if queued_input(transcript, tsize):
            with transaction() as h:  # 屋主打字／背景工作完成：結束等待，Claude Code 會接著處理排隊的訊息
                h.heartbeat(name, state="working", force=True)
            return
        if Hub().operator_of(name):
            return  # 等信途中被交給 Gemini（autopilot）：信歸接手者，安靜結束
        if Hub().wake_mail(name):  # 只有 info 信就繼續睡
            with transaction() as h:
                new = h.wake_mail(name)
                if new:
                    h.mark_read(name, new)
                    h.heartbeat(name, state="working", force=True)
                    return block(mail_text(h, name, new, "📬 待命中收到新信件"))
        if time.time() - last_hb > 60:
            with transaction() as h:
                if (h.agent(name).get("refresh") or {}).get("sid") == sid:
                    return  # 已申請換新對話（屋主可能在這段時間同意了）：交給小屋關視窗
                h.heartbeat(name, force=True)
                # 待命中也檢查：有進行中的任務才叫醒他寫交接
                if usage_due(h.agent(name)) and any(t.get("assignee") == name and t["status"] == "in_progress" for t in h.tasks):
                    alert = usage_alert(h, name, final_only=True)
                    if alert:
                        h.heartbeat(name, state="working", force=True)
                        return block(alert)
            last_hb = time.time()

    with transaction() as h:  # 沒有信：結束回合，回去休息（視窗還開著，輸入任何訊息就會醒來）
        h.heartbeat(name, state="asleep", force=True)


def run_hook(event):
    try:
        hook(event)
    except Exception:  # hook 絕不能讓 Claude Code 卡住
        try:
            (DATA / "logs").mkdir(exist_ok=True)
            with open(DATA / "logs" / "hook-errors.log", "a", encoding="utf-8") as f:
                f.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} {event}\n{traceback.format_exc()}\n")
        except OSError:
            pass
    try:  # 結束時 stdout 已斷（視窗關了）也不要丟錯
        sys.stdout.flush()
    except (OSError, ValueError):
        os._exit(0)


# ---------------------------------------------------------------- argparse

def build_parser():
    p = argparse.ArgumentParser(prog="hub.py", description="TaskHub 小屋：agent 溝通與任務指令")
    p.add_argument("--as", dest="as_", metavar="NAME", help="你的 agent 名字（或設定環境變數 TASKHUB_AGENT）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("roles", help="列出角色").set_defaults(fn=cmd_roles)
    s = sub.add_parser("nextname", help="角色的下一個可用名字")
    s.add_argument("role"); s.set_defaults(fn=cmd_nextname)
    s = sub.add_parser("join", help="加入小屋")
    s.add_argument("role"); s.add_argument("--name"); s.set_defaults(fn=cmd_join)
    sub.add_parser("leave", help="回去休息").set_defaults(fn=cmd_leave)
    s = sub.add_parser("refresh", help="換新對話省 token（先更新交接；回合結束後小屋關掉視窗並開新對話）")
    s.add_argument("--reason"); s.add_argument("--force", action="store_true", help="任務被標成可能過大時仍要換（context 到上限才用）")
    s.set_defaults(fn=cmd_refresh)
    s = sub.add_parser("brief", help="我的任務、信箱與小屋狀況（休息中的成員只列人數）")
    s.add_argument("--full", action="store_true", help="列出所有成員"); s.set_defaults(fn=cmd_brief)
    s = sub.add_parser("claim", help="認領寄給整個角色（@角色）的信，避免同角色的人重複接工")
    s.add_argument("id", type=int); s.set_defaults(fn=cmd_claim)
    s = sub.add_parser("takeover", help="由非 Claude 的隊友（例如 Gemini）接手這位成員；他的 Claude 視窗開著時會拒絕")
    s.add_argument("--operator", default="Gemini", help="接手者顯示名稱（預設 Gemini）")
    s.add_argument("--force", action="store_true", help="確定 Claude 視窗已經關了，或要換接手者")
    s.add_argument("--no-open", action="store_true", help="不自動開 Gemini 對話（接手者自己執行時用）")
    s.set_defaults(fn=cmd_takeover)
    s = sub.add_parser("model", help="看／改這位成員的模型（Claude：sonnet／opus；Gemini：flash_lite／flash／pro）")
    s.add_argument("claude", nargs="?", choices=("sonnet", "opus", "default"), help="Claude 模型；default＝清掉覆寫")
    s.add_argument("--gemini", choices=GEMINI_MODELS + ("default",))
    s.add_argument("--task", help="只對這個任務生效（任務結束自動失效）")
    s.add_argument("--for", dest="who", help="改別人（pm／屋主）")
    s.add_argument("--reason"); s.add_argument("--now", action="store_true", help="改完立刻換新對話（等同 refresh）")
    s.set_defaults(fn=cmd_model)
    sub.add_parser("handback", help="接手者把成員交還（回到休息，等 Claude 叫醒）").set_defaults(fn=cmd_handback)
    s = sub.add_parser("gemini-restart", help="（pm／屋主）關掉接手某成員的 agy 終端、接回原對話重開，讓新的權限設定生效")
    s.add_argument("member"); s.add_argument("--conv", help="要接回的 agy 對話 id（不給就從 agy 紀錄找）")
    s.set_defaults(fn=cmd_gemini_restart)
    s = sub.add_parser("gemini", help="（選用）用 CLI 請 Gemini 開新對話做事，例如生成音效；要 Antigravity 開著")
    s.add_argument("prompt", help="需求內容，或 - 從 stdin")
    s.add_argument("--model", choices=GEMINI_MODELS, default="pro", help="flash_lite：簡單收發信／整理；flash：文件；pro：程式、看畫面、整合")
    s.add_argument("--title")
    s.add_argument("--raw", action="store_true", help="不附加回報方式")
    s.set_defaults(fn=cmd_gemini)
    s = sub.add_parser("help", help="規則細節：模型、Gemini、用量、收工、任務編輯等（需要時才讀）")
    s.add_argument("topic", nargs="?"); s.set_defaults(fn=cmd_help)
    s = sub.add_parser("inbox", help="待處理信件")
    s.add_argument("--all", action="store_true", help="顯示最近 20 封往來"); s.set_defaults(fn=cmd_inbox)

    s = sub.add_parser("send", help="寄信")
    s.add_argument("--to", required=True, help="agent 名稱、@角色id、owner 或 all")
    s.add_argument("--type", default="info", choices=list(TYPES))
    s.add_argument("--subject", required=True)
    s.add_argument("--body", help="內容；用 - 代表從 stdin 讀取")
    s.add_argument("--image", action="append", metavar="檔案", help="附圖（PNG/JPEG/GIF/WebP，可重複）")
    s.add_argument("--task"); s.set_defaults(fn=cmd_send)

    s = sub.add_parser("reply", help="回覆並結案")
    s.add_argument("id", type=int); s.add_argument("--body", required=True)
    s.add_argument("--type", default="info", choices=list(TYPES))
    s.add_argument("--image", action="append", metavar="檔案", help="附圖（PNG/JPEG/GIF/WebP，可重複）")
    s.add_argument("--keep-open", action="store_true", help="回覆但不結案"); s.set_defaults(fn=cmd_reply)

    s = sub.add_parser("ack", help="結案（處理完畢或不需回覆）")
    s.add_argument("id", type=int); s.add_argument("--note"); s.set_defaults(fn=cmd_ack)
    s = sub.add_parser("withdraw", help="撤回自己寄出、已經不需要回答的信（結案）")
    s.add_argument("id", type=int); s.add_argument("--note", help="撤回理由"); s.set_defaults(fn=cmd_withdraw)
    s = sub.add_parser("thread", help="顯示整串對話（每封內文預設最多 300 字）")
    s.add_argument("id", type=int); s.add_argument("--full", action="store_true", help="顯示全文"); s.set_defaults(fn=cmd_thread)

    s = sub.add_parser("keep", help="📌 留存重要的信（不會被過時清理刪除；--off 取消）")
    s.add_argument("ids", type=int, nargs="+"); s.add_argument("--off", action="store_true"); s.set_defaults(fn=cmd_keep)
    s = sub.add_parser("kept", help="列出所有留存（📌）的信"); s.set_defaults(fn=cmd_kept)
    s = sub.add_parser("search", help="搜尋信件：編號（590 或）顯示整串，或用關鍵字搜主旨／內文／寄件人／收件人（含已結案）")
    s.add_argument("query", nargs="+"); s.add_argument("--limit", type=int, default=20)
    s.add_argument("--full", action="store_true", help="整串顯示全文"); s.set_defaults(fn=cmd_search)
    s = sub.add_parser("prune", help="刪除過時信件（整串已結案且超過 N 天；屋主／pm／小屋修繕）")
    s.add_argument("--days", type=float, default=MSG_KEEP_DAYS); s.add_argument("--dry-run", action="store_true"); s.set_defaults(fn=cmd_prune)
    s = sub.add_parser("status", help="更新我的狀態")
    s.add_argument("state", choices=[k for k in AGENT_STATES if k not in ("asleep", "limited")])
    s.add_argument("--doing"); s.set_defaults(fn=cmd_status)
    sub.add_parser("team", help="小屋成員").set_defaults(fn=cmd_team)
    s = sub.add_parser("wait", help="等待新信件（只有 info 信不會回來，下次一起列出）")
    s.add_argument("--timeout", type=int, default=540)
    s.add_argument("--all", action="store_true", help="info 信也回來"); s.set_defaults(fn=cmd_wait)

    t = sub.add_parser("task", help="任務操作").add_subparsers(dest="action", required=True)
    s = t.add_parser("list"); s.add_argument("--ready", action="store_true"); s.add_argument("--mine", action="store_true")
    s.add_argument("--role"); s.add_argument("--role-mine", action="store_true")
    for n in ("show", "card", "claim"):
        s = t.add_parser(n); s.add_argument("id")
        if n == "show":
            s.add_argument("--full", action="store_true", help="notes 與換手紀錄全部顯示")
    s = t.add_parser("assign"); s.add_argument("id"); s.add_argument("agent"); s.add_argument("--note"); s.add_argument("--force", action="store_true")
    s.add_argument("--model", choices=("sonnet", "opus", "default"), help="這個任務用的 Claude 模型")
    s = t.add_parser("submit"); s.add_argument("id"); s.add_argument("--notes", required=True)
    s = t.add_parser("block"); s.add_argument("id"); s.add_argument("--reason", required=True)
    s = t.add_parser("unblock"); s.add_argument("id"); s.add_argument("--notes")
    s = t.add_parser("pause", help="刻意暫停（等別的事，不是卡住）：不算受阻、不寄 blocker")
    s.add_argument("id"); s.add_argument("--reason", required=True); s.add_argument("--until", help="恢復條件")
    s = t.add_parser("resume", help="暫停 → 進行中"); s.add_argument("id"); s.add_argument("--notes")
    s = t.add_parser("note"); s.add_argument("id"); s.add_argument("--text", required=True)
    s = t.add_parser("handoff", help="寫／看交接文件"); s.add_argument("id")
    s.add_argument("--file", help="交接文件路徑，或 - 從 stdin"); s.add_argument("--template", action="store_true"); s.add_argument("--show", action="store_true")
    s = t.add_parser("changes", help="列出開始任務後改過的檔案，並標出負責資料夾以外的"); s.add_argument("id")
    s = t.add_parser("verify"); s.add_argument("id")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--pass", dest="passed", action="store_true"); g.add_argument("--fail", dest="passed", action="store_false")
    s.add_argument("--check", help="勾選驗收項目：all 或 1,2"); s.add_argument("--notes")
    s = t.add_parser("done", help="（僅屋主）"); s.add_argument("id"); s.add_argument("--notes")
    s = t.add_parser("autoaccept", help="自動驗收模式（屋主／pm）：QA 通過即暫時完成"); s.add_argument("mode", choices=["on", "off", "status"])
    s = t.add_parser("confirm", help="（僅屋主）複核自動驗收的任務"); s.add_argument("id")
    s = t.add_parser("peerreview", help="互相驗收模式（屋主／pm）"); s.add_argument("mode", choices=["on", "off", "status"])
    s = t.add_parser("add", help="新增任務（僅 pm；JSON 物件或陣列）"); s.add_argument("--file", required=True, help="JSON 檔，或 - 從 stdin"); s.add_argument("--reason", required=True)
    s = t.add_parser("edit", help="修改任務內容（僅 pm；JSON 只放要改的欄位）"); s.add_argument("id"); s.add_argument("--file", required=True, help="JSON 檔，或 - 從 stdin")
    s.add_argument("--rev", required=True, help="task show 顯示的版本"); s.add_argument("--reason", required=True)
    s = t.add_parser("delete", help="請屋主同意刪除任務（僅 pm）"); s.add_argument("id"); s.add_argument("--rev", required=True); s.add_argument("--reason", required=True)
    s = t.add_parser("withdraw", help="撤回等同意的修改（僅 pm）"); s.add_argument("id", help="E 編號")
    s = t.add_parser("undo", help="還原已生效的修改（僅 pm）"); s.add_argument("id", help="E 編號"); s.add_argument("--reason", required=True)
    s = t.add_parser("edits", help="內容修改紀錄與差異"); s.add_argument("id", nargs="?"); s.add_argument("--limit", type=int, default=10)
    for sp in t.choices.values():
        sp.set_defaults(fn=cmd_task)

    s = sub.add_parser("hook", help="（Claude Code hooks 內部使用）")
    s.add_argument("event"); s.set_defaults(fn=lambda a: run_hook(a.event))
    return p


NO_BEAT = {"hook", "wait", "status", "leave", "takeover", "handback", "refresh", "join"}


def operator_beat(args):
    """接手者（例如 Gemini）沒有 hooks：他用 --as 下的指令就是心跳，讓面板顯示工作中、叫醒通知照常寄給他。"""
    name = getattr(args, "as_", None)
    if not name or args.cmd in NO_BEAT or os.environ.get("TASKHUB_AGENT"):
        return
    hub = Hub()
    if not hub.operator_of(name):
        return
    a = hub.agent(name)
    if a.get("state") != "working" or time.time() - ts(a.get("lastSeen")) > 30:
        with transaction() as h:
            h.heartbeat(name, state="working")


def main():
    args = build_parser().parse_args()
    try:
        operator_beat(args)
        args.fn(args)
    except HubError as e:
        print(f"錯誤：{e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
