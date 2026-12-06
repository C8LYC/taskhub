"""交接文件注入縮減的測試：python TaskHub/app/test_handoff_compact.py。純函式，不碰真資料。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf8")
import hubcore as hc

n = 0


def ok(c, what):
    global n
    n += 1
    print("ok " if c else "FAIL", what)
    if not c:
        sys.exit(1)


def doc(done=900, why=300):
    return ("# T1 交接文件\n\n## 目前狀態\n進行中\n\n## 已完成\n" + "- 完成項目 xx\n" * done
            + "\n## 關鍵決策與理由\n" + "- 理由 yy\n" * why
            + "\n## 如何驗證\n跑 VERIFY_CMD\n\n## 已知問題與風險\n- RISK_X\n\n## 下一步\n1. NEXT_STEP_A\n\n## 相關信件\n- #1\n")


small = doc(5, 5)
ok(hc.handoff_compact(small) == small, "沒超過額度：原文照給")
big = doc()
ok(len(big) > hc.HANDOFF_INJECT, "測試文件確實超過額度")
out = hc.handoff_compact(big)
ok(len(out) <= hc.HANDOFF_INJECT, f"縮減後不超過額度（{len(out)}）")
ok("NEXT_STEP_A" in out and "VERIFY_CMD" in out and "RISK_X" in out and "進行中" in out, "下一步／如何驗證／風險／目前狀態都保留")
ok("為省 token 省略" in out and "已完成" in out.split("為省 token 省略")[1], "省略的段落有註明")
# 優先段落本身很長時，不能把「下一步」擠掉
huge = doc(50, 5).replace("## 如何驗證\n", "## 如何驗證\n" + "- 很長的驗證步驟\n" * 1500)
out2 = hc.handoff_compact(huge)
ok(len(out2) <= hc.HANDOFF_INJECT and "NEXT_STEP_A" in out2, "驗證段超長也不會擠掉下一步")
ok("已截斷" in out2, "超長的優先段落截斷並註明")
# 沒有「## 」段落的怪文件不能爆
ok(len(hc.handoff_compact("x" * 20000)) <= hc.HANDOFF_INJECT + 200, "沒有段落的文件也不爆")
print(n, "項全部通過")
