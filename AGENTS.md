# cat-lendar

LINE chatbot：用自然語言管理一份**共享**的 Google 日曆。所有 LINE 用戶共用 app owner 的同一個日曆（Service Account 存取），沒有個別授權流程。NLP 走 Gemini（`app/services/nlp.py`，`google-genai` SDK）。

## 指令

```bash
uv run python -m pytest tests/ -q        # 測試；asyncio_mode=auto
uvx ruff check .                          # lint；規則集釘在 pyproject.toml，CI 測試前也會跑
./scripts/dev.sh                          # 本地開發（uvicorn + ngrok）
GOOGLE_CALENDAR_ID=<共享日曆 ID> ./scripts/deploy.sh   # 部署；此變數必填，未設會直接中止
```

- 換 Gemini 模型或改 prompt 前後，用 `scripts/bench_gemini.py --models <現行> <候選>` 比準確度與延遲（真實 Gemini、只呼叫 NLP、不碰日曆）。
- Cloud Run 服務名仍是 `line-calendar-bot`（`asia-east1`），專案改名前留下的，URL 不變，不要改。
- Docker image 用 Python 3.12；本地 venv 是 3.14（`line-bot-sdk` 的 Pydantic V1 警告只在本地出現）。

## 架構

```
app/
├── main.py                  # FastAPI 入口
├── config.py                # 所有環境變數（pydantic-settings），必填值缺了啟動即失敗
├── routes/
│   ├── webhook.py           # POST /webhook — LINE 訊息
│   └── notify.py            # Cloud Scheduler 內部端點（NOTIFY_SECRET 驗證）：
│                            #   POST /internal/notify 每分鐘推播提醒、POST /internal/sync 每 5 分鐘同步日曆
├── handlers/message.py      # ★ 核心：訊息 → NLP → 日曆操作 → 跨用戶通知
├── services/
│   ├── nlp.py               # ★ parse_intent / parse_update_details（schema 由 response_schema 約束）
│   ├── calendar.py          # Google Calendar CRUD
│   ├── calendar_notify.py   # 異動後推播給其他用戶
│   ├── calendar_sync.py     # 日曆 → Firestore 同步（狀態存 system/calendar_sync）
│   ├── notification.py      # 到期提醒發送
│   ├── auth.py              # Service Account 憑證
│   └── line_messaging.py    # reply / push / display name
├── models/                  # CalendarIntent、UserState 等
├── store/firestore.py       # Firestore CRUD
└── utils/                   # 時區（Asia/Taipei）、i18n 繁中訊息模板
```

### Firestore

```
users/{line_user_id}                 first_seen, last_seen — 只有傳過訊息的人才會收到跨用戶通知
user_prefs/{line_user_id}            default_reminder_minutes, notify_on_change（未設定視為開啟）
user_states/{line_user_id}           多筆選擇的暫存，TTL 5 分鐘（expires_at）
conversation_history/{line_user_id}  對話記憶，TTL 30 分鐘
reminders/{reminder_id}              line_user_id, event_id, reminder_at, sent …
system/calendar_sync                 同步狀態
```

- TTL 要在 GCP 端設 TTL policy，程式不會自己清。
- `UserState.action` 只有 `select_event_for_update`、`select_event_for_delete`、`select_event_for_reminder`；選完後的動作由後綴決定（`removeprefix`），不要互相借用。
- GCP 上還有 `oauth_states` collection 與其 TTL policy：OAuth 時代的殘留，程式已不用，看到不是 bug。

## 行為契約（改動時要保持）

- **一次新增多筆**：`CalendarIntentPayload.events` 有值時優先於 `event_details`。單筆失敗只標 ❌（`i18n.EVENT_CREATE_FAILED`），不中斷其餘；只有一筆時才照舊 raise。前幾筆已寫進日曆，整批回錯會讓使用者重送而重複建立。
- **逾時要短於 Cloud Run 的 30 秒上限**：Calendar API 單次 8 秒（`calendar.HTTP_TIMEOUT_SEC`，自帶 httplib2.Http，不加 num_retries 免得重複建立）、Gemini 單次 20 秒（`nlp.GEMINI_TIMEOUT_MS`），webhook 整體 25 秒（`webhook.HANDLE_DEADLINE_SEC`，逾時回 `TIMEOUT_ERROR` 請使用者先查再重試）、/internal/sync 整體 25 秒。新增外部呼叫要沿用；改 `deploy.sh --timeout` 時 `tests/test_timeouts.py` 會檢查。
- **Gemini 輸出的時間一律當本地時刻**：`nlp._localize_times()` 把非本地時區保留牆上時刻改標本地（Gemini 偶爾把 10:00 標成 +00:00）。只套在 Gemini 回傳的物件上；新增解析路徑要記得呼叫，程式內部建立的 model 不要套。刻意取捨：使用者明講外地時區（「紐約時間 9 點」）也會被當成台北 9 點——這是台灣的共用日曆，不支援跨時區。校正次數看 log 的「Gemini 回傳非本地時區」（每日早報有統計）。
- **Calendar 回來的時間字串一律用 `parse_event_time()` 解析**：全天事件是純日期、沒有時區，直接 `astimezone()` 會當成系統時間（Cloud Run 是 UTC），差 8 小時。
- **全天事件的結束日**：程式內部（`EventDetails.end_time`、給 Gemini 的原行程）一律是最後一天（含當天）；Google 的 `end.date` 不含當天，只在讀寫 API 的邊界加減一天。
- **跨用戶通知在 reply 之後發**，避免拖到 reply token 過期；要 await 完成，不可丟到背景（Cloud Run 回應後會節流 CPU）。
- **💡 推定說明**：Gemini 曾在這個自由文字欄位失控重複洗版。prompt 限 40 字之外，`CalendarIntent` 的 validator 以 `NOTE_MAX_LEN`（80）截斷，推定說明與低信心澄清兩條路徑都受保護——不要拿掉程式端截斷。截斷擋不住產生過程中的逾時；根因是 `event_details` 選填時模型會整欄漏掉，把內容改寫進說明欄，所以 `CalendarIntentPayload.event_details` 必須維持必填（可為 null），不要加預設值。
- **一次修改／取消多筆**：`CalendarIntentPayload.targets` 有值時優先於頂層搜尋欄位；單筆訊息也包成一個 target 走 `_handle_targets`。明確的直接並行執行（上限 4），模糊的列選單（可回「1 3」「全部」）。同一 target 套到多筆（match_all／複選）時二次解析失敗就標 ❌、不 fallback。二次解析不計使用者頻率限制。
- **關鍵字搜尋在本地比對**：`query_events` 有 keyword 時不用 API `q`（中文子字串會漏），抓一頁 250 筆後子字串篩、多詞全中、忽略 `[LINE: ...]`；只給關鍵字時範圍是今天起 90 天。
- `parse_update_details` 失敗時 fallback 到 `intent.event_details`；選擇暫存的 candidates 要帶 end/location/description，二次解析才算得出持續時間。
- 新增的日曆事件 description 會附加操作者 `[LINE: {user_id}]`。

## 環境變數與 Secret

本地從 `.env` 讀；production 由 `deploy.sh` 從 Secret Manager 掛載（LINE 兩個 secret 在 Secret Manager 名為 `CATLENDAR_LINE_*`）。

`LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN`、`GEMINI_API_KEY`、`GOOGLE_SERVICE_ACCOUNT_JSON`、`NOTIFY_SECRET`、`GOOGLE_CALENDAR_ID`、`GCP_PROJECT_ID`

- Gemini 配額綁 GCP 專案而非 key，且與 diffords-cocktails 共用。
- 新環境要先 `gcloud services enable generativelanguage.googleapis.com`。
- Service Account 金鑰失效：重跑 `scripts/setup_service_account.sh`。

## 測試

- 測試不得連外（Firestore / Gemini / LINE / Calendar），一律 mock；外部依賴用 `unittest.mock.AsyncMock`，環境變數用 `os.environ.setdefault` 注入。
- Production 驗證用簽章模擬 webhook，不要透過使用者的 LINE app：`uv run python scripts/sim_webhook.py "說明"`（結束前自動刪掉測試寫入的 Firestore doc；只送唯讀指令）。
