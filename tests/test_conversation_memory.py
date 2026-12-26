"""對話記憶功能測試（mock Firestore + Gemini）"""

import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("LINE_CHANNEL_SECRET", "test_secret_32bytes_padding_here!")
os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "test_token")
os.environ.setdefault("GEMINI_API_KEY", "test-key")
os.environ.setdefault("GCP_PROJECT_ID", "test-project")

from app.config import settings
from app.models.intent import CalendarIntentPayload
from app.models.user import ConversationMessage


_USER = "U_test_user"


# ── Firestore: get_conversation_history ──


async def test_get_conversation_history_empty():
    """文件不存在時回傳空列表"""
    mock_doc = MagicMock()
    mock_doc.exists = False

    mock_doc_ref = AsyncMock()
    mock_doc_ref.get = AsyncMock(return_value=mock_doc)

    with patch("app.store.firestore.get_db") as mock_db:
        mock_db.return_value.collection.return_value.document.return_value = (
            mock_doc_ref
        )
        from app.store.firestore import get_conversation_history

        result = await get_conversation_history(_USER)

    assert result == []


async def test_get_conversation_history_returns_messages():
    """正常取得對話記憶"""
    now = datetime.now(timezone.utc)
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "messages": [
            {"role": "user", "content": "明天有什麼行程？", "timestamp": now},
            {"role": "assistant", "content": "已查詢行程", "timestamp": now},
        ],
        "updated_at": now,
    }

    mock_doc_ref = AsyncMock()
    mock_doc_ref.get = AsyncMock(return_value=mock_doc)

    with patch("app.store.firestore.get_db") as mock_db:
        mock_db.return_value.collection.return_value.document.return_value = (
            mock_doc_ref
        )
        from app.store.firestore import get_conversation_history

        result = await get_conversation_history(_USER)

    assert len(result) == 2
    assert result[0].role == "user"
    assert result[0].content == "明天有什麼行程？"
    assert result[1].role == "assistant"


async def test_get_conversation_history_expired():
    """已過期的對話記憶應被清除並回傳空列表"""
    expired_time = datetime.now(timezone.utc) - timedelta(
        seconds=settings.conversation_history_ttl_seconds + 60
    )
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "messages": [
            {"role": "user", "content": "舊訊息", "timestamp": expired_time},
        ],
        "updated_at": expired_time,
    }

    mock_doc_ref = AsyncMock()
    mock_doc_ref.get = AsyncMock(return_value=mock_doc)
    mock_doc_ref.delete = AsyncMock()

    with patch("app.store.firestore.get_db") as mock_db:
        mock_db.return_value.collection.return_value.document.return_value = (
            mock_doc_ref
        )
        from app.store.firestore import get_conversation_history

        result = await get_conversation_history(_USER)

    assert result == []
    mock_doc_ref.delete.assert_awaited_once()


# ── Firestore: append_conversation_turn ──


async def test_append_conversation_turn_new_doc():
    """文件不存在時建立新的對話記憶"""
    mock_doc = MagicMock()
    mock_doc.exists = False

    mock_doc_ref = AsyncMock()
    mock_doc_ref.get = AsyncMock(return_value=mock_doc)
    mock_doc_ref.set = AsyncMock()

    with patch("app.store.firestore.get_db") as mock_db:
        mock_db.return_value.collection.return_value.document.return_value = (
            mock_doc_ref
        )
        from app.store.firestore import append_conversation_turn

        await append_conversation_turn(_USER, "你好", "你好！有什麼可以幫你的嗎？")

    mock_doc_ref.set.assert_awaited_once()
    saved_data = mock_doc_ref.set.call_args[0][0]
    assert len(saved_data["messages"]) == 2
    assert saved_data["messages"][0]["role"] == "user"
    assert saved_data["messages"][0]["content"] == "你好"
    assert saved_data["messages"][1]["role"] == "assistant"
    assert saved_data["messages"][1]["content"] == "你好！有什麼可以幫你的嗎？"


async def test_append_conversation_turn_appends_to_existing():
    """既有對話記憶追加新的一輪"""
    now = datetime.now(timezone.utc)
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "messages": [
            {"role": "user", "content": "明天有什麼行程？", "timestamp": now},
            {"role": "assistant", "content": "已查詢行程", "timestamp": now},
        ],
        "updated_at": now,
    }

    mock_doc_ref = AsyncMock()
    mock_doc_ref.get = AsyncMock(return_value=mock_doc)
    mock_doc_ref.set = AsyncMock()

    with patch("app.store.firestore.get_db") as mock_db:
        mock_db.return_value.collection.return_value.document.return_value = (
            mock_doc_ref
        )
        from app.store.firestore import append_conversation_turn

        await append_conversation_turn(_USER, "那後天呢？", "已查詢後天行程")

    saved_data = mock_doc_ref.set.call_args[0][0]
    assert len(saved_data["messages"]) == 4


async def test_append_conversation_turn_trims_old_messages():
    """超過 max_turns 時裁剪最舊的訊息"""
    now = datetime.now(timezone.utc)
    max_turns = settings.max_conversation_turns
    # 建立已滿的 messages（每輪 2 則）
    existing_messages = []
    for i in range(max_turns):
        existing_messages.append(
            {"role": "user", "content": f"msg{i}", "timestamp": now}
        )
        existing_messages.append(
            {"role": "assistant", "content": f"reply{i}", "timestamp": now}
        )

    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "messages": existing_messages,
        "updated_at": now,
    }

    mock_doc_ref = AsyncMock()
    mock_doc_ref.get = AsyncMock(return_value=mock_doc)
    mock_doc_ref.set = AsyncMock()

    with patch("app.store.firestore.get_db") as mock_db:
        mock_db.return_value.collection.return_value.document.return_value = (
            mock_doc_ref
        )
        from app.store.firestore import append_conversation_turn

        await append_conversation_turn(_USER, "新訊息", "新回覆")

    saved_data = mock_doc_ref.set.call_args[0][0]
    # 應該被裁剪到 max_turns * 2
    assert len(saved_data["messages"]) == max_turns * 2
    # 最舊的 msg0 應被移除，最新的應該是新訊息
    assert saved_data["messages"][-1]["content"] == "新回覆"
    assert saved_data["messages"][-2]["content"] == "新訊息"
    # msg0 被移除
    contents = [m["content"] for m in saved_data["messages"]]
    assert "msg0" not in contents
    assert "reply0" not in contents


# ── Firestore: clear_conversation_history ──


async def test_clear_conversation_history():
    """清除對話記憶"""
    mock_doc_ref = AsyncMock()
    mock_doc_ref.delete = AsyncMock()

    with patch("app.store.firestore.get_db") as mock_db:
        mock_db.return_value.collection.return_value.document.return_value = (
            mock_doc_ref
        )
        from app.store.firestore import clear_conversation_history

        await clear_conversation_history(_USER)

    mock_doc_ref.delete.assert_awaited_once()


def _mock_client(parsed):
    """google-genai Client mock：models.generate_content 路徑（無對話歷史）。"""
    resp = MagicMock()
    resp.parsed = parsed
    resp.text = ""
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(return_value=resp)
    return client


def _mock_chat_client(parsed):
    """google-genai Client mock：chats.create → send_message 路徑（有對話歷史）。"""
    resp = MagicMock()
    resp.parsed = parsed
    resp.text = ""
    chat = MagicMock()
    chat.send_message = AsyncMock(return_value=resp)
    client = MagicMock()
    client.aio.chats.create = MagicMock(return_value=chat)
    return client, chat


# ── NLP: parse_intent with conversation_history ──


async def test_parse_intent_passes_history_as_messages():
    """parse_intent 應將 conversation_history 轉為 google-genai 的 Content 形狀"""
    now = datetime.now(timezone.utc)
    history = [
        ConversationMessage(role="user", content="明天有什麼行程？", timestamp=now),
        ConversationMessage(
            role="assistant", content="明天有開會 10:00-11:00", timestamp=now
        ),
    ]

    client, chat = _mock_chat_client(
        CalendarIntentPayload(event_details=None, action="update", search_keyword="開會", confidence=0.9)
    )

    with patch("app.services.nlp._get_client", return_value=client):
        from app.services.nlp import parse_intent
        intent = await parse_intent("把它改到下午兩點", history)

    # 驗證 history 轉成 types.Content（Gemini 角色為 "model" 而非 "assistant"）
    history_arg = client.aio.chats.create.call_args[1]["history"]
    assert len(history_arg) == 2
    assert history_arg[0].role == "user"
    assert history_arg[0].parts[0].text == "明天有什麼行程？"
    assert history_arg[1].role == "model"
    assert history_arg[1].parts[0].text == "明天有開會 10:00-11:00"

    # 驗證新訊息透過 send_message 傳入，且原話有被保留下來
    chat.send_message.assert_awaited_once_with("把它改到下午兩點")
    assert intent.original_message == "把它改到下午兩點"


async def test_parse_intent_without_history():
    """不傳 history 時直接用 models.generate_content（不開 chat）"""
    client = _mock_client(
        CalendarIntentPayload(event_details=None, action="query", confidence=0.9)
    )

    with patch("app.services.nlp._get_client", return_value=client):
        from app.services.nlp import parse_intent
        intent = await parse_intent("今天有什麼行程？")

    client.aio.models.generate_content.assert_awaited_once()
    assert client.aio.models.generate_content.call_args[1]["contents"] == "今天有什麼行程？"
    client.aio.chats.create.assert_not_called()
    assert intent.action == "query"


async def test_parse_intent_system_prompt_includes_history_note():
    """有 history 時 system prompt 應包含上下文提示"""
    now = datetime.now(timezone.utc)
    history = [
        ConversationMessage(role="user", content="test", timestamp=now),
    ]

    client, _ = _mock_chat_client(
        CalendarIntentPayload(event_details=None, action="unknown", confidence=0.5)
    )

    with patch("app.services.nlp._get_client", return_value=client):
        from app.services.nlp import parse_intent
        await parse_intent("改到明天", history)

    system_prompt = client.aio.chats.create.call_args[1]["config"].system_instruction
    assert (
        "對話歷史" in system_prompt
        or "對話上下文" in system_prompt
        or "代名詞" in system_prompt
    )


# ── message handler integration ──


async def test_handle_message_loads_and_saves_conversation():
    """handle_message 應讀取對話記憶、傳給 NLP、並儲存新一輪"""
    with (
        patch("app.handlers.message.store") as mock_store,
        patch("app.handlers.message.nlp") as mock_nlp,
        patch("app.handlers.message.line_messaging") as mock_line,
        patch("app.handlers.message.auth") as mock_auth,
        patch("app.handlers.message.calendar") as mock_calendar,
    ):
        # Setup mocks
        mock_store.register_user = AsyncMock()
        mock_store.register_user = AsyncMock()
        mock_store.get_user_state = AsyncMock(return_value=None)
        mock_store.get_conversation_history = AsyncMock(return_value=[])
        mock_store.append_conversation_turn = AsyncMock()
        mock_auth.get_shared_credentials = MagicMock(return_value=MagicMock())

        mock_nlp.parse_intent = AsyncMock(
            return_value=MagicMock(
                action="query",
                confidence=0.9,
                clarification_needed=None,
                event_details=None,
                time_range=MagicMock(
                    start=datetime.now(timezone.utc), end=datetime.now(timezone.utc)
                ),
                search_keyword=None,
                original_message="今天有什麼行程？",
            )
        )

        mock_line.reply_text = AsyncMock()
        mock_line.show_loading = AsyncMock()
        mock_calendar.query_events = AsyncMock(return_value=[])

        from app.handlers.message import handle_message

        await handle_message(_USER, "reply_token_123", "今天有什麼行程？")

    # 驗證讀取對話記憶
    mock_store.get_conversation_history.assert_awaited_once_with(_USER)

    # 驗證 NLP 接收到 conversation_history
    mock_nlp.parse_intent.assert_awaited_once()
    call_args = mock_nlp.parse_intent.call_args
    assert call_args[0][0] == "今天有什麼行程？"  # user_message
    assert call_args[0][1] == []  # conversation_history (empty)

    # 驗證儲存對話記憶
    mock_store.append_conversation_turn.assert_awaited_once()
    save_args = mock_store.append_conversation_turn.call_args[0]
    assert save_args[0] == _USER  # user_id
    assert save_args[1] == "今天有什麼行程？"  # user_message


async def test_handle_message_saves_conversation_on_clarification():
    """信心不足時也應儲存對話記憶"""
    with (
        patch("app.handlers.message.store") as mock_store,
        patch("app.handlers.message.nlp") as mock_nlp,
        patch("app.handlers.message.line_messaging") as mock_line,
        patch("app.handlers.message.auth") as mock_auth,
    ):
        mock_store.register_user = AsyncMock()
        mock_store.get_user_state = AsyncMock(return_value=None)
        mock_store.get_conversation_history = AsyncMock(return_value=[])
        mock_store.append_conversation_turn = AsyncMock()
        mock_auth.get_shared_credentials = MagicMock(return_value=MagicMock())

        mock_nlp.parse_intent = AsyncMock(
            return_value=MagicMock(
                action="unknown",
                confidence=0.3,
                clarification_needed="請說明你要做什麼",
            )
        )
        mock_line.reply_text = AsyncMock()
        mock_line.show_loading = AsyncMock()

        from app.handlers.message import handle_message

        await handle_message(_USER, "reply_token_456", "嗯")

    # 低信心時也要儲存對話記憶
    mock_store.append_conversation_turn.assert_awaited_once()


async def test_handle_message_register_user_failure_does_not_block_reply():
    """register_user 失敗只記 log，仍要回覆使用者"""
    with (
        patch("app.handlers.message.store") as mock_store,
        patch("app.handlers.message.line_messaging") as mock_line,
    ):
        mock_store.register_user = AsyncMock(side_effect=RuntimeError("firestore down"))
        mock_line.reply_text = AsyncMock()
        mock_line.show_loading = AsyncMock()

        from app.handlers.message import handle_message

        await handle_message(_USER, "reply_token_123", "說明")

        mock_store.register_user.assert_awaited_once_with(_USER)
        mock_line.reply_text.assert_awaited_once()
