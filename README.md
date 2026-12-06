# TaskHub 小屋

[English](README_ENG.md)

讓多個 [Claude Code](https://claude.com/claude-code) 視窗分工合作的小工具：任務與依賴、信件、交接文件、驗收，再加一個本機網頁面板——每位成員是小屋裡的一個像素小人，誰在工作、誰在等你回信，一眼就看得出來。

只用 Python 標準函式庫（3.10 以上），不需要安裝任何套件。

![小屋面板](docs/images/panel.png)

## 它能做什麼

- **角色與成員**：你定義角色（例如 pm、開發、驗收、文件），每個角色可以有好幾位成員，各自開一個 Claude Code 視窗。
- **任務**：階段、依賴、驗收標準；`pm` 分派，成員完成後提交，`qa` 驗收，最後由你按「驗收通過」。
- **信件**：成員之間、成員與你之間用 `hub.py` 寄信，新信會透過 Claude Code hooks 自動出現在對方的對話裡；沒有人醒著時只通知你，不浪費 token。
- **交接文件**：換新對話、被改派、休息之前把進度寫下來，下一位直接接手。
- **省 token 與用量安全線**：對話太長提醒換新對話；Claude 5 小時／每週用量到線時提醒收工，重置後自動叫醒。
- **收工、暫停**：一鍵請所有人收尾並停下；任務可以「暫停」（刻意等別的事，不算受阻）。
- **手機面板**（選用）：配對碼＋推播通知，外出也能看進度。
- **多小屋入口**：同一台電腦有好幾個專案、好幾間小屋時，用一個頁面總覽與啟動。
- **選用：Gemini（Antigravity）**：Claude 用量不足時把某位成員交給 Gemini 接手；沒有裝就不會出現。

## 3 步上手

需要：Python 3.10 以上、[Claude Code](https://claude.com/claude-code)。Mac／Linux 請把下面的 `python` 換成 `python3`。

1. **放進專案**：把這個資料夾的 `TaskHub/` 與 `.claude/` 複製到你的專案根目錄（或直接把這個 repo clone 成一個新的專案資料夾）。
2. **安裝**：在專案根目錄執行
   ```
   python TaskHub/app/install.py --project "我的專案"
   ```
   它會把 hooks 合併進 `.claude/settings.json`（先備份、不覆蓋你原有的設定），並建立空的 `TaskHub/data/`。可以重複執行。想先看會改什麼：加 `--dry-run`。
3. **開小屋**：
   - Windows：執行 `TaskHub\TaskHub.bat`（開面板），之後在面板點成員按「叫醒」，或 `TaskHub\TaskHub.bat agent pm` 直接開一位 pm。
   - Mac／Linux：`sh TaskHub/taskhub.sh`（實驗性；面板不能開視窗，叫醒請在終端機執行面板顯示的指令）。

更簡單的做法：在專案資料夾開 Claude Code，說「用 taskhub-setup skill 建立小屋」，它會問你專案名稱與角色，再幫你裝好。

## 自訂角色（工作分類）

預設有 5 個角色：`pm` 任務管理、`dev` 開發、`qa` 驗收、`docs` 文件、`hub` 小屋修繕。`pm`、`qa`、`hub` 有特別權限，請保留；其他隨你加減。

**方法一：直接改檔案**。編輯 `TaskHub/config/roles.json`：

| 欄位 | 說明 |
| --- | --- |
| `id` | 角色代號，小寫英文（`art`、`backend`…） |
| `title`／`nickname` | 面板顯示的名稱與職稱 |
| `members` | 成員的顯示名字，例如 `["小明", "Alex"]`；人數上限看 `maxAgents` |
| `color` | 小人的顏色，例如 `#3a8fd6` |
| `duties` | 面板上的職責摘要 |
| `spot` | （可省略）小人站的位置 `[x, 樓層]` |
| `model`／`geminiModel` | （可省略）這個角色預設的模型 |

這個角色「做什麼」寫在 `TaskHub/config/roles/<角色id>.md`，成員被叫醒時會讀到。

**方法二：一次設定**。寫一個 `my.json`，然後 `python TaskHub/app/install.py --roles my.json`（加 `--dry-run` 先看；會先備份）：

```json
{"project": "我的專案", "roles": [
  {"id": "pm"},
  {"id": "dev", "names": ["小明", "Alex"], "folder": "src/", "duties": ["前端", "後端"]},
  {"id": "qa"},
  {"id": "art", "title": "美術", "names": ["小美"], "duties": ["圖片與插圖"]}
]}
```

任務在面板按「匯入任務」，或請 `pm` 用 `task add` 新增，格式見 [`TaskHub/docs/README.md`](TaskHub/docs/README.md)。

## 多小屋入口（Portal）

每個專案各自一間小屋，各自用不同的埠（在 `TaskHub/config/project.json` 設定 `port`，或環境變數 `TASKHUB_PORT`）。想用一個頁面看全部：

```
TaskHub\Portal.bat                      # Windows，開啟 http://127.0.0.1:8760
sh TaskHub/portal.sh                    # Mac／Linux
```

第一次執行會自動登錄這間小屋；其他小屋用 `Portal.bat add <那間小屋的 TaskHub 資料夾> --name 名稱 --port 埠` 登錄（`list`、`remove` 也在這裡）。入口頁會顯示每間小屋的成員、待回信、任務數與用量，並能從頁面啟動沒開的小屋（Windows）。登錄檔放在 `~/.taskhub/huts.json`（Windows：`%USERPROFILE%\.taskhub\huts.json`）。

## 驗證與測試

`python TaskHub/app/test_wake.py` 之類的測試檔都在 `TaskHub/app/`，各自在暫存資料夾的小屋副本跑，不動你的資料。一次全跑：

```
python TaskHub/app/run_tests.py
```

## 注意事項

- **Windows 才有完整功能**。Mac／Linux 是實驗性的，沒有在真機測試過；補齊功能的指引在 [`TaskHub/docs/PORTING_MAC.md`](TaskHub/docs/PORTING_MAC.md)。
- `TaskHub/data/` 放任務、信件、附件與裝置資料，已列入 `.gitignore`，請不要 commit。
- 面板預設只聽本機。手機模式的資安設計寫在 `TaskHub/app/server.py` 開頭；只建議在家裡的 Wi-Fi 或 Tailscale 這類私人網路使用。
- Claude Code 的 hooks 會執行 `TaskHub/app/hub.py`；`install.py` 只會加入這一類 hooks 與一條 `hub.py` 的 Bash 權限。

## 授權

[MIT](LICENSE)。這是個人專案，沒有任何擔保；使用前請自己看過程式碼。
