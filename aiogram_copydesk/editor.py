import asyncio
import logging
import secrets
import subprocess
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)
from aiogram.utils.formatting import Bold, Text, as_list

from .delivery import replace_or_send, retire
from .desk import Conflict, revision
from .template import STYLES

COLORS = ("Стандартный", "Синий", "Зелёный", "Красный")


@dataclass
class Session:
    token: str = field(default_factory=lambda: secrets.token_hex(4))
    panel: int = 0
    preview: int = 0
    page: int = 0
    key: str = ""
    base: str = ""
    draft: dict = field(default_factory=dict)
    slot: str = ""
    mode: str = ""
    target: str = ""
    was_photo: bool = False

    def button(self, text, cmd, style=None):
        return InlineKeyboardButton(text=text, callback_data=f"cd:{self.token}:{cmd}", style=style)

    def pick(self, desk, key):
        self.key = key
        self.draft = desk.screen(key)
        self.base = revision(self.draft)
        self.slot = self.mode = self.target = ""


def relocate(rows, slot, target, where):
    new = [[b for b in row if b != slot] for row in rows]
    new = [row for row in new if row]
    ri = next(i for i, row in enumerate(new) if target in row)
    if where in ("above", "below"):
        new.insert(ri + (where == "below"), [slot])
    else:
        new[ri].insert(new[ri].index(target) + (where == "after"), slot)
    if any(len(row) > 8 for row in new):
        raise ValueError("В одном ряду до 8 кнопок")
    return new


def controls(desk, s):
    b = s.button
    if not s.key:
        keys = list(desk.defaults)
        rows = [
            [b(desk.defaults[k]["title"], f"open:{i}")] for i, k in enumerate(keys) if i // 8 == s.page
        ]
        arrows = ([b("Назад", "prev")] if s.page else []) + (
            [b("Дальше", "next")] if (s.page + 1) * 8 < len(keys) else []
        )
        return Bold("Экраны"), rows + ([arrows] if arrows else []) + [[b("Закрыть", "close")]]
    spec = s.draft
    buttons = spec.get("buttons", {})
    if s.mode == "photo":
        return Text(Bold("Фото"), "\n\nПришлите фотографию в ответ на это сообщение."), (
            [[b("Убрать фото", "remove_photo")]] if spec.get("photo") else []
        ) + [[b("Назад", "back")]]
    if s.mode in ("text", "label"):
        fields = spec.get("fields", {}) if s.mode == "text" or not spec.get("reply") else {}
        heading = "Текст экрана" if s.mode == "text" else f"Название кнопки: {buttons[s.slot]['text']}"
        prompt = "новый текст" if s.mode == "text" else "новое название"
        body = f"Пришлите {prompt} в ответ на это сообщение."
        if fields:
            hints = "\n".join(f"{{{k}}} — {v['description']}" for k, v in fields.items())
            body += "\n\nМожно подставить:\n" + hints
            if len(heading) + 2 + len(body) > 4096:
                heading, body = f"В ответ: {prompt}", hints
        return Text(Bold(heading), "\n\n", body), [[b("Назад", "back")]]
    if s.mode == "color":
        return Bold("Цвет кнопки"), [
            [b(name, f"color:{i}", STYLES[i])] for i, name in enumerate(COLORS)
        ] + [[b("Назад", "back")]]
    if s.mode == "move":
        return Text(Bold("Положение кнопки"), "\n\nНажмите соседнюю кнопку в примере выше."), [
            [b("Назад", "back")]
        ]
    if s.mode == "place":
        return Text(
            Bold("Положение кнопки"), f"\n\nКуда поставить относительно «{buttons[s.target]['text']}»?"
        ), [
            [b("Слева", "move:before"), b("Справа", "move:after")],
            [b("Строкой выше", "move:above"), b("Строкой ниже", "move:below")],
            [b("Назад", "back")],
        ]
    if s.slot:
        btn = buttons[s.slot]
        return Text(Bold(btn["text"]), "\n\n", btn["description"]), [
            [b("Название", "label"), b("Цвет", "palette")]
        ] + ([[b("Переместить", "move")]] if len(buttons) > 1 else []) + [[b("К экрану", "root")]]
    parts = [Bold(spec["title"])]
    if buttons:
        parts.append("Чтобы изменить кнопку, нажмите её в примере выше.")
    if s.key in desk.needs_review:
        parts.append("Пока показывается исходный экран. Сократите текст или подпись кнопки и сохраните.")
    if revision(spec) != s.base:
        parts.append("Есть несохранённые изменения. «Назад» отменит их.")
    return as_list(*parts, sep="\n\n"), [
        [
            b("Изменить текст", "text"),
            b("Заменить фото" if spec.get("photo") else "Добавить фото", "photo"),
        ],
        [b("Сохранить", "save", "success"), b("Назад", "catalog")],
    ]


async def replace(bot, chat, mid, content):
    try:
        await bot.edit_message_text(chat_id=chat, message_id=mid, **content)
    except TelegramBadRequest as exc:
        if "message is not modified" not in exc.message.lower():
            raise


def editor_router(desk, admins):
    router = Router(name="copydesk")
    admins = frozenset(admins)
    sessions = {}
    locks = defaultdict(asyncio.Lock)
    router.message.filter(F.from_user.id.in_(admins))
    router.callback_query.filter(F.from_user.id.in_(admins), F.message.chat.type == "private")

    async def paint(bot, uid, s):
        if s.key:
            spec = s.draft
            preview = desk.render(
                s.key,
                draft=spec,
                preview=True,
                actions={
                    slot: s.button("x", f"pick:{i}").callback_data
                    for i, slot in enumerate(spec.get("buttons", {}))
                },
            )
            if s.mode == "text" and len(spec["text"]) <= (1024 if spec.get("photo") else 4096):
                preview.update(text=spec["text"], entities=spec.get("entities", []))
            preview["link_preview_options"] = LinkPreviewOptions(is_disabled=True)
            old_preview = s.preview
            s.preview, _ = await replace_or_send(
                bot, uid, old_preview, s.was_photo, preview, spec.get("photo")
            )
            s.was_photo = bool(spec.get("photo"))
            if old_preview and old_preview != s.preview:
                await retire(bot, uid, old_preview)
        text, rows = controls(desk, s)
        content = text.as_kwargs()
        if len(content["text"]) > 4096:
            # Only the editor help is abbreviated, never the editable message or its entities.
            plain = content["text"].replace("\n\n", "\n")
            content = {"text": plain if len(plain) <= 4096 else plain[:4095] + "…", "parse_mode": None}
        content["reply_markup"] = InlineKeyboardMarkup(inline_keyboard=rows)
        if s.panel and s.panel >= s.preview:
            await replace(bot, uid, s.panel, content)
        else:
            old = s.panel
            s.panel = (await bot.send_message(uid, **content)).message_id
            if old:
                await retire(bot, uid, old)

    @router.message(Command("edit", "x"))
    async def open_editor(msg: Message, state: FSMContext):
        uid = msg.from_user.id
        async with locks[uid]:
            if await state.get_state():
                return await msg.answer("Сначала завершите текущий ввод")
            s = Session()
            if msg.reply_to_message:
                reply = msg.reply_to_message
                key = (
                    desk.lookup(msg.bot.id, msg.chat.id, reply.message_id)
                    if reply.from_user and reply.from_user.id == msg.bot.id
                    else None
                )
                if not key:
                    return await msg.answer("Для этого сообщения нет шаблона. /edit — список экранов")
                s.pick(desk, key)
                s.page = list(desk.defaults).index(key) // 8
            try:
                await paint(msg.bot, uid, s)
            except TelegramForbiddenError:
                if msg.chat.id == uid:
                    raise
                return await msg.answer("Откройте личку бота и нажмите /start")
            except TelegramBadRequest as exc:
                if msg.chat.id == uid or "chat not found" not in exc.message.lower():
                    raise
                return await msg.answer("Откройте личку бота и нажмите /start")
            sessions[uid] = s

    @router.callback_query(F.data.startswith("cd:"))
    async def press(call: CallbackQuery, state: FSMContext):
        uid = call.from_user.id
        async with locks[uid]:
            s = sessions.get(uid)
            parts = (call.data or "").split(":", 3)
            cmd = parts[2] if len(parts) > 2 else ""
            arg = parts[3] if len(parts) > 3 else ""
            if (
                not s
                or parts[1] != s.token
                or call.message.chat.id != uid
                or call.message.message_id != (s.preview if cmd == "pick" else s.panel)
            ):
                return await call.answer("Панель устарела. Откройте /edit")
            if await state.get_state():
                return await call.answer("Сначала завершите текущий ввод")
            if cmd == "close" and not s.key:
                del sessions[uid]
                await call.answer()
                return await replace(call.bot, uid, s.panel, {"text": "Закрыто", "reply_markup": None})
            if cmd == "open" and not s.key and arg.isdecimal() and int(arg) < len(desk.defaults):
                s.pick(desk, list(desk.defaults)[int(arg)])
                s.preview, s.panel = s.panel, 0
            elif cmd in ("next", "prev") and not s.key:
                s.page = min(
                    (len(desk.defaults) - 1) // 8, max(0, s.page + (1 if cmd == "next" else -1))
                )
            elif not s.key:
                return await call.answer("Откройте экран")
            elif cmd == "catalog":
                catalog = Session(page=s.page, panel=s.panel)
                await call.answer()
                await paint(call.bot, uid, catalog)
                sessions[uid] = catalog
                await retire(call.bot, uid, s.preview)
                return
            elif cmd == "pick" and arg.isdecimal() and int(arg) < len(s.draft.get("buttons", {})):
                slot = list(s.draft["buttons"])[int(arg)]
                if s.mode == "move" and s.slot != slot:
                    s.target, s.mode = slot, "place"
                elif s.mode != "move":
                    s.slot, s.mode = slot, ""
            elif cmd == "root":
                s.slot = s.mode = ""
            elif cmd == "back":
                s.mode = ""
            elif cmd == "text":
                s.slot, s.mode = "", "text"
            elif cmd == "photo":
                s.slot, s.mode = "", "photo"
            elif cmd == "remove_photo" and s.mode == "photo":
                s.draft["photo"] = None
                s.mode = ""
            elif cmd in ("label", "palette", "move") and not arg and s.slot:
                s.mode = "color" if cmd == "palette" else cmd
            elif cmd == "color" and s.mode == "color" and arg in ("0", "1", "2", "3"):
                s.draft["buttons"][s.slot]["style"] = STYLES[int(arg)]
                s.mode = ""
            elif cmd == "move" and s.mode == "place" and arg in ("before", "after", "above", "below"):
                try:
                    s.draft["rows"] = relocate(s.draft["rows"], s.slot, s.target, arg)
                except ValueError as exc:
                    return await call.answer(str(exc))
                s.mode = ""
            elif cmd == "save":
                try:
                    desk.save(s.key, s.draft, s.base)
                except (Conflict, ValueError) as exc:
                    return await call.answer(str(exc)[:180], show_alert=True)
                except (OSError, subprocess.SubprocessError):
                    logging.getLogger(__name__).exception("Cannot save copy")
                    return await call.answer("Не сохранено: проверьте хранилище", show_alert=True)
                s.pick(desk, s.key)
                await call.answer("Сохранено")
                return await paint(call.bot, uid, s)
            else:
                return await call.answer("Действие устарело")
            await call.answer()
            await paint(call.bot, uid, s)

    def is_reply(msg):
        s = sessions.get(msg.from_user.id)
        return bool(
            s
            and s.mode in ("text", "label", "photo")
            and msg.chat.id == msg.from_user.id
            and msg.reply_to_message
            and msg.reply_to_message.message_id == s.panel
        )

    @router.message(is_reply)
    async def receive(msg: Message, state: FSMContext):
        uid = msg.from_user.id
        async with locks[uid]:
            if not is_reply(msg) or await state.get_state():
                return await msg.answer("Ввод больше не активен")
            s = sessions[uid]
            if s.mode == "photo" and not msg.photo:
                return await msg.answer("Пришлите как фото, не файлом")
            if s.mode != "photo" and not msg.text:
                return await msg.answer("Нужен текст")
            candidate = deepcopy(s.draft)
            if s.mode == "photo":
                candidate["photo"] = msg.photo[-1].file_id
            elif s.mode == "text":
                candidate["text"] = msg.text
                candidate["entities"] = [
                    e.model_dump(mode="json", exclude_none=True) for e in msg.entities or []
                ]
            else:
                candidate["buttons"][s.slot]["text"] = msg.text
            try:
                desk.validate(s.key, candidate, check_bounds=s.key not in desk.needs_review)
            except ValueError as exc:
                return await msg.answer(str(exc)[:200], parse_mode=None)
            previous, mode = s.draft, s.mode
            s.draft, s.mode = candidate, ""
            try:
                await paint(msg.bot, uid, s)
            except TelegramBadRequest:
                s.draft, s.mode = previous, mode
                await msg.answer("Telegram не принял форматирование. Проверьте текст или premium emoji")

    return router
