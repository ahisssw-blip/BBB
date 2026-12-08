"""Owner-only channel publishing with a simple, raw-content workflow."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    LinkPreviewOptions,
    Message,
    Update,
)
from telegram.constants import ChatType
from telegram.error import BadRequest, TelegramError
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
    db_set_post_reaction,
    db_toggle_publisher_channel,
    db_upsert_managed_post,
    db_upsert_publisher_channel,
)

logger = logging.getLogger(__name__)

MENU, WAIT_CHANNEL, CHOOSE_CHANNEL, OPTIONS, WAIT_TEXT, WAIT_MEDIA, WAIT_BUTTON = range(7)
REACTION_MENU = 7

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


def _menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➕ إضافة قناة نشر", callback_data="pub:add_channel"),
                InlineKeyboardButton("📡 قنوات النشر", callback_data="pub:channels"),
            ],
            [InlineKeyboardButton("🔙 لوحة التحكم", callback_data="pub:admin_back")],
        ]
    )


def _post_publish_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📝 اختيار قناة لمنشور جديد", callback_data="pub:after_new")],
            [InlineKeyboardButton("🔙 العودة إلى لوحة التحكم", callback_data="pub:after_admin")],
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
                "🔙 لوحة التحكم" if select else "🔙 رجوع",
                callback_data="pub:admin_back" if select else "pub:back",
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
            "media": [],
            "blur": False,
            "disable_preview": False,
            "buttons": [],
            "reaction_keys": [],
        },
    )


def _options_keyboard(draft: dict[str, Any]) -> InlineKeyboardMarkup:
    text_state = "✅ النص مضاف" if draft["text"] else "➕ إضافة نص"
    media_count = len(draft["media"])
    media_state = f"✅ المحتوى ({media_count})" if media_count else "➕ إضافة محتوى"
    blur = "✅ تشويش المحتوى" if draft["blur"] else "▫️ تشويش المحتوى"
    preview = "✅ إلغاء معاينة الروابط" if draft["disable_preview"] else "▫️ معاينة الروابط"
    reactions = "✅ أزرار التفاعلات" if draft["reaction_keys"] else "➕ أزرار التفاعلات"
    link = "✅ زر رابط مضاف" if draft["buttons"] else "➕ إضافة زر رابط"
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


def _keyboard_from_data(
    rows: list[list[dict[str, str]]],
    reaction_counts: dict[str, int] | None = None,
    reaction_keys: list[str] | None = None,
) -> InlineKeyboardMarkup | None:
    keyboard = [
        [InlineKeyboardButton(button["text"], url=button["url"]) for button in row] for row in rows
    ]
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


async def _safe_edit(query, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        await query.edit_message_text(text, reply_markup=markup)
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
    await _safe_edit(update.callback_query, "منشور جديد — اختر القناة مباشرة:", _channels_keyboard(channels, True))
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
) -> None:
    prompt_id = context.user_data.pop("publisher_prompt_message_id", None)
    if prompt_id and update.effective_chat:
        try:
            await context.bot.edit_message_text(
                chat_id=update.effective_chat.id,
                message_id=int(prompt_id),
                text=text,
                reply_markup=markup,
            )
            return
        except TelegramError:
            logger.debug("Could not update publisher prompt", exc_info=True)
    if update.effective_chat:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=text,
            reply_markup=markup,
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
        await _safe_edit(query, "أرسل نص المنشور كما تريد ظهوره تمامًا. لن أطبّق HTML أو Markdown.", _cancel_keyboard())
        return WAIT_TEXT
    if data == "pub:add_media":
        draft["media"] = draft.get("media", [])
        await query.answer()
        context.user_data["publisher_prompt_message_id"] = query.message.message_id
        await _safe_edit(query, "أرسل صورة أو فيديو، ويمكنك إرسال عدة ملفات. اضغط «تم حفظ المحتوى» عند الانتهاء.", InlineKeyboardMarkup([[InlineKeyboardButton("✅ تم حفظ المحتوى", callback_data="pub:media_done")], [InlineKeyboardButton("🔙 رجوع", callback_data="pub:options")]]))
        return WAIT_MEDIA
    if data == "pub:media_done":
        if not draft["media"]:
            await query.answer("أرسل محتوى واحدًا على الأقل أولًا.", show_alert=True)
            return WAIT_MEDIA
        await query.answer("تم حفظ المحتوى.")
        context.user_data.pop("publisher_prompt_message_id", None)
        await _safe_edit(query, "خيارات المنشور:", _options_keyboard(draft))
        return OPTIONS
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
    await _delete_input(message)
    await _show_prompt_result(
        update,
        context,
        "تم حفظ النص كما هو دون أي تنسيق.",
        _options_keyboard(_draft(context)),
    )
    return OPTIONS


async def receive_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message: Message = update.effective_message
    draft = _draft(context)
    item = None
    if message.photo:
        item = {"kind": "photo", "file_id": message.photo[-1].file_id, "caption": message.caption or ""}
    elif message.video:
        item = {"kind": "video", "file_id": message.video.file_id, "caption": message.caption or ""}
    if not item:
        await _delete_input(message)
        await _show_prompt_result(
            update,
            context,
            "أرسل صورة أو فيديو فقط.",
            _cancel_keyboard(),
        )
        return WAIT_MEDIA
    draft["media"].append(item)
    await _delete_input(message)
    prompt_id = context.user_data.get("publisher_prompt_message_id")
    if prompt_id and update.effective_chat:
        try:
            await context.bot.edit_message_text(
                chat_id=update.effective_chat.id,
                message_id=int(prompt_id),
                text=f"تم حفظ {len(draft['media'])} ملف. أرسل المزيد أو اضغط «تم حفظ المحتوى».",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("✅ تم حفظ المحتوى", callback_data="pub:media_done")]]
                ),
            )
            return WAIT_MEDIA
        except TelegramError:
            logger.debug("Could not update media prompt", exc_info=True)
    await _show_prompt_result(
        update,
        context,
        f"تم حفظ {len(draft['media'])} ملف. أرسل المزيد أو اضغط «تم حفظ المحتوى».",
        InlineKeyboardMarkup(
            [[InlineKeyboardButton("✅ تم حفظ المحتوى", callback_data="pub:media_done")]]
        ),
    )
    return WAIT_MEDIA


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
        )
        sent: Message | None = None
        media = draft["media"]
        if media:
            if len(media) == 1:
                item = media[0]
                caption = draft["text"] or item["caption"]
                kwargs = {
                    "chat_id": chat_id,
                    "caption": caption or None,
                    "reply_markup": markup,
                    "disable_notification": False,
                    "has_spoiler": draft["blur"],
                }
                if item["kind"] == "photo":
                    sent = await context.bot.send_photo(photo=item["file_id"], **kwargs)
                else:
                    sent = await context.bot.send_video(video=item["file_id"], **kwargs)
            else:
                if markup:
                    first = media[0]
                    first_caption = draft["text"] or first["caption"]
                    first_kwargs = {
                        "chat_id": chat_id,
                        "caption": first_caption or None,
                        "reply_markup": markup,
                        "disable_notification": False,
                        "has_spoiler": draft["blur"],
                    }
                    if first["kind"] == "photo":
                        sent = await context.bot.send_photo(photo=first["file_id"], **first_kwargs)
                    else:
                        sent = await context.bot.send_video(video=first["file_id"], **first_kwargs)
                    remaining = media[1:]
                    if remaining:
                        group = []
                        for item in remaining:
                            media_cls = InputMediaPhoto if item["kind"] == "photo" else InputMediaVideo
                            group.append(
                                media_cls(
                                    media=item["file_id"],
                                    caption=item["caption"] or None,
                                    has_spoiler=draft["blur"],
                                )
                            )
                        await context.bot.send_media_group(chat_id=chat_id, media=group)
                else:
                    group = []
                    for index, item in enumerate(media):
                        caption = draft["text"] if index == 0 else item["caption"]
                        media_cls = InputMediaPhoto if item["kind"] == "photo" else InputMediaVideo
                        group.append(
                            media_cls(
                                media=item["file_id"],
                                caption=caption or None,
                                has_spoiler=draft["blur"],
                            )
                        )
                    sent_group = await context.bot.send_media_group(chat_id=chat_id, media=group)
                    sent = sent_group[0]
        else:
            sent = await context.bot.send_message(
                chat_id=chat_id,
                text=draft["text"],
                reply_markup=markup,
                link_preview_options=LinkPreviewOptions(is_disabled=draft["disable_preview"]),
            )
        if sent is None:
            raise TelegramError("Telegram returned no message")
        db_upsert_managed_post(
            chat_id,
            sent.message_id,
            "album" if len(media) > 1 else (media[0]["kind"] if media else "text"),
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
        counts = db_set_post_reaction(query.message.chat.id, query.message.message_id, update.effective_user.id, key)
        await query.answer("تم تسجيل تفاعلك.")
        buttons = json.loads(record["buttons_json"] or "[]")
        await context.bot.edit_message_reply_markup(
            chat_id=query.message.chat.id,
            message_id=query.message.message_id,
            reply_markup=_keyboard_from_data(buttons, counts, configured),
        )
    except Exception:
        logger.exception("Could not process post reaction")
        await query.answer("تعذر تسجيل التفاعل.", show_alert=True)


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
            REACTION_MENU: [callback],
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
    return ConversationHandler.END


async def _cancel_other_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("publisher_draft", None)
    return ConversationHandler.END
