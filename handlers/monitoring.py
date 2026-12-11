"""Capture and browse user messages independently of payment submissions."""

from __future__ import annotations

import datetime
import logging
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.helpers import escape_markdown

from config import ADMIN_IDS
from database import (
    db_count_logged_messages,
    db_get_logged_message,
    db_list_logged_messages,
    db_log_message,
)
from background_jobs import (
    enqueue_admin_notification,
    enqueue_attachment_copy,
    enqueue_message_delete,
)

logger = logging.getLogger(__name__)
PAGE_SIZE = 7
MAX_STORED_MESSAGE_LENGTH = 4000
MESSAGE_TYPE_LABELS = {
    "text": "نص",
    "forwarded": "رسالة معاد توجيهها",
    "photo": "صورة",
    "video": "فيديو",
    "animation": "GIF",
    "audio": "صوت",
    "voice": "رسالة صوتية",
    "video_note": "فيديو دائري",
    "document": "ملف",
    "sticker": "ملصق",
    "contact": "جهة اتصال",
    "location": "موقع",
    "venue": "مكان",
    "poll": "استطلاع",
    "dice": "نرد/لعبة",
    "unknown": "رسالة أخرى",
}
_monitoring_notice_at: dict[int, float] = {}


def monitoring_notice_due(user_id: int) -> bool:
    """Allow at most one disabled-monitoring notice per user in 60 seconds."""
    now = time.monotonic()
    user_id = int(user_id)
    last = _monitoring_notice_at.get(user_id, 0.0)
    if now - last < 60:
        return False
    _monitoring_notice_at[user_id] = now
    if len(_monitoring_notice_at) > 10000:
        cutoff = now - 3600
        for key, value in list(_monitoring_notice_at.items()):
            if value < cutoff:
                _monitoring_notice_at.pop(key, None)
    return True


def message_kind(message) -> str:
    if getattr(message, "text", None):
        return "text"
    if getattr(message, "caption", None) and not any(
        getattr(message, attr, None)
        for attr in ("photo", "video", "animation", "audio", "voice", "video_note", "document")
    ):
        return "text"
    for attr in (
        "photo",
        "video",
        "animation",
        "audio",
        "voice",
        "video_note",
        "document",
        "sticker",
        "contact",
        "location",
        "venue",
        "poll",
        "dice",
    ):
        if getattr(message, attr, None):
            return attr
    if getattr(message, "forward_origin", None):
        return "forwarded"
    return "unknown"


def message_content(message) -> tuple[str, str]:
    kind = message_kind(message)
    content = str(getattr(message, "text", None) or getattr(message, "caption", None) or "").strip()
    if not content:
        content = f"[مرفق: {MESSAGE_TYPE_LABELS.get(kind, 'رسالة أخرى')}]"
    return content[:MAX_STORED_MESSAGE_LENGTH], kind


def _message_keyboard(user_id: int, banned: bool) -> InlineKeyboardMarkup:
    ban_action = "unban" if banned else "ban"
    ban_label = "🔓 رفع الحظر" if banned else "🚫 حظر المستخدم"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📝 الرد على المستخدم", callback_data=f"reply_to_{user_id}"),
                InlineKeyboardButton(ban_label, callback_data=f"botban:{user_id}:{ban_action}"),
            ]
        ]
    )


def _queue_attachment_copies(update, kind: str) -> None:
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if kind in {"text", "forwarded", "unknown"} or message is None:
        return
    chat = update.effective_chat
    if chat is None:
        return
    for admin_id in ADMIN_IDS:
        enqueue_attachment_copy(int(admin_id), int(chat.id), int(message.message_id))


async def _copy_attachment_to_admins(update, context, user, kind: str) -> None:
    """Backward-compatible async wrapper; actual Telegram work is queued."""
    if getattr(context, "application", None) is None:
        message = getattr(update, "effective_message", None) or getattr(update, "message", None)
        chat = getattr(update, "effective_chat", None)
        if kind not in {"text", "forwarded", "unknown"} and message is not None and chat is not None:
            for admin_id in ADMIN_IDS:
                try:
                    await context.bot.copy_message(
                        chat_id=admin_id,
                        from_chat_id=chat.id,
                        message_id=message.message_id,
                    )
                except (TelegramError, AttributeError):
                    logger.info("Could not copy compatibility attachment", exc_info=True)
        return
    _queue_attachment_copies(update, kind)


async def capture_user_message(
    update,
    context,
    user,
    *,
    source: str = "general",
    notify_admins: bool = True,
    delete_original: bool = True,
) -> int:
    """Persist before forwarding/deleting. Payment handling must run before this function."""
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if message is None:
        return 0
    content, kind = message_content(message)
    stored_type = f"{source}:{kind}" if source != "general" else kind
    record_id = db_log_message(
        int(user.id),
        str(user.username or ""),
        str(user.first_name or ""),
        content,
        stored_type,
    )
    message_chat = getattr(getattr(update, "effective_chat", None), "id", None)
    message_id = getattr(message, "message_id", None)
    durable_worker_available = getattr(context, "application", None) is not None
    if notify_admins:
        safe_name = escape_markdown(user.first_name or "مستخدم", version=2)
        safe_content = escape_markdown(content[:3000], version=2)
        for admin_id in ADMIN_IDS:
            notification_text = (
                f"👁 *رسالة من:* {safe_name} — ID {user.id}\n💬 {safe_content}"
            )
            if durable_worker_available:
                enqueue_admin_notification(int(admin_id), int(user.id), notification_text)
            else:
                try:
                    await context.bot.send_message(
                        chat_id=admin_id,
                        text=notification_text,
                        reply_markup=_message_keyboard(int(user.id), False),
                        parse_mode="MarkdownV2",
                    )
                except TelegramError:
                    logger.exception("Compatibility admin notification failed")
        if durable_worker_available:
            _queue_attachment_copies(update, kind)
        else:
            await _copy_attachment_to_admins(update, context, user, kind)
    if delete_original and message_chat is not None and message_id is not None:
        if durable_worker_available:
            enqueue_message_delete(int(message_chat), int(message_id))
        else:
            try:
                await message.delete()
            except TelegramError:
                logger.info("Compatibility message deletion failed", exc_info=True)
    return record_id


def _format_time(value: str) -> str:
    try:
        parsed = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (TypeError, ValueError):
        return str(value or "وقت غير معروف")


def _short(value: str, limit: int = 110) -> str:
    value = " ".join(str(value or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _monitoring_list_page(page: int, query: str = "") -> tuple[str, InlineKeyboardMarkup, int, int]:
    query = str(query or "").strip()[:100]
    total = db_count_logged_messages(query)
    page_count = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(0, page), page_count - 1)
    rows = db_list_logged_messages(PAGE_SIZE, page * PAGE_SIZE, query)
    title = f"📥 الرسائل المراقبة — النتائج: {total}"
    if query:
        title += f"\nالبحث: {query}"
    title += f"\nالصفحة {page + 1}/{page_count}"
    lines = [title]
    keyboard = [[InlineKeyboardButton("🔎 بحث", callback_data="adm_monitored:search")]]
    if query:
        keyboard.append([InlineKeyboardButton("🧹 مسح البحث", callback_data="adm_monitored:0")])
    for row in rows:
        name = str(row["first_name"] or "مستخدم")
        kind = str(row["msg_type"] or "text").split(":")[-1]
        label = MESSAGE_TYPE_LABELS.get(kind, kind)
        lines.append(
            f"\n#{row['id']} · {name} · ID {row['user_id']} · {label}\n"
            f"{_format_time(row['created_at'])}\n{_short(row['message'])}"
        )
        keyboard.append(
            [
                InlineKeyboardButton(
                    f"عرض #{row['id']} — {name[:18]} ({row['user_id']})",
                    callback_data=f"adm_monitored:view:{row['id']}:{page}",
                )
            ]
        )
    if not rows:
        lines.append("\nلا توجد رسائل مطابقة." if query else "\nلا توجد رسائل محفوظة بعد.")
    navigation = []
    if page > 0:
        action = f"adm_monitored:results:{page - 1}" if query else f"adm_monitored:{page - 1}"
        navigation.append(InlineKeyboardButton("⬅️ السابق", callback_data=action))
    if (page + 1) * PAGE_SIZE < total:
        action = f"adm_monitored:results:{page + 1}" if query else f"adm_monitored:{page + 1}"
        navigation.append(InlineKeyboardButton("التالي ➡️", callback_data=action))
    if navigation:
        keyboard.append(navigation)
    keyboard.append([InlineKeyboardButton("🔙 رجوع", callback_data="adm_section:users")])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard), page, total


async def handle_monitored_search_input(update, context, text: str) -> bool:
    admin = update.effective_user
    if (
        not admin
        or admin.id not in ADMIN_IDS
        or context.user_data.get("admin_action") != "monitored_search"
    ):
        return False
    query = str(text or "").strip()[:100]
    if not query:
        await update.effective_message.reply_text(
            "أرسل كلمة أو جزءاً من الاسم/الرسالة أو معرّف المستخدم للبحث."
        )
        return True
    context.user_data.pop("admin_action", None)
    context.user_data["monitored_search"] = query
    target = context.user_data.pop("monitored_search_view", None)
    page_text, keyboard, _, _ = _monitoring_list_page(0, query)
    if target:
        try:
            await context.bot.edit_message_text(
                chat_id=int(target[0]),
                message_id=int(target[1]),
                text=page_text,
                reply_markup=keyboard,
            )
            return True
        except TelegramError:
            logger.info("Could not replace monitored-search prompt", exc_info=True)
    await update.effective_message.reply_text(page_text, reply_markup=keyboard)
    return True


async def handle_monitored_callback(update, context, data: str) -> None:
    query = update.callback_query
    admin = update.effective_user
    if not admin or admin.id not in ADMIN_IDS:
        await query.answer("هذا السجل مخصص للأدمن فقط.", show_alert=True)
        return
    parts = data.split(":")
    try:
        if data == "adm_monitored:search":
            context.user_data["admin_action"] = "monitored_search"
            context.user_data.pop("monitored_search", None)
            message = query.message
            context.user_data["monitored_search_view"] = (
                getattr(message, "chat_id", admin.id),
                getattr(message, "message_id", None),
            )
            await query.edit_message_text(
                "🔎 أرسل كلمة أو جزءاً من الاسم أو نص الرسالة أو معرّف المستخدم للبحث.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("إلغاء والعودة للسجل", callback_data="adm_monitored:0")]]
                ),
            )
            return
        if len(parts) == 2 and parts[0] == "adm_monitored":
            page = max(0, int(parts[1]))
            if page == 0:
                context.user_data.pop("monitored_search", None)
            text, keyboard, _, _ = _monitoring_list_page(page, "")
            await query.edit_message_text(text, reply_markup=keyboard)
            return
        if len(parts) == 3 and parts[:2] == ["adm_monitored", "results"]:
            search = str(context.user_data.get("monitored_search") or "")
            if not search:
                await query.edit_message_text(
                    "انتهى البحث السابق. افتح البحث من جديد.",
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton("🔎 بحث", callback_data="adm_monitored:search")]]
                    ),
                )
                return
            text, keyboard, _, _ = _monitoring_list_page(max(0, int(parts[2])), search)
            await query.edit_message_text(text, reply_markup=keyboard)
            return
        if len(parts) == 4 and parts[:2] == ["adm_monitored", "view"]:
            log_id, page = int(parts[2]), max(0, int(parts[3]))
            row = db_get_logged_message(log_id)
            if row is None:
                await query.edit_message_text(
                    "لم أجد الرسالة في السجل.",
                    reply_markup=InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton(
                                    "🔙 الرسائل المراقبة", callback_data=f"adm_monitored:{page}"
                                )
                            ]
                        ]
                    ),
                )
                return
            kind = str(row["msg_type"] or "text").split(":")[-1]
            label = MESSAGE_TYPE_LABELS.get(kind, kind)
            username = f"@{row['username']}" if row["username"] else "بدون يوزرنيم"
            text = (
                f"📥 رسالة مراقبة #{row['id']}\n"
                f"المستخدم: {row['first_name'] or 'مستخدم'} ({username})\n"
                f"ID: {row['user_id']}\nالنوع: {label}\n"
                f"التاريخ: {_format_time(row['created_at'])}\n\n{str(row['message'] or '')[:3500]}"
            )
            search = str(context.user_data.get("monitored_search") or "")
            back = f"adm_monitored:results:{page}" if search else f"adm_monitored:{page}"
            await query.edit_message_text(
                text,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "🔙 نتائج البحث" if search else "🔙 الرسائل المراقبة",
                                callback_data=back,
                            )
                        ],
                        [InlineKeyboardButton("🔙 رجوع", callback_data="adm_section:users")],
                    ]
                ),
            )
            return
    except (TypeError, ValueError):
        pass
    await query.edit_message_text(
        "بيانات سجل الرسائل غير صالحة.",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔙 الرسائل المراقبة", callback_data="adm_monitored:0")]]
        ),
    )
