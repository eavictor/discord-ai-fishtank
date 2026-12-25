# 檔案

[← 回到 README](../README.md)

| 檔案 | 用途 |
| --- | --- |
| `main.py` | 進入點（GUI / `--headless`） |
| `1-install.cmd` | 點兩下安裝套件，和讀 YouTube 用的 Deno |
| `2-start.cmd` | 點兩下開啟設定視窗 |
| `3-uninstall.cmd` | 點兩下解除安裝，設定和記憶會保留 |
| `gui.py` | PySide6 設定與控制介面 |
| `runner.py` | 在背景執行緒跑所有角色，給 GUI 個別啟動 / 停止 |
| `bot.py` | `Hub`（每則訊息只處理一次、決定誰回、共用圖片 / 語音 / 記憶）與每個角色的 Discord bot |
| `llm.py` | OpenAI / Anthropic 相容 API 的統一介面（含圖片、工具呼叫） |
| `websearch.py` | 上網搜尋、讀網頁、擋本機 / 內網 |
| `mcp_tools.py` | 連線 MCP 伺服器、把它們的工具交給角色 |
| `mcp_oauth.py` | MCP 伺服器的 OAuth 登入、token 的保存與更新 |
| `browser.py` | Playwright 無頭瀏覽器讀網頁、偵測被擋的頁面 |
| `media.py` | 圖片縮放轉檔、影片截圖、表情拼圖、抽出聲音、語音轉文字 |
| `video_links.py` | 用 yt-dlp 下載影片連結（YouTube 等） |
| `tempfiles.py` | 暫存檔：集中放在一個資料夾，關閉和下次啟動時清除 |
| `emojis.py` | 自訂表情的 `<:名字:ID>` ↔ `:名字:` 轉換、解析 `[反應: …]` |
| `memory_export.py` | 使用者記憶的匯出（JSON / Markdown）與匯入（JSON） |
| `store.py` | 所有資料庫存取（SQLAlchemy）：訊息記錄、共用記憶、即時筆記、排程狀態；網址組裝、跨資料庫轉換 |
| `config.py` | 設定結構與 YAML 讀寫 |
| `log_setup.py` | log 設定（畫面與 `fishtank.log`） |
| `config_example.yaml` | 範例設定（大肥魚、大小姐、大肥龍、格羅克、豆姐、貓貓、嘎啦嘛、小咪 八個角色，不含 token / key） |
| `requirements.txt` | 需要的 Python 套件（`1-install.cmd` 會照這份安裝） |
| `README.md`、`docs\` | 說明文件 |
| `docs\SEARXNG.md` | 用 Docker Compose 架 SearXNG（給 `web_search` 用）的教學 |
| `docs\SEARXNG_FNOS.md` | 在飛牛OS（fnOS）上架 SearXNG 的教學，用同一份 compose |
| `.gitignore` | 不進 git 的檔案：虛擬環境、含 token / key 的設定、資料庫、log、匯出的記憶、MCP log |

執行後會產生這些檔案（都不進 git）：

| 檔案 | 用途 |
| --- | --- |
| `config.yaml` | 你的設定，GUI 存檔時寫入；含 token、API key，不要分享 |
| `fishtank.db`（`-wal`、`-shm`） | 預設的 SQLite 資料庫：訊息記錄、使用者記憶、即時筆記、排程狀態 |
| `fishtank.log`（`.1`～`.3`） | 程式的 log，滿 2 MB 換新檔，舊的留 3 份 |
| `記憶匯出_*.json` / `記憶匯出_*.md` | 從 GUI 匯出的使用者記憶，含個人資料 |
| `mcp_tokens.json` | MCP 服務的登入 token，明碼，不要分享；和資料庫（訊息、記憶）分開 |
| `mcp_logs\` | 本機 MCP 伺服器的錯誤訊息，每台伺服器一個檔；啟動時刪掉空的，超過 2 MB 的只留最新的部分 |
| `%TEMP%\discord-ai-fishtank\` | 暫存檔（下載中的影片、無頭瀏覽器），關閉時清掉；當機留下的在下次啟動時清掉 |
| `.venv\` | `1-install.cmd` 建立的 Python 虛擬環境 |

---

[← 回到 README](../README.md)
