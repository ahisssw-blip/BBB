"""User-facing command, message, and callback handlers."""

import asyncio
import hashlib
import logging
import sqlite3
import time
import datetime
from html import escape
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MessageEntity,
    ReplyKeyboardRemove,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes
from telegram.helpers import escape_markdown

from config import (
    ADMIN_IDS,
    SUBS,
    WALLETS,
    BTNS,
    load_single_private_channels,
)
from database import (
    db_upsert_user,
    is_user_banned,
    db_set_banned,
    db_broadcast_targets,
    db_create_broadcast,
    db_upsert_linked_channel,
    db_is_vip_active,
    db_find_user_id_by_username,
    db_get_variable_payment_details,
    db_get_subscription_status,
    db_redeem_gift_code,
    db_grant_subscription_silently,
    db_save_user_phone,
    db_has_approved_gift_request,
    db_get_approved_gift_offer,
    db_record_gift_phone,
    db_get_monitoring_enabled,
    db_clear_support_input_mode,
    db_clear_phone_confirmation_keyboard,
    db_is_phone_confirmation_keyboard_pending,
    db_mark_phone_confirmation_keyboard_shown,
)
from handlers.admin import (
    handle_admin_callback,
    edit_admin_panel_message,
    push_admin_view_snapshot,
    payments_view,
    handle_payment_rejection_input,
    handle_partial_payment_acceptance_input,
    handle_subscription_admin_input,
    handle_gift_admin_input,
    user_activity_view,
)
from database import db_get_user_for_ban
from handlers.common import (
    build_channels_keyboard,
    build_public_channels_keyboard,
    run_broadcast,
    safe_edit_message_text,
    safe_send,
    phone_confirmation_keyboard,
    send_phone_confirmation,
    mark_phone_keyboard_removal_target,
)
from handlers.referrals import (
    REFERRAL_START_PAYLOAD,
    handle_referral_admin_input,
    handle_referral_callback,
    show_referrals,
)
from handlers.payment import (
    handle_temporary_payment_start,
    process_payment_gateway_admin_input,
    process_payment_submission,
    restore_temporary_payment_session,
)
from locales import TEXT
from handlers.support import (
    handle_support_user_callback,
    handle_support_user_input,
    handle_support_admin_input,
    start_support_conversation,
)
from handlers.monitoring import (
    capture_user_message,
    handle_monitored_search_input,
    message_kind,
    monitoring_notice_due,
)
from handlers.offers import (
    offer_admin_text_input,
    offer_user_receipt_input,
    offer_user_callback,
    offer_user_text_input,
    start_offer_from_deeplink,
)
from utils.anti_spam import is_spamming, spam_warned, SPAM_MUTE_SECONDS

logger = logging.getLogger(__name__)


async def cancel_phone_confirmation_on_interaction(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Remove a displayed phone keyboard when the user chooses another action."""
    user = getattr(update, "effective_user", None)
    chat = getattr(update, "effective_chat", None)
    if not user or not chat or getattr(chat, "type", "") != "private":
        return

    callback = getattr(update, "callback_query", None)
    if callback and (callback.data or "") == "phone_share:show":
        return
    message = getattr(update, "message", None)
    if message and getattr(message, "contact", None):
        return

    message_text = (getattr(message, "text", "") or "").strip()
    command = message_text.split(maxsplit=1)[0].split("@", 1)[0].lower() if message_text else ""
    is_start_command = command == "/start"
    keyboard_pending = await asyncio.to_thread(
        db_is_phone_confirmation_keyboard_pending, user.id
    )
    if not keyboard_pending and not is_start_command:
        return

    context.user_data.pop("phone_confirmation_pending", None)
    context.user_data.pop("gift_waiting_phone", None)
    context.user_data.pop("gift_offer_url", None)
    context.user_data["_phone_confirmation_cancelled_update_id"] = getattr(
        update, "update_id", None
    )
    mark_phone_keyboard_removal_target(user.id)


async def clear_waiting_inputs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reset transient input state on commands; clear relevant modes on callbacks."""
    user = getattr(update, "effective_user", None)
    if user is None:
        return

    user_data = context.user_data
    update_id = getattr(update, "update_id", None)
    if update_id is not None and user_data.get("_input_cleanup_update_id") == update_id:
        return
    if update_id is not None:
        user_data["_input_cleanup_update_id"] = update_id
    callback = getattr(update, "callback_query", None)
    callback_data = getattr(callback, "data", "") or ""
    if callback_data == "phone_share:show":
        return
    if getattr(update, "message", None) is not None:
        # A slash command acts like a per-user reset: discard every transient
        # prompt/workflow value but keep this update's idempotence marker.
        user_data.clear()
        if update_id is not None:
            user_data["_input_cleanup_update_id"] = update_id
    else:
        user_data["waiting_code"] = False
        for key in (
            "gift_waiting_code",
            "gift_waiting_phone",
            "gift_offer_url",
            "temporary_payment_token",
            "pay_method",
            "sub_type",
            "offer_waiting_payment_id",
            "payment_rejection",
            "payment_partial_acceptance",
            "subscription_revoke_reason",
            "support_action",
        ):
            user_data.pop(key, None)

        if not (
            user.id in ADMIN_IDS and callback_data.startswith(("bcast:", "adm_gift:"))
        ):
            user_data.pop("admin_action", None)
            user_data.pop("replying_to_user", None)
        # This button is an explicit alternative to typing the optional description.
        if callback_data != "offer_admin:skip_details":
            user_data.pop("offer_admin_flow", None)

    role = "admin" if user.id in ADMIN_IDS else "user"
    try:
        await asyncio.to_thread(db_clear_support_input_mode, role, user.id)
    except sqlite3.OperationalError as exc:
        if "no such table: support_conversation_views" not in str(exc).lower():
            raise
        logger.debug("Support input mode table is not initialized yet")


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    await clear_waiting_inputs(update, context)
    context.user_data.pop("offer_waiting_payment_id", None)
    context.user_data.pop("temporary_payment_token", None)
    context.user_data.pop("pay_method", None)
    context.user_data.pop("sub_type", None)
    context.user_data.pop("admin_action", None)
    context.user_data.pop("replying_to_user", None)
    context.user_data.pop("broadcast_temp_minutes", None)
    context.user_data.pop("broadcast_flow", None)
    context.user_data.pop("support_action", None)
    await asyncio.to_thread(db_upsert_user, user)

    if await asyncio.to_thread(is_user_banned, user.id):
        await update.message.reply_text(TEXT["banned_notice"])
        return

    if context.args and await start_offer_from_deeplink(update, context, context.args[0]):
        return

    if context.args and context.args[0] == REFERRAL_START_PAYLOAD:
        await show_referrals(update, context)
        return

    if context.args and await handle_temporary_payment_start(update, context, context.args[0]):
        return

    if context.args and context.args[0] == "support":
        await start_support_conversation(update, context, user)
        return

    if context.args and context.args[0] == "payment_details":
        details = db_get_variable_payment_details()
        if not details.get("text"):
            await update.message.reply_text(
                "لم يتم إعداد تفاصيل الاشتراك بعد. تواصل مع الأدمن.\n@VNBNV"
            )
            return
        try:
            entities = [
                MessageEntity.de_json(item, context.bot) for item in details.get("entities", [])
            ]
        except Exception:
            logger.exception("Could not restore Telegram formatting entities for payment details")
            entities = []
        keyboard = None
        if details.get("url"):
            keyboard = InlineKeyboardMarkup(
                [[InlineKeyboardButton("فتح الرابط", url=details["url"])]]
            )
        await update.message.reply_text(
            details["text"],
            entities=entities or None,
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
        return

    if context.args and context.args[0] == "private_channels":
        await show_single_private_sub(update, context)
        return
    # ─── الشاشة الرئيسية: ترحيب + قنوات عامة فورية ───
    welcome_text = TEXT["welcome"].format(first_name=escape_markdown(user.first_name or ""))
    await update.message.reply_text(
        welcome_text, reply_markup=build_channels_keyboard(), parse_mode=ParseMode.MARKDOWN
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    await clear_waiting_inputs(update, context)
    context.user_data.pop("temporary_payment_token", None)
    context.user_data.pop("pay_method", None)
    context.user_data.pop("sub_type", None)
    context.user_data.pop("admin_action", None)
    context.user_data.pop("replying_to_user", None)
    context.user_data.pop("broadcast_temp_minutes", None)
    context.user_data.pop("broadcast_flow", None)
    context.user_data.pop("support_action", None)
    if await asyncio.to_thread(is_user_banned, user.id):
        await update.message.reply_text(TEXT["banned_notice"])
        return
    if user.id in ADMIN_IDS:
        help_text = (
            "🛡 *أوامر الأدمن:*\n\n"
            "ـ `/admin` - لوحة التحكم الشاملة\n"
            "`بث [نص]` - معاينة رسالة جماعية ثم تأكيد إرسالها\n"
            "`رد [آيدي] [نص]` - رد مباشر على مستخدم"
        )
    else:
        help_text = (
            "👋 مرحباً بك في *الـبـوت الـرسـمـي الأول* الخاص بنا.\n\n\n"
            "● يمكنك من خلال هذا البوت الإنضمام لقنواتنا المجانية بسهولة.\n\n"
            "● ويمكنك أيضاً الإشتراك بقنواتنا الخاصة المدفوعة.\n\n"
            "‏▬▬▬▬▬▬▬▬▬▬▬‏▬‏▬\n\n"
            "🟢 للدعم، اختر «تواصل معنا» من القائمة الرئيسية.\n"
            "يتم الرد عليك خلال دقائق.\n\n"
            "🔰"
        )
    await update.message.reply_text(help_text, parse_mode=ParseMode.MARKDOWN)


async def cancel_pending_admin_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    user = update.effective_user
    if not user or user.id not in ADMIN_IDS:
        return

    cancelled_action = context.user_data.pop("admin_action", None)
    cancelled_minutes = context.user_data.pop("broadcast_temp_minutes", None)
    cancelled_flow = context.user_data.pop("broadcast_flow", None)
    cancelled_reply = context.user_data.pop("replying_to_user", None)

    if (
        cancelled_action
        or cancelled_minutes is not None
        or cancelled_flow is not None
        or cancelled_reply is not None
    ):
        await update.message.reply_text(
            "تم إلغاء العملية السابقة. أرسل /admin للعودة إلى لوحة الأدمن."
        )


async def show_private_sub_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """قائمة الاشتراك بالقنوات الخاصة مع أزرار الدفع"""
    sub = SUBS.get("VIP", {})
    price_usd = sub.get("price_usd", 50)
    label = sub.get("label", "👑 اشتراك VIP المميز 👑")

    kbd = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🔑🔓الاشـتـراك الـفـوري🔓🔑",
                    callback_data="meth_usdt",
                    style="success",
                )
            ],
            [
                InlineKeyboardButton(
                    BTNS.get("btn_back", "🔙 رجــوع"), callback_data="main_menu"
                )
            ],
        ]
    )

    text = (
        f"💎 *{label}*\n\n"
        f"💰 السعر: *{price_usd}$*\n\n"
        "● اضغط «الاشتراك الفوري» لعرض تفاصيل الدفع وإتمام الاشتراك عبر USDT."
    )

    if update.callback_query:
        await update.callback_query.edit_message_text(
            text, reply_markup=kbd, parse_mode=ParseMode.MARKDOWN
        )
    else:
        await update.message.reply_text(text, reply_markup=kbd, parse_mode=ParseMode.MARKDOWN)


async def show_subscription_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """عرض الحالة العامة للاشتراك وتفاصيل الدفعة الجزئية مباشرة."""
    user = update.effective_user
    status = db_get_subscription_status(user.id)
    state = str(status.get("status") or "none").lower()
    payment = status.get("payment_status") or {}
    partial_payment = bool(
        payment.get("enabled") and str(payment.get("remaining_amount") or "").strip()
    )
    if state == "active":
        if status.get("is_permanent"):
            expiry = "دائم — لا يوجد تاريخ انتهاء"
            duration = "دائم"
        else:
            expires_at = status.get("expires_at")
            try:
                expiry_date = datetime.datetime.fromisoformat(str(expires_at)).astimezone(
                    datetime.timezone.utc
                )
                remaining_days = max(
                    0,
                    (expiry_date.date() - datetime.datetime.now(datetime.timezone.utc).date()).days,
                )
                expiry = expiry_date.strftime("%Y-%m-%d")
                duration = f"متبقي {remaining_days} يومًا"
            except (TypeError, ValueError):
                expiry, duration = "غير محدد", "غير محدد"
        status_label = "مشترك VIP — دفعة جزئية" if partial_payment else "مشترك VIP"
        next_step = (
            "الاشتراك مفعّل، لكن يُرجى التواصل مع الإدارة لإكمال المبلغ المتبقي."
            if partial_payment
            else "لا يلزم إجراء الآن؛ يمكنك العودة عند الحاجة."
        )
        text = (
            "📋 <b>حالة اشتراكك</b>\n\n"
            f"الحالة: ✅ <b>{status_label}</b>\n"
            f"المدة: {duration}\n"
            f"تاريخ الانتهاء: {expiry}\n\n"
            f"➡️ <b>الخطوة التالية:</b> {next_step}"
        )
    elif state == "expired":
        text = (
            "📋 <b>حالة اشتراكك</b>\n\nالحالة: ⏰ <b>منتهي</b>\n"
            "➡️ <b>الخطوة التالية:</b> تواصل مع الإدارة لطلب التجديد."
        )
    elif state in {"revoked", "cancelled"}:
        text = (
            "📋 <b>حالة اشتراكك</b>\n\nالحالة: ❌ <b>غير فعال</b>\n"
            "➡️ <b>الخطوة التالية:</b> تواصل مع الإدارة لطلب إعادة التفعيل."
        )
    elif state == "pending":
        text = (
            "📋 <b>حالة اشتراكك</b>\n\nالحالة: ⏳ <b>قيد المعالجة</b>\n"
            "➡️ <b>الخطوة التالية:</b> انتظر مراجعة الإدارة وإكمال الدفع."
        )
    else:
        text = (
            "📋 <b>حالة اشتراكك</b>\n\nالحالة: ❌ <b>غير مشترك</b>\n"
            "➡️ <b>الخطوة التالية:</b> اختر طريقة الاشتراك المناسبة أو تواصل مع الإدارة."
        )
    if partial_payment:
        currency = escape(str(payment.get("currency") or "USD"))
        text += (
            "\n\n<b>تفاصيل الدفعة الجزئية</b>\n"
            f"ـ● دفعت: <b>{escape(str(payment.get('paid_amount') or '0'))} {currency}</b>\n"
            f"ـ● المبلغ المتبقي: <b>{escape(str(payment.get('remaining_amount')))} {currency}</b>"
        )
        payment_note = str(payment.get("note") or "").strip()
        if payment_note:
            text += f"\n📝 <b>ملاحظة:</b> {escape(payment_note)}"
    pending_payment = (payment.get("enabled") or state == "pending") and not partial_payment
    keyboard_rows = []
    if pending_payment:
        keyboard_rows.append(
            [InlineKeyboardButton("⏳ قيد المعالجة", callback_data="subscription_pending")]
        )
    note = str(status.get("admin_note") or "").strip()
    if note and state != "pending":
        text += f"\n\n📝 <b>ملاحظة من الإدارة:</b>\n{escape(note)}"
    keyboard_rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="back_to_start")])
    keyboard = InlineKeyboardMarkup(keyboard_rows)
    if update.callback_query:
        await update.callback_query.edit_message_text(
            text, reply_markup=keyboard, parse_mode=ParseMode.HTML
        )
    else:
        await update.message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)


async def show_subscription_pending(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """واجهة مستقلة لدفعة الاشتراك الجزئية قيد المعالجة."""
    user = update.effective_user
    status = db_get_subscription_status(user.id)
    payment = status.get("payment_status") or {}
    text = "⏳ <b>قيد المعالجة</b>\n\nطلب اشتراكك قيد استكمال الدفع والمراجعة من الإدارة."
    if payment.get("enabled") and str(payment.get("remaining_amount") or "").strip():
        currency = str(payment.get("currency") or "USD")
        text += (
            "\n\n<b>تفاصيل الدفعة</b>\n"
            f"دفعت: <b>{escape(str(payment.get('paid_amount') or '0'))} {escape(currency)}</b>\n"
            f"المبلغ المتبقي: <b>{escape(str(payment.get('remaining_amount')))} {escape(currency)}</b>\n"
            "لإتمام الاشتراك تواصل مع إدارة البوت."
        )
    note = str(status.get("admin_note") or payment.get("note") or "").strip()
    if note:
        text += f"\n\n📝 <b>ملاحظة من الإدارة:</b>\n{escape(note)}"
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔙 رجوع إلى حالة الاشتراك", callback_data="subscription_status")]]
    )
    if update.callback_query:
        await update.callback_query.edit_message_text(
            text, reply_markup=keyboard, parse_mode=ParseMode.HTML
        )
    else:
        await update.message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)


async def show_single_private_sub(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """عرض شرح وروابط القنوات الخاصة المحددة لهذا الخيار."""

    user = update.effective_user

    if not user or not db_is_vip_active(user.id):
        await show_private_sub_menu(update, context)
        return
    channels = load_single_private_channels()
    keyboard = []

    if not channels:
        text = (
            "تم التحقق من اشتراكك، لكن روابط الدعوة الخاصة غير مفعّلة في هذه النسخة المحلية.\n"
            "يجب تجهيز دعوات Telegram المؤقتة وتدوير الروابط تشغيلياً قبل التفعيل."
        )
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔙 رجــوع", callback_data="main_menu")]]
        )
        if update.callback_query:
            await update.callback_query.edit_message_text(text, reply_markup=keyboard)
        else:
            await update.message.reply_text(text, reply_markup=keyboard)
        return

    row = []
    for channel in channels:
        row.append(InlineKeyboardButton(channel["name"], url=channel["url"], style="danger"))

        if len(row) == 3:
            keyboard.append(row)
            row = []

    if row:
        keyboard.append(row)

    # زر الرجوع في سطر مستقل
    keyboard.append([InlineKeyboardButton("🔙 رجــوع", callback_data="main_menu")])

    text = TEXT["single_private_intro"]

    if update.callback_query:
        await update.callback_query.edit_message_text(
            text,
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode=ParseMode.MARKDOWN,
        )
    else:
        await update.message.reply_text(
            text,
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode=ParseMode.MARKDOWN,
        )


async def show_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    text = TEXT["main_menu"].format(first_name=escape_markdown(user.first_name or ""))
    if update.callback_query:
        await safe_edit_message_text(
            update.callback_query,
            text,
            reply_markup=build_channels_keyboard(),
            parse_mode=ParseMode.MARKDOWN,
        )
    else:
        await update.message.reply_text(
            text, reply_markup=build_channels_keyboard(), parse_mode=ParseMode.MARKDOWN
        )


async def show_public_channels(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = build_public_channels_keyboard(include_back=True)
    channels_available = any(
        button.url for row in keyboard.inline_keyboard for button in row
    )
    
    text = (
        "📢 <b>القنوات العامة المجانية</b>\n\n🔴 <b>سنقوم بالنشر يومياً على إحدى هذه القنوات؛</b>\nيمكنك الإشتراك بهم حميعاً 🔥\n\nاضغط على أي قناة للانتقال إليها مباشرة."
        if channels_available
        else "لا توجد قنوات عامة مجانية متاحة حالياً."
    )
    if update.callback_query:
        await safe_edit_message_text(
            update.callback_query, text, reply_markup=keyboard, parse_mode=ParseMode.HTML
        )
    elif update.effective_message:
        await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)


def _entities_after_prefix(entities, prefix: str, bot):
    """Copy Telegram entities while adjusting offsets after removing a text prefix."""
    prefix_units = len(prefix.encode("utf-16-le")) // 2
    adjusted = []
    for entity in entities or []:
        start = int(entity.offset)
        end = start + int(entity.length)
        if end <= prefix_units:
            continue
        clipped_start = max(start, prefix_units)
        data = entity.to_dict()
        data["offset"] = clipped_start - prefix_units
        data["length"] = end - clipped_start
        adjusted.append(MessageEntity.de_json(data, bot))
    return adjusted


async def _delete_broadcast_input_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Delete an admin's temporary-broadcast input after updating the bot prompt."""
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat:
        return
    try:
        await context.bot.delete_message(
            chat_id=chat.id,
            message_id=message.message_id,
        )
    except TelegramError as exc:
        logger.warning(
            "Could not delete admin broadcast input message_id=%s: %s",
            message.message_id,
            exc,
        )


async def _handle_broadcast_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Handle preview, edit, back, cancel, and confirmation buttons."""
    query = update.callback_query
    user = update.effective_user
    data = query.data or ""

    if not user or user.id not in ADMIN_IDS:
        await _safe_query_answer(query, "هذا الإجراء مخصص للأدمن فقط.", show_alert=True)
        return

    flow = context.user_data.get("broadcast_flow")

    if data == "bcast:cancel":
        context.user_data.pop("admin_action", None)
        context.user_data.pop("broadcast_temp_minutes", None)
        context.user_data.pop("broadcast_flow", None)
        await _safe_query_answer(query, "تم إلغاء إعداد البث.")
        await edit_admin_panel_message(query, user.id)
        return

    if not isinstance(flow, dict):
        await _safe_query_answer(
            query,
            "انتهت بيانات هذه العملية. ابدأ بثًا جديدًا من لوحة الأدمن.",
            show_alert=True,
        )
        return

    kind = flow.get("kind")

    if data == "bcast:test":
        try:
            source_chat_id = int(flow["chat_id"])
            source_message_id = int(flow["message_id"])
            await context.bot.copy_message(
                chat_id=user.id,
                from_chat_id=source_chat_id,
                message_id=source_message_id,
            )
        except (KeyError, TypeError, ValueError, TelegramError):
            logger.exception("Broadcast test delivery failed for admin_id=%s", user.id)
            await _safe_query_answer(
                query,
                "تعذّر إرسال الاختبار. تأكد من أن البوت يستطيع مراسلتك.",
                show_alert=True,
            )
            return
        await _safe_query_answer(query, "أُرسلت نسخة اختبارية إلى محادثتك مع البوت.")
        return

    if data == "bcast:duration_info":
        if kind != "temporary":
            await _safe_query_answer(query, "هذه رسالة جماعية عادية.")
            return
        minutes = int(flow.get("minutes", 0) or 0)
        await _safe_query_answer(query, f"ستُحذف الرسالة بعد {minutes} دقيقة من وصولها.")
        return

    if data == "bcast:back_duration":
        if kind != "temporary":
            await _safe_query_answer(query, "لا توجد مدة لتغييرها.", show_alert=True)
            return
        flow["minutes"] = 0
        flow.pop("message", None)
        flow.pop("entities", None)
        context.user_data.pop("broadcast_temp_minutes", None)
        context.user_data["admin_action"] = "broadcast_temp_duration"
        await _safe_query_answer(
            query,
        )
        await query.edit_message_text(
            "أرسل مدة بقاء الرسالة بالدقائق. المدة المسموحة من 1 إلى 2879 دقيقة.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ إلغاء ورجوع", callback_data="bcast:cancel")]]
            ),
        )
        return

    if data == "bcast:edit":
        if kind not in ("normal", "temporary"):
            await _safe_query_answer(query, "بيانات نوع البث غير صالحة.", show_alert=True)
            return
        flow.pop("message", None)
        flow.pop("entities", None)
        if kind == "temporary":
            context.user_data["admin_action"] = "broadcast_temp_message"
            minutes = int(flow.get("minutes", 0) or 0)
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            f"⏱ مدة الحذف: {minutes} دقيقة",
                            callback_data="bcast:duration_info",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "🔙 رجوع لتغيير المدة",
                            callback_data="bcast:back_duration",
                        )
                    ],
                    [InlineKeyboardButton("❌ إلغاء ورجوع", callback_data="bcast:cancel")],
                ]
            )
            prompt = f"المدة المحددة: {minutes} دقيقة. أرسل نص الرسالة المؤقتة من جديد."
        else:
            context.user_data["admin_action"] = "broadcast_normal"
            keyboard = InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ إلغاء ورجوع", callback_data="bcast:cancel")]]
            )
            prompt = "أرسل نص الرسالة الجماعية من جديد."
        await _safe_query_answer(
            query,
        )
        await query.edit_message_text(prompt, reply_markup=keyboard)
        return

    if data == "bcast:confirm":
        if kind not in ("normal", "temporary"):
            await _safe_query_answer(query, "بيانات نوع البث غير صالحة.", show_alert=True)
            return
        message = flow.get("message")
        if not isinstance(message, str) or not message.strip():
            await _safe_query_answer(query, "لا يوجد نص صالح لإرساله.", show_alert=True)
            return
        if len(message.encode("utf-16-le")) // 2 > 3900:
            await _safe_query_answer(query, "الرسالة أطول من الحد المسموح.", show_alert=True)
            return
        if flow.get("sending"):
            await _safe_query_answer(query, "بدأ إرسال هذه الرسالة بالفعل.")
            return

        try:
            source_chat_id = int(flow["chat_id"])
            source_message_id = int(flow["message_id"])
            minutes = int(flow.get("minutes", 0) or 0)
        except (KeyError, TypeError, ValueError):
            await _safe_query_answer(
                query, "بيانات المعاينة غير مكتملة. أعد إنشاء البث.", show_alert=True
            )
            return

        if kind == "temporary" and not 1 <= minutes <= 2879:
            await _safe_query_answer(
                query, "مدة الحذف غير صالحة. ارجع وأدخل المدة من جديد.", show_alert=True
            )
            return
        if kind == "normal":
            minutes = 0

        flow["sending"] = True
        try:
            targets = db_broadcast_targets()
            broadcast_id = db_create_broadcast(
                user.id,
                message,
                targets,
                delete_after_minutes=minutes,
                source_chat_id=source_chat_id,
                source_message_id=source_message_id,
            )
        except Exception:
            flow["sending"] = False
            logger.exception("Could not create broadcast record for admin_id=%s", user.id)
            await _safe_query_answer(query, "تعذر بدء البث. لم يتم الإرسال.", show_alert=True)
            return

        context.user_data.pop("admin_action", None)
        context.user_data.pop("broadcast_temp_minutes", None)
        context.user_data.pop("broadcast_flow", None)
        await _safe_query_answer(query, "تم التأكيد وبدأ الإرسال.")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            logger.warning("Could not remove broadcast preview buttons")

        if minutes:
            status_text = (
                f"⏳ بدأ إرسال الرسالة المؤقتة إلى {len(targets)} مستخدم. "
                f"ستُحذف بعد {minutes} دقيقة من وصولها لكل مستخدم."
            )
        else:
            status_text = f"⏳ بدأ إرسال الرسالة إلى {len(targets)} مستخدم..."
        try:
            status_msg = await query.message.reply_text(status_text)
        except TelegramError:
            logger.exception("Could not send broadcast status message for admin_id=%s", user.id)
            status_msg = None

        context.application.create_task(
            run_broadcast(
                context.bot,
                broadcast_id,
                message,
                targets,
                0,
                0,
                0,
                status_msg,
                delete_after_minutes=minutes,
                source_chat_id=source_chat_id,
                source_message_id=source_message_id,
            ),
            update=update,
            name=f"broadcast-{broadcast_id}",
        )
        return

    await _safe_query_answer(query, "زر البث غير معروف.", show_alert=True)


async def _safe_query_answer(query, *args, **kwargs):
    """Acknowledge callbacks while ignoring Telegram expiry/invalid-id races."""
    try:
        return await query.answer(*args, **kwargs)
    except BadRequest as exc:
        error_text = str(exc).lower()
        harmless = (
            "query is too old" in error_text
            or "query id is invalid" in error_text
            or "response timeout expired" in error_text
        )
        if harmless:
            logger.info("Ignoring expired or invalid callback query")
            return None
        raise


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data or ""
    user = update.effective_user
    chat = getattr(update, "effective_chat", None)
    private_only = data.startswith(
        ("meth_", "pay_", "offer_admin", "offer:pay", "adm_", "bcast:", "ref:", "phone_share:")
    ) or data in {"private_sub", "private_channels", "single_private_sub"}
    if private_only and chat is not None and chat.type != "private":
        await _safe_query_answer(
            query, "هذا الإجراء متاح في المحادثة الخاصة مع البوت فقط.", show_alert=True
        )
        return
    if not data:
        try:
            await _safe_query_answer(query, "هذا الزر لا يحتوي على إجراء صالح.", show_alert=True)
        except BadRequest:
            logger.info("Could not acknowledge callback without data")
        return
    if user is None:
        try:
            await _safe_query_answer(query, "تعذر تحديد المستخدم لهذا الإجراء.", show_alert=True)
        except BadRequest:
            logger.info("Could not acknowledge callback without an effective user")
        return
    admin_answers_callback = user.id in ADMIN_IDS and (
        data == "adm_stats"
        or data.startswith("adm_pay_")
        or data.startswith("bcast:")
        or data.startswith("adm_pay_ok:")
        or data.startswith("adm_pay_no:")
        or data.startswith("adm_pay_accept_")
    )
    should_answer_early = (
        not admin_answers_callback
        and not data.startswith(("offer:", "ref:", "botban:"))
        and (data not in ("adm_backup", "adm_pending") or user.id not in ADMIN_IDS)
    )
    if should_answer_early:
        try:
            await _safe_query_answer(query)
        except BadRequest as exc:
            error_text = str(exc).lower()
            if "query is too old" in error_text or "query id is invalid" in error_text:
                logger.info("Ignoring expired callback query from user_id=%s", user.id)
                return
            raise
    await clear_waiting_inputs(update, context)
    if data.startswith("ref:") and await handle_referral_callback(update, context):
        return
    if user.id in ADMIN_IDS and not data.startswith(("bcast:", "adm_gift:")):
        context.user_data.pop("admin_action", None)
        context.user_data.pop("payment_rejection", None)
        context.user_data.pop("broadcast_temp_minutes", None)
        context.user_data.pop("broadcast_flow", None)

    if not data.startswith("offer:"):
        context.user_data.pop("offer_waiting_payment_id", None)

    context.user_data["waiting_code"] = False
    context.user_data.pop("temporary_payment_token", None)
    context.user_data.pop("pay_method", None)
    context.user_data.pop("sub_type", None)
    if not (user.id in ADMIN_IDS and data.startswith(("bcast:", "adm_gift:"))):
        context.user_data.pop("admin_action", None)
    if await asyncio.to_thread(is_user_banned, user.id):
        if should_answer_early:
            try:
                await context.bot.send_message(
                    chat_id=user.id, text="عذراً .. حاول في وقت آخر."
                )
            except TelegramError:
                logger.info("Could not notify banned user_id=%s", user.id)
        else:
            await _safe_query_answer(query, "عذراً .. حاول في وقت آخر.", show_alert=True)
        return
    if not should_answer_early:
        try:
            await _safe_query_answer(
                query,
            )
        except BadRequest as exc:
            error_text = str(exc).lower()
            if "query is too old" in error_text or "query id is invalid" in error_text:
                logger.info(
                    "Ignoring expired callback query from user_id=%s",
                    user.id,
                )
                return
            raise
    # زر وهمي (فاصل)
    if data == "noop":
        return

    if data == "phone_share:show":
        sent = await safe_send(
            context.bot,
            user.id,
            text="زر تـأكـيـد ظاهر الآن اسفل لوحة الكتابة. اضغطه لإتمام اشتراكك.",
            reply_markup=phone_confirmation_keyboard(),
        )
        if sent:
            context.user_data["phone_confirmation_pending"] = True
            await asyncio.to_thread(db_mark_phone_confirmation_keyboard_shown, user.id)
        return

    if data in ("main_menu", "back_to_start"):
        context.user_data["waiting_code"] = False
        for key in (
            "temporary_payment_token",
            "pay_method",
            "sub_type",
            "admin_action",
            "replying_to_user",
            "broadcast_temp_minutes",
            "broadcast_flow",
        ):
            context.user_data.pop(key, None)
        await show_main_menu(update, context)

    elif data == "public_channels":
        await show_public_channels(update, context)

    elif data == "private_sub":
        await show_single_private_sub(update, context)

    elif data == "gift_code":
        context.user_data["gift_waiting_code"] = True
        await query.edit_message_text(
            "🎁 أرسل كود الاشتراك الهدية الآن.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 رجوع", callback_data="main_menu")]]),
        )

    elif data == "subscription_status":
        await show_subscription_status(update, context)

    elif data == "subscription_pending":
        await show_subscription_pending(update, context)

    elif data == "private_channels":
        await show_single_private_sub(update, context)

    elif data == "sub_details":
        details = SUBS.get("VIP", {}).get(
            "details", "اشتراك VIP يمنحك الوصول لكافة القنوات الخاصة بشكل دائم."
        )
        kbd = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔙 رجــوع", callback_data="main_menu")]]
        )
        await query.edit_message_text(details, reply_markup=kbd, parse_mode=ParseMode.MARKDOWN)

    elif data.startswith("meth_"):
        method = data.replace("meth_", "")
        context.user_data["pay_method"] = method
        context.user_data["sub_type"] = "VIP"

        back_kbd = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔙 رجوع", callback_data="private_channels")]]
        )

        if method == "usdt":
            subscription_details = str(
                SUBS.get("VIP", {}).get("details", "") or ""
            ).strip()
            details_prefix = f"{subscription_details}\n\n" if subscription_details else ""
            await query.edit_message_text(
                f"{details_prefix}🪙 *USDT*\n\n"
                f"قم بتحويل {SUBS.get('VIP', {}).get('price_usd', 15)}$ إلى أحد المحافظ التالية:\n\n"
                f"BEP20:\n`{WALLETS.get('usdt_bep20')}`\n\n"
                f"TRC20:\n`{WALLETS.get('usdt_trc20')}`\n\n"
                "يمكنك التواصل مع الدعم للتحويل المباشر (خارج السلسلة) إلى بينانس أو كوين اكس أو تراست والت أو سي والت.\n"
                "بالإضافة إلى شبكات: Erc20 ETH - TON.\n\n"
                "للتواصل معنا بشكل مباشر للدّفع بأي طريقة أُخرى: 👇🏼👇🏼\n\n"
                "● @VNBNV . \n\n"
                "*بـعـد الـدفـع، أرسـل TxID (معرف المعاملة) هـنـا 👇*",
                reply_markup=back_kbd,
                parse_mode=ParseMode.MARKDOWN,
            )
            context.user_data["waiting_code"] = True

    elif (
        data == "support"
        or data == "support:private"
        or data.startswith("ticket:")
        or data.startswith("conversation:")
    ):
        await handle_support_user_callback(update, context, data)

    elif data.startswith("offer:"):
        await offer_user_callback(update, context, data)

    elif data.startswith("offer_admin:"):
        if user.id not in ADMIN_IDS:
            await _safe_query_answer(query, "هذا الإجراء مخصص للأدمن فقط.", show_alert=True)
            return
        await handle_admin_callback(update, context)

    elif data.startswith("bcast:"):
        if user.id not in ADMIN_IDS:
            await _safe_query_answer(query, "هذا الإجراء مخصص للأدمن فقط.", show_alert=True)
            return
        await _handle_broadcast_callback(update, context)

    elif data.startswith("adm_"):
        if user.id not in ADMIN_IDS:
            logger.warning("Rejected admin callback from user_id=%s", user.id)
            return
        await handle_admin_callback(update, context)

    elif data.startswith("admin_botban:"):
        if user.id not in ADMIN_IDS:
            logger.warning(
                "Rejected admin bot-ban card callback from user_id=%s",
                user.id,
            )
            return

        push_admin_view_snapshot(query.message, context)

        parts = data.split(":")

        if len(parts) == 2 and parts[1] == "search":
            context.user_data["admin_action"] = "ban"
            await query.edit_message_text(
                "أرسل ID أو @username مسجلًا في قاعدة بيانات البوت، "
                "أو أعد توجيه رسالة تظهر هوية مرسلها.",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "🔙 الرجوع للوحة الأدمن",
                                callback_data="adm_main",
                            )
                        ]
                    ]
                ),
            )
            return

        if len(parts) != 3 or parts[1] not in ("ban", "unban"):
            await query.edit_message_text(
                "بيانات الإجراء غير صالحة.",
                reply_markup=bot_ban_unknown_keyboard(),
            )
            return

        action = parts[1]

        try:
            target_id = int(parts[2])
            if target_id <= 0:
                raise ValueError
        except ValueError:
            await query.edit_message_text(
                "معرّف المستخدم غير صالح.",
                reply_markup=bot_ban_unknown_keyboard(),
            )
            return

        profile = db_get_user_for_ban(target_id)

        if profile is None:
            profile = context.user_data.get(
                "bot_ban_profiles",
                {},
            ).get(str(target_id))

        # قد يكون المستخدم معروفًا من رسالة معاد توجيهها فقط.
        # إذا ضاعت بياناته المؤقتة، ما زال يمكن تنفيذ الزر بأمان
        # باستخدام ID المستخدم وإظهار أن الاسم غير مسجل.
        if profile is None:
            profile = {
                "user_id": target_id,
                "username": "",
                "first_name": "اسم غير مسجل",
                "last_name": "",
            }

        try:
            db_set_banned(target_id, action == "ban")
            banned = is_user_banned(target_id)

            await query.edit_message_text(
                bot_ban_card_text(profile, banned),
                reply_markup=bot_ban_card_keyboard(profile, banned),
            )
        except Exception:
            logger.exception(
                "Unable to update bot-ban status for target_id=%s",
                target_id,
            )
            await query.edit_message_text(
                "تعذر تحديث حالة المستخدم. حاول مجددًا أو ابدأ بحثًا جديدًا.",
                reply_markup=bot_ban_unknown_keyboard(),
            )
        return

    elif data.startswith("botban:"):
        if user.id not in ADMIN_IDS:
            logger.warning("Rejected bot-ban callback from user_id=%s", user.id)
            await _safe_query_answer(query, "غير مصرح لك بهذا الإجراء.", show_alert=True)
            return

        try:
            _, raw_target_id, action = data.split(":", 2)
            target_id = int(raw_target_id)
            if target_id <= 0 or action not in ("ban", "unban"):
                raise ValueError
        except ValueError:
            await _safe_query_answer(query, "بيانات الحظر غير صالحة.", show_alert=True)
            return

        should_ban = action == "ban"
        db_set_banned(target_id, should_ban)

        next_action = "unban" if should_ban else "ban"
        next_label = "🔓 رفع الحظر" if should_ban else "🚫 حظر المستخدم"

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "📝 الرد على المستخدم",
                        callback_data=f"reply_to_{target_id}",
                    ),
                    InlineKeyboardButton(
                        next_label,
                        callback_data=f"botban:{target_id}:{next_action}",
                    ),
                ]
            ]
        )

        await query.message.edit_reply_markup(reply_markup=keyboard)
        await _safe_query_answer(
            query, "تم حظر المستخدم من البوت." if should_ban else "تم رفع الحظر عن المستخدم."
        )

    elif data.startswith("reply_to_"):
        if user.id not in ADMIN_IDS:
            logger.warning("Rejected reply callback from user_id=%s", user.id)
            return
        user_id = data.split("_")[2]
        context.user_data["replying_to_user"] = user_id
        await query.message.reply_text(f"✍️ أرسل الآن ردك على المستخدم ({user_id}):")


def bot_ban_card_text(profile: dict, banned: bool) -> str:
    name = (
        " ".join(
            part
            for part in (
                profile.get("first_name"),
                profile.get("last_name"),
            )
            if part
        )
        or "اسم غير مسجل"
    )

    username = "@" + profile["username"] if profile.get("username") else "بدون يوزرنيم"

    status = "محظور من البوت" if banned else "غير محظور من البوت"

    return (
        "بطاقة المستخدم\n\n"
        f"الاسم: {name}\n"
        f"اليوزرنيم: {username}\n"
        f"ID: {profile['user_id']}\n\n"
        f"الحالة: {status}"
    )


def bot_ban_card_keyboard(profile: dict, banned: bool) -> InlineKeyboardMarkup:
    target_id = int(profile["user_id"])

    action = "unban" if banned else "ban"
    action_label = "🔓 رفع الحظر" if banned else "🚫 حظر"

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    action_label,
                    callback_data=f"admin_botban:{action}:{target_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    "🔎 بحث جديد عن مستخدم",
                    callback_data="admin_botban:search",
                )
            ],
            [
                InlineKeyboardButton(
                    "🔙 الرجوع للوحة الأدمن",
                    callback_data="adm_main",
                )
            ],
        ]
    )


def bot_ban_unknown_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🔎 بحث جديد عن مستخدم",
                    callback_data="admin_botban:search",
                )
            ],
            [
                InlineKeyboardButton(
                    "🔙 الرجوع للوحة التحكم",
                    callback_data="adm_main",
                )
            ],
        ]
    )


def resolve_admin_target_id(message, text: str) -> int | None:
    origin = getattr(message, "forward_origin", None)

    if origin is not None:
        forwarded_user = getattr(origin, "sender_user", None)
        return int(forwarded_user.id) if forwarded_user else None

    value = text.strip()

    if value.startswith("@"):
        return db_find_user_id_by_username(value[1:])

    try:
        target_id = int(value)
    except ValueError:
        return None

    return target_id if target_id > 0 else None


async def handle_contact(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Store an approved user's contact, remove the keyboard, and delete the contact message."""
    user = update.effective_user
    contact = update.message.contact
    if not user or not contact:
        return
    subscription = db_get_subscription_status(user.id)
    keyboard_pending = await asyncio.to_thread(
        db_is_phone_confirmation_keyboard_pending, user.id
    )
    if not (
        context.user_data.get("gift_waiting_phone")
        or db_has_approved_gift_request(user.id)
        or str(subscription.get("status") or "").lower() == "active"
    ):
        if keyboard_pending:
            context.user_data.pop("phone_confirmation_pending", None)
            await update.message.reply_text(
                "تم إلغاء انتظار مشاركة رقم الهاتف.",
                reply_markup=ReplyKeyboardRemove(),
            )
            await asyncio.to_thread(db_clear_phone_confirmation_keyboard, user.id)
        return
    if not contact.user_id or int(contact.user_id) != int(user.id):
        context.user_data.pop("gift_waiting_phone", None)
        context.user_data.pop("gift_offer_url", None)
        context.user_data.pop("phone_confirmation_pending", None)
        await update.message.reply_text(
            "تم إلغاء انتظار مشاركة رقم الهاتف. لم تتم مشاركة جهة اتصالك الشخصية.",
            reply_markup=ReplyKeyboardRemove(),
        )
        await asyncio.to_thread(db_clear_phone_confirmation_keyboard, user.id)
        return

    offer_url = context.user_data.pop("gift_offer_url", None) or db_get_approved_gift_offer(user.id)
    db_save_user_phone(user.id, contact.phone_number)
    db_record_gift_phone(user.id, contact.phone_number)
    context.user_data.pop("gift_waiting_phone", None)
    context.user_data.pop("phone_confirmation_pending", None)
    await asyncio.to_thread(db_clear_phone_confirmation_keyboard, user.id)
    await update.message.reply_text(
        "✅ تم استلام التأكيد بنجاح.", reply_markup=ReplyKeyboardRemove()
    )
    if offer_url:
        await update.message.reply_text(
            "🎁 <b>حصلت على عرض خاص</b>\n\nاضغط الزر أدناه للدخول إلى العرض مباشرة.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🎁 الدخول المباشر إلى العرض", url=offer_url)]]
            ),
        )
    try:
        await update.message.delete()
    except TelegramError:
        logger.info("Could not delete shared phone contact message for user_id=%s", user.id)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    text = update.message.text or update.message.caption or ""
    cancelled_phone_prompt = (
        context.user_data.pop("_phone_confirmation_cancelled_update_id", None)
        == getattr(update, "update_id", None)
    )
    if not isinstance(text, str):
        text = ""
    if (
        cancelled_phone_prompt
        and user.id not in ADMIN_IDS
        and text.strip().casefold() in {"تأكيد", "تاكيد"}
    ):
        return
    if (
        not text
        and not getattr(update.message, "forward_origin", None)
        and not context.user_data.get("admin_action")
        and not context.user_data.get("offer_waiting_payment_id")
        and message_kind(update.message) == "unknown"
    ):
        return

    if user.id in ADMIN_IDS and await handle_monitored_search_input(update, context, text):
        return

    if user.id in ADMIN_IDS and context.user_data.get("admin_action") == "user_activity_search":
        value = text.strip()
        target_id = None
        if value.startswith("@"):
            target_id = db_find_user_id_by_username(value[1:])
        else:
            try:
                target_id = int(value)
            except ValueError:
                target_id = db_find_user_id_by_username(value)
        if not target_id or target_id <= 0:
            await update.message.reply_text("أرسل ID صحيحًا أو @username مسجلًا في قاعدة بيانات البوت.")
            return
        context.user_data.pop("admin_action", None)
        try:
            profile_photos = await context.bot.get_user_profile_photos(int(target_id), limit=1)
            if getattr(profile_photos, "total_count", 0) and profile_photos.photos:
                await update.message.reply_photo(
                    photo=profile_photos.photos[0][-1].file_id,
                    caption=f"📷 الصورة الحالية للمستخدم {target_id}",
                )
        except TelegramError:
            logger.info("Could not fetch profile photo for activity user_id=%s", target_id)
        result_text, result_keyboard = user_activity_view(int(target_id))
        await update.message.reply_text(
            result_text,
            reply_markup=result_keyboard,
            parse_mode=ParseMode.HTML,
        )
        return

    if user.id in ADMIN_IDS and context.user_data.get("admin_action") == "payment_search":
        search = text.strip()[:100]
        if not search:
            await update.message.reply_text("أرسل كلمة بحث أو رقم طلب أو ID أو كود دفع.")
            return
        context.user_data["payment_search"] = search
        context.user_data.pop("admin_action", None)
        status = str(context.user_data.get("payment_status", "pending"))
        result_text, keyboard, _ = payments_view(0, status, search)
        await update.message.reply_text(
            result_text,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
        )
        return

    if user.id in ADMIN_IDS and context.user_data.get("admin_action") == "payment_rejection_reason":
        await handle_payment_rejection_input(update, context, text)
        return

    if user.id in ADMIN_IDS and context.user_data.get("admin_action") == "payment_partial_amounts":
        await handle_partial_payment_acceptance_input(update, context, text)
        return
    if user.id in ADMIN_IDS and await handle_referral_admin_input(update, context, text):
        return

    if user.id in ADMIN_IDS and await handle_gift_admin_input(update, context, text):
        return

    if user.id in ADMIN_IDS and await handle_subscription_admin_input(update, context, text):
        return

    if user.id in ADMIN_IDS and await offer_admin_text_input(update, context):
        return

    if user.id in ADMIN_IDS and await process_payment_gateway_admin_input(update, context, text):
        return

    if user.id in ADMIN_IDS and await handle_support_admin_input(update, context, text):
        return

    # --- ميزة الرد الذكي للأدمن ---
    if user.id in ADMIN_IDS and context.user_data.get("replying_to_user"):
        target_id = context.user_data.get("replying_to_user")
        try:
            escaped_text = escape_markdown(text[:3500])
            await context.bot.send_message(
                chat_id=int(target_id),
                text=f"💬 *رسالة من الإدارة:*\n\n{escaped_text}",
                parse_mode=ParseMode.MARKDOWN,
            )
            await update.message.reply_text("✅ تم إرسال ردك بنجاح.")
        except (TelegramError, ValueError, TypeError):
            logger.exception("Admin reply failed")
            await update.message.reply_text(
                "❌ تعذر إرسال الرد. تحقق أن المستخدم بدأ البوت وأن المعرّف صالح."
            )
        context.user_data["replying_to_user"] = None
        return

    if is_user_banned(user.id):
        return  # تجاهل رسائل المستخدم المحظور بصمت

    if user.id not in ADMIN_IDS:
        restore_temporary_payment_session(context, user.id)

    if user.id not in ADMIN_IDS and text.strip().casefold() in {"تأكيد", "تاكيد"}:
        subscription = db_get_subscription_status(user.id)
        phone_confirmation_pending = (
            context.user_data.get("gift_waiting_phone")
            or db_has_approved_gift_request(user.id)
            or str(subscription.get("status") or "").lower() == "active"
        )
        if phone_confirmation_pending and not cancelled_phone_prompt:
            await send_phone_confirmation(context.bot, user.id)
            await update.message.reply_text(
                "أعدت إظهار زر مشاركة الرقم. كتابة «تأكيد» لا ترسل رقمك؛ اضغط الزر "
                "«مشاركة رقم الهاتف» لإرسال جهة الاتصال، لأن رقم الهاتف مطلوب."
            )
            return

    if user.id not in ADMIN_IDS and context.user_data.get("gift_waiting_code"):
        context.user_data.pop("gift_waiting_code", None)
        subscription = db_get_subscription_status(user.id)
        if str(subscription.get("status") or "").lower() == "active":
            await update.message.reply_text(
                "ℹ️ هذه الميزة مخصصة لغير المشتركين حصراً. اشتراكك الحالي فعال، ولا يمكنك استخدام كود اشتراك هدية."
            )
            return
        status, details = db_redeem_gift_code(text.strip(), user.id, actor_id=user.id)
        if status == "invalid":
            await update.message.reply_text("❌ كود الاشتراك خاطئ.")
        elif status == "full":
            await update.message.reply_text("❌ تم استخدام هذا الكود من قبل العدد المحدد من الأشخاص.")
        elif status == "already_used":
            await update.message.reply_text("ℹ️ لقد استخدمت هذا الكود من قبل.")
        else:
            try:
                offer_url = str((details or {}).get("offer_url") or "")
                if offer_url:
                    context.user_data["gift_offer_url"] = offer_url
                else:
                    db_grant_subscription_silently(
                        user.id, user.id, int((details or {}).get("duration_days", 30))
                    )
                context.user_data["gift_waiting_phone"] = True
                await update.message.reply_text(
                    "✅ تم قبول الكود. أرسل رقم هاتفك للتحقق واستلام العرض."
                    if offer_url
                    else "✅ تم قبول الكود وتفعيل اشتراكك مباشرة."
                )
                await send_phone_confirmation(context.bot, user.id)
            except (TelegramError, ValueError):
                logger.exception("Gift code was accepted but activation notification failed for user_id=%s", user.id)
                await update.message.reply_text(
                    "✅ تم قبول الكود، لكن تعذر إرسال رسالة تأكيد الرقم. أرسل /start ثم حاول مجدداً."
                )
        return

    if user.id not in ADMIN_IDS and await offer_user_receipt_input(update, context):
        return

    if user.id not in ADMIN_IDS and await offer_user_text_input(update, context, text):
        return

    # Keep payment submissions completely outside the monitoring/deletion path.
    if user.id not in ADMIN_IDS and (
        context.user_data.get("waiting_code") or context.user_data.get("temporary_payment_token")
    ):
        await process_payment_submission(update, context, user, text)
        return

    if user.id not in ADMIN_IDS and not db_get_monitoring_enabled():
        await capture_user_message(
            update, context, user, source="monitoring_disabled", notify_admins=False
        )
        if monitoring_notice_due(user.id):
            await safe_send(
                context.bot,
                user.id,
                text="📩 للتواصل مع الإدارة، أرسل رسالتك هنا:\n@VNBNV",
            )
        return

    previous_payment_hash = context.user_data.pop("last_payment_txid_hash", None)
    if previous_payment_hash and text.strip():
        current_payment_hash = hashlib.sha256(text.strip().casefold().encode("utf-8")).hexdigest()
        if current_payment_hash == previous_payment_hash:
            return

    # ─── فحص السبام ───
    if user.id not in ADMIN_IDS:
        if is_spamming(user.id):
            now_ts = time.monotonic()
            last_warn = spam_warned.get(user.id, 0)
            # إرسال تحذير مرة واحدة فقط خلال فترة التجاهل
            if now_ts - last_warn > SPAM_MUTE_SECONDS:
                spam_warned[user.id] = now_ts
                await update.message.reply_text(
                    "⚠️ *أنت ترسل رسائل بشكل سريع جداً!*\n\n"
                    f"يرجى الانتظار {SPAM_MUTE_SECONDS} ثانية قبل الإرسال مجدداً.",
                    parse_mode=ParseMode.MARKDOWN,
                )
            return  # تجاهل الرسالة

    if user.id not in ADMIN_IDS and await handle_support_user_input(update, context, text):
        return

    if user.id not in ADMIN_IDS and not context.user_data.get("temporary_payment_token"):
        await capture_user_message(update, context, user, source="general")
        return

    if await process_payment_submission(update, context, user, text):
        return

    # أوامر الأدمن النصية
    if user.id in ADMIN_IDS:
        admin_action = context.user_data.get("admin_action")
        if admin_action in ["ban", "unban"]:
            target_id = resolve_admin_target_id(update.message, text)

            if target_id is None:
                context.user_data["admin_action"] = None
                await update.message.reply_text(
                    "لم أتعرف على المستخدم. تأكد من ID أو اليوزرنيم، "
                    "أو أعد توجيه رسالة تظهر هوية مرسلها.",
                    reply_markup=bot_ban_unknown_keyboard(),
                )
                return

            profile = db_get_user_for_ban(target_id)

            # إذا كان المستخدم من رسالة معاد توجيهها، نأخذ بياناته
            # مباشرة من Telegram حتى لو لم يكن مسجلًا سابقًا في قاعدة البوت.
            origin = getattr(update.message, "forward_origin", None)
            forwarded_user = getattr(origin, "sender_user", None) if origin is not None else None

            if profile is None and forwarded_user is not None:
                profile = {
                    "user_id": forwarded_user.id,
                    "username": forwarded_user.username or "",
                    "first_name": forwarded_user.first_name or "",
                    "last_name": forwarded_user.last_name or "",
                }

            if profile is None:
                context.user_data["admin_action"] = None
                await update.message.reply_text(
                    "لم أتعرف على المستخدم في قاعدة بيانات البوت، "
                    "ولم تكشف الرسالة المعاد توجيهها عن هوية مرسلها.",
                    reply_markup=bot_ban_unknown_keyboard(),
                )
                return

            context.user_data["admin_action"] = None
            context.user_data.setdefault(
                "bot_ban_profiles",
                {},
            )[str(target_id)] = profile

            banned = is_user_banned(target_id)

            await update.message.reply_text(
                bot_ban_card_text(profile, banned),
                reply_markup=bot_ban_card_keyboard(profile, banned),
            )
            return
        if admin_action == "link_channel":
            try:
                chat = await context.bot.get_chat(text.strip())
                me = await context.bot.get_me()
                bot_member = await context.bot.get_chat_member(
                    chat_id=chat.id,
                    user_id=me.id,
                )
                can_restrict = bot_member.status == "creator" or (
                    bot_member.status == "administrator"
                    and bool(getattr(bot_member, "can_restrict_members", False))
                )

                db_upsert_linked_channel(
                    chat_id=chat.id,
                    title=chat.title or "",
                    username=chat.username or "",
                    can_restrict=can_restrict,
                )

                if can_restrict:
                    await update.message.reply_text(
                        f"✅ تم ربط {chat.title}، والبوت قادر على الحظر.\n"
                        "ارجع إلى القنوات المرتبطة وفعّلها."
                    )
                else:
                    await update.message.reply_text(
                        f"⚠️ تم التعرف على {chat.title}، لكن صلاحية الحظر غير موجودة."
                    )
                context.user_data["admin_action"] = None
            except Exception:
                context.user_data.pop("admin_action", None)
                await update.message.reply_text(
                    "❌ تعذر ربط القناة. تأكد من صحة المعرّف وصلاحيات البوت ثم أعد المحاولة."
                )
            return

        if admin_action == "channel_ban":
            target_id = None
            target_id = resolve_admin_target_id(update.message, text)

            if target_id is None:
                origin = getattr(update.message, "forward_origin", None)

                if origin is not None and getattr(origin, "sender_user", None) is None:
                    await update.message.reply_text(
                        "Telegram أخفى هوية مرسل الرسالة. "
                        "أرسل ID أو @username مسجلًا في قاعدة البيانات."
                    )
                else:
                    await update.message.reply_text(
                        "أرسل ID صحيحًا أو @username مسجلًا في قاعدة البيانات، "
                        "أو أعد توجيه رسالة تظهر هوية مرسلها."
                    )
                return

            found = db_get_user_for_ban(target_id)
            if found:
                name = " ".join(
                    part
                    for part in (
                        found.get("first_name"),
                        found.get("last_name"),
                    )
                    if part
                )
                username = "@" + found["username"] if found.get("username") else "بدون يوزرنيم"
                identity = f"{name or 'اسم غير مسجل'} — {username}"
            else:
                identity = "غير موجود في قاعدة بيانات مستخدمي البوت"
            identity = escape_markdown(identity)

            context.user_data["admin_action"] = None
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "عرض الحالة / تنفيذ الحظر أو رفعه",
                            callback_data=f"adm_ban_confirm:{target_id}",
                        ),
                        InlineKeyboardButton("إلغاء", callback_data="adm_main"),
                    ]
                ]
            )

            await update.message.reply_text(
                f"المستخدم: {identity}\nID: `{target_id}`\n\n"
                "هل تريد متابعة محاولة الحظر من القنوات المفعّلة؟",
                reply_markup=keyboard,
                parse_mode=ParseMode.MARKDOWN,
            )
            return
        if admin_action == "broadcast_normal":
            message = update.message.text or ""
            if not message.strip():
                await update.message.reply_text("الرسالة فارغة. أرسل نص الرسالة.")
                return
            if len(message.encode("utf-16-le")) // 2 > 3900:
                await update.message.reply_text("الرسالة أطول من الحد المسموح.")
                return

            flow = context.user_data.get("broadcast_flow")
            if not isinstance(flow, dict) or flow.get("kind") != "normal":
                await update.message.reply_text("انتهت بيانات العملية. ابدأ من لوحة الأدمن.")
                return

            flow["message"] = message
            flow["entities"] = [entity.to_dict() for entity in (update.message.entities or [])]
            context.user_data["admin_action"] = "broadcast_confirm"
            await context.bot.edit_message_text(
                chat_id=flow["chat_id"],
                message_id=flow["message_id"],
                text=message,
                entities=update.message.entities or None,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("✅ تأكيد الإرسال", callback_data="bcast:confirm")],
                        [InlineKeyboardButton("🧪 إرسال اختبار لي", callback_data="bcast:test")],
                        [InlineKeyboardButton("✏️ تعديل النص", callback_data="bcast:edit")],
                        [InlineKeyboardButton("❌ إلغاء ورجوع", callback_data="bcast:cancel")],
                    ]
                ),
            )
            await _delete_broadcast_input_message(update, context)
            return

        if admin_action == "broadcast_temp_duration":
            try:
                minutes = int(text.strip())
                if minutes < 1 or minutes > 2879:
                    raise ValueError
            except ValueError:
                await update.message.reply_text("أرسل عددًا صحيحًا من 1 إلى 2879 دقيقة.")
                return
            flow = context.user_data.get("broadcast_flow")
            if not isinstance(flow, dict) or flow.get("kind") != "temporary":
                context.user_data.pop("admin_action", None)
                context.user_data.pop("broadcast_temp_minutes", None)
                await update.message.reply_text("انتهت بيانات العملية. ابدأ من لوحة الأدمن.")
                return

            flow["minutes"] = minutes
            context.user_data["broadcast_temp_minutes"] = minutes
            context.user_data["admin_action"] = "broadcast_temp_message"
            await context.bot.edit_message_text(
                chat_id=flow["chat_id"],
                message_id=flow["message_id"],
                text=f"تم تحديد مدة الحذف: {minutes} دقيقة.\nأرسل نص الرسالة الآن.",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "🔙 رجوع لتغيير المدة",
                                callback_data="bcast:back_duration",
                            ),
                            InlineKeyboardButton("❌ إلغاء ورجوع", callback_data="bcast:cancel"),
                        ]
                    ]
                ),
            )
            await _delete_broadcast_input_message(update, context)
            return

        if admin_action == "broadcast_temp_message":
            message = update.message.text or ""
            flow = context.user_data.get("broadcast_flow")
            if not isinstance(flow, dict) or flow.get("kind") != "temporary":
                context.user_data.pop("admin_action", None)
                context.user_data.pop("broadcast_temp_minutes", None)
                await update.message.reply_text("انتهت بيانات العملية. ابدأ من لوحة الأدمن.")
                return

            minutes = int(flow.get("minutes", 0) or 0)
            if minutes < 1 or minutes > 2879:
                context.user_data["admin_action"] = "broadcast_temp_duration"
                await context.bot.edit_message_text(
                    chat_id=flow["chat_id"],
                    message_id=flow["message_id"],
                    text="مدة الحذف غير صالحة. أرسل المدة من جديد، من 1 إلى 2879 دقيقة.",
                    reply_markup=InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton(
                                    "❌ إلغاء ورجوع",
                                    callback_data="bcast:cancel",
                                )
                            ]
                        ]
                    ),
                )
                await _delete_broadcast_input_message(update, context)
                return

            input_error = None
            if not message.strip():
                input_error = "الرسالة فارغة. أرسل نص الرسالة المؤقتة من جديد."
            elif len(message.encode("utf-16-le")) // 2 > 3900:
                input_error = "الرسالة أطول من الحد المسموح. أرسل نصًا أقصر."

            if input_error:
                await context.bot.edit_message_text(
                    chat_id=flow["chat_id"],
                    message_id=flow["message_id"],
                    text=f"{input_error}\nالمدة المحددة: {minutes} دقيقة.",
                    reply_markup=InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton(
                                    "🔙 رجوع لتغيير المدة",
                                    callback_data="bcast:back_duration",
                                )
                            ],
                            [
                                InlineKeyboardButton(
                                    "❌ إلغاء ورجوع",
                                    callback_data="bcast:cancel",
                                )
                            ],
                        ]
                    ),
                )
                await _delete_broadcast_input_message(update, context)
                return

            flow["message"] = message
            flow["entities"] = [entity.to_dict() for entity in (update.message.entities or [])]
            context.user_data["admin_action"] = "broadcast_confirm"
            await context.bot.edit_message_text(
                chat_id=flow["chat_id"],
                message_id=flow["message_id"],
                text=message,
                entities=update.message.entities or None,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                f"⏱ مدة الحذف: {minutes} دقيقة",
                                callback_data="bcast:duration_info",
                            )
                        ],
                        [InlineKeyboardButton("✅ تأكيد الإرسال", callback_data="bcast:confirm")],
                        [InlineKeyboardButton("🧪 إرسال اختبار لي", callback_data="bcast:test")],
                        [InlineKeyboardButton("✏️ تعديل النص", callback_data="bcast:edit")],
                        [
                            InlineKeyboardButton(
                                "🔙 رجوع لتغيير المدة",
                                callback_data="bcast:back_duration",
                            )
                        ],
                        [InlineKeyboardButton("❌ إلغاء ورجوع", callback_data="bcast:cancel")],
                    ]
                ),
            )
            await _delete_broadcast_input_message(update, context)
            return
        if text.startswith("بث "):
            prefix = "بث "
            full_text = update.message.text or ""
            message = full_text[len(prefix) :]
            if not message.strip():
                await update.message.reply_text("اكتب نص الرسالة بعد الأمر بث.")
                return
            if len(message.encode("utf-16-le")) // 2 > 3900:
                await update.message.reply_text("الرسالة أطول من الحد المسموح.")
                return

            entities = _entities_after_prefix(
                update.message.entities,
                prefix,
                context.bot,
            )
            keyboard = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("✅ تأكيد الإرسال", callback_data="bcast:confirm")],
                    [InlineKeyboardButton("🧪 إرسال اختبار لي", callback_data="bcast:test")],
                    [InlineKeyboardButton("✏️ تعديل النص", callback_data="bcast:edit")],
                    [InlineKeyboardButton("❌ إلغاء ورجوع", callback_data="bcast:cancel")],
                ]
            )
            try:
                preview = await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=message,
                    entities=entities or None,
                    reply_markup=keyboard,
                )
            except TelegramError:
                logger.exception(
                    "Unable to create legacy broadcast preview for admin_id=%s", user.id
                )
                await update.message.reply_text(
                    "تعذر إنشاء المعاينة. تحقق من طول الرسالة وتنسيقها ثم حاول مجددًا."
                )
                return

            context.user_data["broadcast_flow"] = {
                "kind": "normal",
                "chat_id": preview.chat_id,
                "message_id": preview.message_id,
                "minutes": 0,
                "message": message,
                "entities": [entity.to_dict() for entity in entities],
            }
            context.user_data["admin_action"] = "broadcast_confirm"

        elif text.startswith("رد "):
            parts = text.split(maxsplit=2)
            if len(parts) == 3:
                try:
                    target_id = int(parts[1])
                except ValueError:
                    logger.warning("Ignored admin reply with invalid target id: %s", parts[1])
                    return
                response = parts[2]
                if await safe_send(
                    context.bot,
                    target_id,
                    text=f"💬 *رسالة من الإدارة:*\n\n{escape_markdown(response[:3500])}",
                    parse_mode=ParseMode.MARKDOWN,
                ):
                    await update.message.reply_text(f"✅ تم إرسال الرد إلى {target_id}")
                else:
                    await update.message.reply_text(
                        "❌ فشل إرسال الرد، قد يكون المستخدم حظر البوت."
                    )
