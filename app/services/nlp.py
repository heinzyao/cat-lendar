"""Gemini 意圖解析：自然語言 → CalendarIntent。

- 輸出結構由 response_schema 在協議層約束，prompt 只描述「怎麼判斷」
- 每分鐘變動的當前時間放 prompt 尾端，前面的規則才能當穩定的快取前綴
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from datetime import datetime, timedelta

from google import genai
from google.genai import types
from pydantic import BaseModel

from app.config import settings
from app.models.intent import CalendarIntent, CalendarIntentPayload, EventDetails
from app.models.user import ConversationMessage
from app.utils.datetime_utils import event_time, local_tz, now_local, parse_event_time, weekday_name

logger = logging.getLogger(__name__)

_client: genai.Client | None = None

# google-genai 預設不設逾時；卡住時會撐到 Cloud Run 30 秒上限被切斷，
# 連 PARSE_ERROR 都回不了。20 秒仍留餘裕給偶爾很慢但會成功的呼叫。
GEMINI_TIMEOUT_MS = 20_000

# 停用安全過濾：日曆指令不含有害內容，過濾會造成誤封
_SAFETY_SETTINGS = [
    types.SafetySetting(category=c, threshold=types.HarmBlockThreshold.BLOCK_NONE)
    for c in (
        types.HarmCategory.HARM_CATEGORY_HARASSMENT,
        types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
        types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
        types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
    )
]


def _get_client() -> genai.Client:
    """取得全局唯一的 genai Client（第一次呼叫時建立）。"""
    global _client
    if _client is None:
        _client = genai.Client(
            api_key=settings.gemini_api_key,
            http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS),
        )
    return _client


def _config(system_prompt: str, schema: type) -> types.GenerateContentConfig:
    """組出逐次呼叫用的 config。

    response_schema 讓 API 在協議層保證回傳結構，response.parsed 直接是型別化
    物件，不需要再 json.loads() + model_validate()。
    我們沒有給 tools，AFC 只會產生警告噪音，明確關掉。
    """
    return types.GenerateContentConfig(
        system_instruction=system_prompt,
        safety_settings=_SAFETY_SETTINGS,
        response_mime_type="application/json",
        response_schema=schema,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )


def _localize_times(obj: object) -> None:
    """Gemini 輸出的時間一律視為本地時刻：非本地時區保留牆上時刻改標本地，naive 補本地。

    實測 gemini-3.5-flash-lite 12 次出現 1 次把「10:00」標成 +00:00（47 次抽樣從未「正確換算成
    UTC」），照單全收會差 8 小時。只套在 Gemini 回傳的物件上——程式內部建立的 model（例如由
    Calendar API 資料建立）不經過這裡，不會被改寫。原地修改，遞迴處理巢狀 model 與 list。
    """
    if isinstance(obj, list):
        for item in obj:
            _localize_times(item)
        return
    if not isinstance(obj, BaseModel):
        return
    tz = local_tz()
    for name in type(obj).model_fields:
        value = getattr(obj, name)
        if isinstance(value, datetime):
            local = value.replace(tzinfo=tz)
            if value.tzinfo is None or value.utcoffset() != local.utcoffset():
                if value.tzinfo is not None:
                    logger.warning("Gemini 回傳非本地時區 %s，保留牆上時刻改標 %s", value.isoformat(), tz)
                setattr(obj, name, local)
        else:
            _localize_times(value)


# --- Per-user Rate Limiter ---
# 設計理由：防止惡意或異常的連續訊息消耗大量 Gemini API 費用。
# 使用 sliding window 演算法，每位使用者每分鐘最多 10 次呼叫。
# Cloud Run 為 stateless 但單一 instance 可處理多個 concurrent request，
# 此 in-memory limiter 足以防止單一 instance 上的濫用。

_RATE_LIMIT_MAX_CALLS = 10  # 每個 window 最大呼叫次數
_RATE_LIMIT_WINDOW_SECONDS = 60  # 滑動視窗長度

_user_call_timestamps: dict[str, list[float]] = defaultdict(list)


class RateLimitExceeded(Exception):
    """使用者超過 API 呼叫頻率限制。"""
    pass


def _check_rate_limit(user_id: str) -> None:
    """檢查使用者是否超過頻率限制，超過則拋出 RateLimitExceeded。"""
    now = time.monotonic()
    window_start = now - _RATE_LIMIT_WINDOW_SECONDS

    # 清除過期的 timestamp
    timestamps = _user_call_timestamps[user_id]
    _user_call_timestamps[user_id] = [t for t in timestamps if t > window_start]
    timestamps = _user_call_timestamps[user_id]

    if len(timestamps) >= _RATE_LIMIT_MAX_CALLS:
        logger.warning(
            "Rate limit exceeded for user %s: %d calls in %ds",
            user_id[-4:], len(timestamps), _RATE_LIMIT_WINDOW_SECONDS,
        )
        raise RateLimitExceeded(
            f"已超過使用頻率限制（每分鐘最多 {_RATE_LIMIT_MAX_CALLS} 次），請稍後再試。"
        )

    timestamps.append(now)


def _build_system_prompt(has_history: bool = False) -> str:
    """建構系統 Prompt。

    設計理由：
    - 注入當前時間：Gemini 無法自行取得當前時間，必須由我們傳入才能正確處理「明天」等相對時間
    - 時間放在最後：快取是前綴比對，把每分鐘都變的時間戳放在 schema 與規則之前，
      會讓整段前綴每分鐘失效
    - has_history：有對話記憶時追加 history_note，提醒 Gemini 善用上下文
      （無記憶時省略，避免讓 Gemini 誤以為有記憶卻找不到）
    - 動態建構而非靜態常數：因需嵌入每次呼叫時的即時時間，無法預先建構
    """
    now = now_local()
    history_note = ""
    if has_history:
        # 當有對話記憶時，提醒 Gemini 利用先前對話理解代名詞與省略
        history_note = "\n\n注意：對話歷史已提供在先前的 messages 中。請參考對話上下文來理解代名詞（如「它」「那個」）、省略（如「改到明天」指的是前面提到的行程）、以及後續補充資訊（如追加地點、修改時間）。"
    return f"""你是一個 Google 日曆助手，負責解析使用者的自然語言指令並轉換為結構化操作。

規則：
1. create: event_details 必填 summary 和 start_time。若未指定 end_time，預設 1 小時後。若有提及提前提醒，設定 reminder_minutes。
   全天行程（含連續多天）設 all_day=true，end_time 填最後一天（含當天）的日期；單日則與 start_time 同一天。
   若一則訊息要新增多個行程，每個行程各放一筆到 events（各自填 summary、start_time），event_details 留 null。
2. query: time_range 必填。「今天」=今天 00:00~23:59，「這週」=本週一~週日，「明天」=明天整天。
3. update: search_keyword 或 time_range 用來找到要修改的行程，event_details 放新的值。
4. delete: search_keyword 或 time_range 用來找到要刪除的行程。
   update/delete 涉及多個不同行程（如「取消明天的牙醫和週五的聚餐」）時，每個行程各放一筆到 targets，
   各自填 search_keyword／time_range，update 另填 event_details 與 instruction（原話中針對該行程的片段）；頂層搜尋欄位留 null。
   使用者說「全部／都／所有」（如「明天的會議都延後一小時」）時，該筆 target 設 match_all=true。
   search_keyword 只放行程名稱、地點裡會出現的詞（如「牙醫」），不要放日期、時間、「行程」「活動」這類泛稱；
   多個詞用空白分隔，必須全部出現才算符合。
5. set_reminder: 對已有行程設定提醒。用 search_keyword 或 time_range 找到行程，event_details.reminder_minutes 放提前分鐘數。
6. 盡量推定不明確的資訊，避免頻繁詢問使用者：
   - 未指定日期 → 根據時段推定今天或明天（若已過該時段則為明天）
   - 只提時段 → 上午 09:00、下午 14:00、晚上 19:00
   - update/delete/query 只有關鍵字、沒提時間 → time_range 留 null（系統會搜今天起 90 天）
   - 對話上下文可推斷時直接引用
   推定後在 clarification_needed 用一句話（40 字內）說明推定內容，例如「未指定日期，今日 16:00 已過，推定為明天 10/9 16:00-17:00」；不要重複、不加語助詞或驚嘆號。confidence 設 0.7 以上。
   僅在完全無法判斷意圖時才設 confidence < 0.5。
7. reminder_minutes 範例：「提前 15 分鐘提醒」→ 15，「提前 1 小時提醒」→ 60，「半小時前提醒」→ 30。{history_note}

目前時間：{now:%Y-%m-%d %H:%M} 星期{weekday_name(now)}
時區：{settings.timezone}（所有時間都用這個時區輸出 ISO 8601、帶 {now.isoformat()[-6:]} 位移，不要換算成 UTC）"""


async def parse_intent(
    user_message: str,
    conversation_history: list[ConversationMessage] | None = None,
    user_id: str = "",
) -> CalendarIntent:
    """呼叫 Gemini API 解析使用者訊息，回傳結構化的 CalendarIntent。

    Multi-turn 設計：
    - conversation_history 以 Gemini chat history 形式傳入，讓模型知道前幾輪對話內容
    - Gemini 角色名稱：user / model（Anthropic 為 user / assistant）
    - 有歷史走 chats.create()，沒有就直接 models.generate_content()

    錯誤處理策略：
    - response.parsed 為 None（被安全過濾擋下、或回傳不符 schema）時，
      回傳 action=unknown + confidence=0，觸發上層的澄清詢問流程
    - 不直接 raise 例外，確保每個使用者訊息都有合理的回應
    """
    if user_id:
        _check_rate_limit(user_id)

    system_prompt = _build_system_prompt(has_history=bool(conversation_history))
    config = _config(system_prompt, CalendarIntentPayload)
    client = _get_client()

    # 組裝 multi-turn history：Gemini 角色為 "user" / "model"
    history = [
        types.Content(
            role="model" if msg.role == "assistant" else "user",
            parts=[types.Part(text=msg.content)],
        )
        for msg in (conversation_history or [])
    ]

    if history:
        chat = client.aio.chats.create(
            model=settings.gemini_model, config=config, history=history
        )
        response = await chat.send_message(user_message)
    else:
        response = await client.aio.models.generate_content(
            model=settings.gemini_model, contents=user_message, config=config
        )

    payload = response.parsed
    if not isinstance(payload, CalendarIntentPayload):
        logger.error("Gemini 未回傳合法 payload: %s", (response.text or "")[:300])
        return CalendarIntent(
            action="unknown",
            confidence=0.0,
            clarification_needed="無法解析指令",
        )

    _localize_times(payload)
    return CalendarIntent(**payload.model_dump(), original_message=user_message)


def _format_event_for_prompt(event: dict) -> str:
    """將 Calendar 格式的 event 轉成 prompt 可讀文字"""
    summary = event.get("summary", "(無標題)")
    start_str, end_str = event_time(event, "start"), event_time(event, "end")

    try:
        start_dt = parse_event_time(start_str)
        end_dt = parse_event_time(end_str)
        if len(start_str) == 10:  # 全天：Google 的 end.date 不含當天，給模型看含當天的最後一天
            last = max(start_dt, end_dt - timedelta(days=1))
            start_fmt = start_dt.strftime("%Y-%m-%d")
            end_fmt = last.strftime("%Y-%m-%d")
            duration = f"{(last - start_dt).days + 1} 天（全天事件）"
        else:
            start_fmt = start_dt.strftime("%Y-%m-%d %H:%M")
            end_fmt = end_dt.strftime("%Y-%m-%d %H:%M")
            duration = f"{int((end_dt - start_dt).total_seconds() / 60)} 分鐘"
    except (ValueError, TypeError):
        start_fmt = start_str
        end_fmt = end_str
        duration = "0 分鐘"

    lines = [
        f"名稱：{summary}",
        f"開始：{start_fmt}",
        f"結束：{end_fmt}",
        f"持續：{duration}",
    ]
    if event.get("location"):
        lines.append(f"地點：{event['location']}")
    if event.get("description"):
        lines.append(f"描述：{event['description']}")
    return "\n".join(lines)


async def parse_update_details(
    user_message: str, original_event: dict, user_id: str = ""
) -> EventDetails | None:
    """第二階段解析（Update 操作專用）：結合原事件資訊，精確計算需更新的欄位。

    設計理由——為何需要二階段？
    第一階段 parse_intent() 只看使用者訊息，不知道原行程的時間細節，
    所以無法處理「延後 30 分鐘」（需知道原始時間才能算出新時間）。
    第二階段取得原行程後，將事件細節注入 Prompt，讓 Gemini 直接計算正確的時間值。

    輸入 original_event：Google Calendar API 回傳的 dict 格式
    輸出 EventDetails：只含需要更新的欄位（未變動的欄位為 None）
    """
    if not user_message:
        return None

    if user_id:
        _check_rate_limit(user_id)

    now = now_local()
    event_info = _format_event_for_prompt(original_event)

    system_prompt = f"""你是一個日曆助手，負責解析使用者想如何修改一個已知的行程。

請根據使用者的指令，只填需要更新的欄位，不變的欄位留 null。

修改規則：
1. 「改到明天/後天/週五」→ 保持原持續時間，只移動日期，時間不變；明天、後天、下週五等相對日期一律從「目前時間」的日期起算，不是從原始行程的日期起算
2. 「改到下午 N 點 / N:00」→ 開始改為 N:00，結束 = 開始 + 原持續時間
3. 「延後/提前 N 小時/分鐘」→ 開始和結束各平移相同時間
4. 「改成 N 小時/分鐘」→ 結束 = 原開始 + N 小時/分鐘（開始不變）
5. 若只改名稱/地點/描述，時間欄位留 null
6. 全天事件改日期或天數時，all_day 保持 true，start_time 和 end_time 都要填；end_time 是最後一天（含當天）

目前時間：{now:%Y-%m-%d %H:%M} 星期{weekday_name(now)}
時區：{settings.timezone}（所有時間都用這個時區輸出 ISO 8601、帶 {now.isoformat()[-6:]} 位移，不要換算成 UTC）

原始行程：
{event_info}"""

    try:
        response = await _get_client().aio.models.generate_content(
            model=settings.gemini_model,
            contents=user_message,
            config=_config(system_prompt, EventDetails),
        )
    except Exception:
        logger.warning("parse_update_details API call failed", exc_info=True)
        return None

    details = response.parsed
    if not isinstance(details, EventDetails):
        logger.warning(
            "parse_update_details 未回傳合法 EventDetails: %s", (response.text or "")[:300]
        )
        return None
    _localize_times(details)
    return details
