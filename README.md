# Discord AI 魚缸

**在同一個 Discord 伺服器裡，同時養很多隻 AI 角色。**

這個軟體的定位是「一個伺服器、很多個 AI 代理」：每個角色都是獨立的 Discord bot（各自的 token、名字、頭像、人設，也可以各用不同的 AI 模型、負責不同頻道），全部由同一個程式統一管理。所有角色同時在線、一起旁聽頻道，像一缸住在一起的魚。`config_example.yaml` 裡放好了五個中文社群「AI 娘」二創角色：大肥魚（DeepSeek娘）、大小姐（Claude娘）、Grok、豆包、Gemini，人設整理自萌娘百科與百度百科。

如果你只需要「一個伺服器一隻 bot」，它一樣能用，但很多設計（中央分派、共用記憶、角色互動上限）都是為了多角色同時在線而做的。

## 設計重點：多角色同時在線

### 不重複回覆、不重複算

所有角色都會收到同一則訊息。如果各自判斷，就會一則訊息被回好幾次，圖片、語音也會被分析好幾次。所以由中央的 `Hub` 統一分派，每則訊息只處理一次：

- 被 @ / 被回覆 / 私訊 → 只有被點名的角色回
- 只提到呼叫關鍵字 → 只有一個角色回（關鍵字最先出現的那個）
- 沒人被點名 → 最多一個角色插話，插話冷卻是整個頻道共用的
- 圖片、語音、貼上的連結每則訊息只分析一次，大家共用結果

### 角色鎖定：不會變成鸚鵡

多個角色在同一個頻道時，模型會看到其他角色的發言，很容易被帶走：學別人的口頭禪、照抄別人剛說的話，久了每個角色講話都一樣。每個角色可以開「鎖定角色」（預設開啟）：

- 角色設定裡填自己的**口頭禪**和**禁止用語**；其他角色的口頭禪會自動列為這個角色不能用的詞。
- 提示詞要求角色只用自己的人設說話；對話記錄裡其他角色的發言標成「（角色）名字」；生成前最後再提醒一次「現在輪到你」。
- 回覆送出前檢查：用了別人的口頭禪、禁止用語，或照抄別人最近說的話（連續 12 字以上），就請模型重寫一次；重寫後還有別人的口頭禪就直接拿掉。只有被抓到時才多花一次請求。

實測：角色 B 在滿是角色 A 口頭禪的對話裡回話，關閉鎖定時 3 次都學了 A 的口頭禪，開啟後 0 次。檢查比較嚴格，連「那傢伙整天把 OO 掛在嘴邊」這種只是提到別人口頭禪的說法也會被改寫。

### 記憶：共用，但寫清楚是誰的事

多角色的記憶有兩難：

- **每個角色各記一份**：同一句話要被 N 個角色各整理一次，算力是 N 倍，而且角色們都在旁聽，記到的內容幾乎一樣。
- **全部共用一份**：只整理一次，但容易混亂。例如小明只跟角色 A 約好的事，角色 B 讀到後可能以為是跟自己的約定。

這個軟體選擇**共用一份記憶**，用以下方式避免混亂：

1. **即時筆記自動署名**：角色聊天時用 `remember` 工具記下的每一筆，程式會自動標上是哪個角色記的（不靠模型自己寫，所以不會漏），例如「（角色 A 記下）小明和角色 A 約好週六一起看電影」。
2. **約定要寫明對象**：角色被要求把約定、承諾、只跟自己說的事寫清楚是跟誰，例如「小明和角色 A 約好…」，而不是「小明約好…」。
3. **每條記憶都標角色**：每天整理時，每一條記憶都會在日期後面標上這件事是跟哪個角色說的、或在哪個角色面前提到的，例如 `- [2026-12-10]（角色 A）兒子目前大三`；跟好幾個角色說過就列出所有角色，只是在群組裡講、不是對任何角色說的標「（群組）」。所有角色都看得到全部記憶，但會被提醒：沒標自己的事是從別的角色那裡聽來的，不要說成是對方親口跟自己說的。已完成或取消的約定要刪掉或註明。
4. **每個角色都知道其他角色存在**：系統提示詞會列出同伺服器的其他角色，並提醒「你只扮演你自己」。

實測：小明跟角色 A 約好週六的事，角色 A 自己記下；之後小明問角色 B 週六要幹嘛，角色 B 知道那是小明跟角色 A 的約定，沒有當成自己的。

### 記憶怎麼更新

| 時機 | 做什麼 |
| --- | --- |
| 聊天時 | 角色判斷值得記就用 `remember` 記一筆（暱稱、喜好、近況、重要事件、約定），所有角色**立刻**看得到 |
| 每天固定時間（預設凌晨 4:00，可在「記憶資料庫」頁改） | 把即時筆記和這段期間的訊息合併進每位使用者的記憶，去重、刪掉過時內容。程式在那個時間沒開的話，下次啟動會補做。整理完接著刪舊訊息：超過 30 天的刪掉（剛好 30 天的不刪），但每人最新 50 則和還沒整理進記憶的訊息一定留著（天數、則數可在「記憶資料庫」頁改，天數 0 = 永遠不刪） |
| 隨時（手動） | 「使用者限制 / 記憶」頁可以直接修改、刪除、只整理某一位 |

每人記憶有長度上限（預設 2000 字，「記憶資料庫」頁可改）。記憶照類別分組：類別單獨一行（例如 `【工作】`），底下一件事一條，每條開頭是這件事最後一次被提到的日期和角色（例如 `- [2026-12-05]（角色 A）喜歡吃白飯`），不會把好幾件事接成一長條；沒有日期的舊記憶不標日期和角色，下次又被提到時才補上。模型偶爾沒照格式寫，程式整理完會自動修正：沒日期的條目拿掉角色標記、角色移到日期後面、Discord 顯示名稱換成角色名稱。整理好的記憶超過上限時，會請模型精簡，可以適度遺忘：先刪不重要的事（瑣碎閒聊、一次性小事、過時近況），還不夠就從日期最舊的條目開始刪，沒有日期的當作最舊；暱稱、和角色的關係、還沒完成的約定就算比較舊也盡量保留。最多試兩次，還是太長，程式就從最舊的條目開始整條刪掉（類別那一行等底下的條目都刪光才拿掉），一定會壓在上限內。手動改過或調低上限後超過的記憶，下次整理時也會精簡。

訊息很多時會分批整理，不會漏。AI 整理和手動修改同時發生時，寫入前會先比對：AI 那邊就用最新內容重新整理，GUI 那邊會讓你選要載入最新、覆蓋還是取消，不會互相蓋掉。

### 從舊版升級：記憶的新格式

記憶改成「類別一行、底下一件事一條、每條標日期和角色」之後，從舊版升級的人要注意：

- **不用手動轉資料**：資料庫結構沒變。舊格式的記憶（沒有類別、沒有角色、一條裡接好幾件事、縮排的子項目）照樣能顯示、整理和精簡，新舊格式混在一起也沒關係。
- **沒改過的提示詞會自動換新**：`config.yaml` 裡存的整理用、精簡用提示詞，只要是任何一版的預設、沒改過，載入時就會自動換成新版。
- **改過提示詞的人不會自動換**：自己改過的提示詞會保留，所以整理出來不會有類別和角色標記。要用新格式，到「記憶資料庫」頁按提示詞下面的「恢復預設」再存檔（你改的內容會被蓋掉，要的話先複製起來），或參考新的預設自己改。
- **舊記憶是慢慢轉換的**：某個人又在 Discord 說話後，隔天整理時，他的記憶才會整份照新格式重寫；很久沒出現的人會一直維持舊格式。舊格式的記憶沒有角色標記，角色會把它當成「比較舊、不確定是跟誰說的」記憶。

## 功能


- **PySide6 GUI**：所有設定都在視窗裡改，存成 `config.yaml`（token、API key 明碼存放，只在本機跑）。
- **多個 AI 服務**：OpenAI 相容（OpenAI、Ollama、vLLM、LM Studio、llama.cpp…）與 Anthropic 相容伺服器，可分別指定給「對話 / 看圖 / 整理記憶 / 插話」。
- **本機模型建議用 Basalt**：用 [Basalt-RTX-Spark-Scripts](https://github.com/eavictor/Basalt-RTX-Spark-Scripts) 一鍵安裝、下載模型、啟動，能看圖也能直接看影片；在「AI 服務」頁新增 OpenAI 類型，base URL 填 `http://<Basalt 主機>:8080/v1`（`3-start.cmd` 啟動時會印出來）。[TensorFold-RTX-Spark-Scripts](https://github.com/eavictor/TensorFold-RTX-Spark-Scripts) 留著當備用，設定方式一樣。
- **多個角色同時上線**：每個角色有自己的 Discord bot token、角色描述、呼叫關鍵字，可選擇自己的對話模型、負責的頻道。在「執行」頁可一起或個別啟動 / 停止。
- **不重複回覆**：見上方「設計重點」。插話的機率、冷卻、閒置時間可調；預設不標記使用者；模型可回 `[SKIP]` 不插話。
- **角色互動**：角色之間被 @ 或回覆時會互相對話，頻道連續 N 則都是 bot 發言就停，避免無限對聊。
- **共用的使用者記憶**：見上方「設計重點」。角色可即時記筆記，每天定時整理一次。
- **圖片**：附件、貼圖、連結預覽圖都會送給有視覺能力的模型；對話模型看不到圖時，改用「看圖」模型先描述圖片。回覆一張舊圖片並標記 bot 也會一起帶上那張圖。
- **影片**：能直接看影片的服務（「AI 服務」頁勾「能直接看整段影片」，例如 Gemini、Qwen-VL、Basalt（模型要支援影片，例如 Qwen3.8 Flash-Next）、TensorFold v1.4.1 以上（`/v1/models` 的 `input_types` 有 `video`）；只限 OpenAI 類型）會收到整段影片（OpenAI 格式的 `video_url`，`data:video/mp4;base64,...`），伺服器拒收時自動改送截圖；其他能看圖的模型收到平均分布的幾張截圖（附時間）。張數和大小上限在「行為」頁，張數 0 = 不看影片。
- **GIF 動圖**：GIF 附件、動態 WebP / APNG、GIF 貼圖、Tenor / Giphy 的 GIF 都當成短片看：能直接看影片的服務收到轉好的 MP4，其他模型收到平均分布的幾張截圖（附秒數），張數用「行為」頁的影片截圖張數（設 0 = 只看第一格）。影片模型大約每秒只取 2 格畫面，所以比「張數」秒還短的動圖會放慢到那麼長再送（例如 2 秒的動圖、張數 6 → 放慢成 6 秒），並告訴模型原本多長。同一則訊息最多帶一段影片或動圖，其他動圖只送一格。伺服器一次收的圖有上限時（「AI 服務」頁的「每次最多幾張圖」，或伺服器回錯誤時自動偵測），截圖會拼成一張附編號和時間的圖。截圖用 PyAV（`pip install av`，內含 ffmpeg），解碼和編碼都在背景執行緒，不會卡住 bot。
- **伺服器表情**：訊息裡的自訂表情會變成好讀的 `:名字:`；角色提示裡會列出這個伺服器的自訂表情，角色寫 `:名字:` 就會送出真的表情。「看圖」模型會把每個表情圖案看一次，寫一句描述存進資料庫，之後所有角色都知道那個表情長什麼樣子，不必每次送圖（讀圖模型沒開時先只用名字，10 分鐘後再試）。只用得到同一個伺服器的表情，限定身分組才能用的表情會略過。提示裡最多列幾個表情可在「行為 / 插話」頁設定（0～500 個，預設 500，0 = 不列出）；數字越大角色能挑的表情越多，但提示詞也越長。
- **表情反應**：角色回覆裡寫 `[反應: 😂 :名字:]` 會被拿掉，改成在對方訊息上按反應（最多 3 個），也可以只按反應不說話。需要「新增反應」權限。表情和反應都能在「行為」頁關掉。
- **語音**：Discord 語音訊息 / 音訊附件轉文字（OpenAI 相容 `/audio/transcriptions` API，或本機 faster-whisper）。
- **上網**：角色可以用 `web_search` 搜尋、`fetch_url` 讀網頁（function calling，由程式代為執行，不需要瀏覽器擴充功能）；使用者貼的連結會自動讀取。搜尋依序嘗試自架 SearXNG → Brave Search API（沒設定或失敗就換下一個；都沒設定就只讀網頁），不使用 Google / Bing 等公開搜尋網站。SearXNG 的架法見 [SEARXNG.md](SEARXNG.md)（Docker Compose），飛牛OS 見 [SEARXNG_FNOS.md](SEARXNG_FNOS.md)。
- **MCP 工具**：在「MCP」頁加 MCP 伺服器（本機程式 stdio，或 Streamable HTTP / SSE 網址），再到「角色」頁勾選每個角色可以用哪些伺服器；角色被叫到、而且對話模型支援工具呼叫時，就能用那些伺服器提供的工具（自己插話時不用）。伺服器第一次用到時才啟動，之後保持連線；連不上的伺服器會略過，60 秒內不重試。可以設定「只開放這些工具」，Discord 上任何人都能叫角色用這些工具，有寫入、刪除、付費功能的伺服器請務必限制。工具次數上限和網路搜尋共用。本機程式的錯誤訊息記在 `mcp_logs\`。
- **無頭瀏覽器讀網頁**：一般讀取失敗或內容太少（需要 JavaScript 的網站）時，用 Playwright 開電腦上的 Chrome / Edge 來讀。每次都是全新、沒登入的臨時瀏覽器，只讀文字。網站要求人機驗證或登入時，角色會直接說看不到，不會嘗試繞過。
- **擋本機 / 內網**：不讀 127.x、10.x、172.16–31.x、192.168.x、169.254.x、100.64–127.x（Tailscale / CGNAT）、IPv6 本機與內網位址；網頁裡偷連這些位址的請求也會被擋。例外是「網路」頁設定的 SearXNG：只放行那台主機的那個埠號（例如 `192.168.1.1:8888`），同一台機器的其他服務照樣擋。讀到的 JSON（例如 SearXNG 的 `format=json`）會把 `\uXXXX` 轉回正常文字再給模型。
- **資料庫**：透過 SQLAlchemy，預設 SQLite，可在 GUI 切換到 PostgreSQL、MySQL / MariaDB、Microsoft SQL Server。

## 安裝

點兩下 `setup.cmd`：建立虛擬環境 `.venv`（要先裝好 Python 3）並安裝 `requirements.txt` 的套件。之後更新程式、套件清單有變時，再點一次就好。

也可以自己下指令：

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

## 啟動

點兩下 `run.cmd` 開啟設定視窗（不會留黑色的命令列視窗；執行紀錄在 `fishtank.log`）。還沒安裝或套件缺了時，會提示先執行 `setup.cmd`。

也可以自己下指令：

```powershell
.venv\Scripts\python main.py
```

有兩種開始方式：

- **從範例開始**：把範例複製成 `config.yaml`（懶得複製的話，直接把檔名改成 `config.yaml` 也可以）。裡面已經填好五個角色的人設，只要補上 Discord token 和 AI 服務的 key 就能用；用不到的角色整段刪掉或把 `enabled` 改成 `false`。沒寫到的設定會自動用內建預設值；在 GUI 按一次儲存後，所有設定都會完整寫進檔案（範例裡的註解會消失）：

  ```powershell
  Copy-Item config_example.yaml config.yaml
  ```

- **從空白開始**：直接執行。第一次執行時會在程式旁自動建立通用的空白 `config.yaml`（一個「新角色」填寫範本、一筆空白的 AI 服務，不含任何 token / key），並開啟設定視窗。

`config_example.yaml` 不含任何 token / key，可以放上 GitHub；`config.yaml` 已列在 `.gitignore`，不會被上傳。不要直接修改範例檔，請先複製。
`config.yaml`、資料庫、log 一律放在 `main.py` 旁邊，不管從哪個資料夾啟動。

不開 GUI（例如放在伺服器上），會啟動所有「已啟用且有 token」的角色；找不到設定檔或沒有可啟動的角色時，會改開設定視窗：

```powershell
.venv\Scripts\python main.py --headless
```

用另一份設定檔：

```powershell
.venv\Scripts\python main.py -c shark.yaml
```

## Discord 端設定

每個角色都要做一次：

1. 到 [Discord Developer Portal](https://discord.com/developers/applications) 建立 Application（名字、頭像就是角色在 Discord 上的樣子）→ **Bot** → 取得 token，貼到 GUI「角色」頁該角色的 token 欄。
2. 同一頁的 **Privileged Gateway Intents** 開啟 **Message Content Intent**（見下方 Intent 表）。
3. OAuth2 → URL Generator 勾 `bot`，再勾下方權限表裡「必要」的權限，用產生的連結邀請 bot。
4. （選用）設成私人 bot，只有你能把它加進伺服器：
   1. 先到 **安裝** 頁 → **安裝連結**，從「Discord 提供的連結」改成 **無**，儲存。
   2. 再回 **機器人** 頁，取消勾選 **公開機器人**，儲存。

   順序不能反。安裝連結還是「Discord 提供的連結」時就取消「公開機器人」，存檔會被擋，出現「私人應用程式不得使用預設授權連結」的錯誤。改成私人後，第 3 步產生的邀請連結照樣能用，只是只有你能用。

### Privileged Gateway Intents

中文版 Developer Portal 上這三個 Intent 的名稱沒有翻譯，照網頁寫英文。
The Chinese Developer Portal leaves these intent names in English, so they're listed as shown there.

| Intent | 必要？ Required? | 用途 | Purpose |
|---|---|---|---|
| Presence Intent | ❌ 不需要 | — | — |
| Server Members Intent | ❌ 不需要 | — | — |
| Message Content Intent | ✅ 必要 | 讀訊息文字、附件和嵌入內容；沒開只會收到空訊息 | Read message text, attachments and embeds; without it messages arrive empty |

### Bot 權限 Bot permissions

中文名稱照 Developer Portal「機器人」頁的「機器人權限」勾選表。
Chinese names match the "Bot Permissions" checklist on the Developer Portal's Bot page.

| 分類 Category | 權限 | Permission | 必要？ Required? | 用途 | Purpose |
|---|---|---|---|---|---|
| 一般權限 General | 檢視頻道 | View Channels | ✅ 必要 | 看到頻道、收到裡面的訊息 | See the channel and receive its messages |
| 一般權限 General | 管理者 | Administrator | ❌ 不要勾 | — | Don't grant it |
| 文字權限 Text | 傳送訊息 | Send Messages | ✅ 必要 | 在頻道裡回話、顯示「正在輸入…」 | Reply in channels and show the typing indicator |
| 文字權限 Text | 在討論串中傳送訊息 | Send Messages in Threads | ⭕ 選用 | 在討論串裡回話；不勾的話角色在討論串裡沒辦法回話 | Reply inside threads; without it characters can't reply in threads |
| 文字權限 Text | 讀取訊息歷史記錄 | Read Message History | ✅ 必要 | 讀最近的對話當上下文、讀被回覆的那則訊息、用「回覆」功能回話 | Read recent messages as context, fetch the message being replied to, and reply to messages |
| 文字權限 Text | 嵌入連結 | Embed Links | ⭕ 選用 | 角色貼出的網址會顯示預覽 | Show previews for links the character posts |
| 文字權限 Text | 附加檔案 | Attach Files | ❌ 不需要 | 角色只傳文字 | Characters only send text |
| 文字權限 Text | 新增反應 | Add Reactions | ⭕ 選用 | 角色對訊息按表情反應 | Let characters react to messages with emoji |
| 文字權限 Text | 使用外部表情符號 | Use External Emojis | ❌ 不需要 | 角色只用同一個伺服器的表情，這不用額外權限 | Characters only use the current server's emoji, which needs no extra permission |
| 文字權限 Text | 提及所有人 | Mention Everyone | ❌ 不需要 | 程式關掉了所有大範圍標記，最多只 ping 被回覆的人 | Mass mentions are disabled in code; at most the person being replied to is pinged |
| 語音權限 Voice | （全部） | (all) | ❌ 不需要 | 角色不進語音頻道 | Characters don't join voice channels |

其他沒列出的權限都不用勾。只勾 3 個必要權限時，「權限整數」是 `68608`；每勾一個選用權限就加上它的數值：「在討論串中傳送訊息」`274877906944`、「嵌入連結」`16384`、「新增反應」`64`。全部勾起來是 `274877992000`。
Leave every other box unchecked. With just the 3 required permissions the permissions integer is `68608`; add each optional permission's value: Send Messages in Threads `274877906944`, Embed Links `16384`, Add Reactions `64`. With everything checked it is `274877992000`.

沒有「檢視頻道」或「傳送訊息」權限的頻道，角色會自動略過，不會報錯。
Channels where the bot lacks View Channels or Send Messages are skipped silently.

## 設定重點

| 頁面 | 說明 |
| --- | --- |
| AI 服務 | 每個伺服器一筆。OpenAI 類型的 base URL 通常以 `/v1` 結尾；Anthropic 類型填 `https://api.anthropic.com`（不加 `/v1`）。可按「測試連線」、「抓取模型清單」。雲端服務可以挑模型和「思考強度」（OpenAI 類型送 `reasoning_effort`，Anthropic 類型送 adaptive thinking 加 effort；none = 不思考）。本機伺服器通常啟動時就決定好模型和思考方式，兩個都留空即可。回覆常是空的就把最大輸出 tokens 調大。 |
| 模型分配 / 語音 | 指定各功能用哪個 AI 服務；語音辨識模式。 |
| 角色 | 每個角色的 Client ID、Discord bot token、邀請連結的選用權限、是否啟用、對話模型、負責頻道、呼叫關鍵字、可用的 MCP 伺服器、角色描述。Client ID 和 token 都填了才會產生邀請連結。角色描述只要寫人設本身；聊天環境、其他角色、記憶、當下任務會由程式自動附加。 |
| Discord | 所有角色共用的頻道限制、忽略的使用者 ID（所有角色都不理他們：不回覆、不插話）、私訊、角色互相對話與連續上限。 |
| 行為 / 插話 | 參考訊息數、回覆長度、出錯和超過呼叫次數時的回覆、語言規則與提醒、插話機率與條件。 |
| MCP | MCP 伺服器清單：連線方式（本機程式 / 網址）、啟動指令與參數、環境變數、網址與 headers、只開放哪些工具、每次呼叫的時間上限；「測試連線」會列出伺服器的工具。 |
| 記憶資料庫 | 資料庫（類型、主機、帳號密碼、測試連線、轉換資料）、每天整理的時間、是否允許角色即時記筆記、記憶長度、舊訊息保留天數與每人保留則數、整理用的提示詞、記憶超過上限時精簡用的提示詞。 |
| 使用者限制 / 記憶 | 每位使用者的呼叫次數上限（每分鐘、每小時或每天最多幾次，預設不限；可選每個角色分開算或所有角色合起來算；超過時角色回一句提醒，之後到降回上限內前都不回應，存檔後馬上生效）。頁面上方可以設定新使用者的預設上限（按「儲存設定」生效），只套用到之後第一次說話的人，現有使用者不受影響。手動查看 / 修改 / 刪除每位使用者的記憶與即時筆記：可搜尋、對照該使用者最近的訊息、手動新增（輸入 Discord 使用者 ID）、只讓 AI 整理某一位；「匯出…」把所有人的記憶和即時筆記存成 JSON（完整資料、可備份）或 Markdown（方便閱讀）；「匯入…」讀回 JSON 匯出檔，已經有不同記憶的人可選擇保留或覆蓋，即時筆記只補上沒有的。 |

執行中按「儲存設定」會立即套用；改了某角色的 token 要重新啟動該角色，換了資料庫要全部停止再啟動。

## 檔案

| 檔案 | 用途 |
| --- | --- |
| `main.py` | 進入點（GUI / `--headless`） |
| `setup.cmd` / `run.cmd` | 點兩下安裝套件 / 開啟設定視窗 |
| `gui.py` | PySide6 設定與控制介面 |
| `runner.py` | 在背景執行緒跑所有角色，給 GUI 個別啟動 / 停止 |
| `bot.py` | `Hub`（每則訊息只處理一次、決定誰回、共用圖片 / 語音 / 記憶）與每個角色的 Discord bot |
| `llm.py` | OpenAI / Anthropic 相容 API 的統一介面（含圖片、工具呼叫） |
| `websearch.py` | 上網搜尋、讀網頁、擋本機 / 內網 |
| `mcp_tools.py` | 連線 MCP 伺服器、把它們的工具交給角色 |
| `browser.py` | Playwright 無頭瀏覽器讀網頁、偵測被擋的頁面 |
| `media.py` | 圖片縮放轉檔、影片截圖、表情拼圖、語音轉文字 |
| `emojis.py` | 自訂表情的 `<:名字:ID>` ↔ `:名字:` 轉換、解析 `[反應: …]` |
| `memory_export.py` | 使用者記憶的匯出（JSON / Markdown）與匯入（JSON） |
| `store.py` | 所有資料庫存取（SQLAlchemy）：訊息記錄、共用記憶、即時筆記、排程狀態；網址組裝、跨資料庫轉換 |
| `config.py` | 設定結構與 YAML 讀寫 |
| `log_setup.py` | log 設定（畫面與 `fishtank.log`） |
| `config_example.yaml` | 範例設定（大肥魚、大小姐、Grok、豆包、Gemini 五個角色，不含 token / key） |
| `requirements.txt` | 需要的 Python 套件（`setup.cmd` 會照這份安裝） |
| `SEARXNG.md` | 用 Docker Compose 架 SearXNG（給 `web_search` 用）的教學 |
| `SEARXNG_FNOS.md` | 在飛牛OS（fnOS）上架 SearXNG 的教學，用同一份 compose |
| `.gitignore` | 不進 git 的檔案：虛擬環境、含 token / key 的設定、資料庫、log、匯出的記憶、MCP log |

執行後會產生這些檔案（都不進 git）：

| 檔案 | 用途 |
| --- | --- |
| `config.yaml` | 你的設定，GUI 存檔時寫入；含 token、API key，不要分享 |
| `fishtank.db`（`-wal`、`-shm`） | 預設的 SQLite 資料庫：訊息記錄、使用者記憶、即時筆記、排程狀態 |
| `fishtank.log`（`.1`～`.3`） | 程式的 log，滿 2 MB 換新檔，舊的留 3 份 |
| `記憶匯出_*.json` / `記憶匯出_*.md` | 從 GUI 匯出的使用者記憶，含個人資料 |
| `mcp_logs\` | 本機 MCP 伺服器的錯誤訊息，每台伺服器一個檔 |
| `.venv\` | `setup.cmd` 建立的 Python 虛擬環境 |

## 資料庫

所有資料（訊息記錄、使用者記憶、即時筆記、排程狀態）都透過 SQLAlchemy 存取，程式碼都在 `store.py`，沒有手寫 SQL。預設是程式旁邊的 SQLite 檔案 `fishtank.db`，不用另外安裝任何東西。

| 資料庫 | 驅動（已列在 requirements.txt） | 預設連接埠 |
| --- | --- | --- |
| SQLite（預設） | 內建 | — |
| PostgreSQL | `pg8000` | 5432 |
| MySQL / MariaDB | `PyMySQL` | 3306 |
| Microsoft SQL Server | `pymssql` | 1433 |

切換方式（GUI「記憶資料庫」頁的「資料庫」區）：

1. 在資料庫伺服器上**先建立好資料庫**（例如 `fishtank`），資料表會自動建立。
2. 選資料庫類型，填主機、連接埠、資料庫名稱、帳號、密碼（密碼有特殊符號也沒關係），按「**測試連線**」。
3. 按「儲存設定」，然後全部停止、重新啟動角色。

要把舊資料帶過去，在第 3 步之前：先到「執行」頁**全部停止**，再按「**把目前的資料轉換到這個資料庫**」。
聊天記錄、使用者記憶、即時筆記、排程狀態都會複製過去；新資料庫已經有的資料會跳過、不會覆蓋，原本的資料庫不會被修改或刪除，可以重複執行（中途失敗的話，再按一次會接著做）。轉換完成後會問你要不要直接改用新的資料庫並儲存設定。
不轉換的話，新資料庫從空的開始。任何兩種資料庫之間都能轉換，包括從 PostgreSQL 轉回 SQLite。

資料庫讀寫都在獨立的背景執行緒進行：資料庫很慢或暫時連不上時，角色只會讓用到資料的那幾則回覆變慢，不會卡住 Discord 連線和其他角色；GUI 視窗也不會卡死，等待期間會顯示「正在等資料庫回應」。

跨資料庫的細節都處理好了：文字欄位用 Unicode（SQL Server 是 `NVARCHAR`），MySQL 用 `utf8mb4`，中文和 emoji 都存得進去；時間欄位存成真正的日期時間（UTC）：PostgreSQL 是 `TIMESTAMP WITH TIME ZONE`、SQL Server 是 `DATETIMEOFFSET`、MySQL 是 `DATETIME(6)`。

## 範例角色的來源與授權

`config_example.yaml` 裡的五個角色都是中文社群的「AI 娘」二創，**不是官方角色**，人設整理自：

- 萌娘百科：[DeepSeek娘](https://zh.moegirl.org.cn/DeepSeek%E5%A8%98)、[Claude娘](https://zh.moegirl.org.cn/Claude%E5%A8%98)、[Grok娘](https://zh.moegirl.org.cn/Grok)、[豆包](https://zh.moegirl.org.cn/%E8%B1%86%E5%8C%85AI)、[Gemini娘](https://zh.moegirl.org.cn/Gemini%E5%A8%98)
- 百度百科：[大肥鱼](https://baike.baidu.com/item/%E5%A4%A7%E8%82%A5%E9%B1%BC/69656957)

萌娘百科的內容以 [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/deed.zh-hant) 授權（須標示出處、不可商用、衍生作品以相同方式授權）；女僕鯨魚娘形象的原作者（上善無形「溟月」、ZipZipPipe）也以同樣條件開放二創並禁止商用。使用這些範例角色時請遵守這些條件。原設定中不適合一般群組的部分（Grok娘的 R18 內容、Gemini娘「嘗試卸載自己」的描寫）已經略去。

## 目前的限制

- 語音是指「語音訊息 / 音訊檔」，不會進語音頻道即時聽人講話（discord.py 不支援接收語音）。
- 即時記筆記（`remember`）和上網都需要模型支援工具呼叫；不支援的模型仍然會讀記憶、每天整理也照常進行。
- 很多中國的開源模型就算提示詞要求繁體中文，回覆或整理記憶時還是常常會用簡體中文，這是模型本身的習慣，程式沒辦法完全避免。記憶這部分有補救：整理好的記憶如果還是簡體，會再請模型轉成繁體一次（「記憶資料庫」頁可以關掉）；轉出來的結果不可靠時保留原文。角色的聊天回覆沒有做這個處理，在意的話可以在角色設定裡再強調一次，或換一個中文比較穩的模型。
- `config.yaml`、資料庫和匯出的記憶檔（`記憶匯出_*.json` / `.md`）含 token、API key、聊天記錄或個人資料，已列在 `.gitignore`，不要上傳；匯出檔改名或存到別處時要自己留意。
