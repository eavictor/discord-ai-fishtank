# MCP

[← 回到 README](../README.md)

MCP 伺服器給角色額外的工具，例如讀 Gmail、查 Notion。

**登入內建的服務**：[共同步驟](#登入內建的服務)、[Notion](#notion)、[GitHub](#github)、[Google](#googlegmail日曆雲端硬碟)、[Microsoft 365](#microsoft-365)、[登入後要知道的事](#登入後要知道的事)

**其他**：[自行新增 MCP 伺服器](#自行新增-mcp-伺服器)、[連不上或角色不用工具時](#連不上或角色不用工具時)、[資料存在哪裡](#資料存在哪裡)

## 登入內建的服務

「MCP」頁左邊已經列好 Notion、GitHub、Microsoft 365 和 Google 各服務，灰色是還沒設定。每個服務都是這樣登入：

1. 照下面各服務的說明準備好 Client ID（Notion 不用）。
2. 在「MCP」頁點那個服務，「存取方式」選「只讀」或「讀寫」（預設只讀）。
3. 填 Client ID 和 Client secret，按「登入」。
4. 瀏覽器會打開登入頁，登入並同意，看到完成後回到程式，會顯示「已登入」。
5. 設定「誰可以用」。私人帳號請選「只有白名單上的人」。
6. 按「儲存設定」，再到「角色」頁勾選哪個角色可以用，再儲存一次。

之後 token 會自動更新，重開程式不用重新登入。登入過期或在服務那邊撤銷時，程式會提醒，回來按「重新登入」就好。

需要填回呼網址的服務，一律填：

```text
http://localhost:47813/callback
```

以下 GitHub、Google、Microsoft 網站上的按鈕名稱照官方英文說明寫，中文介面的名稱可能不同。

### Notion

不用準備，直接按「登入」，在瀏覽器登入 Notion 並同意。

- 只有工作區的成員可以連，訪客不行。
- 公司的工作區可能要先由管理員允許（[官方說明](https://developers.notion.com/docs/get-started-with-mcp)）。

### GitHub

先建立一個 OAuth app（[官方說明](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/creating-an-oauth-app)）：

1. 打開 [Developer settings → OAuth apps](https://github.com/settings/developers)，按 **New OAuth App**（第一次建立時按鈕是 **Register a new application**）。
2. **Application name** 自己取，**Homepage URL** 填自己的網址，例如你的 GitHub 頁面。
3. **Authorization callback URL** 填上面的回呼網址。
4. 按 **Register application**。
5. 在 app 的設定頁複製 Client ID，再按 **Generate a new client secret** 產生 secret。
6. 兩個都填到程式，按「登入」。

要讀組織的資料時，組織可能限制了 OAuth app，要請組織擁有者核准（[官方說明](https://docs.github.com/en/organizations/managing-oauth-access-to-your-organizations-data/about-oauth-app-access-restrictions)）。

### Google（Gmail、日曆、雲端硬碟…）

所有 Google 服務可以共用同一個 OAuth client，只要準備一次（[官方說明](https://developers.google.com/workspace/guides/configure-mcp-servers)）。先選一種準備方式，再[在程式裡登入](#在程式裡登入)。

#### 簡單的方式：個人模式

這是 Google 給「只有自己一個人用」的快速設定頁，建議先用這個：

- 不用自己啟用 API，也不用設定同意畫面。
- [沒有 7 天就要重新登入的限制](https://support.google.com/cloud/answer/15549945)，登入時也不會出現「未經驗證」的警告。
- 只能登入建立它的那個 Google 帳號，之後不能改成下面的完整設定；要改就另外建立一個專案。

步驟：

1. 打開 [Google 的個人模式設定頁](https://console.cloud.google.com/auth/overview/personal?apis=ws,wsmcp,tasksmcp&clientType=web&isAgent=true)。
2. 選專案，或按 **Create a new project** 建立一個。
3. **Name** 自己取；在 **Authorized redirect URIs** 按 **+ Add URI**，填上面的回呼網址。
4. 確認有勾 **Use this client for an AI-powered agent**，同意政策後按 **Continue**。
5. 複製 Client ID 和 Client Secret。

#### 完整的方式：自己設定

要登入好幾個 Google 帳號，或個人模式不能用時才需要。

**1. 建立專案、啟用 API**

到 [Google Cloud Console](https://console.cloud.google.com/) 建立一個專案，啟用要用的服務的 API：

| 服務 | 要啟用的 API | 工具能做什麼 |
| --- | --- | --- |
| Gmail | Gmail API、Gmail MCP API | 讀信、搜尋、草稿、寄信、丟垃圾桶、標籤 |
| 日曆 | Google Calendar API、Calendar MCP API | 查、建立、修改、刪除行程 |
| 雲端硬碟 | Google Drive API、Drive MCP API | 搜尋、讀取、建立、分享檔案、丟垃圾桶 |
| 文件 | Google Docs API、Docs MCP API | 讀、改文件 |
| 試算表 | Google Sheets API、Sheets MCP API | 讀、改儲存格 |
| 簡報 | Google Slides API、Slides MCP API | 讀、改簡報 |
| Tasks | Tasks MCP API | 查、建立、完成、刪除待辦 |
| 聯絡人 | People API | 搜尋聯絡人 |
| Chat | Google Chat API、Chat MCP API | 讀、傳訊息，管理成員 |

Chat 選「讀寫」的話，還要照官方說明設定 Chat app。

**2. 設定同意畫面（Google Auth Platform）**

1. 到 **Branding**，按 **Get Started**，填 **App name** 和 **User support email**。
2. **Audience** 選誰可以登入：
   - **Internal**：只有同公司或同學校的帳號。專案要屬於 Google Cloud 組織才能選。
   - **External**：任何 Google 帳號。一般 @gmail.com 選這個。
3. 填聯絡 email，同意政策後按 **Create**。
4. 選 External 的話，到 **Audience → Test users → Add users**，加入要登入的 Google 帳號。
5. 到 **Data Access → Add or Remove Scopes**，在 **Manually add scopes** 貼上要用的權限（見下面的[權限對照表](#google-權限對照表)），按 **Add to Table → Update → Save**。

**3. 建立 OAuth client**

1. 到 **Clients → Create Client**，**Application type** 選 **Web application**。
2. 在 **Authorized redirect URIs** 按 **+ Add URI**，填上面的回呼網址。
3. 勾 **Use this client for an AI-powered agent**。這個一定要勾，建立後不能改。
4. 按 **Create**，複製 Client ID 和 Client Secret。

**4. 選 External 的話，避免每 7 天重新登入**

| 狀態 | 誰能登入 | 登入能維持多久 |
| --- | --- | --- |
| **Testing**（剛建立時） | 只有 Test users 名單裡的帳號，最多 100 個 | [7 天](https://developers.google.com/identity/protocols/oauth2#expiration) |
| **In production** | 任何 Google 帳號 | 沒有 7 天限制 |

按 **Publish app** 就會變成 In production（[官方說明](https://support.google.com/cloud/answer/15549945)）。自己或少數人用[可以不送驗證](https://support.google.com/cloud/answer/13464323)，但登入時會先出現「未經驗證」的警告，確認是自己建立的 app 再繼續；這種 app 總共最多 100 個人登入。改好後回到程式按「重新登入」。

#### 在程式裡登入

兩種方式選一種：

- **一次登入**：按「MCP」頁左下的「一次登入所有Google服務」，填 Client ID 和 secret、選只讀或讀寫、勾要用的服務，按「登入」。之後仍可各自設定工具、「誰可以用」和哪個角色能用；登出會一起登出。
- **分開登入**：在清單裡點各個服務，各自登入，可以用不同帳號。同一個服務要接第二個帳號時，按「複製」。

一次登入和分開登入能維持的時間一樣，程式會自動更新。不過超過 6 個月沒用、在 Google 撤銷授權，或接了 Gmail 又改 Google 密碼時，還是要重新登入。

#### Google 權限對照表

「要求的權限」留空，程式就會依「存取方式」自動要求這些。填到 Google 網站或自己填時要用完整網址，前面加上 `https://www.googleapis.com/auth/`，例如 `https://www.googleapis.com/auth/calendar.readonly`；多個用空格分隔。

| 服務 | 網址裡的名稱 | 只讀 | 讀寫 |
| --- | --- | --- | --- |
| Gmail | `gmailmcp` | `gmail.readonly` | `gmail.modify`<br>`gmail.settings.basic` |
| 日曆 | `calendarmcp` | `calendar.readonly` | `calendar` |
| 雲端硬碟 | `drivemcp` | `drive.readonly` | `drive` |
| 文件 | `docsmcp` | `documents.readonly` | `documents` |
| 試算表 | `sheetsmcp` | `spreadsheets.readonly` | `spreadsheets` |
| 簡報 | `slidesmcp` | `presentations.readonly` | `presentations` |
| Tasks | `tasksmcp` | `tasks.readonly` | `tasks` |
| 聯絡人 | `people` | `contacts.readonly`<br>`directory.readonly`<br>`userinfo.profile` | `contacts.readonly`<br>`directory.readonly`<br>`userinfo.profile` |
| Chat | `chatmcp` | `chat.messages.readonly`<br>`chat.spaces.readonly`<br>`chat.memberships.readonly`<br>`chat.users.readstate.readonly` | `chat.messages`<br>`chat.spaces`<br>`chat.memberships`<br>`chat.users.readstate`<br>`chat.users.spacesettings` |

每個服務是獨立的 MCP 伺服器，網址是 `https://名稱.googleapis.com/mcp/v1`。這張表是 2026-12 向各伺服器查到的，Google 之後可能會改。

### Microsoft 365

微軟目前建議用 [Work IQ](https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/work-iq/mcp/overview)：信件、行事曆、Teams、檔案都在同一個伺服器，不用像 Google 一樣分開接。先確認這些條件：

- 只能用公司或學校帳號登入，個人的 outlook.com / hotmail.com 不行。
- 組織的管理員要先啟用 Work IQ，並[同意這些權限](https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/work-iq/permissions)。
- [按用量計費（Copilot Credits）](https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/work-iq/api-overview)，Discord 上的人叫角色查資料也算你組織的用量，請設好「誰可以用」。

設定步驟（[官方說明](https://learn.microsoft.com/en-us/entra/identity-platform/quickstart-register-app)）：

1. 到 [Microsoft Entra 系統管理中心](https://entra.microsoft.com)，**Entra ID → App registrations → New registration**。
2. **Name** 自己取，**Supported account types** 選 **Multiple Entra ID tenants**，按 **Register**。
3. 在 **Overview** 頁複製 **Application (client) ID**。
4. 到 **Authentication → Add Redirect URI**，選 **Mobile and desktop applications**，在 **Custom redirect URIs** 填上面的回呼網址，按 **Configure**。
5. 請管理員同意 Work IQ 的權限：只讀是 `WorkIQ.Read`。Work IQ 的所有權限都要管理員同意。
6. 回到程式，Client ID 填剛才複製的，Client secret 留空，按「登入」。

舊的分服務伺服器（`https://agent365.svc.cloud.microsoft/agents/servers/` 加上 `mcp_MailTools`、`mcp_CalendarTools`、`mcp_TeamsServer` 等）還在，但微軟[不建議新專案使用](https://learn.microsoft.com/en-us/microsoft-agent-365/tooling-servers-overview)。Microsoft 365 只測到打開登入頁為止，還沒有用真的帳號登入測試。

### 同時呼叫工具

依 MCP 伺服器的「位址＋port」排隊，所有角色共用：

- 位址和 port 都相同 → 一次只執行一個工具，前一個做完（或失敗、逾時）才輪到下一個。例如兩個服務都在 `http://localhost:8000`。
- 位址或 port 不同 → 可以同時執行。例如 `localhost:8000` 和 `localhost:8001`，或 Notion 和 GitHub。
- 用指令啟動的服務（stdio）沒有 port，每個服務各自排隊。

同一則回覆裡的工具本來就是一個接一個執行。這裡的 port 是 MCP 伺服器網址的 port，和登入用的「回呼埠」無關；登入一次只能登入一個服務。

### 登入後要知道的事

- 自己建立 OAuth app 時，回呼網址填 `http://localhost:47813/callback`。埠號 47813 只在登入時使用；被別的程式佔用時可以在「MCP」頁的「回呼埠」換一個，所有服務共用。
- ⚠ **改了回呼埠，MCP 服務需要重新登入。** 自己建立 OAuth app 的服務，要先把登記的回呼網址改成新的埠號再登入。
- 「存取方式」選「只讀」時，只開放伺服器標明不會改資料的工具，沒標明的不開放；另外依服務加一層：
  - Google、Microsoft 365：登入時只要求讀取權限。
  - GitHub：用[官方的只讀模式](https://github.com/github/github-mcp-server/blob/main/docs/server-configuration.md)。登入拿到的權限不變，是靠伺服器和本程式擋。
  - Notion：沒有只讀權限可選，由本程式擋；Notion 沒標明的工具，照[官方工具清單](https://developers.notion.com/docs/mcp-supported-tools)只開放讀取類。
- 登入後才改「存取方式」的話，工具馬上照新設定限制（儲存後），但要按「重新登入」，登入本身的權限才會跟著改。
- 「要求的權限」通常留空，由「存取方式」決定。不認得的服務留空會要求伺服器列出的全部權限，建議自己填。
- **角色用的是你登入的帳號。** Discord 上能叫角色的人，就能叫它用這個帳號做事：接了 Gmail，別人就能問出你的信件內容；信件、網頁裡的文字也可能誘導角色去呼叫工具。接私人帳號請把「誰可以用」設成「只有白名單上的人」、白名單只填自己，並用「只開放這些工具」限制。角色的回答整個頻道都看得到，也會留在對話記錄裡，私人的內容請用私訊問。
- 「登出」會刪掉這台電腦上的 token，但不會撤銷服務那邊的授權。
- 用 `--headless` 執行的話，先用 GUI 登入一次；瀏覽器要和程式在同一台電腦。
- GitHub、Google、Microsoft 365、Notion 都還沒有用真的帳號完整登入測試過。遇到問題時，以各服務的官方說明為準。
- 刪除內建的服務等於重設：會登出、清掉它的設定、從角色取消勾選，然後變回灰色的未設定狀態。

## 自行新增 MCP 伺服器

清單沒有的伺服器都可以自己加。先從伺服器的說明文件找到它是哪一種：給一行啟動指令的是「本機程式」，給網址的是「網址」。

### 1. 新增

到「MCP」頁按「新增」，填「名稱」。名稱會變成工具名稱的開頭，建議用英文，例如 `weather`。「啟用」保持勾選。

### 2. 填連線方式

| 連線方式 | 要填什麼 |
| --- | --- |
| 本機程式（stdio） | 「啟動指令」填程式，例如 `npx`、`uvx`、`python`；「參數」一行一個；需要 API key 的話填在「環境變數」，一行一個 `名稱: 值`。該程式要先裝好，例如 `npx` 要有 Node.js |
| 網址（Streamable HTTP） | 「網址」填伺服器給的網址，現在大多是這種 |
| 網址（舊版 SSE） | 說明文件寫 SSE 才選這個，填法相同 |

例如說明文件給的設定是這樣（`mcpServers` JSON，本程式不能直接匯入，要照著填）：

```json
{"mcpServers": {"everything": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-everything"], "env": {"API_KEY": "xxxx"}}}}
```

就填：名稱 `everything`、連線方式「本機程式（stdio）」、啟動指令 `npx`、參數兩行 `-y` 和 `@modelcontextprotocol/server-everything`、環境變數 `API_KEY: xxxx`。

### 3. 填驗證方式（只有網址才需要）

- **不用驗證**：跳過這步。
- **用 API key 或 token**：在「額外 headers」照說明文件填，例如 `Authorization: Bearer xxxx`。
- **要用帳號登入（OAuth）**：
  1. 勾「需要登入（OAuth）」。
  2. 「Client ID」和「Client secret」先留空，讓程式自動註冊。
  3. 「要求的權限（scope）」照說明文件只填需要的；留空會要求伺服器列出的全部權限。
  4. 按「登入」，在瀏覽器登入並同意，回到程式看到「已登入」就完成了。
  5. 如果跳出「這個服務不接受自動註冊」，先到該服務的網站建立 OAuth app，回呼網址填 `http://localhost:47813/callback`，把拿到的 Client ID 和 Client secret 填進來，再按「登入」。

### 4. 限制能做什麼、誰能用

- 「存取方式」預設是「讀寫」。只想讓角色查資料就改「只讀」：只開放伺服器標明不會改資料的工具，沒標明的不開放。登入後才改的話，要按「重新登入」。
- 「只開放這些工具」填工具名稱，用逗號分隔；留空是全部。
- 「誰可以用」預設是所有人。用到私人帳號、會花錢或會改資料的，請改成「只有白名單上的人」。

### 5. 測試

按「測試連線（列出工具）」。成功會列出所有工具，沒有開放給角色的會標「✕（不開放）」。

### 6. 儲存並給角色用

1. 按右下角「儲存設定」。
2. 到「角色」頁選角色，在「可用的 MCP 伺服器」勾選，再儲存一次。
3. 確認這個角色的對話模型，在「AI 服務」頁有勾「支援工具呼叫」。
4. 在 Discord 叫那個角色做一件用得到工具的事。執行中的角色會即時套用，不用重開。

### 之後要修改或刪除

- 改設定後按「儲存設定」就會重新連線。改了網址或 Client ID 要重新登入，舊的 token 不會送到新網址。
- 「複製」會複製設定但不複製登入，可以用來接第二個帳號。
- 「刪除」會從清單移除、從角色取消勾選，並清掉這台電腦上的登入；服務那邊的授權要到它的網站撤銷。

## 連不上或角色不用工具時

角色執行中，「執行」頁的角色清單下面會列出目前無法使用的 MCP 和原因（無法連線、斷線、沒有回應、需要登入），「MCP」頁的清單也會標上「目前無法使用」；恢復後自動消失。有人叫角色時，回覆最後也會用小字附上「⚠ 目前無法使用的 MCP：GitHub（斷線了）」；只列那個人有權限用的，不會寫出網址或錯誤內容，也不會記進對話記錄。

角色回話時會順便檢查伺服器還在不在。平常本機的伺服器每 30 秒檢查一次，網路上的每 5 分鐘一次，工具用到一半斷線則馬上知道。

| 狀況 | 怎麼辦 |
| --- | --- |
| 本機程式連不上 | 看 `mcp_logs\` 裡的錯誤訊息；確認啟動指令在命令提示字元能執行，不行就填程式的完整路徑 |
| 顯示「還沒登入」或「登入已失效」 | 到「MCP」頁按「登入」或「重新登入」 |
| 「只讀」時沒有任何工具 | 伺服器沒有標明哪些工具只讀。要用就改「讀寫」，並用「只開放這些工具」只填查詢類的 |
| 測試成功，但角色不用 | 檢查「角色」頁有沒有勾、模型有沒有勾「支援工具呼叫」、說話的人是不是被「誰可以用」擋住；角色自己插話時不會用 MCP 工具 |
| 剛連線失敗過 | 背景每 1 到 5 分鐘會再試一次，連上就能用；急的話停止再啟動角色 |

只加你信任的伺服器：本機程式會在你的電腦上執行；網址的伺服器會收到角色送去的內容，回傳的文字也可能影響角色的行為。

## 資料存在哪裡

MCP 的設定和登入都不在資料庫裡，換資料庫不用重新登入。

| 內容 | 存在哪裡 |
| --- | --- |
| MCP 設定（網址、Client ID 和 secret、API key、白名單和黑名單） | `config.yaml` |
| 登入 token | `mcp_tokens.json` |
| 本機 MCP 程式的錯誤訊息 | `mcp_logs\` |

- `config.yaml` 和 `mcp_tokens.json` 是明碼，不要分享；這些檔案都不會進 git。
- 工具查到的原始資料不會存進資料庫，但角色說出來的話會進對話記錄，也可能被整理進記憶。
- `fishtank.log` 會記下角色用了哪個工具，和查詢內容的前 200 字。

---

[← 回到 README](../README.md)
