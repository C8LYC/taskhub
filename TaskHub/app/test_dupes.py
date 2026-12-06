""" 同名 Claude 對話偵測與關閉的測試（不碰真的程序）。"""
import json, os, sys, tempfile
sys.path.insert(0, os.path.dirname(__file__))
import proc

fails = 0
def ok(c, m):
    global fails
    print(("ok  " if c else "FAIL ") + m)
    fails += 0 if c else 1

d = tempfile.mkdtemp()
def sess(pid, name, kind="interactive", status="idle"):
    with open(os.path.join(d, f"{pid}.json"), "w", encoding="utf-8") as f:
        json.dump({"pid": pid, "name": name, "kind": kind, "status": status, "sessionId": f"s{pid}"}, f)
sess(1, "dev-2"); sess(2, "dev-2", status="busy"); sess(3, "pm-1"); sess(4, "dev-2", kind="print"); sess(5, "dev-3")
open(os.path.join(d, "bad.json"), "w").write("{")
proc.alive = lambda pid, created=None, exe=None: pid != 5   # 5 已經結束
rows = proc.claude_sessions(root=d)
ok(sorted(r["pid"] for r in rows) == [1, 2, 3], "只列活著的 interactive 對話（略過 print、已結束、壞檔）")
ok([r["pid"] for r in proc.claude_sessions("dev-2", root=d)] == [1, 2], "依名稱過濾")
agents = {"dev-2": {"proc": {"claude": 2}}, "pm-1": {}, "dev-3": {}}
dp = proc.dupes(agents, rows)
ok(list(dp) == ["dev-2"] and {x["pid"]: x["registered"] for x in dp["dev-2"]} == {1: False, 2: True}, "只標同名重複，並標出登記的 pid")
try:
    proc.kill_dupe("dev-2", 2, agents, rows); ok(False, "登記的 pid 不能關")
except ValueError:
    ok(True, "登記的 pid 不能關")
try:
    proc.kill_dupe("pm-1", 3, agents, rows); ok(False, "沒重複不能關")
except ValueError:
    ok(True, "沒有重複的成員不能關")
proc.busy_children = lambda p, *a, **k: [{"label": "Build"}]
try:
    proc.kill_dupe("dev-2", 1, agents, rows); ok(False, "有背景子程序拒絕")
except ValueError as e:
    ok("背景程序" in str(e), "有背景子程序拒絕")
calls = []
proc.busy_children = lambda p, *a, **k: []
proc.subprocess.run = lambda cmd, **k: calls.append(cmd)
msg = proc.kill_dupe("dev-2", 1, agents, rows)
ok(calls and calls[0][-1] == "1" and "已關掉" in msg, "無子程序 → taskkill 非登記 pid")
print("全部通過" if not fails else f"{fails} 項失敗")
sys.exit(1 if fails else 0)
