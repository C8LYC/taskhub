"""建立小屋：讀答案檔，把 TaskHub 放進專案（taskhub-setup skill 會呼叫）。不覆蓋已有的檔案，可以重跑。

  python TaskHub/app/init.py --answers answers.json [--dry-run]

結束碼：0 成功；1 答案或環境有問題（沒有改動任何檔案）。
answers.json：{"project", "target"（絕對路徑）, "language", "roles": [{"id","title","members","folder","duties","color"}],
              "port", "mobile", "push", "writeSettings", "claudeMd"}；只有 project、target、roles 必填。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import install as ins  # noqa: E402

HOME = Path(__file__).resolve().parent.parent
KIT = HOME.parent
KEYS = {"project": str, "target": str, "language": str, "roles": list, "port": int, "mobile": bool, "push": bool,
        "writeSettings": bool, "claudeMd": bool}
ROLE_KEYS = {"id": str, "title": str, "nickname": str, "members": list, "folder": str, "duties": list, "color": str}
SKILLS = ("taskhub-handoff", "submit-checklist")
MARK = ("<!-- taskhub:begin -->", "<!-- taskhub:end -->")
CLAUDE_MD = f"""{MARK[0]}
## TaskHub 小屋（多 agent 協作）

任務、分派與信件都透過 `{ins.PY} TaskHub/app/hub.py` 進行。
- 如果你是小屋成員（環境變數 `TASKHUB_AGENT` 有值，或使用者告訴你名字），請遵守 `TaskHub/config/PROTOCOL.md`，每個指令都加 `--as <你的名字>`。
- 不要直接編輯 `TaskHub/data/` 裡的檔案。
{MARK[1]}
"""


def check(ans) -> list:
    err = []
    if not isinstance(ans, dict):
        return ["答案檔要是一個 JSON 物件"]
    err += [f"不認得的欄位：{k}" for k in ans if k not in KEYS]
    for k, ty in KEYS.items():
        if k in ans and (not isinstance(ans[k], ty) or (ty is int and isinstance(ans[k], bool))):
            err.append(f"{k} 的型別不對")
    for k in ("project", "target", "roles"):
        if not ans.get(k):
            err.append(f"缺少 {k}")
    if err:
        return err
    if not 1024 <= ans.get("port", 8765) <= 65535:
        err.append("port 要在 1024–65535")
    t = Path(ans["target"])
    if not t.is_absolute():
        err.append("target 要是絕對路徑")
    elif not t.is_dir():
        err.append(f"target 不存在：{t}")
    for r in ans["roles"]:
        if not isinstance(r, dict):
            err.append("roles 裡每一項都要是物件")
            continue
        err += [f"角色 {r.get('id')}：不認得的欄位 {k}" for k in r if k not in ROLE_KEYS]
        err += [f"角色 {r.get('id')}：{k} 的型別不對" for k, ty in ROLE_KEYS.items() if k in r and not isinstance(r[k], ty)]
        if isinstance(r.get("members"), list) and not 1 <= len(r["members"]) <= 9:
            err.append(f"角色 {r.get('id')}：members 要有 1–9 位")
    return err


def main(argv=None) -> int:
    for st in (sys.stdout, sys.stderr):
        st.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="建立小屋")
    ap.add_argument("--answers", required=True)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)

    def bad(msgs):
        print("✖ 沒有改動任何檔案：\n" + "\n".join(f"  - {m}" for m in msgs))
        return 1
    try:
        ans = json.loads(Path(a.answers).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        return bad([f"讀不到答案檔：{e}"])
    err = check(ans)
    if err:
        return bad(err)
    root = Path(ans["target"]).resolve()
    th, same = root / "TaskHub", root == KIT
    defaults = json.loads((HOME / "config/roles.default.json").read_text(encoding="utf-8"))
    f_roles, f_set, f_md = th / "config/roles.json", root / ".claude/settings.json", root / "CLAUDE.md"
    try:
        spec = {"roles": [{**{k: v for k, v in r.items() if k != "members"}, "names": r.get("members")} for r in ans["roles"]]}
        roles = ins.build_roles(spec, defaults, set())
        cur_roles = ins.read(f_roles, None)
        cur_set = ins.read(f_set, {})
        if not isinstance(cur_set, dict):
            raise ValueError(f"{f_set} 不是物件")
        cfg = (HOME / "config/claude-settings.json").read_text(encoding="utf-8-sig")
        hooks = json.loads(cfg.replace("python ", ins.PY + " ") if ins.PY != "python" else cfg)
        merged, notes = ins.merge(cur_set, hooks)
        md = f_md.read_text(encoding="utf-8-sig") if f_md.exists() else ""
    except (OSError, ValueError, AttributeError, TypeError) as e:
        return bad([str(e)])

    acts, skips = [], []  # acts: (說明, 函式)

    def write(p, text, why="建立"):
        def go():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        acts.append((f"{why} {p}", go))

    def copy(src, dst):
        if dst.exists():
            skips.append(f"{dst}（已存在）")
            return

        def go():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        acts.append((f"建立 {dst}", go))

    if not same:  # roles.json 另外處理；data/ 與 setup skill 不帶
        for src in sorted(HOME.rglob("*")):
            rel = src.relative_to(HOME)
            if src.is_file() and not src.is_symlink() and rel.parts[0] != "data" and "__pycache__" not in rel.parts \
                    and rel.as_posix() not in ("config/roles.json", "config/project.json") and ".bak-" not in src.name:
                copy(src, th / rel)
        for s in SKILLS:
            copy(KIT / ".claude/skills" / s / "SKILL.md", root / ".claude/skills" / s / "SKILL.md")
    want = {"roles": roles}
    if cur_roles is None or cur_roles == defaults:
        if cur_roles != want:
            write(f_roles, json.dumps(want, ensure_ascii=False, indent=2) + "\n", "建立" if cur_roles is None else "改動（原本是出廠預設）")
    elif cur_roles != want:
        skips.append(f"{f_roles}（你改過了；要換掉請用 install.py --roles）")
    for r in roles:
        p, tpl = th / f"config/roles/{r['id']}.md", HOME / f"config/roles/{r['id']}.md"
        if not p.exists() and not tpl.exists():
            write(p, ins.role_md(r))
    p = th / "config/project.json"
    if p.exists():
        skips.append(f"{p}（已存在）")
    else:
        write(p, json.dumps({"port": ans.get("port", 8765), "language": ans.get("language", "zh-TW")}, indent=2) + "\n")
    p = th / "data/tasks.json"
    if p.exists():
        skips.append(f"{p}（已存在）")
    else:
        write(p, json.dumps({"project": ans["project"], "tasks": [], "history": []}, ensure_ascii=False, indent=2) + "\n")
    p = th / ".gitignore"
    if not p.exists():
        write(p, "data/\n__pycache__/\n*.bak-*\n")
    if ans.get("writeSettings") and notes:
        def go():
            if f_set.exists():
                ins.backup(f_set)
            f_set.parent.mkdir(parents=True, exist_ok=True)
            f_set.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        acts.append((f"{'改動（先備份）' if f_set.exists() else '建立'} {f_set}：{'、'.join(notes)}", go))
    if ans.get("claudeMd"):
        if MARK[0] in md:
            skips.append(f"{f_md}（已有 TaskHub 段落）")
        else:
            def go_md():
                with open(f_md, "a", encoding="utf-8") as f:  # 只附加，不動原本的內容
                    f.write(("" if not md else "\n" if md.endswith("\n") else "\n\n") + CLAUDE_MD)
            acts.append((f"{'附加到' if md else '建立'} {f_md}", go_md))

    print(("預覽，不會改動：" if a.dry_run else "執行：") + f"{len(acts)} 項")
    for text, go in acts:
        print("  + " + text)
        if not a.dry_run:
            go()
    for s in skips:
        print("  · 略過 " + s)
    if ans.get("language", "zh-TW") != "zh-TW":
        print("⚠ 介面文字目前只有繁體中文。")
    if not ans.get("writeSettings") and notes:
        print(f"⚠ 沒有寫入 {f_set}。沒有 hooks，信件不會自動送到、狀態不會更新。要自己合併的內容：\n"
              + json.dumps(hooks, ensure_ascii=False, indent=2))
    run = "TaskHub\\TaskHub.bat" if os.name == "nt" else "sh TaskHub/taskhub.sh"
    if ans.get("mobile"):
        print(f"手機：執行 {run} mobile，再按面板的「📱 手機」產生配對碼。")
    if ans.get("push"):
        print("推播：在電腦面板「📱 手機」裡開啟（預設關閉；寄件人與主旨會送到 ntfy 伺服器）。")
    if os.name != "nt":
        print("⚠ Mac／Linux 為實驗性，沒有實作的功能見 TaskHub/docs/PORTING_MAC.md。")
    if not a.dry_run:
        print("改名：編輯 TaskHub/config/roles.json 的 members，把「我是…」換成你要的名字。")
        print("分派角色：職責寫在 TaskHub/config/roles/<角色id>.md；任務在面板上或請 pm 分派給成員。")
        print(f"✔ 完成。到 {root} 執行 {run}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
