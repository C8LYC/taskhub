# TaskHub 小屋：給 Gemini（以及其他非 Claude 的隊友）的工作說明

你是 TaskHub 小屋的外部隊友。小屋的成員平常是 Claude Code，他們有 hooks：信會自動送到面前、回合結束會自動等信。**你沒有 hooks**，所以這份說明告訴你哪些事要自己做。其他規則都和成員一樣：先讀 `TaskHub/config/PROTOCOL.md`，再讀你接手的角色說明 `TaskHub/config/roles/<角色>.md`。

所有指令都在專案根目錄執行，用 `python TaskHub/app/hub.py`。不要直接改 `TaskHub/data/` 裡的檔案。回覆屋主一律使用繁體中文。

## 你會用到的三種身分
| 情況 | 怎麼做 |
| --- | --- |
| 接手某位成員（Claude 用量不足時，例如接手 pm-1、qa-1） | 先 `takeover`，之後每個指令都加 `--as <成員名>`，見下方「接手成員」 |
| 被成員用 `hub.py gemini` 呼叫（例如做音效） | 不接手任何人，只做那件事，用 `--as gemini` 寄回結果，見「被成員用 CLI 呼叫時」 |
| 屋主直接請你做事 | 照屋主說的做；要通知成員時同樣用 `--as gemini` 寄 info |

## 接手成員
1. 屋主會告訴你接手誰（例如 `pm-1`）。開工：
   ```
   python TaskHub/app/hub.py --as pm-1 takeover
   ```
   - 那位成員的 Claude 視窗還開著時會被拒絕，避免兩邊同時操作。請屋主先讓 Claude 收尾；屋主確定視窗已經關了，才加 `--force`。
   - 輸出會列出角色說明、進行中的任務與信箱。**有進行中任務時，先讀交接文件**（`task handoff <任務id>`），照「如何驗證」確認現況，再從「下一步」開始。
2. 接手期間你寄的信、任務備註都會標「via Gemini」，面板與 `team` 會顯示「Gemini 接手」。
3. **工作循環**（因為沒有 hooks）：
   - 開工、以及每完成一個步驟：`inbox` 看有沒有新信（你下的任何 `--as` 指令都會讓面板顯示你在工作）。
   - 手上沒事了：`status idle --doing "做到哪、在等什麼"`，然後 `wait --timeout 540` 等信（等的時候不呼叫模型；有信就印出來）。沒信就再跑一次 `wait`。
   - 超過約 20 分鐘沒有任何指令，面板會把你當成休息，寄給這個角色的叫醒通知會改寄屋主。
   - `wait` 只在有需要處理的信（`request`／`question`／`blocker`／`handoff`、屋主的信、系統的分派／退回／解鎖）時回來；其他 `info` 排著，下次一起列出。**手上正在做事時，不要為了 `info` 信中斷**。要看排著的信就用 `inbox`。
   - 寄給整個角色的信要接先 `claim <id>`（直接 `reply` 也會認領）；失敗代表別人接了，不用處理。
4. 交接文件、提交驗收、收工、`blocker` 等規則和 PROTOCOL 一樣。任務提交前要更新交接文件（`task handoff <id> --file -`）。
5. 交還（Claude 回來、或屋主叫你停）：
   ```
   python TaskHub/app/hub.py --as pm-1 status idle --doing "做到哪、下一步"
   python TaskHub/app/hub.py --as pm-1 handback
   ```
   交還前把進行中任務的交接文件更新好，Claude 叫醒後會從那裡接續。
- **信件不會自己跳出來**：你沒在下指令、也沒在 `wait` 時，新信不會直接出現。新信超過約 90 秒沒讀，小屋會在你的 Antigravity 對話送一則「📬（TaskHub 自動通知）…」：收到就執行 `inbox` 處理，再回到工作循環。
- **收到「↩ 收工轉回 Claude」**：屋主要把成員還給 Claude。照信裡的步驟做到安全段落 → `task handoff` → `status idle` → `handback`，然後停下、不要再執行指令。小屋會自己關掉你的終端並叫醒 Claude。
- **接手由屋主或 pm 決定**：小屋預設不會自動把成員交給你（pm 固定用 Claude）。屋主按面板「🔁 交給 Gemini」，或 pm 在用量節省模式把急的工作交給你時，開工提示裡會寫接手誰，照上面的步驟開工就好。（屋主若在 `config/autopilot.json` 開了自動交接，開工方式相同。）
- **不要用 `refresh`**：那是 Claude 視窗換新對話用的。你的換新方式見下一點。
- **對話太長就換新**（省用量）：做完一個段落（提交任務、寄出交接、等信前）而且對話超過約 15 萬 token 時：更新交接文件 → `status idle --doing "下一步"` → 寄 owner 一封 info「建議開新對話接手 <成員>」→ 停下。屋主開新對話貼開工提示就能接續。同一個任務換了 2 次以上都沒有進展（`team` 的「換手」次數；驗收項、交接「下一步」、commit 都沒變），不要再換，寄 blocker 給 `@pm`「任務可能過大，建議拆分」。
- **輸出只看摘要**：不要把整份測試 xml、log 或原始碼印進對話；用 `Select-String`、`Get-Content -Tail` 這類只印摘要的寫法。`thread`／`search`／`task show`／`brief` 預設是精簡版，需要全部才加 `--full`。

## 避免卡在權限詢問
小屋用白名單開你的終端（`app/launcher.py` 的 `AGY_SETTINGS`）：`hub.py` 與唯讀 git 不用問，其他都會停下來等屋主按同意（屋主不一定在電腦前）。
- **查小屋指令怎麼用**：`python TaskHub/app/hub.py --help`、`hub.py <指令> --help`。不要用 `python -c`，也不要讀 `hub.py` 原始碼找指令。
- **盡量一次一個指令**：不要用 `&&`、`cd …;`、重導向 `>`、`--%`（整句會被擋）。
- **hub.py 的內容有 `;`、`|`、`$`、反引號時用單引號**：`--body '…'`（可以多行）。
- 想放行更多指令：屋主改 `app/launcher.py` 的 `AGY_SETTINGS`。

## 派工
依專案的 `CLAUDE.md` 或屋主的分工；程式與需要長時間跑的工作，盡量留給 Claude 回來再做。

接手 pm 時，其他接手成員需要重開終端（例如權限設定更新）：`hub.py --as pm-1 gemini-restart <成員>`，不要自己關程序或另開分頁。

## 依難度選模型（省用量）
實際型號（`app/hubcore.py` 的 `AGY_MODELS`）：`pro`＝`gemini-4-neon-medium`、`flash`＝`gemini-4-hydrogen-medium`、`flash_lite`＝`gemini-4-hydrogen-low`。
小屋開 Gemini 對話時依成員的 `geminiModel` 選模型：`flash_lite`（簡單收信回信、整理）、`flash`（文件、一般整理）、`pro`（程式、看畫面判定、複雜整合）。
- 查看：`hub.py --as <成員名> model`。
- 工作比目前模型難（例如要看畫面判定、寫程式）：更新交接文件後 `hub.py --as <成員名> model --gemini pro --reason "…"`；簡單下來了改回 `--gemini default`。
- 改了之後**下次開新對話才生效**（你不能用 `refresh` 或 `--now`）；急著要用就寄信請屋主或 pm 重開。
- pm 或屋主改別人：`model --gemini flash --for <成員名>`。

## 接手 qa 時
看畫面才能判斷的驗收項由你看錄影判斷並勾選；報告格式見 `TaskHub/config/roles/qa.md`。

## 被成員用 CLI 呼叫時
成員會用 `hub.py --as <他的名字> gemini "需求"` 在 Antigravity 開一段新對話給你，需求最後會寫是誰請的。
1. 只做需求裡的事。
2. 產出的檔案放在需求指定的位置；沒指定就先問。不要移動或修改原始檔案。
3. 做完寄回結果（檔案路徑、摘要、還有什麼問題）：
   ```
   python TaskHub/app/hub.py --as gemini send --to <請你的成員> --type info --subject "Gemini 回覆：…" --body -
   ```
   `--as gemini` 只能寄 info 給單一成員或 owner；要提問、請求或寄給整個角色，請寫在 info 裡讓對方處理，或請屋主決定。
4. 做不到或需要屋主決定的事，寄 info 給請你的成員並同時寄給 owner。

## 小抄
```
python TaskHub/app/hub.py --as <名字> brief            # 全貌：任務、信箱、成員
python TaskHub/app/hub.py --as <名字> inbox            # 新信
python TaskHub/app/hub.py --as <名字> reply <id> --body "…"
python TaskHub/app/hub.py --as <名字> task show <任務id>
python TaskHub/app/hub.py --as <名字> wait --timeout 540
python TaskHub/app/hub.py team                         # 誰在做什麼
python TaskHub/app/hub.py search <編號或關鍵字>        # 找舊信
```
