import json
import subprocess
import unittest
from enum import StrEnum
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton

from aiogram_copydesk import Conflict, Copydesk
from aiogram_copydesk.desk import revision
from aiogram_copydesk.editor import relocate
from aiogram_copydesk.template import expand


class Action(StrEnum):
    OPEN = "open"


class Page(CallbackData, prefix="page"):
    index: int


CATALOG = {
    "sample_screen": {
        "title": "Sample",
        "text": "Value: {value}",
        "fields": {"value": {"description": "Sample value", "example": "X"}},
        "buttons": {
            "open": {"text": "Open {value}", "description": "Open the sample"},
            "next": {"text": "Next", "description": "Show the next page"},
        },
        "rows": [["open"], ["next"]],
    }
}


class Templates(unittest.TestCase):
    def test_entities_follow_utf16_offsets(self):
        text, entities = expand(
            "😀{value}⭐",
            [
                {"type": "bold", "offset": 2, "length": 7},
                {"type": "custom_emoji", "offset": 9, "length": 1, "custom_emoji_id": "1"},
            ],
            {"value": "<😀>"},
        )
        self.assertEqual(text, "😀<😀>⭐")
        self.assertEqual([(x.offset, x.length) for x in entities], [(2, 4), (6, 1)])
        self.assertEqual(entities[1].custom_emoji_id, "1")

    def test_invalid_templates_are_not_executed(self):
        for text in ["{obj.value}", "{x[0]}", "{value!r}", "{missing}", "{value"]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                expand(text, [], {"value": 1})
        with self.assertRaises(ValueError):
            expand("{value}", [{"type": "bold", "offset": 0, "length": 3}], {"value": 1})
        self.assertEqual(expand("{{value}}", [], {})[0], "{value}")

    def test_key_and_layout_validation(self):
        with self.assertRaises(ValueError):
            Copydesk({"invalid.key": CATALOG["sample_screen"]}, None)
        for layout in [[["open", "open"]], [["missing"]], [["open"], []]]:
            with self.subTest(layout=layout), self.assertRaises(ValueError):
                Copydesk({"sample_screen": CATALOG["sample_screen"] | {"rows": layout}}, None)

    def test_globals_and_conditional_actions(self):
        values = {"value": "one"}
        ui = Copydesk(CATALOG, None, globals_provider=values.copy)
        self.addCleanup(ui.close)
        self.assertEqual(ui.render("sample_screen")["text"], "Value: one")
        values["value"] = "two"
        only = ui.render("sample_screen", actions={"next": Page(index=2)})
        self.assertEqual(only["text"], "Value: two")
        self.assertEqual(only["reply_markup"].inline_keyboard[0][0].callback_data, "page:2")
        render = ui.render(
            "sample_screen",
            fields={"value": "local"},
            actions={
                "open": Action.OPEN,
                "next": InlineKeyboardButton(text="_", url="https://example.invalid/"),
            },
        )
        first, second = render["reply_markup"].inline_keyboard
        self.assertEqual(
            (first[0].text, first[0].callback_data, second[0].url),
            ("Open local", "open", "https://example.invalid/"),
        )

    def test_move_across_rows_and_within_a_row(self):
        rows = relocate([["a"], ["b", "c"]], "c", "a", "before")
        self.assertEqual(rows, [["c", "a"], ["b"]])
        self.assertEqual(relocate(rows, "a", "b", "below"), [["c"], ["b"], ["a"]])

    def test_private_history_restart_conflict_and_rollback_on_write_error(self):
        base = Path(".wokr/tests")
        base.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=base) as tmp:
            ui = Copydesk(CATALOG, tmp)
            s = ui.screen("sample_screen")
            rev = revision(s)
            s["text"] = "Saved {value}"
            s["photo"] = "fixture_photo"
            ui.save("sample_screen", s, rev)
            ui.track(1, 2, 3, "sample_screen")
            with self.assertRaises(Conflict):
                ui.save("sample_screen", s, rev)
            s["text"] = "Should not appear"
            with patch("aiogram_copydesk.desk.git", side_effect=OSError), self.assertRaises(OSError):
                ui.save("sample_screen", s, revision(ui.screen("sample_screen")))
            self.assertNotIn("Should not appear", (Path(tmp) / "history/screens.json").read_text())
            ui.close()
            ui = Copydesk(CATALOG, tmp)
            self.addCleanup(ui.close)
            self.assertEqual(ui.lookup(1, 2, 3), "sample_screen")
            self.assertIsNone(ui.lookup(2, 2, 3))
            self.assertEqual(ui.screen("sample_screen")["photo"], "fixture_photo")
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(Path(tmp) / "history"), "ls-files"])
                .decode()
                .splitlines(),
                ["screens.json"],
            )
            stored = json.loads((Path(tmp) / "history/screens.json").read_text())
            self.assertEqual(stored["sample_screen"]["text"], "Saved {value}")
            with patch("aiogram_copydesk.desk.time.time", return_value=10**11):
                self.assertIsNone(ui.lookup(1, 2, 3))

    def test_previous_reply_labels_work_after_rename(self):
        base = {
            "home": {
                "title": "Home",
                "reply": True,
                "text": "Choose",
                "buttons": {
                    "first": {"text": "A", "description": "First"},
                    "second": {"text": "B", "description": "Second"},
                },
                "rows": [["first", "second"]],
            }
        }
        ui = Copydesk(base, None)
        self.addCleanup(ui.close)
        for label in ("C", "D"):
            spec = ui.screen("home")
            rev = revision(spec)
            spec["buttons"]["first"]["text"] = label
            ui.save("home", spec, rev)
        self.assertTrue(all(ui.reply_action(v) == "first" for v in ("A", "C", "D")))
        spec = ui.screen("home")
        rev = revision(spec)
        spec["buttons"]["second"]["text"] = "C"
        with self.assertRaises(ValueError):
            ui.save("home", spec, rev)


class Delivery(unittest.IsolatedAsyncioTestCase):
    async def test_unwritable_index_never_remaps_a_protected_screen(self):
        ui = Copydesk(CATALOG, None)
        self.addCleanup(ui.close)
        bot = AsyncMock()
        bot.id = 1
        bot.send_message.return_value.message_id = 21
        msg = SimpleNamespace(bot=bot, chat=SimpleNamespace(id=2), message_id=20, photo=None)
        ui.track(1, 2, 20, "sample_screen")
        ui.index.execute("PRAGMA query_only=ON")
        with self.assertLogs("aiogram_copydesk.desk", level="ERROR"):
            await ui.leave(msg, "Fixed")
        bot.edit_message_text.assert_not_awaited()
        bot.send_message.assert_awaited_once()
        self.assertIsNone(ui.lookup(1, 2, 21))
        self.assertEqual(ui.lookup(1, 2, 20), "sample_screen")

    async def test_reply_keyboard_edit_replaces_message_in_its_original_topic(self):
        catalog = {
            "home": {
                "title": "Home",
                "text": "Hi",
                "reply": True,
                "buttons": {"next": {"text": "Next", "description": "Open"}},
                "rows": [["next"]],
            }
        }
        ui = Copydesk(catalog, None)
        self.addCleanup(ui.close)
        bot = AsyncMock()
        bot.id = 1
        bot.send_message.return_value.message_id = 21
        msg = SimpleNamespace(
            bot=bot,
            chat=SimpleNamespace(id=-1),
            message_id=20,
            photo=None,
            is_topic_message=True,
            message_thread_id=3,
        )
        ui.track(1, -1, 20, "home")
        await ui.edit(msg, "home")
        self.assertEqual(bot.send_message.await_args.kwargs["message_thread_id"], 3)
        bot.edit_message_text.assert_not_awaited()
        self.assertEqual(ui.lookup(1, -1, 21), "home")
        self.assertIsNone(ui.lookup(1, -1, 20))

    async def test_photo_rejects_longest_declared_field_before_publish(self):
        base = {
            "sample_screen": CATALOG["sample_screen"]
            | {"fields": {"value": {"description": "Sample", "example": "X", "max_length": 20}}}
        }
        ui = Copydesk(base, None)
        self.addCleanup(ui.close)
        draft = ui.screen("sample_screen")
        rev = revision(draft)
        draft.update(photo="fixture_photo", text="x" * 1010 + "{value}")
        with self.assertRaises(ValueError):
            ui.save("sample_screen", draft, rev)

    async def test_photo_delivery_replacement_and_protected_exit(self):
        ui = Copydesk(CATALOG, None)
        self.addCleanup(ui.close)
        bot = AsyncMock()
        bot.id = 1
        bot.send_message.return_value.message_id = 21
        bot.send_photo.return_value.message_id = 20
        msg = SimpleNamespace(bot=bot, chat=SimpleNamespace(id=2), message_id=10, photo=None)
        spec = ui.screen("sample_screen")
        rev = revision(spec)
        spec["photo"] = "fixture_photo"
        ui.save("sample_screen", spec, rev)
        await ui.send(msg, "sample_screen", fields={"value": "X"})
        self.assertEqual(bot.send_photo.await_args.kwargs["caption"], "Value: X")
        msg.message_id = 20
        msg.photo = True
        await ui.edit(msg, "sample_screen", fields={"value": "Y"})
        self.assertEqual(bot.edit_message_media.await_args.kwargs["media"].caption, "Value: Y")
        spec = ui.screen("sample_screen")
        rev = revision(spec)
        spec["photo"] = None
        ui.save("sample_screen", spec, rev)
        await ui.edit(msg, "sample_screen", fields={"value": "Z"})
        bot.delete_message.assert_awaited_once_with(2, 20)
        self.assertIsNone(ui.lookup(1, 2, 20))
        self.assertEqual(ui.lookup(1, 2, 21), "sample_screen")
        msg.message_id = 21
        msg.photo = None
        await ui.leave(msg, "Fixed")
        self.assertIsNone(ui.lookup(1, 2, 21))

    async def test_bad_photo_and_caption_rejected_before_save(self):
        ui = Copydesk(CATALOG, None)
        self.addCleanup(ui.close)
        for photo, text in [("https://example.invalid/image", "X"), ("fixture", "x" * 1025)]:
            spec = ui.screen("sample_screen")
            rev = revision(spec)
            spec.update(photo=photo, text=text)
            with self.assertRaises(ValueError):
                ui.save("sample_screen", spec, rev)
        self.assertNotIn("photo", ui.screen("sample_screen"))
