"""全天行程：內部 end_time = 最後一天（含當天）；Google 的 end.date 不含當天。"""
import os
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

os.environ.setdefault("LINE_CHANNEL_SECRET", "test")
os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "test")
os.environ.setdefault("GEMINI_API_KEY", "test")
os.environ.setdefault("GOOGLE_CALENDAR_ID", "test@group.calendar.google.com")

from app.models.intent import EventDetails
from app.services import calendar, nlp
from app.utils.datetime_utils import format_event_time

TPE = ZoneInfo("Asia/Taipei")


def _day(d: int, hour: int = 0) -> datetime:
    return datetime(2026, 10, d, hour, tzinfo=TPE)


def _dates(body: dict) -> tuple[str, str]:
    return body["start"]["date"], body["end"]["date"]


async def _create(**fields) -> dict:
    service = MagicMock()
    with patch.object(calendar, "_get_service", return_value=service), \
         patch.object(calendar, "_execute", AsyncMock(return_value={"id": "e"})):
        await calendar.create_event(MagicMock(), EventDetails(summary="a", all_day=True, **fields))
    return service.events().insert.call_args.kwargs["body"]


async def _update(existing: tuple[str, str], **fields) -> dict:
    service = MagicMock()
    event = {"id": "e", "start": {"date": existing[0]}, "end": {"date": existing[1]}}
    with patch.object(calendar, "_get_service", return_value=service), \
         patch.object(calendar, "_execute", AsyncMock(side_effect=[event, {}])):
        await calendar.update_event(MagicMock(), "e", EventDetails(all_day=True, **fields))
    return service.events().update.call_args.kwargs["body"]


@pytest.mark.parametrize("end, expected_end", [
    (None, "2026-10-04"),          # 單日、沒給結束
    (_day(3), "2026-10-04"),       # 單日
    (_day(3, 1), "2026-10-04"),    # 模型套用「預設 1 小時」
    (_day(5), "2026-10-06"),       # 多日
    (_day(5, 23), "2026-10-06"),
])
async def test_create_writes_exclusive_end(end, expected_end):
    assert _dates(await _create(start_time=_day(3), end_time=end)) == ("2026-10-03", expected_end)


async def test_create_round_trips_to_display():
    body = await _create(start_time=_day(3), end_time=_day(5))
    assert format_event_time(*_dates(body)) == "2026/10/03(Sat) – 2026/10/05(Mon) 全天"


async def test_update_both_ends():
    body = await _update(("2026-10-03", "2026-10-06"), start_time=_day(10), end_time=_day(12))
    assert _dates(body) == ("2026-10-10", "2026-10-13")


@pytest.mark.parametrize("existing, expected_end", [
    (("2026-10-03", "2026-10-04"), "2026-10-11"),  # 單日
    (("2026-10-03", "2026-10-06"), "2026-10-13"),  # 三天
])
async def test_update_start_only_keeps_duration(existing, expected_end):
    body = await _update(existing, start_time=_day(10))
    assert _dates(body) == ("2026-10-10", expected_end)


async def test_update_end_only():
    body = await _update(("2026-10-03", "2026-10-04"), end_time=_day(5))
    assert _dates(body) == ("2026-10-03", "2026-10-06")


@pytest.mark.parametrize("end_date, last, days", [("2026-10-04", "2026-10-03", 1), ("2026-10-06", "2026-10-05", 3)])
def test_prompt_shows_inclusive_last_day(end_date, last, days):
    text = nlp._format_event_for_prompt({"start": {"date": "2026-10-03"}, "end": {"date": end_date}})
    assert f"開始：2026-10-03\n結束：{last}\n持續：{days} 天（全天事件）" in text


TIMED = {"id": "e", "start": {"dateTime": "2026-10-03T10:00:00+08:00"}, "end": {"dateTime": "2026-10-03T11:00:00+08:00"}}
ALL_DAY = {"id": "e", "start": {"date": "2026-10-03"}, "end": {"date": "2026-10-04"}}


@pytest.mark.parametrize("event, fields, start, end", [
    # 定時 → 全天
    (TIMED, {"all_day": True}, "2026-10-03", "2026-10-04"),
    (TIMED, {"all_day": True, "end_time": _day(5)}, "2026-10-03", "2026-10-06"),
    (TIMED, {"all_day": True, "start_time": _day(10)}, "2026-10-10", "2026-10-11"),
    # 定時、台北 24:00 結束（API 回 UTC）不算隔天
    ({**TIMED, "start": {"dateTime": "2026-10-02T17:00:00Z"}, "end": {"dateTime": "2026-10-03T16:00:00Z"}},
     {"all_day": True}, "2026-10-03", "2026-10-04"),
    # 全天 → 定時；Gemini 實測會回 start == end
    (ALL_DAY, {"start_time": _day(3, 15)}, "2026-10-03T15:00:00+08:00", "2026-10-03T16:00:00+08:00"),
    (ALL_DAY, {"start_time": _day(3, 15), "end_time": _day(3, 15)},
     "2026-10-03T15:00:00+08:00", "2026-10-03T16:00:00+08:00"),
    # 全天只改結束日、模型漏標 all_day
    (ALL_DAY, {"end_time": _day(5)}, "2026-10-03", "2026-10-06"),
    # 只改名稱：時間不動
    (ALL_DAY, {"summary": "b", "all_day": True}, "2026-10-03", "2026-10-04"),
    (TIMED, {"summary": "b"}, "2026-10-03T10:00:00+08:00", "2026-10-03T11:00:00+08:00"),
])
async def test_update_never_mixes_date_and_datetime(event, fields, start, end):
    service = MagicMock()
    with patch.object(calendar, "_get_service", return_value=service), \
         patch.object(calendar, "_execute", AsyncMock(side_effect=[dict(event), {}])):
        await calendar.update_event(MagicMock(), "e", EventDetails(**fields))
    body = service.events().update.call_args.kwargs["body"]
    kind = "date" if len(start) == 10 else "dateTime"
    assert (body["start"][kind], body["end"][kind]) == (start, end)
    assert len(body["start"].keys() & {"date", "dateTime"}) == len(body["end"].keys() & {"date", "dateTime"}) == 1


async def test_all_day_reminder_uses_midnight():
    """模型給了時刻也以當天 00:00 為準，否則和 calendar_sync 算出的提醒時間不同。"""
    details = EventDetails(summary="a", all_day=True, start_time=_day(3, 9))
    existing = {"reminder_minutes": 15, "event_summary": "a"}
    with patch.object(calendar, "_get_service"), \
         patch.object(calendar, "_execute", AsyncMock(side_effect=[{"id": "e"}, dict(ALL_DAY), {}])), \
         patch.object(calendar, "store") as store:
        store.create_reminder = AsyncMock()
        store.get_reminder_by_event = AsyncMock(return_value=existing)
        store.update_reminder_by_event = AsyncMock()
        await calendar.create_event(MagicMock(), details, line_user_id="U1", reminder_minutes=15)
        await calendar.update_event(MagicMock(), "e", details, line_user_id="U1")
    assert store.create_reminder.call_args.args[3] == _day(3)
    assert store.update_reminder_by_event.call_args.args[2]["start_time"] == _day(3)
