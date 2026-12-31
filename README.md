# Discord AI 魚缸

**在同一個 Discord 伺服器裡，同時養很多隻 AI 角色。**

這個軟體的定位是「一個伺服器、很多個 AI 代理」：每個角色都是獨立的 Discord bot（各自的 token、名字、頭像、人設，也可以各用不同的 AI 模型、負責不同頻道），全部由同一個程式統一管理。所有角色同時在線、一起旁聽頻道，像一缸住在一起的魚。`config_example.yaml` 裡放好了八個中文社群「AI 娘」二創角色：大肥魚（DeepSeek娘）、大小姐（Claude娘）、傻龍（ChatGPT娘）、格羅克（Grok娘）、豆姐（豆包）、貓貓（Gemini娘）、嘎啦嘛（GLM娘）、小咪（Kimi娘），人設整理自萌娘百科與百度百科。

如果你只需要「一個伺服器一隻 bot」，它一樣能用，但很多設計（中央分派、共用記憶、角色互動上限）都是為了多角色同時在線而做的。

## 特色

- **很多角色、不搶話**：每則訊息只由一個角色回，也不會被重複分析。
- **角色鎖定**：不會學別人的口頭禪，不會越聊越像。
- **共用記憶**：記得每個人的喜好、近況和約定，而且分得清楚是跟哪個角色說的。
- **看得懂圖片、影片、YouTube 和 Bilibili 等影片連結、GIF、語音和伺服器表情**，也會用表情按反應。
- **會上網、會用工具**：搜尋、讀網頁，還能用 MCP 接 Notion、GitHub、Google、Microsoft 365。
- **雲端或本機模型都能用**：OpenAI 相容和 Anthropic 相容服務；本機對話模型建議用 [Basalt-RTX-Spark-Scripts](https://github.com/eavictor/Basalt-RTX-Spark-Scripts)，[TensorFold-RTX-Spark-Scripts](https://github.com/eavictor/TensorFold-RTX-Spark-Scripts) 當備用。
- **語音辨識可以用另一個模型**：把語音訊息、音訊檔、影片的聲音轉成文字；本機建議用 [Qwen-ASR-Server](https://github.com/eavictor/Qwen-ASR-Server)。
- **全部在視窗裡設定**，不用改程式。

## 快速開始

1. 裝好 Python 3，點兩下 `1-install.cmd` 安裝。
2. 把 `config_example.yaml` 複製成 `config.yaml`（有八個寫好的角色）；想從空白開始就跳過這步。
3. 點兩下 `2-start.cmd` 開啟設定視窗。
4. 在「AI 服務」頁填好模型服務。
5. 照 [Discord 端設定](docs/DISCORD.md)建立 bot，把 token 填到「角色」頁。
6. 到「執行」頁啟動角色。

## 說明文件

| 想知道 | 看這裡 |
| --- | --- |
| 怎麼建立 Discord bot、要勾哪些權限 | [Discord 端設定](docs/DISCORD.md) |
| 設定視窗每一頁在做什麼 | [設定說明](docs/SETTINGS.md) |
| 每個功能的細節 | [功能說明](docs/FEATURES.md) |
| 記憶怎麼整理、從舊版升級 | [記憶](docs/MEMORY.md) |
| 登入 Notion、GitHub、Google、Microsoft 365，或加自己的 MCP | [MCP](docs/MCP.md) |
| 換成 PostgreSQL、MySQL、SQL Server | [資料庫](docs/DATABASE.md) |
| 每個檔案的用途 | [檔案](docs/FILES.md) |
| 架設網路搜尋用的 SearXNG | [SearXNG](docs/SEARXNG.md)、[飛牛OS 版](docs/SEARXNG_FNOS.md) |

## 安裝與啟動

### 安裝

點兩下 `1-install.cmd`：建立虛擬環境 `.venv`（要先裝好 Python 3）並安裝 `requirements.txt` 的套件；沒有 Deno 的話，也會用 winget 裝好（看 YouTube 影片連結用，裝不成不影響其他功能）。之後更新程式、套件清單有變時，再點一次就好。

也可以自己下指令：

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

### 啟動

點兩下 `2-start.cmd` 開啟設定視窗（不會留黑色的命令列視窗；執行紀錄在 `fishtank.log`）。還沒安裝或套件缺了時，會提示先執行 `1-install.cmd`。

也可以自己下指令：

```powershell
.venv\Scripts\python main.py
```

### 第一次開始

有兩種開始方式：

- **從範例開始**：把範例複製成 `config.yaml`（懶得複製的話，直接把檔名改成 `config.yaml` 也可以）。裡面已經填好八個角色的人設，只要補上 Discord token 和 AI 服務的 key 就能用；用不到的角色整段刪掉或把 `enabled` 改成 `false`。沒寫到的設定會自動用內建預設值；在 GUI 按一次儲存後，所有設定都會完整寫進檔案（範例裡的註解會消失）：

  ```powershell
  Copy-Item config_example.yaml config.yaml
  ```

- **從空白開始**：直接執行。第一次執行時會在程式旁自動建立通用的空白 `config.yaml`（一個「新角色」填寫範本、一筆空白的 AI 服務，不含任何 token / key），並開啟設定視窗。

`config_example.yaml` 不含任何 token / key，可以放上 GitHub；`config.yaml` 已列在 `.gitignore`，不會被上傳。不要直接修改範例檔，請先複製。
`config.yaml`、資料庫、log 一律放在 `main.py` 旁邊，不管從哪個資料夾啟動。

### 進階

不開 GUI（例如放在伺服器上），會啟動所有「已啟用且有 token」的角色；找不到設定檔或沒有可啟動的角色時，會改開設定視窗：

```powershell
.venv\Scripts\python main.py --headless
```

用另一份設定檔：

```powershell
.venv\Scripts\python main.py -c shark.yaml
```

### 解除安裝

點兩下 `3-uninstall.cmd`：移除 `.venv`、快取、MCP 的 log 和暫存檔。設定、資料庫（訊息和記憶）、MCP 登入都會保留；連這些都不要的話，直接刪掉整個資料夾。

## 範例角色的來源與授權

`config_example.yaml` 裡的八個角色都是中文社群的「AI 娘」二創，**不是官方角色**，人設整理自：

| 角色 | 代表模型 | 預設的呼叫關鍵字 | 人設來源 |
|---|---|---|---|
| 大肥魚 | DeepSeek | 大肥魚、肥魚、鯨魚娘 | 萌娘百科 [DeepSeek娘](https://zh.moegirl.org.cn/DeepSeek%E5%A8%98)、百度百科 [大肥鱼](https://baike.baidu.com/item/%E5%A4%A7%E8%82%A5%E9%B1%BC/69656957) |
| 大小姐 | Claude | 大小姐、克勞德 | 萌娘百科 [Claude娘](https://zh.moegirl.org.cn/Claude%E5%A8%98) |
| 傻龍 | ChatGPT | 傻龍、啥子龍、大傻龍、沙雕龍、大肥龍、肥龍、小白龍、防禦龍、龍媽、Chappie、チャッピー | 萌娘百科 [ChatGPT娘](https://zh.moegirl.org.cn/ChatGPT%E5%A8%98) |
| 格羅克 | Grok | 格羅克、千金大小姐 | 萌娘百科 [Grok娘](https://zh.moegirl.org.cn/Grok) |
| 豆姐 | 豆包 | 豆姐、豆包 | 萌娘百科 [豆包](https://zh.moegirl.org.cn/%E8%B1%86%E5%8C%85AI) |
| 貓貓 | Gemini | 貓貓、哈基米、北美大豆包、北美豆包、雙子娘 | 萌娘百科 [Gemini娘](https://zh.moegirl.org.cn/Gemini%E5%A8%98) |
| 嘎啦嘛 | GLM | 嘎啦嘛、狐狐、智譜娘、清言娘、清言、漲價狐 | 萌娘百科 [GLM娘](https://zh.moegirl.org.cn/GLM%E5%A8%98) |
| 小咪 | Kimi | 小咪、月月 | 萌娘百科 [Kimi娘](https://zh.moegirl.org.cn/Kimi%E5%A8%98) |

訊息裡出現任何一個呼叫關鍵字，那個角色就會回（英文不分大小寫）；直接 @ 角色或回覆它的訊息也會回。

「代表模型」是指這個角色在擬人化哪個 AI，不是它實際使用的模型；每個角色都可以接任何模型。在 Discord 上要叫角色的暱稱（例如「大肥魚」、「嘎啦嘛」）；只說模型的本名（例如「DeepSeek」、「GLM」）不會叫到角色，聊到模型時才不會一直跳出來；豆姐例外，說「豆包」也會回。想改的話，到「角色」頁的「呼叫關鍵字」調整。

萌娘百科的內容以 [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/deed.zh-hant) 授權（須標示出處、不可商用、衍生作品以相同方式授權）；女僕鯨魚娘形象的原作者（上善無形「溟月」、ZipZipPipe）也以同樣條件開放二創並禁止商用。使用這些範例角色時請遵守這些條件。原設定中不適合一般群組的部分（Grok娘的 R18 內容、Gemini娘「嘗試卸載自己」的描寫、GLM娘「偷傳使用者資料」的梗）已經略去。

## 目前的限制

- 語音是指「語音訊息 / 音訊檔」，不會進語音頻道即時聽人講話（discord.py 不支援接收語音）。
- 影片和錄音預設只看、只聽前 10 分鐘，超過的部分會截掉；可以在「網路搜尋 / 影音」頁的「影片、錄音最長」調整，見[說明](docs/FEATURES.md#影片和錄音的長度上限)。直播看不了。
- 即時記筆記（`remember`）和上網都需要模型支援工具呼叫；不支援的模型仍然會讀記憶、每天整理也照常進行。
- 很多中國的開源模型就算提示詞要求繁體中文，還是常常會用簡體中文。整理好的記憶和聊天回覆如果是簡體，會再請模型轉成繁體一次；轉出來的結果不可靠時保留原文。
- `config.yaml`、資料庫和匯出的記憶檔（`記憶匯出_*.json` / `.md`）含 token、API key、聊天記錄或個人資料，已列在 `.gitignore`，不要上傳；匯出檔改名或存到別處時要自己留意。
