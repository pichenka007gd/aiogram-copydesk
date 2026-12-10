import re

from aiogram.types import MessageEntity

KEY = re.compile(r"[a-z][a-z0-9_]{0,39}\Z")
TOKEN = re.compile(r"\{\{|\}\}|\{([a-z][a-z0-9_]*)\}|[{}]")
STYLES = (None, "primary", "success", "danger")


class LengthError(ValueError):
    pass


def units(text):
    return len(text.encode("utf-16-le")) // 2


def expand(text, entities, fields, limit=4096):
    """Map entity boundaries from the template into rendered UTF-16 offsets."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Нужен непустой текст")
    result, offsets = [], {0: 0}
    old = new = pos = 0

    def literal(part):
        nonlocal old, new
        result.append(part)
        for char in part:
            delta = 2 if ord(char) > 0xFFFF else 1
            old += delta
            new += delta
            offsets[old] = new

    for m in TOKEN.finditer(text):
        literal(text[pos : m.start()])
        token, name = m[0], m[1]
        if name is not None and name in fields:
            value = str(fields[name])
        elif token in ("{{", "}}"):
            value = token[0]
        else:
            raise ValueError(f"Неизвестная вставка: {token}")
        result.append(value)
        old += len(token)
        new += units(value)
        offsets[old] = new
        pos = m.end()
    literal(text[pos:])
    rendered = "".join(result)
    if not rendered.strip() or len(rendered) > limit:
        raise LengthError(f"Длина после подстановки: от 1 до {limit}")
    out = []
    for raw in entities:
        entity = MessageEntity.model_validate(raw)
        start, end = entity.offset, entity.offset + entity.length
        if start not in offsets or end not in offsets or end <= start:
            raise ValueError("Не делите вставку или эмодзи форматированием")
        if entity.type == "text_mention":
            raise ValueError("Персональное упоминание нельзя сохранить в шаблоне")
        if entity.type == "custom_emoji" and (
            not entity.custom_emoji_id or offsets[end] - offsets[start] != end - start
        ):
            raise ValueError("Не используйте вставку вместо premium emoji")
        if offsets[end] > offsets[start]:
            out.append(
                entity.model_copy(
                    update={"offset": offsets[start], "length": offsets[end] - offsets[start]}
                )
            )
    return rendered, out
