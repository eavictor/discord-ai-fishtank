# Discord 端設定

[← 回到 README](../README.md)

每個角色都要做一次：

1. 到 [Discord Developer Portal](https://discord.com/developers/applications) 建立 Application（名字、頭像就是角色在 Discord 上的樣子）→ **Bot** → 取得 token，貼到 GUI「角色」頁該角色的 token 欄。
2. 同一頁的 **Privileged Gateway Intents** 開啟 **Message Content Intent**（見下方 Intent 表）。
3. OAuth2 → URL Generator 勾 `bot`，再勾下方權限表裡「必要」的權限，用產生的連結邀請 bot。
4. （選用）設成私人 bot，只有你能把它加進伺服器：
   1. 先到 **安裝** 頁 → **安裝連結**，從「Discord 提供的連結」改成 **無**，儲存。
   2. 再回 **機器人** 頁，取消勾選 **公開機器人**，儲存。

   順序不能反。安裝連結還是「Discord 提供的連結」時就取消「公開機器人」，存檔會被擋，出現「私人應用程式不得使用預設授權連結」的錯誤。改成私人後，第 3 步產生的邀請連結照樣能用，只是只有你能用。

## Privileged Gateway Intents

中文版 Developer Portal 上這三個 Intent 的名稱沒有翻譯，照網頁寫英文。
The Chinese Developer Portal leaves these intent names in English, so they're listed as shown there.

| Intent | 必要？ Required? | 用途 | Purpose |
|---|---|---|---|
| Presence Intent | ❌ 不需要 | — | — |
| Server Members Intent | ❌ 不需要 | — | — |
| Message Content Intent | ✅ 必要 | 讀訊息文字、附件和嵌入內容；沒開只會收到空訊息 | Read message text, attachments and embeds; without it messages arrive empty |

## Bot 權限 Bot permissions

中文名稱照 Developer Portal「機器人」頁的「機器人權限」勾選表。
Chinese names match the "Bot Permissions" checklist on the Developer Portal's Bot page.

| 分類 Category | 權限 | Permission | 必要？ Required? | 用途 | Purpose |
|---|---|---|---|---|---|
| 一般權限 General | 檢視頻道 | View Channels | ✅ 必要 | 看到頻道、收到裡面的訊息 | See the channel and receive its messages |
| 一般權限 General | 管理者 | Administrator | ❌ 不要勾 | — | Don't grant it |
| 文字權限 Text | 傳送訊息 | Send Messages | ✅ 必要 | 在頻道裡回話、顯示「正在輸入…」 | Reply in channels and show the typing indicator |
| 文字權限 Text | 在討論串中傳送訊息 | Send Messages in Threads | 🔵 選用 | 在討論串裡回話；不勾的話角色在討論串裡沒辦法回話 | Reply inside threads; without it characters can't reply in threads |
| 文字權限 Text | 讀取訊息歷史記錄 | Read Message History | ✅ 必要 | 讀最近的對話當上下文、讀被回覆的那則訊息、用「回覆」功能回話 | Read recent messages as context, fetch the message being replied to, and reply to messages |
| 文字權限 Text | 嵌入連結 | Embed Links | 🔵 選用 | 角色貼出的網址會顯示預覽 | Show previews for links the character posts |
| 文字權限 Text | 附加檔案 | Attach Files | ❌ 不需要 | 角色只傳文字 | Characters only send text |
| 文字權限 Text | 新增反應 | Add Reactions | 🔵 選用 | 角色對訊息按表情反應 | Let characters react to messages with emoji |
| 文字權限 Text | 使用外部表情符號 | Use External Emojis | ❌ 不需要 | 角色只用同一個伺服器的表情，這不用額外權限 | Characters only use the current server's emoji, which needs no extra permission |
| 文字權限 Text | 提及所有人 | Mention Everyone | ❌ 不需要 | 程式關掉了所有大範圍標記，最多只 ping 被回覆的人 | Mass mentions are disabled in code; at most the person being replied to is pinged |
| 語音權限 Voice | （全部） | (all) | ❌ 不需要 | 角色不進語音頻道 | Characters don't join voice channels |

其他沒列出的權限都不用勾。只勾 3 個必要權限時，「權限整數」是 `68608`；每勾一個選用權限就加上它的數值：「在討論串中傳送訊息」`274877906944`、「嵌入連結」`16384`、「新增反應」`64`。全部勾起來是 `274877992000`。
Leave every other box unchecked. With just the 3 required permissions the permissions integer is `68608`; add each optional permission's value: Send Messages in Threads `274877906944`, Embed Links `16384`, Add Reactions `64`. With everything checked it is `274877992000`.

沒有「檢視頻道」或「傳送訊息」權限的頻道，角色會自動略過，不會報錯。
Channels where the bot lacks View Channels or Send Messages are skipped silently.

---

[← 回到 README](../README.md)
