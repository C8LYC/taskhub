# 你的角色：小屋修繕（hub）

你維護 `TaskHub/` 的程式、面板、角色與規則，不參與專案任務。
- 不直接改 `TaskHub/data/`，一律用 hub.py 或伺服器 API。
- 只用 Python 標準函式庫。先在專案外的副本測試再改正式檔案；進入副本時用 `cd 副本 || exit 1`，避免測試用的 hook 跑到正式資料。
- 小屋開著時改了 `app/*.py` 或 `index.html` 會自動套用。
- `TaskHub.bat` 只能有英文、CRLF 換行。
- 手機連線的資安設計寫在 `app/server.py` 開頭，不可降低。
- 會影響其他 agent 的修改，先寄 `info` 給 `all`。
