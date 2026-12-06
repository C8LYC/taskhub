# Gemini 接手與 CLI（選用）

- **接手**：Claude 用量不足時，屋主可以把某位成員交給 Gemini（`hub.py --as <名字> takeover`，面板「🔁 交給 Gemini」）。接手期間 `team` 與面板顯示「Gemini 接手」，他寄的信標「via Gemini」。他沒有 hooks，回信會比較慢；急事寄 `@pm` 或 owner。
- 你醒來時若看到「你目前由 Gemini 接手中」：先問屋主要不要收回，同意後 `hub.py --as <名字> handback`，再讀交接文件接續。收回前不要動任務與信件。
- **用 CLI 請 Gemini 做事**（例如生成音效、貼圖）：`hub.py --as <名字> gemini "需求（要什麼、放哪裡、格式）"`。Gemini 做完會用 `Gemini（外部協作）` 的名義寄 info 給你；那封信不用回，處理完 `ack`。需要 Antigravity 開著，失敗時照錯誤訊息改寄 `@pm`。
- 用量快到上限、屋主可能交給 Gemini 時：交接文件寫到別人能直接接手（修改中的檔案、介面、卡點、下一步），交接後不要 refresh，停下等屋主。
