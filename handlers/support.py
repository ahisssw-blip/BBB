"""Persistent support conversations whose existing Telegram message is refreshed in place."""

from __future__ import annotations

import datetime
import logging
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError

from config import ADMIN_IDS
from database import (
    db_add_support_conversation_message,
    db_clear_support_input_mode,
    db_count_support_conversations,
    db_get_or_create_support_conversation,
    db_get_pending_support_input,
    db_get_support_conversation,
    db_get_support_conversation_message_page,
    db_get_support_conversation_view,
    db_get_support_conversation_notification,
    db_list_support_conversation_notifications,
    db_list_support_conversation_views,
    db_list_support_conversations,
    db_set_support_conversation_notification,
    db_delete_support_conversation_notification,
    db_set_support_conversation_view,
)
from handlers.monitoring import capture_user_message, message_content, _copy_attachment_to_admins

logger = logging.getLogger(__name__)
PAGE_SIZE = 6
TRANSCRIPT_LIMIT = 3400


def format_conversation_time(value: str) -> str:
    try:
        parsed = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (TypeError, ValueError):
        return str(value or "وقت غير معروف")


def conversation_transcript_pages(messages, viewer_role: str = "admin") -> list[str]:
    blocks: list[str] = []
    labels = (
        {"user": "أنت", "admin": "🔰 الإدارة", "system": "النظام"}
        if viewer_role == "user"
        else {"user": "المستخدم", "admin": "🔰 الإدارة", "system": "النظام"}
    )
    body_chunk_chars = 500
    for row in messages:
        sender_role = str(row["sender_role"])
        role = escape(labels.get(sender_role, "مشارك"))
        stamp = escape(format_conversation_time(row["created_at"]))
        body = str(row["message"] or "(رسالة فارغة)")
        chunks = [body[index : index + body_chunk_chars] for index in range(0, len(body), body_chunk_chars)]
        if not chunks:
            chunks = [""]
        for index, chunk in enumerate(chunks):
            suffix = " — متابعة" if index else ""
            header = f"<b>{role}{suffix} | {stamp}</b>"
            content = escape(chunk)
            if sender_role == "admin":
                content = f"<b>{content}</b>"
                # Telegram blockquote styling gives admin replies a clear,
                # bounded card-like treatment without changing the reply text.
                blocks.append(f"<blockquote>{header}\n{content}</blockquote>")
            else:
                blocks.append(f"{header}\n{content}")
    if not blocks:
        return ["لا توجد رسائل بعد. أرسل رسالتك مباشرة هنا لبدء المحادثة."]
    pages: list[str] = []
    current = ""
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) > TRANSCRIPT_LIMIT and current:
            pages.append(current)
            current = block
        else:
            current = candidate
    if current:
        pages.append(current)
    return pages


def _view_keyboard(
    conversation_id: int, page: int, page_count: int, role: str, return_to: str = "main_menu"
) -> InlineKeyboardMarkup:
    keyboard = []
    navigation = []
    prefix = "conversation" if role == "user" else "adm_conversation"
    if page > 0:
        navigation.append(
            InlineKeyboardButton(
                "⬅️ الأقدم", callback_data=f"{prefix}:view:{conversation_id}:{page - 1}"
            )
        )
    if page + 1 < page_count:
        navigation.append(
            InlineKeyboardButton(
                "الأحدث ➡️", callback_data=f"{prefix}:view:{conversation_id}:{page + 1}"
            )
        )
    if navigation:
        keyboard.append(navigation)
    if page_count > 1:
        # Keep the number row compact on mobile while making nearby pages
        # directly reachable for both users and admins.
        window_size = min(5, page_count)
        start_page = max(0, min(page - window_size // 2, page_count - window_size))
        page_buttons = []
        for page_index in range(start_page, start_page + window_size):
            label = f"[{page_index + 1}]" if page_index == page else str(page_index + 1)
            page_buttons.append(
                InlineKeyboardButton(
                    label,
                    callback_data=f"{prefix}:view:{conversation_id}:{page_index}",
                )
            )
        keyboard.append(page_buttons)
    if role == "user":
        keyboard.append(
            [
                InlineKeyboardButton(
                    "🔙 رجوع",
                    callback_data=return_to
                    if return_to in ("main_menu", "private_sub")
                    else "main_menu",
                )
            ]
        )
    else:
        keyboard.append(
            [
                InlineKeyboardButton(
                    "✍️ إرسال رد", callback_data=f"adm_conversation:send:{conversation_id}"
                )
            ]
        )
        keyboard.append(
            [InlineKeyboardButton("📬 قائمة المحادثات", callback_data="adm_conversations:0")]
        )
        keyboard.append([InlineKeyboardButton("🔙 رجوع", callback_data="adm_section:users")])
    return InlineKeyboardMarkup(keyboard)


def _conversation_display(
    conversation_id: int,
    message,
    page: int,
    chunk_index: int,
    page_count: int,
    role: str,
    return_to: str = "main_menu",
) -> tuple[str, InlineKeyboardMarkup, int]:
    if message is None:
        transcript = "لا توجد رسائل بعد. أرسل رسالتك مباشرة هنا لبدء المحادثة."
    else:
        message_data = dict(message)
        body = str(message_data.get("message") or "(رسالة فارغة)")
        message_data["message"] = body[chunk_index * 500 : (chunk_index + 1) * 500]
        transcript = conversation_transcript_pages([message_data], role)[0]
    header = "المحادثة مع الدعم" if role == "user" else f"محادثة الدعم #{conversation_id}"
    text = (
        f"📬 <b>{escape(header)}</b>\n<b>  ⬤ اكـتـب رسـالـة ✍️ …</b>\n"
        f"سجل الرسائل — الصفحة {page + 1}/{page_count}\n\n"
        "ـ‏▬▬▬▬▬▬▬▬▬▬▬‏▬‏▬▬‏▬‏▬\n\n"
        f"{transcript}"
    )
    return text, _view_keyboard(conversation_id, page, page_count, role, return_to), page


def _query_message_id(query) -> int | None:
    return getattr(getattr(query, "message", None), "message_id", None)


async def _show_user_conversation(
    query, context, user, conversation_id: int, page: int = -1
) -> None:
    conversation = db_get_support_conversation(conversation_id)
    if conversation is None or int(conversation["user_id"]) != int(user.id):
        await query.edit_message_text(
            "لم أجد محادثتك في سجلّك.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("فتح المحادثة 📬", callback_data="support")],
                    [InlineKeyboardButton("🔙 رجوع", callback_data="main_menu")],
                ]
            ),
        )
        return
    message, page, chunk_index, page_count = db_get_support_conversation_message_page(
        conversation_id, page
    )
    return_to = context.user_data.get("support_return_to", "main_menu")
    text, keyboard, shown_page = _conversation_display(
        conversation_id, message, page, chunk_index, page_count, "user", return_to
    )
    try:
        await query.edit_message_text(
            text,
            reply_markup=keyboard,
            parse_mode="HTML",
        )
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            raise
    message_id = _query_message_id(query)
    if message_id:
        db_set_support_conversation_view(
            conversation_id, "user", user.id, user.id, message_id, True
        )


async def start_support_conversation(update, context, user) -> None:
    """Open support immediately from /start support deep links."""
    context.user_data["support_return_to"] = "main_menu"
    conversation = db_get_or_create_support_conversation(
        user.id, user.username or "", user.first_name or ""
    )
    conversation_id = int(conversation["id"])
    message, page, chunk_index, page_count = db_get_support_conversation_message_page(
        conversation_id, -1
    )
    text, keyboard, _ = _conversation_display(
        conversation_id, message, page, chunk_index, page_count, "user"
    )
    source_message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if source_message is None:
        return
    try:
        await source_message.delete()
    except TelegramError:
        logger.info(
            "Could not delete /start support message for user_id=%s", user.id, exc_info=True
        )
    sent = await context.bot.send_message(
        chat_id=user.id,
        text=text,
        reply_markup=keyboard,
        parse_mode="HTML",
    )
    message_id = getattr(sent, "message_id", None)
    if message_id:
        db_set_support_conversation_view(
            conversation_id, "user", user.id, user.id, message_id, True
        )


async def _show_admin_conversation(
    query, context, admin, conversation_id: int, page: int = -1
) -> None:
    conversation = db_get_support_conversation(conversation_id)
    if conversation is None:
        await query.edit_message_text(
            "لم أجد هذه المحادثة.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("📬 قائمة المحادثات", callback_data="adm_conversations:0")]]
            ),
        )
        return
    message, page, chunk_index, page_count = db_get_support_conversation_message_page(
        conversation_id, page
    )
    text, keyboard, shown_page = _conversation_display(
        conversation_id, message, page, chunk_index, page_count, "admin"
    )
    display_name = (
        " ".join(
            part
            for part in (
                str(conversation["first_name"] or ""),
                ("@" + str(conversation["username"])) if conversation["username"] else "",
            )
            if part
        )
        or "مستخدم"
    )
    text = f"المستخدم: {escape(display_name)} — ID: {conversation['user_id']}\n" + text
    await query.edit_message_text(text, reply_markup=keyboard, parse_mode="HTML")
    message_id = _query_message_id(query)
    if message_id:
        db_set_support_conversation_view(
            conversation_id, "admin", admin.id, admin.id, message_id, False
        )


async def _show_admin_conversations(query, page: int = 0, search: str = "") -> None:
    page = max(0, page)
    offset = page * PAGE_SIZE
    total = db_count_support_conversations(search)
    conversations = db_list_support_conversations(search, PAGE_SIZE, offset)
    lines = [f"📬 محادثات الدعم — العدد: {total}"]
    keyboard = []
    for conversation in conversations:
        role = str(conversation["last_sender_role"])
        last_from = (
            "آخر رسالة من المستخدم"
            if role == "user"
            else "آخر رد من الإدارة"
            if role == "admin"
            else "لم تبدأ الرسائل"
        )
        snippet = " ".join(str(conversation["last_message"] or "").split())[:100]
        name = str(conversation["first_name"] or "مستخدم")
        lines.append(
            f"\n{name} — ID: {conversation['user_id']}\n"
            f"{last_from} | {format_conversation_time(conversation['updated_at'])}\n"
            f"{snippet}"
        )
        keyboard.append(
            [
                InlineKeyboardButton(
                    f"💬 {name[:24]} — {conversation['user_id']}",
                    callback_data=f"adm_conversation:view:{conversation['id']}:-1",
                )
            ]
        )
    if not conversations:
        lines.append("\nلا توجد محادثات حتى الآن.")
    navigation = []
    if page > 0:
        navigation.append(
            InlineKeyboardButton("⬅️ السابق", callback_data=f"adm_conversations:{page - 1}")
        )
    if (page + 1) * PAGE_SIZE < total:
        navigation.append(
            InlineKeyboardButton("التالي ➡️", callback_data=f"adm_conversations:{page + 1}")
        )
    if navigation:
        keyboard.append(navigation)
    keyboard.append([InlineKeyboardButton("🔙 رجوع", callback_data="adm_section:users")])
    await query.edit_message_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(keyboard))


async def handle_support_user_callback(update, context, data: str) -> None:
    query = update.callback_query
    user = update.effective_user
    db_clear_support_input_mode("user", user.id)
    if data in ("support", "support:private") or data.startswith("ticket:"):
        context.user_data["support_return_to"] = (
            "private_sub" if data == "support:private" else "main_menu"
        )
        conversation = db_get_or_create_support_conversation(
            user.id, user.username or "", user.first_name or ""
        )
        await _show_user_conversation(query, context, user, int(conversation["id"]), -1)
        view = db_get_support_conversation_view(int(conversation["id"]), "user", user.id)
        if view:
            db_set_support_conversation_view(
                int(conversation["id"]),
                "user",
                user.id,
                int(view["chat_id"]),
                int(view["message_id"]),
                True,
            )
        return
    parts = data.split(":")
    try:
        if len(parts) == 3 and parts[0] == "conversation" and parts[1] == "notify":
            await _open_notification_conversation(query, context, user, int(parts[2]), "user")
            return
        if len(parts) == 4 and parts[0] == "conversation" and parts[1] == "view":
            await _show_user_conversation(query, context, user, int(parts[2]), int(parts[3]))
            return
        if len(parts) == 3 and parts[0] == "conversation" and parts[1] == "send":
            conversation_id = int(parts[2])
            conversation = db_get_support_conversation(conversation_id)
            if conversation is None or int(conversation["user_id"]) != int(user.id):
                await query.edit_message_text("لم أجد محادثتك في سجلّك.")
                return
            prompt = "أرسل رسالتك الآن. سيحفظها البوت في المحادثة ثم يحذفها من هذه الدردشة."
            await query.edit_message_text(
                prompt,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "إلغاء والعودة للمحادثة",
                                callback_data=f"conversation:cancel:{conversation_id}",
                            )
                        ]
                    ]
                ),
            )
            message_id = _query_message_id(query)
            if message_id:
                db_set_support_conversation_view(
                    conversation_id, "user", user.id, user.id, message_id, True
                )
            return
        if len(parts) == 3 and parts[0] == "conversation" and parts[1] == "cancel":
            conversation_id = int(parts[2])
            await _show_user_conversation(query, context, user, conversation_id, -1)
            return
    except (TypeError, ValueError):
        pass
    await query.edit_message_text("تعذر فتح المحادثة. استخدم زر تواصل معنا من القائمة الرئيسية.")


async def handle_support_admin_callback(update, context, data: str) -> None:
    query = update.callback_query
    admin = update.effective_user
    db_clear_support_input_mode("admin", admin.id)
    if data.startswith(("adm_tickets:", "adm_ticket:")):
        await _show_admin_conversations(query, 0)
        return
    parts = data.split(":")
    try:
        if parts[0] == "adm_conversations" and len(parts) == 2:
            await _show_admin_conversations(query, int(parts[1]))
            return
        if parts[0] != "adm_conversation" or len(parts) < 3:
            raise ValueError
        action = parts[1]
        conversation_id = int(parts[2])
        if action == "notify" and len(parts) == 3:
            await _open_notification_conversation(query, context, admin, conversation_id, "admin")
            return
        if action == "view" and len(parts) == 4:
            await _show_admin_conversation(query, context, admin, conversation_id, int(parts[3]))
            return
        conversation = db_get_support_conversation(conversation_id)
        if conversation is None:
            await query.edit_message_text(
                "لم أجد هذه المحادثة.",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "📬 قائمة المحادثات", callback_data="adm_conversations:0"
                            )
                        ]
                    ]
                ),
            )
            return
        if action == "send":
            prompt = f"اكتب ردك للمحادثة مع المستخدم {conversation['user_id']}. سيُحفظ في السجل وتُحذف رسالتك بعد حفظها."
            await query.edit_message_text(
                prompt,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "إلغاء والعودة للمحادثة",
                                callback_data=f"adm_conversation:cancel:{conversation_id}",
                            )
                        ]
                    ]
                ),
            )
            message_id = _query_message_id(query)
            if message_id:
                db_set_support_conversation_view(
                    conversation_id, "admin", admin.id, admin.id, message_id, True
                )
            return
        if action == "cancel":
            await _show_admin_conversation(query, context, admin, conversation_id, -1)
            return
    except (TypeError, ValueError):
        pass
    await query.edit_message_text(
        "بيانات المحادثة غير صالحة.",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("📬 قائمة المحادثات", callback_data="adm_conversations:0")]]
        ),
    )


async def _edit_saved_view(context, conversation_id: int, role: str, viewer_id: int) -> bool:
    view = db_get_support_conversation_view(conversation_id, role, viewer_id)
    conversation = db_get_support_conversation(conversation_id)
    if view is None or conversation is None:
        return False
    message, page, chunk_index, page_count = db_get_support_conversation_message_page(
        conversation_id, -1
    )
    return_to = (
        context.user_data.get("support_return_to", "main_menu") if role == "user" else "main_menu"
    )
    text, keyboard, _ = _conversation_display(
        conversation_id, message, page, chunk_index, page_count, role, return_to
    )
    if role == "admin":
        display_name = (
            " ".join(
                part
                for part in (
                    str(conversation["first_name"] or ""),
                    ("@" + str(conversation["username"])) if conversation["username"] else "",
                )
                if part
            )
            or "مستخدم"
        )
        text = f"المستخدم: {escape(display_name)} — ID: {conversation['user_id']}\n" + text
    try:
        await context.bot.edit_message_text(
            chat_id=int(view["chat_id"]),
            message_id=int(view["message_id"]),
            text=text,
            reply_markup=keyboard,
            parse_mode="HTML",
        )
        return True
    except TelegramError:
        logger.info(
            "Could not refresh saved %s conversation view conversation_id=%s viewer_id=%s",
            role,
            conversation_id,
            viewer_id,
            exc_info=True,
        )
        return False


async def _send_fallback_conversation_view(
    context, conversation_id: int, role: str, viewer_id: int
) -> bool:
    conversation = db_get_support_conversation(conversation_id)
    if conversation is None:
        return False
    message, page, chunk_index, page_count = db_get_support_conversation_message_page(
        conversation_id, -1
    )
    return_to = (
        context.user_data.get("support_return_to", "main_menu") if role == "user" else "main_menu"
    )
    text, keyboard, _ = _conversation_display(
        conversation_id, message, page, chunk_index, page_count, role, return_to
    )
    if role == "admin":
        name = str(conversation["first_name"] or "مستخدم")
        text = f"المستخدم: {escape(name)} — ID: {conversation['user_id']}\n" + text
    try:
        sent = await context.bot.send_message(
            chat_id=viewer_id, text=text, reply_markup=keyboard, parse_mode="HTML"
        )
        message_id = getattr(sent, "message_id", None)
        if message_id:
            db_set_support_conversation_view(
                conversation_id, role, viewer_id, viewer_id, message_id, False
            )
        return bool(message_id)
    except TelegramError:
        logger.info(
            "Could not send fallback conversation view conversation_id=%s viewer_id=%s",
            conversation_id,
            viewer_id,
            exc_info=True,
        )
        return False


async def _refresh_counterparts(context, conversation_id: int, sender_role: str) -> None:
    recipient_role = "admin" if sender_role == "user" else "user"
    if recipient_role == "admin":
        viewers = db_list_support_conversation_views(conversation_id, "admin")
        for view in viewers:
            await _edit_saved_view(context, conversation_id, "admin", int(view["viewer_id"]))
    else:
        conversation = db_get_support_conversation(conversation_id)
        if conversation is not None:
            await _edit_saved_view(context, conversation_id, "user", int(conversation["user_id"]))
    await _notify_conversation_arrival(context, conversation_id, sender_role)


async def _retire_support_notifications(context, conversation_id: int, recipient_role: str) -> None:
    """Close the current unread alert when its recipient sends a reply."""
    for notification in db_list_support_conversation_notifications(conversation_id, recipient_role):
        try:
            count = int(notification["message_count"])
            await context.bot.edit_message_text(
                chat_id=int(notification["chat_id"]),
                message_id=int(notification["message_id"]),
                text=f"✅ تم الرد على {count} رسالة في هذه المحادثة.",
            )
        except TelegramError:
            logger.info(
                "Could not close old support notification conversation_id=%s recipient_id=%s",
                conversation_id,
                notification["recipient_id"],
                exc_info=True,
            )
        finally:
            db_delete_support_conversation_notification(
                conversation_id, recipient_role, int(notification["recipient_id"])
            )


async def _open_notification_conversation(
    query, context, viewer, conversation_id: int, role: str
) -> None:
    """Open the thread in its saved card while leaving the alert available for updates."""
    conversation = db_get_support_conversation(conversation_id)
    if conversation is None or (role == "user" and int(conversation["user_id"]) != int(viewer.id)):
        await query.answer("لم أجد هذه المحادثة.", show_alert=True)
        return
    message, page, chunk_index, page_count = db_get_support_conversation_message_page(
        conversation_id, -1
    )
    return_to = (
        context.user_data.get("support_return_to", "main_menu") if role == "user" else "main_menu"
    )
    text, keyboard, _ = _conversation_display(
        conversation_id, message, page, chunk_index, page_count, role, return_to
    )
    if role == "admin":
        display_name = (
            " ".join(
                part
                for part in (
                    str(conversation["first_name"] or ""),
                    ("@" + str(conversation["username"])) if conversation["username"] else "",
                )
                if part
            )
            or "مستخدم"
        )
        text = f"المستخدم: {escape(display_name)} — ID: {conversation['user_id']}\n" + text
    view = db_get_support_conversation_view(conversation_id, role, int(viewer.id))
    saved_message_id = None
    if view:
        try:
            await context.bot.edit_message_text(
                chat_id=int(view["chat_id"]),
                message_id=int(view["message_id"]),
                text=text,
                reply_markup=keyboard,
                parse_mode="HTML",
            )
            saved_message_id = int(view["message_id"])
        except TelegramError:
            logger.info(
                "Could not reopen saved support card conversation_id=%s",
                conversation_id,
                exc_info=True,
            )
    if saved_message_id is None:
        sent = await context.bot.send_message(
            chat_id=int(viewer.id), text=text, reply_markup=keyboard, parse_mode="HTML"
        )
        saved_message_id = int(sent.message_id)
    db_set_support_conversation_view(
        conversation_id,
        role,
        int(viewer.id),
        int(viewer.id),
        saved_message_id,
        role == "user",
    )
    await query.answer()


async def _notify_conversation_arrival(context, conversation_id: int, sender_role: str) -> None:
    conversation = db_get_support_conversation(conversation_id)
    if conversation is None:
        return

    # A reply ends the previous unread burst for its sender. The next message
    # in the other direction starts a fresh alert rather than reusing the old one.
    await _retire_support_notifications(context, conversation_id, sender_role)

    latest_message, _, _, _ = db_get_support_conversation_message_page(conversation_id, -1)
    snippet = (
        " ".join(str(latest_message["message"] or "").split())[:180]
        if latest_message
        else ""
    )
    if sender_role == "user":
        display_name = (
            " ".join(
                part
                for part in (
                    str(conversation["first_name"] or ""),
                    ("@" + str(conversation["username"])) if conversation["username"] else "",
                )
                if part
            )
            or "مستخدم"
        )
        recipients = [("admin", int(admin_id)) for admin_id in ADMIN_IDS]
        callback_data = f"adm_conversation:notify:{conversation_id}"
    else:
        recipients = [("user", int(conversation["user_id"]))]
        callback_data = f"conversation:notify:{conversation_id}"

    for role, recipient_id in recipients:
        state = db_get_support_conversation_notification(conversation_id, role, recipient_id)
        count = (
            int(state["message_count"]) + 1 if state and state["sender_role"] == sender_role else 1
        )
        if sender_role == "user":
            text = (
                f"🔔 رسالة دعم جديدة من {display_name} (ID: {conversation['user_id']})\n"
                f"عدد الرسائل الجديدة: {count}"
            )
            if snippet:
                text += f"\n{snippet}"
        else:
            count_text = (
                "وصل رد جديد" if count == 1 else "وصل ردّان" if count == 2 else f"وصل {count} ردود"
            )
            text = f"🔔 {count_text} من الإدارة في محادثة الدعم."
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("فتح المحادثة 📬", callback_data=callback_data)]]
        )

        if state and state["sender_role"] == sender_role:
            try:
                await context.bot.edit_message_text(
                    chat_id=int(state["chat_id"]),
                    message_id=int(state["message_id"]),
                    text=text,
                    reply_markup=markup,
                )
                db_set_support_conversation_notification(
                    conversation_id,
                    role,
                    recipient_id,
                    sender_role,
                    int(state["chat_id"]),
                    int(state["message_id"]),
                    count,
                )
                continue
            except TelegramError:
                logger.info(
                    "Could not update support notification conversation_id=%s recipient_id=%s; sending a replacement",
                    conversation_id,
                    recipient_id,
                    exc_info=True,
                )

        try:
            sent = await context.bot.send_message(
                chat_id=recipient_id, text=text, reply_markup=markup
            )
            db_set_support_conversation_notification(
                conversation_id,
                role,
                recipient_id,
                sender_role,
                recipient_id,
                int(sent.message_id),
                count,
            )
        except TelegramError:
            logger.info(
                "Could not send support arrival notification conversation_id=%s recipient_id=%s",
                conversation_id,
                recipient_id,
                exc_info=True,
            )


async def _delete_input_message(update) -> None:
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if message is None:
        return
    try:
        await message.delete()
    except TelegramError:
        logger.info(
            "Support input saved, but Telegram did not allow deleting the submitted message",
            exc_info=True,
        )


async def handle_support_user_input(update, context, text: str) -> bool:
    user = update.effective_user
    conversation = db_get_pending_support_input("user", user.id)
    if conversation is None:
        return False
    message, kind = message_content(getattr(update, "effective_message", None))
    message = str(text or "").strip() or message
    if not message or len(message) > 3500:
        view = db_get_support_conversation_view(int(conversation["id"]), "user", user.id)
        if view:
            try:
                error_text = (
                    "اكتب رسالة غير فارغة لا تتجاوز 3500 حرف، أو ألغِ الإرسال من الزر أدناه."
                )
                await context.bot.edit_message_text(
                    chat_id=int(view["chat_id"]),
                    message_id=int(view["message_id"]),
                    text=error_text,
                    reply_markup=InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton(
                                    "إلغاء والعودة للمحادثة",
                                    callback_data=f"conversation:cancel:{conversation['id']}",
                                )
                            ]
                        ]
                    ),
                )
            except TelegramError:
                pass
        return True
    conversation_id = int(conversation["id"])
    if not db_add_support_conversation_message(conversation_id, user.id, "user", message):
        return True
    await capture_user_message(
        update, context, user, source="support", notify_admins=False, delete_original=False
    )
    if kind not in {"text", "forwarded", "unknown"}:
        await _copy_attachment_to_admins(update, context, user, kind)
    await _delete_input_message(update)
    if not await _edit_saved_view(context, conversation_id, "user", user.id):
        await _send_fallback_conversation_view(context, conversation_id, "user", user.id)
    view = db_get_support_conversation_view(conversation_id, "user", user.id)
    if view:
        db_set_support_conversation_view(
            conversation_id, "user", user.id, int(view["chat_id"]), int(view["message_id"]), True
        )
    await _refresh_counterparts(context, conversation_id, "user")
    return True


async def handle_support_admin_input(update, context, text: str) -> bool:
    admin = update.effective_user
    conversation = db_get_pending_support_input("admin", admin.id)
    if conversation is None:
        return False
    message = (text or "").strip()
    if not message or len(message) > 3500:
        view = db_get_support_conversation_view(int(conversation["id"]), "admin", admin.id)
        if view:
            try:
                await context.bot.edit_message_text(
                    chat_id=int(view["chat_id"]),
                    message_id=int(view["message_id"]),
                    text="اكتب رداً غير فارغ لا يتجاوز 3500 حرف، أو ألغِ الإرسال من الزر أدناه.",
                    reply_markup=InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton(
                                    "إلغاء والعودة للمحادثة",
                                    callback_data=f"adm_conversation:cancel:{conversation['id']}",
                                )
                            ]
                        ]
                    ),
                )
            except TelegramError:
                pass
        return True
    conversation_id = int(conversation["id"])
    if not db_add_support_conversation_message(conversation_id, admin.id, "admin", message):
        return True
    db_clear_support_input_mode("admin", admin.id)
    await _delete_input_message(update)
    if not await _edit_saved_view(context, conversation_id, "admin", admin.id):
        await _send_fallback_conversation_view(context, conversation_id, "admin", admin.id)
    await _refresh_counterparts(context, conversation_id, "admin")
    return True
