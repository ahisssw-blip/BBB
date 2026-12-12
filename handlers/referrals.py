"""Invitation referrals tracked from Telegram channel membership updates."""

import asyncio
import logging
from contextlib import asynccontextmanager
from html import escape
from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError
import database as db
from handlers.common import send_phone_confirmation

logger = logging.getLogger(__name__)


REFERRAL_START_PAYLOAD = "free_referrals"
_invite_creation_locks: dict[int, tuple[asyncio.Lock, int]] = {}
_invite_locks_guard = asyncio.Lock()


@asynccontextmanager
async def _invite_lock_for_user(user_id: int):
    async with _invite_locks_guard:
        lock, references = _invite_creation_locks.get(user_id, (asyncio.Lock(), 0))
        _invite_creation_locks[user_id] = (lock, references + 1)
    try:
        async with lock:
            yield
    finally:
        async with _invite_locks_guard:
            lock, references = _invite_creation_locks[user_id]
            if references == 1:
                del _invite_creation_locks[user_id]
            else:
                _invite_creation_locks[user_id] = (lock, references - 1)


def _keyboard(
    user_id: int,
    settings: dict,
    invite: str | None = None,
):
    rows = []
    if invite:
        rows.append(
            [InlineKeyboardButton("📋 نسخ رابط الدعوة", copy_text=CopyTextButton(text=invite))]
        )
        share_text = f"🎁 انضم إلى القناة عبر رابط الدعوة الخاص بي:\n{invite}"
        rows.append(
            [
                InlineKeyboardButton(
                    "📤 نسخ بطاقة المشاركة", copy_text=CopyTextButton(text=share_text)
                )
            ]
        )
    elif settings.get("enabled") and settings.get("channel_id"):
        rows.append([InlineKeyboardButton("🔗 إنشاء رابط الدعوة", callback_data="ref:create")])
    rows += [
        [InlineKeyboardButton("🎁 طلب اشتراك مجاني", callback_data="ref:request")],
        [InlineKeyboardButton("📋 تفاصيل إحالاتي", callback_data="ref:details:0")],
        [InlineKeyboardButton("ℹ️ كيف تُحتسب الإحالة؟", callback_data="ref:explain")],
        [InlineKeyboardButton("🔄 تحديث", callback_data="ref:refresh")],
    ]
    return InlineKeyboardMarkup(rows)


def referral_view(user_id: int):
    settings = db.db_get_referral_settings()
    stats = db.db_referral_stats(user_id)
    enabled = bool(settings["enabled"] and settings["channel_id"])
    text = "🎁 <b>اشتراك مجاني بالدعوات</b>\n\n"
    if not enabled:
        return text + "النظام غير متاح حاليًا. سيظهر الرابط بعد تفعيله من الإدارة.", _keyboard(
            user_id, settings
        )
    required = int(settings["points_required"])
    text += (
        f"المحتسبة: <b>{stats['counted']}</b>\nبانتظار قبول أدمن القناة: <b>{stats['pending']}</b>\n"
        f"الملغاة: <b>{stats['revoked']}</b>\nالمطلوب: <b>{required}</b>\n"
        f"المتبقي: <b>{max(0, required - stats['available'])}</b>\n\n"
        "بعد الوصول للرقم المطلوب، أرسل طلب الاشتراك المجاني. يبدأ التفعيل بعد مراجعة الإدارة والموافقة على الطلب."
    )
    invite = db.db_get_user_invite_link(user_id, int(settings["channel_id"]))
    if invite:
        text = (
            "🎁 <b>اشتراك مجاني بالدعوات</b>\n\n"
            f"🔗 <b>رابط دعوتك:</b>\n<code>{escape(str(invite['invite_link']))}</code>\n\n"
            + text.removeprefix("🎁 <b>اشتراك مجاني بالدعوات</b>\n\n")
        )
    return text, _keyboard(
        user_id,
        settings,
        invite["invite_link"] if invite else None,
    )


def _referral_explanation_view():
    text = (
        "ℹ️ <b>كيف يعمل الاشتراك المجاني بالدعوات؟</b>\n\n"
        "1. أنشئ رابطك وشاركه بنفسك؛ لا تُحتسب نقطة عند النسخ أو المشاركة.\n"
        "2. يرسل المدعو طلب انضمام إلى القناة.\n"
        "3. يقبل أي أدمن في القناة الطلب؛ تبدأ فترة التحقق.\n"
        "4. بعد انتهاء التحقق يفحص البوت بقاء المدعو؛ عند بقائه تُحتسب الإحالة.\n"
        "5. تُلغى الإحالة إذا لم يكتمل الانضمام أو غادر المدعو.\n\n"
        "تغيير قناة الدعوات لا يحذف الإحالات أو النقاط القديمة؛ الروابط الجديدة تخص القناة الحالية."
    )
    return text, InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔙 العودة إلى الإحالات", callback_data="ref:refresh")]]
    )


async def _referral_details_view(user_id: int, page: int = 0):
    page_size = 8
    total = await asyncio.to_thread(db.db_count_user_referrals, user_id)
    page_count = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(int(page), page_count - 1))
    referrals = await asyncio.to_thread(
        db.db_list_user_referrals, user_id, page_size, page * page_size
    )
    labels = {
        "join_requested": "بانتظار قبول أدمن القناة",
        "counted": "محتسبة",
        "revoked": "ملغاة",
        "rejected": "مرفوضة",
    }
    text = (
        "📋 <b>تفاصيل إحالاتي</b>\n\n"
        "لا تُحتسب النقطة عند فتح الرابط أو إرسال الطلب؛ تبدأ فترة التحقق بعد قبول أي أدمن للقناة، ثم تُحتسب عند اكتمالها وبقاء العضو.\n\n"
    )
    if not referrals:
        text += "لا توجد إحالات مسجلة بعد."
    else:
        for row in referrals:
            text += (
                f"<b>إحالة #{int(row['id'])}</b> — {escape(labels.get(row['status'], row['status']))}\n"
                f"تاريخ الطلب: {escape(str(row['requested_at']))}\n"
                f"آخر حالة: {escape(str(row['counted_at'] or row['revoked_at'] or row['approved_at'] or '—'))}\n\n"
            )
    nav = []
    if page:
        nav.append(InlineKeyboardButton("⬅️ السابق", callback_data=f"ref:details:{page - 1}"))
    if page + 1 < page_count:
        nav.append(InlineKeyboardButton("التالي ➡️", callback_data=f"ref:details:{page + 1}"))
    rows = [nav] if nav else []
    rows.append([InlineKeyboardButton("🔙 الاشتراك المجاني بالدعوات", callback_data="ref:refresh")])
    return text, InlineKeyboardMarkup(rows)


async def show_referrals(update, context):
    text, markup = await asyncio.to_thread(referral_view, update.effective_user.id)
    query = update.callback_query
    if query:
        try:
            await query.edit_message_text(
                text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
            logger.info("Referral view was already displayed")
    else:
        await update.message.reply_text(
            text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True
        )


async def handle_referral_admin_input(update, context, text: str) -> bool:
    action = str(context.user_data.get("admin_action") or "")
    if not action.startswith("referral_setting:"):
        return False
    setting = action.split(":", 1)[1]
    try:
        value = int(str(text).strip())
        bounds = {
            "count_hours": (1, 720),
            "points_required": (1, 100000),
            "free_duration_days": (1, 3650),
        }
        minimum, maximum = bounds[setting]
        if not minimum <= value <= maximum:
            raise ValueError
        await asyncio.to_thread(
            db.db_set_referral_settings,
            **{setting: value},
            actor_id=update.effective_user.id,
        )
    except (KeyError, TypeError, ValueError):
        await update.message.reply_text(
            "القيمة غير صالحة أو خارج النطاق المسموح. أعد المحاولة أو اضغط إلغاء."
        )
        return True
    context.user_data.pop("admin_action", None)
    await update.message.reply_text(
        "✅ تم حفظ إعداد نظام الدعوات.",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("🎁 فتح إدارة الدعوات", callback_data="adm_referrals")]]
        ),
    )
    return True


async def create_invite(update, context):
    settings = await asyncio.to_thread(db.db_get_referral_settings)
    cid = settings.get("channel_id")
    if not settings.get("enabled") or not cid:
        await show_referrals(update, context)
        return
    async with _invite_lock_for_user(update.effective_user.id):
        existing = await asyncio.to_thread(
            db.db_get_user_invite_link, update.effective_user.id, int(cid)
        )
        if existing:
            await update.callback_query.answer("الرابط موجود لديك بالفعل.")
            await show_referrals(update, context)
            return
        created_link = ""
        try:
            created = await context.bot.create_chat_invite_link(
                chat_id=int(cid), name=f"ref-{update.effective_user.id}", creates_join_request=True
            )
            created_link = getattr(created, "invite_link", "")
            if not created_link:
                raise RuntimeError("Telegram returned no invite link")
            saved = await asyncio.to_thread(
                db.db_create_user_invite_link, update.effective_user.id, int(cid), created_link
            )
            if not saved or str(saved["invite_link"]) != created_link:
                try:
                    await context.bot.revoke_chat_invite_link(
                        chat_id=int(cid), invite_link=created_link
                    )
                except TelegramError:
                    logger.exception("Could not revoke an unlinked duplicate referral invite")
                await update.callback_query.answer("الرابط موجود لديك بالفعل.")
                await show_referrals(update, context)
                return
        except Exception:
            if created_link:
                try:
                    await context.bot.revoke_chat_invite_link(
                        chat_id=int(cid), invite_link=created_link
                    )
                except TelegramError:
                    logger.exception("Could not revoke referral invite after local save failure")
            logger.exception("Referral invite creation failed for channel_id=%s", cid)
            await update.callback_query.answer(
                "تعذر إنشاء الرابط أو حفظه؛ لم يُعرض رابط غير محفوظ.", show_alert=True
            )
            return
    await update.callback_query.answer("✅ تم إنشاء رابط الدعوة وحفظه.")
    await show_referrals(update, context)


async def handle_chat_member_update(update, context):
    """Create a referral and start verification after an admin accepts the request."""
    change = update.chat_member
    if not change or change.chat.type not in ("channel", "supergroup"):
        return
    new_member = change.new_chat_member
    old_member = change.old_chat_member
    invite = getattr(change, "invite_link", None)
    invite_link = getattr(invite, "invite_link", None) if invite else None
    db.db_record_channel_membership_event(
        int(new_member.user.id),
        int(change.chat.id),
        str(getattr(change.chat, "title", "") or ""),
        str(getattr(old_member, "status", "")),
        str(getattr(new_member, "status", "")),
        str(invite_link or ""),
    )
    if new_member.status not in {"member", "administrator", "creator"}:
        return
    if old_member and old_member.status in {"member", "administrator", "creator"}:
        return
    if not invite_link:
        return
    with db.db_lock:
        referral_link = (
            db.get_db()
            .execute(
                "SELECT referrer_user_id FROM referral_invite_links "
                "WHERE invite_link=? AND channel_id=? AND status='active'",
                (invite_link, int(change.chat.id)),
            )
            .fetchone()
        )
    if not referral_link or int(referral_link["referrer_user_id"]) == int(new_member.user.id):
        return
    inserted, referral = db.db_create_referral_join_request(
        int(referral_link["referrer_user_id"]),
        int(new_member.user.id),
        int(change.chat.id),
        invite_link,
    )
    if referral and referral["status"] == "join_requested":
        db.db_approve_referral(int(referral["id"]), 0)


async def handle_referral_callback(update, context) -> bool:
    query = update.callback_query
    data = str(query.data or "")
    if not data.startswith("ref:"):
        return False
    if data == "ref:view":
        await query.answer("هذا الزر قديم. افتح صفحة الدعوات من جديد.", show_alert=True)
        return True
    if data == "ref:refresh":
        await query.answer("✅ تم تحديث البيانات.")
        await show_referrals(update, context)
        return True
    if data == "ref:explain":
        text, markup = _referral_explanation_view()
        await query.answer()
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return True
    if data.startswith("ref:details:"):
        try:
            page = int(data.rsplit(":", 1)[1])
        except ValueError:
            page = 0
        text, markup = await _referral_details_view(update.effective_user.id, page)
        await query.answer()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
        return True
    if data == "ref:create":
        await create_invite(update, context)
        return True
    if data == "ref:request":
        ok, row, reason = db.db_create_free_subscription_request(update.effective_user.id)
        await query.answer("تم إرسال الطلب للإدارة." if ok else reason, show_alert=True)
        if ok:
            from config import ADMIN_IDS
            for admin_id in ADMIN_IDS:
                try:
                    await context.bot.send_message(
                        chat_id=admin_id,
                        text=f"🎁 طلب اشتراك مجاني\nالمستخدم: <code>{row['user_id']}</code>\nالنقاط المحجوزة: {row['points_reserved']}\nالمدة: {row['duration_days']} يوم",
                        parse_mode="HTML",
                        reply_markup=InlineKeyboardMarkup(
                            [[
                                InlineKeyboardButton("✅ قبول", callback_data=f"ref:subapprove:{row['id']}"),
                                InlineKeyboardButton("❌ رفض", callback_data=f"ref:subreject:{row['id']}"),
                            ]]
                        ),
                    )
                except TelegramError:
                    logger.warning("Could not notify admin about free request")
        return True
    parts = data.split(":")
    if len(parts) != 3 or update.effective_user.id not in __import__("config").ADMIN_IDS:
        await query.answer("غير مصرح أو طلب غير صالح.", show_alert=True)
        return True
    try:
        item_id = int(parts[2])
    except ValueError:
        await query.answer("طلب غير صالح.", show_alert=True)
        return True
    if parts[1] not in {"subapprove", "subreject"}:
        await query.answer("هذا الزر لم يعد مستخدمًا؛ تتم الموافقة من أدمن القناة.", show_alert=True)
        return True
    approved = parts[1] == "subapprove"
    if db.db_decide_free_subscription_request(item_id, update.effective_user.id, approved):
        if approved:
            row = db.db_get_free_subscription_request(item_id)
            try:
                if not row or row["status"] != "approved":
                    raise RuntimeError("Approved subscription request was not found by id")
                db.db_extend_subscription(int(row["user_id"]), update.effective_user.id, int(row["duration_days"]), "اشتراك مجاني بالدعوات")
                try:
                    await send_phone_confirmation(context.bot, int(row["user_id"]))
                except TelegramError:
                    logger.warning(
                        "Could not request phone for free referral user %s",
                        row["user_id"],
                        exc_info=True,
                    )
            except Exception:
                logger.exception("Free subscription grant failed after approved claim")
                db.db_revert_free_subscription_request(item_id, update.effective_user.id, "تعذر تفعيل الاشتراك بعد الموافقة، أُعيد الطلب للمراجعة.")
                await query.answer("تعذر تفعيل الاشتراك؛ أُعيد الطلب إلى قائمة المعلّقة.", show_alert=True)
                return True
        await query.edit_message_text("✅ تمت معالجة طلب الاشتراك." if approved else "❌ تم رفض طلب الاشتراك.")
    else:
        await query.answer("الطلب عولج سابقًا أو لم تعد النقاط كافية.", show_alert=True)
    return True


async def referral_membership_check_job(context):
    request_limit = asyncio.Semaphore(5)
    due_rows = await asyncio.to_thread(db.db_list_due_referrals, limit=50)

    async def verify_due(row):
        try:
            async with request_limit:
                member = await context.bot.get_chat_member(
                    chat_id=int(row["channel_id"]), user_id=int(row["referred_user_id"])
                )
            await asyncio.to_thread(
                db.db_promote_due_referral,
                int(row["id"]),
                getattr(member, "status", "") in {"member", "administrator", "creator"},
            )
        except Exception:
            logger.warning("Referral verification failed without changing state")

    await asyncio.gather(*(verify_due(row) for row in due_rows))
    cursor_key = "referral_membership_cursor"
    after_id = int(context.application.bot_data.get(cursor_key, 0) or 0)
    counted_rows = await asyncio.to_thread(db.db_list_active_counted_referrals, 50, after_id)
    if not counted_rows:
        after_id = 0
        counted_rows = await asyncio.to_thread(db.db_list_active_counted_referrals, 50, 0)

    async def verify_counted(row):
        try:
            async with request_limit:
                member = await context.bot.get_chat_member(
                    chat_id=int(row["channel_id"]), user_id=int(row["referred_user_id"])
                )
            is_member = getattr(member, "status", "") in {"member", "administrator", "creator"}
            is_member = is_member or bool(getattr(member, "is_member", False))
            if not is_member:
                await asyncio.to_thread(db.db_revoke_referral_if_member_left, int(row["id"]))
        except Exception:
            logger.warning("Counted referral membership check failed without changing state")

    await asyncio.gather(*(verify_counted(row) for row in counted_rows))
    if counted_rows:
        context.application.bot_data[cursor_key] = max(int(row["id"]) for row in counted_rows)


async def referral_channel_notification_job(context):
    pending = db.db_list_referral_channel_notifications(50)
    if not pending:
        return
    try:
        bot_user = await context.bot.get_me()
        if not bot_user.username:
            return
        entry_link = f"https://t.me/{bot_user.username}?start={REFERRAL_START_PAYLOAD}"
    except TelegramError:
        logger.warning("Could not build referral channel-change notification link")
        return
    for row in pending:
        text = (
            "📢 <b>تحديث نظام الاشتراك المجاني بالدعوات</b>\n\n"
            "تم تحديث قناة الدعوات من قبل الإدارة.\n\n"
            "تم الحفاظ على جميع نقاطك وإحالاتك السابقة دون تغيير.\n"
            "عند فتح واجهة الاشتراك المجاني سيظهر لك رابط دعوتك الجديد للقناة الحالية.\n\n"
            "لا تحتاج إلى اتخاذ أي إجراء بخصوص الإحالات السابقة."
        )
        try:
            await context.bot.send_message(
                chat_id=int(row["user_id"]),
                text=text,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🎁 فتح الاشتراك المجاني بالدعوات", url=entry_link)]]
                ),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except TelegramError:
            logger.warning(
                "Could not send referral channel-change notification to user_id=%s",
                row["user_id"],
            )
            continue
        db.db_mark_referral_channel_notification_sent(row["change_id"], row["user_id"])
