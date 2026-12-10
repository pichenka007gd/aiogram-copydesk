import logging

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import InputMediaPhoto, ReplyKeyboardMarkup


async def replace_or_send(bot, chat, mid, was_photo, content, photo=None, *, source=None, replace=False):
    """Return the effective message ID even if Telegram returns True for an edit."""
    data = dict(content)
    send_options = {}
    if source is not None:
        if getattr(source, "business_connection_id", None):
            raise ValueError("Сообщения Telegram Business не поддерживаются")
        if getattr(source, "is_topic_message", False):
            send_options["message_thread_id"] = source.message_thread_id
        if topic := getattr(source, "direct_messages_topic", None):
            send_options["direct_messages_topic_id"] = topic.topic_id
    replace = replace or isinstance(data.get("reply_markup"), ReplyKeyboardMarkup)
    if photo:
        caption = {
            "caption": data.pop("text"),
            "caption_entities": data.pop("entities", None),
            "parse_mode": data.pop("parse_mode", None),
        }
        data.pop("link_preview_options", None)
        if mid and not replace:
            try:
                result = await bot.edit_message_media(
                    chat_id=chat, message_id=mid, media=InputMediaPhoto(media=photo, **caption), **data
                )
            except TelegramBadRequest as exc:
                if "message is not modified" not in exc.message.lower():
                    raise
                result = True
            return mid, result
        result = await bot.send_photo(chat, photo, **send_options, **caption, **data)
    elif mid and not was_photo and not replace:
        try:
            result = await bot.edit_message_text(chat_id=chat, message_id=mid, **data)
        except TelegramBadRequest as exc:
            if "message is not modified" not in exc.message.lower():
                raise
            result = True
        return mid, result
    else:
        result = await bot.send_message(chat, **send_options, **data)
    if mid:
        try:
            await bot.delete_message(chat, mid)
        except TelegramAPIError:
            logging.getLogger(__name__).warning("Old message could not be removed")
            try:
                await bot.edit_message_reply_markup(chat_id=chat, message_id=mid, reply_markup=None)
            except TelegramAPIError:
                logging.getLogger(__name__).warning("Old keyboard could not be retired")
    return result.message_id, result
