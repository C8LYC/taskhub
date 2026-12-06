"""安裝到專案：建立空的 data/，把 hooks 合併進專案的 .claude/settings.json（先備份、不覆蓋既有設定）。

  python TaskHub/app/install.py [--project 專案名稱] [--roles 設定檔.json] [--dry-run]

可以重複執行：已經有的任務資料、權限與 hooks 不會被改動或重複加入。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
HOME = Path(__file__).resolve().parent.parent
ROOT = HOME.parent
PY = "python" if os.name == "nt" else "python3"


def merge(cur: dict, add: dict) -> tuple[dict, list]:
    """回傳（合併後的設定, 新增了什麼）。只加不改。"""
    out, notes = json.loads(json.dumps(cur)), []
    allow = out.setdefault("permissions", {}).setdefault("allow", [])
    for rule in add.get("permissions", {}).get("allow", []):
        if rule not in allow:
            allow.append(rule)
            notes.append(f"權限 {rule}")
    hooks = out.setdefault("hooks", {})
    for event, groups in add.get("hooks", {}).items():
        have = {h.get("command") for g in hooks.get(event, []) for h in g.get("hooks", [])}
        for g in groups:
            if not all(h.get("command") in have for h in g["hooks"]):
                hooks.setdefault(event, []).append(g)
                notes.append(f"hook {event}")
    return out, notes


COLORS = ["#4f8a4b", "#3a8fd6", "#e8873a", "#c9658f", "#8a6d4b", "#6b4bb8", "#3aa0b8", "#c8453b"]


def build_roles(spec: dict, old: dict, used: set) -> list:
    """依設定檔產生 roles.json 的內容；有問題丟 ValueError（還沒寫任何檔案）。"""
    if not isinstance(spec, dict) or not isinstance(spec.get("roles"), list) or not spec["roles"]:
        raise ValueError("需要 roles 陣列")
    base = {r["id"]: r for r in old.get("roles", [])}
    items = [dict(x) if isinstance(x, dict) else {} for x in spec["roles"]]
    if not any(x.get("id") == "hub" for x in items):
        items.append({"id": "hub"})
    out, seen, owners = [], set(), {}
    for n, x in enumerate(items):
        rid = x.get("id")
        if not isinstance(rid, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,20}", rid) or re.search(r"-\d+$", rid) or rid in ("owner", "all", "taskhub"):
            raise ValueError(f"角色 id 不正確：{rid!r}（小寫英文開頭，可用數字與 -，不能用 -數字 結尾或保留字）")
        if rid in seen:
            raise ValueError(f"角色 id 重複：{rid}")
        seen.add(rid)
        b = dict(base.get(rid, {}))
        title = x.get("title") or b.get("title") or rid
        job = x.get("nickname") or b.get("nickname") or title
        names = x.get("names") or b.get("members") or ["我是" + job]
        color = x.get("color") or b.get("color") or COLORS[n % len(COLORS)]
        duties = x.get("duties") or b.get("duties") or []
        if not all(isinstance(v, str) for v in (title, job, color)) or not all(isinstance(v, list) and all(isinstance(i, str) and i.strip() for i in v) for v in (names, duties)):
            raise ValueError(f"{rid}：title、nickname、color 要是文字，names、duties 要是文字陣列")
        for nm in (v.strip() for v in names):
            if nm.lower() in owners:
                raise ValueError(f"名字重複：{nm}（{owners[nm.lower()]}、{rid}），每位成員的名字要不同")
            owners[nm.lower()] = rid
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            raise ValueError(f"{rid}：color 要像 #3a8fd6")
        b.update(id=rid, title=title, nickname=job, members=names, color=color, duties=duties, station=b.get("station", ""),
                 maxAgents=max(len(names), int(b.get("maxAgents") or 1)))
        if x.get("folder"):
            b["folder"] = str(x["folder"])
        out.append(b)
    miss = {"pm", "qa"} - seen
    if miss:
        raise ValueError("缺少必要角色：" + "、".join(sorted(miss)))
    if used - seen:
        raise ValueError("這些角色還有任務或成員在用，不能拿掉：" + "、".join(sorted(used - seen)))
    return out


def role_md(r: dict) -> str:
    lines = [f"# 你的角色：{r['title']}（{r['id']}）", ""]
    if r.get("folder"):
        lines.append(f"負責的資料夾：`{r['folder']}`。要改其他地方先寄信。")
    lines += [f"- {d}" for d in r["duties"]] or ["- （請在這裡寫下這個角色的職責）"]
    return "\n".join(lines + ["- 不清楚就問 `@pm`，不要猜。", ""])


def backup(p: Path):
    b = p.with_name(f"{p.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copyfile(p, b)
    print(f"備份：{b}")


def read(p: Path, default):
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8-sig") or "{}")
    except ValueError as e:
        raise ValueError(f"{p} 不是正確的 JSON：{e}") from None


def main(argv=None) -> int:
    for st in (sys.stdout, sys.stderr):
        st.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="安裝 TaskHub 到這個專案")
    ap.add_argument("--project")
    ap.add_argument("--roles", help="角色設定檔（JSON）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    f_roles, spec, new_roles = HOME / "config" / "roles.json", {}, None
    if a.roles:
        try:
            spec = json.loads(Path(a.roles).read_text(encoding="utf-8-sig"))
            db, team = read(HOME / "data" / "tasks.json", {}), read(HOME / "data" / "team.json", {})
            used = {t.get("role") for t in db.get("tasks", []) if t.get("role") and t.get("status") != "done"}
            used |= {m["role"] for m in team.get("agents", {}).values() if m.get("state") not in (None, "resting", "offline")}
            new_roles = build_roles(spec, read(f_roles, {}), used)
        except (OSError, ValueError) as e:
            print(f"✖ 角色設定檔有問題，沒有改動任何東西：{e}")
            return 1
    project = a.project or (spec.get("project") if isinstance(spec, dict) else None) or ROOT.name
    raw = (HOME / "config" / "claude-settings.json").read_text(encoding="utf-8-sig")
    if PY != "python":
        raw = raw.replace("python ", PY + " ")
    add = json.loads(raw)
    target = ROOT / ".claude" / "settings.json"
    cur = {}
    if target.exists():
        try:
            cur = json.loads(target.read_text(encoding="utf-8-sig") or "{}")
        except ValueError as e:
            print(f"✖ {target} 不是正確的 JSON，沒有改動任何東西：{e}")
            return 1
    out, notes = merge(cur, add)
    print("會加入：" + ("、".join(notes) or "（沒有，已經裝好）"))
    tasks = HOME / "data" / "tasks.json"
    if not tasks.exists():
        print(f"會建立：{tasks}")
    if new_roles:
        print("角色會變成：" + "、".join(f"{r['id']}（{'／'.join(r['members'])}）" for r in new_roles))
    if a.dry_run:
        return 0
    if new_roles:
        if f_roles.exists():
            backup(f_roles)
        f_roles.write_text(json.dumps({"roles": new_roles}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for r in new_roles:
            md = HOME / "config" / "roles" / f"{r['id']}.md"
            if not md.exists():
                md.write_text(role_md(r), encoding="utf-8")
                print(f"產生：{md}")
    if notes:
        target.parent.mkdir(exist_ok=True)
        if target.exists():
            backup(target)
        target.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (HOME / "data" / "handoffs").mkdir(parents=True, exist_ok=True)
    if not tasks.exists():
        tasks.write_text(json.dumps({"project": project, "tasks": [], "history": []}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("改名：編輯 TaskHub/config/roles.json 的 members，把「我是…」換成你要的名字。")
    print("分派角色：職責寫在 TaskHub/config/roles/<角色id>.md；任務在面板上或請 pm 分派給成員。")
    print("✔ 完成。接著執行 " + ("TaskHub\\TaskHub.bat" if os.name == "nt" else "sh TaskHub/taskhub.sh"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
