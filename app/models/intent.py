"""NLP 解析結果的資料結構。CalendarIntentPayload 同時是 Gemini 的 response_schema。"""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field, field_validator


NOTE_MAX_LEN = 80  # clarification_needed 上限，prompt 要求 40 字，留一倍緩衝


class ActionType(str, Enum):
    """使用者意圖的操作類型。

    繼承 str 的設計理由：
    - 讓 Enum 值可直接當 str 使用（如字串比對、JSON 序列化），無需額外轉換
    - 模型輸出 "create"、"query" 等小寫字串，與 Enum 值直接對應
    """
    CREATE = "create"          # 新增行程
    QUERY = "query"            # 查詢行程
    UPDATE = "update"          # 修改行程
    DELETE = "delete"          # 刪除行程
    SET_REMINDER = "set_reminder"  # 對已有行程設定提醒
    UNKNOWN = "unknown"        # 無法識別的意圖（confidence 通常 < 0.5）


class EventDetails(BaseModel):
    """行程的詳細資訊，用於新增/修改操作。

    所有欄位皆為選填，原因：
    - 修改操作只需填寫要更新的欄位，未填的欄位保持原值
    - 模型會根據使用者訊息推斷，不確定的欄位回傳 null
    """
    summary: str | None = None           # 行程名稱（標題）
    start_time: datetime | None = None   # 開始時間（ISO8601，含時區）
    end_time: datetime | None = None     # 結束時間（未指定預設 1 小時）；全天事件是最後一天（含當天）
    location: str | None = None          # 地點（可選）
    description: str | None = None       # 備註說明（可選）
    all_day: bool = False                # 是否為全天事件；True 時使用 date 格式而非 dateTime
    reminder_minutes: int | None = None  # 提前幾分鐘提醒；None 表示使用使用者預設設定


class TimeRange(BaseModel):
    """時間範圍，用於查詢/修改/刪除操作指定搜尋區間。

    設計理由：
    - 從 EventDetails 獨立出來，語意更清晰（這是搜尋條件，不是行程本身的時間）
    - 查詢「今天的行程」→ start=今天 00:00, end=今天 23:59
    - update/delete 若未指定時間範圍，預設搜尋前後各一週
    """
    start: datetime  # 查詢起始時間（含）
    end: datetime    # 查詢結束時間（含）


class EventTarget(BaseModel):
    """update/delete 一次處理多個行程時，每個要找的行程一筆。"""
    search_keyword: str | None = None
    time_range: TimeRange | None = None
    event_details: EventDetails | None = None  # update 的新值（二次解析失敗時的 fallback）
    instruction: str | None = Field(
        default=None, description="原話中針對這個行程的片段，例如「牙醫改到下午 3 點」"
    )                                          # 給 parse_update_details 精算用
    match_all: bool = Field(
        default=False, description="使用者說「全部／都／所有」時為 true，套用到所有符合的行程"
    )


class CalendarIntentPayload(BaseModel):
    """Gemini 實際回傳的欄位——即 `response_schema` 的形狀。

    與 CalendarIntent 分開的理由：`original_message` 是我們解析後自己補上的，
    不是模型輸出的欄位。若把 CalendarIntent 整個當 response_schema，等於要求
    Gemini 把使用者原話再抄一遍，浪費 token 也讓 schema 說謊。
    """
    action: ActionType                      # 操作類型，決定後續分派邏輯
    # 行程細節（create/update 用）。刻意不給預設值，讓 schema 標為必填（可為 null）：
    # 選填時 Gemini 偶爾整欄漏掉，改把新時間寫進 clarification_needed，一路重複到逾時
    event_details: EventDetails | None
    events: list[EventDetails] | None = Field(
        default=None, description="create 一次新增多個行程時，每個行程一筆"
    )                                          # 多筆新增；有值時優先於 event_details
    targets: list[EventTarget] | None = Field(
        default=None, description="update/delete 涉及多個行程、或要套用到全部符合行程時使用"
    )                                          # 多筆修改／取消；有值時優先於頂層搜尋欄位
    time_range: TimeRange | None = None        # 搜尋時間範圍（query/update/delete 用）
    search_keyword: str | None = Field(
        default=None, description="用於查詢/修改/刪除時的關鍵字"
    )                                          # 關鍵字搜尋（補充 time_range 或單獨使用）
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)  # 解析信心分數（0~1）
    clarification_needed: str | None = Field(
        default=None, description="對使用者的補充說明，一句話、40 字內（推定內容、建議確認事項等）"
    )                                          # 推定說明或需確認事項，顯示在回覆訊息末尾


class CalendarIntent(CalendarIntentPayload):
    """NLP 解析的完整意圖物件，作為 handlers/message.py 的決策輸入。

    欄位選填策略：
    - create：需要 event_details（含 summary + start_time）；多筆時改放 events
    - query：需要 time_range
    - update/delete：需要 time_range 或 search_keyword，event_details 放更新值
    - set_reminder：需要 time_range 或 search_keyword，event_details.reminder_minutes 必填

    confidence 的使用方式：
    - >= 0.5：直接執行操作
    - < 0.5：向使用者要求澄清，不執行操作（避免誤操作）
    - 模型在推定不明確資訊後會設 0.7+，並在 clarification_needed 說明推定內容
    """
    event_details: EventDetails | None = None  # 必填只約束 Gemini，程式內部建立時可省略
    original_message: str | None = None        # 保留原始訊息，供 update 二次精細解析用

    @field_validator("clarification_needed")
    @classmethod
    def _truncate_note(cls, v: str | None) -> str | None:
        # 模型偶爾會陷入重複輸出，在這裡硬性截斷，所有讀取端（推定說明、低信心澄清）都受保護
        if v and len(v) > NOTE_MAX_LEN:
            return v[:NOTE_MAX_LEN] + "…"
        return v
