"""Exercise /setup through the Telegram dispatcher without network access."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

from bot.config import Config
from bot.database.db import Database
from bot.handlers import register_all
from bot.i18n import t
from bot.services.cv_api import CVAPIClient, CVAPIError


class SetupConversationTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Mock(spec=Database)
        self.db.get_bot_language.return_value = "es"
        self.db.get_user.return_value = {"cv_user_id": "test-user"}
        self.db.get_seen_sentence_ids.return_value = {"seen"}
        self.api = Mock(spec=CVAPIClient)
        self.client = self.enterContext(
            patch("bot.handlers.setup._get_api_client", return_value=self.api)
        )

        request = AsyncMock(spec=BaseRequest)
        request.post.return_value = {
            "id": 100, "is_bot": True, "first_name": "Test", "username": "test_bot"
        }
        app = Application.builder().token("offline").request(request).build()
        app.bot_data.update(
            db=self.db,
            config=Config(
                cv_api_base_url="https://example.invalid",
                token_expiry_buffer_seconds=300,
                supported_languages={"en": "English", "qxp": "Puno Quechua (Qhichwa)"},
                max_sentences=100,
                default_sentences=50,
            ),
        )
        register_all(app)
        self.app = await self.enterAsyncContext(app)
        self.send = self.enterContext(patch.object(type(app.bot), "send_message"))
        self.errors = AsyncMock()
        app.add_error_handler(self.errors)
        self.sequence = 0

    async def say(self, text):
        self.sequence += 1
        message = {
            "message_id": self.sequence,
            "date": 1,
            "chat": {"id": 42, "type": "private"},
            "from": {"id": 42, "is_bot": False, "first_name": "Test"},
            "text": text,
        }
        if text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
        update = Update.de_json({"update_id": self.sequence, "message": message}, self.app.bot)
        self.send.reset_mock()
        await self.app.process_update(update)
        self.errors.assert_not_awaited()
        return [call.kwargs["text"] for call in self.send.await_args_list]

    async def choose_quechua(self):
        self.assertEqual(await self.say("/setup"), [t("es", "setup_select_language")])
        keyboard = self.send.await_args.kwargs["reply_markup"].keyboard
        choice = next(row[0].text for row in keyboard if row[0].text.endswith("(qxp)"))
        self.assertEqual(await self.say(choice), [t("es", "setup_select_age")])
        await self.say(t("es", "setup_skip"))
        await self.say(t("es", "setup_skip"))

    async def test_retry_count_and_fetch_unseen_sentences(self):
        await self.choose_quechua()
        for invalid in ("zero", "0", "101"):
            self.assertEqual(await self.say(invalid), [t("es", "setup_invalid_count", max=100)])
        self.client.assert_not_called()

        sentences = [{"id": "new", "text": "Example"}]
        self.api.get_sentences.return_value = sentences
        replies = await self.say("1")
        self.db.get_seen_sentence_ids.assert_awaited_once_with("test-user", "qxp")
        self.api.get_sentences.assert_awaited_once_with("qxp", limit=1, exclude_ids={"seen"})
        self.api.close.assert_awaited_once()
        self.db.set_current_language.assert_awaited_once_with(42, "qxp")
        self.db.save_sentences.assert_awaited_once_with("test-user", "qxp", sentences)
        self.assertEqual(replies[-2:], ["**#1** Example", t("es", "setup_all_sent")])

    async def test_cancel_discards_selection(self):
        await self.choose_quechua()
        self.assertEqual(await self.say("/cancel"), [t("es", "setup_cancelled")])
        self.assertEqual(await self.say("1"), [t("es", "unknown_message")])
        self.client.assert_not_called()
        self.db.save_sentences.assert_not_awaited()

    async def test_fetch_failure_leaves_previous_language_unchanged(self):
        await self.choose_quechua()
        self.api.get_sentences.side_effect = CVAPIError("offline")
        replies = await self.say("100")
        self.assertEqual(replies[-1], t("es", "setup_fetch_failed", error="offline"))
        self.api.close.assert_awaited_once()
        self.db.set_current_language.assert_not_awaited()
        self.db.save_sentences.assert_not_awaited()

    async def test_empty_batch_does_not_replace_session(self):
        await self.choose_quechua()
        self.api.get_sentences.return_value = []
        replies = await self.say("10")
        self.assertEqual(
            replies[-1], t("es", "setup_no_sentences", language="Puno Quechua (Qhichwa)")
        )
        self.api.close.assert_awaited_once()
        self.db.set_current_language.assert_not_awaited()
        self.db.save_sentences.assert_not_awaited()

    async def test_setup_requires_registration(self):
        self.db.get_user.return_value = None
        self.assertEqual(await self.say("/setup"), [t("es", "setup_not_registered")])
        self.client.assert_not_called()
