""" 電腦通知測試：python test_notify.py（放在 TaskHub/app/ 旁邊執行）。用暫存資料，不跳真的通知。"""
import os
import shutil
import sys
import tempfile
import xml.dom.minidom
from pathlib import Path

APP = Path(__file__).resolve().parent
T = Path(tempfile.mkdtemp())
shutil.copytree(APP.parent / "config", T / "config")
shutil.copytree(APP, T / "app", ignore=shutil.ignore_patterns("__pycache__"))
(T / "data").mkdir()
shutil.copy(APP / "testdata" / "tasks.json", T / "data")
sys.path.insert(0, str(T / "app"))
sys.stdout.reconfigure(encoding="utf8")
import hubcore  # noqa: E402
import notify as nt  # noqa: E402

assert str(hubcore.DATA).startswith(str(T)), hubcore.DATA
n = 0


def ok(cond, label):
    global n
    assert cond, label
    n += 1
    print("ok ", label)


shown, fail = [], []
real_toast = nt.toast


def fake(title, message):
    if fail:
        raise OSError("壞掉")
    shown.append((title, message))


nt.toast = fake


def send(to="owner", subject="主旨", frm="pm-1"):
    with hubcore.transaction() as h:
        h.send(frm, to, "info", subject, "內文秘密")


send(subject="舊信")
nt.desktop_tick()
ok(not shown and nt.load()["desktopLastId"] is not None, "第一次啟用不補舊信")
send(subject="新信")
nt.desktop_tick()
ok(len(shown) == 1 and "新信" in shown[0][1] and "內文秘密" not in str(shown), "寄給屋主跳一則、不含內文")
nt.desktop_tick()
ok(len(shown) == 1, "同一封不重跳")
send(to="dev-1", frm="pm-1")
nt.desktop_tick()
ok(len(shown) == 1, "agent 之間的信不跳")
for i in range(6):
    send(subject=f"批次{i}")
nt.desktop_tick()
ok(len(shown) == 2 and "6" in shown[1][0] and "批次5" in shown[1][1], "超過 4 封合併")
fail.append(1)
before = nt.load()["desktopLastId"]
send(subject="失敗的")
nt.desktop_tick()
c = nt.load()
ok(c["desktopLastId"] == before and c["desktopError"] == "壞掉", "失敗不前進、記錯誤")
fail.clear()
nt.desktop_tick()
ok(len(shown) == 2, "一分鐘內不重試")
c = nt.load()
c["desktopErrorAt"] = "2000-01-01T00:00:00"
nt.save(c)
nt.desktop_tick()
ok(len(shown) == 3 and nt.load()["desktopError"] is None, "之後重試成功、清錯誤")
nt.update({"desktop": False})
send(subject="關閉中")
nt.desktop_tick()
ok(len(shown) == 3, "關閉時不跳")
nt.update({"desktop": True})
nt.desktop_tick()
ok(len(shown) == 3, "重新開啟不補關閉期間的信")
nt.tick()
ok(nt.load()["desktop"] is True and nt.load()["desktopLastId"] is not None and not nt.load()["enabled"], "手機推播未開啟、設定互不影響")
ok("desktop" in nt.public(nt.load()), "public 有 desktop")
x = nt.toast_xml('a"<b>&', "x\x00\x1b</text><actions/>'$(calc)")
d = xml.dom.minidom.parseString(x)
ok(len(d.getElementsByTagName("text")) == 3 and not d.getElementsByTagName("actions"), "XML 跳脫、無法注入元素")
nt.toast = real_toast
shutil.rmtree(T, ignore_errors=True)
print(f"全部 {n} 項通過")
