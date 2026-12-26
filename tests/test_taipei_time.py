"""台灣時間：系統時區是 UTC（Cloud Run）時，日期與顯示仍以 Asia/Taipei 為準。"""
import os
import time
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

os.environ.setdefault("LINE_CHANNEL_SECRET", "test")
os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "test")
os.environ.setdefault("GEMINI_API_KEY", "test")
os.environ.setdefault("GOOGLE_CALENDAR_ID", "test@group.calendar.google.com")

from app.handlers import message
from app.models.intent import EventDetails
from app.services import calendar, calendar_sync, nlp
from app.utils.datetime_utils import format_event_time

TPE = timedelta(hours=8)


@pytest.fixture(autouse=True)
def system_utc():
    old = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    yield
    if old is None:
        del os.environ["TZ"]
    else:
        os.environ["TZ"] = old
    time.tzset()


def _assert_taipei_midnight(dt: datetime) -> None:
    assert (dt.date().isoformat(), dt.hour, dt.utcoffset()) == ("2026-03-08", 0, TPE)


def test_display_early_morning_and_cross_day():
    # 台灣 00:00–08:00 在 UTC 是前一天
    assert format_event_time("2026-03-07T17:00:00Z", "2026-03-07T18:00:00Z") == "2026/03/08(Sun) 01:00–02:00"


def test_display_all_day():
    # Google 的全天事件 end.date 不含當天
    assert format_event_time("2026-03-08", "2026-03-09") == "2026/03/08(Sun) 全天"
    assert format_event_time("2026-03-08", "2026-03-11") == "2026/03/08(Sun) – 2026/03/10(Tue) 全天"
    assert format_event_time("2026-03-08", "2026-03-08") == "2026/03/08(Sun) 全天"


def test_prompt_all_day_keeps_dates():
    text = nlp._format_event_for_prompt({"start": {"date": "2026-03-08"}, "end": {"date": "2026-03-09"}})
    assert "開始：2026-03-08\n結束：2026-03-08" in text


async def test_reminder_on_all_day_event():
    with patch.object(message.store, "get_reminder_by_event", AsyncMock(return_value=None)), \
         patch.object(message.store, "create_reminder", AsyncMock()) as create:
        await message._set_reminder_on("U1", {"id": "e", "start": {"date": "2026-03-08"}}, 15)
    _assert_taipei_midnight(create.call_args.args[3])


async def test_sync_all_day_event():
    listed = ([{"id": "e", "start": {"date": "2026-03-08"}}], None)
    with patch.object(calendar_sync, "_get_service"), \
         patch.object(calendar_sync.auth, "get_shared_credentials"), \
         patch.object(calendar_sync, "_list_all", AsyncMock(return_value=listed)), \
         patch.object(calendar_sync.store, "get_sync_token", AsyncMock(return_value="t")), \
         patch.object(calendar_sync.store, "update_reminders_time_by_event_id", AsyncMock(return_value=1)) as update:
        await calendar_sync.run_sync()
    _assert_taipei_midnight(update.call_args.args[1])


async def test_written_events_carry_taipei_timezone():
    service = MagicMock()
    start = datetime.fromisoformat("2026-03-08T01:00:00+08:00")
    with patch.object(calendar, "_get_service", return_value=service), \
         patch.object(calendar, "_execute", AsyncMock(return_value={"id": "e"})):
        await calendar.create_event(MagicMock(), EventDetails(summary="a", start_time=start))
        await calendar.update_event(MagicMock(), "e", EventDetails(start_time=start, end_time=start))
    for call in (service.events().insert.call_args, service.events().update.call_args):
        for key in ("start", "end"):
            when = call.kwargs["body"][key]
            assert when["timeZone"] == "Asia/Taipei"
            assert when["dateTime"].endswith("+08:00")
