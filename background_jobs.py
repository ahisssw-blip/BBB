"""Durable, bounded Telegram background work backed by SQLite."""

from __future__ import annotations

import asyncio
import json
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError

from database import (
    db_claim_background_jobs,
    db_complete_background_job,
    db_enqueue_background_job,
    db_fail_background_job,
)

logger = logging.getLogger(__name__)


def enqueue_admin_notification(admin_id: int, user_id: int, text: str) -> None:
    db_enqueue_background_job(
        "send_admin_notification",
        {"admin_id": int(admin_id), "user_id": int(user_id), "text": str(text)},
        unique_key=None,
    )


def enqueue_attachment_copy(admin_id: int, chat_id: int, message_id: int) -> None:
    db_enqueue_background_job(
        "copy_attachment",
        {
            "admin_id": int(admin_id),
            "chat_id": int(chat_id),
            "message_id": int(message_id),
        },
        unique_key=f"copy:{admin_id}:{chat_id}:{message_id}",
    )


def enqueue_message_delete(chat_id: int, message_id: int) -> None:
    db_enqueue_background_job(
        "delete_message",
        {"chat_id": int(chat_id), "message_id": int(message_id)},
        unique_key=f"delete:{chat_id}:{message_id}",
    )


async def _run_job(bot, job: dict) -> None:
    payload = json.loads(str(job.get("payload_json") or "{}"))
    job_type = str(job.get("job_type") or "")
    if job_type == "send_admin_notification":
        user_id = int(payload["user_id"])
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "📝 الرد على المستخدم", callback_data=f"reply_to_{user_id}"
                    ),
                    InlineKeyboardButton(
                        "🚫 حظر المستخدم", callback_data=f"botban:{user_id}:ban"
                    ),
                ]
            ]
        )
        await bot.send_message(
            chat_id=int(payload["admin_id"]),
            text=str(payload["text"]),
            reply_markup=keyboard,
            parse_mode="MarkdownV2",
        )
    elif job_type == "copy_attachment":
        await bot.copy_message(
            chat_id=int(payload["admin_id"]),
            from_chat_id=int(payload["chat_id"]),
            message_id=int(payload["message_id"]),
        )
    elif job_type == "delete_message":
        await bot.delete_message(
            chat_id=int(payload["chat_id"]), message_id=int(payload["message_id"])
        )
    else:
        raise ValueError(f"Unsupported background job type: {job_type}")


async def run_background_jobs(bot) -> None:
    """Process durable jobs with bounded concurrency and retry after restart."""
    while True:
        jobs = db_claim_background_jobs(limit=25)
        if not jobs:
            await asyncio.sleep(0.35)
            continue
        for job in jobs:
            try:
                await _run_job(bot, job)
            except BadRequest as exc:
                # A deleted/expired Telegram message cannot become valid later.
                if "not found" in str(exc).lower() or "message to delete" in str(exc).lower():
                    db_complete_background_job(int(job["id"]))
                    continue
                db_fail_background_job(int(job["id"]), str(exc))
            except (TelegramError, ValueError, KeyError, json.JSONDecodeError) as exc:
                logger.warning(
                    "Background job failed id=%s type=%s; it will be retried: %s",
                    job.get("id"),
                    job.get("job_type"),
                    type(exc).__name__,
                )
                db_fail_background_job(int(job["id"]), str(exc))
            except Exception as exc:
                logger.exception(
                    "Unexpected background job failure id=%s type=%s",
                    job.get("id"),
                    job.get("job_type"),
                )
                db_fail_background_job(int(job["id"]), str(exc))
            else:
                db_complete_background_job(int(job["id"]))
