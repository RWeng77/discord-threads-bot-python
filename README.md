# Discord Threads Preview Bot (Python)

沒錯白癡 discord 沒辦法預覽 threads :(

自動偵測 Discord 訊息中的 Threads 連結，使用 headless browser 爬取貼文內容（文字、圖片、影片），並透過 Webhook 以原發文者的名義發出預覽訊息，同時刪除原始訊息

這是 [JS 版機機人](https://github.com/RWeng77/discord-threads-bot) 的 Python 版，使用 `uv` 

## 功能

- 偵測 `threads.net` / `threads.com` 貼文連結
- 自動抓取貼文作者、文字、圖片
- 自動攔截並下載影片（直接顯示為 Discord 原生播放器）
- 透過 Webhook 偽裝成原發文者（頭像 + 名稱）
- 刪除原始帶有追蹤碼的連結訊息（如果不想被知道你用什麼帳號 copy link 的話）

## 需求

- Python >= 3.11
- [uv](https://docs.astral.sh/uv/)
- Discord Bot Token

## 設定

### 1. 建立 Discord 機器人

1. 前往 [Discord Developer Portal](https://discord.com/developers/applications)
2. 建立新 Application，進入 Bot 頁面
3. 開啟以下 Privileged Gateway Intents：
   - **Message Content Intent**
4. 複製 Bot Token 備用

### 2. 邀請機器人進伺服器

邀請時需要以下權限：
- Read Messages / View Channels
- Send Messages
- Manage Messages（用於替代原始連結的預覽）
- Manage Webhooks（用於以使用者名義發送訊息）
- Attach Files（用於上傳影片）

### 3. 安裝

```bash
git clone https://github.com/RWeng77/discord-threads-bot-python
cd discord-threads-bot-python
uv venv && source .venv/bin/activate
uv pip install -e .
playwright install chromium
sudo playwright install-deps chromium
cp .env.example .env
```

編輯 `.env`，填入你的 Bot Token：

```
DISCORD_TOKEN=your_discord_bot_token_here
```

### 4. 啟動

```bash
uv run bot.py
```

## 使用方式

在機器人所在的頻道直接貼上任何 Threads 連結，機器人會自動處理。

支援的連結格式：
- `https://www.threads.net/@username/post/xxxxx`
- `https://threads.com/@username/post/xxxxx`（含追蹤碼參數也可以）

## 技術說明

- 使用 **Playwright** 控制 headless Chromium，繞過 Meta 的反爬蟲機制
- 採用 `domcontentloaded` + `networkidle` race 策略，兼顧速度與資料完整性
- 攔截網路請求，直接取得影片的 `.mp4` CDN 網址
- 影片超過 8MB 時自動退回顯示連結，避免超出 Discord 上傳限制
- 使用 `httpx` 進行非同步 HTTP 請求，`discord.py` 處理 Discord 事件

歡迎各位技術佬 pr
