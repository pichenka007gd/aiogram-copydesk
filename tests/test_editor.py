import unittest
from types import SimpleNamespace

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.types import Update
from test_copydesk import CATALOG

from aiogram_copydesk import Copydesk, editor_router
from aiogram_copydesk.desk import revision


class Wire(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.sent = []

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("No downloads in tests")
        yield

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if method.__api_method__ in ("sendMessage", "sendPhoto"):
            mid = 100 + len(self.sent)
            self.sent.append((mid, method))
            return SimpleNamespace(message_id=mid)
        return True


class Editor(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.configure(CATALOG)

    def configure(self, catalog):
        self.ui = Copydesk(catalog, None)
        self.addCleanup(self.ui.close)
        self.transport = Wire()
        self.bot = Bot("1:offline", session=self.transport)
        self.dp = Dispatcher()
        self.dp.include_router(editor_router(self.ui, {2, 3}))
        self.counter = 0

    def message(self, uid, mid, *, chat=None, **extra):
        cid = uid if chat is None else chat
        return {
            "date": 1,
            "chat": {"id": cid, "type": "private" if cid > 0 else "group"},
            "message_id": mid,
            "from": {"id": uid, "first_name": "Fixture", "is_bot": uid == 1},
            **extra,
        }

    async def update(self, kind, data):
        self.counter += 1
        await self.dp.feed_update(
            self.bot,
            Update.model_validate({"update_id": self.counter, kind: data}, context={"bot": self.bot}),
        )

    async def click(self, uid, mid, data):
        await self.update(
            "callback_query",
            {
                "id": str(self.counter),
                "from": self.message(uid, 1)["from"],
                "chat_instance": "fixture",
                "data": data,
                "message": self.message(1, mid, chat=uid, text="Fixture"),
            },
        )

    def callback(self, method, text):
        return next(
            b.callback_data for row in method.reply_markup.inline_keyboard for b in row if b.text == text
        )

    def active_ids(self):
        return {mid for mid, _ in self.transport.sent} - {
            c.message_id for c in self.transport.calls if c.__api_method__ == "deleteMessage"
        }

    async def test_back_from_reply_editor_discards_draft_and_returns_to_matching_catalog_page(self):
        title = "<Screen & \U0001d11e>"
        self.configure(
            {
                f"page_{i}": {**CATALOG["sample_screen"], "title": title if i == 9 else f"Frame {i}"}
                for i in range(10)
            }
        )
        self.ui.track(1, 2, 20, "page_9")
        await self.update(
            "message", self.message(2, 22, text="/x", reply_to_message=self.message(1, 20, chat=2))
        )
        (preview, _), (panel, controls) = self.transport.sent
        self.assertTrue(controls.text.startswith(title + "\n\n"))
        (bold,) = controls.entities
        self.assertEqual(
            (bold.type, bold.offset, bold.length), ("bold", 0, len(title.encode("utf-16-le")) // 2)
        )
        await self.click(2, panel, self.callback(controls, "Изменить текст"))
        await self.update(
            "message", self.message(2, 23, text="Draft", reply_to_message=self.message(1, panel, chat=2))
        )
        self.assertIn("«Назад» отменит", self.transport.calls[-1].text)
        await self.click(2, panel, self.callback(controls, "Назад"))
        menu = next(c for c in reversed(self.transport.calls) if c.__api_method__ == "editMessageText")
        self.assertEqual((menu.message_id, menu.text), (panel, "Экраны"))
        self.assertEqual(self.active_ids(), {panel})
        self.assertIn("Frame 8", [b.text for row in menu.reply_markup.inline_keyboard for b in row])
        await self.click(2, panel, self.callback(controls, "Сохранить"))
        self.assertIn("устарела", self.transport.calls[-1].text)
        await self.click(2, panel, self.callback(menu, title))
        post = next(
            c
            for c in reversed(self.transport.calls)
            if c.__api_method__ == "editMessageText" and c.message_id == panel
        )
        self.assertEqual(post.text, "Value: X")
        self.assertNotIn(preview, self.active_ids())
        self.assertEqual(len(self.active_ids()), 2)

    async def test_back_from_saved_photo_screen_keeps_photo_and_only_one_catalog(self):
        await self.update("message", self.message(2, 10, text="/edit"))
        preview, menu = self.transport.sent[-1]
        await self.click(2, preview, self.callback(menu, "Sample"))
        panel, controls = self.transport.sent[-1]
        await self.click(2, panel, self.callback(controls, "Добавить фото"))
        await self.update(
            "message",
            self.message(
                2,
                11,
                photo=[{"file_id": "example", "file_unique_id": "unique", "width": 1, "height": 1}],
                reply_to_message=self.message(1, panel, chat=2),
            ),
        )
        await self.click(2, panel, self.callback(controls, "Сохранить"))
        await self.click(2, panel, self.callback(controls, "Назад"))
        self.assertEqual(self.active_ids(), {panel})
        self.assertEqual(self.ui.screen("sample_screen")["photo"], "example")
        menu = next(c for c in reversed(self.transport.calls) if c.__api_method__ == "editMessageText")
        await self.click(2, panel, self.callback(menu, "Закрыть"))
        self.assertEqual(self.transport.calls[-1].text, "Закрыто")

    async def test_long_label_does_not_prevent_editing_body(self):
        ui = self.ui
        spec = ui.screen("sample_screen")
        rev = revision(spec)
        spec["buttons"]["open"]["text"] = "a" * 63 + "{value}"
        ui.save("sample_screen", spec, rev)
        ui.track(1, 2, 20, "sample_screen")
        await self.update(
            "message", self.message(2, 22, text="/edit", reply_to_message=self.message(1, 20, chat=2))
        )
        (preview, _), (panel, controls) = self.transport.sent
        await self.click(2, panel, self.callback(controls, "Изменить текст"))
        post = next(
            c
            for c in reversed(self.transport.calls)
            if c.__api_method__ == "editMessageText" and c.message_id == preview
        )
        self.assertEqual(post.text, "Value: {value}")
        self.assertEqual(post.reply_markup.inline_keyboard[0][0].text, "a" * 63 + "X")

    async def test_long_field_help_keeps_all_descriptions_when_compact_help_fits(self):
        fields = {f"f{i:02}": {"description": str(i) + "x" * 191, "example": "X"} for i in range(20)}
        self.configure({"sample_screen": {"title": "Fields", "text": "Sample", "fields": fields}})
        await self.update("message", self.message(2, 10, text="/edit"))
        mid, menu = self.transport.sent[-1]
        await self.click(2, mid, self.callback(menu, "Fields"))
        panel, controls = self.transport.sent[-1]
        await self.click(2, panel, self.callback(controls, "Изменить текст"))
        help_text = self.transport.calls[-1].text
        self.assertLessEqual(len(help_text), 4096)
        for key, field in fields.items():
            self.assertIn("{" + key + "} — " + field["description"], help_text.splitlines())

    async def test_oversized_button_description_does_not_disable_controls(self):
        description = "a" * 4200
        self.configure(
            {
                "sample_screen": {
                    "title": "Fields",
                    "text": "Sample",
                    "buttons": {"go": {"text": "Go", "description": description}},
                }
            }
        )
        await self.update("message", self.message(2, 10, text="/edit"))
        mid, menu = self.transport.sent[-1]
        await self.click(2, mid, self.callback(menu, "Fields"))
        preview = next(c for c in self.transport.calls if c.__api_method__ == "editMessageText")
        await self.click(2, mid, self.callback(preview, "Go"))
        help_panel = self.transport.calls[-1]
        self.assertEqual(len(help_panel.text), 4096)
        self.assertTrue(help_panel.text.endswith("…"))
        self.assertIsNone(help_panel.parse_mode)
        self.assertIsNone(help_panel.entities)
        self.assertEqual(self.ui.screen("sample_screen")["buttons"]["go"]["description"], description)

    async def test_reply_to_group_message_private_edit_text_photo_and_publish(self):
        self.ui.track(1, -1, 50, "sample_screen")
        await self.update(
            "message",
            self.message(2, 60, chat=-1, text="/x", reply_to_message=self.message(1, 50, chat=-1)),
        )
        (preview, post), (panel, controls) = self.transport.sent
        self.assertEqual((post.chat_id, controls.chat_id), (2, 2))
        self.assertTrue(
            all(
                b.callback_data.startswith("cd:")
                for row in post.reply_markup.inline_keyboard
                for b in row
            )
        )
        await self.click(2, panel, self.callback(controls, "Изменить текст"))
        self.assertIn("{value}", self.transport.calls[-1].text)
        await self.update(
            "message",
            self.message(
                2,
                61,
                text="New {value}",
                entities=[{"type": "bold", "offset": 4, "length": 7}],
                reply_to_message=self.message(1, panel, chat=2),
            ),
        )
        self.assertNotEqual(self.ui.screen("sample_screen")["text"], "New {value}")
        await self.click(2, panel, self.callback(controls, "Добавить фото"))
        await self.update(
            "message",
            self.message(
                2,
                62,
                photo=[
                    {"file_id": "fixture_image", "file_unique_id": "fixture", "width": 1, "height": 1}
                ],
                reply_to_message=self.message(1, panel, chat=2),
            ),
        )
        media = next(x for x in reversed(self.transport.calls) if x.__api_method__ == "editMessageMedia")
        self.assertEqual(
            (media.media.caption, media.media.media, media.message_id),
            ("New X", "fixture_image", preview),
        )
        await self.click(2, panel, self.callback(controls, "Сохранить"))
        self.assertEqual(self.ui.screen("sample_screen")["photo"], "fixture_image")
        self.assertEqual(self.ui.render("sample_screen", fields={"value": "42"})["text"], "New 42")
        await self.click(2, panel, self.callback(self.transport.calls[-1], "Заменить фото"))
        await self.click(2, panel, self.callback(self.transport.calls[-1], "Убрать фото"))
        new_panel, new_controls = self.transport.sent[-1]
        self.assertGreater(new_panel, panel)
        self.assertEqual(self.active_ids(), {self.transport.sent[-2][0], new_panel})
        await self.click(2, new_panel, self.callback(new_controls, "Сохранить"))
        self.assertFalse(self.ui.screen("sample_screen").get("photo"))

    async def test_no_access_stale_owner_and_occupied_fsm(self):
        await self.update("message", self.message(4, 11, text="/edit"))
        self.assertEqual(self.transport.calls, [])
        await self.update("message", self.message(2, 12, text="/edit"))
        panel, menu = self.transport.sent[-1]
        cb = self.callback(menu, "Sample")
        await self.click(3, panel, cb)
        self.assertEqual(len(self.transport.sent), 1)
        await self.click(2, panel, cb)
        self.assertEqual(len(self.active_ids()), 2)
        self.assertTrue(any(getattr(c, "text", None) == "Value: X" for c in self.transport.calls))
        before = len(self.transport.sent)
        await self.click(2, panel, cb)
        self.assertEqual(len(self.transport.sent), before)
        state = self.dp.fsm.get_context(bot=self.bot, chat_id=2, user_id=2)
        await state.set_state("host_busy")
        await self.update("message", self.message(2, 13, text="/edit"))
        self.assertIn("завершите", self.transport.sent[-1][1].text)
        self.assertEqual(await state.get_state(), "host_busy")

    async def test_button_rename_color_and_layout_keep_real_action(self):
        self.ui.track(1, 2, 20, "sample_screen")
        await self.update(
            "message", self.message(2, 22, text="/edit", reply_to_message=self.message(1, 20, chat=2))
        )
        (mid, post), (panel, controls) = self.transport.sent
        await self.click(2, mid, self.callback(post, "Next"))
        await self.click(2, panel, self.callback(self.transport.calls[-1], "Название"))
        await self.update(
            "message",
            self.message(2, 23, text="Go {value}", reply_to_message=self.message(1, panel, chat=2)),
        )
        await self.click(2, panel, self.callback(self.transport.calls[-1], "Цвет"))
        await self.click(2, panel, self.callback(self.transport.calls[-1], "Зелёный"))
        await self.click(2, panel, self.callback(self.transport.calls[-1], "Переместить"))
        await self.click(2, mid, self.callback(post, "Open X"))
        await self.click(2, panel, self.callback(self.transport.calls[-1], "Слева"))
        await self.click(2, panel, self.callback(self.transport.calls[-1], "К экрану"))
        await self.click(2, panel, self.callback(controls, "Сохранить"))
        rows = self.ui.render(
            "sample_screen", fields={"value": "Y"}, actions={"next": "page:2", "open": "open"}
        )["reply_markup"].inline_keyboard
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            (rows[0][0].text, rows[0][0].style, rows[0][0].callback_data), ("Go Y", "success", "page:2")
        )
