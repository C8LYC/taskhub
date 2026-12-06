"""任務新增／修改／刪除的測試：python TaskHub/app/test_taskedit.py。在暫存資料夾的副本跑，不動真資料。"""
import json, os, shutil, subprocess, sys, tempfile, threading, urllib.request, urllib.error
from pathlib import Path
SRC = Path(__file__).resolve().parent.parent
TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
C = os.path.realpath(TMP.name)
for d in ("app", "config"):
    shutil.copytree(SRC / d, Path(C) / d, ignore=shutil.ignore_patterns("__pycache__"))
if (Path(C) / "config/roles.default.json").exists():
    shutil.copy(Path(C) / "config/roles.default.json", C + "/config/roles.json")
os.mkdir(C + "/data")
def T(i, st="todo", deps=(), acc=(("a", False), ("b", False)), who=""):
    return {"id": i, "name": "名" + i, "phase": 1, "folder": "f", "deps": list(deps), "desc": "說明", "scope": "範圍", "outOfScope": "", "contract": "契約",
            "gate": "", "acceptance": [{"text": t, "ok": o} for t, o in acc], "status": st, "assignee": who, "role": "qa", "collab": [], "notes": ""}
TASKS = C + "/data/tasks.json"
def fresh():
    db = {"phases": {"1": "x", "2": "y"}, "policy": {"autoAccept": True}, "history": [], "tasks": [
        T("T01", "done"), T("T02", deps=["T01"]), T("T03", deps=["T02"]), T("T04", "in_progress", who="hub-1", acc=(("a", True), ("b", False))),
        T("T05", "review", who="hub-1"), T("T06")]}
    Path(TASKS).write_text(json.dumps(db, ensure_ascii=False), encoding="utf8")
    Path(C + "/data/messages.json").write_text('{"next": 1, "messages": []}')
fresh()
sys.stdout.reconfigure(encoding="utf8")
os.environ["TASKHUB_PORT"] = "8791"
os.environ.pop("TASKHUB_AGENT", None)
sys.path.insert(0, C + "/app")
import hubcore as hc, taskedit as te
assert os.path.normcase(str(hc.DATA)).startswith(os.path.normcase(os.path.abspath(C))), hc.DATA
n = 0
def ok(c, what):
    global n; n += 1
    print("ok " if c else "FAIL", what)
    if not c: sys.exit(1)
def raw(): return Path(TASKS).read_bytes()
def H(): return hc.Hub()
def R(i): return te.rev(H().task(i))
def cli(*a, data=None, who="pm-1", env2=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("TASKHUB")}
    env.update(PYTHONIOENCODING="utf8", PYTHONUTF8="1", **(env2 or {}))
    return subprocess.run([sys.executable, C + "/app/hub.py", "--as", who, "task", *a], input=json.dumps(data, ensure_ascii=False) if data is not None else "",
                          capture_output=True, text=True, encoding="utf8", env=env)
def edit(i, d, r=None, **k): return cli("edit", i, "--file", "-", "--rev", r or R(i), "--reason", "因為", data=d, **k)
def add(d, **k): return cli("add", "--file", "-", "--reason", "因為", data=d, **k)
def refused(fn, what):
    b = raw(); r = fn(); ok(r.returncode == 1 and "Traceback" not in r.stderr and raw() == b, f"擋下：{what}｜{(r.stderr + r.stdout).strip()[-300:]}")
def good(r, w, what): ok(r.returncode == 0 and w in r.stdout, f"{what}｜{(r.stdout + r.stderr).strip()[-300:]}")
def mails(to): return [m for m in H().msgs["messages"] if m["to"] == to]
N = {"id": "T10", "name": "新", "desc": "d", "acceptance": ["x"], "role": "qa", "phase": 1}
with hc.transaction() as h: h.touch("team")

# 新增
good(add({**N, "deps": ["T06"]}), "已生效", "新增直接生效")
t = H().task("T10"); ok(t["status"] == "todo" and t["assignee"] == "" and t["acceptance"] == [{"text": "x", "ok": False}], "新任務狀態固定")
ok(len(mails("owner")) == 1 and mails("owner")[0]["type"] == "info", "屋主收到通知")
good(add([{**N, "id": "T11", "deps": ["T12"]}, {**N, "id": "T12"}]), "T12", "同批互相依賴")
for d, w in (({**N}, "代號重複"), ({**N, "id": "m10"}, "代號小寫"), ({**N, "id": "../x"}, "代號格式"), ({**N, "id": "T20", "deps": ["T99"]}, "依賴不存在"),
             ([{**N, "id": "T20", "deps": ["T21"]}, {**N, "id": "T21", "deps": ["T20"]}], "循環（整批不動）"), ({**N, "id": "T20", "acceptance": []}, "驗收空"),
             ({**N, "id": "T20", "acceptance": [" "]}, "驗收空白"), ({**N, "id": "T20", "status": "done"}, "帶狀態"), ({**N, "id": "T20", "assignee": "pm-1"}, "帶負責人"),
             ({**N, "id": "T20", "role": "zz"}, "角色"), ({**N, "id": "T20", "phase": 9}, "階段"), ({**N, "id": "T20", "phase": True}, "階段布林"), ({**N, "id": "T20", "name": ""}, "名稱空"),
             ({**N, "id": "T20", "acceptance": [{"text": "x", "ok": True}]}, "帶勾選"), ([{**N, "id": "T20"}, {**N, "id": "T20"}], "同批重複"), ("x", "不是物件")):
    refused(lambda: add(d), "新增 " + w)
refused(lambda: add({**N, "id": "T20"}, who="qa-1"), "不是 pm")
refused(lambda: add({**N, "id": "T20"}, env2={"TASKHUB_AGENT": "qa-1"}), "冒用 pm 名字")
refused(lambda: add({**N, "id": "T20"}, who="owner"), "CLI 冒用屋主")

# 修改
fresh(); b4 = {x["id"]: x for x in H().tasks}
good(edit("T02", {"desc": "新說明", "acceptance": ["a", "b", "c"], "scope": "改範圍"}), "已生效", "修改與加驗收直接生效")
h = H(); ok(h.task("T02")["desc"] == "新說明" and [a["text"] for a in h.task("T02")["acceptance"]] == ["a", "b", "c"], "有寫入")
ok(all(h.task(i) == b4[i] for i in b4 if i != "T02"), "其他任務沒變")
good(edit("T04", {"desc": "改"}), "已生效", "進行中改說明")
ok(mails("hub-1") and mails("@qa") and "改" in mails("@qa")[0]["body"], "進行中：通知負責人與 QA")
good(edit("T04", {"acceptance": ["a", "b", "c"]}), "已生效", "加驗收")
ok([a["ok"] for a in H().task("T04")["acceptance"]] == [True, False, False], "勾選保留，新增未勾")
for i, d, w in (("T04", {"acceptance": ["b", "c"]}, "刪已勾驗收"), ("T04", {"acceptance": ["a2", "b", "c"]}, "改已勾驗收"), ("T04", {"deps": ["T02"]}, "進行中加未完成依賴"),
                ("T05", {"desc": "x"}, "驗收中"), ("T01", {"desc": "x"}, "已完成"), ("T02", {"status": "done"}, "改狀態"), ("T02", {"assignee": "x"}, "改負責人"),
                ("T02", {"notes": "x"}, "改備註"), ("T02", {"folder": "x"}, "改資料夾"), ("T02", {"policy": {}}, "改規則"), ("T02", {"deps": ["T01", "T03"]}, "循環"), ("T02", {"deps": ["T02", "T01"]}, "依賴自己"),
                ("T02", {"desc": "新說明"}, "沒有變化"), ("T02", {}, "空物件"), ("T02", {"acceptance": []}, "驗收清空"), ("T02", {"name": ""}, "名稱清空")):
    refused(lambda: edit(i, d), "修改 " + w)
old = R("T02"); good(edit("T02", {"desc": "v2"}), "已生效", "先改一次"); refused(lambda: edit("T02", {"desc": "v3"}, r=old), "版本過期")
r = R("T02")
with hc.transaction() as h: h.add_note(h.task("T02"), "qa-1", "備註")
ok(R("T02") == r, "加備註不影響版本")
refused(lambda: edit("T02", {"desc": "x"}, who="qa-1"), "修改不是 pm")

# 等同意
for d, w in (({"acceptance": ["a"]}, "刪驗收"), ({"acceptance": ["a", "b改"]}, "改寫驗收"), ({"acceptance": ["b", "a"]}, "重排驗收"), ({"scope": " "}, "清空"), ({"deps": []}, "移除依賴"), ({"desc": "字", "contract": ""}, "混合整筆")):
    fresh(); b = H().task("T02"); good(edit("T02", d), "等屋主", "等同意：" + w); ok(H().task("T02") == b, "還沒動"); ok([m["type"] for m in mails("owner")] == ["request"], "屋主收到請求")
refused(lambda: edit("T02", {"acceptance": ["a"]}), "同任務已有待同意")
fresh(); refused(lambda: edit("T02", {"deps": ["T03"]}), "移除依賴又循環，草案也擋")
refused(lambda: cli("delete", "T02", "--rev", R("T02"), "--reason", "x"), "刪有人依賴"); refused(lambda: cli("delete", "T04", "--rev", R("T04"), "--reason", "x"), "刪進行中")

# 面板（真的伺服器）
import server
from http.server import ThreadingHTTPServer
srv = ThreadingHTTPServer(("127.0.0.1", 8791), server.Handler); threading.Thread(target=srv.serve_forever, daemon=True).start()
def api(p, method="POST", body=None, **hd):
    hd = {k.replace("_", "-"): v for k, v in hd.items()}
    q = urllib.request.Request("http://127.0.0.1:8791" + p, json.dumps(body or {}).encode(), {"Content-Type": "application/json", **hd}, method=method)
    try:
        with urllib.request.urlopen(q) as r: return r.status, json.load(r)
    except urllib.error.HTTPError as e: return e.code, e.read().decode()
def last(): return te.edits(H())[0]
good(cli("delete", "T03", "--rev", R("T03"), "--reason", "不要了"), "等屋主", "提出刪除")
with hc.transaction() as h: h.send("qa-1", "pm-1", "question", "舊信", "x", task="T03")
s, _ = api("/api/edits/1/apply"); ok(s == 200 and not any(t["id"] == "T03" for t in H().tasks), "同意 → 刪除")
ok(not any(hc.Hub.owner_pending(m) for m in mails("owner") if m["subject"].startswith("請同意")), "請求信自動處理"); ok(any("屋主已同意" in m["subject"] for m in mails("pm-1")), "通知 pm")
ok(api("/api/edits/1/apply")[0] != 200, "重按擋下")
with hc.transaction() as h: h.reply("pm-1", [m["id"] for m in h.msgs["messages"] if m["subject"] == "舊信"][0], "好")
ok(True, "被刪任務的舊信還能回")
s, _ = api("/api/edits/1/undo"); ok(s == 200 and H().task("T03")["deps"] == ["T02"], "還原刪除")
ok(api("/api/edits/1/undo")[0] != 200, "不能還原兩次")
fresh(); edit("T02", {"acceptance": ["a"]}); e = last()
with hc.transaction() as h: h.task("T02")["desc"] = "別人改"; h.touch("tasks")
s, _ = api(f"/api/edits/{e['id']}/apply"); ok(s == 200 and last()["state"] == "stale" and len(H().task("T02")["acceptance"]) == 2, "版本變了 → 過期不套用")
edit("T02", {"acceptance": ["a"]}); e = last(); api(f"/api/edits/{e['id']}/reject", body={"note": "不行"}); ok(last()["state"] == "rejected" and any("不行" in m["body"] for m in mails("pm-1")), "退回附理由")
edit("T02", {"acceptance": ["a"]}); e = last(); good(cli("withdraw", f"E{e['id']}"), "已撤回", "撤回"); ok(api(f"/api/edits/{e['id']}/apply")[0] != 200, "撤回後不能同意")
edit("T02", {"acceptance": ["a"]}); e = last(); api(f"/api/edits/{e['id']}/apply"); ok([a["text"] for a in H().task("T02")["acceptance"]] == ["a"], "同意 → 刪驗收")
good(cli("undo", f"E{e['id']}", "--reason", "還原"), "已生效", "還原刪驗收＝新增，直接生效"); ok([a["text"] for a in H().task("T02")["acceptance"]] == ["a", "b"], "驗收回來")
edit("T02", {"acceptance": ["a", "b", "c"]}); good(cli("undo", f"E{last()['id']}", "--reason", "還原"), "等屋主", "還原新增的驗收＝刪除，要同意")
add({**N}); good(cli("undo", f"E{last()['id']}", "--reason", "還原"), "等屋主", "還原新增任務＝刪除，要同意")
edit("T06", {"desc": "1"}); e = last(); edit("T06", {"desc": "2"}); refused(lambda: cli("undo", f"E{e['id']}", "--reason", "x"), "之後又改過不還原")
e = last(); s, _ = api(f"/api/edits/{e['id']}/undo"); ok(s == 200 and H().task("T06")["desc"] == "1", "屋主在面板還原修改")
refused(lambda: cli("undo", f"E{e['id']}", "--reason", "x"), "已還原過")
ok(api("/api/edits/99/apply")[0] != 200, "不存在的編號")
ok(api("/api/edits/1/apply", Origin="http://evil.example")[0] == 403, "跨站請求擋下")
# 面板整份存檔不蓋掉紀錄
db = H().tasks_db; cnt = len(db["edits"]); db["edits"] = []; et = hc.etag(hc.read_bytes(hc.F_TASKS))
s, _ = api("/api/tasks", "PUT", db, If_Match=et); ok(s == 200 and len(te.edits(H())) == cnt, "面板存檔／匯入不蓋掉修改紀錄")
db["tasks"][0]["notes"] = "新"
s, _ = api("/api/tasks", "PUT", db, If_Match="舊".encode().hex()); ok(s == 409, "面板舊版本存檔被擋")
# 同時寫入
fresh(); r = R("T06"); rs = []
ths = [threading.Thread(target=lambda i=i: rs.append(edit("T06", {"desc": f"t{i}"}, r=r).returncode)) for i in range(4)]
[x.start() for x in ths]; [x.join() for x in ths]
ok(sorted(rs) == [0, 1, 1, 1] and len(te.edits(H())) == 1, "同時修改同一任務只有一個成功")
ok("版本" in cli("show", "T06").stdout and "說明" in cli("edits", "T06").stdout, "show／edits 指令")
srv.shutdown()
print(n, "項全部通過")
