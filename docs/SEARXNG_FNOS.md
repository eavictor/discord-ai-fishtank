# 在飛牛OS（fnOS）上架設 SearXNG

[← 回到 README](../README.md)

用飛牛OS 內建 Docker 應用的 Compose 功能架 SearXNG，給 bot 的 `web_search` 用。不是飛牛OS 的話，看 [SEARXNG.md](SEARXNG.md)。

這份 compose 會在第一次啟動時自動寫好 SearXNG 的設定檔（已經打開 bot 需要的 JSON 格式），全程只要在飛牛的介面裡貼上、改兩個值、啟動就好，不用再進去改檔案。

## 1. 建立專案資料夾

打開「文件管理」，在你放 Docker 專案的地方建立一個資料夾，例如 `searxng`。設定檔之後會自動放在它底下的 `core-config/` 裡，不用先建。

## 2. 準備一組隨機密鑰

SearXNG 需要一組 `secret_key`。在 Windows 的 PowerShell 執行下面這行，會印出一串 64 個字的隨機英數字，複製起來：

```powershell
$b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b); -join ($b | ForEach-Object { '{0:x2}' -f $_ })
```

在 Linux 或 macOS 上可以改用 `openssl rand -hex 32`。

## 3. 新增 Compose 專案

1. 打開「Docker」應用，切到左邊的「Compose」。
2. 點右上角「新增项目」。
3. 填寫「项目名称」`searxng`，路徑選剛才建的資料夾。
4. 選擇自己建立 docker-compose.yml，把下面的完整 compose file 整段貼進編輯框。
5. **貼上後改兩個地方**（見下面的說明），再按「确定」並啟動。

**以下是完整的 compose file，整段複製貼上即可，不用再加其他內容：**

```yaml
name: searxng

services:
  # 第一次啟動時自動寫入 settings.yml（檔案已存在就不覆蓋）
  init:
    image: docker.io/library/busybox:latest
    container_name: searxng-init
    restart: "no"
    volumes:
      - ./core-config/:/cfg/
    command:
      - sh
      - -c
      - |
        if [ ! -f /cfg/settings.yml ]; then
        cat > /cfg/settings.yml <<'EOF'
        use_default_settings: true
        general:
          instance_name: "SearXNG"
        server:
          secret_key: "CHANGE_ME_TO_A_RANDOM_STRING"
          limiter: false
          image_proxy: true
        search:
          formats:
            - html
            - json
        valkey:
          url: valkey://searxng-valkey:6379/0
        EOF
        fi

  core:
    container_name: searxng-core
    image: docker.io/searxng/searxng:latest
    restart: always
    depends_on:
      init:
        condition: service_completed_successfully
      valkey:
        condition: service_started
    ports:
      - "8888:8080"
    environment:
      - SEARXNG_BASE_URL=http://192.168.1.1:8888/
    volumes:
      - ./core-config/:/etc/searxng/
      - core-data:/var/cache/searxng/

  valkey:
    container_name: searxng-valkey
    image: docker.io/valkey/valkey:9-alpine
    command: valkey-server --save 300 1 --save 60 1000 --loglevel warning
    restart: always
    volumes:
      - valkey-data:/data/

volumes:
  core-data:
  valkey-data:
```

> [!IMPORTANT]
> 貼上後一定要改這兩個地方：
>
> 1. `secret_key: "CHANGE_ME_TO_A_RANDOM_STRING"`：把引號裡的字換成第 2 步產生的那串。
> 2. `SEARXNG_BASE_URL=http://192.168.1.1:8888/`：`192.168.1.1` 只是範例，**記得改成你飛牛 NAS 的 IP**。左邊的埠號 `8888` 有改的話，這裡也要一起改。

這份 compose 有三個容器：

| 容器 | 做什麼 |
|---|---|
| `searxng-init` | 第一次啟動時寫好 `core-config/settings.yml`（打開 `json` 格式、填入密鑰），寫完就結束 |
| `searxng-core` | SearXNG 本體，等 `searxng-init` 寫完才啟動 |
| `searxng-valkey` | SearXNG 用的資料庫 |

`ports` 的 `8888:8080`：左邊 `8888` 是 NAS 上的埠號，被別的服務佔用就改掉；右邊 `8080` 是 SearXNG 在容器裡用的埠號，不要改。

## 4. 「部分運行」是正常的

> [!NOTE]
> **專案跑起來以後，飛牛的 Docker 會顯示「部分運行」，這是正常的。**
> `searxng-init` 寫完設定檔就結束了，本來就不會一直開著，所以三個容器只有兩個在跑。
>
> 在專案詳情的「容器」分頁可以確認：`searxng-core` 和 `searxng-valkey` 在運行，`searxng-init` 是停止的，就是對的。
> 要是 `searxng-core` 沒在跑，才是真的有問題。

## 5. 測試

從跑 bot 的電腦測。

> [!IMPORTANT]
> 下面的 `192.168.1.1` 只是範例，**記得改成你飛牛 NAS 的 IP**；埠號不是 `8888` 的話也要一起改。

```powershell
curl.exe "http://192.168.1.1:8888/search?q=test&format=json"
```

回一大串 JSON（開頭是 `{"query": "test", ...`）就成功了。

## 6. 接到 bot

到 GUI「網路」頁的「① SearXNG 網址」，填 `http://192.168.1.1:8888`，然後儲存。**記得把 `192.168.1.1` 改成你飛牛 NAS 的 IP。**

SearXNG 架在 NAS 上算內網位址，bot 預設不讀內網網址。但這裡設定的 SearXNG 是例外，而且只放行這台 NAS 的這個埠號，所以不用打開「允許讀取本機 / 內網網址」。

## 之後要改設定

`searxng-init` 只在 `core-config/settings.yml` **還不存在**時才會寫入。所以如果之後改了 compose 裡 `settings.yml` 那段（例如換密鑰），要先用「文件管理」把 `core-config/settings.yml` 刪掉，再重新啟動專案，新的設定才會寫進去。

## 注意

- 這樣架只適合家裡或內網自己用。不要用飛牛的遠端存取或路由器轉發把它開到網際網路上；要公開的話，官方建議放在反向代理後面，並打開限流器（`limiter: true`）。
- 飛牛的介面文字照簡體版寫，不同版本可能略有不同。

## 參考來源

- SearXNG 官方 Docker 安裝文件：<https://docs.searxng.org/admin/installation-docker.html>
- SearXNG 官方設定說明：<https://docs.searxng.org/admin/settings/>

---

[← 回到 README](../README.md)
