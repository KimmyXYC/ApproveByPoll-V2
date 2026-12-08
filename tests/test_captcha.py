import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image
from telebot import asyncio_helper
from telebot.async_telebot import AsyncTeleBot

from app.captcha import GENERATORS, new_round, upload_photo
from app.settings_menu import (
    _handle_setting_command_with_args,
    build_main_keyboard,
    handle_settings_callback,
)
from tests import test_database, test_recovery


def callback_update(update_id, task, choice, *, user_id=None, message_id=None):
    update = test_recovery.vote_update(
        update_id, task["uuid"], user_id or task["user_id"]
    )
    call = update["callback_query"]
    call["data"] = f"jrc {task['uuid']} {task['captcha']['round']} {choice}"
    call["message"]["chat"] = {"id": task["user_chat_id"], "type": "private"}
    call["message"]["message_id"] = message_id or task["refs"]["captcha"]["message_id"]
    return update


class CaptchaContract:
    async def new_task(self, mode="math"):
        request = test_recovery.request()
        self.manager.config = {"logchannel.enable": True, "logchannel.channel_id": -99}
        await self.db.update_group_setting(request.chat.id, "captcha_enabled", True)
        await self.db.update_group_setting(request.chat.id, "captcha_mode", mode)
        self.manager.received_at = self.clock()
        self.manager.update_id = 1
        await self.manager.create(request)
        return (await self.store.tasks())[0]

    async def deliver(self, task, choice, update_id=2, received_at=None, **kwargs):
        await self.store.receive(
            [callback_update(update_id, task, choice, **kwargs)],
            self.clock() if received_at is None else received_at,
        )
        await self.manager.process_inbox()
        return await self.store.get(task["uuid"])

    def calls_to(self, chat_id):
        return [
            (method, params)
            for method, params in self.bot.calls
            if params.get("chat_id") == chat_id
        ]

    async def test_each_mode_passes_into_voting_after_restart(self):
        for mode in GENERATORS:
            with self.subTest(mode=mode):
                task = await self.new_task(mode)
                self.assertEqual(task["phase"], "verifying")
                self.assertNotIn("deadline", task)
                await self.manager.tick()
                task = await self.store.get(task["uuid"])
                calls = self.calls_to(task["user_chat_id"])
                self.assertEqual(len(calls), 1)
                method, params = calls[0]
                self.assertEqual(
                    method, "send_photo" if mode == "image" else "send_message"
                )
                self.assertFalse(self.calls_to(task["group_id"]))
                markup = json.loads(params["reply_markup"])["inline_keyboard"]
                for index, button in enumerate(
                    button for row in markup[:2] for button in row
                ):
                    self.assertEqual(
                        button["callback_data"], f"jrc {task['uuid']} 1 {index}"
                    )
                await self.reboot()
                await self.manager.tick()
                self.assertEqual(len(self.calls_to(task["user_chat_id"])), 1)
                self.clock.now += 130
                passed = await self.deliver(task, task["captcha"]["answer_index"])
                self.assertEqual(passed["phase"], "preparing")
                self.assertNotIn("deadline", passed)
                await self.reboot()
                await self.manager.tick()
                voting = await self.store.get(task["uuid"])
                self.assertEqual(voting["phase"], "voting")
                self.assertEqual(voting["deadline"], self.clock() + 600)
                method, params = self.calls_to(task["user_chat_id"])[-1]
                self.assertEqual(
                    method,
                    "edit_message_caption" if mode == "image" else "edit_message_text",
                )
                self.assertIn(
                    "Verification passed", params.get("caption") or params["text"]
                )
                # Each subtest runs an independent lifecycle.
                await self.store.finish_external(
                    task["uuid"], "closed", "test", self.clock()
                )
                await self.manager.tick()
                await self.reset_manager()

    async def reset_manager(self):
        async with self.store.transaction() as connection:
            for table in (
                "recovery_inbox",
                "recovery_operation",
                "recovery_task",
                "join_request",
            ):
                await connection.execute(f"DELETE FROM {table}")
        self.clock.now = 1000
        self.bot.calls.clear()

    async def test_wrong_answers_refresh_and_explicit_refresh_survive_restart(self):
        task = await self.new_task("image")
        await self.manager.tick()
        task = await self.store.get(task["uuid"])
        wrong = (task["captcha"]["answer_index"] + 1) % 6
        refreshed = await self.deliver(task, wrong)
        self.assertEqual(refreshed["captcha"]["attempts_left"], 2)
        self.assertNotEqual(task["captcha"]["prompt"], refreshed["captcha"]["prompt"])
        self.assertEqual(refreshed["captcha"]["round"], 2)
        duplicate = await self.deliver(task, wrong, update_id=3)
        self.assertEqual(duplicate, refreshed)
        await self.reboot()
        await self.manager.tick()
        self.assertEqual(self.bot.count("edit_message_media"), 1)
        refreshed = await self.deliver(refreshed, "refresh", update_id=4)
        self.assertEqual(refreshed["captcha"]["round"], 3)
        self.assertEqual(refreshed["captcha"]["refresh_left"], 2)
        self.assertEqual(refreshed["captcha"]["attempts_left"], 2)
        self.assertEqual(refreshed["captcha"]["deadline"], task["captcha"]["deadline"])

    async def test_attempt_limit_declines_and_logs_without_group_messages(self):
        task = await self.new_task("emoji")
        await self.manager.tick()
        task = await self.store.get(task["uuid"])
        for update_id in range(2, 5):
            wrong = (task["captcha"]["answer_index"] + 1) % 6
            task = await self.deliver(task, wrong, update_id)
            await self.manager.tick()
        self.assertEqual(task["decision"]["reason"], "captcha_failed")
        await self.check_rejection(task, "Captcha failed")
        edit = self.calls_to(task["user_chat_id"])[-1][1]
        self.assertIn("Verification failed", edit["text"])
        self.assertEqual(json.loads(edit["reply_markup"])["inline_keyboard"], [])

    async def check_rejection(self, task, log):
        await self.manager.tick()
        row = await self.db.get_join_request_status_by_uuid(task["uuid"])
        self.assertIs(row["waiting"], False)
        self.assertIs(row["result"], False)
        self.assertEqual(
            [method for method, _ in self.calls_to(task["group_id"])],
            ["decline_chat_join_request"],
        )
        self.assertIn(log, self.calls_to(-99)[0][1]["text"])

    async def test_expiry_uses_inbox_receipt_time(self):
        task = await self.new_task()
        await self.manager.tick()
        task = await self.store.get(task["uuid"])
        deadline = task["captcha"]["deadline"]
        self.clock.now = deadline + 1
        await self.store.receive(
            [callback_update(2, task, task["captcha"]["answer_index"])], deadline - 0.1
        )
        await self.reboot()
        await self.manager.tick()
        self.assertEqual((await self.store.get(task["uuid"]))["phase"], "verifying")
        await self.manager.process_inbox()
        self.assertEqual((await self.store.get(task["uuid"]))["phase"], "preparing")

    async def test_expired_contact_window_never_sends_challenge(self):
        self.clock.now += 301
        task = await self.new_task()
        self.assertEqual(task["captcha"]["deadline"], task["request_date"] + 300)
        await self.manager.tick()
        await self.manager.tick()
        await self.check_rejection(task, "Captcha expired")
        self.assertFalse(self.calls_to(task["user_chat_id"]))

    async def test_private_notification_backoff_does_not_delay_voting(self):
        task = await self.new_task()
        await self.manager.tick()
        task = await self.store.get(task["uuid"])
        self.bot.failures["edit_message_text"] = [
            test_recovery.APIError(429, "Too Many Requests", retry_after=45)
        ]
        await self.deliver(task, task["captcha"]["answer_index"])
        await self.manager.tick()
        task = await self.store.get(task["uuid"])
        self.assertEqual(task["phase"], "voting")
        self.assertEqual(task["deadline"], self.clock() + 600)
        self.clock.now += 45
        await self.manager.tick()
        self.assertEqual(self.bot.count("edit_message_text"), 2)
        self.assertEqual(self.bot.count("send_poll"), 1)

    async def test_late_answer_declines(self):
        task = await self.new_task()
        await self.manager.tick()
        task = await self.store.get(task["uuid"])
        self.clock.now = task["captcha"]["deadline"]
        await self.deliver(task, task["captcha"]["answer_index"])
        await self.manager.tick()
        await self.manager.tick()
        await self.check_rejection(task, "Captcha expired")

    async def test_blocked_dm_declines(self):
        task = await self.new_task()
        self.bot.failures["send_message"] = [
            test_recovery.APIError(403, "Forbidden: bot was blocked by the user")
        ]
        await self.manager.tick()
        await self.manager.tick()
        await self.check_rejection(task, "Captcha private message unavailable")

    async def test_deactivated_request_closes_without_declining(self):
        task = await self.new_task()
        self.bot.failures["send_message"] = [
            test_recovery.APIError(403, "Forbidden: user is deactivated")
        ]
        await self.manager.tick()
        await self.manager.tick()
        row = await self.db.get_join_request_status_by_uuid(task["uuid"])
        self.assertFalse(row["waiting"])
        self.assertIsNone(row["result"])
        self.assertFalse(self.calls_to(task["group_id"]))
        self.assertIn("deactivated", self.calls_to(-99)[0][1]["text"])

    async def test_retry_after_and_ambiguous_send(self):
        task = await self.new_task()
        self.bot.failures["send_message"] = [
            test_recovery.APIError(429, "Too Many Requests", retry_after=20),
            TimeoutError(),
        ]
        await self.manager.tick()
        await self.reboot()
        self.clock.now += 19
        await self.manager.tick()
        self.assertEqual(self.bot.count("send_message"), 1)
        self.clock.now += 1
        await self.manager.tick()
        await self.reboot()
        self.clock.now += 10
        await self.manager.tick()
        self.assertEqual(self.bot.count("send_message"), 2)
        self.assertNotIn("captcha", (await self.store.get(task["uuid"]))["refs"])
        passed = await self.deliver(
            task, task["captcha"]["answer_index"], message_id=123
        )
        self.assertEqual(passed["phase"], "preparing")
        self.assertEqual(passed["refs"]["captcha"]["message_id"], 123)

    async def test_callback_bound_to_applicant_and_message(self):
        task = await self.new_task()
        await self.manager.tick()
        task = await self.store.get(task["uuid"])
        answer = task["captcha"]["answer_index"]
        self.assertEqual(await self.deliver(task, answer, user_id=2), task)
        self.assertEqual(
            await self.deliver(task, answer, update_id=3, message_id=999), task
        )

    async def test_external_approval_clears_controls_without_group_messages(self):
        task = await self.new_task()
        await self.manager.tick()
        await self.store.member_joined(
            task["group_id"], task["user_id"], task["request_date"] + 1, 2, self.clock()
        )
        await self.manager.tick()
        task = await self.store.get(task["uuid"])
        self.assertEqual(task["phase"], "done")
        self.assertEqual(task["decision"]["action"], "approve")
        self.assertFalse(self.calls_to(task["group_id"]))
        self.assertEqual(self.bot.count("edit_message_text"), 1)

    async def test_repeated_request_replaces_old_captcha(self):
        task = await self.new_task()
        await self.manager.tick()
        request = test_recovery.request()
        request.date += 1
        self.manager.update_id += 1
        self.manager.received_at += 1
        await self.manager.create(request)
        await self.manager.tick()
        old = await self.store.get(task["uuid"])
        self.assertEqual(old["decision"]["evidence"], "new_request")
        self.assertEqual(old["phase"], "done")
        active = (await self.store.tasks())[0]
        self.assertEqual(active["phase"], "verifying")
        self.assertNotEqual(active["refs"]["captcha"], old["refs"]["captcha"])
        self.assertFalse(self.calls_to(task["group_id"]))

    async def test_recover_can_approve_a_live_verification(self):
        task = await self.new_task()
        await self.manager.tick()
        self.bot.members[77] = "creator"
        message = SimpleNamespace(
            chat=SimpleNamespace(type="supergroup", id=task["group_id"]),
            from_user=SimpleNamespace(id=77),
        )
        await self.manager.recover_command(message)
        card = self.calls_to(task["group_id"])[-1][1]
        self.assertIn("Awaiting human verification", card["text"])
        update = test_recovery.vote_update(2, task["uuid"])
        update["callback_query"]["data"] = f"jr {task['uuid']} approve"
        await self.store.receive([update], self.clock())
        await self.manager.process_inbox()
        await self.manager.tick()
        self.assertIs(
            (await self.db.get_join_request_status_by_uuid(task["uuid"]))["result"],
            True,
        )

    async def test_existing_setting_rows_are_upgraded(self):
        await self.db.update_group_setting(-1, "language", "zh_CN")
        async with self.store.transaction() as connection:
            for field in ("captcha_enabled", "captcha_timeout", "captcha_mode"):
                await connection.execute(f"ALTER TABLE setting DROP COLUMN {field}")
        await self.db.close()
        await self.db.connect()
        settings = await self.db.get_group_settings(-1)
        self.assertEqual(settings["language"], "zh_CN")
        self.assertIs(settings["captcha_enabled"], False)
        self.assertEqual(settings["captcha_timeout"], 180)
        self.assertEqual(settings["captcha_mode"], "math")
        await self.db.update_group_setting(-1, "captcha_mode", "image")
        await self.db.ensure_tables_exist()
        self.assertEqual(
            (await self.db.get_group_settings(-1))["captcha_mode"], "image"
        )


class SQLiteCaptchaTests(CaptchaContract, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_database.SQLiteTests.asyncSetUp(self)
        await test_recovery.RecoveryContract.setup_manager(self)

    reboot = test_recovery.RecoveryContract.reboot


@unittest.skipUnless(os.environ.get("TEST_POSTGRES_DSN"), "Set TEST_POSTGRES_DSN")
class PostgreSQLCaptchaTests(CaptchaContract, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_database.PostgreSQLTests.asyncSetUp(self)
        await test_recovery.RecoveryContract.setup_manager(self)

    reboot = test_recovery.RecoveryContract.reboot


class CaptchaInterfaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_image_uses_real_telegram_client_multipart_encoding(self):
        async def inspect_request(token, endpoint, *, params, files, **kwargs):
            self.assertNotIn(
                "1357",
                params["caption"] if endpoint == "sendPhoto" else params["media"],
            )
            photo = next(iter(files.values()))
            if isinstance(photo, tuple):
                photo = photo[1]
            if hasattr(photo, "file"):
                photo = photo.file
            with Image.open(photo) as image:
                self.assertEqual(image.size, (320, 120))
                self.assertEqual(image.format, "PNG")
            return {
                "message_id": 1,
                "date": 1000,
                "chat": {"id": 123, "type": "private"},
            }

        bot = AsyncTeleBot("42:fake")
        with patch.object(
            asyncio_helper, "_process_request", side_effect=inspect_request
        ) as api:
            await upload_photo(
                bot.send_photo, code="1357", caption="Select the digits", chat_id=123
            )
            await upload_photo(
                bot.edit_message_media,
                code="1357",
                caption="Select the digits",
                chat_id=123,
                message_id=1,
            )
        self.assertEqual(
            [call.args[1] for call in api.await_args_list],
            ["sendPhoto", "editMessageMedia"],
        )

    async def test_panel_toggle_modes_timeout_and_command(self):
        db = test_database.create_database({"backend": "sqlite", "path": ":memory:"})
        await db.connect()
        self.addAsyncCleanup(db.close)
        bot = SimpleNamespace(
            get_chat_member=AsyncMock(return_value=SimpleNamespace(status="creator")),
            edit_message_text=AsyncMock(),
            answer_callback_query=AsyncMock(),
            reply_to=AsyncMock(),
        )
        group_id = -100
        message = SimpleNamespace(chat=SimpleNamespace(id=group_id), message_id=1)
        call = SimpleNamespace(
            id="a", from_user=SimpleNamespace(id=77), message=message
        )
        settings = await db.get_group_settings(group_id)
        self.assertIn("captcha_enabled true", build_main_keyboard(settings).to_json())
        with patch("app.settings_menu.BotDatabase", db):
            for item, value in [
                ("captcha_enabled", "true"),
                ("captcha_mode", "menu"),
                ("captcha_mode", "emoji"),
                ("captcha_mode", "image"),
                ("captcha_timeout", "menu"),
                ("captcha_timeout", "120"),
            ]:
                call.data = f"setting {group_id} {item} {value}"
                await handle_settings_callback(bot, call)
            settings = await db.get_group_settings(group_id)
            self.assertTrue(settings["captcha_enabled"])
            self.assertEqual(settings["captcha_mode"], "image")
            self.assertEqual(settings["captcha_timeout"], 120)
            for value, expected in [("2m30s", 150), ("301", 150), ("30", 30)]:
                await _handle_setting_command_with_args(
                    bot,
                    SimpleNamespace(text=f"/setting captcha_time {value}"),
                    "en_US",
                    group_id,
                )
                self.assertEqual(
                    (await db.get_group_settings(group_id))["captcha_timeout"], expected
                )

    def test_rounds_always_have_unique_options_and_a_fresh_prompt(self):
        for mode in GENERATORS:
            state = {"mode": mode}
            for _ in range(50):
                current = new_round(state)
                self.assertNotEqual(current["prompt"], state.get("prompt"))
                self.assertEqual(len(set(current["options"])), 6)
                self.assertIn(current["answer_index"], range(6))
                state = current
