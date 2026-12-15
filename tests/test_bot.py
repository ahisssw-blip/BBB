import asyncio
import datetime
import hashlib
import logging
import os
import secrets
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import config
from telegram.error import BadRequest, NetworkError

# Use a disposable path before importing modules that load configuration.
os.environ.setdefault("BOT_DATABASE_PATH", str(Path(tempfile.gettempdir()) / "unused-bot-test.db"))

import database
import main


class FakeUser:
    def __init__(self, user_id=1001, first_name="Test_User", username="tester"):
        self.id = user_id
        self.first_name = first_name
        self.username = username
        self.last_name = ""


class FakeMessage:
    def __init__(self, text=""):
        self.text = text
        self.caption = None
        self.chat = SimpleNamespace(type="private", id=1001)
        self.chat_id = 1001
        self.replies = []
        self.deleted = False
        self.message_id = 9001

    async def delete(self):
        self.deleted = True

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs))
        return FakeStatusMessage()


class FakeStatusMessage:
    def __init__(self):
        self.edits = []

    async def edit_text(self, text, **kwargs):
        self.edits.append((text, kwargs))


class FakeBot:
    def __init__(self, forbidden_ids=()):
        self.sent = []
        self.forbidden_ids = set(forbidden_ids)
        self.deleted = []
        self.copied = []

    async def send_message(self, chat_id, **kwargs):
        self.sent.append((chat_id, kwargs))
        if chat_id in self.forbidden_ids:
            from telegram.error import Forbidden

            raise Forbidden("bot was blocked by the user")
        return SimpleNamespace(message_id=7000 + len(self.sent), chat=SimpleNamespace(id=chat_id))

    async def edit_message_text(self, chat_id, message_id, text, **kwargs):
        self.edited = getattr(self, "edited", [])
        self.edited.append((chat_id, message_id, text, kwargs))
        return SimpleNamespace(message_id=message_id, chat=SimpleNamespace(id=chat_id))

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    async def copy_message(self, chat_id, from_chat_id, message_id):
        self.copied.append((chat_id, from_chat_id, message_id))
        return SimpleNamespace(message_id=message_id)


class FakeQuery:
    def __init__(self, data):
        self.data = data
        self.answers = []
        self.edits = []
        self.captions = []
        self.markup_edits = []
        self.from_user = FakeUser()
        self.message = SimpleNamespace(
            text="admin payment request",
            caption=None,
            message_id=500,
            chat_id=1001,
            chat=SimpleNamespace(id=1001),
        )

    async def answer(self, *args, **kwargs):
        self.answers.append((args, kwargs))

    async def edit_message_text(self, text, **kwargs):
        self.message.text = text
        self.edits.append((text, kwargs))

    async def edit_message_caption(self, caption, **kwargs):
        self.message.caption = caption
        self.captions.append((caption, kwargs))

    async def edit_message_reply_markup(self, reply_markup=None, **kwargs):
        self.message.reply_markup = reply_markup
        self.markup_edits.append((reply_markup, kwargs))


class BotIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="telegram-bot-test-")
        database.close_db()
        database.DB_PATH = Path(self.temp_dir.name) / "database.db"
        database.init_db()
        main.ADMIN_IDS[:] = [777]
        main.spam_tracker.clear()
        main.spam_warned.clear()

    def tearDown(self):
        database.close_db()
        self.temp_dir.cleanup()

    def _offer_deadline(self, minutes=60):
        return datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=minutes)

    def _new_offer(self, capacity=2, duration=60):
        raw_token = hashlib.sha256(os.urandom(24)).hexdigest()
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        offer_id, _ = database.db_create_offer(
            token_hash,
            "اختبار عرض",
            capacity,
            self._offer_deadline(duration),
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
            777,
        )
        return offer_id, token_hash

    def test_offer_capacity_is_unique_per_user_and_atomic(self):
        offer_id, token_hash = self._new_offer(capacity=2)
        first, first_claim, first_status = database.db_claim_offer(token_hash, 1101)
        repeated_offer, repeated_claim, repeated_status = database.db_claim_offer(token_hash, 1101)
        second_offer, second_claim, second_status = database.db_claim_offer(token_hash, 1102)
        full_offer, full_claim, full_status = database.db_claim_offer(token_hash, 1103)

        self.assertEqual(first_status, "claimed")
        self.assertEqual(repeated_status, "existing")
        self.assertEqual(first_claim["id"], repeated_claim["id"])
        self.assertEqual(second_status, "claimed")
        self.assertEqual(full_status, "sold_out")
        self.assertIsNone(full_claim)
        self.assertEqual(database.db_get_offer(offer_id)["claimed_count"], 2)
        self.assertEqual(second_offer["status"], "sold_out")

    def test_bulk_offer_delete_cascades_and_recomputes_display_numbers(self):
        older_id, _ = self._new_offer()
        deleted_id, deleted_token = self._new_offer()
        newer_id, _ = self._new_offer()
        _, claim, claim_status = database.db_claim_offer(deleted_token, 2201)
        self.assertEqual(claim_status, "claimed")
        payment_id, payment_status = database.db_create_offer_payment(
            deleted_id, claim["id"], 2201, "usdt", "5"
        )
        self.assertIsNotNone(payment_id)
        self.assertEqual(payment_status, "ok")
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with database.db_lock:
            database.get_db().execute(
                """INSERT INTO payment_transactions
                   (normalized_txid,raw_txid,pay_method,amount,currency,source_type,source_id,
                    user_id,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,'offer_payment',?,?,'approved',?,?)""",
                (
                    "delete-test-tx",
                    "delete-test-tx",
                    "usdt",
                    "5",
                    "USD",
                    payment_id,
                    2201,
                    now,
                    now,
                ),
            )
            database.get_db().commit()

        self.assertEqual(database.db_get_offer(older_id)["display_number"], 1)
        self.assertEqual(database.db_get_offer(deleted_id)["display_number"], 2)
        self.assertEqual(database.db_get_offer(newer_id)["display_number"], 3)
        self.assertEqual(database.db_delete_offers([deleted_id, deleted_id, -10], 777), 1)
        self.assertIsNone(database.db_get_offer(deleted_id))
        self.assertEqual(database.db_count_offers(), 2)
        self.assertEqual(database.db_get_offer(older_id)["display_number"], 1)
        self.assertEqual(database.db_get_offer(newer_id)["display_number"], 2)
        with database.db_lock:
            conn = database.get_db()
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM offer_claims WHERE offer_id=?", (deleted_id,)
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM offer_payments WHERE offer_id=?", (deleted_id,)
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM payment_transactions WHERE source_type='offer_payment' AND source_id=?",
                    (payment_id,),
                ).fetchone()[0],
                0,
            )

    def test_offer_delete_admin_flow_selects_reviews_and_confirms(self):
        from handlers.offers import offer_admin_callback

        _, _ = self._new_offer()
        deleted_id, _ = self._new_offer()
        context = SimpleNamespace(user_data={}, bot=FakeBot())

        async def invoke(data):
            query = FakeQuery(data)
            update = SimpleNamespace(effective_user=FakeUser(777), callback_query=query)
            await offer_admin_callback(update, context, data)
            return query

        list_query = asyncio.run(invoke("offer_admin:delete_list:0"))
        first_offer_button = next(
            button
            for row in list_query.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
            if button.callback_data.startswith("offer_admin:delete_toggle:")
        )
        asyncio.run(invoke(first_offer_button.callback_data))
        self.assertEqual(context.user_data["offer_delete_selection"], [deleted_id])

        review_query = asyncio.run(invoke("offer_admin:delete_review:0"))
        self.assertIn("تأكيد الحذف النهائي", review_query.edits[0][0])
        confirm_button = next(
            button
            for row in review_query.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
            if button.callback_data == "offer_admin:delete_confirm"
        )
        confirm_query = asyncio.run(invoke(confirm_button.callback_data))
        self.assertIn("تم حذف 1", confirm_query.edits[0][0])
        self.assertIsNone(database.db_get_offer(deleted_id))
        self.assertNotIn("offer_delete_selection", context.user_data)

    def test_additional_offer_link_token_and_original_link_both_work(self):
        offer_id, original_hash = self._new_offer(capacity=3)
        raw_token = secrets.token_urlsafe(24)
        additional_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        saved_link = database.db_get_or_create_offer_link(offer_id, additional_hash, raw_token)
        self.assertEqual(saved_link["token_value"], raw_token)

        original_offer, original_claim, original_status = database.db_claim_offer(
            original_hash, 1101
        )
        extra_offer, extra_claim, extra_status = database.db_claim_offer(additional_hash, 1102)

        self.assertEqual((original_status, extra_status), ("claimed", "claimed"))
        self.assertEqual(original_offer["id"], offer_id)
        self.assertEqual(extra_offer["id"], offer_id)
        self.assertNotEqual(original_claim["id"], extra_claim["id"])

    def test_offer_link_is_reused_until_explicitly_changed(self):
        offer_id, _ = self._new_offer(capacity=3)
        first_token = secrets.token_urlsafe(24)
        first_hash = hashlib.sha256(first_token.encode("utf-8")).hexdigest()
        first_link = database.db_get_or_create_offer_link(offer_id, first_hash, first_token)
        self.assertEqual(first_link["token_value"], first_token)

        unused_token = secrets.token_urlsafe(24)
        unused_hash = hashlib.sha256(unused_token.encode("utf-8")).hexdigest()
        repeated_link = database.db_get_or_create_offer_link(offer_id, unused_hash, unused_token)
        self.assertEqual(repeated_link["token_value"], first_token)

        replacement_token = secrets.token_urlsafe(24)
        replacement_hash = hashlib.sha256(replacement_token.encode("utf-8")).hexdigest()
        replacement_link = database.db_get_or_create_offer_link(
            offer_id, replacement_hash, replacement_token, force_new=True
        )
        self.assertEqual(replacement_link["token_value"], replacement_token)
        current_link = database.db_get_or_create_offer_link(offer_id, unused_hash, unused_token)
        self.assertEqual(current_link["token_value"], replacement_token)

        self.assertEqual(database.db_claim_offer(first_hash, 1111)[2], "claimed")
        self.assertEqual(database.db_claim_offer(replacement_hash, 1112)[2], "claimed")

    def test_offer_creation_saves_the_initial_fixed_link(self):
        token = secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        offer_id, _ = database.db_create_offer(
            token_hash,
            "رابط ثابت",
            3,
            self._offer_deadline(60),
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
            777,
            link_token=token,
        )
        candidate = secrets.token_urlsafe(24)
        candidate_hash = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
        saved = database.db_get_or_create_offer_link(offer_id, candidate_hash, candidate)
        self.assertEqual(saved["token_value"], token)
        self.assertEqual(saved["token_hash"], token_hash)

    def test_legacy_offer_link_hash_table_migrates_for_fixed_link_storage(self):
        with database.db_lock:
            conn = database.get_db()
            conn.execute("DROP INDEX idx_offer_links_current")
            conn.execute("ALTER TABLE offer_links DROP COLUMN token_value")
            conn.execute("ALTER TABLE offer_links DROP COLUMN is_current")
            conn.commit()

        database.init_db()
        with database.db_lock:
            columns = {
                row[1] for row in database.get_db().execute("PRAGMA table_info(offer_links)")
            }
        self.assertIn("token_value", columns)
        self.assertIn("is_current", columns)

    def test_offer_can_be_stopped_restarted_and_reenabled_after_deadline_edit(self):
        offer_id, _ = self._new_offer()
        self.assertTrue(database.db_set_offer_status(offer_id, "closed"))
        self.assertEqual(database.db_get_offer(offer_id)["status"], "closed")
        self.assertTrue(database.db_set_offer_status(offer_id, "active"))
        self.assertEqual(database.db_get_offer(offer_id)["status"], "active")

        with database.db_lock:
            database.get_db().execute("UPDATE offers SET status='expired' WHERE id=?", (offer_id,))
            database.get_db().commit()
        self.assertFalse(database.db_set_offer_status(offer_id, "active"))
        new_deadline = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3)
        self.assertTrue(database.db_update_offer_expiry(offer_id, new_deadline))
        self.assertEqual(database.db_get_offer(offer_id)["status"], "active")

    def test_offer_deadline_update_syncs_open_claims_and_unsubmitted_payments(self):
        offer_id, token_hash = self._new_offer(capacity=3, duration=120)
        _, claim_waiting, _ = database.db_claim_offer(token_hash, 1101)
        _, claim_pending, _ = database.db_claim_offer(token_hash, 1102)
        old_expiry = claim_waiting["expires_at"]
        waiting_payment_id, waiting_status = database.db_create_offer_payment(
            offer_id, claim_waiting["id"], 1101, "usdt", "5"
        )
        pending_payment_id, pending_status = database.db_create_offer_payment(
            offer_id, claim_pending["id"], 1102, "usdt", "5"
        )
        self.assertEqual(waiting_status, "ok")
        self.assertEqual(pending_status, "ok")
        with database.db_lock:
            conn = database.get_db()
            conn.execute(
                "UPDATE offer_payments SET status='pending' WHERE id=?", (pending_payment_id,)
            )
            conn.commit()

        deadline = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=4)
        self.assertTrue(database.db_update_offer_expiry(offer_id, deadline))
        new_expiry = datetime.datetime.fromisoformat(database.db_get_offer(offer_id)["expires_at"])
        self.assertEqual(new_expiry, deadline.astimezone(datetime.timezone.utc))
        self.assertEqual(
            datetime.datetime.fromisoformat(
                database.db_get_offer_claim(claim_waiting["id"], 1101)["expires_at"]
            ),
            new_expiry,
        )
        self.assertEqual(
            datetime.datetime.fromisoformat(
                database.db_get_offer_payment(waiting_payment_id)["expires_at"]
            ),
            new_expiry,
        )
        self.assertEqual(
            database.db_get_offer_payment(pending_payment_id)["expires_at"], old_expiry
        )

    def test_offer_detail_shows_link_expiry_and_status_controls(self):
        from handlers.offers import _offer_detail

        offer_id, _ = self._new_offer()
        _, keyboard = _offer_detail(offer_id)
        callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
        self.assertIn(f"offer_admin:link:{offer_id}", callbacks)
        self.assertIn(f"offer_admin:change_link:{offer_id}", callbacks)
        self.assertIn(f"offer_admin:expiry:{offer_id}", callbacks)
        self.assertIn(f"offer_admin:close:{offer_id}", callbacks)
        fixed_url = "https://t.me/example_bot?start=offer_stable-token"
        link_text, link_keyboard = _offer_detail(offer_id, fixed_url)
        self.assertIn(f"<code>{fixed_url}</code>", link_text)
        self.assertTrue(
            any(button.url == fixed_url for row in link_keyboard.inline_keyboard for button in row)
        )
        database.db_set_offer_status(offer_id, "closed")
        _, keyboard = _offer_detail(offer_id)
        callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
        self.assertIn(f"offer_admin:activate:{offer_id}", callbacks)

    def test_admin_offer_card_reuses_fixed_link_and_change_button_rotates_it(self):
        from handlers.offers import offer_admin_callback

        class BotWithUsername(FakeBot):
            async def get_me(self):
                return SimpleNamespace(username="example_bot")

        offer_id, _ = self._new_offer(capacity=4)
        context = SimpleNamespace(bot=BotWithUsername(), user_data={})
        first_query = FakeQuery(f"offer_admin:detail:{offer_id}")
        update = SimpleNamespace(callback_query=first_query, effective_user=FakeUser(777))
        asyncio.run(offer_admin_callback(update, context, first_query.data))
        first_text = first_query.edits[0][0]
        first_link = database.db_get_current_offer_link(offer_id)
        self.assertIn(first_link["token_value"], first_text)

        second_query = FakeQuery(f"offer_admin:detail:{offer_id}")
        update.callback_query = second_query
        asyncio.run(offer_admin_callback(update, context, second_query.data))
        second_link = database.db_get_current_offer_link(offer_id)
        self.assertEqual(first_link["token_value"], second_link["token_value"])
        self.assertIn(first_link["token_value"], second_query.edits[0][0])

        change_query = FakeQuery(f"offer_admin:change_link:{offer_id}")
        update.callback_query = change_query
        asyncio.run(offer_admin_callback(update, context, change_query.data))
        changed_link = database.db_get_current_offer_link(offer_id)
        self.assertNotEqual(first_link["token_value"], changed_link["token_value"])
        self.assertIn(changed_link["token_value"], change_query.edits[0][0])
        self.assertEqual(database.db_claim_offer(first_link["token_hash"], 1121)[2], "claimed")
        self.assertEqual(database.db_claim_offer(changed_link["token_hash"], 1122)[2], "claimed")

    def test_referral_lifecycle_is_counted_on_channel_acceptance_and_revocable(self):
        settings = database.db_get_referral_settings()
        self.assertEqual(settings["enabled"], 0)
        database.db_set_referral_settings(
            enabled=True, channel_id=-1001, count_hours=48, points_required=2, actor_id=777
        )
        link = database.db_create_user_invite_link(2001, -1001, "https://t.me/+ref-one")
        self.assertEqual(link["invite_link"], "https://t.me/+ref-one")
        inserted, referral = database.db_create_referral_join_request(
            2001, 3001, -1001, "https://t.me/+ref-one"
        )
        self.assertTrue(inserted)
        duplicate, duplicate_row = database.db_create_referral_join_request(
            2001, 3001, -1001, "https://t.me/+ref-one"
        )
        self.assertFalse(duplicate)
        self.assertEqual(duplicate_row["id"], referral["id"])
        self.assertEqual(database.db_referral_stats(2001)["pending"], 1)
        self.assertTrue(database.db_approve_referral(referral["id"], 0))
        self.assertEqual(database.db_referral_stats(2001)["counted"], 0)
        with database.db_lock:
            database.get_db().execute(
                "UPDATE referrals SET count_expires_at=? WHERE id=?",
                (
                    (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)).isoformat(),
                    referral["id"],
                ),
            )
            database.get_db().commit()
        self.assertEqual(len(database.db_list_due_referrals()), 1)
        self.assertTrue(database.db_promote_due_referral(referral["id"], True))
        self.assertEqual(database.db_referral_stats(2001)["counted"], 1)
        self.assertTrue(database.db_revoke_referral_if_member_left(referral["id"]))
        self.assertEqual(database.db_referral_stats(2001)["revoked"], 1)
        change = database.db_change_referral_channel(-1002, 777)
        self.assertEqual(change["affected_users"], 1)
        pending_notifications = database.db_list_referral_channel_notifications()
        self.assertEqual(len(pending_notifications), 1)
        self.assertTrue(database.db_mark_referral_channel_notification_sent(
            pending_notifications[0]["change_id"], pending_notifications[0]["user_id"]
        ))
        self.assertEqual(database.db_list_referral_channel_notifications(), [])
        self.assertEqual(database.db_get_user_invite_link(2001, -1001)["invite_link"], "https://t.me/+ref-one")
        self.assertEqual(database.db_get_referral_settings()["channel_id"], -1002)

    def test_referral_write_failure_rolls_back_shared_sqlite_transaction(self):
        database.db_set_referral_settings(enabled=True, channel_id=-1001, actor_id=777)
        database.db_create_user_invite_link(2101, -1001, "https://t.me/+rollback-test")
        with database.db_lock:
            conn = database.get_db()
            conn.execute(
                """CREATE TRIGGER reject_referral_insert BEFORE INSERT ON referrals
                   BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END"""
            )
            conn.commit()

        with self.assertRaises(sqlite3.IntegrityError):
            database.db_create_referral_join_request(
                2101, 3101, -1001, "https://t.me/+rollback-test"
            )
        self.assertFalse(database.get_db().in_transaction)

        with database.db_lock:
            database.get_db().execute("DROP TRIGGER reject_referral_insert")
            database.get_db().commit()
        created, referral = database.db_create_referral_join_request(
            2101, 3101, -1001, "https://t.me/+rollback-test"
        )
        self.assertTrue(created)
        self.assertIsNotNone(referral)

    def test_referral_refresh_answers_with_success_notice_and_rebuilds_view(self):
        from handlers.referrals import handle_referral_callback

        query = FakeQuery("ref:refresh")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(2001))
        handled = asyncio.run(handle_referral_callback(update, SimpleNamespace()))

        self.assertTrue(handled)
        self.assertEqual(query.answers, [(("✅ تم تحديث البيانات.",), {})])
        self.assertEqual(len(query.edits), 1)
        self.assertIn("اشتراك مجاني بالدعوات", query.edits[0][0])

    def test_referral_create_button_saves_link_and_disappears(self):
        from handlers.referrals import handle_referral_callback, referral_view

        user_id = 2301
        database.db_set_referral_settings(enabled=True, channel_id=-1001, actor_id=777)
        _, initial_markup = referral_view(user_id)
        initial_callbacks = [
            button.callback_data
            for row in initial_markup.inline_keyboard
            for button in row
            if button.callback_data
        ]
        self.assertIn("ref:create", initial_callbacks)

        class CreateInviteBot(FakeBot):
            async def create_chat_invite_link(self, chat_id, name, creates_join_request):
                self.created_invite = (chat_id, name, creates_join_request)
                return SimpleNamespace(invite_link="https://t.me/+created-referral")

        query = FakeQuery("ref:create")
        context = SimpleNamespace(bot=CreateInviteBot())
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(user_id))
        asyncio.run(handle_referral_callback(update, context))

        saved = database.db_get_user_invite_link(user_id, -1001)
        self.assertEqual(saved["invite_link"], "https://t.me/+created-referral")
        self.assertEqual(query.answers, [(("✅ تم إنشاء رابط الدعوة وحفظه.",), {})])
        final_markup = query.edits[-1][1]["reply_markup"]
        final_callbacks = [
            button.callback_data
            for row in final_markup.inline_keyboard
            for button in row
            if button.callback_data
        ]
        self.assertNotIn("ref:create", final_callbacks)
        self.assertIn("ref:request", final_callbacks)

    def test_referral_details_hide_referred_user_identity_and_paginate(self):
        from handlers.referrals import handle_referral_callback

        database.db_set_referral_settings(enabled=True, channel_id=-1001, actor_id=777)
        database.db_create_user_invite_link(2302, -1001, "https://t.me/+safe-ref")
        inserted, referral = database.db_create_referral_join_request(
            2302, 3302, -1001, "https://t.me/+safe-ref"
        )
        self.assertTrue(inserted)
        query = FakeQuery("ref:details:0")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(2302))
        asyncio.run(handle_referral_callback(update, SimpleNamespace()))
        rendered = query.edits[0][0]
        self.assertIn(f"إحالة #{referral['id']}", rendered)
        self.assertNotIn("3302", rendered)

    def test_referral_explanation_is_read_only_and_share_card_uses_saved_link(self):
        from handlers.referrals import handle_referral_callback, referral_view

        user_id = 2304
        database.db_set_referral_settings(enabled=True, channel_id=-1001, actor_id=777)
        saved_link = "https://t.me/+saved-card"
        database.db_create_user_invite_link(user_id, -1001, saved_link)
        before = database.db_count_user_referrals(user_id)
        query = FakeQuery("ref:explain")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(user_id))
        asyncio.run(handle_referral_callback(update, SimpleNamespace()))
        self.assertIn("تبدأ فترة التحقق", query.edits[0][0])
        self.assertEqual(before, database.db_count_user_referrals(user_id))
        _, markup = referral_view(user_id)
        copy_texts = [
            button.copy_text.text
            for row in markup.inline_keyboard
            for button in row
            if button.copy_text
        ]
        self.assertTrue(any(saved_link in value for value in copy_texts))

    def test_referral_is_created_and_counted_when_channel_admin_accepts_member(self):
        from handlers.referrals import handle_chat_member_update

        database.db_set_referral_settings(enabled=True, channel_id=-1001, actor_id=777)
        database.db_create_user_invite_link(2306, -1001, "https://t.me/+member-ref")
        update = SimpleNamespace(
            chat_member=SimpleNamespace(
                chat=SimpleNamespace(id=-1001, type="channel"),
                old_chat_member=SimpleNamespace(status="left"),
                new_chat_member=SimpleNamespace(
                    status="member", user=SimpleNamespace(id=3306)
                ),
                invite_link=SimpleNamespace(invite_link="https://t.me/+member-ref"),
            )
        )
        asyncio.run(handle_chat_member_update(update, SimpleNamespace()))
        row = database.get_db().execute(
            "SELECT status FROM referrals WHERE referred_user_id=?", (3306,)
        ).fetchone()
        self.assertEqual(row["status"], "approved_pending")
        self.assertEqual(database.db_referral_stats(2306)["counted"], 0)

    def test_offer_defaults_are_persisted_and_independent_from_payment_settings(self):
        database.db_set_offer_default("title", "عنوان افتراضي")
        database.db_set_offer_default("description", "تفاصيل افتراضية")
        database.db_set_offer_payment_settings("usdt", "12", "", "BEP-wallet", "TRC-wallet")
        database.init_db()
        defaults = database.db_get_offer_defaults()
        payment = database.db_get_offer_payment_settings("usdt")
        self.assertEqual(
            (defaults["title"], defaults["description"]), ("عنوان افتراضي", "تفاصيل افتراضية")
        )
        self.assertEqual(
            (payment["price"], payment["wallet_trc20"], payment["wallet_bep20"]),
            ("12", "TRC-wallet", "BEP-wallet"),
        )

    def test_admin_referrals_ignores_unchanged_message_bad_request(self):
        from handlers.admin import handle_admin_callback

        class UnchangedQuery(FakeQuery):
            async def edit_message_text(self, text, **kwargs):
                raise BadRequest("Message is not modified")

        query = UnchangedQuery("adm_referrals")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(777))
        asyncio.run(handle_admin_callback(update, SimpleNamespace()))

        self.assertEqual(query.answers, [(("✅ تم تحديث بيانات نظام الدعوات.",), {})])

    def test_referral_admin_accepts_verification_duration(self):
        from handlers.referrals import handle_referral_admin_input

        context = SimpleNamespace(user_data={"admin_action": "referral_setting:count_hours"})
        update = SimpleNamespace(effective_user=FakeUser(777), message=FakeMessage("72"))
        handled = asyncio.run(handle_referral_admin_input(update, context, "72"))

        self.assertTrue(handled)
        self.assertEqual(database.db_get_referral_settings()["count_hours"], 72)
        self.assertEqual(context.user_data, {})

    def test_referral_channel_notification_retries_after_telegram_failure(self):
        from handlers.referrals import referral_channel_notification_job

        database.db_set_referral_settings(channel_id=-1001)
        database.db_create_user_invite_link(2101, -1001, "https://t.me/+ref-two")
        change = database.db_change_referral_channel(-1002, 777)
        self.assertIsNone(database.db_change_referral_channel(-1002, 777))
        self.assertEqual(change["affected_users"], 1)

        class NotificationBot(FakeBot):
            async def get_me(self):
                return SimpleNamespace(username="test_bot")

        failed_bot = NotificationBot(forbidden_ids={2101})
        asyncio.run(referral_channel_notification_job(SimpleNamespace(bot=failed_bot)))
        self.assertEqual(len(database.db_list_referral_channel_notifications()), 1)

        successful_bot = NotificationBot()
        asyncio.run(referral_channel_notification_job(SimpleNamespace(bot=successful_bot)))
        self.assertEqual(database.db_list_referral_channel_notifications(), [])
        self.assertEqual(successful_bot.sent[0][0], 2101)

    def test_legacy_helper_bot_tables_are_preserved_without_migration(self):
        with database.db_lock:
            conn = database.get_db()
            conn.execute(
                "CREATE TABLE backup_bot_verifications (user_id INTEGER PRIMARY KEY, legacy_marker TEXT)"
            )
            conn.execute(
                "CREATE TABLE backup_resume_tokens (token_hash TEXT PRIMARY KEY, legacy_marker TEXT)"
            )
            conn.execute(
                "INSERT INTO backup_bot_verifications(user_id, legacy_marker) VALUES (?, ?)",
                (9801, "keep-verification"),
            )
            conn.execute(
                "INSERT INTO backup_resume_tokens(token_hash, legacy_marker) VALUES (?, ?)",
                ("legacy-token", "keep-token"),
            )
            conn.commit()

        database.init_db()

        with database.db_lock:
            conn = database.get_db()
            verification = conn.execute(
                "SELECT legacy_marker FROM backup_bot_verifications WHERE user_id=?", (9801,)
            ).fetchone()
            resume = conn.execute(
                "SELECT legacy_marker FROM backup_resume_tokens WHERE token_hash=?",
                ("legacy-token",),
            ).fetchone()
        self.assertEqual(verification["legacy_marker"], "keep-verification")
        self.assertEqual(resume["legacy_marker"], "keep-token")

    def test_offer_expiry_is_enforced_before_claim(self):
        offer_id, token_hash = self._new_offer(capacity=5, duration=60)
        expired_at = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)
        ).isoformat()
        with database.db_lock:
            conn = database.get_db()
            conn.execute(
                "UPDATE offers SET expires_at=?,expiration_mode='global' WHERE id=?",
                (expired_at, offer_id),
            )
            conn.commit()
        _, claim, status = database.db_claim_offer(token_hash, 1201)
        self.assertEqual(status, "expired")
        self.assertIsNone(claim)
        self.assertEqual(database.db_get_offer(offer_id)["status"], "expired")

    def test_offer_deadline_parser_uses_absolute_damascus_time(self):
        from handlers.offers import _parse_offer_deadline

        damascus_tz = datetime.timezone(datetime.timedelta(hours=3))
        local_future = (datetime.datetime.now(damascus_tz) + datetime.timedelta(hours=2)).replace(
            second=0, microsecond=0
        )
        parsed = _parse_offer_deadline(local_future.strftime("%Y-%m-%d %H:%M"))
        self.assertEqual(parsed, local_future.astimezone(datetime.timezone.utc))
        with self.assertRaises(ValueError):
            _parse_offer_deadline("invalid date")
        local_past = (datetime.datetime.now(damascus_tz) - datetime.timedelta(hours=1)).strftime(
            "%Y-%m-%d %H:%M"
        )
        with self.assertRaises(ValueError):
            _parse_offer_deadline(local_past)

    def test_offer_claims_share_campaign_expiry_from_creation_time(self):
        offer_id, token_hash = self._new_offer(capacity=3, duration=30)
        campaign_expiry = datetime.datetime.fromisoformat(
            database.db_get_offer(offer_id)["expires_at"]
        )
        _, first_claim, first_status = database.db_claim_offer(token_hash, 1211)
        _, second_claim, second_status = database.db_claim_offer(token_hash, 1212)
        self.assertEqual((first_status, second_status), ("claimed", "claimed"))
        for claim, expected_user_id in ((first_claim, 1211), (second_claim, 1212)):
            self.assertEqual(claim["user_id"], expected_user_id)
            self.assertEqual(datetime.datetime.fromisoformat(claim["expires_at"]), campaign_expiry)

    def test_legacy_per_user_offer_keeps_its_individual_expiry(self):
        offer_id, token_hash = self._new_offer(capacity=3, duration=30)
        with database.db_lock:
            conn = database.get_db()
            conn.execute("UPDATE offers SET expiration_mode='per_user' WHERE id=?", (offer_id,))
            conn.commit()
        before = datetime.datetime.now(datetime.timezone.utc)
        _, claim, status = database.db_claim_offer(token_hash, 1213)
        self.assertEqual(status, "claimed")
        expiry = datetime.datetime.fromisoformat(claim["expires_at"])
        self.assertGreaterEqual(expiry, before + datetime.timedelta(minutes=30))
        self.assertLessEqual(expiry, before + datetime.timedelta(minutes=30, seconds=1))

    def test_offer_card_shows_offer_times_and_hides_visa_url_in_button(self):
        import json
        from handlers.offers import _claim_card, _fmt_user_deadline

        future = (
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=30)
        ).isoformat()
        claim = {
            "id": 82,
            "user_id": 1282,
            "title": "عرض تجريبي",
            "duration_minutes": 30,
            "claim_expires_at": future,
            "expiration_mode": "global",
            "offer_status": "active",
            "payment_settings_json": json.dumps({"visa": {"price": "12.50"}}, ensure_ascii=False),
        }
        text, _ = _claim_card(claim, None)
        self.assertIn("● ينتهي العرض بتاريخ:\n<b>", text)
        self.assertIn(_fmt_user_deadline(future), text)
        self.assertIn("باقي <b>", text)
        self.assertNotIn("من لحظة دخولك", text)
        self.assertNotIn("بدأ العرض لحسابك", text)
        visa_payment = {
            "gateway": "visa",
            "status": "awaiting_external_payment",
            "visa_url": "https://payments.example.test/offer?a=1&b=2",
            "amount": "12.50",
            "id": 91,
        }
        text, keyboard = _claim_card(claim, visa_payment)
        self.assertNotIn(visa_payment["visa_url"], text)
        self.assertNotIn("رابط الدفع:", text)
        self.assertTrue(
            any(
                button.url == visa_payment["visa_url"]
                for row in keyboard.inline_keyboard
                for button in row
            )
        )

    def test_visa_link_update_notifies_with_one_replacement_card(self):
        from handlers.offers import _replace_claim_card_with_notification

        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, 1283)
        database.db_set_offer_claim_view(claim["id"], 1283, 1283, 8111)
        payment_id, _ = database.db_create_offer_payment(
            offer_id, claim["id"], 1283, "visa", "12.50"
        )
        url = "https://payments.example.test/secure-card-page"
        self.assertTrue(database.db_attach_offer_visa_url(payment_id, url)[0])
        payment = database.db_get_offer_payment(payment_id)
        claim = database.db_get_offer_claim(claim["id"], 1283)
        bot = FakeBot()

        asyncio.run(_replace_claim_card_with_notification(SimpleNamespace(bot=bot), claim, payment))

        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(bot.deleted, [(1283, 8111)])
        sent_text = bot.sent[0][1]["text"]
        self.assertNotIn(url, sent_text)
        buttons = [
            button for row in bot.sent[0][1]["reply_markup"].inline_keyboard for button in row
        ]
        self.assertTrue(
            any(button.text == "فتح صفحة الدفع" and button.url == url for button in buttons)
        )
        self.assertEqual(database.db_get_offer_claim(claim["id"], 1283)["view_message_id"], 7001)

    def test_offer_callback_edit_timeout_is_handled_as_transient_network_failure(self):
        from handlers.offers import _safe_edit_callback_text
        from telegram.error import TimedOut

        class TimeoutQuery(FakeQuery):
            async def edit_message_text(self, text, **kwargs):
                raise TimedOut("simulated Telegram timeout")

        query = TimeoutQuery("offer:back:1")
        result = asyncio.run(
            _safe_edit_callback_text(
                SimpleNamespace(bot=FakeBot()),
                query,
                "بطاقة عرض تجريبية",
            )
        )
        self.assertIsNone(result)
        self.assertEqual(query.edits, [])

    def test_offer_description_is_saved_shown_and_returns_to_current_payment_card(self):
        from handlers.offers import _claim_card, offer_user_callback

        raw_token = hashlib.sha256(os.urandom(24)).hexdigest()
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        offer_id, _ = database.db_create_offer(
            token_hash,
            "عرض التفاصيل",
            2,
            self._offer_deadline(60),
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
            777,
            description="وصف الاشتراك\nيشمل جميع المزايا.",
        )
        _, claim, result = database.db_claim_offer(token_hash, 1291)
        self.assertEqual(result, "claimed")
        saved = database.db_get_offer_claim(claim["id"], 1291)
        self.assertEqual(saved["description"], "وصف الاشتراك\nيشمل جميع المزايا.")
        text, keyboard = _claim_card(saved, None)
        detail_button = next(
            button
            for row in keyboard.inline_keyboard
            for button in row
            if button.callback_data == f"offer:details:{claim['id']}"
        )
        self.assertEqual(detail_button.text, "📄 تفاصيل الاشتراك")
        self.assertTrue(
            any(
                button.callback_data == f"offer:refresh:{claim['id']}"
                for row in keyboard.inline_keyboard
                for button in row
            )
        )

        payment_id, status = database.db_create_offer_payment(
            offer_id, claim["id"], 1291, "usdt", "5"
        )
        self.assertEqual(status, "ok")
        self.assertTrue(
            database.db_submit_offer_payment_txid(payment_id, 1291, "details-test-txid")[0]
        )
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=FakeUser(1291))
        details_query = FakeQuery(f"offer:details:{claim['id']}")
        update.callback_query = details_query
        asyncio.run(offer_user_callback(update, context, details_query.data))
        self.assertIn("وصف الاشتراك", details_query.edits[0][0])
        self.assertIn("يشمل جميع المزايا.", details_query.edits[0][0])
        self.assertEqual(
            details_query.edits[0][1]["reply_markup"].inline_keyboard[-1][0].callback_data,
            f"offer:back:{claim['id']}",
        )

        back_query = FakeQuery(f"offer:back:{claim['id']}")
        back_query.message.chat_id = 1291
        update.callback_query = back_query
        asyncio.run(offer_user_callback(update, context, back_query.data))
        self.assertIn("🎁 <b>عرض التفاصيل</b>", back_query.edits[0][0])
        self.assertNotIn("قيد المراجعة اليدوية", back_query.edits[0][0])
        self.assertEqual(context.user_data.get("offer_waiting_payment_id"), None)
        self.assertTrue(
            any(
                button.callback_data == f"offer:refresh:{claim['id']}"
                for row in back_query.edits[0][1]["reply_markup"].inline_keyboard
                for button in row
            )
        )

    def test_payment_card_hides_subscription_details_button(self):
        from handlers.offers import _claim_card

        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, 1297)
        payment_id, _ = database.db_create_offer_payment(
            offer_id, claim["id"], 1297, "usdt", "5"
        )
        payment = database.db_get_offer_payment(payment_id)
        _, keyboard = _claim_card(claim, payment)

        callbacks = [
            button.callback_data
            for row in keyboard.inline_keyboard
            for button in row
            if button.callback_data
        ]
        self.assertNotIn(f"offer:details:{claim['id']}", callbacks)

    def test_offer_refresh_callback_rebuilds_current_offer_card(self):
        from handlers.offers import offer_user_callback

        user_id = 1298
        _, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        payment_id, payment_status = database.db_create_offer_payment(
            claim["offer_id"], claim["id"], user_id, "usdt", "5"
        )
        self.assertTrue(payment_id)
        self.assertEqual(payment_status, "ok")
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        query = FakeQuery(f"offer:refresh:{claim['id']}")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(user_id))

        handled = asyncio.run(offer_user_callback(update, context, query.data))

        self.assertTrue(handled)
        self.assertEqual(query.answers, [(('✅ تم تحديث العرض.',), {})])
        self.assertTrue(query.edits)
        self.assertIn("🎁", query.edits[0][0])
        self.assertNotIn("طريقة الدفع:", query.edits[0][0])
        refreshed_keyboard = query.edits[0][1]["reply_markup"]
        self.assertTrue(
            any(
                button.callback_data == f"offer:refresh:{claim['id']}"
                for row in refreshed_keyboard.inline_keyboard
                for button in row
            )
        )

    def test_captionless_offer_media_callback_sends_text_card_and_removes_old_buttons(self):
        from handlers.offers import offer_user_callback

        raw_token = hashlib.sha256(os.urandom(24)).hexdigest()
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        _, _ = database.db_create_offer(
            token_hash,
            "عرض بصورة",
            1,
            self._offer_deadline(60),
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
            777,
            description="تفاصيل العرض",
        )
        _, claim, status = database.db_claim_offer(token_hash, 1292)
        self.assertEqual(status, "claimed")
        bot = FakeBot()
        context = SimpleNamespace(user_data={}, bot=bot)
        update = SimpleNamespace(effective_user=FakeUser(1292))
        query = FakeQuery(f"offer:details:{claim['id']}")
        query.message.text = None
        query.message.caption = None
        query.message.chat_id = 1292
        query.message.chat = SimpleNamespace(id=1292)
        update.callback_query = query

        handled = asyncio.run(offer_user_callback(update, context, query.data))

        self.assertTrue(handled)
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("تفاصيل العرض", bot.sent[0][1]["text"])
        self.assertEqual(query.edits, [])
        self.assertEqual(query.markup_edits, [(None, {})])
        self.assertEqual(database.db_get_offer_claim(claim["id"], 1292)["view_message_id"], 7001)

    def test_blocked_user_on_offer_deeplink_is_marked_without_unhandled_forbidden(self):
        from handlers.offers import start_offer_from_deeplink

        raw_token = hashlib.sha256(os.urandom(24)).hexdigest()
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        database.db_create_offer(
            token_hash,
            "عرض محجوب",
            1,
            self._offer_deadline(60),
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
            777,
        )
        user = FakeUser(1293)
        database.db_upsert_user(user)
        bot = FakeBot(forbidden_ids={user.id})
        message = FakeMessage("/start")
        context = SimpleNamespace(user_data={}, bot=bot)
        update = SimpleNamespace(effective_user=user, effective_message=message)

        handled = asyncio.run(start_offer_from_deeplink(update, context, f"offer_{raw_token}"))

        self.assertTrue(handled)
        self.assertEqual(len(bot.sent), 1)
        row = (
            database.get_db()
            .execute("SELECT is_blocked FROM users WHERE user_id=?", (user.id,))
            .fetchone()
        )
        self.assertEqual(row["is_blocked"], 1)

    def test_subscribed_users_cannot_open_offer_deeplink(self):
        from handlers.offers import start_offer_from_deeplink

        for user_id, status in ((1294, "active"), (1295, "pending")):
            raw_token = hashlib.sha256(f"subscribed-{user_id}".encode()).hexdigest()
            token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
            database.db_create_offer(
                token_hash,
                f"عرض {status}",
                1,
                self._offer_deadline(60),
                {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
                777,
            )
            user = FakeUser(user_id)
            database.db_upsert_user(user)
            database.db_set_subscription_permanent(user_id, 777)
            if status == "pending":
                with database.db_lock:
                    database.get_db().execute(
                        "UPDATE users SET sub_status='pending' WHERE user_id=?", (user_id,)
                    )
                    database.get_db().execute(
                        "UPDATE subscriptions SET status='pending' WHERE user_id=?", (user_id,)
                    )
                    database.get_db().commit()
            bot = FakeBot()
            update = SimpleNamespace(effective_user=user, effective_message=FakeMessage("/start"))
            context = SimpleNamespace(user_data={}, bot=bot)

            handled = asyncio.run(start_offer_from_deeplink(update, context, f"offer_{raw_token}"))

            self.assertTrue(handled)
            self.assertIn("مشترك سابقًا", bot.sent[0][1]["text"])
            self.assertIn("غير المشتركين", bot.sent[0][1]["text"])

    def test_offer_description_column_migrates_existing_offer_rows(self):
        offer_id, _ = self._new_offer(capacity=2)
        with database.db_lock:
            conn = database.get_db()
            conn.execute("ALTER TABLE offers DROP COLUMN description")
            conn.commit()
        database.init_db()
        offer = database.db_get_offer(offer_id)
        self.assertEqual(offer["title"], "اختبار عرض")
        self.assertEqual(offer["description"], "")

    def test_offer_payment_methods_are_enabled_globally_and_visa_link_is_shared(self):
        from handlers.offers import (
            _enabled_configured_methods,
            _settings_menu,
            _claim_payment_snapshot,
        )

        database.db_set_offer_payment_settings("usdt", "5", wallet_trc20="T-wallet")
        database.db_set_offer_payment_settings("sham_usd", "10", payment_code="SHAM-CODE")
        database.db_set_offer_payment_enabled("usdt", True)
        database.db_set_offer_payment_enabled("sham_usd", False)

        settings = {
            method: database.db_get_offer_payment_settings(method)
            for method in ("usdt", "sham_usd", "visa")
        }
        self.assertEqual(_enabled_configured_methods(settings), ["usdt"])
        _, keyboard = _settings_menu()
        callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
        self.assertIn("offer_admin:toggle_active:usdt", callbacks)
        self.assertIn("offer_admin:toggle_active:sham_usd", callbacks)
        self.assertIn("offer_admin:public_visa_url", callbacks)

        visa_url = "https://payments.example.test/shared-checkout"
        database.db_set_offer_public_visa_url(visa_url)
        database.db_set_offer_payment_settings("visa", "12.50")
        visa_settings = database.db_get_offer_payment_settings("visa")
        self.assertEqual(visa_settings["public_visa_url"], visa_url)
        database.db_set_offer_payment_enabled("visa", True)

        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, 1288)
        with database.db_lock:
            database.get_db().execute(
                "UPDATE offers SET payment_settings_json=? WHERE id=?",
                ('{"visa":{"price":"12.50"}}', offer_id),
            )
            database.get_db().commit()
        claim = database.db_get_offer_claim(claim["id"], 1288)
        self.assertEqual(list(_claim_payment_snapshot(claim)), ["usdt", "visa"])
        self.assertEqual(_claim_payment_snapshot(claim)["visa"]["public_visa_url"], visa_url)
        payment_id, status = database.db_create_offer_payment(
            offer_id, claim["id"], 1288, "visa", "12.50", visa_url=visa_url
        )
        self.assertEqual(status, "ok")
        payment = database.db_get_offer_payment(payment_id)
        self.assertEqual(payment["status"], "awaiting_external_payment")
        self.assertEqual(payment["visa_url"], visa_url)

    def test_skip_offer_details_callback_creates_offer(self):
        class CreationBot(FakeBot):
            async def get_me(self):
                return SimpleNamespace(username="sample_offer_bot")

        user = FakeUser(777)
        database.db_set_offer_payment_settings("usdt", "5", wallet_trc20="T-wallet")
        database.db_set_offer_payment_enabled("usdt", True)
        context = SimpleNamespace(
            user_data={
                "offer_admin_flow": {
                    "kind": "offer_create",
                    "step": "description",
                    "title": "عرض بلا تفاصيل",
                    "capacity": 3,
                    "expires_at": self._offer_deadline(60).isoformat(),
                    "payment_snapshot": {"usdt": database.db_get_offer_payment_settings("usdt")},
                    "enabled_methods": ["usdt"],
                },
                "offer_admin_prompt": {"chat_id": user.id, "message_id": 501},
            },
            bot=CreationBot(),
        )
        update = SimpleNamespace(effective_user=user)
        query = FakeQuery("offer_admin:skip_details")
        query.message.chat_id = user.id
        update.callback_query = query

        asyncio.run(main.handle_callback(update, context))

        offers = database.db_list_offers(limit=10)
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0]["title"], "عرض بلا تفاصيل")
        self.assertEqual(offers[0]["description"], "")
        self.assertNotIn("offer_admin_flow", context.user_data)
        self.assertIn("تم إنشاء العرض", context.bot.edited[0][2])

    def test_legacy_offer_payment_settings_migrate_once_and_preserve_later_disable(self):
        database.db_set_offer_payment_settings("usdt", "5", wallet_trc20="T-wallet")
        with database.db_lock:
            conn = database.get_db()
            conn.execute("ALTER TABLE offer_payment_settings DROP COLUMN enabled")
            conn.execute("ALTER TABLE offer_payment_settings DROP COLUMN public_visa_url")
            conn.commit()

        database.init_db()
        self.assertEqual(database.db_get_offer_payment_settings("usdt")["enabled"], 1)
        database.db_set_offer_payment_enabled("usdt", False)
        database.init_db()
        self.assertEqual(database.db_get_offer_payment_settings("usdt")["enabled"], 0)

    def test_approved_offer_sends_success_with_private_channels_button_and_removes_offer_card(self):
        from handlers.offers import _notify_user_offer_decision

        user_id = 1292
        database.db_upsert_user(FakeUser(user_id))
        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        database.db_set_offer_claim_view(claim["id"], user_id, user_id, 8120)
        payment_id, _ = database.db_create_offer_payment(
            offer_id, claim["id"], user_id, "usdt", "5"
        )
        self.assertTrue(
            database.db_submit_offer_payment_txid(payment_id, user_id, "approved-offer-txid")[0]
        )
        self.assertTrue(database.db_decide_offer_payment(payment_id, True))
        payment = database.db_get_offer_payment(payment_id)
        bot = FakeBot()

        asyncio.run(_notify_user_offer_decision(SimpleNamespace(bot=bot), payment, True))

        self.assertEqual(len(bot.sent), 3)
        self.assertIn("تم تفعيل اشتراكك بنجاح", bot.sent[0][1]["text"])
        self.assertEqual(
            bot.sent[2][1]["reply_markup"].keyboard[0][0].text,
            "📱 مشاركة رقم الهاتف",
        )
        buttons = [
            button for row in bot.sent[0][1]["reply_markup"].inline_keyboard for button in row
        ]
        self.assertEqual(buttons[0].callback_data, "private_channels")
        self.assertEqual(bot.deleted, [(user_id, 8120)])
        self.assertEqual(database.db_get_offer_claim(claim["id"], user_id)["view_message_id"], 7001)

    def test_submitted_offer_card_is_deleted_after_payment_notice(self):
        from handlers.offers import _delete_offer_claim_card, _notify_user_payment_received

        user_id = 1294
        database.db_upsert_user(FakeUser(user_id))
        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        database.db_set_offer_claim_view(claim["id"], user_id, user_id, 8124)
        payment_id, _ = database.db_create_offer_payment(
            offer_id, claim["id"], user_id, "usdt", "5"
        )
        bot = FakeBot()

        asyncio.run(
            _delete_offer_claim_card(
                SimpleNamespace(bot=bot), database.db_get_offer_payment(payment_id)
            )
        )

        self.assertEqual(bot.deleted, [(user_id, 8124)])
        saved_claim = database.db_get_offer_claim(claim["id"], user_id)
        self.assertIsNone(saved_claim["view_message_id"])
        self.assertIsNone(saved_claim["view_chat_id"])

        asyncio.run(
            _notify_user_payment_received(
                SimpleNamespace(bot=bot), database.db_get_offer_payment(payment_id)
            )
        )
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("تم استلام طلب اشتراكك", bot.sent[0][1]["text"])
        self.assertIn("يرجى الانتظار قليلاً", bot.sent[0][1]["text"])

    def test_changing_offer_payment_method_clears_txid_waiting_state(self):
        from handlers.offers import offer_user_callback

        user_id = 1295
        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        payment_id, _ = database.db_create_offer_payment(
            offer_id, claim["id"], user_id, "usdt", "5"
        )
        context = SimpleNamespace(
            user_data={"offer_waiting_payment_id": payment_id}, bot=FakeBot()
        )
        query = FakeQuery(f"offer:methods:{claim['id']}")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(user_id))

        handled = asyncio.run(offer_user_callback(update, context, query.data))

        self.assertTrue(handled)
        self.assertNotIn("offer_waiting_payment_id", context.user_data)

    def test_reopening_offer_after_payment_shows_only_received_confirmation(self):
        from handlers.offers import OFFER_PAYMENT_RECEIVED_TEXT, start_offer_from_deeplink

        user_id = 1296
        offer_id, _ = self._new_offer(capacity=1)
        raw_token = "reopen-after-payment"
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE offers SET token_hash=? WHERE id=?", (token_hash, offer_id)
            )
            database.get_db().commit()
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        payment_id, _ = database.db_create_offer_payment(
            offer_id, claim["id"], user_id, "usdt", "5"
        )
        self.assertTrue(database.db_submit_offer_payment_txid(payment_id, user_id, "reopen-txid")[0])
        bot = FakeBot()
        context = SimpleNamespace(user_data={"offer_waiting_payment_id": payment_id}, bot=bot)
        message = FakeMessage("/start")
        message.chat = SimpleNamespace(type="private", id=user_id)
        update = SimpleNamespace(effective_user=FakeUser(user_id), effective_message=message)

        handled = asyncio.run(start_offer_from_deeplink(update, context, f"offer_{raw_token}"))

        self.assertTrue(handled)
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(bot.sent[0][1]["text"], OFFER_PAYMENT_RECEIVED_TEXT)
        self.assertNotIn("offer_waiting_payment_id", context.user_data)

    def test_user_deadline_uses_clear_date_and_ampm_format(self):
        from handlers.offers import _fmt_user_deadline

        self.assertEqual(
            _fmt_user_deadline("2026-12-08T15:00:00+00:00"),
            "2026/12/08 بتمام الساعة 06:00 PM",
        )

    def test_offer_expiry_sweep_skips_submitted_review_requests(self):
        offer_id, token_hash = self._new_offer(capacity=2, duration=60)
        _, submitted_claim, _ = database.db_claim_offer(token_hash, 1221)
        _, unsubmitted_claim, _ = database.db_claim_offer(token_hash, 1222)
        submitted_payment, _ = database.db_create_offer_payment(
            offer_id, submitted_claim["id"], 1221, "usdt", "5"
        )
        database.db_submit_offer_payment_txid(submitted_payment, 1221, "review-before-expiry")
        waiting_payment, _ = database.db_create_offer_payment(
            offer_id, unsubmitted_claim["id"], 1222, "usdt", "5"
        )
        expired_at = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)
        ).isoformat()
        with database.db_lock:
            conn = database.get_db()
            conn.execute(
                "UPDATE offer_claims SET expires_at=? WHERE id=?",
                (expired_at, unsubmitted_claim["id"]),
            )
            conn.execute(
                "UPDATE offer_payments SET expires_at=? WHERE id=?", (expired_at, waiting_payment)
            )
            conn.commit()
        expired = database.db_expire_due_offer_claims()
        self.assertEqual([row["id"] for row in expired], [unsubmitted_claim["id"]])
        self.assertEqual(database.db_get_offer_payment(submitted_payment)["status"], "pending")
        self.assertEqual(database.db_get_offer_payment(waiting_payment)["status"], "expired")

    def test_expired_offer_card_is_deleted_and_replaced_with_notice(self):
        from handlers.offers import expire_due_offer_claims_job

        offer_id, token_hash = self._new_offer(capacity=1, duration=30)
        _, claim, _ = database.db_claim_offer(token_hash, 1225)
        database.db_set_offer_claim_view(claim["id"], 1225, 1225, 8123)
        expired_at = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=2)
        ).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE offer_claims SET expires_at=? WHERE id=?", (expired_at, claim["id"])
            )
            database.get_db().commit()
        bot = FakeBot()
        asyncio.run(expire_due_offer_claims_job(SimpleNamespace(bot=bot)))
        self.assertEqual(bot.deleted, [(1225, 8123)])
        self.assertIn("انتهت صلاحية هذا العرض", bot.sent[0][1]["text"])
        saved = database.db_get_offer_claim(claim["id"], 1225)
        self.assertEqual(saved["view_message_id"], 7001)

    def test_offer_expiration_job_defers_on_transient_sqlite_lock(self):
        from handlers.offers import expire_due_offer_claims_job

        bot = FakeBot()
        context = SimpleNamespace(bot=bot)
        with patch.object(
            database,
            "db_expire_due_offer_claims",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            asyncio.run(expire_due_offer_claims_job(context))
        self.assertEqual(bot.sent, [])

    def test_missing_expired_offer_card_is_ignored_and_notice_is_sent_once(self):
        from telegram.error import BadRequest
        from handlers.offers import expire_due_offer_claims_job

        _, token_hash = self._new_offer(capacity=1, duration=30)
        _, claim, _ = database.db_claim_offer(token_hash, 1226)
        database.db_set_offer_claim_view(claim["id"], 1226, 1226, 8999)
        expired_at = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=2)
        ).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE offer_claims SET expires_at=? WHERE id=?", (expired_at, claim["id"])
            )
            database.get_db().commit()

        class MissingCardBot(FakeBot):
            async def delete_message(self, chat_id, message_id):
                self.deleted.append((chat_id, message_id))
                raise BadRequest("Message to delete not found")

        bot = MissingCardBot()
        context = SimpleNamespace(bot=bot)
        asyncio.run(expire_due_offer_claims_job(context))
        asyncio.run(expire_due_offer_claims_job(context))

        self.assertEqual(bot.deleted, [(1226, 8999)])
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("انتهت صلاحية هذا العرض", bot.sent[0][1]["text"])
        self.assertEqual(
            database.db_get_offer_claim(claim["id"], 1226)["expiration_notice_sent"], 1
        )

    def test_blocked_user_expiration_notice_is_not_retried(self):
        from handlers.offers import expire_due_offer_claims_job

        user_id = 1227
        database.db_upsert_user(FakeUser(user_id))
        _, token_hash = self._new_offer(capacity=1, duration=30)
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        database.db_set_offer_claim_view(claim["id"], user_id, user_id, 9000)
        expired_at = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=2)
        ).isoformat()
        with database.db_lock:
            database.get_db().execute(
                "UPDATE offer_claims SET expires_at=? WHERE id=?", (expired_at, claim["id"])
            )
            database.get_db().commit()

        bot = FakeBot(forbidden_ids={user_id})
        context = SimpleNamespace(bot=bot)
        asyncio.run(expire_due_offer_claims_job(context))
        asyncio.run(expire_due_offer_claims_job(context))

        self.assertEqual(len(bot.sent), 1)
        with database.db_lock:
            status = (
                database.get_db()
                .execute(
                    "SELECT expiration_notice_sent FROM offer_claims WHERE id=?", (claim["id"],)
                )
                .fetchone()[0]
            )
            blocked = (
                database.get_db()
                .execute("SELECT is_blocked FROM users WHERE user_id=?", (user_id,))
                .fetchone()[0]
            )
        self.assertEqual(status, 1)
        self.assertEqual(blocked, 1)

    def test_offer_txid_is_unique_and_decision_is_one_time(self):
        offer_id, token_hash = self._new_offer(capacity=2)
        _, claim, result = database.db_claim_offer(token_hash, 1301)
        self.assertEqual(result, "claimed")
        user = FakeUser(1301, "Offer_User", "offer_user")
        database.db_upsert_user(user)
        payment_id, status = database.db_create_offer_payment(
            offer_id, claim["id"], user.id, "usdt", "5"
        )
        self.assertEqual(status, "ok")
        submitted, code = database.db_submit_offer_payment_txid(
            payment_id, user.id, "offer-txid-unique"
        )
        self.assertTrue(submitted)
        self.assertEqual(code, "submitted")

        other_offer_id, other_token = self._new_offer(capacity=1)
        _, other_claim, _ = database.db_claim_offer(other_token, 1302)
        second_user = FakeUser(1302, "Other_User", "other_user")
        database.db_upsert_user(second_user)
        other_payment, other_status = database.db_create_offer_payment(
            other_offer_id, other_claim["id"], second_user.id, "usdt", "5"
        )
        self.assertEqual(other_status, "ok")
        duplicate, duplicate_code = database.db_submit_offer_payment_txid(
            other_payment, second_user.id, "offer-txid-unique"
        )
        self.assertFalse(duplicate)
        self.assertEqual(duplicate_code, "duplicate")

        self.assertTrue(database.db_decide_offer_payment(payment_id, True))
        self.assertFalse(database.db_decide_offer_payment(payment_id, True))
        with database.db_lock:
            vip = (
                database.get_db()
                .execute("SELECT sub_status,sub_type FROM users WHERE user_id=?", (user.id,))
                .fetchone()
            )
        self.assertEqual(tuple(vip), ("active", "VIP"))

    def test_offer_visa_return_enters_manual_review_without_standard_payment_record(self):
        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, result = database.db_claim_offer(token_hash, 1401)
        self.assertEqual(result, "claimed")
        user = FakeUser(1401, "Visa_User", "visa_user")
        database.db_upsert_user(user)
        payment_id, status = database.db_create_offer_payment(
            offer_id, claim["id"], user.id, "visa", "12.50"
        )
        self.assertEqual(status, "ok")
        payment = database.db_get_offer_payment(payment_id)
        self.assertEqual(payment["status"], "awaiting_admin_link")
        attached, attach_status = database.db_attach_offer_visa_url(
            payment_id, "https://payments.example.test/offer/1401"
        )
        self.assertTrue(attached)
        self.assertEqual(attach_status, "ok")
        submitted, submit_status = database.db_submit_offer_visa_paid(payment_id, user.id)
        self.assertTrue(submitted)
        self.assertEqual(submit_status, "submitted")
        self.assertEqual(database.db_get_offer_payment(payment_id)["status"], "pending")
        with database.db_lock:
            conn = database.get_db()
            offer_rows = conn.execute(
                "SELECT COUNT(*) FROM offer_payments WHERE id=?", (payment_id,)
            ).fetchone()[0]
            standard_rows = conn.execute(
                "SELECT COUNT(*) FROM payments WHERE user_id=?", (user.id,)
            ).fetchone()[0]
        self.assertEqual(offer_rows, 1)
        self.assertEqual(standard_rows, 0)

    def test_offer_receipts_are_saved_only_in_offer_payments_with_gateway_rules(self):
        offer_id, token_hash = self._new_offer(capacity=4)
        _, sham_claim, _ = database.db_claim_offer(token_hash, 1501)
        _, usdt_claim, _ = database.db_claim_offer(token_hash, 1502)
        _, visa_claim, _ = database.db_claim_offer(token_hash, 1503)
        _, sham_pdf_claim, _ = database.db_claim_offer(token_hash, 1504)
        sham_id, _ = database.db_create_offer_payment(
            offer_id, sham_claim["id"], 1501, "sham_usd", "10"
        )
        usdt_id, _ = database.db_create_offer_payment(offer_id, usdt_claim["id"], 1502, "usdt", "5")
        visa_id, _ = database.db_create_offer_payment(
            offer_id, visa_claim["id"], 1503, "visa", "12"
        )
        sham_pdf_id, _ = database.db_create_offer_payment(
            offer_id, sham_pdf_claim["id"], 1504, "sham_syp", "1000"
        )
        self.assertEqual(
            database.db_submit_offer_payment_receipt(sham_id, 1501, "telegram-photo", "photo")[0],
            True,
        )
        self.assertEqual(
            database.db_submit_offer_payment_receipt(
                sham_pdf_id, 1504, "telegram-sham-pdf", "pdf", "receipt.pdf"
            )[0],
            True,
        )
        self.assertEqual(
            database.db_submit_offer_payment_receipt(usdt_id, 1502, "telegram-pdf", "pdf")[1],
            "invalid",
        )
        self.assertEqual(
            database.db_submit_offer_payment_receipt(usdt_id, 1502, "telegram-usdt-photo", "photo")[
                0
            ],
            True,
        )
        self.assertEqual(
            database.db_submit_offer_payment_receipt(visa_id, 1503, "visa-photo", "photo")[1],
            "not_waiting",
        )
        self.assertEqual(database.db_get_offer_payment(sham_id)["proof_file_id"], "telegram-photo")
        self.assertEqual(database.db_get_offer_payment(sham_pdf_id)["proof_type"], "pdf")
        self.assertEqual(database.db_get_offer_payment(usdt_id)["proof_type"], "photo")
        with database.db_lock:
            standard_rows = database.get_db().execute("SELECT COUNT(*) FROM payments").fetchone()[0]
        self.assertEqual(standard_rows, 0)

    def test_offer_payment_settings_save_refreshes_previous_navigation_snapshot(self):
        from handlers.offers import _replace_admin_current_card
        from telegram import InlineKeyboardMarkup, InlineKeyboardButton

        current = "⚙️ بوابات دفع العروض المستقلة\nشام كاش — دولار: جاهزة"
        context = SimpleNamespace(
            user_data={
                "offer_admin_prompt": {"chat_id": 777, "message_id": 501},
                "admin_navigation_stack": [
                    {
                        "text": "⚙️ بوابات دفع العروض المستقلة\nشام كاش — دولار: غير مكتملة",
                        "entities": None,
                        "reply_markup": None,
                    }
                ],
            },
            bot=FakeBot(),
        )
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton("رجوع", callback_data="offer_admin:home")]]
        )
        asyncio.run(
            _replace_admin_current_card(
                context, 777, current, keyboard, "HTML", refresh_settings_snapshot=True
            )
        )

        snapshot = context.user_data["admin_navigation_stack"][-1]
        self.assertEqual(snapshot["text"], current)
        self.assertIs(snapshot["reply_markup"], keyboard)

    def test_offer_admin_back_buttons_follow_explicit_hierarchy(self):
        from handlers.offers import (
            _offer_admin_home,
            _settings_menu,
            _offer_list,
            _offer_detail,
            _payment_log,
        )

        def back_callback(markup):
            return markup.inline_keyboard[-1][0].callback_data

        _, home_keyboard = _offer_admin_home()
        _, settings_keyboard = _settings_menu()
        _, list_keyboard = _offer_list(0)
        offer_id, _ = self._new_offer(capacity=2)
        _, detail_keyboard = _offer_detail(offer_id)
        _, log_keyboard = _payment_log(offer_id, 0)
        self.assertEqual(back_callback(home_keyboard), "offer_admin:admin_home")
        self.assertEqual(back_callback(settings_keyboard), "offer_admin:home")
        self.assertEqual(back_callback(list_keyboard), "offer_admin:home")
        self.assertEqual(back_callback(detail_keyboard), "offer_admin:list:0")
        self.assertEqual(back_callback(log_keyboard), f"offer_admin:detail:{offer_id}")

    def test_offer_navigation_bypasses_stale_generic_admin_back_stack(self):
        from handlers.admin import handle_admin_callback

        context = SimpleNamespace(
            user_data={
                "admin_navigation_stack": [{"text": "stale page", "reply_markup": None}],
            },
            bot=FakeBot(),
        )
        query = FakeQuery("offer_admin:home")
        query.message.chat_id = 777
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(777))
        asyncio.run(handle_admin_callback(update, context))
        self.assertIn("إدارة العروض", query.edits[-1][0])
        self.assertNotIn("admin_navigation_stack", context.user_data)

        context.user_data["admin_navigation_stack"] = [{"text": "stale page", "reply_markup": None}]
        root_query = FakeQuery("offer_admin:admin_home")
        root_update = SimpleNamespace(callback_query=root_query, effective_user=FakeUser(777))
        asyncio.run(handle_admin_callback(root_update, context))
        self.assertNotIn("stale page", root_query.edits[-1][0])
        self.assertNotIn("admin_navigation_stack", context.user_data)

        context.user_data["admin_navigation_stack"] = [{"text": "stale page", "reply_markup": None}]
        legacy_query = FakeQuery("adm_back")
        legacy_query.message.text = "🎁 إدارة العروض\n"
        legacy_update = SimpleNamespace(callback_query=legacy_query, effective_user=FakeUser(777))
        asyncio.run(handle_admin_callback(legacy_update, context))
        self.assertNotIn("stale page", legacy_query.edits[-1][0])
        self.assertNotIn("admin_navigation_stack", context.user_data)

    def test_bot_ban_then_admin_back_rebuilds_home_instead_of_snapshot(self):
        target_id = 1777
        database.db_upsert_user(FakeUser(target_id, "Target"))
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(
            effective_user=FakeUser(777),
            callback_query=FakeQuery(f"admin_botban:ban:{target_id}"),
        )

        asyncio.run(main.handle_callback(update, context))
        self.assertTrue(database.is_user_banned(target_id))
        self.assertIn("محظور من البوت", update.callback_query.edits[-1][0])

        back = FakeQuery("adm_main")
        back.message.text = update.callback_query.edits[-1][0]
        back_update = SimpleNamespace(callback_query=back, effective_user=FakeUser(777))
        asyncio.run(main.handle_callback(back_update, context))

        self.assertIn("لوحة الإدارة", back.edits[-1][0])
        self.assertNotIn("محظور من البوت", back.edits[-1][0])
        self.assertNotIn("admin_navigation_stack", context.user_data)

    def test_01_fresh_schema_matches_advanced_schema(self):
        conn = database.get_db()
        expected = {
            "payments": {"phone", "updated_at", "pay_code", "reject_reason"},
            "messages_log": {"msg_type"},
            "broadcast_log": {"targets_json", "last_index", "status", "blocked_count"},
            "users": {"is_blocked", "is_banned"},
            "support_tickets": {"user_id", "status", "created_at", "closed_at"},
            "support_ticket_messages": {"ticket_id", "sender_id", "sender_role", "message"},
        }
        for table, required in expected.items():
            actual = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            self.assertTrue(required <= actual, f"{table} missing {required - actual}")

    def test_02_legacy_schema_migrates_without_data_loss(self):
        database.close_db()
        legacy_path = Path(self.temp_dir.name) / "legacy.db"
        conn = sqlite3.connect(legacy_path)
        conn.executescript("""
            CREATE TABLE users(user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, last_name TEXT,
              phone TEXT, points INTEGER DEFAULT 0, referred_by INTEGER, join_date TEXT, last_seen TEXT,
              is_banned INTEGER DEFAULT 0, sub_status TEXT DEFAULT 'none', sub_type TEXT DEFAULT '');
            CREATE TABLE payments(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, sub_type TEXT,
              pay_method TEXT, pay_code TEXT, status TEXT DEFAULT 'pending', created_at TEXT);
            CREATE TABLE messages_log(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT,
              first_name TEXT, message TEXT, created_at TEXT);
            INSERT INTO users(user_id,first_name) VALUES (456,'Existing');
        """)
        conn.commit()
        conn.close()
        database.DB_PATH = legacy_path
        database.init_db()
        row = (
            database.get_db()
            .execute("SELECT first_name,is_blocked FROM users WHERE user_id=456")
            .fetchone()
        )
        self.assertEqual(row["first_name"], "Existing")
        self.assertEqual(row["is_blocked"], 0)
        self.assertTrue(
            {"updated_at", "reject_reason"}
            <= {r[1] for r in database.get_db().execute("PRAGMA table_info(payments)")}
        )

    def test_03_payment_txid_is_inserted_once_case_insensitively(self):
        database.db_upsert_user(FakeUser())
        first_id, duplicate = database.db_insert_payment_if_new(1001, "VIP", "usdt", "TxID-ABC")
        second_id, duplicate_again = database.db_insert_payment_if_new(
            2002, "VIP", "usdt", "txid-abc"
        )
        self.assertIsNotNone(first_id)
        self.assertFalse(duplicate)
        self.assertIsNone(second_id)
        self.assertTrue(duplicate_again)
        count = database.get_db().execute("SELECT COUNT(*) FROM payments").fetchone()[0]
        self.assertEqual(count, 1)

    def test_04_payment_decision_is_atomic_and_only_pending_once(self):
        database.db_upsert_user(FakeUser())
        payment_id, _ = database.db_insert_payment_if_new(1001, "VIP", "usdt", "unique-001")
        self.assertFalse(database.db_decide_payment(payment_id, 2002, approved=True))
        self.assertTrue(database.db_decide_payment(payment_id, 1001, approved=True))
        self.assertFalse(database.db_decide_payment(payment_id, 1001, approved=False))
        row = (
            database.get_db()
            .execute("SELECT status FROM payments WHERE id=?", (payment_id,))
            .fetchone()
        )
        user = (
            database.get_db().execute("SELECT sub_status FROM users WHERE user_id=1001").fetchone()
        )
        self.assertEqual(row["status"], "approved")
        self.assertEqual(user["sub_status"], "active")

    def test_05_non_admin_cannot_trigger_admin_callback(self):
        database.db_upsert_user(FakeUser())
        payment_id, _ = database.db_insert_payment_if_new(1001, "VIP", "usdt", "admin-check")
        query = FakeQuery(f"adm_pay_ok:{payment_id}:1001:0")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(9000))
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        asyncio.run(main.handle_callback(update, context))
        status = (
            database.get_db()
            .execute("SELECT status FROM payments WHERE id=?", (payment_id,))
            .fetchone()[0]
        )
        self.assertEqual(status, "pending")
        self.assertEqual(len(query.answers), 1)

    def test_06_payment_input_escapes_markdown_and_duplicate_sends_no_admin_alert(self):
        user = FakeUser(1001, "Name_[x]")
        bot = FakeBot()
        context = SimpleNamespace(
            user_data={"waiting_code": True, "pay_method": "usdt", "sub_type": "VIP"}, bot=bot
        )
        first_message = FakeMessage("https://example.test/tx?id=1&tag=*x*")
        update = SimpleNamespace(effective_user=user, message=first_message)
        asyncio.run(main.handle_text(update, context))
        self.assertEqual(len(bot.sent), 1)
        self.assertIn(r"\*x\*", bot.sent[0][1]["text"])
        self.assertEqual(len(first_message.replies), 1)
        duplicate_message = FakeMessage("https://example.test/tx?id=1&tag=*x*")
        update.message = duplicate_message
        asyncio.run(main.handle_text(update, context))
        self.assertEqual(len(bot.sent), 1)
        self.assertFalse(context.user_data["waiting_code"])
        self.assertEqual(
            database.get_db().execute("SELECT COUNT(*) FROM payments").fetchone()[0], 1
        )

    def test_07_overlong_txid_is_not_persisted_or_forwarded(self):
        bot = FakeBot()
        context = SimpleNamespace(user_data={"waiting_code": True}, bot=bot)
        message = FakeMessage("x" * (database.MAX_TXID_LENGTH + 1))
        update = SimpleNamespace(effective_user=FakeUser(), message=message)
        asyncio.run(main.handle_text(update, context))
        self.assertEqual(bot.sent, [])
        self.assertEqual(
            database.get_db().execute("SELECT COUNT(*) FROM payments").fetchone()[0], 0
        )
        self.assertTrue(context.user_data["waiting_code"])

    def test_08_broadcast_progress_resumes_and_marks_blocked_user(self):
        database.db_upsert_user(FakeUser(1001))
        database.db_upsert_user(FakeUser(1002))
        targets = [1001, 1002]
        broadcast_id = database.db_create_broadcast(777, "hello *users*", targets)
        bot = FakeBot(forbidden_ids={1002})
        status_message = FakeStatusMessage()
        asyncio.run(
            main.run_broadcast(bot, broadcast_id, "hello *users*", targets, 0, 0, 0, status_message)
        )
        record = (
            database.get_db()
            .execute(
                "SELECT last_index,sent_count,fail_count,status FROM broadcast_log WHERE id=?",
                (broadcast_id,),
            )
            .fetchone()
        )
        blocked = (
            database.get_db()
            .execute("SELECT is_blocked FROM users WHERE user_id=1002")
            .fetchone()[0]
        )
        self.assertEqual(tuple(record), (2, 1, 1, "completed"))
        self.assertEqual(blocked, 1)
        self.assertIn(r"\*users\*", bot.sent[0][1]["text"])
        self.assertEqual(len(status_message.edits), 1)

    def test_09_welcome_copy_includes_formatted_first_name(self):
        welcome = main.TEXT["welcome"].format(first_name="Alice")

        self.assertTrue(welcome.startswith("✨ *أهـلاً و سـهـلاً Alice!* ✨"))
        self.assertNotIn("{first_name}", welcome)

    def test_10_public_channels_are_grouped_behind_one_main_menu_button(self):
        markup = main.build_channels_keyboard()
        rows = markup.inline_keyboard
        self.assertEqual(rows[0][0].text, "القنوات العامة المجانية")
        self.assertEqual(rows[0][0].callback_data, "public_channels")
        callbacks = [button.callback_data for row in rows for button in row]
        self.assertIn("private_channels", callbacks)
        self.assertIn("gift_code", callbacks)
        self.assertIn("subscription_status", callbacks)
        self.assertIn("support", callbacks)
        self.assertNotIn("private_sub", callbacks)

    def test_public_channels_subpage_lists_all_channels_and_back_button(self):
        from handlers.common import build_public_channels_keyboard
        from handlers.user import show_public_channels

        channels = [
            {"name": f"Channel {index}", "url": f"https://t.me/channel_{index}"}
            for index in range(1, 5)
        ]
        with patch("handlers.common.load_public_channels", return_value=channels):
            markup = build_public_channels_keyboard()

        buttons = [button for row in markup.inline_keyboard for button in row]
        channel_buttons = [button for button in buttons if button.url]
        self.assertEqual([button.url for button in channel_buttons], [item["url"] for item in channels])
        self.assertTrue(all(1 <= len(row) <= 3 for row in markup.inline_keyboard[:-1]))
        self.assertEqual(markup.inline_keyboard[-1][0].callback_data, "main_menu")

        query = FakeQuery("public_channels")
        update = SimpleNamespace(callback_query=query, effective_message=query.message)
        with patch("handlers.common.load_public_channels", return_value=channels):
            asyncio.run(show_public_channels(update, SimpleNamespace()))
        self.assertIn("القنوات العامة المجانية", query.edits[0][0])

    def test_11_start_command_renders_welcome_and_keyboard(self):
        user = FakeUser(1101, "Alice")
        message = FakeMessage()
        update = SimpleNamespace(effective_user=user, message=message)
        context = SimpleNamespace(
            user_data={"gift_waiting_code": True, "waiting_code": True}, args=[]
        )
        asyncio.run(main.cmd_start(update, context))
        self.assertEqual(message.replies[0][0], main.TEXT["welcome"].format(first_name="Alice"))
        self.assertIsNotNone(message.replies[0][1]["reply_markup"])
        self.assertEqual(message.replies[0][1]["parse_mode"], main.ParseMode.MARKDOWN)
        self.assertFalse(context.user_data["waiting_code"])
        self.assertNotIn("gift_waiting_code", context.user_data)
        asyncio.run(main.cmd_start(update, SimpleNamespace(user_data={}, args=[])))

    def test_waiting_input_cancel_handler_is_awaitable(self):
        update = SimpleNamespace(effective_user=FakeUser(1151), callback_query=None)
        context = SimpleNamespace(user_data={"gift_waiting_code": True, "waiting_code": True})

        asyncio.run(main.clear_waiting_inputs(update, context))

        self.assertFalse(context.user_data["waiting_code"])
        self.assertNotIn("gift_waiting_code", context.user_data)

    def test_12_help_command_points_to_support_memos(self):
        message = FakeMessage()
        update = SimpleNamespace(effective_user=FakeUser(1201), message=message)
        asyncio.run(main.cmd_help(update, SimpleNamespace(user_data={})))
        self.assertIn("تواصل معنا", message.replies[0][0])
        self.assertNotIn("@VNBNV", message.replies[0][0])

    def test_13_admin_approval_callback_notifies_user_and_replay_is_ignored(self):
        database.db_upsert_user(FakeUser(1301))
        payment_id, _ = database.db_insert_payment_if_new(1301, "VIP", "usdt", "approve-once")
        bot = FakeBot()
        context = SimpleNamespace(user_data={}, bot=bot)
        update = SimpleNamespace(
            effective_user=FakeUser(777),
            callback_query=FakeQuery(f"adm_pay_ok:{payment_id}:1301:notice"),
        )
        asyncio.run(main.handle_callback(update, context))
        self.assertEqual(len(bot.sent), 0)
        choice_buttons = [
            button
            for row in update.callback_query.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
        ]
        full_choice = next(
            button for button in choice_buttons if "adm_pay_accept_full:" in button.callback_data
        )
        update.callback_query = FakeQuery(full_choice.callback_data)
        asyncio.run(main.handle_callback(update, context))
        self.assertEqual(len(bot.sent), 3)
        self.assertEqual(
            bot.sent[2][1]["reply_markup"].keyboard[0][0].text,
            "📱 مشاركة رقم الهاتف",
        )
        self.assertIn("الموافقة الكاملة", update.callback_query.edits[0][0])
        replay = FakeQuery(f"adm_pay_ok:{payment_id}:1301:notice")
        update.callback_query = replay
        asyncio.run(main.handle_callback(update, context))
        self.assertEqual(len(bot.sent), 3)
        self.assertIn("هذا الطلب لم يعد معلقًا", replay.edits[0][0])

    def test_partial_acceptance_shows_status_without_activation_or_phone_keyboard(self):
        user = FakeUser(1302, "Partial_User")
        database.db_upsert_user(user)
        payment_id, _ = database.db_insert_payment_if_new(user.id, "VIP", "usdt", "partial-approve")
        bot = FakeBot()
        context = SimpleNamespace(user_data={}, bot=bot)
        update = SimpleNamespace(
            effective_user=FakeUser(777),
            callback_query=FakeQuery(f"adm_pay_ok:{payment_id}:{user.id}:notice"),
        )
        asyncio.run(main.handle_callback(update, context))
        buttons = [
            button
            for row in update.callback_query.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
        ]
        partial_choice = next(
            button for button in buttons if "adm_pay_accept_partial:" in button.callback_data
        )
        update.callback_query = FakeQuery(partial_choice.callback_data)
        asyncio.run(main.handle_callback(update, context))
        self.assertEqual(len(bot.sent), 0)
        self.assertEqual(context.user_data["admin_action"], "payment_partial_amounts")
        amount_update = SimpleNamespace(
            effective_user=FakeUser(777),
            message=FakeMessage("10-5-USD-دفعة أولى"),
        )
        asyncio.run(main.handle_text(amount_update, context))
        self.assertEqual(database.db_get_subscription_status(user.id)["status"], "pending")
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("قيد إكمال الدفع", bot.sent[0][1]["text"])
        self.assertIn("المبلغ المدفوع: <b>10 USD</b>", bot.sent[0][1]["text"])
        self.assertIn("المبلغ المتبقي: <b>5 USD</b>", bot.sent[0][1]["text"])
        self.assertFalse(hasattr(bot.sent[0][1]["reply_markup"], "inline_keyboard"))
        payment_status = database.db_get_subscription_status(user.id)["payment_status"]
        self.assertEqual(payment_status["paid_amount"], "10")
        self.assertEqual(payment_status["remaining_amount"], "5")

        user_update = SimpleNamespace(
            effective_user=user, callback_query=FakeQuery("subscription_status")
        )
        asyncio.run(main.handle_callback(user_update, SimpleNamespace(user_data={}, bot=bot)))
        self.assertIn("قيد المعالجة", user_update.callback_query.edits[0][0])
        self.assertIn("دفعت: <b>10 USD</b>", user_update.callback_query.edits[0][0])
        self.assertIn("المبلغ المتبقي: <b>5 USD</b>", user_update.callback_query.edits[0][0])
        status_callbacks = [
            button.callback_data
            for row in user_update.callback_query.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertNotIn("subscription_pending", status_callbacks)
        user_update.callback_query = FakeQuery("subscription_pending")
        asyncio.run(main.handle_callback(user_update, SimpleNamespace(user_data={}, bot=bot)))
        self.assertIn("قيد المعالجة", user_update.callback_query.edits[0][0])

    def test_partial_acceptance_invalid_input_and_cancel_keep_payment_pending(self):
        user = FakeUser(1303, "Partial_Invalid")
        database.db_upsert_user(user)
        payment_id, _ = database.db_insert_payment_if_new(user.id, "VIP", "usdt", "partial-invalid")
        bot = FakeBot()
        context = SimpleNamespace(
            user_data={
                "admin_action": "payment_partial_amounts",
                "payment_partial_acceptance": {
                    "payment_id": payment_id,
                    "user_id": user.id,
                    "page": 0,
                    "source": "notice",
                },
            },
            bot=bot,
        )
        invalid_update = SimpleNamespace(
            effective_user=FakeUser(777), message=FakeMessage("10;;USD")
        )
        asyncio.run(main.handle_text(invalid_update, context))
        self.assertEqual(database.db_get_payment_status(payment_id, user.id), "pending")
        self.assertEqual(context.user_data["admin_action"], "payment_partial_amounts")
        self.assertIn("الصيغة غير صحيحة", invalid_update.message.replies[0][0])

        cancel_update = SimpleNamespace(
            effective_user=FakeUser(777), callback_query=FakeQuery("adm_pending")
        )
        asyncio.run(main.handle_callback(cancel_update, context))
        self.assertNotIn("payment_partial_acceptance", context.user_data)
        self.assertNotIn("admin_action", context.user_data)
        self.assertEqual(database.db_get_payment_status(payment_id, user.id), "pending")

    def test_subscription_can_be_granted_silently_as_full_or_partial(self):
        full_user = FakeUser(1310, "Quiet_Full")
        partial_user = FakeUser(1311, "Quiet_Partial")
        database.db_upsert_user(full_user)
        database.db_upsert_user(partial_user)
        bot = FakeBot()
        context = SimpleNamespace(user_data={}, bot=bot)

        full_update = SimpleNamespace(
            effective_user=FakeUser(777),
            callback_query=FakeQuery(f"adm_sub:quiet_full:{full_user.id}"),
        )
        asyncio.run(main.handle_callback(full_update, context))
        self.assertEqual(database.db_get_subscription_status(full_user.id)["status"], "active")
        self.assertIn("دون إرسال إشعار", full_update.callback_query.edits[0][0])
        self.assertEqual(bot.sent, [])

        partial_update = SimpleNamespace(
            effective_user=FakeUser(777),
            callback_query=FakeQuery(f"adm_sub:quiet_partial:{partial_user.id}"),
        )
        asyncio.run(main.handle_callback(partial_update, context))
        self.assertEqual(context.user_data["admin_action"]["action"], "quiet_partial")
        amount_update = SimpleNamespace(
            effective_user=FakeUser(777), message=FakeMessage("25-25-USD")
        )
        asyncio.run(main.handle_text(amount_update, context))
        partial_status = database.db_get_subscription_detail(partial_user.id)
        self.assertEqual(partial_status["status"], "active")
        self.assertEqual(partial_status["payment_status"]["paid_amount"], "25")
        self.assertEqual(partial_status["payment_status"]["remaining_amount"], "25")
        self.assertEqual(partial_status["payment_status"]["currency"], "USD")
        self.assertEqual(bot.sent, [])

        user_update = SimpleNamespace(
            effective_user=partial_user,
            callback_query=FakeQuery("subscription_status"),
        )
        asyncio.run(
            main.handle_callback(user_update, SimpleNamespace(user_data={}, bot=bot))
        )
        status_text = user_update.callback_query.edits[0][0]
        self.assertIn("مشترك VIP — دفعة جزئية", status_text)
        self.assertIn("دفعت: <b>25 USD</b>", status_text)
        self.assertIn("المبلغ المتبقي: <b>25 USD</b>", status_text)
        self.assertIn("إكمال المبلغ المتبقي", status_text)

    def test_14_support_and_start_callbacks_remain_functional(self):
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=FakeUser(1401))
        support = FakeQuery("support")
        update.callback_query = support
        asyncio.run(main.handle_callback(update, context))
        self.assertIn("المحادثة مع الدعم", support.edits[0][0])
        support_buttons = [
            button for row in support.edits[0][1]["reply_markup"].inline_keyboard for button in row
        ]
        self.assertIn("main_menu", [button.callback_data for button in support_buttons])
        self.assertFalse(any(button.url for button in support_buttons))
        context.user_data.update(
            {
                "admin_action": "broadcast_normal",
                "waiting_code": True,
                "broadcast_flow": {"message": "pending"},
            }
        )
        start = FakeQuery("main_menu")
        update.callback_query = start
        asyncio.run(main.handle_callback(update, context))
        self.assertTrue(start.edits)
        self.assertIn("Test", start.edits[0][0])
        self.assertIsNotNone(start.edits[0][1].get("reply_markup"))
        main_keyboard = start.edits[0][1]["reply_markup"].inline_keyboard
        self.assertTrue(
            any(button.callback_data == "support" for row in main_keyboard for button in row)
        )
        self.assertNotIn("admin_action", context.user_data)
        self.assertNotIn("broadcast_flow", context.user_data)
        self.assertFalse(context.user_data["waiting_code"])

    def test_any_button_cancels_all_pending_message_input_modes(self):
        user = FakeUser(1410)
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username or "", user.first_name or ""
        )
        database.db_set_support_conversation_view(
            int(conversation["id"]), "user", user.id, user.id, 501, True
        )
        context = SimpleNamespace(
            user_data={
                "waiting_code": True,
                "gift_waiting_code": True,
                "gift_waiting_phone": True,
                "gift_offer_url": "https://offers.example.test/1",
                "temporary_payment_token": "token",
                "pay_method": "usdt",
                "sub_type": "VIP",
                "offer_waiting_payment_id": 14,
                "offer_admin_flow": {"kind": "offer_default"},
            },
            bot=FakeBot(),
        )
        update = SimpleNamespace(effective_user=user, callback_query=FakeQuery("noop"))

        asyncio.run(main.handle_callback(update, context))

        self.assertFalse(context.user_data["waiting_code"])
        for key in (
            "gift_waiting_code",
            "gift_waiting_phone",
            "gift_offer_url",
            "temporary_payment_token",
            "pay_method",
            "sub_type",
            "offer_waiting_payment_id",
            "offer_admin_flow",
        ):
            self.assertNotIn(key, context.user_data)
        self.assertIsNone(database.db_get_pending_support_input("user", user.id))

    def test_15_regular_link_message_is_escaped_before_admin_forwarding(self):
        bot = FakeBot()
        message = FakeMessage("[click](https://example.test/a_b) and *bold*")
        update = SimpleNamespace(effective_user=FakeUser(1501), message=message)
        context = SimpleNamespace(user_data={}, bot=bot)
        asyncio.run(main.handle_text(update, context))
        self.assertEqual(len(bot.sent), 1)
        forwarded = bot.sent[0][1]["text"]
        self.assertIn(r"\[click\]", forwarded)
        self.assertIn(r"\*bold\*", forwarded)

    def test_16_payment_rejection_reason_is_saved_and_decision_is_one_time(self):
        database.db_upsert_user(FakeUser(1601, "Reject_Test"))
        payment_id, duplicate = database.db_insert_payment_if_new(
            1601, "VIP", "usdt", "reject-reason-1601"
        )
        self.assertFalse(duplicate)
        self.assertTrue(
            database.db_decide_payment(
                payment_id,
                1601,
                approved=False,
                reject_reason="إثبات الدفع غير واضح",
            )
        )
        self.assertFalse(
            database.db_decide_payment(
                payment_id,
                1601,
                approved=False,
                reject_reason="محاولة ثانية",
            )
        )
        payment = (
            database.get_db()
            .execute("SELECT status,reject_reason FROM payments WHERE id=?", (payment_id,))
            .fetchone()
        )
        self.assertEqual(payment["status"], "rejected")
        self.assertEqual(payment["reject_reason"], "إثبات الدفع غير واضح")
        self.assertEqual(database.db_get_stats()["rejected_total"], 1)

    def test_17_payment_filters_search_names_codes_and_statuses(self):
        database.db_upsert_user(FakeUser(1701, "Filter_Name", "filter_user"))
        database.db_upsert_user(FakeUser(1702, "Other_Name", "other_user"))
        first_id, _ = database.db_insert_payment_if_new(1701, "VIP", "usdt", "searchable-code-1701")
        second_id, _ = database.db_insert_payment_if_new(
            1702, "VIP", "visa", "searchable-code-1702"
        )
        self.assertTrue(database.db_decide_payment(first_id, 1701, approved=True))
        self.assertEqual(database.db_count_payments("pending"), 1)
        self.assertEqual(database.db_count_payments("approved"), 1)
        self.assertEqual(database.db_count_payments("all"), 2)
        matches = database.db_get_payments(status="all", query="searchable-code-1702", limit=10)
        self.assertEqual([row["id"] for row in matches], [second_id])
        named_matches = database.db_get_payments(status="pending", query="other_user", limit=10)
        self.assertEqual([row["user_id"] for row in named_matches], [1702])

    def test_18_broadcast_blocked_count_is_persisted_with_progress(self):
        broadcast_id = database.db_create_broadcast(777, "report", [1801, 1802])
        database.db_broadcast_progress(
            broadcast_id,
            last_index=2,
            sent_count=1,
            fail_count=1,
            blocked_count=1,
        )
        row = (
            database.get_db()
            .execute(
                "SELECT last_index,sent_count,fail_count,blocked_count FROM broadcast_log WHERE id=?",
                (broadcast_id,),
            )
            .fetchone()
        )
        self.assertEqual(tuple(row), (2, 1, 1, 1))

    def test_19_one_permanent_conversation_and_legacy_migration_is_idempotent(self):
        user = FakeUser(1901, "Memo_User")
        ticket_id, _ = database.db_create_support_ticket_with_message(
            1901, "memo_user", "Memo User", "رسالة قديمة محفوظة"
        )
        database.db_add_support_ticket_message(ticket_id, 777, "admin", "رد قديم")
        database.init_db()
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username, user.first_name
        )
        database.init_db()
        same = database.db_get_user_support_conversation(user.id)
        self.assertEqual(same["id"], conversation["id"])
        messages = database.db_get_support_conversation_messages(conversation["id"])
        self.assertEqual([row["message"] for row in messages], ["رسالة قديمة محفوظة", "رد قديم"])
        self.assertEqual(database.db_count_support_conversations(), 1)

    def test_20_user_support_input_is_saved_deleted_and_existing_message_updated(self):
        user = FakeUser(2001, "Ticket_User")
        database.db_upsert_user(user)
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username, user.first_name
        )
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=user)
        query = FakeQuery("support")
        update.callback_query = query
        asyncio.run(main.handle_callback(update, context))
        self.assertIn("المحادثة مع الدعم", query.edits[0][0])
        send_query = FakeQuery(f"conversation:send:{conversation['id']}")
        update.callback_query = send_query
        asyncio.run(main.handle_callback(update, context))
        pending = database.db_get_pending_support_input("user", user.id)
        self.assertIsNotNone(pending)
        message = FakeMessage("أواجه مشكلة في الاشتراك")
        update.message = message
        update.effective_message = message
        asyncio.run(main.handle_text(update, context))
        saved = database.db_get_support_conversation_messages(conversation["id"])
        self.assertEqual(saved[-1]["message"], "أواجه مشكلة في الاشتراك")
        self.assertTrue(message.deleted)
        self.assertEqual(message.replies, [])
        self.assertTrue(context.bot.edited)
        self.assertEqual(context.bot.edited[0][1], send_query.message.message_id)
        self.assertIsNotNone(database.db_get_pending_support_input("user", user.id))

    def test_21_admin_can_reply_in_persistent_conversation_and_user_view_is_refreshed(self):
        user = FakeUser(2101, "Admin_Ticket_User")
        database.db_upsert_user(user)
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username, user.first_name
        )
        database.db_add_support_conversation_message(conversation["id"], user.id, "user", "طلب دعم")
        database.db_set_support_conversation_view(
            conversation["id"], "user", user.id, user.id, 3001, False
        )
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=FakeUser(777))
        panel_query = FakeQuery("adm_conversations:0")
        update.callback_query = panel_query
        asyncio.run(main.handle_callback(update, context))
        self.assertIn(str(user.id), panel_query.edits[0][0])
        view_query = FakeQuery(f"adm_conversation:view:{conversation['id']}:0")
        update.callback_query = view_query
        asyncio.run(main.handle_callback(update, context))
        reply_query = FakeQuery(f"adm_conversation:send:{conversation['id']}")
        update.callback_query = reply_query
        asyncio.run(main.handle_callback(update, context))
        self.assertIsNotNone(database.db_get_pending_support_input("admin", 777))
        message = FakeMessage("سأراجع طلبك الآن")
        update.message = message
        update.effective_message = message
        asyncio.run(main.handle_text(update, context))
        messages = database.db_get_support_conversation_messages(conversation["id"])
        self.assertEqual(messages[-1]["message"], "سأراجع طلبك الآن")
        self.assertEqual(messages[-1]["sender_role"], "admin")
        self.assertTrue(message.deleted)
        self.assertEqual(len(context.bot.sent), 1)
        self.assertTrue(context.bot.edited)
        self.assertEqual(database.db_get_pending_support_input("admin", 777), None)

    def test_22_support_message_remains_saved_when_telegram_delete_fails(self):
        from telegram.error import Forbidden

        user = FakeUser(2201, "Delete_Failure_User")
        database.db_upsert_user(user)
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username, user.first_name
        )
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=user)
        send_query = FakeQuery(f"conversation:send:{conversation['id']}")
        update.callback_query = send_query
        asyncio.run(main.handle_callback(update, context))

        message = FakeMessage("احفظ الرسالة قبل محاولة حذفها")

        async def deny_delete():
            raise Forbidden("message cannot be deleted")

        message.delete = deny_delete
        update.message = message
        update.effective_message = message
        asyncio.run(main.handle_text(update, context))

        saved = database.db_get_support_conversation_messages(conversation["id"])
        self.assertEqual(saved[-1]["message"], "احفظ الرسالة قبل محاولة حذفها")
        self.assertFalse(message.deleted)

    def test_23_support_photo_without_caption_is_saved_and_copied_to_admin(self):
        user = FakeUser(2202, "Media_Support_User")
        database.db_upsert_user(user)
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username, user.first_name
        )
        bot = FakeBot()
        context = SimpleNamespace(user_data={}, bot=bot)
        update = SimpleNamespace(effective_user=user)
        query = FakeQuery(f"conversation:send:{conversation['id']}")
        update.callback_query = query
        asyncio.run(main.handle_callback(update, context))

        message = FakeMessage()
        message.photo = [SimpleNamespace(file_id="fake-photo")]
        update.message = message
        update.effective_message = message
        update.effective_chat = SimpleNamespace(id=user.id)
        asyncio.run(main.handle_text(update, context))

        saved = database.db_get_support_conversation_messages(conversation["id"])
        self.assertEqual(saved[-1]["message"], "[مرفق: صورة]")
        logged = (
            database.get_db()
            .execute("SELECT message,msg_type FROM messages_log WHERE user_id=?", (user.id,))
            .fetchone()
        )
        self.assertEqual(logged["message"], "[مرفق: صورة]")
        self.assertEqual(logged["msg_type"], "support:photo")
        self.assertEqual(bot.copied, [(777, user.id, message.message_id)])
        self.assertTrue(message.deleted)

    def test_24_general_photo_without_caption_is_logged_and_copied_to_admin(self):
        user = FakeUser(2302, "Media_General_User")
        bot = FakeBot()
        context = SimpleNamespace(user_data={}, bot=bot)
        message = FakeMessage()
        message.photo = [SimpleNamespace(file_id="fake-photo")]
        update = SimpleNamespace(
            effective_user=user,
            message=message,
            effective_message=message,
            effective_chat=SimpleNamespace(id=user.id),
        )

        asyncio.run(main.handle_text(update, context))

        logged = (
            database.get_db()
            .execute("SELECT message,msg_type FROM messages_log WHERE user_id=?", (user.id,))
            .fetchone()
        )
        self.assertEqual(logged["message"], "[مرفق: صورة]")
        self.assertEqual(logged["msg_type"], "photo")
        self.assertEqual(bot.copied, [(777, user.id, message.message_id)])
        self.assertTrue(message.deleted)


class SettingsValidationTests(unittest.TestCase):
    def test_repository_config_is_valid_json_and_keeps_runtime_placeholders_non_numeric(self):
        import json
        from config import CONFIG_FILE

        with CONFIG_FILE.open("r", encoding="utf-8") as config_file:
            config = json.load(config_file)
        self.assertIsInstance(config, dict)
        self.assertTrue(
            {"BUTTONS", "SUBSCRIPTIONS", "TELEGRAM_CONTACT", "WALLETS"}.issubset(config)
        )
        self.assertNotIn("ADMIN_IDS", config)
        self.assertNotIn("TOKEN", config)
        with self.assertRaises(ValueError):
            from config import validate_config

            validate_config(config)

    def test_admin_ids_are_loaded_from_environment(self):
        with patch.dict(os.environ, {"BOT_ADMIN_IDS": "12345,67890"}):
            loaded = config.load_config()

        self.assertEqual(loaded["ADMIN_IDS"], ["12345", "67890"])

    def test_valid_runtime_settings_pass_validation(self):
        from config import validate_config

        validate_config({"TOKEN": "123456:valid-token", "ADMIN_IDS": [12345], "OWNER_ID": 12345})

    def test_token_placeholder_is_rejected(self):
        from config import validate_config

        with self.assertRaisesRegex(ValueError, "placeholder"):
            validate_config({"TOKEN": "سأعدل_التوكن", "ADMIN_IDS": [12345]})

    def test_invalid_admin_identifiers_are_rejected(self):
        from config import validate_config

        with self.assertRaisesRegex(ValueError, "non-numeric"):
            validate_config({"TOKEN": "123456:valid-token", "ADMIN_IDS": ["admin"]})

    def test_startup_validates_before_database_initialization(self):
        from unittest.mock import patch

        with (
            patch.object(main, "validate_config", side_effect=ValueError("invalid")),
            patch.object(main, "init_db") as init_db,
        ):
            with self.assertRaisesRegex(ValueError, "invalid"):
                main.main()
        init_db.assert_not_called()

    def test_global_error_handler_alerts_admin_without_exposing_exception_message(self):
        error = RuntimeError("secret-token-must-not-leak")
        bot = FakeBot()
        context = SimpleNamespace(error=error, bot=bot)

        asyncio.run(main.global_error_handler(SimpleNamespace(), context))

        self.assertEqual(len(bot.sent), 1)
        alert = bot.sent[0][1]["text"]
        self.assertIn("RuntimeError", alert)
        self.assertNotIn("secret-token-must-not-leak", alert)

    def test_global_error_handler_shows_redacted_typeerror_and_fallback_frames(self):
        def trigger_type_error():
            raise TypeError(
                "unsupported operand type(s) for +: 'int' and 'str' "
                "https://example.test/private?key=abc user@example.test 123456789"
            )

        try:
            trigger_type_error()
        except TypeError as error:
            bot = FakeBot()
            context = SimpleNamespace(error=error, bot=bot)

        old_admin_ids = main.ADMIN_IDS[:]
        main.ADMIN_IDS[:] = [777]
        try:
            asyncio.run(main.global_error_handler(SimpleNamespace(), context))
        finally:
            main.ADMIN_IDS[:] = old_admin_ids

        alert = bot.sent[0][1]["text"]
        self.assertIn("unsupported operand type(s)", alert)
        self.assertIn("test_bot.py:", alert)
        self.assertIn("[URL_REDACTED]", alert)
        self.assertIn("[EMAIL_REDACTED]", alert)
        self.assertIn("[NUMBER_REDACTED]", alert)
        self.assertNotIn("example.test", alert)
        self.assertNotIn("user@example.test", alert)
        self.assertNotIn("123456789", alert)

    def test_global_error_handler_reports_safe_sqlite_diagnostic(self):
        try:
            sqlite3.connect(":memory:").execute("SELECT * FROM private_user_data")
        except sqlite3.OperationalError as error:
            bot = FakeBot()
            context = SimpleNamespace(error=error, bot=bot)

        asyncio.run(main.global_error_handler(SimpleNamespace(), context))

        alert = bot.sent[0][1]["text"]
        self.assertIn("schema_mismatch", alert)
        self.assertIn("SQLITE_ERROR", alert)
        self.assertNotIn("no such table", alert)
        self.assertNotIn("private_user_data", alert)

    def test_expired_callback_error_does_not_send_admin_alert(self):
        from telegram.error import BadRequest

        bot = FakeBot()
        context = SimpleNamespace(
            error=BadRequest("Query is too old and response timeout expired"), bot=bot
        )

        asyncio.run(main.global_error_handler(SimpleNamespace(), context))

        self.assertEqual(bot.sent, [])

    def test_log_formatter_omits_exception_message_and_traceback(self):
        try:
            raise RuntimeError("private user input must not appear")
        except RuntimeError as exc:
            record = logging.LogRecord(
                "test",
                logging.ERROR,
                __file__,
                1,
                "Processing failed: %s",
                (exc,),
                (type(exc), exc, exc.__traceback__),
            )

        rendered = main._log_format.format(record)

        self.assertIn("RuntimeError", rendered)
        self.assertNotIn("private user input must not appear", rendered)
        self.assertNotIn("Traceback", rendered)
        self.assertIsNotNone(record.exc_info)

    def test_invalid_gateway_duration_does_not_echo_input(self):
        from handlers.payment import process_payment_gateway_admin_input

        input_value = "not-a-real-duration"
        bot = FakeBot()
        context = SimpleNamespace(
            user_data={
                "admin_action": {
                    "type": "payment_gateway",
                    "gateway": "visa",
                    "field": "duration",
                    "chat_id": 777,
                    "message_id": 501,
                }
            },
            bot=bot,
        )
        message = FakeMessage(input_value)
        update = SimpleNamespace(message=message)

        handled = asyncio.run(process_payment_gateway_admin_input(update, context, input_value))

        self.assertTrue(handled)
        prompt_text = bot.edited[-1][2]
        self.assertIn("تعذر التحقق من القيمة", prompt_text)
        self.assertNotIn(input_value, prompt_text)
        self.assertTrue(message.deleted)

    def test_callback_without_data_is_acknowledged_and_ignored(self):
        query = FakeQuery(None)
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser())
        context = SimpleNamespace(user_data={}, bot=FakeBot())

        asyncio.run(main.handle_callback(update, context))

        self.assertEqual(len(query.answers), 1)
        self.assertEqual(query.answers[0][0][0], "هذا الزر لا يحتوي على إجراء صالح.")
        self.assertTrue(query.answers[0][1]["show_alert"])

    def test_new_post_in_enabled_publisher_channel_gets_heart_immediately(self):
        from telegram import ReactionTypeEmoji

        class ReactionBot:
            def __init__(self):
                self.reactions = []

            async def set_message_reaction(self, **kwargs):
                self.reactions.append(kwargs)
                return True

        bot = ReactionBot()
        update = SimpleNamespace(
            channel_post=SimpleNamespace(chat_id=-100123, message_id=456)
        )

        with patch.object(
            main,
            "db_get_publisher_channels",
            return_value=[{"chat_id": -100123, "enabled": 1, "can_post": 1}],
        ):
            asyncio.run(main.auto_react_to_channel_post(update, SimpleNamespace(bot=bot)))

        self.assertEqual(len(bot.reactions), 1)
        self.assertEqual(bot.reactions[0]["chat_id"], -100123)
        self.assertEqual(bot.reactions[0]["message_id"], 456)
        self.assertEqual(bot.reactions[0]["reaction"], [ReactionTypeEmoji(emoji="❤️")])

    def test_new_post_in_unlinked_disabled_or_non_posting_channel_is_ignored(self):
        class ReactionBot:
            def __init__(self):
                self.reactions = []

            async def set_message_reaction(self, **kwargs):
                self.reactions.append(kwargs)
                return True

        bot = ReactionBot()
        context = SimpleNamespace(bot=bot)
        channel_rows = [
            {"chat_id": -100124, "enabled": 0, "can_post": 1},
            {"chat_id": -100125, "enabled": 1, "can_post": 0},
        ]
        with patch.object(main, "db_get_publisher_channels", return_value=channel_rows):
            for chat_id in (-100124, -100125, -100126):
                update = SimpleNamespace(
                    channel_post=SimpleNamespace(chat_id=chat_id, message_id=789)
                )
                asyncio.run(main.auto_react_to_channel_post(update, context))

        self.assertEqual(bot.reactions, [])

    def test_telegram_reaction_failure_is_logged_and_does_not_escape_handler(self):
        class FailingReactionBot:
            async def set_message_reaction(self, **kwargs):
                raise BadRequest("Reaction is not allowed")

        update = SimpleNamespace(
            channel_post=SimpleNamespace(chat_id=-100127, message_id=790)
        )

        with patch.object(
            main,
            "db_get_publisher_channels",
            return_value=[{"chat_id": -100127, "enabled": 1, "can_post": 1}],
        ):
            asyncio.run(
                main.auto_react_to_channel_post(update, SimpleNamespace(bot=FailingReactionBot()))
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)


class SubscriptionFeatureTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="subscription-feature-test-")
        database.close_db()
        database.DB_PATH = Path(self.temp_dir.name) / "database.db"
        database.init_db()
        database.db_upsert_user(FakeUser(4242, "Subscriber", "subscriber"))

    def tearDown(self):
        database.close_db()
        self.temp_dir.cleanup()

    def test_post_fans_by_link_displays_available_username(self):
        from handlers.publisher import _render_post_fans

        text = _render_post_fans(
            [
                {
                    "first_name": "Reactor",
                    "last_name": "One",
                    "username": "reactor_one",
                    "phone": "",
                    "channel_title": "Test Channel",
                    "reaction": "heart",
                    "updated_at": "2026-01-01T12:00:00+00:00",
                    "user_id": 8188,
                }
            ],
            total=1,
            message_id=9001,
        )

        self.assertIn("اليوزرنيم: @reactor_one", text)

    def test_partial_payment_status_is_visible_and_audited(self):
        database.db_set_subscription_payment_status(4242, 777, "10", "5", "USD", "دفعة أولى")
        status = database.db_get_subscription_status(4242)
        self.assertEqual(status["status"], "none")
        self.assertEqual(status["payment_status"]["remaining_amount"], "5")
        audit = (
            database.get_db()
            .execute(
                "SELECT action,actor_id FROM admin_audit_log WHERE target_id='4242' ORDER BY id DESC LIMIT 1"
            )
            .fetchone()
        )
        self.assertEqual(
            (audit["action"], audit["actor_id"]), ("subscription_payment_status_updated", 777)
        )

    def test_extend_revoke_and_reactivate_subscription(self):
        extended = database.db_extend_subscription(4242, 777, 30)
        self.assertEqual(extended["status"], "active")
        self.assertFalse(extended["is_permanent"])
        self.assertTrue(database.db_revoke_subscription(4242, 777, "اختبار"))
        self.assertEqual(database.db_get_subscription_status(4242)["status"], "revoked")
        self.assertEqual(database.db_reactivate_subscription(4242, 777)["status"], "active")

    def test_pending_subscription_is_supported_by_admin_list_and_count(self):
        database.db_extend_subscription(4242, 777, 30)
        with database.db_lock:
            database.get_db().execute(
                "UPDATE subscriptions SET status='pending' WHERE user_id=?", (4242,)
            )
            database.get_db().commit()
        self.assertEqual(database.db_count_subscriptions(status="pending"), 1)
        rows = database.db_list_subscriptions(status="pending")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "pending")

    def test_permanent_subscription_requires_no_expiry(self):
        permanent = database.db_set_subscription_permanent(4242, 777)
        self.assertEqual(permanent["status"], "active")
        self.assertEqual(permanent["is_permanent"], 1)
        self.assertIsNone(permanent["expires_at"])

    def test_admin_user_search_includes_non_subscribers_and_quiet_activation_button(self):
        from handlers.admin import subscriptions_view

        database.db_upsert_user(FakeUser(5151, "No Plan", "quiet_target"))

        self.assertEqual(database.db_count_bot_users("quiet_target"), 1)
        self.assertEqual(database.db_count_subscriptions("all", "quiet_target"), 0)
        result = database.db_search_bot_users("quiet_target")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["user_id"], 5151)
        self.assertEqual(result[0]["status"], "none")

        text, keyboard = subscriptions_view(0, "all", "quiet_target")
        self.assertIn("بحث في مستخدمي البوت", text)
        self.assertIn("غير مشترك", text)
        callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
        self.assertIn("adm_sub:quiet_activation:5151", callbacks)

    def test_admin_user_search_shows_active_subscription_state(self):
        from handlers.admin import subscriptions_view

        database.db_extend_subscription(4242, 777, 30)
        result = database.db_search_bot_users("subscriber")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["status"], "active")

        text, _ = subscriptions_view(0, "all", "subscriber")
        self.assertIn("✅ مشترك", text)

    def test_main_menu_ignores_telegram_unchanged_message_bad_request(self):
        from handlers.user import show_main_menu

        class UnchangedQuery(FakeQuery):
            async def edit_message_text(self, text, **kwargs):
                raise BadRequest("Message is not modified")

        query = UnchangedQuery("main_menu")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser())
        asyncio.run(show_main_menu(update, SimpleNamespace()))
        self.assertEqual(query.edits, [])

    def test_global_error_handler_does_not_report_unchanged_message(self):
        bot = FakeBot()
        context = SimpleNamespace(error=BadRequest("Message is not modified"), bot=bot)
        asyncio.run(main.global_error_handler(None, context))
        self.assertEqual(bot.sent, [])

    def test_global_error_handler_does_not_report_telegram_network_failure(self):
        bot = FakeBot()
        context = SimpleNamespace(error=NetworkError("network unavailable"), bot=bot)
        asyncio.run(main.global_error_handler(None, context))
        self.assertEqual(bot.sent, [])

    def test_temp_broadcast_delete_bad_request_is_removed_without_retries(self):
        from handlers.common import cleanup_temp_broadcast_messages

        class PermanentDeleteFailureBot(FakeBot):
            async def delete_message(self, chat_id, message_id):
                self.deleted.append((chat_id, message_id))
                raise BadRequest("Message to delete not found")

        past = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)
        ).isoformat()
        database.db_schedule_temp_message_deletion(2001, 7001, past)
        bot = PermanentDeleteFailureBot()

        asyncio.run(cleanup_temp_broadcast_messages(SimpleNamespace(bot=bot)))

        self.assertEqual(bot.deleted, [(2001, 7001)])
        self.assertEqual(database.db_get_due_temp_message_deletions(past), [])
        with database.db_lock:
            remaining = (
                database.get_db()
                .execute("SELECT COUNT(*) FROM temp_broadcast_deletions")
                .fetchone()[0]
            )
        self.assertEqual(remaining, 0)

    def _gift_offer_fixture(self, code="OFFERGIFT"):
        raw_token = hashlib.sha256(os.urandom(24)).hexdigest()
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        offer_id, _ = database.db_create_offer(
            token_hash,
            "عرض كود الهدية",
            5,
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1),
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
            777,
            link_token=raw_token,
        )
        url = f"https://t.me/TestBot?start=offer_{raw_token}"
        database.db_create_gift_code(code, 0, 2, 777, offer_url=url)
        return offer_id, token_hash, raw_token, code

    def test_offer_gift_code_counts_only_after_full_payment_approval(self):
        user_id = 8185
        database.db_upsert_user(FakeUser(user_id, "Offer Gift", "offer_gift"))
        offer_id, token_hash, _raw_token, code = self._gift_offer_fixture()

        status, details = database.db_redeem_gift_code(code, user_id, actor_id=user_id)
        self.assertEqual(status, "accepted")
        self.assertEqual(details["offer_id"], offer_id)
        self.assertEqual(database.get_db().execute(
            "SELECT status FROM gift_subscription_requests WHERE code=? AND user_id=?",
            (code, user_id),
        ).fetchone()["status"], "pending")
        self.assertEqual(database.get_db().execute(
            "SELECT used_count FROM gift_subscription_codes WHERE code=?", (code,)
        ).fetchone()[0], 0)
        self.assertEqual(database.db_list_gift_code_history()[0]["request_count"], 0)

        _, claim, claim_status = database.db_claim_offer(token_hash, user_id)
        self.assertEqual(claim_status, "claimed")
        self.assertEqual(database.db_redeem_gift_code(code, user_id)[0], "accepted")
        self.assertEqual(database.db_list_gift_code_history()[0]["request_count"], 0)
        self.assertEqual(database.get_db().execute(
            "SELECT used_count FROM gift_subscription_codes WHERE code=?", (code,)
        ).fetchone()[0], 0)
        payment_id, _ = database.db_create_offer_payment(offer_id, claim["id"], user_id, "usdt", "5")
        self.assertTrue(database.db_submit_offer_payment_txid(payment_id, user_id, "offer-gift-paid")[0])
        self.assertTrue(database.db_decide_offer_payment(payment_id, True))

        request = database.get_db().execute(
            "SELECT status FROM gift_subscription_requests WHERE code=? AND user_id=?",
            (code, user_id),
        ).fetchone()
        self.assertEqual(request["status"], "approved")
        self.assertEqual(database.get_db().execute(
            "SELECT used_count FROM gift_subscription_codes WHERE code=?", (code,)
        ).fetchone()[0], 1)
        self.assertEqual(database.db_list_gift_code_history()[0]["request_count"], 1)

    def test_partial_offer_payment_does_not_complete_gift_code_redemption(self):
        user_id = 8186
        database.db_upsert_user(FakeUser(user_id, "Partial Gift", "partial_gift"))
        offer_id, token_hash, _raw_token, code = self._gift_offer_fixture("PARTIALGIFT")
        self.assertEqual(database.db_redeem_gift_code(code, user_id)[0], "accepted")
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        payment_id, _ = database.db_create_offer_payment(offer_id, claim["id"], user_id, "usdt", "5")
        self.assertTrue(database.db_submit_offer_payment_txid(payment_id, user_id, "partial-gift-paid")[0])
        self.assertTrue(database.db_decide_offer_payment(
            payment_id, True, acceptance_type="partial", paid_amount="2", remaining_amount="3"
        ))
        request = database.get_db().execute(
            "SELECT status FROM gift_subscription_requests WHERE code=? AND user_id=?",
            (code, user_id),
        ).fetchone()
        self.assertEqual(request["status"], "pending")
        self.assertEqual(database.get_db().execute(
            "SELECT used_count FROM gift_subscription_codes WHERE code=?", (code,)
        ).fetchone()[0], 0)

    def test_gift_offer_migration_releases_uncompleted_legacy_redemptions(self):
        code = "LEGACYGIFT"
        users = (8187, 8188)
        for user_id in users:
            database.db_upsert_user(FakeUser(user_id, "Legacy", f"legacy_{user_id}"))
        offer_id, token_hash, _raw_token, code = self._gift_offer_fixture(code)
        claims = [database.db_claim_offer(token_hash, user_id)[1] for user_id in users]
        for user_id in users:
            self.assertEqual(database.db_redeem_gift_code(code, user_id)[0], "accepted")
        payment_id, _ = database.db_create_offer_payment(offer_id, claims[0]["id"], users[0], "usdt", "5")
        self.assertTrue(database.db_submit_offer_payment_txid(payment_id, users[0], "legacy-gift-paid")[0])
        self.assertTrue(database.db_decide_offer_payment(payment_id, True))
        with database.db_lock:
            conn = database.get_db()
            conn.execute(
                "UPDATE gift_subscription_requests SET status='approved',offer_id=NULL WHERE code=?",
                (code,),
            )
            conn.execute("UPDATE gift_subscription_codes SET used_count=2 WHERE code=?", (code,))
            conn.commit()

        database.init_db()

        rows = database.get_db().execute(
            "SELECT user_id,status,offer_id FROM gift_subscription_requests WHERE code=? ORDER BY user_id",
            (code,),
        ).fetchall()
        self.assertEqual([(row["user_id"], row["status"]) for row in rows], [
            (users[0], "approved"), (users[1], "pending")
        ])
        self.assertTrue(all(row["offer_id"] == offer_id for row in rows))
        self.assertEqual(database.get_db().execute(
            "SELECT used_count FROM gift_subscription_codes WHERE code=?", (code,)
        ).fetchone()[0], 1)

    def test_gift_code_history_lists_codes_and_details_show_subscriber_phone(self):
        from handlers.admin import handle_admin_callback

        user = FakeUser(8181, "Gift Subscriber", "gift_user")
        second_user = FakeUser(8182, "Second Subscriber", "gift_user_2")
        database.db_create_gift_code("HELLO2026", 30, 3, 777)
        for subscriber, phone in ((user, "+963900000001"), (second_user, "+963900000002")):
            database.db_upsert_user(subscriber)
            status, _ = database.db_redeem_gift_code(
                "hello2026", subscriber.id, actor_id=subscriber.id
            )
            self.assertEqual(status, "accepted")
            database.db_save_user_phone(subscriber.id, phone)
            database.db_record_gift_phone(subscriber.id, phone)

        history_query = FakeQuery("adm_gift:history")
        update = SimpleNamespace(
            effective_user=FakeUser(777), callback_query=history_query
        )
        context = SimpleNamespace(user_data={})
        with patch("handlers.admin.ADMIN_IDS", [777]):
            asyncio.run(handle_admin_callback(update, context))
        list_text, list_kwargs = history_query.edits[0]
        list_markup = list_kwargs["reply_markup"]
        buttons = [button for row in list_markup.inline_keyboard for button in row]
        code_button = next(button for button in buttons if button.callback_data.startswith("adm_gift:detail:"))
        self.assertIn("HELLO2026", code_button.text)
        self.assertIn("اختر كودًا", list_text)

        detail_query = FakeQuery(code_button.callback_data)
        update.callback_query = detail_query
        with patch("handlers.admin.ADMIN_IDS", [777]):
            asyncio.run(handle_admin_callback(update, context))
        detail_text = detail_query.edits[0][0]
        self.assertIn("HELLO2026", detail_text)
        self.assertIn("Gift Subscriber", detail_text)
        self.assertIn("@gift_user", detail_text)
        self.assertIn("8181", detail_text)
        self.assertIn("+963900000001", detail_text)
        self.assertIn("</code>\n\n•", detail_text)
        self.assertIn("+963900000002", detail_text)

    def test_offer_gift_code_has_separate_completed_and_phone_verified_logs(self):
        from handlers.admin import gift_code_detail_view, handle_admin_callback

        completed_user = FakeUser(8191, "Completed User", "completed_user")
        verified_user = FakeUser(8192, "Verified Only", "verified_only")
        _offer_id, _token_hash, _raw_token, code = self._gift_offer_fixture("TWOLOGS")
        for user, phone in (
            (completed_user, "+963900000091"),
            (verified_user, "+963900000092"),
        ):
            database.db_upsert_user(user)
            self.assertEqual(database.db_redeem_gift_code(code, user.id)[0], "accepted")
            database.db_record_gift_phone(user.id, phone)
        database.get_db().execute(
            "UPDATE gift_subscription_requests SET status='approved' WHERE code=? AND user_id=?",
            (code, completed_user.id),
        )
        database.get_db().commit()

        history = database.db_list_gift_code_history()[0]
        self.assertEqual(history["completed_count"], 1)
        self.assertEqual(history["verified_count"], 1)

        completed_text, completed_markup = gift_code_detail_view(0, 0, "completed")
        verified_text, verified_markup = gift_code_detail_view(0, 0, "verified")
        self.assertIn("Completed User", completed_text)
        self.assertIn("+963900000091", completed_text)
        self.assertIn("Verified Only", verified_text)
        self.assertIn("+963900000092", verified_text)
        self.assertNotIn("Verified Only", completed_text)
        self.assertNotIn("Completed User", verified_text)
        self.assertIn("تحققوا من الرقم ولم يكملوا العرض", verified_text)
        callbacks = {
            button.callback_data
            for markup in (completed_markup, verified_markup)
            for row in markup.inline_keyboard
            for button in row
        }
        self.assertIn("adm_gift:detail:0:completed:0", callbacks)
        self.assertIn("adm_gift:detail:0:verified:0", callbacks)

        query = FakeQuery("adm_gift:detail:0:verified:0")
        update = SimpleNamespace(effective_user=FakeUser(777), callback_query=query)
        with patch("handlers.admin.ADMIN_IDS", [777]):
            asyncio.run(handle_admin_callback(update, SimpleNamespace(user_data={})))
        self.assertIn("Verified Only", query.edits[0][0])
        self.assertIn("+963900000092", query.edits[0][0])

    def test_gift_code_menu_and_operations_have_no_request_review_actions(self):
        from handlers.admin import _operations_view, gift_codes_menu_view

        menu_text, menu_markup = gift_codes_menu_view()
        operations_text, operations_markup = _operations_view()
        callbacks = [
            button.callback_data
            for markup in (menu_markup, operations_markup)
            for row in markup.inline_keyboard
            for button in row
        ]
        self.assertNotIn("adm_gift:list", callbacks)
        self.assertNotIn("طلبات الأكواد", menu_text + operations_text)
        self.assertIn("adm_gift:history", callbacks)
        self.assertIn("adm_gift:create", callbacks)

    def test_phone_confirmation_keyboard_keeps_contact_button_visible(self):
        from handlers.common import phone_confirmation_keyboard, send_phone_confirmation

        keyboard = phone_confirmation_keyboard()
        button = keyboard.keyboard[0][0]
        self.assertTrue(button.request_contact)
        self.assertEqual(button.text, "📱 مشاركة رقم الهاتف")
        self.assertTrue(keyboard.one_time_keyboard)
        self.assertFalse(keyboard.is_persistent)

        bot = FakeBot()
        asyncio.run(send_phone_confirmation(bot, 8181))
        self.assertEqual(len(bot.sent), 2)
        prompt_button = bot.sent[0][1]["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(prompt_button.callback_data, "phone_share:show")
        self.assertTrue(bot.sent[1][1]["reply_markup"].keyboard[0][0].request_contact)

        from handlers.user import handle_callback

        user = FakeUser(8181)
        query = FakeQuery("phone_share:show")
        update = SimpleNamespace(
            effective_user=user,
            effective_chat=SimpleNamespace(type="private"),
            callback_query=query,
        )
        context = SimpleNamespace(user_data={}, bot=bot)
        asyncio.run(handle_callback(update, context))
        self.assertTrue(bot.sent[-1][1]["reply_markup"].keyboard[0][0].request_contact)
        self.assertTrue(database.db_is_phone_confirmation_keyboard_pending(user.id))
        database.db_clear_phone_confirmation_keyboard(user.id)

    def test_show_phone_button_preserves_phone_wait_state(self):
        from handlers.user import clear_waiting_inputs

        user = FakeUser(8182)
        context = SimpleNamespace(
            user_data={"gift_waiting_phone": True, "gift_offer_url": "https://example.test"}
        )
        update = SimpleNamespace(
            effective_user=user,
            callback_query=FakeQuery("phone_share:show"),
            update_id=818200,
        )

        asyncio.run(clear_waiting_inputs(update, context))

        self.assertTrue(context.user_data["gift_waiting_phone"])
        self.assertEqual(context.user_data["gift_offer_url"], "https://example.test")

    def test_start_removes_legacy_phone_keyboard_without_tracking_record(self):
        from telegram import ReplyKeyboardRemove
        from handlers.common import (
            begin_phone_keyboard_removal_update,
            finish_phone_keyboard_removal_update,
            install_phone_keyboard_removal_middleware,
        )
        from handlers.user import cancel_phone_confirmation_on_interaction

        user = FakeUser(8184, "Legacy Phone User", "legacy_phone_user")
        message = FakeMessage("/start")
        update = SimpleNamespace(
            effective_user=user,
            effective_chat=SimpleNamespace(type="private"),
            message=message,
            update_id=818400,
        )
        bot = FakeBot()
        install_phone_keyboard_removal_middleware(bot)
        context = SimpleNamespace(user_data={}, bot=bot)

        async def process_start():
            token = begin_phone_keyboard_removal_update()
            await cancel_phone_confirmation_on_interaction(update, context)
            await finish_phone_keyboard_removal_update(bot, token)

        asyncio.run(process_start())

        self.assertEqual(message.replies, [])
        self.assertEqual(len(bot.sent), 1)
        self.assertIsInstance(bot.sent[0][1]["reply_markup"], ReplyKeyboardRemove)
        self.assertTrue(bot.sent[0][1]["disable_notification"])
        self.assertEqual(bot.deleted, [(user.id, 7001)])

    def test_phone_keyboard_removal_is_attached_to_normal_bot_reply(self):
        from telegram import ReplyKeyboardRemove
        from handlers.common import (
            begin_phone_keyboard_removal_update,
            finish_phone_keyboard_removal_update,
            install_phone_keyboard_removal_middleware,
            mark_phone_keyboard_removal_target,
        )

        user = FakeUser(8185)
        database.db_mark_phone_confirmation_keyboard_shown(user.id)
        bot = FakeBot()
        install_phone_keyboard_removal_middleware(bot)

        async def send_reply():
            token = begin_phone_keyboard_removal_update()
            mark_phone_keyboard_removal_target(user.id)
            await bot.send_message(chat_id=user.id, text="📩 للتواصل مع الإدارة")
            await finish_phone_keyboard_removal_update(bot, token)

        asyncio.run(send_reply())

        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(bot.sent[0][1]["text"], "📩 للتواصل مع الإدارة")
        self.assertIsInstance(bot.sent[0][1]["reply_markup"], ReplyKeyboardRemove)
        self.assertFalse(database.db_is_phone_confirmation_keyboard_pending(user.id))

    def test_inline_reply_uses_immediately_deleted_removal_message(self):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove
        from handlers.common import (
            begin_phone_keyboard_removal_update,
            finish_phone_keyboard_removal_update,
            install_phone_keyboard_removal_middleware,
            mark_phone_keyboard_removal_target,
        )

        user = FakeUser(8186)
        database.db_mark_phone_confirmation_keyboard_shown(user.id)
        bot = FakeBot()
        install_phone_keyboard_removal_middleware(bot)
        inline_markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("متابعة", callback_data="continue")]]
        )

        async def send_reply():
            token = begin_phone_keyboard_removal_update()
            mark_phone_keyboard_removal_target(user.id)
            await bot.send_message(
                chat_id=user.id, text="الرد مع زر", reply_markup=inline_markup
            )
            await finish_phone_keyboard_removal_update(bot, token)

        asyncio.run(send_reply())

        self.assertEqual(len(bot.sent), 2)
        self.assertEqual(bot.sent[0][1]["text"], "\u2063")
        self.assertIsInstance(bot.sent[0][1]["reply_markup"], ReplyKeyboardRemove)
        self.assertEqual(bot.deleted, [(user.id, 7001)])
        self.assertIs(bot.sent[1][1]["reply_markup"], inline_markup)

    def test_any_message_during_phone_wait_cancels_and_hides_keyboard(self):
        from handlers.user import cancel_phone_confirmation_on_interaction

        user = FakeUser(8183, "Phone User", "phone_user")
        database.db_upsert_user(user)
        database.db_grant_subscription_silently(user.id, user.id, 30)
        database.db_mark_phone_confirmation_keyboard_shown(user.id)
        message = FakeMessage("تأكيد")
        update = SimpleNamespace(
            effective_user=user,
            effective_chat=SimpleNamespace(type="private"),
            message=message,
            update_id=818300,
        )
        bot = FakeBot()
        context = SimpleNamespace(user_data={"gift_waiting_phone": True}, bot=bot)

        asyncio.run(cancel_phone_confirmation_on_interaction(update, context))

        self.assertEqual(len(bot.sent), 0)
        self.assertEqual(message.replies, [])
        self.assertEqual(
            context.user_data["_phone_confirmation_cancelled_update_id"], update.update_id
        )
        self.assertTrue(database.db_is_phone_confirmation_keyboard_pending(user.id))
