# TaskHub 小屋

讓多個 Claude Code 視窗分工合作：任務、依賴、信件、交接文件、驗收，加上一個本機面板。只用 Python 標準函式庫（3.10 以上）。
- Windows：完整功能。
- Mac／Linux：**實驗性，沒有在真機測試過**。信件、任務、面板、hooks、手動開 agent 應可使用；從面板叫醒、跳到終端機、孤兒偵測沒有實作，見 [PORTING_MAC.md](PORTING_MAC.md)。

## 安裝
最簡單：在這個資料夾開 Claude Code，請它用 `taskhub-setup` skill 建立小屋（它會問問題，再呼叫 `init.py --answers`）。手動安裝：
1. 把 `TaskHub/` 與 `.claude/skills/` 複製到你的專案根目錄。
2. `python TaskHub/app/install.py --dry-run` 看會改什麼，再拿掉 `--dry-run` 執行（Mac 用 `python3`）。它會合併 hooks 到 `.claude/settings.json`，先備份、不覆蓋。
3. Windows 執行 `TaskHub\TaskHub.bat`，Mac／Linux 執行 `sh TaskHub/taskhub.sh`。
4. 編輯 `TaskHub/config/roles.json` 與 `config/roles/<角色>.md` 換成你的角色。`pm`、`qa`、`hub` 三個 id 有特別權限，請保留。

## 設定
- **改名**：預設名字是「我是管家」「我是開發」…。打開 `roles.json`，把該角色的 `members` 換成你要的名字，存檔後面板會自動更新，例如 `"members": ["小明", "Alex"]`（兩個名字就有兩位常駐成員，id 是 `dev-1`、`dev-2`）。
- **分派角色**：職責寫在 `config/roles/<角色id>.md`，`duties` 是面板上的摘要。叫醒成員時他就是那個角色；把任務分派給他，用面板的任務詳情或請 `pm` 分派。要一次設定多個角色，用 `install.py --roles 設定檔`（見下）。
- `roles.json` 其他欄位：`nickname`（職稱）、`maxAgents`、`color`（小人顏色）、`spot: [x, 樓層]`（站的位置，可省略）。
- **一次設定角色**：`python TaskHub/app/install.py --roles my.json`（加 `--dry-run` 先看）。會先備份再換掉 `roles.json`，缺少的角色說明檔會產生，已有的不覆蓋；已經有任務在用的角色不能拿掉。格式：
  ```json
  {"project": "我的專案", "roles": [{"id": "pm"}, {"id": "dev", "names": ["小明", "Alex"], "folder": "src/", "duties": ["前端"]}, {"id": "qa"}, {"id": "art", "title": "美術", "names": ["Mia"], "color": "#c9658f"}]}
  ```
  `id` 用小寫英文；沒寫的欄位用預設。`pm`、`qa` 必填；`hub` 沒寫會自動補上。
- 任務：在面板「匯入任務」。格式是 `{"project": "名稱", "designDoc": "可省略", "tasks": [...]}`。每個任務：
  ```json
  {"id": "T01", "name": "名稱", "phase": 1, "role": "dev", "folder": "src/", "deps": [], "desc": "說明", "scope": "", "outOfScope": "", "contract": "",
   "gate": "", "acceptance": [{"text": "驗收標準", "ok": false}], "status": "todo", "assignee": "", "notes": "", "collab": []}
  ```
- 環境變數：`TASKHUB_PORT`（預設 8765，也可以寫在 `config/project.json`）、`TASKHUB_CONTEXT_WINDOW`、`TASKHUB_USAGE_AT`（用量提醒，預設 85,95）、`TASKHUB_MSG_DAYS`。
- 小人是程式畫的方塊人；要換造型改 `index.html` 的 `drawSprite`。

## 日常使用
- **面板**（`TaskHub.bat` 或 `sh TaskHub/taskhub.sh`）：小屋場景、成員卡、信件、任務表與依賴圖。點小人或成員卡看詳情、叫醒、寫信。改了 `app/*.py` 或 `index.html` 會自動重新載入（壞掉的 Python 不會被載入，看黑色視窗的訊息）。
- **成員的指令**：`python TaskHub/app/hub.py --as <名字> brief`（簡報）、`inbox`、`send`、`reply`、`task …`、`help <主題>`。完整規則在 `config/PROTOCOL.md`，成員被叫醒時會讀到。
- **收工**：面板右上「🌙 收工」請醒著的成員收尾、寫交接後停下，可選擇自動關掉他們的視窗；詳見 `hub.py help closing`。
- **暫停任務**：`task pause <id> --reason "…" --until "恢復條件"`、`task resume <id>`；暫停不算受阻，面板顯示「⏸ 暫停」。
- **換新對話**：對話太長時小屋提醒成員寫交接，他用 `hub.py --as <名字> refresh` 換一個新視窗接續。
- **用量安全線**：Claude Code 的狀態列回報 5 小時／每週用量，到線時提醒收工，重置後自動叫醒（`hub.py help usage`）。
- **多小屋入口**：`Portal.bat`／`sh TaskHub/portal.sh`，見專案根目錄的 README。

## 檔案說明
| 路徑 | 用途 |
| --- | --- |
| `app/hub.py`、`hubcore.py` | 指令列與核心邏輯（信件、任務、hooks 進入點） |
| `app/server.py`、`index.html` | 面板伺服器與網頁 |
| `app/launcher.py`、`proc.py` | 小屋啟動器、成員程序管理 |
| `app/portal.py`、`portal.html` | 多小屋入口 |
| `app/install.py`、`init.py` | 安裝（合併 hooks）與 skill 用的建立腳本 |
| `app/usage.py`、`notify.py`、`taskedit.py` | 用量紀錄、通知、任務編輯 |
| `app/autopilot.py`、`gemini_watch.py`、`permwatch.py` | 用量重置後叫醒、Gemini 接手（選用）、權限詢問偵測 |
| `app/test_*.py`、`run_tests.py` | 測試與一次全跑的腳本（`testdata/` 是測試用的假資料） |
| `config/roles.json`、`roles/*.md` | 角色設定與角色說明 |
| `config/PROTOCOL.md`、`help/*.md` | 成員的協作規則與需要時才讀的細節 |
| `data/` | 執行時產生的資料（不進版本庫） |

## 選用：Gemini（Antigravity）
沒有裝 Antigravity 的話這段可以跳過，面板不會出現相關按鈕。
- **交給 Gemini 接手**：Claude 用量不足時，面板點成員 →「🔁 交給 Gemini」，複製開工提示貼到 Antigravity 的新對話。Gemini 用同一個成員名工作（`hub.py --as pm-1 takeover`），信件標「via Gemini」，規則在 `config/GEMINI.md`。收回：面板「↩ 收回」或 `hub.py --as pm-1 handback`。
- **成員用 CLI 請 Gemini 做事**：`hub.py --as dev-1 gemini "需求"`，在 Antigravity 開新對話；做完 Gemini 以「Gemini（外部協作）」寄 info 回來。需要 Antigravity 開著；找不到 agentapi 時可用環境變數 `TASKHUB_GEMINI_CLI` 指定路徑。

## 資料與隱私
`TaskHub/data/` 放任務、信件、附件與裝置資料，已列入 `.gitignore`。面板預設只聽本機；手機模式的資安設計寫在 `app/server.py` 開頭。推播（ntfy）預設關閉，開啟後會把寄件人與主旨送到 ntfy 伺服器。

## 想加檔案庫
原作者的檔案庫模組不在這份分享裡。想做的話，建議獨立成一支程式：登記來源資料夾 → 唯讀盤點成索引 JSON → 查詢與標籤指令 → 面板卡片；授權狀態預設「未確認」，由人確認。
