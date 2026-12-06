"""收工後自動關視窗的測試：python TaskHub/app/test_closing.py。在暫存資料夾的副本跑，不動真資料、不會真的關程式。"""
import json, os, shutil, sys, tempfile
from pathlib import Path
SRC = Path(__file__).resolve().parent.parent
TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
C = os.path.realpath(TMP.name)
for d in ("app", "config"):
    shutil.copytree(SRC / d, Path(C) / d, ignore=shutil.ignore_patterns("__pycache__"))
if (Path(C) / "config/roles.default.json").exists():
    shutil.copy(Path(C) / "config/roles.default.json", C + "/config/roles.json")
os.mkdir(C + "/data")
Path(C + "/data/tasks.json").write_text('{"history": [], "tasks": []}')
sys.stdout.reconfigure(encoding="utf8")
os.environ.pop("TASKHUB_AGENT", None)
sys.path.insert(0, C + "/app")
import hubcore as hc, proc, server
assert os.path.normcase(str(hc.DATA)).startswith(os.path.normcase(os.path.abspath(C))), hc.DATA
LIVE, KILLED = set(), []
proc.status = lambda p: {"kind": "ok" if p and p.get("claude") in LIVE else "none"}
proc.kill = lambda p: KILLED.append(p["claude"]) or [f"claude({p['claude']})"]
n = 0
def ok(c, what):
    global n; n += 1
    print("ok " if c else "FAIL", what)
    if not c: sys.exit(1)
with hc.transaction() as h: h.touch("team")
A, B, D, E = list(hc.Hub().team["agents"])[:4]   # A、B 醒著；D 停著但視窗開著；E 沒有小屋的視窗
def setup(auto=True):
    LIVE.clear(); LIVE.update({A, B, D}); KILLED.clear()
    with hc.transaction() as h:
        h.msgs = {"next": 1, "messages": []}; h.touch("msgs")
        for k, a in h.team["agents"].items():
            a.update(state="resting", lastSeen=hc.now_iso()); a.pop("proc", None)
        for k, st in ((A, "working"), (B, "idle"), (D, "asleep"), (E, "working")):
            h.team["agents"][k]["state"] = st
            if k != E: h.team["agents"][k]["proc"] = {"claude": k}
        return server.start_closing(h, auto_close=auto)
def due(): return server.closing_due(hc.Hub())
def said(who):
    with hc.transaction() as h: h.send(who, hc.OWNER, "info", "已收工", "x")
def state(who, st):
    with hc.transaction() as h: h.team["agents"][who]["state"] = st; h.touch("team")
def tick():
    for x in due():
        with hc.transaction() as h:
            h.team["closing"].setdefault("closed", []).append(x); h.touch("team")
        server.kill_agent(x)

r = setup()
ok(sorted(r) == sorted([A, B, E]), "收工信寄給醒著的人")
ok(due() == [D], "原本就停著、視窗開著的馬上可以關")
said(A); ok(A not in due(), "回了已收工但還在跑 → 不關")
state(A, "idle"); ok(A in due(), "回了已收工、回合結束 → 關")
ok(B not in due(), "待命中但還沒回已收工 → 不關")
said(E); state(E, "idle"); ok(E not in due(), "不是小屋開的視窗 → 關不掉，不關")
tick(); ok(sorted(KILLED) == sorted([A, D]), "只關可以關的")
st = hc.Hub().team["agents"]; ok(st[A]["state"] == "resting" and "proc" not in st[A], "關掉後改回休息")
KILLED.clear(); tick(); ok(not KILLED, "不重複關")
state(B, "resting"); ok(B in due(), "還沒回信但已經停下（視窗被關或 SessionEnd）也算")
ok(any("收工後自動關掉" in x["text"] for x in hc.Hub().tasks_db["history"]), "紀錄寫成自動關掉")
setup(auto=False); said(A); state(A, "idle"); ok(due() == [], "沒勾自動關 → 一個都不關")
setup(); state(A, "limited"); said(A); ok(A in due(), "用量上限的視窗收工後也關")
setup()
with hc.transaction() as h: h.send(A, hc.OWNER, "info", "已收工", "x"); h.msgs["messages"][-1]["at"] = "2020-01-01T00:00:00+08:00"
state(A, "idle"); ok(A not in due(), "收工前的舊「已收工」信不算")
# Gemini 接手中的終端收工後自動關（只關 agy 終端，不叫醒 Claude）
GK = []
proc.term_alive = lambda t: bool(t) and t.get("agy") not in GK
proc.busy_children = lambda p, rows=None, key="claude", exe="claude.exe": []
proc.kill_term = lambda t: GK.append(t["agy"]) or [f"agy.exe({t['agy']})"]
setup()
with hc.transaction() as h:
    h.team["agents"][E]["operator"] = {"by": "Gemini", "terms": [{"agy": 777}]}; h.touch("team")
    h.team["closing"]["agents"] = list(h.team["closing"]["agents"]);
gd = lambda: server.closing_gemini_due(hc.Hub())
ok(gd() == [], "Gemini 還沒回已收工 → 不關")
said(E); ok(gd() == [E], "Gemini 回了已收工、終端還開著 → 關")
server.close_gemini_terms(E); ok(GK == [777] and gd() == [] and server.close_gemini_terms(E) == [], "只關 agy 終端一次")
ok(hc.Hub().agent(E).get("operator"), "接手狀態保留")
import importlib; _pr = importlib.reload(proc)
ok(_pr.close_leftover_window(0) == "" and _pr.close_leftover_window(99999999) == "", "補關視窗：沒有／無效的 hwnd 不動作")
print(n, "項全部通過")
