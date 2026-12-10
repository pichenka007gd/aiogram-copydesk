import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import time
from copy import deepcopy
from pathlib import Path

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from .delivery import replace_or_send
from .template import KEY, STYLES, expand


class Conflict(ValueError):
    pass


def encode(value):
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def revision(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def git(folder, *args):
    return subprocess.run(
        [
            "git",
            "-C",
            folder,
            "-c",
            "user.name=Copydesk",
            "-c",
            "user.email=copydesk@localhost",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        check=True,
        capture_output=True,
        timeout=10,
    ).stdout


def atomic(path, content):
    temp = path.with_suffix(".new")
    with temp.open("w", encoding="utf-8") as file:
        file.write(content)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temp, path)


class Copydesk:
    """One bot process per state directory. None uses volatile storage for tests."""

    def __init__(self, catalog, state_dir, *, globals_provider=dict):
        self.defaults = (
            json.loads(Path(catalog).read_text(encoding="utf-8"))
            if isinstance(catalog, (str, Path))
            else deepcopy(catalog)
        )
        self.globals_provider = globals_provider
        self.folder = None
        self.edits = {}
        if state_dir is not None:
            root = Path(state_dir)
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.folder = root / "history"
            self.folder.mkdir(mode=0o700, exist_ok=True)
            git(self.folder, "init", "-q", "-b", "main")
            if not git(self.folder, "rev-list", "--all", "-1").strip():
                if (self.folder / "screens.json").exists() and json.loads(
                    (self.folder / "screens.json").read_text()
                ) != {}:
                    raise ValueError("Найдены правки без истории Git. Восстановите репозиторий из копии")
                self._write({}, "Start content history")
            # HEAD is the commit boundary, even after a power loss between replace and commit.
            raw = git(self.folder, "show", "HEAD:screens.json").decode()
            self.edits = json.loads(raw)
            if (
                not (self.folder / "screens.json").exists()
                or (self.folder / "screens.json").read_text() != raw
            ):
                atomic(self.folder / "screens.json", raw)
        if not self.defaults or any(not KEY.fullmatch(k) for k in self.defaults):
            raise ValueError("Ключи экранов: строчные буквы, цифры и подчёркивания")
        for key in self.defaults:
            self.validate(key, self.screen(key))
        self.reply_labels = self._reply_map()
        self.index = sqlite3.connect(
            Path(state_dir) / "index.sqlite3" if state_dir is not None else ":memory:"
        )
        self.index.execute(
            "CREATE TABLE IF NOT EXISTS sent(bot INTEGER, chat INTEGER, msg INTEGER, screen TEXT, ts INTEGER, PRIMARY KEY(bot,chat,msg))"
        )
        self.index.execute("CREATE INDEX IF NOT EXISTS sent_expiry ON sent(ts)")
        self.next_cleanup = 0

    def close(self):
        self.index.close()

    def _write(self, edits, message):
        path = self.folder / "screens.json"
        previous = path.read_text() if path.exists() else None
        atomic(path, encode(edits))
        try:
            git(self.folder, "add", "--", "screens.json")
            git(self.folder, "commit", "-qm", message, "--", "screens.json")
        except (OSError, subprocess.SubprocessError):
            if previous is not None:
                atomic(path, previous)
            else:
                path.unlink(missing_ok=True)
            raise

    def screen(self, key):
        spec = deepcopy(self.defaults[key])
        changes = self.edits.get(key, {})
        for prop in ("text", "entities", "rows", "photo"):
            if prop in changes:
                spec[prop] = deepcopy(changes[prop])
        for button, props in changes.get("buttons", {}).items():
            spec["buttons"][button].update(deepcopy(props))
        return spec

    def examples(self, spec):
        return {k: v["example"] for k, v in spec.get("fields", {}).items()}

    def validate(self, key, spec):
        if (
            not isinstance(spec.get("title"), str)
            or not spec["title"].strip()
            or len(spec["title"]) > 64
        ):
            raise ValueError(f"Задайте название экрана {key} (1–64 символа)")
        fields = self.examples(spec)
        for name, metadata in spec.get("fields", {}).items():
            if "max_length" in metadata:
                maximum = metadata["max_length"]
                if type(maximum) is not int or not len(str(fields[name])) <= maximum <= 4096:
                    raise ValueError(f"Некорректный max_length: {name}")
                fields[name] = "x" * maximum
        if any(not KEY.fullmatch(k) for k in fields):
            raise ValueError("Неверное имя вставки")
        photo = spec.get("photo")
        if photo is not None and (
            not isinstance(photo, str)
            or not photo
            or not all(c.isascii() and (c.isalnum() or c in "-_") for c in photo)
        ):
            raise ValueError("Нужна фотография, отправленная в Telegram")
        expand(spec["text"], spec.get("entities", []), fields, 1024 if photo else 4096)
        buttons = spec.get("buttons", {})
        layout = spec.get("rows", [])
        if (
            sorted(b for row in layout for b in row) != sorted(buttons)
            or any(not row or len(row) > 8 for row in layout)
            or len(buttons) > 100
        ):
            raise ValueError("Каждая кнопка нужна один раз, до 8 в ряду")
        for slot, button in buttons.items():
            if (
                not KEY.fullmatch(slot)
                or not button.get("description")
                or button.get("style") not in STYLES
            ):
                raise ValueError(f"Неверная кнопка: {slot}")
            label, _ = expand(button["text"], [], {} if spec.get("reply") else fields, 64)
            if spec.get("reply") and (label.startswith("/") or label != button["text"]):
                raise ValueError("В нижнем меню нельзя использовать команду или вставку")

    def _reply_map(self, changed=None, candidate=None):
        labels = {}
        for key, base in self.defaults.items():
            if not base.get("reply"):
                continue
            spec = candidate if key == changed else self.screen(key)
            for slot, button in base["buttons"].items():
                past = self.edits.get(key, {}).get("aliases", {}).get(slot, [])
                for label in [
                    button["text"],
                    *button.get("aliases", []),
                    *past,
                    self.screen(key)["buttons"][slot]["text"],
                    spec["buttons"][slot]["text"],
                ]:
                    if labels.setdefault(label, slot) != slot:
                        raise ValueError(f"Подпись уже занята: {label}")
        return labels

    def reply_action(self, text):
        return self.reply_labels.get(text)

    def save(self, key, draft, base_revision):
        current = self.screen(key)
        if revision(current) != base_revision:
            raise Conflict("Экран уже изменён. Откройте его заново")
        if current == draft:
            return
        self.validate(key, draft)
        labels = self._reply_map(key, draft)
        default = self.defaults[key]
        patch = {
            p: draft[p]
            for p in ("text", "entities", "rows", "photo")
            if draft.get(p) != default.get(p) and p in draft
        }
        if "text" in patch or "entities" in patch:
            patch.update(text=draft["text"], entities=draft.get("entities", []))
        buttons = {}
        for slot, btn in draft.get("buttons", {}).items():
            diff = {
                p: btn.get(p) for p in ("text", "style") if default["buttons"][slot].get(p) != btn.get(p)
            }
            if diff:
                buttons[slot] = diff
        if buttons:
            patch["buttons"] = buttons
        if default.get("reply"):
            patch["aliases"] = {
                slot: sorted(k for k, v in labels.items() if v == slot) for slot in default["buttons"]
            }
        edits = self.edits | {str(key): patch}
        if self.folder and edits != self.edits:
            self._write(edits, f"Edit {key}")
        self.edits = deepcopy(edits)
        self.reply_labels = labels

    def render(self, key, *, fields=None, actions=None, draft=None, preview=False):
        spec = draft if draft is not None else self.screen(key)
        examples = self.examples(spec)
        values = (
            (examples | dict(fields or {}))
            if preview
            else {
                k: v
                for k, v in (dict(self.globals_provider()) | dict(fields or {})).items()
                if k in examples
            }
        )
        text, entities = expand(
            spec["text"], spec.get("entities", []), values, 1024 if spec.get("photo") else 4096
        )
        markup = self.keyboard(key, fields=values, actions=actions, draft=spec, preview=preview)
        return {"text": text, "entities": entities, "parse_mode": None, "reply_markup": markup}

    def keyboard(self, key, *, fields=None, actions=None, draft=None, preview=False):
        spec = draft if draft is not None else self.screen(key)
        values = fields or {}
        rows = []
        actions = actions or {}
        if set(actions) - spec.get("buttons", {}).keys():
            raise ValueError("Неизвестный ID кнопки")
        for row in spec.get("rows", []):
            rendered = []
            for slot in row:
                btn = spec["buttons"][slot]
                action = actions.get(slot)
                if action is None and not spec.get("reply"):
                    continue
                label, _ = expand(btn["text"], [], values, 64)
                if spec.get("reply") and not preview:
                    rendered.append(KeyboardButton(text=label, style=btn.get("style")))
                elif isinstance(action, InlineKeyboardButton):
                    if action.pay or action.callback_game:
                        raise ValueError("Счета и игры вне редактора")
                    rendered.append(action.model_copy(update={"text": label, "style": btn.get("style")}))
                else:
                    data = action if isinstance(action, str) else action.pack()
                    if not 1 <= len(data.encode()) <= 64:
                        raise ValueError("callback_data: от 1 до 64 байт")
                    rendered.append(
                        InlineKeyboardButton(text=label, style=btn.get("style"), callback_data=data)
                    )
            if rendered:
                rows.append(rendered)
        markup = (
            (
                ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)
                if spec.get("reply") and not preview
                else InlineKeyboardMarkup(inline_keyboard=rows)
            )
            if rows
            else None
        )
        return markup

    def track(self, bot, chat, msg, key):
        ts = int(time.time())
        with self.index:
            if ts >= self.next_cleanup:
                self.index.execute("DELETE FROM sent WHERE ts<?", (ts - 30 * 86400,))
                self.next_cleanup = ts + 86400
            if key is None:
                self.index.execute("DELETE FROM sent WHERE bot=? AND chat=? AND msg=?", (bot, chat, msg))
            else:
                self.index.execute(
                    "INSERT OR REPLACE INTO sent VALUES (?,?,?,?,?)", (bot, chat, msg, key, ts)
                )

    def lookup(self, bot, chat, msg):
        result = self.index.execute(
            "SELECT screen FROM sent WHERE bot=? AND chat=? AND msg=? AND ts>=?",
            (bot, chat, msg, int(time.time()) - 30 * 86400),
        ).fetchone()
        return result[0] if result and result[0] in self.defaults else None

    def _begin_edit(self, msg):
        try:
            previous = self.lookup(msg.bot.id, msg.chat.id, msg.message_id)
            if previous:
                self.track(msg.bot.id, msg.chat.id, msg.message_id, None)
            return msg.message_id, bool(previous and self.defaults[previous].get("reply"))
        except sqlite3.Error:
            # Never display a different screen under an ID that may still resolve to the old one.
            logging.getLogger(__name__).exception("Index unavailable; sending a separate message")
            return None, False

    async def deliver(self, msg, key, *, edit=False, fields=None, actions=None, markup=None):
        content = self.render(key, fields=fields, actions=actions)
        if markup is not None:
            content["reply_markup"] = markup(content["reply_markup"])
        edit_id, must_replace = self._begin_edit(msg) if edit else (None, False)
        mid, result = await replace_or_send(
            msg.bot,
            msg.chat.id,
            edit_id,
            bool(msg.photo),
            content,
            self.screen(key).get("photo"),
            source=msg,
            replace=must_replace,
        )
        try:
            self.track(msg.bot.id, msg.chat.id, mid, key)
        except sqlite3.Error:
            logging.getLogger(__name__).exception("Message delivered; /edit index unavailable")
        return result

    async def send(self, msg, key, **options):
        return await self.deliver(msg, key, **options)

    async def edit(self, msg, key, **options):
        return await self.deliver(msg, key, edit=True, **options)

    async def leave(self, msg, text, **options):
        """Replace an editable screen with a host-owned, non-editable one."""
        edit_id, must_replace = self._begin_edit(msg)
        _, result = await replace_or_send(
            msg.bot,
            msg.chat.id,
            edit_id,
            bool(msg.photo),
            dict(text=text, **options),
            source=msg,
            replace=must_replace,
        )
        return result
