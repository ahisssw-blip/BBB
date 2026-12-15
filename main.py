#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
╔══════════════════════════════════════════════════════════╗
║         بوت الاشتراكات الاحترافي - النسخة المطورة          ║
║         تطوير: Manus AI  |  v6.0 Professional           ║
╚══════════════════════════════════════════════════════════╝
"""

import asyncio
import logging
import os
import re
import sqlite3
import traceback
from copy import copy
from logging.handlers import RotatingFileHandler
from config import ADMIN_IDS, BASE_DIR, CFG, TOKEN, validate_config
from database import init_db, close_db
from telegram import BotCommand, BotCommandScopeChat, ReactionTypeEmoji
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    Application,
    BaseUpdateProcessor,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ChatMemberHandler,
    filters,
)

from handlers.admin import (
    cmd_admin,
    cmd_sham_cash_link,
    cmd_admin_bot_ban,
    cmd_admin_channel_ban,
)
from handlers.common import (
    backup_database,
    build_channels_keyboard,
    resume_broadcasts,
    run_broadcast,
    cleanup_temp_broadcast_messages,
    begin_phone_keyboard_removal_update,
    finish_phone_keyboard_removal_update,
    install_phone_keyboard_removal_middleware,
)
from handlers.user import (
    cmd_start,
    cmd_help,
    handle_callback,
    handle_contact,
    handle_text,
    clear_waiting_inputs,
    cancel_pending_admin_action,
    cancel_phone_confirmation_on_interaction,
)
from locales import TEXT
from utils.anti_spam import (
    cleanup_spam_trackers,
    is_spamming,
    spam_tracker,
    spam_warned,
    SPAM_MUTE_SECONDS,
)
from database import (
    db_cleanup_logged_messages,
    db_get_publisher_channels,
    db_upsert_linked_channel,
)
from handlers.publisher import (
    apply_publisher_template,
    build_publisher_conversation,
    handle_post_reaction,
)
from handlers.payment import cleanup_expired_payment_links_job
from handlers.offers import expire_due_offer_claims_job
from handlers.referrals import (
    handle_chat_member_update,
    referral_channel_notification_job,
    referral_membership_check_job,
)
from background_jobs import run_background_jobs


class UserScopedUpdateProcessor(BaseUpdateProcessor):
    """Process different users concurrently while serializing each user's updates."""

    def __init__(self, max_concurrent_updates: int = 16) -> None:
        super().__init__(max_concurrent_updates)
        self._locks: dict[object, tuple[asyncio.Lock, int]] = {}
        self._locks_guard = asyncio.Lock()
        self.bot = None

    @staticmethod
    def _key(update) -> object:
        user = getattr(update, "effective_user", None)
        if user is not None:
            return ("user", int(user.id))
        chat = getattr(update, "effective_chat", None)
        if chat is not None:
            return ("chat", int(chat.id))
        return ("update", getattr(update, "update_id", id(update)))

    async def do_process_update(self, update, coroutine) -> None:
        key = self._key(update)
        async with self._locks_guard:
            lock, users = self._locks.get(key, (asyncio.Lock(), 0))
            self._locks[key] = (lock, users + 1)
        try:
            async with lock:
                token = begin_phone_keyboard_removal_update()
                try:
                    await coroutine
                finally:
                    if self.bot is not None:
                        try:
                            await finish_phone_keyboard_removal_update(self.bot, token)
                        except Exception:
                            logger.exception("Could not finish phone-keyboard removal for update")
        finally:
            async with self._locks_guard:
                lock, users = self._locks[key]
                if users == 1:
                    del self._locks[key]
                else:
                    self._locks[key] = (lock, users - 1)

    async def initialize(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

__all__ = [
    "ADMIN_IDS",
    "TEXT",
    "ParseMode",
    "build_channels_keyboard",
    "cmd_start",
    "cmd_help",
    "handle_callback",
    "handle_text",
    "run_broadcast",
    "is_spamming",
    "spam_tracker",
    "spam_warned",
    "SPAM_MUTE_SECONDS",
]

_TOKEN_PATTERN = re.compile(r"\bbot\d+:[A-Za-z0-9_-]{20,}\b")
_URL_PATTERN = re.compile(r"\b(?:https?://|tg://)\S+", re.IGNORECASE)
_EMAIL_PATTERN = re.compile(r"\b[^\s@]+@[^\s@]+\.[^\s@]+\b")
_LONG_NUMBER_PATTERN = re.compile(r"(?<!\d)\+?\d[\d\s().-]{4,}\d(?!\d)")


def _safe_sqlite_message(error: sqlite3.Error) -> str:
    """Return a compact SQLite message without secrets or multiline traces."""
    message = " ".join(str(error).split())
    message = _TOKEN_PATTERN.sub("[TELEGRAM_TOKEN_REDACTED]", message)
    return message[:300] or "(بدون تفاصيل نصية)"


def _safe_type_error_detail(error: BaseException) -> str:
    """Expose useful TypeError diagnostics while masking common secrets and identifiers."""
    if not isinstance(error, TypeError):
        return ""
    detail = " ".join(str(error).split())
    detail = _TOKEN_PATTERN.sub("[TOKEN_REDACTED]", detail)
    detail = _URL_PATTERN.sub("[URL_REDACTED]", detail)
    detail = _EMAIL_PATTERN.sub("[EMAIL_REDACTED]", detail)
    detail = _LONG_NUMBER_PATTERN.sub("[NUMBER_REDACTED]", detail)
    return detail[:300] or "(بلا رسالة تفصيلية)"


class SecretRedactingFormatter(logging.Formatter):
    def format(self, record):
        safe_record = copy(record)
        args = safe_record.args
        if isinstance(args, tuple):
            safe_record.args = tuple(
                type(value).__name__ if isinstance(value, BaseException) else value
                for value in args
            )
        elif isinstance(args, dict):
            safe_record.args = {
                key: type(value).__name__ if isinstance(value, BaseException) else value
                for key, value in args.items()
            }
        if safe_record.exc_info:
            exception_name = type(safe_record.exc_info[1]).__name__
            exception = safe_record.exc_info[1]
            if isinstance(exception, sqlite3.Error):
                safe_record.msg = (
                    f"{safe_record.getMessage()} [exception={exception_name} "
                    f"sqlite_message={_safe_sqlite_message(exception)}]"
                )
            else:
                safe_record.msg = f"{safe_record.getMessage()} [exception={exception_name}]"
            safe_record.args = ()
            safe_record.exc_info = None
            safe_record.exc_text = None
            safe_record.stack_info = None
        rendered = super().format(safe_record)
        return _TOKEN_PATTERN.sub("[TELEGRAM_TOKEN_REDACTED]", rendered)


_log_format = SecretRedactingFormatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")

_file_handler = RotatingFileHandler(
    os.environ.get("BOT_LOG_PATH", str(BASE_DIR / "bot.log")),
    maxBytes=5 * 1024 * 1024,
    backupCount=3,
    encoding="utf-8",
)
_console_handler = logging.StreamHandler()

for _handler in (_file_handler, _console_handler):
    _handler.setLevel(logging.ERROR)
    _handler.setFormatter(_log_format)

logging.basicConfig(
    level=logging.ERROR,
    handlers=[_file_handler, _console_handler],
    force=True,
)

logging.getLogger("httpx").setLevel(logging.ERROR)
logging.getLogger("httpcore").setLevel(logging.ERROR)
logger = logging.getLogger(__name__)


def _error_hint(error):
    if error is None:
        return "لم يصل كائن الاستثناء؛ راجع سجل الخادم."

    name = type(error).__name__
    message = str(error).lower()

    if isinstance(error, sqlite3.OperationalError):
        _, hint = _sqlite_operational_diagnostic(error)
        return hint

    if name == "Forbidden":
        return "Telegram رفض الإجراء؛ تحقق من حظر المستخدم أو صلاحيات البوت."
    if "message is not modified" in message:
        return "الرسالة والأزرار لم تتغير؛ غالبًا خطأ غير ضار."
    if "there is no text in the message to edit" in message:
        return "الكود حاول تعديل نص في رسالة وسائط؛ استخدم تعديل الشرح أو أرسل رسالة جديدة."
    if name == "BadRequest":
        return "Telegram رفض محتوى الطلب؛ راجع وصف الخطأ والسطر المحدد."
    if name == "TimedOut":
        return "انتهت مهلة الاتصال؛ تحقق من اتصال الاستضافة بـ Telegram، ثم جرّب مجددًا."
    if name in ("TypeError", "ValueError"):
        return "راجع نوع القيمة أو المدخل عند السطر المحدد."
    return "افحص الدالة والسطر المحددين أدناه؛ أرسل التقرير للمراجعة لتحديد الإصلاح."


def _sqlite_operational_diagnostic(error: sqlite3.OperationalError) -> tuple[str, str]:
    """Return a safe SQLite failure category and remediation hint, never raw SQL text."""
    message = str(error).lower()
    code = getattr(error, "sqlite_errorcode", None)
    primary_code = code & 0xFF if isinstance(code, int) else None

    if primary_code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} or any(
        marker in message
        for marker in ("database is locked", "database table is locked", "database is busy")
    ):
        return (
            "busy_or_locked",
            "SQLite مشغولة أو مقفلة؛ تأكد من تشغيل نسخة بوت واحدة وأن ملف القاعدة على قرص محلي دائم. أعد المحاولة بعد زوال القفل.",
        )
    if "readonly" in message or "read-only" in message:
        return (
            "readonly",
            "قاعدة SQLite للقراءة فقط؛ صحّح صلاحية الكتابة لمستخدم البوت على ملف القاعدة ومجلده، وتحقق من BOT_DATABASE_PATH.",
        )
    if "disk is full" in message or "database or disk is full" in message:
        return (
            "disk_full",
            "مساحة القرص غير كافية؛ أفرغ مساحة على الاستضافة ثم أعد تشغيل البوت.",
        )
    if "disk i/o error" in message or "i/o error" in message:
        return (
            "io_error",
            "SQLite تعذرت عليها عملية إدخال/إخراج؛ تحقق من سلامة القرص الدائم ومساره، ولا تحذف قاعدة البيانات.",
        )
    if any(marker in message for marker in ("malformed", "not a database", "database disk image")):
        return (
            "database_corrupt",
            "يبدو أن ملف SQLite تالف أو ليس قاعدة صالحة؛ أوقف البوت وخذ نسخة من الملف قبل أي استعادة أو إصلاح.",
        )
    if "unable to open database file" in message:
        return (
            "open_failed",
            "تعذر فتح ملف SQLite؛ تحقق من BOT_DATABASE_PATH ووجود المجلد وصلاحيات مستخدم البوت على المجلد والملف.",
        )
    if any(
        marker in message for marker in ("no such table", "no such column", "has no column named")
    ):
        return (
            "schema_mismatch",
            "مخطط قاعدة البيانات لا يطابق الكود؛ تأكد من أن البوت يستخدم ملف القاعدة الصحيح وأن init_db اكتمل بعد التحديث.",
        )
    return (
        "other_operational_error",
        "حدث خطأ SQLite تشغيلي؛ استخدم تصنيف ورمز SQLite أدناه، وافحص مسار القاعدة وصلاحياتها وسلامة القرص قبل تعديل البيانات.",
    )


def _is_expired_callback_query_error(error) -> bool:
    if not isinstance(error, BadRequest):
        return False
    message = str(error).lower()
    return "query is too old" in message or "query id is invalid" in message


def _is_unchanged_message_error(error) -> bool:
    return isinstance(error, BadRequest) and "message is not modified" in str(error).lower()


async def global_error_handler(update, context):
    error = context.error
    if _is_expired_callback_query_error(error):
        logger.info("Ignored expired Telegram callback query")
        return
    if _is_unchanged_message_error(error):
        logger.info("Ignored Telegram edit because the message was already current")
        return
    error_type = type(error).__name__ if error is not None else "unknown"

    all_frames = traceback.extract_tb(error.__traceback__) if error and error.__traceback__ else []
    app_frames = [
        frame
        for frame in all_frames
        if "/handlers/" in frame.filename or frame.filename.endswith("/main.py")
    ]

    if app_frames:
        frame = app_frames[-1]
        filename = frame.filename.rsplit("/", 1)[-1]
        location = f"{filename}:{frame.lineno} داخل {frame.name}"
        stack = " ← ".join(
            f"{item.filename.rsplit('/', 1)[-1]}:{item.lineno} ({item.name})"
            for item in app_frames[-5:]
        )
    elif all_frames:
        frame = all_frames[-1]
        filename = frame.filename.rsplit("/", 1)[-1]
        location = f"{filename}:{frame.lineno} داخل {frame.name} (إطار خارج ملفات البوت)"
        stack = " ← ".join(
            f"{item.filename.rsplit('/', 1)[-1]}:{item.lineno} ({item.name})"
            for item in all_frames[-5:]
        )
    else:
        location = "غير محدد؛ لا يوجد إطار من كود المشروع في traceback"
        stack = "لا يوجد traceback تطبيقي متاح"

    sqlite_context = ""
    if isinstance(error, sqlite3.OperationalError):
        category, _ = _sqlite_operational_diagnostic(error)
        sqlite_code = getattr(error, "sqlite_errorcode", None)
        sqlite_name = getattr(error, "sqlite_errorname", None)
        safe_code = str(sqlite_code) if isinstance(sqlite_code, int) else "غير متاح"
        safe_name = sqlite_name if isinstance(sqlite_name, str) else "غير متاح"
        sqlite_context = (
            f"تصنيف SQLite: {category}\n"
            f"رمز SQLite: {safe_name} (code={safe_code})\n"
        )
        sqlite_message = _safe_sqlite_message(error)
        logger.error(
            "SQLite diagnostic category=%s sqlite_errorname=%s sqlite_errorcode=%s sqlite_message=%s",
            category,
            safe_name,
            safe_code,
            sqlite_message,
        )

    type_error_detail = _safe_type_error_detail(error) if error is not None else ""
    if type_error_detail:
        logger.error("TypeError diagnostic (redacted): %s", type_error_detail)

    logger.error(
        "Unhandled Telegram update failure (%s) at %s | path=%s",
        error_type,
        location,
        stack,
        exc_info=(type(error), error, error.__traceback__) if error else None,
    )

    if isinstance(error, (NetworkError, TimedOut, RetryAfter)):
        logger.warning(
            "Skipped admin error report because Telegram is unavailable or rate-limited (%s)",
            error_type,
        )
        return

    report = (
        "🚨 خطأ في البوت\n"
        f"النوع: {error_type}\n"
        f"آخر موضع في المشروع: {location}\n"
        f"مسار الاستدعاء: {stack}\n"
    )
    if type_error_detail:
        report += f"تفاصيل TypeError المنقحة: {type_error_detail}\n"
    report += (
        f"{sqlite_context}"
        f"تلميح: {_error_hint(error)}\n\n"
        "تم تنقيح المدخلات الحساسة؛ يظهر نص SQLite التفصيلي المنقح في bot.log."
    )
    report = _TOKEN_PATTERN.sub("[TELEGRAM_TOKEN_REDACTED]", report)[:3900]

    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(chat_id=admin_id, text=report)
        except TelegramError:
            logger.exception(
                "Could not deliver error report to admin_id=%s",
                admin_id,
            )


async def post_init(application):
    install_phone_keyboard_removal_middleware(application.bot)
    await application.bot.set_my_commands(
        [
            BotCommand("start", "بدء البوت 🚀"),
            BotCommand("help", "مساعدة ❓"),
        ]
    )
    admin_commands = [
        BotCommand("start", "بدء البوت 🚀"),
        BotCommand("help", "مساعدة ❓"),
        BotCommand("admin", "لوحة التحكم 🛡"),
        BotCommand("sham_cash_link", "إنشاء رابط شام كاش 💳"),
        BotCommand("ban_user_bot", "حظر/رفع من البوت 🚫"),
        BotCommand("ban_user_channels", "حظر/رفع من القنوات 🚫"),
    ]
    for admin_id in ADMIN_IDS:
        try:
            await application.bot.set_my_commands(
                admin_commands,
                scope=BotCommandScopeChat(chat_id=admin_id),
            )
        except TelegramError:
            logger.warning(
                "Could not set private command menu for admin_id=%s",
                admin_id,
                exc_info=True,
            )
    if application.job_queue:
        application.job_queue.run_once(
            resume_broadcasts_job,
            when=0,
            name="resume-broadcasts",
        )
    application.create_task(
        run_background_jobs(application.bot),
        name="durable-background-worker",
    )


async def track_bot_channel(update, context):
    change = update.my_chat_member
    if not change:
        return

    chat = change.chat
    if chat.type not in ("channel", "supergroup"):
        return

    member = change.new_chat_member
    can_restrict = member.status == "creator" or (
        member.status == "administrator" and bool(getattr(member, "can_restrict_members", False))
    )

    db_upsert_linked_channel(
        chat_id=chat.id,
        title=chat.title or "",
        username=chat.username or "",
        can_restrict=can_restrict,
    )


async def auto_react_to_channel_post(update, context):
    """Add a heart to new posts in enabled publisher channels without user-facing UI."""
    post = update.channel_post
    if post is None:
        return

    await apply_publisher_template(update, context)

    is_enabled_publisher_channel = any(
        int(channel["chat_id"]) == int(post.chat_id)
        and bool(channel["enabled"])
        and bool(channel["can_post"])
        for channel in db_get_publisher_channels()
    )
    if not is_enabled_publisher_channel:
        return

    try:
        await context.bot.set_message_reaction(
            chat_id=post.chat_id,
            message_id=post.message_id,
            reaction=[ReactionTypeEmoji(emoji="❤️")],
        )
    except TelegramError as error:
        # Invalid/unsupported posts, missing rights, and transient Telegram errors
        # should not turn an otherwise healthy update into a global error report.
        logger.warning(
            "Automatic channel reaction skipped for chat_id=%s message_id=%s (%s)",
            post.chat_id,
            post.message_id,
            type(error).__name__,
        )


async def cleanup_spam_trackers_job(context):
    cleanup_spam_trackers()


async def cleanup_logged_messages_job(context):
    """Delete a bounded batch of old monitoring records outside message handling."""
    db_cleanup_logged_messages()


async def resume_broadcasts_job(context):
    await resume_broadcasts(context.application)


def main():
    validate_config(CFG)
    init_db()

    # Keep transient Telegram failures short so one slow request does not hold up
    # the update loop. These values apply to Bot API calls and getUpdates separately.
    update_processor = UserScopedUpdateProcessor(max_concurrent_updates=16)
    app = (
        Application.builder()
        .token(TOKEN)
        .connect_timeout(5)
        .read_timeout(8)
        .write_timeout(8)
        .pool_timeout(3)
        .get_updates_connect_timeout(5)
        # getUpdates is a long-polling connection; a short read timeout causes
        # needless reconnects and can delay delivery of queued commands.
        .get_updates_read_timeout(50)
        .get_updates_write_timeout(8)
        .get_updates_pool_timeout(3)
        .concurrent_updates(update_processor)
        .post_init(post_init)
        .build()
    )
    update_processor.bot = app.bot
    app.add_error_handler(global_error_handler)

    # A pending contact keyboard is dismissed on the user's next non-contact
    # message, command, or other callback; no background messages are sent.
    app.add_handler(
        CallbackQueryHandler(cancel_phone_confirmation_on_interaction), group=-2
    )
    app.add_handler(
        MessageHandler(filters.ALL & ~filters.CONTACT, cancel_phone_confirmation_on_interaction),
        group=-2,
    )

    # Any button press or slash command cancels an outstanding message-entry prompt.
    # Run in an earlier group so specialized callback handlers (including publisher
    # and reaction buttons) receive the update only after the pending mode is cleared.
    app.add_handler(CallbackQueryHandler(clear_waiting_inputs), group=-1)
    app.add_handler(MessageHandler(filters.COMMAND, clear_waiting_inputs), group=-1)

    # Register the publisher conversation before generic messages/callbacks so its steps are consumed first.
    # Commands run in the next group: if one arrives during a conversation, its
    # fallback ends that conversation and the same update then reaches the command.
    app.add_handler(build_publisher_conversation())
    app.add_handler(CommandHandler("start", cmd_start), group=1)
    app.add_handler(CommandHandler("admin", cmd_admin), group=1)
    app.add_handler(CommandHandler("sham_cash_link", cmd_sham_cash_link), group=1)
    app.add_handler(CommandHandler("ban_user_bot", cmd_admin_bot_ban), group=1)
    app.add_handler(CommandHandler("ban_user_channels", cmd_admin_channel_ban), group=1)
    app.add_handler(CommandHandler("help", cmd_help), group=1)
    app.add_handler(MessageHandler(filters.COMMAND, cancel_pending_admin_action), group=1)
    app.add_handler(
        ChatMemberHandler(
            track_bot_channel,
            ChatMemberHandler.MY_CHAT_MEMBER,
            block=False,
        )
    )
    app.add_handler(
        MessageHandler(
            filters.UpdateType.CHANNEL_POST,
            auto_react_to_channel_post,
            block=False,
        )
    )
    app.add_handler(
        ChatMemberHandler(
            handle_chat_member_update,
            ChatMemberHandler.CHAT_MEMBER,
            block=False,
        )
    )
    app.add_handler(CallbackQueryHandler(handle_post_reaction, pattern=r"^pr:"))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.CONTACT, handle_contact))
    app.add_handler(
        MessageHandler(
            (
                filters.TEXT
                | filters.FORWARDED
                | filters.PHOTO
                | filters.VIDEO
                | filters.ANIMATION
                | filters.AUDIO
                | filters.VOICE
                | filters.VIDEO_NOTE
                | filters.Document.ALL
                | filters.Sticker.ALL
                | filters.CONTACT
                | filters.LOCATION
                | filters.VENUE
                | filters.POLL
                | filters.Dice.ALL
            )
            & ~filters.COMMAND,
            handle_text,
        )
    )

    if app.job_queue:
        app.job_queue.run_repeating(
            backup_database,
            interval=21600,
            first=10,
            name="database-backup",
            job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 60},
        )
        app.job_queue.run_repeating(
            cleanup_spam_trackers_job,
            interval=600,
            first=600,
            name="cleanup-spam-trackers",
            job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 30},
        )
        app.job_queue.run_repeating(
            cleanup_logged_messages_job,
            interval=21600,
            first=900,
            name="cleanup-logged-messages",
            job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 60},
        )
        app.job_queue.run_repeating(
            referral_membership_check_job,
            interval=600,
            first=600,
            name="referral-membership-check",
            job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 30},
        )
        app.job_queue.run_repeating(
            referral_channel_notification_job,
            interval=60,
            first=10,
            name="referral-channel-notifications",
            job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 30},
        )
        app.job_queue.run_repeating(
            cleanup_expired_payment_links_job,
            interval=15,
            first=5,
            name="cleanup-expired-payment-links",
            job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 30},
        )
        app.job_queue.run_repeating(
            expire_due_offer_claims_job,
            interval=15,
            first=5,
            name="expire-due-offer-claims",
            job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 30},
        )
        app.job_queue.run_repeating(
            cleanup_temp_broadcast_messages,
            interval=30,
            first=30,
            job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 30},
        )
    logger.info("🚀 البوت v6.0 يعمل الآن بكافة التعديلات المطلوبة!")
    try:
        app.run_polling(
            allowed_updates=[
                "message",
                "callback_query",
                "my_chat_member",
                "chat_member",
                "channel_post",
            ],
            timeout=50,
            bootstrap_retries=3,
            drop_pending_updates=False,
        )
    finally:
        close_db()


if __name__ == "__main__":
    main()
