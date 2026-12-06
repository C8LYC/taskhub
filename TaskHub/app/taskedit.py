"""任務內容的新增／修改／刪除（pm 用 hub.py task add／edit／delete）。

- 新增、修改：pm 直接生效，屋主收到通知；進行中／受阻的任務另外通知負責人與 QA。
- 刪除任務、刪除或改寫（含重排）驗收項、移除依賴、清空內容欄：只存成草案，屋主在面板按「同意」才生效。
- 一次修改含任一項需要同意的，整筆都等同意，不拆開生效。
- 只寫指定欄位；每次要帶讀取時的版本（rev），期間有人改過就拒絕；存檔前確認其他任務與規則沒變。
- 這是流程防護，不是資安邊界：本機程式仍可能冒用屋主的面板。
紀錄在 tasks.json 的 edits：{id, at, by, task, kind, state, reason, before, after, …}
"""
import copy
import hashlib
import json
import re

from hubcore import OWNER, SYSTEM, HubError, now_iso

LABEL = {"name": "名稱", "desc": "說明", "scope": "範圍", "outOfScope": "不做", "contract": "契約", "gate": "關卡",
         "acceptance": "驗收標準", "deps": "依賴", "collab": "協作", "phase": "階段", "role": "角色", "folder": "資料夾"}
TEXT = ("name", "desc", "scope", "outOfScope", "contract", "gate")
EDITABLE = (*TEXT, "acceptance", "deps", "collab", "phase", "role")
KIND = {"add": "新增", "edit": "修改", "delete": "刪除"}
KEEP = 300


def rev(t) -> str:
    """任務版本：內容、狀態、負責人、驗收勾選。備註與交接不算，別人加備註不會讓 pm 的修改失敗。"""
    d = {k: t.get(k) for k in (*EDITABLE, "folder", "status", "assignee")}
    return hashlib.sha1(json.dumps(d, sort_keys=True, ensure_ascii=False).encode("utf8")).hexdigest()[:12]


def edits(hub) -> list:
    return hub.tasks_db.setdefault("edits", [])


def get(hub, eid) -> dict:
    n = str(eid).upper().lstrip("E")
    for e in edits(hub):
        if str(e["id"]) == n:
            return e
    raise HubError(f"找不到修改紀錄 E{n}")


def need_pm(hub, actor):
    if hub.role_of(actor) != "pm":
        raise HubError("只有任務管理（pm）可以新增、修改任務內容")


def _reason(s) -> str:
    s = (s or "").strip()
    if not s:
        raise HubError("要用 --reason 說明理由")
    return s[:500]


def _find(hub, tid):
    return next((x for x in hub.tasks if x["id"] == tid), None)


# ---- 欄位檢查
def _clean(hub, data, allowed) -> dict:
    if not isinstance(data, dict) or not data:
        raise HubError("內容要是 JSON 物件，例如 {\"desc\": \"…\"}")
    bad = [k for k in data if k not in allowed]
    if bad:
        raise HubError(f"這些欄位不能寫：{'、'.join(bad)}。可用：{'、'.join(allowed)}")
    out = {}
    for k, v in data.items():
        if k in TEXT or k == "folder":
            if not isinstance(v, str) or len(v) > 4000:
                raise HubError(f"{LABEL[k]}要是文字（4000 字以內）")
            v = v.strip()
            if k == "name" and (not v or len(v) > 80 or "\n" in v):
                raise HubError("名稱不可空白、不可換行，80 字以內")
        elif k in ("deps", "collab", "acceptance"):
            if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
                raise HubError(f"{LABEL[k]}要是文字陣列，不可有空白項（驗收只寫文字，勾選狀態由系統保留）")
            v = [x.strip() for x in v]
            if len(set(v)) != len(v):
                raise HubError(f"{LABEL[k]}有重複的項目")
            if k == "acceptance" and (not 1 <= len(v) <= 40 or any(len(x) > 500 for x in v)):
                raise HubError("驗收標準要有 1～40 項，每項 500 字以內")
            if k == "collab" and any(not hub.role(x) for x in v):
                raise HubError("協作要填存在的角色 id")
        elif k == "role":
            if not isinstance(v, str) or not hub.role(v):
                raise HubError(f"沒有這個角色：{v}")
        elif k == "phase":
            phases = hub.tasks_db.get("phases") or {}
            if type(v) is not int or (phases and str(v) not in phases):
                raise HubError(f"階段要是這些數字之一：{'、'.join(phases)}")
        out[k] = v
    return out


def _check_graph(hub):
    ids = [t["id"] for t in hub.tasks]
    if len({i.upper() for i in ids}) != len(ids):
        raise HubError("任務代號重複")
    deps = {t["id"]: t.get("deps", []) for t in hub.tasks}
    for t, ds in deps.items():
        miss = [d for d in ds if d not in deps]
        if miss:
            raise HubError(f"{t} 的依賴不存在：{'、'.join(miss)}")
    done, stack = set(), []

    def walk(t):
        if t in stack:
            raise HubError("依賴形成循環：" + " → ".join(stack[stack.index(t):] + [t]))
        if t in done:
            return
        stack.append(t)
        for d in deps[t]:
            walk(d)
        stack.pop()
        done.add(t)
    for t in deps:
        walk(t)


def _snapshot(hub, skip) -> str:
    return json.dumps({"tasks": [t for t in hub.tasks if t["id"] not in skip], "policy": hub.policy()},
                      sort_keys=True, ensure_ascii=False)


# ---- 修改的計畫：檢查後回傳 (before, after, 需要同意的原因)
def _plan_edit(hub, t, data):
    if t["status"] not in ("todo", "in_progress", "blocked", "paused"):
        raise HubError(f"{t['id']} 是「{'驗收中' if t['status'] == 'review' else '已完成／待複核'}」，不能改內容（驗收中要先退回）")
    data = _clean(hub, data, EDITABLE)
    before, after, why = {}, {}, []
    for k, v in data.items():
        old = t.get(k)
        if k == "acceptance":
            items = t.get("acceptance", [])
            old = [a["text"] for a in items]
            if v == old:
                continue
            if len(set(old)) != len(old):
                raise HubError("目前的驗收項有重複文字，無法安全比對，請屋主先處理")
            gone = [a["text"] for a in items if a.get("ok") and a["text"] not in v]
            if gone:
                raise HubError("已勾選的驗收項不能改或刪：" + "；".join(gone))
            if v[:len(old)] != old:
                why.append("刪除、改寫或重排驗收項")
        else:
            if v == old or (not v and not old):
                continue
            if k in ("deps", "collab") and not isinstance(old, list):
                old = []
            if k == "deps":
                if set(old) - set(v):
                    why.append("移除依賴")
                if t["status"] != "todo":
                    st = {x["id"]: x["status"] for x in hub.tasks}
                    new = [d for d in v if d not in old and st.get(d) != "done"]
                    if new:
                        raise HubError(f"{t['id']} 已經開工，不能加上未完成的依賴：{'、'.join(new)}")
            elif v in ("", []) and old:
                why.append(f"清空{LABEL[k]}")
        before[k], after[k] = old, v
    if not after:
        raise HubError("內容和現在一樣，沒有要改的")
    return before, after, why


def _write_edit(t, after):
    for k, v in after.items():
        if k == "acceptance":
            old = {a["text"]: a for a in t.get("acceptance", [])}
            t[k] = [old.get(x) or {"text": x, "ok": False} for x in v]
        else:
            t[k] = copy.copy(v)


def _guarded(hub, skip, fn):
    """只動 skip 裡的任務；其他任務或規則變了、依賴不合法就整筆放棄（交易不存檔）。"""
    snap = _snapshot(hub, skip)
    fn()
    _check_graph(hub)
    if _snapshot(hub, skip) != snap:
        raise HubError("其他任務被動到了，整筆放棄")
    hub.touch("tasks")


# ---- 紀錄與通知
def _record(hub, actor, kind, task, reason, before, after, state, **kw) -> dict:
    db = hub.tasks_db
    n = max([db.get("editNext", 1)] + [e["id"] + 1 for e in edits(hub)])
    db["editNext"] = n + 1
    e = {"id": n, "at": now_iso(), "by": actor, "task": task, "kind": kind, "state": state,
         "reason": reason, "before": before, "after": after, **kw}
    edits(hub).insert(0, e)
    done = [x for x in edits(hub) if x["state"] != "pending"]
    if len(done) > KEEP:
        drop = {x["id"] for x in done[KEEP:]}
        db["edits"] = [x for x in db["edits"] if x["id"] not in drop]
    hub.touch("tasks")
    return e


def _lines(v) -> list:
    if isinstance(v, list):
        return [x["text"] if isinstance(x, dict) else str(x) for x in v]
    return [str(v)] if v not in ("", None) else []


def diff_text(e) -> str:
    if e["kind"] != "edit":
        t = e["after"] if e["kind"] == "add" else e["before"]
        return "\n".join(f"- {LABEL[k]}：{'；'.join(_lines(t[k])) or '—'}" for k in LABEL if k in t)
    out = []
    for k, new in e["after"].items():
        a, b = _lines(e["before"].get(k)), _lines(new)
        out.append(f"【{LABEL[k]}】")
        out += [f"- {x}" for x in a if x not in b] + [f"+ {x}" for x in b if x not in a]
        if sorted(a) == sorted(b):
            out.append("（只有順序不同）")
    return "\n".join(out)


def _title(e) -> str:
    return f"{KIND[e['kind']]}任務 {e['task']} {e.get('name', '')}".strip()


def _announce(hub, e, actor):
    """生效後：通知屋主（自己按的就不寄）、提出者、進行中任務的負責人與 QA。"""
    t = _find(hub, e["task"])
    tid = t and t["id"]
    body = f"E{e['id']}｜提出：{hub.who(e['by'])}\n理由：{e['reason']}\n\n{diff_text(e)}"
    hub.log(f"E{e['id']} {_title(e)}（{hub.who(e['by'])}提出" + ("，屋主同意" if actor == OWNER and e["by"] != OWNER else "") + "）")
    if actor != OWNER:
        hub.send(actor, OWNER, "info", f"已{_title(e)}", body + "\n\n要還原可在任務詳情的「內容修改紀錄」按還原。", task=tid)
    elif hub.agent(e["by"]):
        hub.send(OWNER, e["by"], "info", f"屋主已同意：{_title(e)}", body, task=tid, wake=False)
    if t and e["kind"] == "edit" and t["status"] in ("in_progress", "blocked", "paused"):
        who = [t["assignee"]] if hub.agent(t.get("assignee")) else []
        for to in who + (["@qa"] if hub.role("qa") else []):
            hub.send(SYSTEM, to, "info", f"任務內容有改：{t['id']} {t['name']}", body + "\n\n請用 task card 看最新任務單。", task=tid,
                     urgent=not to.startswith("@"))  #：做到一半需求改了，負責人要馬上知道


def _propose(hub, actor, kind, t, reason, before, after, why) -> dict:
    if any(e["state"] == "pending" and e["task"] == t["id"] for e in edits(hub)):
        raise HubError(f"{t['id']} 已有等屋主同意的修改，請先等結果或用 task withdraw 撤回")
    e = _record(hub, actor, kind, t["id"], reason, before, after, "pending", rev=rev(t), why=why, name=t["name"])
    m = hub.send(actor, OWNER, "request", f"請同意：{_title(e)}（{'、'.join(why)}）",
                 f"E{e['id']}\n理由：{reason}\n\n{diff_text(e)}\n\n請在面板信件上方的「等您同意的任務修改」按同意或退回。", task=t["id"])
    e["msg"] = m["id"]
    hub.log(f"E{e['id']} {_title(e)}：等屋主同意（{hub.who(actor)}提出）")
    return e


def _close_msg(hub, e, by):
    for m in hub.msgs["messages"]:
        if m["id"] == e.get("msg") and not m["resolved"]:
            hub.resolve(m["id"], by)
            hub.set_handled({m["id"]})


# ---- 操作
def add(hub, actor, data, reason) -> list:
    need_pm(hub, actor)
    reason = _reason(reason)
    items = data if isinstance(data, list) else [data]
    if not 1 <= len(items) <= 20:
        raise HubError("一次新增 1～20 個任務")
    new = []
    for d in items:
        d = dict(d) if isinstance(d, dict) else {}
        tid = d.pop("id", "")
        if not isinstance(tid, str) or not re.fullmatch(r"[A-Z]{1,3}[0-9]{2,4}", tid):
            raise HubError("任務代號要像 T40（大寫字母加數字）")
        d = _clean(hub, d, (*EDITABLE, "folder"))
        miss = [k for k in ("name", "desc", "acceptance", "role", "phase") if d.get(k) in (None, "", [])]
        if miss:
            raise HubError(f"{tid} 缺少：{'、'.join(LABEL[k] for k in miss)}")
        t = {"id": tid, **{k: d.get(k, [] if k in ("deps", "collab") else "") for k in (*EDITABLE, "folder")}}
        t["acceptance"] = [{"text": x, "ok": False} for x in d["acceptance"]]
        t.update(status="todo", assignee="", notes="")
        new.append(t)
    _guarded(hub, {t["id"] for t in new}, lambda: hub.tasks.extend(new))
    out = []
    for t in new:
        e = _record(hub, actor, "add", t["id"], reason, {}, copy.deepcopy(t), "applied", name=t["name"], revAfter=rev(t))
        _announce(hub, e, actor)
        out.append(e)
    return out


def edit(hub, actor, tid, data, base_rev, reason) -> dict:
    need_pm(hub, actor)
    t = hub.task(tid)
    reason = _reason(reason)
    if base_rev != rev(t):
        raise HubError(f"{t['id']} 在讀取後被改過（或 --rev 不對），請用 task show {t['id']} 重讀再改")
    return _edit(hub, actor, t, data, reason)


def _edit(hub, actor, t, data, reason) -> dict:
    before, after, why = _plan_edit(hub, t, data)
    if why and actor != OWNER:
        keep = copy.deepcopy(t)  # 先試寫一次確認依賴合法，再恢復原狀，只留草案
        _guarded(hub, {t["id"]}, lambda: _write_edit(t, after))
        t.clear()
        t.update(keep)
        return _propose(hub, actor, "edit", t, reason, before, after, why)
    _guarded(hub, {t["id"]}, lambda: _write_edit(t, after))
    e = _record(hub, actor, "edit", t["id"], reason, before, after, "applied", name=t["name"])
    _announce(hub, e, actor)
    return e


def _can_delete(hub, t):
    if t["status"] != "todo" or any(a.get("ok") for a in t.get("acceptance", [])) or t.get("handoff"):
        raise HubError(f"{t['id']} 已經開工過（狀態、勾選或交接文件），不能刪除")
    kids = [x["id"] for x in hub.tasks if t["id"] in x.get("deps", [])]
    if kids:
        raise HubError(f"{'、'.join(kids)} 依賴 {t['id']}，不能刪除")


def delete(hub, actor, tid, base_rev, reason) -> dict:
    need_pm(hub, actor)
    t = hub.task(tid)
    reason = _reason(reason)
    if base_rev != rev(t):
        raise HubError(f"{t['id']} 在讀取後被改過（或 --rev 不對），請用 task show {t['id']} 重讀")
    _can_delete(hub, t)
    return _propose(hub, actor, "delete", t, reason, copy.deepcopy(t), {}, ["刪除任務"])


def _delete_now(hub, t):
    _can_delete(hub, t)
    _guarded(hub, {t["id"]}, lambda: hub.tasks.remove(t))


def decide(hub, eid, ok, note="") -> dict:
    """屋主在面板按同意／退回。同意時重新檢查版本；對不上就標成過期，要 pm 重提。"""
    e = get(hub, eid)
    if e["state"] != "pending":
        raise HubError(f"E{e['id']} 已經處理過了")
    t = _find(hub, e["task"])
    if ok and t and rev(t) == e["rev"]:
        if e["kind"] == "delete":
            e["before"] = copy.deepcopy(t)  # 含提出後新增的備註，還原才完整
            _delete_now(hub, t)
        else:
            _, after, _ = _plan_edit(hub, t, e["after"])
            _guarded(hub, {t["id"]}, lambda: _write_edit(t, after))
        e["state"] = "applied"
    else:
        e["state"] = "stale" if ok else "rejected"
    e.update(decidedAt=now_iso(), note=(note or "").strip()[:500])
    hub.touch("tasks")
    _close_msg(hub, e, OWNER)
    if e["state"] == "applied":
        _announce(hub, e, OWNER)
        return e
    what = "已過期（提出後任務被改過），請重讀再提" if ok else "屋主退回"
    hub.log(f"E{e['id']} {_title(e)}：{what}")
    if hub.agent(e["by"]):
        hub.send(OWNER, e["by"], "info", f"{what}：{_title(e)}", f"E{e['id']}\n{e['note']}", task=t and t["id"], wake=False)
    return e


def withdraw(hub, actor, eid) -> dict:
    need_pm(hub, actor)
    e = get(hub, eid)
    if e["state"] != "pending":
        raise HubError(f"E{e['id']} 不是等待同意的狀態")
    e.update(state="withdrawn", decidedAt=now_iso())
    _close_msg(hub, e, actor)
    hub.log(f"E{e['id']} {_title(e)}：{hub.who(actor)}撤回")
    return e


def undo(hub, actor, eid, reason="") -> dict:
    """還原一筆已生效的修改。之後又改過的不自動還原；還原等於刪除時，pm 做一樣要屋主同意。"""
    if actor != OWNER:
        need_pm(hub, actor)
    e = get(hub, eid)
    if e["state"] != "applied" or e.get("undoneBy"):
        raise HubError(f"E{e['id']} 不能還原（{'已經還原過' if e.get('undoneBy') else '沒有生效'}）")
    reason = (reason or "").strip()[:500] or f"還原 E{e['id']}"
    t = _find(hub, e["task"])
    if e["kind"] == "delete":
        if t:
            raise HubError(f"{e['task']} 這個代號已經有任務，不能還原")
        back = copy.deepcopy(e["before"])
        _guarded(hub, {back["id"]}, lambda: hub.tasks.append(back))
        r = _record(hub, actor, "add", back["id"], reason, {}, copy.deepcopy(back), "applied", name=back["name"], revAfter=rev(back))
        _announce(hub, r, actor)
    elif not t:
        raise HubError(f"{e['task']} 已經不存在")
    elif e["kind"] == "add":
        if rev(t) != e.get("revAfter"):
            raise HubError(f"{t['id']} 新增後又改過，不自動還原，請改用 task delete")
        _can_delete(hub, t)
        before = copy.deepcopy(t)
        if actor != OWNER:
            return _propose(hub, actor, "delete", t, reason, before, {}, ["還原新增＝刪除任務"])
        _delete_now(hub, t)
        r = _record(hub, actor, "delete", before["id"], reason, before, {}, "applied", name=before["name"])
        _announce(hub, r, actor)
    else:
        cur = {k: [a["text"] for a in t.get("acceptance", [])] if k == "acceptance" else t.get(k) for k in e["after"]}
        diff = [LABEL[k] for k in e["after"] if cur[k] != e["after"][k]]
        if diff:
            raise HubError(f"這些欄位之後又改過，不自動還原：{'、'.join(diff)}")
        r = _edit(hub, actor, t, {k: ([] if k in ("deps", "collab") else "") if v is None else v for k, v in e["before"].items()}, reason)
        if r["state"] != "applied":
            return r
    e["undoneBy"] = r["id"]
    return r
