# 在 Mac 補齊的功能（給你的 agent 的實作指引）

目前都沒有實作。面板收到 `/api/state` 的 `caps.wake = false` 會隱藏叫醒按鈕並顯示指令；`proc.status` 在非 Windows 回傳 `none`，所以不會出現「跳到終端機」「開回來」按鈕。下面的 Mac 做法是建議，**沒有在 Mac 上驗證過**。

## 1. 面板叫醒
- 行為：按「叫醒」就開一個新的終端機視窗執行 `sh TaskHub/taskhub.sh agent <角色> <名字>`；關掉小屋不影響它。
- Windows 對應：`server.py` 的 `wake_agent`（`cmd /c start`）。
- 做法：`osascript` 叫 Terminal 的 `do script`。角色與名字已由 `wake_agent` 檢查，仍要用 `shlex.quote` 組指令，再轉義成 AppleScript 字串；用參數陣列呼叫，不要用 `shell=True`。完成後把 `caps.wake` 改成 true。
- 權限：第一次會詢問「控制 Terminal」，在系統設定 › 隱私權與安全性 › 自動化。被拒絕時要顯示清楚的錯誤與手動指令。
- 驗證：叫醒後 `hub.py team` 變成工作中；路徑含空白與中文也能開；拒絕權限時不會當掉。

## 2. 程序偵測與孤兒 session
- 行為：知道成員的 claude 與 launcher 還在不在：ok／lost（視窗關了、程序還在）／dead。
- Windows 對應：`proc.py` 的 `info`、`alive`、`status`、`_parent`，`launcher.py` 的 `_watch_console`、`_on_close`。
- 做法：`ps -o pid=,ppid=,lstart=,comm= -p <pid>`（環境變數 `LC_ALL=C`）。用開始時間避免 pid 重複使用；程序名不是 `python.exe`／`claude.exe`，claude 可能顯示成 node，以記錄的 pid 加開始時間為準。`launcher.py` 已處理 SIGHUP；另用 `os.ttyname` 與 `ps -o tty=` 判斷終端機是否消失。
- 權限：只看自己的程序，不需要額外權限。
- 驗證：正常、直接關分頁、`kill -9` launcher、`kill -9` claude 四種情況，面板狀態要正確；不能把活著的誤報成 dead。

## 3. 關掉與開回來
- 行為：結束殘留程序；在新視窗用 `claude --resume` 接回。
- Windows 對應：`proc.py` 的 `kill`（taskkill /T）、`server.py` 的 `kill_agent`、`reopen_agent`。
- 做法：先核對 pid 與開始時間，用 `ps -axo pid=,ppid=` 找出子孫，先 SIGTERM，等幾秒再 SIGKILL。不要用名稱比對殺程序。開回來依賴第 1 項。
- 驗證：只結束該成員的程序；其他 claude 視窗不受影響；接回後 session 相同。

## 4. 跳到終端機
- 行為：把成員的視窗帶到最前面。
- Windows 對應：`proc.py` 的 `find_window`、`focus_window`，`server.py` 的 `focus_agent`，面板的 `canFocus`。
- 做法：launcher 記下 `os.ttyname(0)` 與環境變數 `TERM_PROGRAM`；用 `osascript` 找 Terminal（tab 的 `tty`）或 iTerm2（session 的 `tty`）相同的分頁並啟用。其他終端機只啟用 app 並提示。
- 權限：同第 1 項的自動化權限；tty 格式先檢查 `^/dev/ttys[0-9]+$` 再放進 AppleScript。
- 驗證：兩個成員在同一視窗的不同分頁，各自跳對；不支援的終端機有清楚提示。

## 第一次在 Mac 使用請先檢查
`python3 --version` 在 3.10 以上；`install.py --dry-run` 的 hooks 是 `python3`；叫醒後對話開頭有角色說明；寄信會送到；Stop 會背景等信。
