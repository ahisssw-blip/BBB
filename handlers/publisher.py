"""Owner-only channel publishing with a simple, raw-content workflow."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import asyncio
import datetime
from html import escape
from typing import Any

from telegram import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    MessageEntity,
    Update,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from config import OWNER_ID
from database import (
    db_get_managed_post,
    db_get_publisher_channels,
    db_get_publisher_template,
    db_get_publisher_templates,
    db_get_post_reaction_counts,
    db_get_post_reaction_log,
    db_upsert_user,
    db_set_post_reaction,
    db_set_publisher_template,
    db_toggle_publisher_channel,
    db_toggle_publisher_template,
    db_upsert_managed_post,
    db_upsert_publisher_channel,
)

logger = logging.getLogger(__name__)

MENU, WAIT_CHANNEL, CHOOSE_CHANNEL, OPTIONS, WAIT_TEXT, WAIT_MEDIA, WAIT_BUTTON = range(7)
REACTION_MENU = 7
TEMPLATE_MENU, TEMPLATE_EDITOR, TEMPLATE_REACTIONS, TEMPLATE_WAIT_LINK = range(8, 12)
EDIT_POST_WAIT_LINK, EDIT_POST_MENU, EDIT_POST_REACTIONS, EDIT_POST_WAIT_BUTTON = range(12, 16)
WAIT_COPY_BUTTON = 16
TEMPLATE_WAIT_COPY = 17
WAIT_FANS_LINK = 18

CANCEL = "pub:cancel"
REACTIONS = {
    "thumbs_up": "👍",
    "heart": "❤️",
    "fire": "🔥",
    "clap": "👏",
    "heart_eyes": "😍",
    "laugh": "😂",
    "sad": "😢",
}
REACTION_CHOICES = REACTIONS.copy()


def _is_owner(update: Update) -> bool:
    user = update.effective_user
    return bool(user and OWNER_ID and user.id == OWNER_ID)


def _cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔙 إلغاء", callback_data="pub:back")]])


def _edit_post_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔙 صفحة إنشاء منشور", callback_data="pub:create_post_page")]]
    )


def _menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➕ إضافة قناة نشر", callback_data="pub:add_channel"),
                InlineKeyboardButton("📡 قنوات النشر", callback_data="pub:channels"),
            ],
            [InlineKeyboardButton("🧩 قوالب النشر لكل قناة", callback_data="pub:templates")],
            [InlineKeyboardButton("🔙 لوحة التحكم", callback_data="pub:admin_back")],
        ]
    )


def _post_publish_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📝 اختيار قناة لمنشور جديد", callback_data="pub:after_new")],
            [InlineKeyboardButton("🧩 قوالب النشر لكل قناة", callback_data="pub:templates")],
            [InlineKeyboardButton("🔙 العودة إلى لوحة التحكم", callback_data="pub:after_admin")],
        ]
    )


def _create_post_page_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📡 اختيار قناة", callback_data="pub:show_channels")],
            [InlineKeyboardButton("🧩 قوالب النشر لكل قناة", callback_data="pub:templates")],
            [InlineKeyboardButton("💖 سجل المعجبين", callback_data="pub:fans:0")],
            [InlineKeyboardButton("🔎 معجبو منشور عبر الرابط", callback_data="pub:fans_post")],
            [InlineKeyboardButton("✏️ تعديل منشور", callback_data="pub:edit_post")],
            [InlineKeyboardButton("🔙 لوحة التحكم", callback_data="pub:admin_back")],
        ]
    )


def _eligible_channels() -> list[Any]:
    return [
        channel
        for channel in db_get_publisher_channels()
        if channel["enabled"] and channel["can_post"]
    ]


def _channels_keyboard(channels: list[Any], select: bool = False) -> InlineKeyboardMarkup:
    rows = []
    for channel in channels:
        title = str(channel["title"] or channel["chat_id"])
        if select:
            label = f"اختيار · {title[:42]}"
            data = f"pub:channel:{channel['chat_id']}"
        else:
            status = "مفعّلة" if channel["enabled"] else "متوقفة"
            label = f"{'تعطيل' if channel['enabled'] else 'تفعيل'} · {status} · {title[:30]}"
            data = f"pub:toggle:{channel['chat_id']}"
        rows.append([InlineKeyboardButton(label, callback_data=data)])
    rows.append(
        [
            InlineKeyboardButton(
                "🔙 صفحة إنشاء منشور" if select else "🔙 رجوع",
                callback_data="pub:create_post_page" if select else "pub:back",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def _draft(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    return context.user_data.setdefault(
        "publisher_draft",
        {
            "chat_id": None,
            "text": "",
            "text_entities": [],
            "media": [],
            "blur": False,
            "disable_preview": False,
            "buttons": [],
            "copy_button": None,
            "reaction_keys": [],
        },
    )


def _template_from_row(context: ContextTypes.DEFAULT_TYPE, row: Any) -> dict[str, Any]:
    try:
        reaction_keys = json.loads(row["reaction_keys_json"] or "[]")
    except (TypeError, json.JSONDecodeError):
        reaction_keys = []
    if not isinstance(reaction_keys, list):
        reaction_keys = []
    template = {
        "chat_id": int(row["chat_id"]),
        "enabled": bool(row["template_enabled"]),
        "reaction_keys": [key for key in reaction_keys if key in REACTIONS][:2],
        "link_text": str(row["link_text"] or ""),
        "link_url": str(row["link_url"] or ""),
        "copy_label": str(row["copy_label"] or ""),
        "copy_text": str(row["copy_text"] or ""),
    }
    context.user_data["publisher_template_draft"] = template
    return template


def _template(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    return context.user_data.setdefault(
        "publisher_template_draft",
        {
            "chat_id": None,
            "enabled": False,
            "reaction_keys": [],
            "link_text": "",
            "link_url": "",
            "copy_label": "",
            "copy_text": "",
        },
    )


def _template_channels_keyboard() -> InlineKeyboardMarkup:
    rows = []
    for channel in db_get_publisher_templates():
        title = str(channel["title"] or channel["chat_id"])
        status = "مفعّل" if channel["template_enabled"] else "متوقف"
        rows.append(
            [
                InlineKeyboardButton(
                    f"{title[:38]} · القالب {status}",
                    callback_data=f"pub:template:{channel['chat_id']}",
                )
            ]
        )
    rows.append([InlineKeyboardButton("🔙 صفحة إنشاء منشور", callback_data="pub:create_post_page")])
    return InlineKeyboardMarkup(rows)


def _template_editor_keyboard(template: dict[str, Any]) -> InlineKeyboardMarkup:
    reactions = "، ".join(REACTIONS[key] for key in template["reaction_keys"]) or "غير محددين"
    link = template["link_text"] or "غير مضاف"
    copy_label = template["copy_label"] or "غير مضاف"
    toggle = "⏸ إيقاف القالب" if template["enabled"] else "▶️ تشغيل القالب"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"التفاعلات: {reactions}", callback_data="pub:template_reactions"
                )
            ],
            [
                InlineKeyboardButton(
                    f"زر الرابط: {link[:36]}", callback_data="pub:template_link"
                )
            ],
            [
                InlineKeyboardButton(
                    f"زر النص القابل للنسخ: {copy_label[:28]}",
                    callback_data="pub:template_copy",
                )
            ],
            [InlineKeyboardButton(toggle, callback_data="pub:template_toggle")],
            [InlineKeyboardButton("🔙 قوالب القنوات", callback_data="pub:templates")],
        ]
    )


def _template_reaction_keyboard(template: dict[str, Any]) -> InlineKeyboardMarkup:
    rows = []
    choices = list(REACTION_CHOICES.items())
    for start in range(0, len(choices), 4):
        rows.append(
            [
                InlineKeyboardButton(
                    ("✅ " if key in template["reaction_keys"] else "▫️ ") + emoji,
                    callback_data=f"pub:template_reaction:{key}",
                )
                for key, emoji in choices[start : start + 4]
            ]
        )
    rows.append([InlineKeyboardButton("🔙 رجوع للقالب", callback_data="pub:template_editor")])
    return InlineKeyboardMarkup(rows)


def _parse_post_link(raw: str) -> tuple[int | str, int]:
    value = raw.strip().split()[0] if raw.strip() else ""
    match = re.match(
        r"^https?://(?:t\.me|telegram\.me)/(?:c/(\d+)/|([A-Za-z0-9_]+)/)(\d+)(?:\?.*)?$",
        value,
        re.I,
    )
    if not match:
        raise ValueError("أرسل رابط منشور صحيحًا من القناة مثل: https://t.me/channel/123")
    private_id, username, message_id = match.groups()
    chat_ref: int | str = int(f"-100{private_id}") if private_id else "@" + username
    return chat_ref, int(message_id)


def _edit_post(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    return context.user_data.setdefault(
        "publisher_edit_post",
        {"chat_id": None, "message_id": None, "buttons": [], "reaction_keys": []},
    )


def _edit_post_keyboard(post: dict[str, Any]) -> InlineKeyboardMarkup:
    link_count = sum(len(row) for row in post["buttons"])
    reaction_count = len(post["reaction_keys"])
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"✏️ تعديل زر الرابط ({link_count})", callback_data="pub:edit_link")],
            [InlineKeyboardButton("🗑 حذف زر الرابط", callback_data="pub:delete_link")],
            [InlineKeyboardButton(f"✏️ تعديل التفاعلات ({reaction_count})", callback_data="pub:edit_reactions")],
            [InlineKeyboardButton("🗑 حذف أزرار التفاعلات", callback_data="pub:delete_reactions")],
            [InlineKeyboardButton("🔙 صفحة إنشاء منشور", callback_data="pub:create_post_page")],
        ]
    )


def _edit_reactions_keyboard(post: dict[str, Any]) -> InlineKeyboardMarkup:
    rows = []
    choices = list(REACTION_CHOICES.items())
    for start in range(0, len(choices), 4):
        rows.append(
            [
                InlineKeyboardButton(
                    ("✅ " if key in post["reaction_keys"] else "▫️ ") + emoji,
                    callback_data=f"pub:edit_reaction:{key}",
                )
                for key, emoji in choices[start : start + 4]
            ]
        )
    rows.append([InlineKeyboardButton("🔙 رجوع للمنشور", callback_data="pub:edit_menu")])
    return InlineKeyboardMarkup(rows)


def _persist_template(template: dict[str, Any]) -> None:
    db_set_publisher_template(
        int(template["chat_id"]),
        bool(template["enabled"]),
        json.dumps(template["reaction_keys"][:2], ensure_ascii=False),
        template["link_text"],
        template["link_url"],
        template["copy_text"],
        template["copy_label"],
    )


def _options_keyboard(draft: dict[str, Any]) -> InlineKeyboardMarkup:
    text_state = "✅ النص مضاف" if draft["text"] else "➕ إضافة نص"
    media_count = len(draft["media"])
    media_state = f"✅ المحتوى ({media_count})" if media_count else "➕ إضافة محتوى"
    blur = "✅ تشويش المحتوى" if draft["blur"] else "▫️ تشويش المحتوى"
    preview = "✅ إلغاء معاينة الروابط" if draft["disable_preview"] else "▫️ معاينة الروابط"
    reactions = "✅ أزرار التفاعلات" if draft["reaction_keys"] else "➕ أزرار التفاعلات"
    link = "✅ زر رابط مضاف" if draft["buttons"] else "➕ إضافة زر رابط"
    copy_button = draft.get("copy_button")
    copy_state = (
        f"✅ زر قابل للنسخ: {copy_button['label'][:24]}"
        if copy_button
        else "➕ إضافة زر نص قابل للنسخ"
    )
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(text_state, callback_data="pub:add_text")],
            [InlineKeyboardButton(media_state, callback_data="pub:add_media")],
            [
                InlineKeyboardButton(blur, callback_data="pub:toggle_blur"),
                InlineKeyboardButton(preview, callback_data="pub:toggle_preview"),
            ],
            [
                InlineKeyboardButton(reactions, callback_data="pub:reaction_menu"),
                InlineKeyboardButton(link, callback_data="pub:add_button"),
            ],
            [InlineKeyboardButton(copy_state, callback_data="pub:add_copy_button")],
            [InlineKeyboardButton("👁 معاينة الملخص", callback_data="pub:preview")],
            [InlineKeyboardButton("🚀 نشر المنشور", callback_data="pub:publish")],
            [InlineKeyboardButton("🔙 اختيار قناة أخرى", callback_data="pub:choose_channel")],
        ]
    )


def _reaction_keyboard(draft: dict[str, Any]) -> InlineKeyboardMarkup:
    keys = draft["reaction_keys"]
    rows = []
    choices = list(REACTION_CHOICES.items())
    for start in range(0, len(choices), 4):
        rows.append(
            [
                InlineKeyboardButton(
                    ("✅ " if key in keys else "▫️ ") + emoji,
                    callback_data=f"pub:reaction:{key}",
                )
                for key, emoji in choices[start : start + 4]
            ]
        )
    rows.append(
        [
            InlineKeyboardButton("تحديد الكل", callback_data="pub:reaction_all"),
            InlineKeyboardButton("مسح", callback_data="pub:reaction_clear"),
        ]
    )
    rows.append([InlineKeyboardButton("🔙 رجوع للخيارات", callback_data="pub:options")])
    return InlineKeyboardMarkup(rows)


def _serialized_entities(entities: list[MessageEntity] | None) -> list[dict[str, Any]]:
    return [entity.to_dict() for entity in (entities or [])]


def _restored_entities(raw: list[dict[str, Any]], bot: Any) -> list[MessageEntity] | None:
    return [entity for item in raw if (entity := MessageEntity.de_json(item, bot))] or None


def _fans_keyboard(
    offset: int,
    total: int,
    page_size: int = 10,
) -> InlineKeyboardMarkup:
    rows = []
    if offset > 0:
        rows.append([InlineKeyboardButton("⬅️ السابق", callback_data=f"pub:fans:{max(0, offset-page_size)}")])
    if offset + page_size < total:
        rows.append([InlineKeyboardButton("التالي ➡️", callback_data=f"pub:fans:{offset+page_size}")])
    rows.append([InlineKeyboardButton("🔙 صفحة إنشاء منشور", callback_data="pub:create_post_page")])
    return InlineKeyboardMarkup(rows)


def _post_fans_keyboard(
    chat_id: int,
    message_id: int,
    offset: int,
    total: int,
    page_size: int = 10,
) -> InlineKeyboardMarkup:
    rows = []
    if offset > 0:
        rows.append(
            [InlineKeyboardButton("⬅️ السابق", callback_data=f"pub:fanspost:{chat_id}:{message_id}:{max(0, offset-page_size)}")]
        )
    if offset + page_size < total:
        rows.append(
            [InlineKeyboardButton("التالي ➡️", callback_data=f"pub:fanspost:{chat_id}:{message_id}:{offset+page_size}")]
        )
    rows.append([InlineKeyboardButton("🔙 صفحة إنشاء منشور", callback_data="pub:create_post_page")])
    return InlineKeyboardMarkup(rows)


def _format_reaction_time(value: str) -> str:
    try:
        timestamp = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=datetime.timezone.utc)
        timezone = datetime.timezone(datetime.timedelta(hours=3))
        return timestamp.astimezone(timezone).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return "وقت غير معروف"


def _format_copyable_phone(value: str) -> str:
    """Render Syrian phone numbers as separately copyable international/local forms."""
    raw = str(value or "").strip()
    digits = "".join(char for char in raw if char.isdigit())
    if digits.startswith("00963"):
        digits = digits[2:]
    if digits.startswith("+963"):
        digits = digits[1:]
    if digits.startswith("963"):
        national = digits[3:]
        international = "+963" + national
        local = "0" + national
    elif digits.startswith("0"):
        national = digits[1:]
        international = "+963" + national
        local = "0" + national
    else:
        international = "+963" + digits
        local = "0" + digits
    return f"<code>{escape(international)}</code> | <code>{escape(local)}</code>"


def _render_post_fans(rows: list[Any], total: int, message_id: int) -> str:
    if not rows:
        return f"💖 معجبو المنشور {message_id}\n\nلا توجد تفاعلات مسجلة لهذا المنشور."
    cards = []
    for row in rows:
        name = escape(" ".join(part for part in (row["first_name"], row["last_name"]) if part).strip())
        username = f"@{escape(row['username'])}" if row["username"] else "غير متوفر"
        phone = f"\nرقم الهاتف: {_format_copyable_phone(row['phone'])}" if row["phone"] else ""
        title = escape(row["channel_title"] or str(row["chat_id"]))
        emoji = REACTIONS.get(row["reaction"], row["reaction"])
        cards.append(
            f"المستخدم: {emoji} {name or 'اسم غير متوفر'}\n"
            f"🕒الوقت: {_format_reaction_time(row['updated_at'])}\n"
            f"معرّف تلغرام: <code>{row['user_id']}</code>{phone}\n"
            f"القناة: {title}"
        )
    return f"💖 معجبو المنشور {message_id} — {total} تفاعل\n\n" + "\n\n".join(cards)


def _parse_url_buttons(raw: str) -> list[list[dict[str, str]]]:
    if not raw.strip() or raw.strip().lower() in {"لا", "بدون", "حذف", "none", "remove"}:
        return []
    rows: list[list[dict[str, str]]] = []
    for line in raw.splitlines():
        row = []
        for item in line.split(";"):
            if " - " not in item:
                raise ValueError("اكتب الزر بهذه الصيغة: اسم الزر - https://example.com")
            label, url = (part.strip() for part in item.split(" - ", 1))
            if not label or len(label) > 64 or not re.match(r"^(https?://|tg://)", url, re.I):
                raise ValueError("الرابط يجب أن يبدأ بـ https:// أو http:// أو tg://")
            row.append({"text": label, "url": url})
        if row:
            if len(row) > 8:
                raise ValueError("الحد الأقصى 8 أزرار في الصف الواحد.")
            rows.append(row)
    if len(rows) > 8:
        raise ValueError("الحد الأقصى 8 صفوف للأزرار.")
    return rows


def _parse_copy_button(raw: str) -> dict[str, str] | None:
    value = raw.strip()
    if value.lower() in {"لا", "بدون", "حذف", "none", "remove"}:
        return None
    if " - " not in value:
        raise ValueError("اكتب الزر بهذه الصيغة: اسم الزر - النص أو الكود الذي سيُنسخ")
    label, text = (part.strip() for part in value.split(" - ", 1))
    if not label or not text:
        raise ValueError("يجب إدخال اسم الزر والنص الذي سيُنسخ.")
    if len(label) > 64:
        raise ValueError("اسم الزر يجب ألا يتجاوز 64 حرفًا.")
    if len(text) > 256:
        raise ValueError("النص القابل للنسخ يجب ألا يتجاوز 256 حرفًا.")
    return {"label": label, "text": text}


def _keyboard_from_data(
    rows: list[list[dict[str, str]]],
    reaction_counts: dict[str, int] | None = None,
    reaction_keys: list[str] | None = None,
    copy_button: dict[str, str] | None = None,
) -> InlineKeyboardMarkup | None:
    keyboard = [
        [InlineKeyboardButton(button["text"], url=button["url"]) for button in row] for row in rows
    ]
    if copy_button and copy_button.get("label") and copy_button.get("text"):
        keyboard.append(
            [
                InlineKeyboardButton(
                    copy_button["label"],
                    copy_text=CopyTextButton(text=copy_button["text"]),
                )
            ]
        )
    if reaction_counts is not None and reaction_keys:
        keyboard.append(
            [
                InlineKeyboardButton(
                    f"{REACTIONS[key]} {reaction_counts.get(key, 0)}",
                    callback_data=f"pr:{key}",
                )
                for key in (reaction_keys or REACTIONS)
                if key in REACTIONS
            ]
        )
    return InlineKeyboardMarkup(keyboard) if keyboard else None


async def _safe_edit(
    query,
    text: str,
    markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = None,
) -> None:
    try:
        kwargs = {"reply_markup": markup}
        if parse_mode:
            kwargs["parse_mode"] = parse_mode
        await query.edit_message_text(text, **kwargs)
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def _refresh_rights(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> tuple[bool, str]:
    chat = await context.bot.get_chat(chat_id)
    me = await context.bot.get_me()
    member = await context.bot.get_chat_member(chat_id, me.id)
    status = getattr(member, "status", "")
    can_post = status == "creator" or (
        status == "administrator" and bool(getattr(member, "can_post_messages", False))
    )
    return can_post, str(chat.title or chat_id)


async def start_publisher(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_owner(update):
        if update.callback_query:
            await update.callback_query.answer("هذه الميزة مخصصة لمالك البوت فقط.", show_alert=True)
        return ConversationHandler.END
    await update.callback_query.answer()
    await _safe_edit(update.callback_query, "إدارة قنوات النشر:", _menu_keyboard())
    return MENU


async def start_new_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_owner(update):
        await update.callback_query.answer("هذه الميزة مخصصة لمالك البوت فقط.", show_alert=True)
        return ConversationHandler.END
    context.user_data.pop("publisher_draft", None)
    channels = _eligible_channels()
    await update.callback_query.answer()
    if not channels:
        await _safe_edit(
            update.callback_query,
            "لا توجد قناة نشر مفعّلة. أضف قناة أولًا من إدارة قنوات النشر.",
            _menu_keyboard(),
        )
        return MENU
    await _safe_edit(
        update.callback_query,
        "إنشاء منشور جديد — اختر الإجراء المطلوب:",
        _create_post_page_keyboard(),
    )
    return CHOOSE_CHANNEL


async def return_to_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_owner(update):
        await update.callback_query.answer("هذه الميزة مخصصة لمالك البوت فقط.", show_alert=True)
        return ConversationHandler.END
    from handlers.admin import edit_admin_panel_message

    await update.callback_query.answer()
    await edit_admin_panel_message(update.callback_query, update.effective_user.id)
    context.user_data.pop("publisher_draft", None)
    return ConversationHandler.END


async def _cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("publisher_draft", None)
    context.user_data.pop("publisher_edit_post", None)
    context.user_data.pop("publisher_template_draft", None)
    context.user_data.pop("publisher_media_message_id", None)
    context.user_data.pop("publisher_prompt_message_id", None)
    if update.callback_query:
        await update.callback_query.answer("تم الإلغاء.")
        await _safe_edit(update.callback_query, "تم إلغاء إنشاء المنشور.", _menu_keyboard())
    return MENU


async def _delete_input(message: Message | None) -> None:
    if message is None:
        return
    try:
        await message.delete()
    except TelegramError:
        logger.debug("Could not delete publisher input message", exc_info=True)


async def _show_prompt_result(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    markup: InlineKeyboardMarkup,
    parse_mode: str | None = None,
) -> None:
    prompt_id = context.user_data.pop("publisher_prompt_message_id", None)
    if prompt_id and update.effective_chat:
        try:
            kwargs = {"chat_id": update.effective_chat.id, "message_id": int(prompt_id), "text": text, "reply_markup": markup}
            if parse_mode:
                kwargs["parse_mode"] = parse_mode
            await context.bot.edit_message_text(
                **kwargs,
            )
            return
        except TelegramError:
            logger.debug("Could not update publisher prompt", exc_info=True)
    if update.effective_chat:
        kwargs = {
            "chat_id": update.effective_chat.id,
            "text": text,
            "reply_markup": markup,
        }
        if parse_mode:
            kwargs["parse_mode"] = parse_mode
        await context.bot.send_message(
            **kwargs,
        )


async def _save_edited_post(context: ContextTypes.DEFAULT_TYPE, post: dict[str, Any]) -> None:
    record = db_get_managed_post(int(post["chat_id"]), int(post["message_id"]))
    if record is None:
        raise ValueError("managed post not found")
    counts = db_get_post_reaction_counts(int(post["chat_id"]), int(post["message_id"]))
    markup = _keyboard_from_data(post["buttons"], counts, post["reaction_keys"])
    await context.bot.edit_message_reply_markup(
        chat_id=int(post["chat_id"]),
        message_id=int(post["message_id"]),
        reply_markup=markup,
    )
    db_upsert_managed_post(
        int(post["chat_id"]),
        int(post["message_id"]),
        str(record["kind"]),
        str(record["text"] or ""),
        str(record["caption"] or ""),
        str(record["parse_mode"] or ""),
        str(record["media_file_id"] or ""),
        json.dumps(post["buttons"], ensure_ascii=False),
        bool(post["reaction_keys"]),
        json.dumps(post["reaction_keys"], ensure_ascii=False),
    )


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    data = query.data or ""
    if not _is_owner(update):
        await query.answer("هذه الميزة مخصصة لمالك البوت فقط.", show_alert=True)
        return ConversationHandler.END
    if data == CANCEL:
        return await _cancel(update, context)
    if data == "pub:admin_back":
        from handlers.admin import edit_admin_panel_message

        await query.answer()
        await edit_admin_panel_message(query, update.effective_user.id)
        context.user_data.pop("publisher_draft", None)
        return ConversationHandler.END
    if data == "pub:back":
        draft = context.user_data.get("publisher_draft")
        if draft and draft.get("chat_id"):
            await query.answer()
            await _safe_edit(query, "خيارات المنشور:", _options_keyboard(draft))
            return OPTIONS
        await query.answer()
        await _safe_edit(query, "إدارة قنوات النشر:", _menu_keyboard())
        return MENU
    if data == "pub:choose_channel":
        channels = _eligible_channels()
        await query.answer()
        await _safe_edit(query, "منشور جديد — اختر القناة المستهدفة:", _channels_keyboard(channels, True))
        return CHOOSE_CHANNEL
    if data == "pub:show_channels":
        channels = _eligible_channels()
        await query.answer()
        if not channels:
            await _safe_edit(
                query,
                "لا توجد قناة نشر مفعّلة. أضف قناة أولًا من إدارة قنوات النشر.",
                _menu_keyboard(),
            )
            return MENU
        await _safe_edit(query, "اختر قناة النشر:", _channels_keyboard(channels, True))
        return CHOOSE_CHANNEL
    if data == "pub:new":
        return await start_new_post(update, context)
    if data == "pub:add_channel":
        await query.answer()
        await _safe_edit(query, "أرسل معرّف القناة أو @username. يجب أن يكون البوت مشرفًا بصلاحية النشر.", _cancel_keyboard())
        return WAIT_CHANNEL
    if data == "pub:channels":
        await query.answer()
        await _safe_edit(query, "قنوات النشر المسجلة:", _channels_keyboard(db_get_publisher_channels()))
        return MENU
    if data == "pub:templates":
        await query.answer()
        await _safe_edit(query, "اختر القناة التي تريد تعديل قالبها:", _template_channels_keyboard())
        return TEMPLATE_MENU
    if data.startswith("pub:fans:"):
        try:
            offset = max(0, int(data.rsplit(":", 1)[1]))
        except ValueError:
            offset = 0
        rows, total = db_get_post_reaction_log(limit=10, offset=offset)
        if rows:
            cards = []
            for row in rows:
                name = escape(" ".join(part for part in (row["first_name"], row["last_name"]) if part).strip())
                username = f"@{escape(row['username'])}" if row["username"] else "غير متوفر"
                phone = f"\nرقم الهاتف: {_format_copyable_phone(row['phone'])}" if row["phone"] else ""
                title = escape(row["channel_title"] or str(row["chat_id"]))
                emoji = REACTIONS.get(row["reaction"], row["reaction"])
                cards.append(
                    f"{emoji} {name or 'اسم غير متوفر'} — 🕒 {_format_reaction_time(row['updated_at'])} (+03:00)\n"
                    f"اليوزرنيم: {username}\n"
                    f"معرّف Telegram: <code>{row['user_id']}</code>{phone}\n"
                    f"المنشور: {title} — {row['message_id']}"
                )
            text = f"💖 سجل المعجبين — {total} تفاعل مسجل\n\n" + "\n\n".join(cards)
        else:
            text = "💖 سجل المعجبين\n\nلا توجد تفاعلات مسجلة حتى الآن."
        await query.answer()
        await _safe_edit(query, text, _fans_keyboard(offset, total), parse_mode=ParseMode.HTML)
        return CHOOSE_CHANNEL
    if data == "pub:fans_post":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(
            query,
            "أرسل رابط منشور القناة الذي تريد استخراج معجبيه، مثل:\nhttps://t.me/channel/123",
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 رجوع", callback_data="pub:create_post_page")]]
            ),
        )
        return WAIT_FANS_LINK
    if data.startswith("pub:fanspost:"):
        try:
            _, _, raw_chat_id, raw_message_id, raw_offset = data.split(":", 4)
            chat_id, message_id, offset = int(raw_chat_id), int(raw_message_id), max(0, int(raw_offset))
            record = db_get_managed_post(chat_id, message_id)
            if record is None:
                raise ValueError("missing post")
            rows, total = db_get_post_reaction_log(
                limit=10, offset=offset, chat_id=chat_id, message_id=message_id
            )
            text = _render_post_fans(rows, total, message_id)
            await query.answer()
            await _safe_edit(
                query,
                text,
                _post_fans_keyboard(chat_id, message_id, offset, total),
                parse_mode=ParseMode.HTML,
            )
            return CHOOSE_CHANNEL
        except (TypeError, ValueError):
            await query.answer("تعذر العثور على المنشور أو قراءة سجله.", show_alert=True)
            return CHOOSE_CHANNEL
    if data == "pub:create_post_page":
        context.user_data.pop("publisher_template_draft", None)
        channels = _eligible_channels()
        await query.answer()
        if not channels:
            await _safe_edit(
                query,
                "لا توجد قناة نشر مفعّلة. أضف قناة أولًا من إدارة قنوات النشر.",
                _menu_keyboard(),
            )
            return MENU
        await _safe_edit(
            query,
            "إنشاء منشور جديد — اختر الإجراء المطلوب:",
            _create_post_page_keyboard(),
        )
        return CHOOSE_CHANNEL
    if data == "pub:template_editor":
        template = _template(context)
        await query.answer()
        await _safe_edit(query, "قالب النشر للقناة:", _template_editor_keyboard(template))
        return TEMPLATE_EDITOR
    if data.startswith("pub:template:"):
        try:
            chat_id = int(data.rsplit(":", 1)[1])
            row = db_get_publisher_template(chat_id)
            if row is None:
                raise ValueError("missing channel")
            template = _template_from_row(context, row)
            await query.answer()
            await _safe_edit(query, "قالب النشر للقناة:", _template_editor_keyboard(template))
            return TEMPLATE_EDITOR
        except (TypeError, ValueError):
            await query.answer("القناة غير موجودة.", show_alert=True)
            return TEMPLATE_MENU
    if data == "pub:template_reactions":
        template = _template(context)
        await query.answer()
        await _safe_edit(
            query,
            "اختر زري التفاعل (يمكن تحديد زرين فقط):",
            _template_reaction_keyboard(template),
        )
        return TEMPLATE_REACTIONS
    if data.startswith("pub:template_reaction:"):
        key = data.rsplit(":", 1)[1]
        template = _template(context)
        if key in REACTION_CHOICES:
            if key in template["reaction_keys"]:
                template["reaction_keys"].remove(key)
            elif len(template["reaction_keys"]) < 2:
                template["reaction_keys"].append(key)
            else:
                await query.answer("القالب يسمح بزرّي تفاعل فقط.", show_alert=True)
                return TEMPLATE_REACTIONS
            _persist_template(template)
        await query.answer()
        await _safe_edit(
            query,
            "اختر زري التفاعل (يمكن تحديد زرين فقط):",
            _template_reaction_keyboard(template),
        )
        return TEMPLATE_REACTIONS
    if data == "pub:template_link":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(
            query,
            "أرسل زر الرابط بهذه الصيغة: اسم الزر - https://example.com\nأرسل «بدون» لحذف زر الرابط.",
            _cancel_keyboard(),
        )
        return TEMPLATE_WAIT_LINK
    if data == "pub:template_copy":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(
            query,
            "أرسل البيانات بهذه الصيغة:\nاسم الزر - النص أو الكود الذي سيُنسخ\nأرسل «بدون» لحذف زر النسخ.",
            _cancel_keyboard(),
        )
        return TEMPLATE_WAIT_COPY
    if data == "pub:template_toggle":
        template = _template(context)
        has_link = bool(template["link_text"] and template["link_url"])
        has_copy = bool(template["copy_label"] and template["copy_text"])
        has_reactions = bool(template["reaction_keys"])
        if not template["enabled"] and not (has_link or has_copy or has_reactions):
            await query.answer("أضف زرًا واحدًا على الأقل قبل تشغيل القالب.", show_alert=True)
            return TEMPLATE_EDITOR
        template["enabled"] = db_toggle_publisher_template(int(template["chat_id"]))
        await query.answer("تم تحديث حالة القالب.")
        await _safe_edit(query, "قالب النشر للقناة:", _template_editor_keyboard(template))
        return TEMPLATE_EDITOR
    if data == "pub:edit_post":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(
            query,
            "أرسل رابط المنشور الذي تريد تعديل أزراره.",
            _edit_post_cancel_keyboard(),
        )
        return EDIT_POST_WAIT_LINK
    if data == "pub:edit_menu":
        post = _edit_post(context)
        await query.answer()
        await _safe_edit(query, "تعديل أزرار المنشور:", _edit_post_keyboard(post))
        return EDIT_POST_MENU
    if data == "pub:edit_link":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(
            query,
            "أرسل زر الرابط الجديد بهذه الصيغة: اسم الزر - https://example.com",
            _edit_post_cancel_keyboard(),
        )
        return EDIT_POST_WAIT_BUTTON
    if data == "pub:delete_link":
        post = _edit_post(context)
        post["buttons"] = []
        try:
            await _save_edited_post(context, post)
            await query.answer("تم حذف زر الرابط.")
            await _safe_edit(query, "تعديل أزرار المنشور:", _edit_post_keyboard(post))
        except (TelegramError, ValueError):
            await query.answer("تعذر تعديل المنشور.", show_alert=True)
        return EDIT_POST_MENU
    if data == "pub:edit_reactions":
        post = _edit_post(context)
        await query.answer()
        await _safe_edit(query, "اختر أزرار التفاعلات للمنشور:", _edit_reactions_keyboard(post))
        return EDIT_POST_REACTIONS
    if data.startswith("pub:edit_reaction:"):
        key = data.rsplit(":", 1)[1]
        post = _edit_post(context)
        if key in REACTION_CHOICES:
            if key in post["reaction_keys"]:
                post["reaction_keys"].remove(key)
            else:
                post["reaction_keys"].append(key)
            try:
                await _save_edited_post(context, post)
            except (TelegramError, ValueError):
                await query.answer("تعذر تعديل أزرار التفاعلات.", show_alert=True)
                return EDIT_POST_REACTIONS
        await query.answer()
        await _safe_edit(query, "اختر أزرار التفاعلات للمنشور:", _edit_reactions_keyboard(post))
        return EDIT_POST_REACTIONS
    if data == "pub:delete_reactions":
        post = _edit_post(context)
        post["reaction_keys"] = []
        try:
            await _save_edited_post(context, post)
            await query.answer("تم حذف أزرار التفاعلات.")
            await _safe_edit(query, "تعديل أزرار المنشور:", _edit_post_keyboard(post))
        except (TelegramError, ValueError):
            await query.answer("تعذر تعديل المنشور.", show_alert=True)
        return EDIT_POST_MENU
    if data.startswith("pub:toggle:"):
        try:
            enabled = db_toggle_publisher_channel(int(data.rsplit(":", 1)[1]))
            await query.answer("تم التحديث.")
            await _safe_edit(query, "تم " + ("تفعيل" if enabled else "تعطيل") + " القناة.", _channels_keyboard(db_get_publisher_channels()))
        except (ValueError, KeyError):
            await query.answer("تعذر تحديث القناة.", show_alert=True)
        return MENU
    if data.startswith("pub:channel:"):
        chat_id = int(data.rsplit(":", 1)[1])
        try:
            can_post, title = await _refresh_rights(context, chat_id)
            if not can_post:
                raise ValueError("permissions")
            context.user_data["publisher_draft"] = {**_draft(context), "chat_id": chat_id}
            await query.answer()
            await _safe_edit(query, f"تم اختيار القناة: {title}\n\nاختر ما تريد إضافته للمنشور:", _options_keyboard(_draft(context)))
            return OPTIONS
        except (TelegramError, ValueError):
            await query.answer("تعذر التحقق من صلاحيات القناة.", show_alert=True)
            return CHOOSE_CHANNEL
    draft = _draft(context)
    if data == "pub:options":
        await query.answer()
        await _safe_edit(query, "خيارات المنشور:", _options_keyboard(draft))
        return OPTIONS
    if data == "pub:add_text":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(query, "أرسل نص المنشور مع تنسيقه في تيليجرام؛ سيُحفظ العريض والمائل والروابط والتنسيقات المدعومة كما هي.", _cancel_keyboard())
        return WAIT_TEXT
    if data == "pub:add_media":
        draft["media"] = draft.get("media", [])
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        prompt = (
            "أرسل صورة أو فيديو واحدًا لاستبدال المحتوى الحالي."
            if draft["media"]
            else "أرسل صورة أو فيديو واحدًا فقط."
        )
        await _safe_edit(
            query,
            prompt,
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 رجوع", callback_data="pub:options")]]
            ),
        )
        return WAIT_MEDIA
    if data == "pub:toggle_blur":
        draft["blur"] = not draft["blur"]
        await query.answer("تم تحديث التشويش.")
        await _safe_edit(query, "خيارات المنشور:", _options_keyboard(draft))
        return OPTIONS
    if data == "pub:toggle_preview":
        draft["disable_preview"] = not draft["disable_preview"]
        await query.answer("تم تحديث معاينة الروابط.")
        await _safe_edit(query, "خيارات المنشور:", _options_keyboard(draft))
        return OPTIONS
    if data == "pub:reaction_menu":
        await query.answer()
        await _safe_edit(query, "اختر أزرار التفاعلات التي ستظهر أسفل المنشور:", _reaction_keyboard(draft))
        return REACTION_MENU
    if data.startswith("pub:reaction:"):
        key = data.rsplit(":", 1)[1]
        if key in REACTION_CHOICES:
            if key in draft["reaction_keys"]:
                draft["reaction_keys"].remove(key)
            else:
                draft["reaction_keys"].append(key)
        await query.answer()
        await _safe_edit(query, "اختر أزرار التفاعلات التي ستظهر أسفل المنشور:", _reaction_keyboard(draft))
        return REACTION_MENU
    if data == "pub:reaction_all":
        draft["reaction_keys"] = list(REACTION_CHOICES)
        await query.answer()
        await _safe_edit(query, "تم تحديد كل التفاعلات.", _reaction_keyboard(draft))
        return REACTION_MENU
    if data == "pub:reaction_clear":
        draft["reaction_keys"] = []
        await query.answer()
        await _safe_edit(query, "تم إلغاء التفاعلات.", _reaction_keyboard(draft))
        return REACTION_MENU
    if data == "pub:add_button":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(query, "أرسل زر الرابط بهذه الصيغة: اسم الزر - https://example.com\nيمكن وضع عدة أزرار في الصف نفسه بفاصل ;، وكل صف في سطر. أرسل «بدون» للحذف.", _cancel_keyboard())
        return WAIT_BUTTON
    if data == "pub:add_copy_button":
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(
            query,
            "أرسل البيانات بهذه الصيغة:\nاسم الزر - النص أو الكود الذي سيُنسخ\nأرسل «بدون» لحذف زر النسخ.",
            _cancel_keyboard(),
        )
        return WAIT_COPY_BUTTON
    if data == "pub:preview":
        media_count = len(draft["media"])
        summary = (
            f"📋 ملخص المنشور\n\n"
            f"النص: {'مضاف' if draft['text'] else 'غير مضاف'}\n"
            f"المحتوى: {media_count} ملف\n"
            f"التشويش: {'مفعّل' if draft['blur'] else 'متوقف'}\n"
            f"معاينة الروابط: {'مخفية' if draft['disable_preview'] else 'مفعّلة'}\n"
            f"التفاعلات: {len(draft['reaction_keys'])}\n"
            f"أزرار الروابط: {sum(len(row) for row in draft['buttons'])}"
        )
        await query.answer()
        await _safe_edit(query, summary, InlineKeyboardMarkup([[InlineKeyboardButton("🚀 نشر الآن", callback_data="pub:publish")], [InlineKeyboardButton("🔙 تعديل الخيارات", callback_data="pub:options")]]))
        return OPTIONS
    if data == "pub:publish":
        return await _publish(update, context)
    if data.startswith("pr:"):
        await query.answer("التفاعل متاح بعد النشر فقط.")
        return OPTIONS
    await query.answer()
    return OPTIONS


async def receive_channel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw = (update.effective_message.text or "").strip()
    try:
        chat_ref: int | str = int(raw) if raw.lstrip("-").isdigit() else raw
        chat = await context.bot.get_chat(chat_ref)
        if chat.type != ChatType.CHANNEL:
            raise ValueError("not_channel")
        can_post, title = await _refresh_rights(context, chat.id)
        if not can_post:
            raise ValueError("permissions")
        db_upsert_publisher_channel(chat.id, title, chat.username or "", True, can_post, True)
        await _delete_input(update.effective_message)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"تم ربط قناة النشر: {title}",
            reply_markup=_menu_keyboard(),
        )
        return MENU
    except (TelegramError, ValueError):
        await _delete_input(update.effective_message)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="تعذر ربط القناة. تحقق من المعرّف وصلاحية البوت.",
            reply_markup=_cancel_keyboard(),
        )
        return WAIT_CHANNEL


async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    _draft(context)["text"] = message.text or ""
    _draft(context)["text_entities"] = _serialized_entities(message.entities)
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم حفظ النص وتنسيقه كما أرسلته.",
        _options_keyboard(_draft(context)),
    )
    return OPTIONS


async def receive_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message: Message = update.effective_message
    draft = _draft(context)
    item = None
    if message.photo:
        item = {
            "kind": "photo",
            "file_id": message.photo[-1].file_id,
            "caption": message.caption or "",
            "caption_entities": _serialized_entities(message.caption_entities),
        }
    elif message.video:
        item = {
            "kind": "video",
            "file_id": message.video.file_id,
            "caption": message.caption or "",
            "caption_entities": _serialized_entities(message.caption_entities),
        }
    if not item:
        await _delete_input(message)
        await _show_prompt_result(
            update,
            context,
            "أرسل صورة أو فيديو فقط.",
            _cancel_keyboard(),
        )
        return WAIT_MEDIA
    draft["media"] = [item]
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم حفظ الصورة/الفيديو. يمكنك الآن تعديل الخيارات أو النشر.",
        _options_keyboard(draft),
    )
    return OPTIONS


async def receive_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    try:
        _draft(context)["buttons"] = _parse_url_buttons(message.text or "")
    except ValueError as exc:
        await _delete_input(message)
        await _show_prompt_result(update, context, str(exc), _cancel_keyboard())
        return WAIT_BUTTON
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم حفظ أزرار الروابط.",
        _options_keyboard(_draft(context)),
    )
    return OPTIONS


async def receive_copy_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    try:
        _draft(context)["copy_button"] = _parse_copy_button(message.text or "")
    except ValueError as exc:
        await _delete_input(message)
        await _show_prompt_result(update, context, str(exc), _cancel_keyboard())
        return WAIT_COPY_BUTTON
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم حفظ زر النص القابل للنسخ.",
        _options_keyboard(_draft(context)),
    )
    return OPTIONS


async def receive_template_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    template = _template(context)
    try:
        buttons = _parse_url_buttons(message.text or "")
        if len(buttons) > 1 or (buttons and len(buttons[0]) != 1):
            raise ValueError("القالب يقبل زر رابط واحدًا فقط.")
        button = buttons[0][0] if buttons else None
        template["link_text"] = button["text"] if button else ""
        template["link_url"] = button["url"] if button else ""
        _persist_template(template)
    except ValueError as exc:
        await _delete_input(message)
        await _show_prompt_result(update, context, str(exc), _cancel_keyboard())
        return TEMPLATE_WAIT_LINK
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم حفظ زر الرابط في قالب القناة.",
        _template_editor_keyboard(template),
    )
    return TEMPLATE_EDITOR


async def receive_template_copy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    template = _template(context)
    try:
        copy_button = _parse_copy_button(message.text or "")
        template["copy_label"] = copy_button["label"] if copy_button else ""
        template["copy_text"] = copy_button["text"] if copy_button else ""
        _persist_template(template)
    except ValueError as exc:
        await _delete_input(message)
        await _show_prompt_result(update, context, str(exc), _cancel_keyboard())
        return TEMPLATE_WAIT_COPY
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم حفظ زر النص القابل للنسخ في قالب القناة.",
        _template_editor_keyboard(template),
    )
    return TEMPLATE_EDITOR


async def receive_fans_post_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    try:
        chat_ref, message_id = _parse_post_link(message.text or "")
        chat = await context.bot.get_chat(chat_ref)
        if chat.type != ChatType.CHANNEL:
            raise ValueError("الرابط ليس لمنشور قناة.")
        record = db_get_managed_post(int(chat.id), message_id)
        if record is None:
            raise ValueError("هذا المنشور غير مسجل لدى البوت.")
        rows, total = db_get_post_reaction_log(
            limit=10, offset=0, chat_id=int(chat.id), message_id=message_id
        )
    except (TelegramError, TypeError, ValueError) as exc:
        await _delete_input(message)
        error = str(exc) if isinstance(exc, ValueError) else "تعذر الوصول إلى القناة أو المنشور."
        if update.effective_chat:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=f"{error}\nأرسل رابط منشور صحيحًا أو اضغط رجوع.",
            )
        return WAIT_FANS_LINK
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        _render_post_fans(rows, total, message_id),
        _post_fans_keyboard(int(chat.id), message_id, 0, total),
        parse_mode=ParseMode.HTML,
    )
    return CHOOSE_CHANNEL


async def receive_edit_post_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    try:
        chat_ref, message_id = _parse_post_link(message.text or "")
        chat = await context.bot.get_chat(chat_ref)
        record = db_get_managed_post(int(chat.id), message_id)
        if record is None:
            raise ValueError("هذا المنشور غير مسجل لدى البوت أو لا يحتوي أزرارًا يديرها البوت.")
        try:
            buttons = json.loads(record["buttons_json"] or "[]")
            reaction_keys = json.loads(record["reaction_keys_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            raise ValueError("بيانات أزرار المنشور غير صالحة.") from None
        if not isinstance(buttons, list) or not isinstance(reaction_keys, list):
            raise ValueError("بيانات أزرار المنشور غير صالحة.")
        post = _edit_post(context)
        post.update(
            {
                "chat_id": int(chat.id),
                "message_id": int(message_id),
                "buttons": buttons,
                "reaction_keys": [key for key in reaction_keys if key in REACTIONS],
            }
        )
    except (TelegramError, ValueError) as exc:
        await _delete_input(message)
        await _show_prompt_result(update, context, str(exc), _edit_post_cancel_keyboard())
        return EDIT_POST_WAIT_LINK
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم العثور على المنشور. اختر التعديل المطلوب:",
        _edit_post_keyboard(_edit_post(context)),
    )
    return EDIT_POST_MENU


async def receive_edit_link_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    try:
        buttons = _parse_url_buttons(message.text or "")
        if len(buttons) != 1 or len(buttons[0]) != 1:
            raise ValueError("أرسل زر رابط واحدًا فقط بهذه الصيغة: اسم الزر - https://example.com")
        post = _edit_post(context)
        post["buttons"] = buttons
        await _save_edited_post(context, post)
    except (TelegramError, ValueError) as exc:
        await _delete_input(message)
        await _show_prompt_result(update, context, str(exc), _edit_post_cancel_keyboard())
        return EDIT_POST_WAIT_BUTTON
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم تعديل زر الرابط.",
        _edit_post_keyboard(_edit_post(context)),
    )
    return EDIT_POST_MENU


async def apply_publisher_template(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Add a channel's configured inline buttons to eligible direct posts."""
    post = update.channel_post
    if post is None or getattr(post, "media_group_id", None):
        return
    # A post created through the publisher already contains its final keyboard.
    # Do not let the automatic template handler replace a copy-text button (or
    # any other deliberate buttons) a moment after Telegram displays the post.
    if getattr(post, "reply_markup", None):
        return
    try:
        row = db_get_publisher_template(int(post.chat_id))
    except sqlite3.OperationalError:
        logger.warning("Publisher template storage is unavailable; skipping template injection")
        return
    if row is None or not row["enabled"] or not row["template_enabled"] or not row["can_post"]:
        return
    try:
        reaction_keys = json.loads(row["reaction_keys_json"] or "[]")
    except (TypeError, json.JSONDecodeError):
        return
    if not isinstance(reaction_keys, list):
        return
    reaction_keys = [key for key in reaction_keys if key in REACTIONS]
    buttons = []
    if row["link_text"] and row["link_url"]:
        buttons = [[{"text": str(row["link_text"]), "url": str(row["link_url"])}]]
    copy_button = None
    if row["copy_label"] and row["copy_text"]:
        copy_button = {"label": str(row["copy_label"]), "text": str(row["copy_text"])}
    if not buttons and not copy_button and not reaction_keys:
        return
    if post.text:
        kind, text, caption, media_file_id = "text", post.text, "", ""
    elif post.photo:
        kind, text, caption, media_file_id = "photo", "", post.caption or "", post.photo[-1].file_id
    elif post.video:
        kind, text, caption, media_file_id = "video", "", post.caption or "", post.video.file_id
    else:
        return
    markup = _keyboard_from_data(buttons, {}, reaction_keys, copy_button)
    try:
        await context.bot.edit_message_reply_markup(
            chat_id=post.chat_id,
            message_id=post.message_id,
            reply_markup=markup,
        )
        db_upsert_managed_post(
            int(post.chat_id),
            int(post.message_id),
            kind,
            text,
            caption,
            "",
            media_file_id,
            json.dumps(buttons, ensure_ascii=False),
            True,
            json.dumps(reaction_keys, ensure_ascii=False),
        )
    except TelegramError:
        logger.warning(
            "Could not apply publisher template to chat_id=%s message_id=%s",
            post.chat_id,
            post.message_id,
            exc_info=True,
        )


async def _publish(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _draft(context)
    if not draft["text"] and not draft["media"]:
        await update.callback_query.answer("أضف نصًا أو محتوى قبل النشر.", show_alert=True)
        return OPTIONS
    chat_id = int(draft["chat_id"])
    query = update.callback_query
    try:
        can_post, title = await _refresh_rights(context, chat_id)
        if not can_post:
            raise TelegramError("publisher permissions missing")
        buttons_json = json.dumps(draft["buttons"], ensure_ascii=False)
        markup = _keyboard_from_data(
            draft["buttons"],
            {} if draft["reaction_keys"] else None,
            draft["reaction_keys"],
            draft.get("copy_button"),
        )
        sent: Message | None = None
        media = draft["media"]
        if media:
            item = media[0]
            caption = draft["text"] or item["caption"]
            caption_entities = (
                _restored_entities(draft.get("text_entities", []), context.bot)
                if draft["text"]
                else _restored_entities(item.get("caption_entities", []), context.bot)
            )
            kwargs = {
                "chat_id": chat_id,
                "caption": caption or None,
                "caption_entities": caption_entities,
                "reply_markup": markup,
                "disable_notification": False,
                "has_spoiler": draft["blur"],
            }
            if item["kind"] == "photo":
                sent = await context.bot.send_photo(photo=item["file_id"], **kwargs)
            else:
                sent = await context.bot.send_video(video=item["file_id"], **kwargs)
        else:
            sent = await context.bot.send_message(
                chat_id=chat_id,
                text=draft["text"],
                entities=_restored_entities(draft.get("text_entities", []), context.bot),
                reply_markup=markup,
                link_preview_options=LinkPreviewOptions(is_disabled=draft["disable_preview"]),
            )
        if sent is None:
            raise TelegramError("Telegram returned no message")
        interactive_kind = media[0]["kind"] if media else "text"
        db_upsert_managed_post(
            chat_id,
            sent.message_id,
            interactive_kind,
            draft["text"],
            media[0]["caption"] if media else "",
            "",
            media[0]["file_id"] if media else "",
            buttons_json,
            bool(draft["reaction_keys"]),
            json.dumps(draft["reaction_keys"], ensure_ascii=False),
        )
        await query.edit_message_text(
            f"✅ تم نشر المنشور بنجاح على القناة: {title}",
            reply_markup=_post_publish_keyboard(),
        )
        context.user_data.pop("publisher_draft", None)
        return ConversationHandler.END
    except Exception:
        logger.exception("Channel post failed")
        await query.edit_message_text("لم يتم النشر. تحقق من الصلاحيات والمحتوى ثم حاول مجددًا.", reply_markup=_options_keyboard(draft))
        return OPTIONS


async def handle_post_reaction(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.message or not update.effective_user:
        return
    key = (query.data or "").split(":", 1)[-1]
    if key not in REACTIONS:
        await query.answer()
        return
    try:
        record = db_get_managed_post(query.message.chat.id, query.message.message_id)
        if not record or not record["reactions_enabled"]:
            await query.answer("هذا التفاعل غير متاح لهذا المنشور.", show_alert=True)
            return
        configured = json.loads(record["reaction_keys_json"] or "[]")
        if key not in configured:
            await query.answer("هذا التفاعل غير مفعّل.", show_alert=True)
            return
        await asyncio.to_thread(db_upsert_user, update.effective_user)
        counts = db_set_post_reaction(query.message.chat.id, query.message.message_id, update.effective_user.id, key)
        await query.answer("تم تسجيل تفاعلك.")
        buttons = json.loads(record["buttons_json"] or "[]")
        markup = _keyboard_from_data(buttons, counts, configured)
        await context.bot.edit_message_reply_markup(
            chat_id=query.message.chat.id,
            message_id=query.message.message_id,
            reply_markup=markup,
        )
    except (TimedOut, RetryAfter, NetworkError) as exc:
        logger.warning(
            "Telegram temporarily unavailable while updating post reaction (%s)",
            type(exc).__name__,
        )
    except BadRequest as exc:
        logger.warning("Telegram rejected post reaction update (%s)", type(exc).__name__)
    except Exception:
        logger.exception("Could not process post reaction")
        try:
            await query.answer("تعذر تسجيل التفاعل.", show_alert=True)
        except TelegramError:
            logger.debug("Could not answer failed reaction callback", exc_info=True)


def build_publisher_conversation() -> ConversationHandler:
    owner_filter = filters.User(user_id=OWNER_ID) if OWNER_ID else filters.User(user_id=[])
    callback = CallbackQueryHandler(callback_router, pattern=r"^pub:")
    return ConversationHandler(
        entry_points=[
            CallbackQueryHandler(start_publisher, pattern=r"^pub:menu$"),
            CallbackQueryHandler(start_new_post, pattern=r"^pub:new$"),
            CallbackQueryHandler(start_new_post, pattern=r"^pub:after_new$"),
            CallbackQueryHandler(return_to_admin, pattern=r"^pub:after_admin$"),
        ],
        per_message=False,
        states={
            MENU: [callback],
            WAIT_CHANNEL: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_channel), callback],
            CHOOSE_CHANNEL: [callback],
            OPTIONS: [callback],
            WAIT_TEXT: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_text), callback],
            WAIT_MEDIA: [MessageHandler(owner_filter & (filters.PHOTO | filters.VIDEO), receive_media), callback],
            WAIT_BUTTON: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_button), callback],
            WAIT_COPY_BUTTON: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_copy_button), callback],
            WAIT_FANS_LINK: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_fans_post_link), callback],
            REACTION_MENU: [callback],
            TEMPLATE_MENU: [callback],
            TEMPLATE_EDITOR: [callback],
            TEMPLATE_REACTIONS: [callback],
            TEMPLATE_WAIT_LINK: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_template_link), callback],
            TEMPLATE_WAIT_COPY: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_template_copy), callback],
            EDIT_POST_WAIT_LINK: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_edit_post_link), callback],
            EDIT_POST_MENU: [callback],
            EDIT_POST_REACTIONS: [callback],
            EDIT_POST_WAIT_BUTTON: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_edit_link_button), callback],
        },
        fallbacks=[
            CallbackQueryHandler(_cancel_other_callback),
            CommandHandler(["start", "help", "admin"], _cancel_command),
            MessageHandler(filters.COMMAND, _cancel_command),
        ],
        allow_reentry=True,
        name="owner_publisher_conversation",
        persistent=False,
    )


async def _cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("publisher_draft", None)
    context.user_data.pop("publisher_edit_post", None)
    context.user_data.pop("publisher_template_draft", None)
    return ConversationHandler.END


async def _cancel_other_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("publisher_draft", None)
    context.user_data.pop("publisher_edit_post", None)
    context.user_data.pop("publisher_template_draft", None)
    return ConversationHandler.END
