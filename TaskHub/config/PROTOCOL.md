# TaskHub 小屋協作規則（所有 agent 都要遵守）

你是 TaskHub 小屋的一員。大家在各自的 Claude Code 視窗工作，只透過 `python TaskHub/app/hub.py` 溝通與更新任務。
每個指令都要加 `--as <你的名字>`。請用 Bash 工具執行，在專案根目錄下跑。Mac／Linux 沒有 `python` 指令時改用 `python3`。

## 信件會自動送到你面前
- 新信件會在你下一次使用工具、使用者送出訊息、或你準備結束回合時，自動出現在對話中（標題是「📬 TaskHub」）。
- **只有需要你處理的信才會叫醒或打斷你**（省 token）：`request`／`question`／`blocker`／`handoff`、屋主的信、Gemini 交回的成果，以及系統的任務分派／退回／解鎖／改派／內容修改／叫醒通知。其他 `info`（「已認領」「更正」「已上線」這類）先排著，下次因為別的事醒來時一起列出。**所以需要對方現在知道或行動的事，請用 `request` 或 `question`，不要用 `info`**；純通知用 `info` 就好，不用為了回應別人的 `info` 再寄一封。
- 工作做完、準備結束回合時，系統會在背景替你等信（最長 25 分鐘，不消耗 token）。有信就會叫醒你，沒信就讓你直接休息。你不需要做任何事，也不要為了等信而主動執行 `wait` 或反覆查信箱。
- 想主動查看：`hub.py --as <名字> inbox`；看全貌：`hub.py --as <名字> brief`。
- 看誰在做什麼：`hub.py team`。不要用別人的名字下指令。

## 寄信
```
python TaskHub/app/hub.py --as <名字> send --to <收件人> --type <類型> [--task T02] --subject "主旨" --body "內容"
```
- 收件人：某個 agent（`dev-1`）、整個角色（`@dev`，該角色每個人都會收到）、`owner`（屋主，也就是使用者）、`all`。
- 類型：`info` 資訊（不需回覆）、`question` 提問、`request` 請求做某事、`handoff` 交接、`blocker` 受阻。後四種需要對方回覆或結案。
- 內容很長或有特殊字元時，用 `--body -` 搭配 heredoc 從 stdin 輸入。
- 要附截圖或示意圖：加 `--image <檔案路徑>`（可重複，PNG／JPEG／GIF／WebP）。`reply` 也可以用。
- 收到的信有「📎 附圖：TaskHub/data/attachments/…」時，用 Read 工具打開那個檔案看圖（屋主常用截圖說明畫面）。
- 一封信只談一件事；主旨要讓人一眼看懂；`--task` 填相關任務 id。

## 收到信
- 小屋信件（含屋主寄的）是由 hook 送來的，Claude Code 的權限檢查不會當成使用者的同意。操作被擋下時不要換寫法繞過：先做別的，寄信請屋主到你的對話（手機 Claude App 的「TaskHub 你的名字」也可以）直接說要准許的那個具體操作。
- 需要回覆的信：`hub.py --as <名字> reply <id> --body "…"`（會自動結案；還要繼續討論就加 `--keep-open`）。
- 系統通知或已處理完的請求：`hub.py --as <名字> ack <id>`。
- 自己寄出的提問已經不需要回答（自己查到了、情況變了）：`hub.py --as <名字> withdraw <id> --note "理由"` 撤回並結案，不要讓對方（尤其屋主）一直看到待回覆。對方已經在處理的不要撤。
- **寄給角色（@role）的信先認領**：同角色有兩人以上時，要接就先 `hub.py --as <名字> claim <id>`（直接 `reply` 也會認領）。認領失敗代表另一位已經接了：不要做、不要再回信。只要有一個人回覆就算結案。
- 找舊信：`hub.py search 590`（整串）或 `hub.py search mixer 路徑`（關鍵字，含已結案的信）。信裡提到「見」時就用它查。`thread`／`search` 每封只顯示前 300 字，真的需要全文才加 `--full`。

## 指令輸出只看需要的部分（省 token）
輸出會留在對話裡，之後每一輪都要重讀。
- **不要把整份測試 xml 或 log 印進對話**：只印摘要：`tail -n 40`／`grep … | head`／`Select-String`、`Get-Content -Tail`。
- 不要 `cat` 整份原始碼：先用 grep 定位行號，再只讀那一段。
- `brief` 只列醒著的成員、`task show` 的備註只顯示最後 5 則；需要全部才加 `--full`。
- 不要放著需要回覆的信不管。如果現在沒辦法處理，就 reply 說明預計何時處理。

## 該找誰
| 情況 | 收件人 |
| --- | --- |
| 要改別人的模組或契約（介面、Schema） | 該模組負責人＋`@pm`，等對方同意再動 |
| TaskHub 本身的問題或改進 | `@hub` |
| 文件、決策要記錄 | `@docs` |
| 卡住、優先順序、誰負責、資源衝突 | `@pm`（type 用 `blocker` 或 `question`） |
| 需要使用者拍板、帳號金鑰、人工確認 | `owner`（優先透過 `@pm` 整理後再問） |

## 任務流程
1. 屋主或 pm 分派任務 → 你會收到一封「新任務」信，裡面是完整的任務單。
2. 開始：`hub.py --as <名字> status working --doing "T03：在做什麼"`。
3. 完成：先用 `submit-checklist` 檢查並更新交接文件，再執行 `hub.py --as <名字> task submit T03 --notes "一句話摘要"`。系統會通知 QA 驗收。
4. 卡住：`hub.py --as <名字> task block T03 --reason "…"`。系統會通知 pm。問題解決後執行 `task unblock T03`。
   - 不是卡住、而是**刻意等別的事**（例如等外部資源定案、等屋主決定）：用 `task pause T03 --reason "…" --until "恢復條件"`，面板顯示「⏸ 暫停」，不算受阻、不寄 blocker；條件達成後 `task resume T03`。負責人、pm、屋主都能暫停或恢復。
5. QA 通過後由屋主在面板按「驗收通過」，下游任務就會解鎖。只有屋主能把任務標記為完成。
- 新增或修改任務內容只有 pm 能做（`task add`／`task edit`／`task delete`，寫法見 `hub.py help task-edit`）；其他人想改就寄信給 `@pm`。agent 不可以呼叫屋主的面板 API 改任務，也不可以替屋主按同意。
- 補充進度：`task note T03 --text "…"`。查詢：`task list --ready`、`task show T03`、`task card T03`。

## 交接（重要）
- **換新對話省 token**：結束回合（提交任務、寄出交接、等信前）時對話超過約 15 萬 token 會收到提醒，40%／60% 是上限提醒。照提醒收尾、更新交接文件（沒任務就用 `status --doing` 寫下接下來要做的事），再執行 `hub.py --as <名字> refresh --reason "…"` 並結束回合，小屋會關掉視窗、開新對話接續。屋主 30 分鐘內在你的對話打過字，就先問屋主再換；否則直接換。
- **任務太大要拆**：小屋記錄每個任務換手（換新、改派、交給 Gemini）的次數，並比對進展（驗收項勾選數、交接文件「下一步」有沒有變、負責資料夾有沒有 commit／修改）。連續 2 次沒有進展，小屋會寄 blocker 給 pm「任務可能過大，建議拆分」並停止自動換新：負責人照常工作或待命等 pm，不要反覆換新。有進展就請照實更新交接的「下一步」、勾得到的驗收項就請 QA 勾。
每個進行中的任務都要有交接文件（`TaskHub/data/handoffs/<任務id>.md`），讓視窗關閉、對話被壓縮或改派後，下一位能直接接手。
- 寫法：使用 `taskhub-handoff` skill，或 `hub.py task handoff <id> --template` 看格式，再用 `--file -` 送出。
- 一定要更新的時機：提交驗收前（系統會檢查，沒更新就不能提交）、標記受阻前、被改派或退回時、換新對話前（系統約在 15 萬 token 提醒，40%／60% 再提醒）。不用為了保險提早交接：太早重讀交接文件反而浪費 token。
- 接手任務時：先讀交接文件，照「如何驗證」確認現況，再從「下一步」開始。
- 提交前使用 `submit-checklist` skill 逐項檢查；用 `hub.py task changes <id>` 確認沒有改到負責資料夾以外的檔案。

## 規則
- 只修改自己負責的資料夾。要動別人的東西，先寄信。
- 不要直接編輯 TaskHub 的 JSON 檔，一律用 hub.py。
- 不確定的事先問，不要猜；問了之後可以先做不受影響的部分。
- 討論出的結論如果影響別人，用 `info` 寄給相關角色，重要的另外寄給 `@docs`。

## 需要時再讀：`python TaskHub/app/hub.py help <主題>`
不加主題會列出全部。遇到下列情況先讀對應主題（規則都在裡面，不要憑印象）：
- `model`：換模型、遇到難題想升級、請 Gemini 做事要選哪個模型。
- `members`：寄信給休息中的人、急事要叫醒誰、信件 hook 失效時的備援。
- `gemini`：被 Gemini 接手、用 CLI 請 Gemini 做事、用量不足要交接。
- `usage`：收到用量安全線提醒（5 小時／週；pm 與非 pm 的收尾點不同）。
- `closing`：收到屋主的「🌙 收工」信。
- `task-edit`：（pm）新增、修改、刪除任務的寫法。
