"""hub.py help 主題與精簡 PROTOCOL 的測試：python TaskHub/app/test_help.py（唯讀，不動資料）。"""
import re, subprocess, sys
from pathlib import Path
sys.stdout.reconfigure(encoding="utf8")
ROOT = Path(__file__).resolve().parent.parent
HUB = [sys.executable, str(ROOT / "app" / "hub.py")]


def run(*a):
    return subprocess.run(HUB + list(a), capture_output=True, text=True, encoding="utf8")


topics = sorted(p.stem for p in (ROOT / "config" / "help").glob("*.md"))
assert {"model", "members", "gemini", "usage", "closing", "task-edit"} <= set(topics), topics
listing = run("help")
assert listing.returncode == 0 and all(t in listing.stdout for t in topics), listing.stdout
for t in topics:
    r = run("help", t)
    assert r.returncode == 0 and len(r.stdout) > 80, t
assert run("help", "nope").returncode != 0
proto = (ROOT / "config" / "PROTOCOL.md").read_text(encoding="utf8")
assert len(proto) < 5500, len(proto)
for t in topics:  # PROTOCOL 要指到每個主題
    assert f"`{t}`" in proto, t
# 搬走的規則關鍵字不可遺失
joined = "\n".join((ROOT / "config" / "help" / f"{t}.md").read_text(encoding="utf8") for t in topics)
for k in ("--now", "SendMessage", "handback", "97%", "收工", "task undo", "--rev"):
    assert k in joined, k
print("OK", len(proto), topics)
