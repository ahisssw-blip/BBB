"""Shared Telegram helpers, backups, and broadcast execution."""

import asyncio
import datetime
import json
import logging
import tempfile
import os
from contextvars import ContextVar
from pathlib import Path
from functools import wraps

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import Application, ContextTypes
from telegram.helpers import escape_markdown

from config import (
    ADMIN_IDS,
    BACKUP_CH_ID,
    CHANNEL_ID,
    DB_PATH,
    BTNS,
    load_public_channels,
)

from database import (
    db_backup_to,
    db_broadcast_progress,
    db_finish_broadcast,
    db_pending_broadcasts,
    db_mark_user_blocked,
    db_schedule_temp_message_deletion,
    db_get_due_temp_message_deletions,
    db_remove_temp_message_deletion,
    db_increment_temp_message_deletion_attempt,
    db_is_broadcast_target,
    db_mark_phone_confirmation_keyboard_shown,
    db_clear_phone_confirmation_keyboard,
)
from locales import TEXT

logger = logging.getLogger(__name__)
MAX_TEMP_DELETE_ATTEMPTS = 5
_PHONE_KEYBOARD_REMOVAL_TARGET = ContextVar("phone_keyboard_removal_target", default=None)
_ORIGINAL_BOT_SEND_MESSAGE = {}


def mark_phone_keyboard_removal_target(user_id: int) -> None:
    _PHONE_KEYBOARD_REMOVAL_TARGET.set(int(user_id))


def begin_phone_keyboard_removal_update():
    return _PHONE_KEYBOARD_REMOVAL_TARGET.set(None)


async def finish_phone_keyboard_removal_update(bot, token) -> None:
    target_user_id = _PHONE_KEYBOARD_REMOVAL_TARGET.get()
    try:
        if target_user_id is not None:
            _PHONE_KEYBOARD_REMOVAL_TARGET.set(None)
            original_send = _ORIGINAL_BOT_SEND_MESSAGE.get(id(bot), bot.send_message)
            try:
                removal_message = await original_send(
                    chat_id=int(target_user_id),
                    text="\u2063",
                    reply_markup=ReplyKeyboardRemove(),
                    disable_notification=True,
                )
            except TelegramError:
                logger.exception(
                    "Could not send fallback phone-keyboard removal to user_id=%s",
                    target_user_id,
                )
                return

            await asyncio.to_thread(db_clear_phone_confirmation_keyboard, int(target_user_id))
            try:
                await bot.delete_message(
                    chat_id=int(target_user_id),
                    message_id=removal_message.message_id,
                )
            except TelegramError:
                logger.warning(
                    "Fallback phone-keyboard removal was sent but could not be deleted for user_id=%s",
                    target_user_id,
                    exc_info=True,
                )
    finally:
        _PHONE_KEYBOARD_REMOVAL_TARGET.reset(token)


def install_phone_keyboard_removal_middleware(bot) -> None:
    """Attach keyboard removal to the next normal bot reply in the current update."""
    if id(bot) in _ORIGINAL_BOT_SEND_MESSAGE:
        return

    bot_class = type(bot)
    original_class_send = getattr(
        bot_class, "_phone_keyboard_original_send_message", None
    )
    if original_class_send is None:
        original_class_send = bot_class.send_message
        setattr(bot_class, "_phone_keyboard_original_send_message", original_class_send)

        async def send_message_with_keyboard_removal(self, chat_id, *args, **kwargs):
            original_send = _ORIGINAL_BOT_SEND_MESSAGE.get(id(self))
            if original_send is None:
                return await original_class_send(self, chat_id, *args, **kwargs)

            target_user_id = _PHONE_KEYBOARD_REMOVAL_TARGET.get()
            try:
                target_chat_id = int(chat_id)
            except (TypeError, ValueError):
                target_chat_id = None

            if target_user_id is None or target_chat_id != int(target_user_id):
                return await original_send(chat_id, *args, **kwargs)

            reply_markup = kwargs.get("reply_markup")
            _PHONE_KEYBOARD_REMOVAL_TARGET.set(None)
            if reply_markup is None or isinstance(reply_markup, ReplyKeyboardRemove):
                if reply_markup is None:
                    kwargs["reply_markup"] = ReplyKeyboardRemove()
                try:
                    result = await original_send(chat_id, *args, **kwargs)
                except TelegramError:
                    _PHONE_KEYBOARD_REMOVAL_TARGET.set(target_user_id)
                    raise
                await asyncio.to_thread(
                    db_clear_phone_confirmation_keyboard, int(target_user_id)
                )
                return result

            try:
                removal_message = await original_send(
                    chat_id=int(target_user_id),
                    text="\u2063",
                    reply_markup=ReplyKeyboardRemove(),
                    disable_notification=True,
                )
            except TelegramError:
                logger.exception(
                    "Could not send phone-keyboard removal before an inline reply to user_id=%s",
                    target_user_id,
                )
                _PHONE_KEYBOARD_REMOVAL_TARGET.set(target_user_id)
            else:
                await asyncio.to_thread(
                    db_clear_phone_confirmation_keyboard, int(target_user_id)
                )
                try:
                    await self.delete_message(
                        chat_id=int(target_user_id),
                        message_id=removal_message.message_id,
                    )
                except TelegramError:
                    logger.warning(
                        "Phone-keyboard removal message could not be deleted for user_id=%s",
                        target_user_id,
                        exc_info=True,
                    )
            return await original_send(chat_id, *args, **kwargs)

        setattr(bot_class, "send_message", send_message_with_keyboard_removal)

    _ORIGINAL_BOT_SEND_MESSAGE[id(bot)] = original_class_send.__get__(bot, bot_class)


def phone_confirmation_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[KeyboardButton("✅ تــأكــيــد ✅", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
        is_persistent=False,
    )


async def send_phone_confirmation(bot, user_id: int) -> None:
    await bot.send_message(
        chat_id=int(user_id),
        text=(
            "📌 إذا لم يظهر زر تـأكـيـد اسفل لوحة الكتابة، اضغط الزر الظاهر في هذه الرسالة "
            "لإظهاره مجددًا."
        ),
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("إظهار زر تـأكـيـد✅.", callback_data="phone_share:show")]]
        ),
    )
    await bot.send_message(
        chat_id=int(user_id),
        text="لاستكمال الاشتراك، اضغط «تـأكـيـد ✅».",
        reply_markup=phone_confirmation_keyboard(),
    )
    try:
        await asyncio.to_thread(db_mark_phone_confirmation_keyboard_shown, int(user_id))
    except Exception:
        logger.exception("Could not record phone keyboard display for user_id=%s", user_id)


async def safe_edit_message_text(query, text: str, **kwargs):
    """Edit a callback message, treating Telegram's unchanged-message race as a no-op."""
    try:
        return await query.edit_message_text(text, **kwargs)
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            logger.debug("Skipped callback edit because the message is already current")
            return None
        raise


async def backup_database(
    context: ContextTypes.DEFAULT_TYPE,
) -> bool:
    snapshot_path = None
    try:
        if os.environ.get("ENABLE_REMOTE_BACKUP", "0").lower() not in {"1", "true", "yes"}:
            logger.warning("Remote database backup is disabled by safe default")
            return False
        if not BACKUP_CH_ID or BACKUP_CH_ID == CHANNEL_ID:
            logger.error(
                "Remote backup target is missing or equals a public channel; refusing backup"
            )
            return False
        if not DB_PATH.exists():
            logger.error("Database backup skipped: database file does not exist")
            return False

        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        with tempfile.NamedTemporaryFile(
            prefix="bot-backup-",
            suffix=".db",
            delete=False,
        ) as f:
            snapshot_path = Path(f.name)

        # SQLite backup can briefly hold the database lock; keep it off the
        # asyncio update loop so user interactions remain responsive.
        await asyncio.to_thread(db_backup_to, snapshot_path)

        with snapshot_path.open("rb") as f:
            await context.bot.send_document(
                chat_id=BACKUP_CH_ID,
                document=f,
                caption=TEXT["backup_caption"].format(timestamp=now_str),
            )

        logger.info("Database backup sent successfully.")
        return True

    except Exception:
        logger.exception("Database backup failed")
        return False

    finally:
        if snapshot_path:
            snapshot_path.unlink(missing_ok=True)


async def validate_broadcast_message(
    bot,
    chat_id: int,
    message: str,
) -> tuple[bool, str]:
    """Validate Markdown and message length before creating a broadcast."""
    if len(message) > 3900:
        return False, "الرسالة أطول من الحد المسموح. اختصرها إلى 3900 حرف أو أقل."

    try:
        preview = await bot.send_message(
            chat_id=chat_id,
            text=TEXT["broadcast_body"].format(message=message),
            parse_mode=ParseMode.MARKDOWN,
        )
    except TelegramError:
        logger.exception("Broadcast Markdown validation failed")
        return False, ("لم يتم قبول تنسيق الرسالة. راجع تنسيق Markdown أو حاول مرة أخرى.")

    try:
        await bot.delete_message(
            chat_id=chat_id,
            message_id=preview.message_id,
        )
    except TelegramError:
        logger.warning("Could not delete the temporary broadcast validation message")

    return True, ""


async def cleanup_temp_broadcast_messages(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    # Process a bounded batch so a large backlog of old messages cannot occupy
    # the Bot API connection pool and delay interactive updates.
    tasks = db_get_due_temp_message_deletions(now, limit=25)

    for task in tasks:
        try:
            await context.bot.delete_message(
                chat_id=int(task["chat_id"]),
                message_id=int(task["message_id"]),
            )
        except BadRequest as exc:
            # BadRequest is deterministic (for example, an old message or a
            # message that is already gone); retrying it on every job run cannot help.
            db_remove_temp_message_deletion(int(task["id"]))
            logger.info(
                "Discarded non-retryable temporary deletion chat_id=%s message_id=%s (%s)",
                task["chat_id"],
                task["message_id"],
                type(exc).__name__,
            )
        except Forbidden:
            db_remove_temp_message_deletion(int(task["id"]))
            logger.warning(
                "Discarded temporary deletion after Telegram denied access chat_id=%s message_id=%s",
                task["chat_id"],
                task["message_id"],
            )
        except TelegramError as exc:
            attempts = db_increment_temp_message_deletion_attempt(int(task["id"]))

            logger.warning(
                "Could not delete temporary broadcast message "
                "chat_id=%s message_id=%s (attempt %s/%s; error=%s)",
                task["chat_id"],
                task["message_id"],
                attempts,
                MAX_TEMP_DELETE_ATTEMPTS,
                type(exc).__name__,
            )

            if attempts >= MAX_TEMP_DELETE_ATTEMPTS:
                db_remove_temp_message_deletion(int(task["id"]))
                logger.error(
                    "Stopped retrying temporary message deletion after %s failures "
                    "for chat_id=%s message_id=%s",
                    attempts,
                    task["chat_id"],
                    task["message_id"],
                )
        else:
            db_remove_temp_message_deletion(int(task["id"]))


async def run_broadcast(
    bot,
    broadcast_id: int,
    message: str,
    targets: list[int],
    start_index: int,
    sent: int,
    failed: int,
    status_msg=None,
    delete_after_minutes: int = 0,
    source_chat_id: int | None = None,
    source_message_id: int | None = None,
    blocked_count: int = 0,
) -> None:
    """Send a broadcast sequentially and persist progress after each recipient."""
    safe_message = escape_markdown(message, version=1)
    blocked = blocked_count
    for index in range(start_index, len(targets)):
        user_id = int(targets[index])
        if not db_is_broadcast_target(user_id):
            db_broadcast_progress(
                broadcast_id,
                index + 1,
                sent,
                failed,
                blocked,
            )
            continue     
        try:
            if source_chat_id is not None and source_message_id is not None:
                copied_message = await bot.copy_message(
                    chat_id=user_id,
                    from_chat_id=source_chat_id,
                    message_id=source_message_id,
                )
                sent_message_id = copied_message.message_id
            else:
                sent_message = await bot.send_message(
                    chat_id=user_id,
                    text=TEXT["broadcast_body"].format(message=safe_message),
                    parse_mode=ParseMode.MARKDOWN,
                )
                sent_message_id = sent_message.message_id

            if delete_after_minutes > 0:
                delete_at = (
                    datetime.datetime.now(datetime.timezone.utc)
                    + datetime.timedelta(minutes=delete_after_minutes)
                ).isoformat()

                try:
                    db_schedule_temp_message_deletion(
                        chat_id=user_id,
                        message_id=sent_message_id,
                        delete_at=delete_at,
                    )
                except Exception:
                    logger.exception(
                        "Message sent to user_id=%s, but its temporary "
                        "deletion task could not be saved",
                        user_id,
                    )

            sent += 1
        except TelegramError as exc:
            failed += 1
            error_text = str(exc).lower()
            if "blocked" in error_text or "forbidden" in error_text:
                blocked += 1
                db_mark_user_blocked(user_id)
            logger.warning("Broadcast delivery failed (%s)", type(exc).__name__)
        db_broadcast_progress(broadcast_id, index + 1, sent, failed, blocked)
        await asyncio.sleep(0.05)

    db_finish_broadcast(broadcast_id)
    if status_msg is not None:
        try:
            await status_msg.edit_text(
                "📊 انتهى تقرير الإذاعة\n"
                f"👥 إجمالي المستلمين المستهدفين: {len(targets)}\n"
                f"✅ تم الإرسال بنجاح: {sent}\n"
                f"❌ فشل الإرسال: {failed}\n"
                f"🚫 من حظروا البوت (ضمن حالات الفشل): {blocked}"
            )
        except TelegramError:
            logger.exception(
                "Unable to update broadcast status message for broadcast_id=%s", broadcast_id
            )


async def resume_broadcasts(application: Application) -> None:
    """Resume unfinished broadcasts after a process restart."""
    for row in db_pending_broadcasts():
        try:
            targets = json.loads(row["targets_json"] or "[]")
            if not isinstance(targets, list):
                raise ValueError("Invalid broadcast target list")
            await run_broadcast(
                application.bot,
                int(row["id"]),
                str(row["message"] or ""),
                targets,
                int(row["last_index"] or 0),
                int(row["sent_count"] or 0),
                int(row["fail_count"] or 0),
                source_chat_id=row["source_chat_id"],
                source_message_id=row["source_message_id"],
                delete_after_minutes=int(row["delete_after_minutes"] or 0),
                blocked_count=int(row["blocked_count"] or 0),
            )
        except Exception:
            logger.exception("Unable to resume broadcast_id=%s", row["id"])


async def is_subscribed(bot, user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return True
    if not CHANNEL_ID:
        return True
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=user_id)
        return member.status in ("member", "creator", "administrator")
    except TelegramError:
        logger.exception("Unable to check channel membership for user_id=%s", user_id)
        return False


def admin_only(func):
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_user:
            logger.warning("Rejected admin command without an effective user")
            return
        uid = update.effective_user.id
        if uid not in ADMIN_IDS:
            return
        return await func(update, context)

    return wrapper


async def safe_send(bot, chat_id, **kwargs):
    try:
        return await bot.send_message(chat_id=chat_id, **kwargs)
    except TelegramError:
        logger.exception("Telegram send failed for chat_id=%s", chat_id)
        return None


def build_channels_keyboard(include_back: bool = False) -> InlineKeyboardMarkup:
    """Build the main menu, keeping public channel links on their own screen."""
    kbd = [
    [
        InlineKeyboardButton(
            "القنوات العامة المجانية",
            callback_data="public_channels",
            style="success"
        )
    ],
        [
            InlineKeyboardButton(
                "🔒💎الـقـنـوات الـخـاصـة💎🔒",
                callback_data="private_channels",
                style="danger",
            )
        ],
    ]
    # حالة الاشتراك - أزرق
    kbd.append(
        [
            InlineKeyboardButton(
                "📋 حـالـة اشـتـراكـي 📋",
                callback_data="subscription_status",
                style="success",
            )
        ]
    )
    kbd.append(
        [
            InlineKeyboardButton(
                "🎁 إدخال كود اشتراك هدية",
                callback_data="gift_code",
            )
        ]
    )
    # التواصل معنا - أزرق
    kbd.append(
        [
            InlineKeyboardButton(
                "💬 تـواصـل مـعـنـا 💬",
                callback_data="support",
            )
        ]
    )

    if include_back:
        kbd.append(
            [
                InlineKeyboardButton(
                    BTNS.get("btn_back", "🔙 رجوع"),
                    callback_data="private_channels",
                )
            ]
        )

    return InlineKeyboardMarkup(kbd)


def build_public_channels_keyboard(include_back: bool = True) -> InlineKeyboardMarkup:
    """Build a page containing all configured public channels and a main-menu button."""
    channels = load_public_channels()
    keyboard = []
    row = []
    for channel in channels:
        row.append(
            InlineKeyboardButton(channel["name"], url=channel["url"], style="success")
        )
        if len(row) == 3:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)

    if include_back:
        keyboard.append(
            [InlineKeyboardButton(BTNS.get("btn_back", "🔙 رجوع"), callback_data="main_menu")]
        )
    return InlineKeyboardMarkup(keyboard)
