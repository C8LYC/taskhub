---
name: taskhub-setup
description: 幫使用者在自己的專案建立 TaskHub 小屋（多個 Claude Code 視窗分工合作）。使用者說「建立小屋」「安裝 TaskHub」「設定角色／成員名字」「set up TaskHub」時使用。負責問問題與說明選擇，檔案一律由 init 產生，不手寫。
---

# 建立小屋

你負責問答與說明；檔案全部由 `TaskHub/app/init.py` 產生。不要自己建立或修改目標專案的設定檔，也不要推送、上傳任何東西。
用使用者的語言對話。能從環境看出來的先看（作業系統、Python 版本、目標資料夾內容），不要問。

## 1. 先檢查
- `python --version`（Mac／Linux 用 `python3`）要 3.10 以上。下面的指令在 Mac／Linux 都改用 `python3`。
- **Mac／Linux**：先告知是實驗性支援、沒有在真機測試過；信件、任務、面板、hooks 與手動開 agent 應可使用，從面板叫醒、跳到終端機、孤兒偵測沒有實作。想補齊的話請看 `TaskHub/docs/PORTING_MAC.md`（每項有行為、做法、權限、驗證），並先做文末「第一次在 Mac 使用請先檢查」。安裝完成後再問要不要照文件實作，不要擅自開始。

## 2. 問使用者
用 AskUserQuestion 分幾輪問，每題附建議值。使用者說「都用預設」就用預設值，但 C 的三項仍要明確同意才開啟。

**A. 專案**
1. 專案名稱（預設：目標資料夾名稱）。
2. 目標專案的絕對路徑。資料夾必須已存在；不要猜，也不要替使用者建立專案。
   介面文字目前只有繁體中文（`language` 用 `zh-TW`）；使用者用其他語言時先告知。

**B. 角色與成員**
3. 要哪些角色、各幾位。`pm`、`qa`、`hub` 有特別權限，必須保留；`dev`、`docs` 可增減，也可新增自訂角色（id 用小寫英文開頭，可含數字、連字號，結尾不能是 `-數字`）。每個角色 1–9 位；`hub` 沒列會自動補。建議從 pm 1、dev 1、qa 1、hub 1 開始，人越多用量越高。
4. 每位成員的名字。預設「我是{角色}」（例如「我是開發」）只是占位，請主動引導改名；整個小屋的名字不能重複（init 會擋下）。**不要提議既有作品角色的名字或造型**；使用者自己要取什麼由他決定，造型只用內建方塊小人。
5. 每個角色的身分：一句職責＋負責資料夾。先列出目標專案的第一層資料夾再給建議。不同角色的資料夾重疊時，提醒可能互相蓋到。內建角色的職責只顯示在面板；要改 agent 讀到的說明，請使用者安裝後編輯 `TaskHub/config/roles/<角色>.md`。

**C. 權限與連線（預設都是否）**
6. 允許寫入目標專案的 `.claude/settings.json` 嗎？說明：會先備份、只加不改，加入 hooks 與執行 hub.py 的權限。不允許也能裝，但信件不會自動送達，要自己合併。
7. 要手機連線嗎？說明：面板會開放給同一個 Wi-Fi／Tailscale 上已配對的裝置。
8. 要推播嗎？說明：使用 ntfy，寄給屋主的信的寄件人與主旨會送到外部伺服器。**不要在對話中索取或寫下 topic、金鑰、密碼**，由使用者在面板設定。

最後用表格列出全部答案，請使用者確認。

## 3. 產生答案檔
寫到暫存資料夾（不是目標專案），UTF-8，路徑用絕對路徑：

```json
{"project": "我的專案", "target": "D:/work/my-project", "language": "zh-TW",
 "roles": [
   {"id": "pm", "title": "任務管理", "members": ["我是管家"], "folder": "", "duties": ["分派任務"]},
   {"id": "dev", "title": "開發", "members": ["我是開發"], "folder": "src/", "duties": ["實作與測試"]},
   {"id": "qa", "title": "測試驗收", "members": ["我是驗收"], "folder": "tests/", "duties": ["核對驗收標準"]},
   {"id": "hub", "title": "小屋修繕", "members": ["我是修繕"], "folder": "TaskHub/", "duties": ["維護小屋"]}],
 "port": 8765, "mobile": false, "push": false, "writeSettings": false, "claudeMd": true}
```

## 4. 預覽，再執行
1. `python TaskHub/app/init.py --answers "<答案檔>" --dry-run`，把會建立、略過、改動的檔案整理給使用者看。
2. 使用者同意後，去掉 `--dry-run` 再跑一次。
3. `writeSettings` 為 false 時，init 會印出要手動合併的 JSON，轉告位置與後果即可，不要替使用者寫入。離開碼 1 代表有錯、沒有改動任何檔案。有錯就照訊息修正答案檔重跑。已存在的檔案會略過（`roles.json` 使用者改過也會略過，這時新角色設定不會生效，要告訴使用者，並說明可用 `install.py --roles`，由使用者決定）；不要為了覆蓋而刪除使用者的檔案。

## 5. 驗證
在目標專案執行，成功才說完成：
- `python TaskHub/app/hub.py roles`：角色與人數和答案一致（這裡顯示的是 `dev-1` 這類 id，不是名字）。
- 讀 `TaskHub/config/roles.json` 的 `members` 與 `folder`：名字與資料夾和答案一致。
- 允許寫入設定時，確認原本的設定還在、有備份檔。

## 6. 告訴使用者下一步
- 在目標專案開小屋：Windows `TaskHub\TaskHub.bat`；Mac／Linux `sh TaskHub/taskhub.sh`。
- 叫醒第一位：`TaskHub\TaskHub.bat agent pm`（或 `sh TaskHub/taskhub.sh agent pm`）。
- 之後改名、改身分：編輯 `TaskHub/config/roles.json` 的 `members` 和 `TaskHub/config/roles/<角色>.md`。
- 匯入任務的格式見 `TaskHub/docs/README.md`。
- 手機：用啟動器選單 2（`TaskHub.bat mobile`／`sh taskhub.sh mobile`，在 `TaskHub/` 內）開面板，按「📱 手機」產生配對碼。
- 推播：在電腦面板的手機連線裡設定，預設關。
