"""一次跑完 app/ 底下所有 test_*.py，印出摘要（只列失敗的細節）。

  python TaskHub/app/run_tests.py            全部
  python TaskHub/app/run_tests.py wake pause 只跑名稱含這些字的

每個測試檔都在暫存資料夾的小屋副本裡跑，不會動到 TaskHub/data/。結束碼：0 全部通過；1 有失敗。
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
APP = Path(__file__).resolve().parent


def main(argv: list[str]) -> int:
    for st in (sys.stdout, sys.stderr):
        st.reconfigure(encoding="utf-8")
    files = sorted(APP.glob("test_*.py"))
    if argv:
        files = [f for f in files if any(a in f.name for a in argv)]
    if not files:
        print("沒有符合的測試檔。")
        return 1
    failed = []
    for f in files:
        t = time.time()
        try:
            r = subprocess.run([sys.executable, str(f)], capture_output=True, timeout=600, cwd=str(APP))
            rc, out = r.returncode, (r.stdout + r.stderr)
        except subprocess.TimeoutExpired:
            rc, out = 1, b"timeout (600s)"
        text = out.decode("utf-8", "replace")
        print(f"{'ok  ' if rc == 0 else 'FAIL'} {f.name}（{time.time() - t:.0f} 秒）")
        if rc:
            failed.append(f.name)
            print("\n".join("     " + ln for ln in text.strip().splitlines()[-12:]))
    print(f"\n{len(files) - len(failed)}／{len(files)} 個測試檔通過" + (f"；失敗：{'、'.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
