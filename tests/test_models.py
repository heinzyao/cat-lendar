"""Pydantic 模型驗證測試"""
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

os.environ.setdefault("LINE_CHANNEL_SECRET", "test_secret_32bytes_padding_here!")
os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "test_token")
os.environ.setdefault("GEMINI_API_KEY", "test-key")
os.environ.setdefault("GCP_PROJECT_ID", "test-project")

from pydantic import ValidationError
from app.models.intent import ActionType, CalendarIntent, EventDetails

_TZ = ZoneInfo("Asia/Taipei")


def test_action_type_values():
    assert ActionType.CREATE == "create"
    assert ActionType.QUERY == "query"
    assert ActionType.UPDATE == "update"
    assert ActionType.DELETE == "delete"
    assert ActionType.UNKNOWN == "unknown"


def test_calendar_intent_create():
    intent = CalendarIntent.model_validate({
        "action": "create",
        "event_details": {
            "summary": "開會",
            "start_time": "2024-03-15T14:00:00+08:00",
            "end_time": "2024-03-15T15:00:00+08:00",
        },
        "confidence": 0.95,
    })
    assert intent.action == ActionType.CREATE
    assert intent.event_details.summary == "開會"
    assert intent.confidence == 0.95


def test_calendar_intent_query():
    intent = CalendarIntent.model_validate({
        "action": "query",
        "time_range": {
            "start": "2024-03-15T00:00:00+08:00",
            "end": "2024-03-15T23:59:59+08:00",
        },
        "confidence": 0.9,
    })
    assert intent.action == ActionType.QUERY
    assert intent.time_range is not None


def test_calendar_intent_unknown():
    intent = CalendarIntent.model_validate({
        "action": "unknown",
        "confidence": 0.1,
        "clarification_needed": "請說明你要做什麼",
    })
    assert intent.action == ActionType.UNKNOWN
    assert intent.clarification_needed == "請說明你要做什麼"


def test_confidence_out_of_range():
    with pytest.raises(ValidationError):
        CalendarIntent.model_validate({"action": "create", "confidence": 1.5})


def test_event_details_optional_fields():
    details = EventDetails(summary="測試", start_time=datetime(2024, 3, 15, 14, 0, tzinfo=_TZ))
    assert details.location is None
    assert details.description is None
    assert details.all_day is False


def test_gemini_schema_requires_event_details():
    """選填時 Gemini 會漏掉這欄，把內容塞進 clarification_needed 重複到逾時。"""
    from google import genai
    from google.genai import _transformers

    from app.models.intent import CalendarIntent, CalendarIntentPayload

    # 檢查 SDK 實際送出的 schema，不只是 pydantic 的
    schema = _transformers.t_schema(genai.Client(api_key="x")._api_client, CalendarIntentPayload)
    assert "event_details" in schema.required
    assert schema.properties["event_details"].nullable
    assert CalendarIntent(action="query").event_details is None  # 內部建立不受影響
