"""Payment submission, temporary Telegram payment links, and admin notices."""

import hashlib
import html
import json
import logging
import math
import secrets
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes
from telegram.helpers import escape_markdown

from config import ADMIN_IDS
from database import (
    MAX_TXID_LENGTH,
    db_add_temporary_payment_message,
    db_claim_temporary_payment_link,
    db_clear_temporary_payment_messages,
    db_create_temporary_payment_link,
    db_expire_temporary_payment_link,
    db_get_active_temporary_payment_for_user,
    db_get_expired_temporary_payment_links,
    db_get_payment_gateway_settings,
    db_get_temporary_payment_link,
    db_get_variable_payment_details,
    db_find_user_id_by_username,
    db_increment_temporary_payment_delete_attempts,
    db_insert_payment_if_new,
    db_insert_temporary_payment_if_new,
    db_remove_temporary_payment_message,
    db_set_payment_gateway_code,
    db_set_payment_gateway_duration,
    db_set_visa_payment_info,
    db_set_payment_gateway_prices,
    db_set_variable_payment_details,
    db_set_variable_payment_url,
    db_mark_temporary_payment_expiry_notice_sent,
)
from handlers.common import safe_send
from locales import TEXT

logger = logging.getLogger(__name__)


class _SafeGatewayInputError(ValueError):
    """Validation failure with a curated message safe to show to an admin."""


GATEWAY_NAMES = {
    "sham": "شام كاش",
    "syriatel": "سيريتل كاش",
    "visa": "فيزا أو ماستر كارد",
}
EXPIRED_PAYMENT_TEXT = (
    "رابط الدفع هذا منتهي الصلاحية. تواصل مع الإدارة ليتم تزويدك بصفحة دفع جديدة.\n@VNBNV"
)


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _parse_payload(link: dict) -> dict:
    try:
        payload = json.loads(link.get("payload_json") or "{}")
        return payload if isinstance(payload, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _format_damascus_time(iso_time: str) -> str:
    expires = datetime.fromisoformat(iso_time)
    try:
        local_time = expires.astimezone(ZoneInfo("Asia/Damascus"))
        zone_name = "بتوقيت دمشق"
    except Exception:
        local_time = expires.astimezone(timezone.utc)
        zone_name = "بتوقيت UTC"
    return f"{local_time.strftime('%H:%M، %Y-%m-%d')} ({zone_name})"


def _valid_https_url(value: str) -> bool:
    parsed = urlparse(value)
    return (
        parsed.scheme == "https"
        and bool(parsed.netloc)
        and not parsed.username
        and not parsed.password
    )


def format_payment_price(value) -> str:
    """Format a stored numeric price without unnecessary decimal zeroes."""
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return str(value)
    if not number.is_finite():
        return str(value)
    return format(number.normalize(), "f")


def payment_price_summary(gateway: str, price_syp=None, price_usd=None) -> str:
    """Return the customer-facing price line for the selected payment gateway."""
    syp_value = int(str(price_syp or 0).replace(",", ""))
    syp_text = f"{syp_value:,}" if syp_value > 0 else ""

    try:
        usd_value = Decimal(str(price_usd or 0))
    except (InvalidOperation, TypeError, ValueError):
        usd_value = Decimal(0)
    usd_text = format_payment_price(usd_value) if usd_value > 0 else ""

    if gateway == "sham":
        if syp_text and usd_text:
            return f"السعر: {usd_text}$ أو {syp_text} ل.س جديدة"
        if syp_text:
            return f"السعر: {syp_text} ل.س جديدة"
        if usd_text:
            return f"السعر: {usd_text}$"
    elif gateway == "syriatel" and syp_text:
        return f"السعر: {syp_text} ل.س"
    elif gateway == "visa" and usd_text:
        return f"السعر: {usd_text} دولار"
    return ""


def _parse_syp_price(value: str) -> int:
    """Parse Syrian-pound amounts, allowing comma thousands separators."""
    value = value.strip()
    groups = value.split(",")
    if len(groups) == 1:
        if not value.isdigit():
            raise _SafeGatewayInputError(
                "اكتب سعر الليرة رقمًا صحيحًا، ويمكن استخدام الفاصلة مثل 100,000."
            )
    elif (
        not 1 <= len(groups[0]) <= 3
        or not groups[0].isdigit()
        or any(len(group) != 3 or not group.isdigit() for group in groups[1:])
    ):
        raise _SafeGatewayInputError("تنسيق فاصلة سعر الليرة غير صحيح. مثال: 100,000")
    return int("".join(groups))


async def create_temporary_gateway_link(
    bot, gateway: str
) -> tuple[str | None, str | None, str | None]:
    """Create an expiring start link. Returns (url, expires_at, error_ar)."""
    if gateway not in GATEWAY_NAMES:
        return None, None, "بوابة الدفع غير معروفة."
    settings = db_get_payment_gateway_settings(gateway)
    duration = int(settings.get("duration_minutes") or 10)
    payload: dict[str, str] = {}
    consume_visa_info = False

    if gateway in ("sham", "syriatel"):
        payment_code = str(settings.get("payment_code") or "").strip()
        if not payment_code:
            return None, None, "يجب ضبط كود الدفع لهذه البوابة أولًا."
        payload["payment_code"] = payment_code
        if int(settings.get("price_syp") or 0):
            payload["price_syp"] = str(int(settings["price_syp"]))
        if float(settings.get("price_usd") or 0):
            payload["price_usd"] = str(settings["price_usd"])
    else:
        if not settings.get("visa_ready"):
            return None, None, "يجب تحديث معلومات صفحة الدفع قبل إنشاء كل رابط فيزا."
        label = str(settings.get("visa_label") or "").strip()
        payment_url = str(settings.get("visa_url") or "").strip()
        if not label or not _valid_https_url(payment_url):
            return None, None, "معلومات صفحة الدفع غير صالحة. أعد تحديث الاسم والرابط الآمن."
        payload.update({"visa_label": label, "visa_url": payment_url})
        if float(settings.get("price_usd") or 0):
            payload["price_usd"] = str(settings["price_usd"])
        consume_visa_info = True

    try:
        bot_user = await bot.get_me()
    except TelegramError:
        logger.exception("Could not get bot username for temporary payment link")
        return None, None, "تعذر إنشاء الرابط الآن. حاول مرة أخرى."
    if not bot_user.username:
        return None, None, "لا يملك البوت اسم مستخدم عامًا لإنشاء رابط Telegram."

    token = secrets.token_urlsafe(24).rstrip("=")
    digest = _token_digest(token)
    try:
        expires_at = db_create_temporary_payment_link(
            digest,
            gateway,
            payload,
            duration,
            consume_visa_info=consume_visa_info,
        )
    except Exception:
        logger.exception("Could not create temporary payment link")
        return None, None, "تعذر حفظ الرابط. لم يتم إنشاء رابط صالح."
    if not expires_at:
        return None, None, "معلومات الفيزا استُخدمت أو لم تعد جاهزة. حدّثها ثم أنشئ الرابط من جديد."
    return f"https://t.me/{bot_user.username}?start=pay_{token}", expires_at, None


async def _edit_gateway_admin_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    action: dict,
    text: str,
    reply_markup: InlineKeyboardMarkup,
) -> None:
    """Update the existing payment-gateway prompt instead of sending a new message."""
    chat_id = action.get("chat_id")
    message_id = action.get("message_id")
    if chat_id and message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=int(chat_id),
                message_id=int(message_id),
                text=text,
                reply_markup=reply_markup,
            )
            return
        except TelegramError:
            logger.exception("Could not edit payment-gateway prompt in place")
    if update.message:
        await update.message.reply_text(text, reply_markup=reply_markup)


async def _delete_gateway_admin_input(update: Update) -> None:
    if not update.message:
        return
    try:
        await update.message.delete()
    except TelegramError:
        logger.debug("Could not delete payment-gateway admin input", exc_info=True)


async def process_payment_gateway_admin_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
) -> bool:
    """Consume the admin's next message while editing a payment gateway setting."""
    action = context.user_data.get("admin_action")
    if not isinstance(action, dict):
        return False
    if action.get("type") == "payment_link_history_search":
        gateway = str(action.get("gateway") or "")
        status = str(action.get("status") or "all")
        page = int(action.get("page") or 0)
        term = text.strip()
        if not term.isdigit() or len(term) > 20:
            try:
                await context.bot.edit_message_text(
                    chat_id=int(action.get("chat_id")),
                    message_id=int(action.get("message_id")),
                    text="أرسل رقم الرابط أو ID المستخدم بالأرقام فقط.",
                    reply_markup=InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton(
                                    "🔙 رجوع للسجل",
                                    callback_data=f"adm_pgh:{gateway}:{status}:{page}",
                                )
                            ]
                        ]
                    ),
                )
            except TelegramError:
                logger.exception("Could not update payment-history search prompt")
            await _delete_gateway_admin_input(update)
            return True
        context.user_data.setdefault("payment_link_history_search", {})[gateway] = term
        context.user_data.pop("admin_action", None)
        from handlers.admin import render_payment_link_history_message

        await _delete_gateway_admin_input(update)
        await render_payment_link_history_message(
            context.bot,
            int(action.get("chat_id")),
            int(action.get("message_id")),
            gateway,
            status,
            0,
            term,
        )
        return True
    if action.get("type") == "variable_details":
        field = action.get("field")
        try:
            if field in {"text", "append_text"}:
                message = update.message
                content = message.text or message.caption or ""
                entities = message.entities or message.caption_entities or []
                if not content.strip():
                    raise _SafeGatewayInputError("النص فارغ. أرسل رسالة نصية منسقة.")
                entity_data = [entity.to_dict() for entity in entities]
                if field == "append_text":
                    current = db_get_variable_payment_details()
                    current_text = str(current.get("text") or "")
                    if current_text:
                        prefix = current_text + "\n\n"
                        offset_shift = len(prefix.encode("utf-16-le")) // 2
                        entity_data = [dict(item) for item in current.get("entities", [])] + [
                            {**entity.to_dict(), "offset": entity.offset + offset_shift}
                            for entity in entities
                        ]
                        content = prefix + content
                if len(content.encode("utf-16-le")) // 2 > 4096:
                    raise _SafeGatewayInputError(
                        "النص الكامل بعد الإضافة يتجاوز حد Telegram البالغ 4096 وحدة."
                    )
                db_set_variable_payment_details(content, entity_data)
                confirmation = (
                    "تمت إضافة النص الجديد أسفل النص السابق مع الحفاظ على التنسيق."
                    if field == "append_text"
                    else "تم حفظ النص مع تنسيقه وروابطه كما أرسلته في Telegram."
                )
                return_to = "adm_vd:text"
            elif field == "url":
                if not _valid_https_url(text.strip()):
                    raise _SafeGatewayInputError("أرسل رابطًا صحيحًا يبدأ بـ https://")
                db_set_variable_payment_url(text.strip())
                confirmation = "تم تحديث رابط صفحة التفاصيل."
                return_to = "adm_vd:url"
            else:
                raise _SafeGatewayInputError("نوع الإعداد غير معروف. أعد فتح صفحة التفاصيل.")
        except ValueError as exc:
            message = (
                str(exc)
                if isinstance(exc, _SafeGatewayInputError)
                else "تعذر التحقق من القيمة المدخلة؛ راجع الصيغة المطلوبة."
            )
            await update.message.reply_text(message)
            return True
        except Exception:
            logger.exception("Could not save variable payment details")
            await update.message.reply_text("تعذر الحفظ. لم يتم تغيير الإعداد السابق.")
            return True
        context.user_data.pop("admin_action", None)
        await update.message.reply_text(
            confirmation,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 رجوع", callback_data=return_to)]]
            ),
        )
        return True
    if action.get("type") != "payment_gateway":
        return False
    gateway = str(action.get("gateway") or "")
    field = str(action.get("field") or "")
    if gateway not in GATEWAY_NAMES:
        context.user_data.pop("admin_action", None)
        await update.message.reply_text(
            "انتهت جلسة إعداد بوابة الدفع. افتحها من لوحة الأدمن مجددًا."
        )
        return True

    return_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔙 العودة إلى إعدادات البوابة", callback_data=f"adm_pg:{gateway}")]]
    )

    try:
        value = text.strip()
        if field == "send_recipient":
            recipient = value
            if recipient.startswith("@"):
                recipient_id = db_find_user_id_by_username(recipient[1:])
                if recipient_id is None:
                    raise _SafeGatewayInputError(
                        "لم أجد هذا اليوزرنيم في مستخدمي البوت. أرسل ID صحيحًا أو تأكد أن المستخدم بدأ البوت."
                    )
            else:
                try:
                    recipient_id = int(recipient)
                    if recipient_id <= 0:
                        raise ValueError
                except ValueError:
                    raise _SafeGatewayInputError("أرسل ID موجبًا أو @username صحيحًا.")
            await context.bot.send_message(
                chat_id=recipient_id,
                text=gateway_customer_text(gateway, str(action.get("url") or "")),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            confirmation = f"تم إرسال رابط {GATEWAY_NAMES[gateway]} إلى المستخدم {recipient_id}."
        elif field == "prices":
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            if gateway == "sham":
                if len(lines) != 2:
                    raise _SafeGatewayInputError(
                        "أرسل سطرين: السعر بالليرة السورية أولًا، ثم السعر بالدولار."
                    )
                price_syp = _parse_syp_price(lines[0])
                price_usd = float(Decimal(lines[1]))
            elif gateway == "syriatel":
                if len(lines) != 1:
                    raise _SafeGatewayInputError("أرسل سعرًا واحدًا بالليرة السورية فقط.")
                price_syp = int(lines[0])
                price_usd = 0
            else:
                if len(lines) != 1:
                    raise _SafeGatewayInputError("أرسل سعرًا واحدًا بالدولار فقط.")
                price_syp = 0
                price_usd = float(Decimal(lines[0]))
            if not math.isfinite(price_usd) or price_syp < 0 or price_usd < 0:
                raise _SafeGatewayInputError("الأسعار يجب أن تكون أرقامًا محدودة وصحيحة.")
            if (gateway != "visa" and price_syp <= 0) or (gateway != "syriatel" and price_usd <= 0):
                raise _SafeGatewayInputError("يجب أن تكون الأسعار أرقامًا أكبر من صفر.")
            db_set_payment_gateway_prices(gateway, price_syp, price_usd)
            confirmation = "تم حفظ الأسعار، وستظهر في روابط الدفع الجديدة."
        elif field == "code":
            db_set_payment_gateway_code(gateway, value, actor_id=update.effective_user.id)
            confirmation = "تم تحديث كود الدفع. سيظهر في الروابط الجديدة فقط."
        elif field == "duration":
            minutes = int(value)
            if not 1 <= minutes <= 1440:
                raise _SafeGatewayInputError("أدخل عددًا من 1 إلى 1440 دقيقة.")
            db_set_payment_gateway_duration(gateway, minutes, actor_id=update.effective_user.id)
            confirmation = f"تم ضبط مدة الرابط الافتراضية على {minutes} دقيقة."
        elif field == "visa_info":
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            if len(lines) != 2:
                raise _SafeGatewayInputError(
                    "أرسل سطرين فقط: الكلمة الظاهرة أولًا، ثم رابط صفحة الدفع HTTPS ثانيًا."
                )
            label, payment_url = lines
            if len(label) > 64 or not _valid_https_url(payment_url):
                raise _SafeGatewayInputError(
                    "الكلمة لا تتجاوز 64 حرفًا، والرابط يجب أن يبدأ بـ https:// ويكون صالحًا."
                )
            db_set_visa_payment_info(label, payment_url, actor_id=update.effective_user.id)
            confirmation = "تم تحديث معلومات صفحة الدفع. استخدم «إنشاء رابط» الآن؛ يلزم تحديثها من جديد قبل الرابط التالي."
        else:
            raise _SafeGatewayInputError("نوع الإعداد غير معروف. أعد فتح إدارة البوابة.")
    except (ValueError, TypeError, InvalidOperation) as exc:
        message = (
            str(exc)
            if isinstance(exc, _SafeGatewayInputError)
            else "تعذر التحقق من القيمة المدخلة؛ راجع الصيغة والحدود المطلوبة."
        )
        await _edit_gateway_admin_prompt(
            update,
            context,
            action,
            f"⚠️ {message}\n\nأرسل القيمة الصحيحة أو اضغط رجوع.",
            return_markup,
        )
        await _delete_gateway_admin_input(update)
        return True
    except Exception:
        logger.exception("Failed to save payment gateway setting")
        await _edit_gateway_admin_prompt(
            update,
            context,
            action,
            "تعذر حفظ الإعداد. لم يتغير الإعداد السابق؛ حاول مرة أخرى أو اضغط رجوع.",
            return_markup,
        )
        await _delete_gateway_admin_input(update)
        return True

    context.user_data.pop("admin_action", None)
    await _edit_gateway_admin_prompt(
        update,
        context,
        action,
        confirmation,
        return_markup,
    )
    await _delete_gateway_admin_input(update)
    return True


def _payment_page_text(gateway: str, payload: dict, duration: int, expires_at: str) -> str:
    expiry_text = _format_damascus_time(expires_at)
    expires_utc = datetime.fromisoformat(expires_at).astimezone(timezone.utc)
    remaining_seconds = max(0, (expires_utc - datetime.now(timezone.utc)).total_seconds())
    remaining_minutes = max(1, math.ceil(remaining_seconds / 60))
    text = f"<b>بيانات الدفع المؤقتة — {html.escape(GATEWAY_NAMES[gateway])}</b>\n\n"
    if gateway in ("sham", "syriatel"):
        code = html.escape(str(payload.get("payment_code") or ""))
        text += (
            "كود التحويل:\n"
            f"<code>{code}</code>\n\n"
            "اضغط على الكود لنسخه.\n\n"
            "⚠️<b>تـــنـــبـــيـــه:</b>⚠️\n حساب الاستلام (كود التحويل بالأعلى) متغيّر باستمرار، وغير ثابت، ولانملكه، وكود التحويل يتغير بشكل آلي حسب الوسيط المتوفر.\n"
            "وكود التحويل يتغير بشكل آلي حسب الوسيط المتوفر.\n"
            "يتم الاستلام عن طريق منصة وساطة مالية، وبعد إدخالك لرقم عملية التحويل يتم تحويله لنا عملات رقمية بشكل آلي.\n"
        )
    else:
        label = html.escape(str(payload.get("visa_label") or ""))
        payment_url = html.escape(str(payload.get("visa_url") or ""), quote=True)
        text += f'<b><a href="{payment_url}">{label}</a></b>'
    text += (
        f"\n\nصلاحية الاستلام عبر هذه الصفحة: {duration} دقيقة.\n"
        f"الوقت المتبقي تقريبًا: {remaining_minutes} دقيقة.\n"
        f"تنتهي في: <b>{html.escape(expiry_text)}</b>"
    )
    price_line = payment_price_summary(
        gateway,
        payload.get("price_syp"),
        payload.get("price_usd"),
    )
    if price_line:
        text += "\n\n<b>" + html.escape(price_line) + "</b>"
    text += "\n\nبعد إتمام الدفع، أرسل رقم عملية التحويل هنا."
    return text


def gateway_share_text(gateway: str, url: str) -> str:
    """Format the generated link shown to the admin."""
    if gateway == "visa":
        return f'<b><a href="{html.escape(url, quote=True)}">Pay Now</a></b>'
    label = {
        "sham": "الإشتراك عبر شام كاش",
        "syriatel": "الإشتراك عبر سيريتل كاش",
    }[gateway]
    safe_url = html.escape(url, quote=True)
    return f'<b>{html.escape(label)}</b>\n<a href="{safe_url}">{safe_url}</a>'


def gateway_copy_text(gateway: str, url: str) -> str:
    """Formatted, hidden-link message prepared for an admin to forward or copy."""
    if gateway == "visa":
        label = "الإشتراك والدفع"
    elif gateway == "sham":
        label = "الإشتراك عبر شام كاش"
    elif gateway == "syriatel":
        label = "الإشتراك عبر سيريتل كاش"
    else:
        raise ValueError("Unknown payment gateway")
    return f'<b><a href="{html.escape(url, quote=True)}">{html.escape(label)}</a></b>'


def gateway_customer_text(gateway: str, url: str) -> str:
    """Hide the temporary URL behind the bold gateway label sent to a user."""
    if gateway == "visa":
        return f'<b><a href="{html.escape(url, quote=True)}">Pay Now</a></b>'
    label = {
        "sham": "الإشتراك عبر شام كاش",
        "syriatel": "الإشتراك عبر سيريتل كاش",
    }[gateway]
    return f'<b><a href="{html.escape(url, quote=True)}">{html.escape(label)}</a></b>'


def telegram_share_url(gateway: str, url: str) -> str:
    if gateway == "visa":
        label = "Pay Now"
        return f"https://t.me/share/url?url={quote(url, safe='')}&text={quote(label)}"
    label = {
        "sham": "الإشتراك عبر شام كاش",
        "syriatel": "الإشتراك عبر سيريتل كاش",
    }[gateway]
    # Telegram adds the `url` parameter to the prepared share message itself.
    text = label
    return f"https://t.me/share/url?url={quote(url, safe='')}&text={quote(text)}"


async def _delete_start_message(update: Update) -> None:
    if update.message:
        try:
            await update.message.delete()
        except TelegramError:
            logger.debug("Could not delete temporary-payment start command", exc_info=True)


def _clear_user_payment_state(user_data: dict, token_hash: str | None = None) -> None:
    active_token = user_data.get("temporary_payment_token")
    if token_hash is not None and active_token != token_hash:
        return
    user_data["waiting_code"] = False
    user_data.pop("temporary_payment_token", None)
    user_data.pop("pay_method", None)
    user_data.pop("sub_type", None)


async def handle_temporary_payment_start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    start_payload: str,
) -> bool:
    """Render a private payment page for a pay_<token> deep-link payload."""
    if not start_payload.startswith("pay_"):
        return False
    await _delete_start_message(update)
    user = update.effective_user
    if not user or not update.effective_chat or update.effective_chat.type != "private":
        return True

    token = start_payload[4:]
    if not token:
        await context.bot.send_message(user.id, EXPIRED_PAYMENT_TEXT)
        return True
    token_hash = _token_digest(token)
    link, status = db_claim_temporary_payment_link(token_hash, user.id)
    if status == "missing" or status == "expired":
        if link:
            await _expire_payment_record(context.bot, link, send_notice=False)
        _clear_user_payment_state(context.user_data)
        await context.bot.send_message(user.id, EXPIRED_PAYMENT_TEXT)
        if (
            link
            and int(link.get("claimed_user_id") or 0) == int(user.id)
            and not link.get("payment_id")
        ):
            db_mark_temporary_payment_expiry_notice_sent(token_hash)
        return True
    if status == "claimed_other":
        await context.bot.send_message(
            user.id,
            "هذا الرابط مخصص لمستخدم آخر. تواصل مع الأدمن @VNBNV للحصول على رابط دفع جديد.",
        )
        return True
    if status == "submitted":
        await context.bot.send_message(
            user.id,
            "تم استلام رقم العملية لهذا الرابط بالفعل. انتظر مراجعة طلب الدفع.",
        )
        return True
    if not link:
        await context.bot.send_message(user.id, EXPIRED_PAYMENT_TEXT)
        return True

    gateway = str(link["gateway"])
    payload = _parse_payload(link)
    if gateway not in GATEWAY_NAMES or not payload:
        logger.error("Temporary payment link has invalid payload: %s", token_hash)
        await context.bot.send_message(user.id, EXPIRED_PAYMENT_TEXT)
        return True

    context.user_data["waiting_code"] = True
    context.user_data["temporary_payment_token"] = token_hash
    context.user_data["pay_method"] = GATEWAY_NAMES[gateway]
    context.user_data["sub_type"] = "VIP"
    sent = await context.bot.send_message(
        chat_id=user.id,
        text=_payment_page_text(
            gateway,
            payload,
            int(link["duration_minutes"]),
            str(link["expires_at"]),
        ),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    db_add_temporary_payment_message(token_hash, sent.message_id)
    return True


async def _delete_temporary_payment_messages(bot, token_hash: str, user_id: int) -> None:
    """Delete all stored payment-detail messages for this user and link."""
    current = db_get_temporary_payment_link(token_hash) or {}
    try:
        message_ids = json.loads(current.get("payment_message_ids_json") or "[]")
    except (TypeError, json.JSONDecodeError):
        message_ids = []
    for message_id in message_ids:
        try:
            await bot.delete_message(chat_id=int(user_id), message_id=int(message_id))
            db_remove_temporary_payment_message(token_hash, int(message_id))
        except BadRequest as exc:
            if "message to delete not found" in str(exc).lower():
                db_remove_temporary_payment_message(token_hash, int(message_id))
            else:
                logger.info(
                    "Could not delete payment details for user=%s message=%s",
                    user_id,
                    message_id,
                    exc_info=True,
                )
        except TelegramError:
            logger.info(
                "Could not delete payment details for user=%s message=%s",
                user_id,
                message_id,
                exc_info=True,
            )


async def _expire_payment_record(bot, link: dict, *, send_notice: bool = True) -> bool:
    token_hash = str(link["token_hash"])
    db_expire_temporary_payment_link(token_hash)
    user_id = link.get("claimed_user_id")

    if user_id:
        await _delete_temporary_payment_messages(bot, token_hash, int(user_id))

    current = db_get_temporary_payment_link(token_hash) or {}
    try:
        remaining = json.loads(current.get("payment_message_ids_json") or "[]")
    except (TypeError, json.JSONDecodeError):
        remaining = []

    if remaining:
        attempts = db_increment_temporary_payment_delete_attempts(token_hash)
        if attempts >= 20:
            logger.error(
                "Stopping payment-message deletion retries after 20 attempts for token hash %s",
                token_hash,
            )
            db_clear_temporary_payment_messages(token_hash)

    if send_notice and user_id and not link.get("payment_id"):
        if current.get("expiry_notice_sent"):
            return True

        try:
            await bot.send_message(
                chat_id=int(user_id),
                text=EXPIRED_PAYMENT_TEXT,
            )
            db_mark_temporary_payment_expiry_notice_sent(token_hash)
            return True
        except TelegramError:
            logger.info(
                "Could not send payment-expired notice to user=%s",
                user_id,
                exc_info=True,
            )

    return False


async def cleanup_expired_payment_links(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Delete expired payment-detail messages and erase temporary secret payloads."""
    # Process a bounded batch so a restart backlog cannot monopolize the
    # Telegram connection pool. The next scheduled run continues the work.
    for link in db_get_expired_temporary_payment_links(limit=100):
        token_hash = str(link["token_hash"])
        user_id = link.get("claimed_user_id")
        await _expire_payment_record(context.bot, link)
        if user_id:
            user_data = context.application.user_data.get(int(user_id))
            if user_data is not None:
                _clear_user_payment_state(user_data, token_hash)


def restore_temporary_payment_session(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    """Restore the pending transaction-code step after a bot restart."""
    if context.user_data.get("temporary_payment_token"):
        return True
    link = db_get_active_temporary_payment_for_user(user_id)
    if not link:
        return False
    context.user_data["temporary_payment_token"] = str(link["token_hash"])
    context.user_data["waiting_code"] = True
    context.user_data["pay_method"] = GATEWAY_NAMES.get(link["gateway"], "دفع مؤقت")
    context.user_data["sub_type"] = "VIP"
    return True


async def process_payment_submission(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user,
    text: str,
) -> bool:
    """Handle a submitted transaction code; return whether the message was consumed."""
    token_hash = context.user_data.get("temporary_payment_token")
    if not token_hash and not context.user_data.get("waiting_code"):
        restore_temporary_payment_session(context, user.id)
        token_hash = context.user_data.get("temporary_payment_token")
    if not context.user_data.get("waiting_code"):
        return False

    if not text.strip() or len(text.strip()) > MAX_TXID_LENGTH:
        await update.message.reply_text(
            f"رقم العملية غير صالح. أرسله كنص لا يتجاوز {MAX_TXID_LENGTH} حرفًا."
        )
        return True

    sub_type = context.user_data.get("sub_type", "VIP")
    pay_method = context.user_data.get("pay_method", "unknown")
    try:
        if token_hash:
            pay_id, duplicate, expired = db_insert_temporary_payment_if_new(
                str(token_hash), user.id, sub_type, pay_method, text
            )
            if expired:
                _clear_user_payment_state(context.user_data, str(token_hash))
                link = db_get_temporary_payment_link(str(token_hash))
                notice_sent = False
                if link:
                    notice_sent = await _expire_payment_record(context.bot, link)
                if not notice_sent:
                    await update.message.reply_text(EXPIRED_PAYMENT_TEXT)
                try:
                    await update.message.delete()
                except TelegramError:
                    pass
                return True
        else:
            pay_id, duplicate = db_insert_payment_if_new(user.id, sub_type, pay_method, text)
    except Exception:
        logger.exception("Unable to record payment from user_id=%s", user.id)
        await update.message.reply_text(
            "تعذر تسجيل طلب الدفع الآن. حاول لاحقًا أو تواصل مع الأدمن @VNBNV."
        )
        return True

    if duplicate:
        await update.message.reply_text(
            "رقم العملية هذا مسجل مسبقًا. تحقق من الرقم وأرسل رقم العملية الصحيح."
        )
        return True
    if pay_id is None:
        await update.message.reply_text("تعذر إنشاء طلب الدفع. تواصل مع الأدمن @VNBNV.")
        return True

    if token_hash:
        try:
            await _delete_temporary_payment_messages(
                context.bot,
                str(token_hash),
                int(user.id),
            )
        except Exception:
            logger.exception(
                "Payment was recorded but its detail message could not be deleted immediately"
            )
    context.user_data["last_payment_txid_hash"] = hashlib.sha256(
        text.strip().casefold().encode("utf-8")
    ).hexdigest()
    context.user_data["waiting_code"] = False
    context.user_data.pop("temporary_payment_token", None)
    await update.message.reply_text(TEXT["payment_received"])
    try:
        await update.message.delete()
    except TelegramError:
        logger.debug("Could not remove submitted transaction number from chat", exc_info=True)

    kbd = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ قبول", callback_data=f"adm_pay_ok:{pay_id}:{user.id}:notice"
                ),
                InlineKeyboardButton(
                    "❌ رفض", callback_data=f"adm_pay_no:{pay_id}:{user.id}:notice"
                ),
            ]
        ]
    )
    for aid in ADMIN_IDS:
        await safe_send(
            context.bot,
            aid,
            text=f"🔔 *طلب دفع جديد!*\n"
            f"👤 {escape_markdown(user.first_name or '')}\n"
            f"🆔 `{user.id}`\n"
            f"💎 {escape_markdown(sub_type)}\n"
            f"💳 {escape_markdown(pay_method)}\n"
            f"🔑 `{escape_markdown(text.strip())}`",
            reply_markup=kbd,
            parse_mode=ParseMode.MARKDOWN,
        )
    return True


async def cleanup_expired_payment_links_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await cleanup_expired_payment_links(context)
    except Exception:
        logger.exception("Temporary payment-link cleanup job failed")
