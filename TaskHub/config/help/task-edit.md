# 新增與修改任務（pm 專用）

- 先 `task show T40` 看內容與版本（rev）。內容用 JSON，從檔案或 stdin（`--file -`）：
  - 新增：`task add --file - --reason "…"`，必填 id、name、desc、acceptance（文字陣列）、role、phase；可選 deps、scope、outOfScope、contract、gate、collab、folder。可用陣列一次新增多個（可互相依賴）。
  - 修改：`task edit T40 --file - --rev <版本> --reason "…"`，只放要改的欄位；`acceptance`、`deps`、`collab` 要放完整的新清單。
  - 刪除：`task delete T40 --rev <版本> --reason "…"`（只限沒開工、沒人依賴的）。
- 直接生效：新增、修改（屋主會收到通知）。要屋主在面板按同意：刪除任務、刪除／改寫／重排驗收項、移除依賴、清空內容欄；一筆裡有任一項就整筆等同意。
- 不能改：狀態、負責人、已勾的驗收項、資料夾、備註、歷史、規則、驗收中與已完成（含待複核）的任務。
- `task edits [id]` 看差異，`task withdraw E3` 撤回，`task undo E3 --reason "…"` 還原。
