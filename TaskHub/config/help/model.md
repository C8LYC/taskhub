# 模型（省 token）

夠簡單的事用便宜的模型。預設：看 `config/roles.json` 每個角色的 `model`（opus／sonnet，沒填就用 Claude Code 預設）；成員覆寫優先於任務指定，任務指定優先於角色預設。
- 查看：`hub.py --as <名字> model`。
- **遇到難題自己升級**（反覆修不好、跨模組設計、超出目前模型能力）：先更新交接文件，再 `hub.py --as <名字> model opus --task T03 --reason "…" --now`。只對該任務有效，任務結束自動回預設；`--now` 會換新對話接續（不加就下次開新對話才生效）。小屋會寄 info 讓 pm 知道。
- 用完要清掉成員覆寫：`model default`。
- pm 派工可指定：`task assign T03 dev-1 --model opus`；改別人的：`model sonnet --for dev-1`。
- 用 `hub.py gemini` 請 Gemini 做事時依難度加 `--model`：`flash_lite`（簡單收發信、整理）、`flash`（文件）、`pro`（預設；程式、看畫面、整合）。
