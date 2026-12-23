# 架設 SearXNG（Docker Compose）

[← 回到 README](../README.md)

角色的 `web_search` 會先用自架的 [SearXNG](https://docs.searxng.org/)。這份用 Docker Compose 把 SearXNG 架在家裡或內網的一台機器上，讓 bot 用 JSON 格式查詢。用飛牛OS（fnOS）的話，看 [SEARXNG_FNOS.md](SEARXNG_FNOS.md)，用的是同一份 compose。

這份 compose 會在第一次啟動時自動寫好 SearXNG 的設定檔（已經打開 bot 需要的 JSON 格式），所以只要貼上、改兩個值、啟動就好，不用再進去改檔案。

## 需要的東西

- 一台裝好 Docker 和 Docker Compose 的機器（Linux、或 Windows / macOS 的 Docker Desktop 都行）。
- 跑 bot 的電腦連得到這台機器的埠號（下面用 `8888`）。

## 1. 建立資料夾

在要放 SearXNG 的機器上：

```bash
mkdir -p ./searxng/
cd ./searxng/
```

做完後的樣子（`core-config/settings.yml` 第一次啟動時才會自動出現）：

```
searxng/
├── docker-compose.yml
└── core-config/
    └── settings.yml
```

## 2. 準備一組隨機密鑰

SearXNG 需要一組 `secret_key`。Linux / macOS：

```bash
openssl rand -hex 32
```

Windows 的 PowerShell：

```powershell
$b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b); -join ($b | ForEach-Object { '{0:x2}' -f $_ })
```

會印出一串 64 個字的隨機英數字，複製起來。

## 3. 建立 `docker-compose.yml`

在 `searxng/` 裡建立 `docker-compose.yml`。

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
> 2. `SEARXNG_BASE_URL=http://192.168.1.1:8888/`：`192.168.1.1` 只是範例，**記得改成你架 SearXNG 那台機器的 IP**。左邊的埠號 `8888` 有改的話，這裡也要一起改。

這份 compose 有三個容器：

| 容器 | 做什麼 |
|---|---|
| `searxng-init` | 第一次啟動時寫好 `core-config/settings.yml`（打開 `json` 格式、填入密鑰），寫完就結束 |
| `searxng-core` | SearXNG 本體，等 `searxng-init` 寫完才啟動 |
| `searxng-valkey` | SearXNG 用的資料庫 |

`ports` 的 `8888:8080`：左邊 `8888` 是主機上的埠號，被別的服務佔用就改掉；右邊 `8080` 是 SearXNG 在容器裡用的埠號，不要改。

和 SearXNG 官方的 compose 檔（[container/docker-compose.yml](https://github.com/searxng/searxng/blob/master/container/docker-compose.yml)）比，這份多了 `searxng-init`，並且不用 `.env` 檔，埠號和網址直接寫在 compose 裡。

## 4. 啟動

```bash
docker compose up -d
```

看記錄確認有起來：

```bash
docker compose logs -f core
```

> [!NOTE]
> **跑起來以後，Docker Desktop 會顯示「部分運行」（Partially running），這是正常的。**
> `searxng-init` 寫完設定檔就結束了，本來就不會一直開著，所以三個容器只有兩個在跑。用這個指令確認：
>
> ```bash
> docker compose ps -a
> ```
>
> `searxng-core` 和 `searxng-valkey` 是 `running`（`Up`），`searxng-init` 是 `exited (0)`，就是對的。
> 要是 `searxng-core` 沒在跑，才是真的有問題，用 `docker compose logs core` 看原因。

## 5. 測試

從跑 bot 的電腦測。

> [!IMPORTANT]
> 下面的 `192.168.1.1` 只是範例，**記得改成你架 SearXNG 那台機器的 IP**；埠號不是 `8888` 的話也要一起改。

```powershell
curl.exe "http://192.168.1.1:8888/search?q=test&format=json"
```

回一大串 JSON（開頭是 `{"query": "test", ...`）就成功了。

## 6. 接到 bot

GUI「網路」頁 →「① SearXNG 網址」填 `http://192.168.1.1:8888`，儲存。**記得把 `192.168.1.1` 改成你架 SearXNG 那台機器的 IP。**

SearXNG 通常架在內網，而 bot 預設不讀內網網址。這裡設定的 SearXNG 是例外：只放行那台主機的那個埠號，所以不用打開「允許讀取本機 / 內網網址」。

## 之後要改設定

`searxng-init` 只在 `core-config/settings.yml` **還不存在**時才會寫入。所以如果之後改了 compose 裡 `settings.yml` 那段（例如換密鑰），要先刪掉舊檔再重新啟動：

```bash
rm ./core-config/settings.yml
docker compose up -d --force-recreate
```

## 更新

```bash
docker compose pull
docker compose up -d
```

`core-config/settings.yml` 已經存在，更新時不會被覆蓋。

## 注意

- 這樣架只適合家裡或內網自己用。要開到網際網路上，官方建議放在反向代理後面，並打開限流器（`limiter: true`）。
- Docker Hub 對沒登入的下載有次數限制，常被擋的話可以改用 GitHub 的映像檔：把 `docker.io/searxng/searxng` 換成 `ghcr.io/searxng/searxng`。

## 參考來源

- SearXNG 官方 Docker 安裝文件：<https://docs.searxng.org/admin/installation-docker.html>
- SearXNG 官方設定說明：<https://docs.searxng.org/admin/settings/>

---

[← 回到 README](../README.md)
