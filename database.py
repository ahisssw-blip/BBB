"""SQLite storage and schema migration helpers for the bot."""

import datetime
import hashlib
import json
import logging
import sqlite3
import threading
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from config import DB_PATH

logger = logging.getLogger(__name__)
db_lock = threading.RLock()
_connection: sqlite3.Connection | None = None
MAX_TXID_LENGTH = 256
MAX_LOGGED_MESSAGE_LENGTH = 4000
MONITORED_MESSAGE_RETENTION_DAYS = 90


def _rollback_open_transaction_on_error(func):
    """Keep the shared connection usable when a transactional helper raises."""
    @wraps(func)
    def wrapped(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception:
            with db_lock:
                if _connection is not None and _connection.in_transaction:
                    _connection.rollback()
            raise

    return wrapped


def normalize_payment_reference(value: str) -> str:
    """Normalize a payment reference without removing meaningful digits."""
    return " ".join(str(value or "").split()).casefold()


def get_db() -> sqlite3.Connection:
    """Return the process-wide SQLite connection (callers must hold db_lock)."""
    global _connection
    if _connection is None:
        Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        _connection = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
        _connection.row_factory = sqlite3.Row
        _connection.execute("PRAGMA busy_timeout = 30000")
        _connection.execute("PRAGMA journal_mode = WAL")
        _connection.execute("PRAGMA foreign_keys = ON")
    return _connection


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, declaration: str) -> None:
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


def _migrate_legacy_support_tickets(conn: sqlite3.Connection) -> None:
    """Merge any ticket-era records into one permanent conversation per user."""
    legacy_rows = conn.execute("SELECT * FROM support_tickets ORDER BY created_at,id").fetchall()
    for legacy in legacy_rows:
        created_at = str(
            legacy["created_at"] or datetime.datetime.now(datetime.timezone.utc).isoformat()
        )
        updated_at = str(legacy["updated_at"] or created_at)
        conn.execute(
            """INSERT INTO support_conversations
               (user_id,username,first_name,created_at,updated_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
                 username=CASE WHEN excluded.username!='' THEN excluded.username ELSE support_conversations.username END,
                 first_name=CASE WHEN excluded.first_name!='' THEN excluded.first_name ELSE support_conversations.first_name END,
                 created_at=MIN(support_conversations.created_at,excluded.created_at),
                 updated_at=MAX(support_conversations.updated_at,excluded.updated_at)""",
            (
                int(legacy["user_id"]),
                str(legacy["username"] or ""),
                str(legacy["first_name"] or ""),
                created_at,
                updated_at,
            ),
        )
    conn.execute(
        """INSERT OR IGNORE INTO support_conversation_messages
           (conversation_id,sender_id,sender_role,message,created_at,legacy_message_id)
           SELECT c.id,m.sender_id,m.sender_role,m.message,m.created_at,m.id
           FROM support_ticket_messages AS m
           JOIN support_tickets AS t ON t.id=m.ticket_id
           JOIN support_conversations AS c ON c.user_id=t.user_id
           ORDER BY m.created_at,m.id"""
    )


def _gift_offer_id(conn: sqlite3.Connection, offer_url: str) -> int | None:
    """Resolve a validated Telegram offer deep-link to its stable offer id."""
    token = parse_qs(urlparse(str(offer_url or "")).query).get("start", [""])[0]
    if not token.startswith("offer_") or not token[6:]:
        return None
    token_hash = hashlib.sha256(token[6:].encode("utf-8")).hexdigest()
    row = conn.execute(
        "SELECT id FROM offers WHERE token_hash=? UNION ALL "
        "SELECT offer_id AS id FROM offer_links WHERE token_hash=? LIMIT 1",
        (token_hash, token_hash),
    ).fetchone()
    return int(row[0]) if row else None


def _migrate_gift_offer_requests(conn: sqlite3.Connection) -> None:
    """Make offer-code requests count only after full/temporary payment approval."""
    code_rows = conn.execute(
        "SELECT code,offer_url FROM gift_subscription_codes WHERE TRIM(offer_url)<>''"
    ).fetchall()
    for code_row in code_rows:
        code = str(code_row["code"])
        offer_id = _gift_offer_id(conn, str(code_row["offer_url"]))
        requests = conn.execute(
            "SELECT id,user_id,status FROM gift_subscription_requests WHERE code=?",
            (code,),
        ).fetchall()
        for request in requests:
            completed = False
            if offer_id is not None:
                completed = bool(
                    conn.execute(
                        """SELECT 1 FROM offer_claims c JOIN offer_payments p
                             ON p.claim_id=c.id AND p.offer_id=c.offer_id
                           WHERE c.offer_id=? AND c.user_id=? AND c.status='approved'
                             AND p.status='approved' AND p.acceptance_type IN ('full','temporary')
                           LIMIT 1""",
                        (offer_id, int(request["user_id"])),
                    ).fetchone()
                )
            conn.execute(
                "UPDATE gift_subscription_requests SET offer_id=?,status=? WHERE id=?",
                (offer_id, "approved" if completed else "pending", int(request["id"])),
            )
        conn.execute(
            """UPDATE gift_subscription_codes SET used_count=(
                   SELECT COUNT(*) FROM gift_subscription_requests
                   WHERE code=? AND status='approved') WHERE code=?""",
            (code, code),
        )


def init_db() -> None:
    """Create a fresh schema or migrate the existing schema in place."""
    with db_lock:
        conn = get_db()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                phone TEXT,
                points INTEGER DEFAULT 0,
                referred_by INTEGER,
                join_date TEXT,
                last_seen TEXT,
                is_banned INTEGER DEFAULT 0,
                sub_status TEXT DEFAULT 'none',
                sub_type TEXT DEFAULT '',
                is_blocked INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS phone_confirmation_keyboard_pending (
                user_id INTEGER PRIMARY KEY,
                shown_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_profile_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                first_name TEXT NOT NULL DEFAULT '',
                last_name TEXT NOT NULL DEFAULT '',
                recorded_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_user_profile_history_user_time
                ON user_profile_history(user_id, recorded_at DESC);
            CREATE TABLE IF NOT EXISTS channel_membership_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                chat_title TEXT NOT NULL DEFAULT '',
                old_status TEXT NOT NULL DEFAULT '',
                new_status TEXT NOT NULL DEFAULT '',
                invite_link TEXT NOT NULL DEFAULT '',
                changed_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_membership_events_user_time
                ON channel_membership_events(user_id, changed_at DESC);
            CREATE TABLE IF NOT EXISTS subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                plan TEXT NOT NULL DEFAULT 'VIP',
                status TEXT NOT NULL DEFAULT 'active',
                starts_at TEXT,
                expires_at TEXT,
                is_permanent INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'admin',
                created_by INTEGER,
                updated_by INTEGER,
                cancelled_by INTEGER,
                cancelled_at TEXT,
                cancel_reason TEXT NOT NULL DEFAULT '',
                admin_note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS gift_subscription_codes (
                code TEXT PRIMARY KEY,
                plan TEXT NOT NULL DEFAULT 'VIP',
                duration_days INTEGER NOT NULL DEFAULT 30,
                max_uses INTEGER NOT NULL,
                used_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                offer_url TEXT NOT NULL DEFAULT '',
                created_by INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS gift_subscription_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                offer_id INTEGER,
                status TEXT NOT NULL DEFAULT 'pending',
                phone TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                decided_at TEXT,
                decided_by INTEGER,
                UNIQUE(code,user_id),
                FOREIGN KEY(code) REFERENCES gift_subscription_codes(code)
            );
            CREATE INDEX IF NOT EXISTS idx_gift_requests_status
                ON gift_subscription_requests(status, created_at);
            CREATE TABLE IF NOT EXISTS subscription_payment_status (
                user_id INTEGER PRIMARY KEY,
                paid_amount TEXT NOT NULL DEFAULT '',
                remaining_amount TEXT NOT NULL DEFAULT '',
                currency TEXT NOT NULL DEFAULT 'USD',
                note TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 0,
                updated_by INTEGER,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                sub_type TEXT,
                pay_method TEXT,
                pay_code TEXT,
                phone TEXT,
                status TEXT DEFAULT 'pending',
                reject_reason TEXT NOT NULL DEFAULT '',
                created_at TEXT,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS payment_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                normalized_txid TEXT NOT NULL UNIQUE COLLATE NOCASE,
                raw_txid TEXT NOT NULL,
                pay_method TEXT NOT NULL DEFAULT '',
                amount TEXT NOT NULL DEFAULT '',
                currency TEXT NOT NULL DEFAULT '',
                source_type TEXT NOT NULL,
                source_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS admin_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                target_type TEXT NOT NULL DEFAULT '',
                target_id TEXT NOT NULL DEFAULT '',
                details_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bot_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS background_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_type TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                unique_key TEXT UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                run_after TEXT NOT NULL,
                locked_at TEXT,
                last_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_background_jobs_ready
                ON background_jobs(status, run_after, id);
            CREATE TABLE IF NOT EXISTS subscription_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                event TEXT NOT NULL,
                actor_id INTEGER,
                reason TEXT NOT NULL DEFAULT '',
                expires_at TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS channel_invites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                invite_link TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                expires_at TEXT,
                created_at TEXT NOT NULL,
                revoked_at TEXT
            );
            CREATE TABLE IF NOT EXISTS payment_gateway_settings (
                gateway TEXT PRIMARY KEY,
                payment_code TEXT NOT NULL DEFAULT '',
                duration_minutes INTEGER NOT NULL DEFAULT 10,
                price_syp INTEGER NOT NULL DEFAULT 0,
                price_usd REAL NOT NULL DEFAULT 0,
                visa_label TEXT NOT NULL DEFAULT '',
                visa_url TEXT NOT NULL DEFAULT '',
                visa_ready INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS temporary_payment_links (
                token_hash TEXT PRIMARY KEY,
                gateway TEXT NOT NULL,
                link_seq INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT NOT NULL DEFAULT '{}',
                duration_minutes INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                claimed_user_id INTEGER,
                payment_message_ids_json TEXT NOT NULL DEFAULT '[]',
                payment_id INTEGER,
                delete_attempts INTEGER NOT NULL DEFAULT 0,
                expiry_notice_sent INTEGER NOT NULL DEFAULT 0
                );
            CREATE TABLE IF NOT EXISTS payment_link_counters (
                gateway TEXT PRIMARY KEY,
                last_seq INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS payment_link_history (
                gateway TEXT NOT NULL,
                link_seq INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                duration_minutes INTEGER NOT NULL,
                price_syp INTEGER NOT NULL DEFAULT 0,
                price_usd TEXT NOT NULL DEFAULT '0',
                status TEXT NOT NULL DEFAULT 'active',
                claimed_user_id INTEGER,
                payment_id INTEGER,
                last_updated_at TEXT NOT NULL,
                PRIMARY KEY (gateway, link_seq)
            );
            CREATE TABLE IF NOT EXISTS payment_link_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                gateway TEXT NOT NULL,
                link_seq INTEGER NOT NULL,
                event TEXT NOT NULL,
                status TEXT NOT NULL,
                user_id INTEGER,
                payment_id INTEGER,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS variable_payment_details (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                text TEXT NOT NULL DEFAULT '',
                entities_json TEXT NOT NULL DEFAULT '[]',
                url TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS offers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_hash TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                capacity INTEGER NOT NULL CHECK (capacity > 0),
                duration_minutes INTEGER NOT NULL CHECK (duration_minutes > 0),
                payment_settings_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                expiration_mode TEXT NOT NULL DEFAULT 'global',
                status TEXT NOT NULL DEFAULT 'active',
                created_by INTEGER
            );
            CREATE TABLE IF NOT EXISTS offer_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                offer_id INTEGER NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                token_value TEXT NOT NULL DEFAULT '',
                is_current INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY (offer_id) REFERENCES offers(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS offer_claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                offer_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                claimed_at TEXT NOT NULL,
                expires_at TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                expiration_notice_sent INTEGER NOT NULL DEFAULT 0,
                view_chat_id INTEGER,
                view_message_id INTEGER,
                UNIQUE (offer_id, user_id),
                FOREIGN KEY (offer_id) REFERENCES offers(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS offer_payment_settings (
                method TEXT PRIMARY KEY,
                price TEXT NOT NULL DEFAULT '',
                payment_code TEXT NOT NULL DEFAULT '',
                wallet_bep20 TEXT NOT NULL DEFAULT '',
                wallet_trc20 TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 0,
                public_visa_url TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS offer_defaults (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                title TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS offer_payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                offer_id INTEGER NOT NULL,
                claim_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                gateway TEXT NOT NULL,
                amount TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                txid TEXT NOT NULL DEFAULT '',
                visa_url TEXT NOT NULL DEFAULT '',
                proof_file_id TEXT NOT NULL DEFAULT '',
                proof_type TEXT NOT NULL DEFAULT '',
                proof_file_name TEXT NOT NULL DEFAULT '',
                proof_caption TEXT NOT NULL DEFAULT '',
                expires_at TEXT NOT NULL,
                reject_reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (offer_id) REFERENCES offers(id) ON DELETE CASCADE,
                FOREIGN KEY (claim_id) REFERENCES offer_claims(id) ON DELETE CASCADE
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_offer_payment_txid_unique
                ON offer_payments(txid COLLATE NOCASE) WHERE txid <> '';
            CREATE INDEX IF NOT EXISTS idx_offer_payments_status
                ON offer_payments(status, created_at);
            CREATE TABLE IF NOT EXISTS messages_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                username TEXT,
                first_name TEXT,
                message TEXT,
                msg_type TEXT DEFAULT 'text',
                created_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_messages_log_user_created
                ON messages_log(user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_messages_log_created
                ON messages_log(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_users_username
                ON users(username);
            CREATE INDEX IF NOT EXISTS idx_users_last_seen
                ON users(last_seen);
            CREATE INDEX IF NOT EXISTS idx_subscriptions_user_status
                ON subscriptions(user_id, status);
            CREATE INDEX IF NOT EXISTS idx_subscriptions_status_expiry
                ON subscriptions(status, expires_at);
            CREATE INDEX IF NOT EXISTS idx_gift_requests_user_status
                ON gift_subscription_requests(user_id, status);
            CREATE INDEX IF NOT EXISTS idx_gift_requests_code_status
                ON gift_subscription_requests(code, status);
            CREATE INDEX IF NOT EXISTS idx_gift_requests_created
                ON gift_subscription_requests(created_at);
            CREATE INDEX IF NOT EXISTS idx_offers_status_expiry
                ON offers(status, expires_at);
            CREATE TABLE IF NOT EXISTS broadcast_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER,
                message TEXT,
                target TEXT,
                sent_count INTEGER DEFAULT 0,
                fail_count INTEGER DEFAULT 0,
                created_at TEXT,
                targets_json TEXT DEFAULT '[]',
                last_index INTEGER DEFAULT 0,
                status TEXT DEFAULT 'pending',
                blocked_count INTEGER NOT NULL DEFAULT 0,
                delete_after_minutes INTEGER DEFAULT 0,
                source_chat_id INTEGER,
                source_message_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS temp_broadcast_deletions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                delete_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_temp_deletions_due
                ON temp_broadcast_deletions(delete_at, id);
            CREATE TABLE IF NOT EXISTS linked_channels (
                chat_id INTEGER PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 0,
                can_restrict INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS referral_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                enabled INTEGER NOT NULL DEFAULT 0,
                channel_id INTEGER,
                count_hours INTEGER NOT NULL DEFAULT 48,
                points_required INTEGER NOT NULL DEFAULT 100,
                free_duration_days INTEGER NOT NULL DEFAULT 30,
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS referral_invite_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                referrer_user_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                invite_link TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','revoked')),
                UNIQUE(referrer_user_id, channel_id)
            );
            CREATE TABLE IF NOT EXISTS referrals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                referrer_user_id INTEGER NOT NULL,
                referred_user_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                invite_link TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'join_requested' CHECK(status IN ('join_requested','approved_pending','counted','revoked','rejected')),
                requested_at TEXT NOT NULL,
                approved_at TEXT,
                count_expires_at TEXT,
                counted_at TEXT,
                revoked_at TEXT,
                revoke_reason TEXT NOT NULL DEFAULT '',
                UNIQUE(referred_user_id, channel_id)
            );
            CREATE INDEX IF NOT EXISTS idx_referrals_status_expiry ON referrals(status, count_expires_at);
            CREATE TABLE IF NOT EXISTS free_subscription_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                points_reserved INTEGER NOT NULL,
                duration_days INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
                actor INTEGER,
                created_at TEXT NOT NULL,
                decided_at TEXT,
                reject_reason TEXT NOT NULL DEFAULT ''
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_one_pending_free_request
                ON free_subscription_requests(user_id) WHERE status='pending';
            CREATE TABLE IF NOT EXISTS referral_channel_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                old_channel_id INTEGER,
                new_channel_id INTEGER NOT NULL,
                actor_id INTEGER,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS referral_channel_notifications (
                change_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent')),
                sent_at TEXT,
                PRIMARY KEY (change_id, user_id),
                FOREIGN KEY (change_id) REFERENCES referral_channel_changes(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_referral_channel_notifications_status
                ON referral_channel_notifications(status, change_id);
            
            CREATE TABLE IF NOT EXISTS channel_ban_log (
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, chat_id)
            );
            
            CREATE TABLE IF NOT EXISTS global_bans (
                user_id INTEGER PRIMARY KEY,
                admin_id INTEGER NOT NULL,
                created_at TEXT NOT NULL
            ); 
            CREATE TABLE IF NOT EXISTS bot_bans (
                user_id INTEGER PRIMARY KEY,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS channel_ban_reports (
                report_id TEXT PRIMARY KEY,
                admin_id INTEGER NOT NULL,
                pages_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            -- Publisher channels are intentionally separate from linked_channels,
            -- which the existing bot uses for channel-ban operations.
            CREATE TABLE IF NOT EXISTS publisher_channels (
                chat_id INTEGER PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                can_post INTEGER NOT NULL DEFAULT 0,
                can_edit INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS publisher_templates (
                chat_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                reaction_keys_json TEXT NOT NULL DEFAULT '[]',
                link_text TEXT NOT NULL DEFAULT '',
                link_url TEXT NOT NULL DEFAULT '',
                copy_text TEXT NOT NULL DEFAULT '',
                copy_label TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '',
                FOREIGN KEY (chat_id) REFERENCES publisher_channels(chat_id)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS managed_posts (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                kind TEXT NOT NULL DEFAULT 'unknown',
                text TEXT NOT NULL DEFAULT '',
                caption TEXT NOT NULL DEFAULT '',
                parse_mode TEXT NOT NULL DEFAULT 'HTML',
                media_file_id TEXT NOT NULL DEFAULT '',
                buttons_json TEXT NOT NULL DEFAULT '[]',
                reactions_enabled INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (chat_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS post_reactions (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                reaction TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (chat_id, message_id, user_id),
                FOREIGN KEY (chat_id, message_id)
                    REFERENCES managed_posts(chat_id, message_id)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS support_tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                first_name TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'waiting_admin',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                closed_at TEXT NOT NULL DEFAULT '',
                closed_by INTEGER,
                closed_by_role TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS support_ticket_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                sender_role TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (ticket_id) REFERENCES support_tickets(id)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS support_conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL UNIQUE,
                username TEXT NOT NULL DEFAULT '',
                first_name TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS support_conversation_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                sender_role TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                legacy_message_id INTEGER UNIQUE,
                FOREIGN KEY (conversation_id) REFERENCES support_conversations(id)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS support_conversation_views (
                conversation_id INTEGER NOT NULL,
                viewer_role TEXT NOT NULL,
                viewer_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                input_mode INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (conversation_id, viewer_role, viewer_id),
                FOREIGN KEY (conversation_id) REFERENCES support_conversations(id)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS support_conversation_notifications (
                conversation_id INTEGER NOT NULL,
                recipient_role TEXT NOT NULL,
                recipient_id INTEGER NOT NULL,
                sender_role TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                message_count INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (conversation_id, recipient_role, recipient_id),
                FOREIGN KEY (conversation_id) REFERENCES support_conversations(id)
                    ON DELETE CASCADE
            );
        """)
        # Migrate databases created by earlier bot versions or partially initialized.
        for column, declaration in (("is_blocked", "INTEGER DEFAULT 0"),):
            _ensure_column(conn, "users", column, declaration)
        for column, declaration in (
            ("phone", "TEXT"),
            ("updated_at", "TEXT"),
            ("reject_reason", "TEXT NOT NULL DEFAULT ''"),
        ):
            _ensure_column(conn, "payments", column, declaration)
        _ensure_column(conn, "managed_posts", "reaction_keys_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(
            conn, "temporary_payment_links", "delete_attempts", "INTEGER NOT NULL DEFAULT 0"
        )
        _ensure_column(
            conn, "temporary_payment_links", "expiry_notice_sent", "INTEGER NOT NULL DEFAULT 0"
        )
        _ensure_column(conn, "temporary_payment_links", "link_seq", "INTEGER NOT NULL DEFAULT 0")
        old_unsequenced_links = conn.execute(
            "SELECT token_hash, gateway FROM temporary_payment_links WHERE link_seq=0 ORDER BY created_at, token_hash"
        ).fetchall()
        for old_link in old_unsequenced_links:
            current_max = conn.execute(
                "SELECT COALESCE(MAX(link_seq), 0) FROM temporary_payment_links WHERE gateway=?",
                (old_link["gateway"],),
            ).fetchone()[0]
            conn.execute(
                "UPDATE temporary_payment_links SET link_seq=? WHERE token_hash=?",
                (int(current_max) + 1, old_link["token_hash"]),
            )
        now_text = _payment_utc_now().isoformat()
        conn.execute(
            """INSERT INTO subscriptions
               (user_id,plan,status,is_permanent,source,created_by,updated_by,created_at,updated_at)
               SELECT u.user_id,COALESCE(NULLIF(u.sub_type,''),'VIP'),'active',1,'legacy',NULL,NULL,?,?
               FROM users u
               WHERE lower(COALESCE(u.sub_status,''))='active'
                 AND NOT EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id=u.user_id)""",
            (now_text, now_text),
        )
        for legacy in conn.execute(
            "SELECT * FROM temporary_payment_links ORDER BY created_at, link_seq"
        ):
            try:
                old_payload = json.loads(legacy["payload_json"] or "{}")
                if not isinstance(old_payload, dict):
                    old_payload = {}
            except (TypeError, json.JSONDecodeError):
                old_payload = {}
            legacy_status = str(legacy["status"] or "active")
            if legacy_status not in {
                "active",
                "claimed",
                "submitted",
                "expired",
                "approved",
                "rejected",
            }:
                legacy_status = "active"
            conn.execute(
                """INSERT OR IGNORE INTO payment_link_history
                   (gateway, link_seq, created_at, expires_at, duration_minutes,
                    price_syp, price_usd, status, claimed_user_id, payment_id, last_updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    legacy["gateway"],
                    int(legacy["link_seq"]),
                    legacy["created_at"],
                    legacy["expires_at"],
                    int(legacy["duration_minutes"]),
                    int(old_payload.get("price_syp") or 0),
                    str(old_payload.get("price_usd") or "0"),
                    legacy_status,
                    legacy["claimed_user_id"],
                    legacy["payment_id"],
                    legacy["expires_at"] if legacy_status == "expired" else now_text,
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO payment_link_events "
                "(gateway, link_seq, event, status, user_id, payment_id, created_at) "
                "VALUES (?, ?, 'migrated', ?, ?, ?, ?)",
                (
                    legacy["gateway"],
                    int(legacy["link_seq"]),
                    legacy_status,
                    legacy["claimed_user_id"],
                    legacy["payment_id"],
                    legacy["created_at"],
                ),
            )
            conn.execute(
                """INSERT INTO payment_link_counters(gateway, last_seq) VALUES (?, ?)
                   ON CONFLICT(gateway) DO UPDATE SET last_seq=MAX(last_seq, excluded.last_seq)""",
                (legacy["gateway"], int(legacy["link_seq"])),
            )
        _ensure_column(conn, "payment_gateway_settings", "price_syp", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "payment_gateway_settings", "price_usd", "REAL NOT NULL DEFAULT 0")
        for column, declaration in (
            ("transaction_id", "INTEGER"),
            ("decided_by", "INTEGER"),
            ("decided_at", "TEXT"),
            ("amount", "TEXT NOT NULL DEFAULT ''"),
            ("currency", "TEXT NOT NULL DEFAULT ''"),
        ):
            _ensure_column(conn, "payments", column, declaration)
        for column, declaration in (
            ("transaction_id", "INTEGER"),
            ("decided_by", "INTEGER"),
            ("decided_at", "TEXT"),
            ("acceptance_type", "TEXT NOT NULL DEFAULT 'full'"),
        ):
            _ensure_column(conn, "offer_payments", column, declaration)
        _ensure_column(conn, "messages_log", "msg_type", "TEXT DEFAULT 'text'")
        _ensure_column(conn, "gift_subscription_codes", "offer_url", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "gift_subscription_requests", "offer_id", "INTEGER")
        _ensure_column(conn, "offers", "expiration_mode", "TEXT NOT NULL DEFAULT 'global'")
        _ensure_column(conn, "offers", "description", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "offer_links", "token_value", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "offer_links", "is_current", "INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_offer_links_current "
            "ON offer_links(offer_id) WHERE is_current=1"
        )
        _ensure_column(conn, "offer_claims", "expires_at", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "offer_claims", "expiration_notice_sent", "INTEGER NOT NULL DEFAULT 0")
        offer_settings_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(offer_payment_settings)")
        }
        _ensure_column(conn, "offer_payment_settings", "enabled", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(
            conn, "offer_payment_settings", "public_visa_url", "TEXT NOT NULL DEFAULT ''"
        )
        if "enabled" not in offer_settings_columns:
            conn.execute(
                """UPDATE offer_payment_settings SET enabled=1
                   WHERE price<>'' AND (
                     (method IN ('sham_usd','sham_syp') AND payment_code<>'') OR
                     (method='usdt' AND (wallet_bep20<>'' OR wallet_trc20<>''))
                   )"""
            )
        for column, declaration in (
            ("proof_file_id", "TEXT NOT NULL DEFAULT ''"),
            ("proof_type", "TEXT NOT NULL DEFAULT ''"),
            ("proof_file_name", "TEXT NOT NULL DEFAULT ''"),
            ("proof_caption", "TEXT NOT NULL DEFAULT ''"),
        ):
            _ensure_column(conn, "offer_payments", column, declaration)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_offer_claims_expiry ON offer_claims(status, expires_at)"
        )
        _ensure_column(
            conn,
            "temp_broadcast_deletions",
            "attempts",
            "INTEGER NOT NULL DEFAULT 0",
        )
        for column, declaration in (
            ("targets_json", "TEXT DEFAULT '[]'"),
            ("last_index", "INTEGER DEFAULT 0"),
            ("status", "TEXT DEFAULT 'pending'"),
            ("blocked_count", "INTEGER NOT NULL DEFAULT 0"),
            ("delete_after_minutes", "INTEGER DEFAULT 0"),
            ("source_chat_id", "INTEGER"),
            ("source_message_id", "INTEGER"),
        ):
            _ensure_column(conn, "broadcast_log", column, declaration)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payments_code_nocase ON payments(pay_code COLLATE NOCASE)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payments_method_nocase ON payments(pay_method COLLATE NOCASE)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payments_subtype_nocase ON payments(sub_type COLLATE NOCASE)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_users_username_nocase ON users(username COLLATE NOCASE)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_users_first_name_nocase ON users(first_name COLLATE NOCASE)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_users_last_name_nocase ON users(last_name COLLATE NOCASE)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_subscriptions_status ON subscriptions(status, expires_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_subscriptions_user ON subscriptions(user_id, id DESC)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payments_pay_code ON payments(pay_code)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_payment_transactions_source ON payment_transactions(source_type, source_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_admin_audit_created ON admin_audit_log(created_at DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_channel_invites_user ON channel_invites(user_id, status)"
        )
        # Backfill the unified reference table conservatively. Conflicts remain
        # visible in the legacy rows and are not silently reassigned.
        for row in conn.execute(
            "SELECT id,user_id,pay_method,pay_code,status,created_at,updated_at FROM payments WHERE TRIM(COALESCE(pay_code,''))<>'' AND transaction_id IS NULL"
        ).fetchall():
            normalized = normalize_payment_reference(row["pay_code"])
            try:
                cursor = conn.execute(
                    "INSERT INTO payment_transactions(normalized_txid,raw_txid,pay_method,source_type,source_id,user_id,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        normalized,
                        row["pay_code"],
                        row["pay_method"] or "",
                        "payment",
                        row["id"],
                        row["user_id"],
                        row["status"] or "pending",
                        row["created_at"] or now_text,
                        row["updated_at"] or now_text,
                    ),
                )
                conn.execute(
                    "UPDATE payments SET transaction_id=? WHERE id=?", (cursor.lastrowid, row["id"])
                )
            except sqlite3.IntegrityError:
                logger.warning(
                    "Legacy payment reference conflict retained for payment_id=%s", row["id"]
                )
        for row in conn.execute(
            "SELECT id,user_id,gateway,txid,status,created_at,updated_at FROM offer_payments WHERE TRIM(COALESCE(txid,''))<>'' AND transaction_id IS NULL"
        ).fetchall():
            normalized = normalize_payment_reference(row["txid"])
            try:
                cursor = conn.execute(
                    "INSERT INTO payment_transactions(normalized_txid,raw_txid,pay_method,source_type,source_id,user_id,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        normalized,
                        row["txid"],
                        row["gateway"] or "",
                        "offer_payment",
                        row["id"],
                        row["user_id"],
                        row["status"] or "pending",
                        row["created_at"] or now_text,
                        row["updated_at"] or now_text,
                    ),
                )
                conn.execute(
                    "UPDATE offer_payments SET transaction_id=? WHERE id=?",
                    (cursor.lastrowid, row["id"]),
                )
            except sqlite3.IntegrityError:
                logger.warning(
                    "Legacy offer payment reference conflict retained for payment_id=%s", row["id"]
                )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_temp_payment_expiry ON temporary_payment_links(status, expires_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_payment_history_status ON payment_link_history(gateway, status, link_seq DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_payment_history_user ON payment_link_history(gateway, claimed_user_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_payment_history_payment ON payment_link_history(payment_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_payment_link_events_key ON payment_link_events(gateway, link_seq, id)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_temp_payment_gateway_seq ON temporary_payment_links(gateway, link_seq)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_broadcast_status ON broadcast_log(status)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_tickets_user_updated "
            "ON support_tickets(user_id, updated_at DESC, id DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_tickets_status_updated "
            "ON support_tickets(status, updated_at DESC, id DESC)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_support_one_open_per_user "
            "ON support_tickets(user_id) WHERE status != 'closed'"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_messages_ticket "
            "ON support_ticket_messages(ticket_id, id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_conversations_updated "
            "ON support_conversations(updated_at DESC, id DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_conversations_username_nocase "
            "ON support_conversations(username COLLATE NOCASE)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_conversations_first_name_nocase "
            "ON support_conversations(first_name COLLATE NOCASE)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_messages_conversation "
            "ON support_conversation_messages(conversation_id, id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_views_viewer "
            "ON support_conversation_views(viewer_role, viewer_id, input_mode)"
        )
        _migrate_legacy_support_tickets(conn)
        _ensure_column(conn, "publisher_templates", "copy_text", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "publisher_templates", "copy_label", "TEXT NOT NULL DEFAULT ''")
        legacy_hidden_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='referral_admin_hidden_requests'"
        ).fetchone()
        if legacy_hidden_table:
            # Old hidden requests represent local entries that were deliberately
            # removed from the admin queue. Purge them and their referral-conflict
            # rows instead of migrating them into another archive.
            conn.execute(
                "DELETE FROM admin_audit_log WHERE action='referral_request_hidden' "
                "AND target_type='referral' AND target_id IN "
                "(SELECT CAST(referral_id AS TEXT) FROM referral_admin_hidden_requests)"
            )
            conn.execute(
                "DELETE FROM referrals WHERE status='join_requested' AND id IN "
                "(SELECT referral_id FROM referral_admin_hidden_requests)"
            )
            conn.execute("DROP TABLE referral_admin_hidden_requests")
        _migrate_gift_offer_requests(conn)
        conn.commit()


def close_db() -> None:
    global _connection
    with db_lock:
        if _connection is not None:
            try:
                _connection.close()
            finally:
                _connection = None


def db_upsert_user(user: Any) -> bool:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        existing = conn.execute("SELECT * FROM users WHERE user_id=?", (user.id,)).fetchone()
        is_new = existing is None
        if is_new:
            conn.execute(
                "INSERT INTO users (user_id,username,first_name,last_name,join_date,last_seen) VALUES (?,?,?,?,?,?)",
                (
                    user.id,
                    user.username or "",
                    user.first_name or "",
                    user.last_name or "",
                    now,
                    now,
                ),
            )
        else:
            conn.execute(
                "UPDATE users SET username=?,first_name=?,last_name=?,last_seen=? WHERE user_id=?",
                (user.username or "", user.first_name or "", user.last_name or "", now, user.id),
            )
        current_profile = (
            str(user.username or ""),
            str(user.first_name or ""),
            str(user.last_name or ""),
        )
        previous_profile = (
            str(existing["username"] or ""),
            str(existing["first_name"] or ""),
            str(existing["last_name"] or ""),
        ) if existing else None
        if is_new or current_profile != previous_profile:
            conn.execute(
                """INSERT INTO user_profile_history
                   (user_id,username,first_name,last_name,recorded_at)
                   VALUES (?,?,?,?,?)""",
                (user.id, *current_profile, now),
            )
        conn.commit()
        return is_new


def db_record_channel_membership_event(
    user_id: int,
    chat_id: int,
    chat_title: str,
    old_status: str,
    new_status: str,
    invite_link: str = "",
) -> None:
    """Persist every observed membership transition for later admin lookup."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO channel_membership_events
               (user_id,chat_id,chat_title,old_status,new_status,invite_link,changed_at)
               VALUES (?,?,?,?,?,?,?)""",
            (
                int(user_id),
                int(chat_id),
                str(chat_title or "")[:200],
                str(old_status or "")[:40],
                str(new_status or "")[:40],
                str(invite_link or "")[:500],
                now,
            ),
        )
        conn.commit()


def db_get_user_activity(user_id: int) -> dict[str, Any] | None:
    """Return the available stored identity, messages, support and audit activity."""
    with db_lock:
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE user_id=?", (int(user_id),)).fetchone()
        if not user:
            return None
        result: dict[str, Any] = {"user": dict(user)}
        result["profiles"] = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM user_profile_history WHERE user_id=? ORDER BY recorded_at DESC LIMIT 100",
                (int(user_id),),
            ).fetchall()
        ]
        result["messages"] = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM messages_log WHERE user_id=? ORDER BY id DESC LIMIT 200",
                (int(user_id),),
            ).fetchall()
        ]
        result["membership_events"] = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM channel_membership_events WHERE user_id=? ORDER BY id DESC LIMIT 200",
                (int(user_id),),
            ).fetchall()
        ]
        result["channel_bans"] = [
            dict(row)
            for row in conn.execute(
                """SELECT b.*,COALESCE(c.title,'') AS channel_title,c.username AS channel_username
                   FROM channel_ban_log b LEFT JOIN linked_channels c ON c.chat_id=b.chat_id
                   WHERE b.user_id=? ORDER BY b.updated_at DESC""",
                (int(user_id),),
            ).fetchall()
        ]
        result["subscriptions"] = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM subscriptions WHERE user_id=? ORDER BY id DESC LIMIT 50",
                (int(user_id),),
            ).fetchall()
        ]
        result["payments"] = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM payments WHERE user_id=? ORDER BY id DESC LIMIT 50",
                (int(user_id),),
            ).fetchall()
        ]
        result["support_messages"] = [
            dict(row)
            for row in conn.execute(
                """SELECT * FROM (
                       SELECT m.id,m.sender_id,m.sender_role,m.message,m.created_at,'conversation' AS source
                       FROM support_conversation_messages m
                       JOIN support_conversations c ON c.id=m.conversation_id
                       WHERE c.user_id=?
                       UNION ALL
                       SELECT m.id,m.sender_id,m.sender_role,m.message,m.created_at,'ticket' AS source
                       FROM support_ticket_messages m JOIN support_tickets t ON t.id=m.ticket_id
                       WHERE t.user_id=?
                   ) ORDER BY created_at DESC LIMIT 200""",
                (int(user_id), int(user_id)),
            ).fetchall()
        ]
        result["referrals"] = [
            dict(row)
            for row in conn.execute(
                """SELECT * FROM referrals
                   WHERE referrer_user_id=? OR referred_user_id=?
                   ORDER BY id DESC LIMIT 100""",
                (int(user_id), int(user_id)),
            ).fetchall()
        ]
        return result


def db_get_stats() -> dict[str, int]:
    with db_lock:
        conn = get_db()

        today = datetime.date.today()
        tomorrow = today + datetime.timedelta(days=1)

        # آخر 7 أيام تشمل اليوم، والفترة السابقة هي الأيام السبعة التي قبلها.
        week_start = today - datetime.timedelta(days=6)
        previous_week_start = today - datetime.timedelta(days=13)

        # آخر 30 يومًا تشمل اليوم.
        month_start_30d = today - datetime.timedelta(days=29)

        # بداية الشهر الحالي لحساب قرارات الدفع خلال هذا الشهر.
        calendar_month_start = today.replace(day=1)

        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

        vip_active = conn.execute(
            """
            SELECT COUNT(*)
            FROM users
            WHERE lower(COALESCE(sub_status, '')) = 'active'
              AND upper(COALESCE(sub_type, '')) = 'VIP'
            """
        ).fetchone()[0]

        pending_payments = conn.execute(
            "SELECT COUNT(*) FROM payments WHERE status='pending'"
        ).fetchone()[0]

        approved_this_month = conn.execute(
            """
            SELECT COUNT(*)
            FROM payments
            WHERE status='approved'
              AND updated_at >= ?
            """,
            (calendar_month_start.isoformat(),),
        ).fetchone()[0]

        rejected_this_month = conn.execute(
            """
            SELECT COUNT(*)
            FROM payments
            WHERE status='rejected'
              AND updated_at >= ?
            """,
            (calendar_month_start.isoformat(),),
        ).fetchone()[0]

        approved_total = conn.execute(
            "SELECT COUNT(*) FROM payments WHERE status='approved'"
        ).fetchone()[0]
        rejected_total = conn.execute(
            "SELECT COUNT(*) FROM payments WHERE status='rejected'"
        ).fetchone()[0]

        new_today = conn.execute(
            """
            SELECT COUNT(*)
            FROM users
            WHERE join_date >= ? AND join_date < ?
            """,
            (today.isoformat(), tomorrow.isoformat()),
        ).fetchone()[0]

        new_week = conn.execute(
            """
            SELECT COUNT(*)
            FROM users
            WHERE join_date >= ? AND join_date < ?
            """,
            (week_start.isoformat(), tomorrow.isoformat()),
        ).fetchone()[0]

        new_previous_week = conn.execute(
            """
            SELECT COUNT(*)
            FROM users
            WHERE join_date >= ? AND join_date < ?
            """,
            (previous_week_start.isoformat(), week_start.isoformat()),
        ).fetchone()[0]

        new_month = conn.execute(
            """
            SELECT COUNT(*)
            FROM users
            WHERE join_date >= ? AND join_date < ?
            """,
            (month_start_30d.isoformat(), tomorrow.isoformat()),
        ).fetchone()[0]

        bot_banned = conn.execute(
            """
            SELECT COUNT(*)
            FROM (
                SELECT user_id FROM bot_bans
                UNION
                SELECT user_id
                FROM users
                WHERE COALESCE(is_banned, 0) = 1
            )
            """
        ).fetchone()[0]

        linked_channels = conn.execute("SELECT COUNT(*) FROM linked_channels").fetchone()[0]

        enabled_channels = conn.execute(
            "SELECT COUNT(*) FROM linked_channels WHERE enabled=1"
        ).fetchone()[0]

        eligible_channels = conn.execute(
            """
            SELECT COUNT(*)
            FROM linked_channels
            WHERE enabled=1 AND can_restrict=1
            """
        ).fetchone()[0]

        broadcast = conn.execute(
            """
            SELECT COALESCE(SUM(sent_count), 0),
                   COALESCE(SUM(fail_count), 0)
            FROM broadcast_log
            """
        ).fetchone()

        return {
            # الإبقاء على المفاتيح القديمة حتى لا تتعطل لوحة الأدمن الحالية.
            "total": int(total),
            "active": int(vip_active),
            "pending": int(pending_payments),
            "new_today": int(new_today),
            "new_week": int(new_week),
            "new_month": int(new_month),
            # الإحصائيات الإضافية.
            "vip_active": int(vip_active),
            "new_previous_week": int(new_previous_week),
            "approved_this_month": int(approved_this_month),
            "rejected_this_month": int(rejected_this_month),
            "approved_total": int(approved_total),
            "rejected_total": int(rejected_total),
            "bot_banned": int(bot_banned),
            "linked_channels": int(linked_channels),
            "enabled_channels": int(enabled_channels),
            "eligible_channels": int(eligible_channels),
            "broadcast_sent": int(broadcast[0]),
            "broadcast_failed": int(broadcast[1]),
        }


def db_log_message(
    user_id: int, username: str, first_name: str, message: str, msg_type: str = "text"
) -> int:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    message = str(message or "")[:MAX_LOGGED_MESSAGE_LENGTH]
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            "INSERT INTO messages_log (user_id,username,first_name,message,msg_type,created_at) VALUES (?,?,?,?,?,?)",
            (user_id, username or "", first_name or "", message, msg_type, now),
        )
        conn.commit()
        return int(cursor.lastrowid)


def db_cleanup_logged_messages(
    retention_days: int = MONITORED_MESSAGE_RETENTION_DAYS,
    limit: int = 1000,
) -> int:
    """Delete a bounded batch of old monitoring records outside message handling."""
    retention_days = max(1, int(retention_days))
    limit = max(1, min(int(limit), 5000))
    cutoff = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(days=retention_days)
    ).isoformat()
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            "DELETE FROM messages_log WHERE created_at < ? LIMIT ?",
            (cutoff, limit),
        )
        conn.commit()
        return max(0, int(cursor.rowcount))


def db_count_logged_messages(query: str = "") -> int:
    query = str(query or "").strip()[:100]
    pattern = f"%{query}%"
    with db_lock:
        row = (
            get_db()
            .execute(
                """SELECT COUNT(*) FROM messages_log
               WHERE ?='' OR message LIKE ? COLLATE NOCASE
                  OR username LIKE ? COLLATE NOCASE
                  OR first_name LIKE ? COLLATE NOCASE
                  OR CAST(user_id AS TEXT) LIKE ?""",
                (query, pattern, pattern, pattern, pattern),
            )
            .fetchone()
        )
        return int(row[0])


def db_list_logged_messages(limit: int = 7, offset: int = 0, query: str = "") -> list[sqlite3.Row]:
    query = str(query or "").strip()[:100]
    pattern = f"%{query}%"
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT * FROM messages_log
               WHERE ?='' OR message LIKE ? COLLATE NOCASE
                  OR username LIKE ? COLLATE NOCASE
                  OR first_name LIKE ? COLLATE NOCASE
                  OR CAST(user_id AS TEXT) LIKE ?
               ORDER BY id DESC LIMIT ? OFFSET ?""",
                (query, pattern, pattern, pattern, pattern, limit, offset),
            )
            .fetchall()
        )


def db_get_logged_message(log_id: int) -> sqlite3.Row | None:
    with db_lock:
        return get_db().execute("SELECT * FROM messages_log WHERE id=?", (log_id,)).fetchone()


def is_user_banned(user_id: int) -> bool:
    with db_lock:
        result = (
            get_db()
            .execute(
                """
            SELECT 1 FROM bot_bans WHERE user_id=?
            UNION ALL
            SELECT 1 FROM users WHERE user_id=? AND is_banned=1
            LIMIT 1
            """,
                (user_id, user_id),
            )
            .fetchone()
        )
        return result is not None


def db_is_vip_active(user_id: int) -> bool:
    with db_lock:
        row = (
            get_db()
            .execute(
                """
            SELECT 1
            FROM users
            WHERE user_id = ?
              AND lower(COALESCE(sub_status, '')) = 'active'
              AND upper(COALESCE(sub_type, '')) = 'VIP'
            LIMIT 1
            """,
                (user_id,),
            )
            .fetchone()
        )
        return row is not None


def db_set_banned(user_id: int, banned: bool) -> None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()

    with db_lock:
        conn = get_db()

        if banned:
            conn.execute(
                """
                INSERT INTO bot_bans (user_id, created_at)
                VALUES (?, ?)
                ON CONFLICT(user_id) DO NOTHING
                """,
                (user_id, now),
            )
            conn.execute(
                "UPDATE users SET is_banned=1 WHERE user_id=?",
                (user_id,),
            )
        else:
            conn.execute(
                "DELETE FROM bot_bans WHERE user_id=?",
                (user_id,),
            )
            conn.execute(
                "UPDATE users SET is_banned=0 WHERE user_id=?",
                (user_id,),
            )

        conn.commit()


def db_get_bot_bans(limit: int = 20, offset: int = 0):
    with db_lock:
        rows = (
            get_db()
            .execute(
                """
            SELECT user_id,
                   COALESCE(username, '') AS username,
                   COALESCE(first_name, '') AS first_name,
                   COALESCE(last_name, '') AS last_name
            FROM users
            WHERE COALESCE(is_banned, 0)=1

            UNION

            SELECT b.user_id,
                   COALESCE(u.username, '') AS username,
                   COALESCE(u.first_name, '') AS first_name,
                   COALESCE(u.last_name, '') AS last_name
            FROM bot_bans AS b
            LEFT JOIN users AS u ON u.user_id=b.user_id

            ORDER BY user_id
            LIMIT ? OFFSET ?
            """,
                (limit, offset),
            )
            .fetchall()
        )

        return [dict(row) for row in rows]


def db_count_bot_bans() -> int:
    with db_lock:
        row = (
            get_db()
            .execute(
                """
            SELECT COUNT(*)
            FROM (
                SELECT user_id
                FROM users
                WHERE COALESCE(is_banned, 0)=1

                UNION

                SELECT user_id
                FROM bot_bans
            )
            """
            )
            .fetchone()
        )

        return int(row[0])


def db_upsert_linked_channel(chat_id: int, title: str, username: str, can_restrict: bool) -> None:
    import datetime

    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            INSERT INTO linked_channels
                (chat_id, title, username, enabled, can_restrict, updated_at)
            VALUES (?, ?, ?, 0, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title=excluded.title,
                username=excluded.username,
                can_restrict=excluded.can_restrict,
                updated_at=excluded.updated_at
            """,
            (chat_id, title or "", username or "", int(can_restrict), now),
        )
        conn.commit()


def db_get_linked_channels():
    with db_lock:
        rows = (
            get_db()
            .execute("SELECT * FROM linked_channels ORDER BY title COLLATE NOCASE")
            .fetchall()
        )
        return [dict(row) for row in rows]


def db_toggle_linked_channel(chat_id: int) -> bool:
    with db_lock:
        conn = get_db()
        row = conn.execute(
            "SELECT enabled, can_restrict FROM linked_channels WHERE chat_id=?",
            (chat_id,),
        ).fetchone()
        if not row or not row["can_restrict"]:
            return False
        new_value = 0 if row["enabled"] else 1
        conn.execute(
            "UPDATE linked_channels SET enabled=? WHERE chat_id=?",
            (new_value, chat_id),
        )
        conn.commit()
        return True


def db_get_user_for_ban(user_id: int):
    with db_lock:
        row = (
            get_db()
            .execute(
                "SELECT user_id, username, first_name, last_name FROM users WHERE user_id=?",
                (user_id,),
            )
            .fetchone()
        )
        return dict(row) if row else None


def db_find_user_id_by_username(username: str) -> int | None:
    username = username.strip().lstrip("@").strip()

    if not username:
        return None

    with db_lock:
        rows = (
            get_db()
            .execute(
                """
            SELECT user_id
            FROM users
            WHERE lower(trim(COALESCE(username, ''))) = lower(?)
            LIMIT 2
            """,
                (username,),
            )
            .fetchall()
        )

    # إذا كان الاسم غير موجود أو ظهر على أكثر من سجل، لا نخمن هوية المستخدم.
    if len(rows) != 1:
        return None

    return int(rows[0]["user_id"])


def db_add_global_ban(user_id: int, admin_id: int) -> None:
    import datetime

    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            INSERT INTO global_bans (user_id, admin_id, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                admin_id=excluded.admin_id,
                created_at=excluded.created_at
            """,
            (user_id, admin_id, now),
        )
        conn.commit()


def db_save_channel_ban_result(user_id: int, chat_id: int, status: str, detail: str = "") -> None:
    import datetime

    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            INSERT INTO channel_ban_log (user_id, chat_id, status, detail, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, chat_id) DO UPDATE SET
                status=excluded.status,
                detail=excluded.detail,
                updated_at=excluded.updated_at
            """,
            (user_id, chat_id, status, detail[:500], now),
        )
        conn.commit()


def db_remove_global_ban(user_id: int) -> None:
    with db_lock:
        conn = get_db()
        conn.execute("DELETE FROM global_bans WHERE user_id=?", (user_id,))
        conn.commit()


def db_record_admin_audit_locked(
    conn: sqlite3.Connection,
    actor_id: int,
    action: str,
    target_type: str = "",
    target_id: Any = "",
    details: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        "INSERT INTO admin_audit_log(actor_id,action,target_type,target_id,details_json,created_at) VALUES (?,?,?,?,?,?)",
        (
            int(actor_id),
            str(action)[:100],
            str(target_type)[:100],
            str(target_id)[:100],
            json.dumps(details or {}, ensure_ascii=False)[:4000],
            datetime.datetime.now(datetime.timezone.utc).isoformat(),
        ),
    )


def db_record_admin_audit(
    actor_id: int,
    action: str,
    target_type: str = "",
    target_id: Any = "",
    details: dict[str, Any] | None = None,
) -> None:
    with db_lock:
        conn = get_db()
        db_record_admin_audit_locked(conn, actor_id, action, target_type, target_id, details)
        conn.commit()


def db_list_admin_audit(limit: int = 20, offset: int = 0) -> list[sqlite3.Row]:
    """Read audit entries without exposing stored secrets or payloads."""
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT id,actor_id,action,target_type,target_id,created_at
               FROM admin_audit_log ORDER BY id DESC LIMIT ? OFFSET ?""",
                (max(1, min(int(limit), 100)), max(0, int(offset))),
            )
            .fetchall()
        )


def db_insert_payment_if_new(
    user_id: int, sub_type: str, pay_method: str, pay_code: str
) -> tuple[int | None, bool]:
    """Atomically insert a payment unless its normalized reference was submitted."""
    code = pay_code.strip()
    normalized = normalize_payment_reference(code)
    if not code or len(code) > MAX_TXID_LENGTH:
        raise ValueError("Invalid transaction code length")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "INSERT INTO payments (user_id,sub_type,pay_method,pay_code,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                (user_id, sub_type, pay_method, code, "pending", now, now),
            )
            payment_id = cursor.lastrowid
            tx_cursor = conn.execute(
                "INSERT INTO payment_transactions(normalized_txid,raw_txid,pay_method,source_type,source_id,user_id,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    normalized,
                    code,
                    pay_method,
                    "payment",
                    int(payment_id),
                    int(user_id),
                    "pending",
                    now,
                    now,
                ),
            )
            conn.execute(
                "UPDATE payments SET transaction_id=? WHERE id=?", (tx_cursor.lastrowid, payment_id)
            )
            conn.commit()
            return int(payment_id), False
        except sqlite3.IntegrityError:
            conn.rollback()
            return None, True
        except Exception:
            conn.rollback()
            raise


def db_payment_code_exists(pay_code: str) -> bool:
    code = normalize_payment_reference(pay_code)
    if not code or len(code) > MAX_TXID_LENGTH:
        return False
    with db_lock:
        return (
            get_db()
            .execute("SELECT 1 FROM payment_transactions WHERE normalized_txid=? LIMIT 1", (code,))
            .fetchone()
            is not None
        )


def db_get_payment_status(payment_id: int, user_id: int) -> str | None:
    with db_lock:
        row = (
            get_db()
            .execute(
                "SELECT status FROM payments WHERE id=? AND user_id=?",
                (int(payment_id), int(user_id)),
            )
            .fetchone()
        )
        return str(row["status"]) if row else None


def db_decide_payment(
    payment_id: int,
    user_id: int,
    approved: bool,
    reject_reason: str = "",
    actor_id: int | None = None,
    acceptance_type: str = "full",
) -> bool:
    """Apply an admin decision once, and only to a pending payment for that user."""
    if acceptance_type not in {"full", "temporary", "partial"}:
        raise ValueError("Unsupported payment acceptance type")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    status = (
        "approved"
        if approved and acceptance_type != "partial"
        else ("partial" if approved else "rejected")
    )
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "UPDATE payments SET status=?,updated_at=?,reject_reason=?,decided_by=?,decided_at=? "
                "WHERE id=? AND user_id=? AND status='pending'",
                (
                    status,
                    now,
                    (reject_reason or "")[:1000]
                    if not approved
                    else ("قيد إكمال الدفع" if acceptance_type == "partial" else ""),
                    actor_id,
                    now,
                    payment_id,
                    user_id,
                ),
            )
            changed = cursor.rowcount == 1
            if changed:
                conn.execute(
                    "UPDATE payment_transactions SET status=?,updated_at=? WHERE source_type='payment' AND source_id=?",
                    (status, now, int(payment_id)),
                )
                if actor_id is not None:
                    db_record_admin_audit_locked(
                        conn,
                        int(actor_id),
                        "payment_decision",
                        "payment",
                        payment_id,
                        {"approved": bool(approved)},
                    )
            if changed and approved:
                if acceptance_type == "partial":
                    conn.execute(
                        "UPDATE users SET sub_status='pending',sub_type='VIP' WHERE user_id=?",
                        (user_id,),
                    )
                    conn.execute(
                        "UPDATE subscriptions SET status='pending',is_permanent=0,expires_at=NULL,admin_note='سيتم تفعيل الاشتراك بعد إكمال الدفع، لمزيد من التفاصيل تواصل مع الادارة.',updated_by=?,updated_at=? WHERE user_id=?",
                        (actor_id, now, int(user_id)),
                    )
                    conn.execute(
                        """INSERT INTO subscriptions
                           (user_id,plan,status,is_permanent,source,admin_note,created_at,updated_at)
                           SELECT ?, 'VIP', 'pending', 0, 'payment', 'قيد إكمال الدفع', ?, ?
                           WHERE NOT EXISTS (SELECT 1 FROM subscriptions WHERE user_id=?)""",
                        (int(user_id), now, now, int(user_id)),
                    )
                else:
                    expires_at = None
                    is_permanent = 1
                    if acceptance_type == "temporary":
                        expires_at = (_subscription_now() + datetime.timedelta(days=30)).isoformat()
                        is_permanent = 0
                    conn.execute(
                        "UPDATE users SET sub_status='active',sub_type='VIP' WHERE user_id=?",
                        (user_id,),
                    )
                    conn.execute(
                        "UPDATE subscriptions SET status='active',is_permanent=?,expires_at=?,admin_note='',updated_by=?,updated_at=? WHERE user_id=?",
                        (is_permanent, expires_at, actor_id, now, int(user_id)),
                    )
                    conn.execute(
                        """INSERT INTO subscriptions
                           (user_id,plan,status,is_permanent,expires_at,source,created_at,updated_at)
                           SELECT ?, 'VIP', 'active', ?, ?, 'payment', ?, ?
                           WHERE NOT EXISTS (SELECT 1 FROM subscriptions WHERE user_id=?)""",
                        (int(user_id), is_permanent, expires_at, now, now, int(user_id)),
                    )
                if actor_id is not None:
                    db_record_admin_audit_locked(
                        conn,
                        int(actor_id),
                        "payment_acceptance_type",
                        "payment",
                        payment_id,
                        {"type": acceptance_type},
                    )
            if changed:
                link = conn.execute(
                    "SELECT gateway, link_seq FROM payment_link_history WHERE payment_id=?",
                    (int(payment_id),),
                ).fetchone()
                if link:
                    conn.execute(
                        "UPDATE payment_link_history SET status=?,last_updated_at=? "
                        "WHERE gateway=? AND link_seq=?",
                        (status, now, link["gateway"], int(link["link_seq"])),
                    )
                    conn.execute(
                        "INSERT INTO payment_link_events "
                        "(gateway,link_seq,event,status,user_id,payment_id,created_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (
                            link["gateway"],
                            int(link["link_seq"]),
                            status,
                            status,
                            int(user_id),
                            int(payment_id),
                            now,
                        ),
                    )
            conn.commit()
            return changed
        except Exception:
            conn.rollback()
            raise


PAYMENT_GATEWAYS = {"sham", "syriatel", "visa"}


def _payment_utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def db_get_payment_gateway_settings(gateway: str) -> dict[str, Any]:
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Unknown payment gateway")
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            "INSERT OR IGNORE INTO payment_gateway_settings (gateway, updated_at) VALUES (?, ?)",
            (gateway, now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM payment_gateway_settings WHERE gateway=?", (gateway,)
        ).fetchone()
        return dict(row)


def db_set_payment_gateway_code(
    gateway: str, payment_code: str, actor_id: int | None = None
) -> None:
    _assert_owner(actor_id)
    if gateway not in {"sham", "syriatel"}:
        raise ValueError("Cash payment code is only supported for cash gateways")
    code = payment_code.strip()
    if not code or len(code) > 500:
        raise ValueError("Payment code must contain 1 to 500 characters")
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO payment_gateway_settings
               (gateway, payment_code, duration_minutes, updated_at)
               VALUES (?, ?, 10, ?)
               ON CONFLICT(gateway) DO UPDATE SET
                   payment_code=excluded.payment_code, updated_at=excluded.updated_at""",
            (gateway, code, now),
        )
        conn.commit()


def db_set_payment_gateway_duration(
    gateway: str, duration_minutes: int, actor_id: int | None = None
) -> None:
    _assert_owner(actor_id)
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Unknown payment gateway")
    if not 1 <= int(duration_minutes) <= 1440:
        raise ValueError("Duration must be between 1 and 1440 minutes")
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO payment_gateway_settings
               (gateway, duration_minutes, updated_at)
               VALUES (?, ?, ?)
               ON CONFLICT(gateway) DO UPDATE SET
                   duration_minutes=excluded.duration_minutes,
                   updated_at=excluded.updated_at""",
            (gateway, int(duration_minutes), now),
        )
        conn.commit()


def db_set_visa_payment_info(label: str, url: str, actor_id: int | None = None) -> None:
    _assert_owner(actor_id)
    safe_label = label.strip()
    safe_url = url.strip()
    if not safe_label or len(safe_label) > 64 or not safe_url.startswith("https://"):
        raise ValueError("Visa information requires a label and an HTTPS URL")
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO payment_gateway_settings
               (gateway, duration_minutes, visa_label, visa_url, visa_ready, updated_at)
               VALUES ('visa', 10, ?, ?, 1, ?)
               ON CONFLICT(gateway) DO UPDATE SET
                   visa_label=excluded.visa_label,
                   visa_url=excluded.visa_url,
                   visa_ready=1,
                   updated_at=excluded.updated_at""",
            (safe_label, safe_url, now),
        )
        conn.commit()


def db_create_temporary_payment_link(
    token_hash: str,
    gateway: str,
    payload: dict[str, str],
    duration_minutes: int,
    consume_visa_info: bool = False,
) -> str | None:
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Unknown payment gateway")
    now = _payment_utc_now()
    expires = now + datetime.timedelta(minutes=int(duration_minutes))
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if consume_visa_info:
                row = conn.execute(
                    "SELECT visa_ready FROM payment_gateway_settings WHERE gateway='visa'"
                ).fetchone()
                if not row or not row["visa_ready"]:
                    conn.rollback()
                    return None
            counter_row = conn.execute(
                "SELECT last_seq FROM payment_link_counters WHERE gateway=?",
                (gateway,),
            ).fetchone()
            link_seq = int(counter_row["last_seq"] if counter_row else 0) + 1
            conn.execute(
                """INSERT INTO payment_link_counters(gateway,last_seq) VALUES (?,?)
                   ON CONFLICT(gateway) DO UPDATE SET last_seq=excluded.last_seq""",
                (gateway, link_seq),
            )
            conn.execute(
                """INSERT INTO temporary_payment_links
                   (token_hash, gateway, link_seq, payload_json, duration_minutes, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    token_hash,
                    gateway,
                    link_seq,
                    json.dumps(payload, ensure_ascii=False),
                    int(duration_minutes),
                    now.isoformat(),
                    expires.isoformat(),
                ),
            )
            conn.execute(
                """INSERT INTO payment_link_history
                   (gateway,link_seq,created_at,expires_at,duration_minutes,price_syp,
                    price_usd,status,last_updated_at)
                   VALUES (?,?,?,?,?,?,?,'active',?)""",
                (
                    gateway,
                    link_seq,
                    now.isoformat(),
                    expires.isoformat(),
                    int(duration_minutes),
                    int(payload.get("price_syp") or 0),
                    str(payload.get("price_usd") or "0"),
                    now.isoformat(),
                ),
            )
            conn.execute(
                "INSERT INTO payment_link_events "
                "(gateway,link_seq,event,status,created_at) VALUES (?,?,'created','active',?)",
                (gateway, link_seq, now.isoformat()),
            )
            if consume_visa_info:
                conn.execute(
                    """UPDATE payment_gateway_settings
                       SET visa_ready=0, visa_label='', visa_url='', updated_at=?
                       WHERE gateway='visa'""",
                    (now.isoformat(),),
                )
            conn.commit()
            return expires.isoformat()
        except Exception:
            conn.rollback()
            raise


def db_claim_temporary_payment_link(
    token_hash: str, user_id: int
) -> tuple[dict[str, Any] | None, str]:
    now = _payment_utc_now()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM temporary_payment_links WHERE token_hash=?",
                (token_hash,),
            ).fetchone()
            if row is None:
                conn.commit()
                return None, "missing"
            result = dict(row)
            expires = datetime.datetime.fromisoformat(result["expires_at"])
            if result["status"] == "expired" or expires <= now:
                conn.execute(
                    "UPDATE temporary_payment_links SET status='expired', payload_json='{}' WHERE token_hash=?",
                    (token_hash,),
                )
                hist = conn.execute(
                    "SELECT status FROM payment_link_history WHERE gateway=? AND link_seq=?",
                    (result["gateway"], int(result["link_seq"])),
                ).fetchone()
                if hist and hist["status"] in {"active", "claimed"}:
                    conn.execute(
                        "UPDATE payment_link_history SET status='expired',last_updated_at=? WHERE gateway=? AND link_seq=?",
                        (now.isoformat(), result["gateway"], int(result["link_seq"])),
                    )
                    conn.execute(
                        "INSERT INTO payment_link_events "
                        "(gateway,link_seq,event,status,user_id,payment_id,created_at) "
                        "VALUES (?,?, 'expired','expired',?,?,?)",
                        (
                            result["gateway"],
                            int(result["link_seq"]),
                            result["claimed_user_id"],
                            result["payment_id"],
                            now.isoformat(),
                        ),
                    )
                conn.commit()
                result["status"] = "expired"
                result["payload_json"] = "{}"
                return result, "expired"
            if result["status"] == "submitted":
                conn.commit()
                return result, "submitted"
            if result["claimed_user_id"] not in (None, int(user_id)):
                conn.commit()
                return result, "claimed_other"
            previous_status = str(result["status"])
            conn.execute(
                """UPDATE temporary_payment_links
                   SET claimed_user_id=?, status='claimed'
                   WHERE token_hash=?""",
                (int(user_id), token_hash),
            )
            if previous_status == "active":
                conn.execute(
                    """UPDATE payment_link_history SET status='claimed',claimed_user_id=?,last_updated_at=?
                       WHERE gateway=? AND link_seq=?""",
                    (int(user_id), now.isoformat(), result["gateway"], int(result["link_seq"])),
                )
                conn.execute(
                    "INSERT INTO payment_link_events "
                    "(gateway,link_seq,event,status,user_id,created_at) VALUES (?,?,'opened','claimed',?,?)",
                    (result["gateway"], int(result["link_seq"]), int(user_id), now.isoformat()),
                )
            conn.commit()
            result["claimed_user_id"] = int(user_id)
            result["status"] = "claimed"
            return result, "ok"
        except Exception:
            conn.rollback()
            raise


def db_get_temporary_payment_link(token_hash: str) -> dict[str, Any] | None:
    with db_lock:
        row = (
            get_db()
            .execute(
                "SELECT * FROM temporary_payment_links WHERE token_hash=?",
                (token_hash,),
            )
            .fetchone()
        )
        return dict(row) if row else None


def db_get_active_temporary_payment_for_user(user_id: int) -> dict[str, Any] | None:
    with db_lock:
        row = (
            get_db()
            .execute(
                """SELECT * FROM temporary_payment_links
               WHERE claimed_user_id=? AND status='claimed' AND payment_id IS NULL
               ORDER BY created_at DESC LIMIT 1""",
                (int(user_id),),
            )
            .fetchone()
        )
        return dict(row) if row else None


def db_add_temporary_payment_message(token_hash: str, message_id: int) -> None:
    with db_lock:
        conn = get_db()
        row = conn.execute(
            "SELECT payment_message_ids_json FROM temporary_payment_links WHERE token_hash=?",
            (token_hash,),
        ).fetchone()
        if not row:
            return
        try:
            ids = json.loads(row["payment_message_ids_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            ids = []
        ids.append(int(message_id))
        conn.execute(
            "UPDATE temporary_payment_links SET payment_message_ids_json=? WHERE token_hash=?",
            (json.dumps(ids), token_hash),
        )
        conn.commit()


def db_mark_temporary_payment_submitted(token_hash: str, user_id: int, payment_id: int) -> bool:
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            """UPDATE temporary_payment_links
               SET status='submitted', payment_id=?
               WHERE token_hash=? AND claimed_user_id=? AND status='claimed'""",
            (int(payment_id), token_hash, int(user_id)),
        )
        conn.commit()
        return cursor.rowcount == 1


def db_insert_temporary_payment_if_new(
    token_hash: str,
    user_id: int,
    sub_type: str,
    pay_method: str,
    pay_code: str,
) -> tuple[int | None, bool, bool]:
    """Insert a payment and consume its temporary link atomically.

    Returns (payment_id, duplicate_code, expired_or_unusable_link).
    """
    code = pay_code.strip()
    if not code or len(code) > MAX_TXID_LENGTH:
        raise ValueError("Invalid transaction code length")
    now = _payment_utc_now()
    now_text = now.isoformat()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            link = conn.execute(
                """SELECT status, claimed_user_id, expires_at
                   FROM temporary_payment_links WHERE token_hash=?""",
                (token_hash,),
            ).fetchone()
            if (
                not link
                or link["status"] != "claimed"
                or int(link["claimed_user_id"] or 0) != int(user_id)
                or datetime.datetime.fromisoformat(link["expires_at"]) <= now
            ):
                conn.execute(
                    "UPDATE temporary_payment_links SET payload_json='{}' WHERE token_hash=? AND expires_at<=?",
                    (token_hash, now_text),
                )
                conn.commit()
                return None, False, True
            existing = conn.execute(
                "SELECT id FROM payments WHERE pay_code=? COLLATE NOCASE LIMIT 1",
                (code,),
            ).fetchone()
            if existing:
                conn.commit()
                return None, True, False
            cursor = conn.execute(
                """INSERT INTO payments
                   (user_id,sub_type,pay_method,pay_code,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (int(user_id), sub_type, pay_method, code, "pending", now_text, now_text),
            )
            payment_id = int(cursor.lastrowid)
            link_row = conn.execute(
                "SELECT gateway,link_seq FROM temporary_payment_links WHERE token_hash=?",
                (token_hash,),
            ).fetchone()
            conn.execute(
                """UPDATE temporary_payment_links
                   SET status='submitted', payment_id=?
                   WHERE token_hash=? AND claimed_user_id=?""",
                (payment_id, token_hash, int(user_id)),
            )
            if link_row:
                conn.execute(
                    """UPDATE payment_link_history SET status='submitted',payment_id=?,claimed_user_id=?,last_updated_at=?
                       WHERE gateway=? AND link_seq=?""",
                    (
                        payment_id,
                        int(user_id),
                        now_text,
                        link_row["gateway"],
                        int(link_row["link_seq"]),
                    ),
                )
                conn.execute(
                    "INSERT INTO payment_link_events "
                    "(gateway,link_seq,event,status,user_id,payment_id,created_at) "
                    "VALUES (?,?, 'submitted','submitted',?,?,?)",
                    (
                        link_row["gateway"],
                        int(link_row["link_seq"]),
                        int(user_id),
                        payment_id,
                        now_text,
                    ),
                )
            conn.commit()
            return payment_id, False, False
        except Exception:
            conn.rollback()
            raise


def db_get_expired_temporary_payment_links(limit: int = 100) -> list[dict[str, Any]]:
    now = _payment_utc_now().isoformat()
    limit = max(1, min(int(limit), 500))
    with db_lock:
        rows = (
            get_db()
            .execute(
                """SELECT * FROM temporary_payment_links
               WHERE expires_at<=? AND (
                   status IN ('active','claimed','submitted')
                   OR (
                       status='expired' AND (
                           (payment_message_ids_json!='[]' AND delete_attempts<20)
                           OR (
                               claimed_user_id IS NOT NULL
                               AND payment_id IS NULL
                               AND expiry_notice_sent=0
                           )
                       )
                   )
               ) ORDER BY expires_at, token_hash LIMIT ?""",
                (now, limit),
            )
            .fetchall()
        )
        return [dict(row) for row in rows]


def db_expire_temporary_payment_link(token_hash: str) -> bool:
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT gateway,link_seq,claimed_user_id,payment_id,status FROM temporary_payment_links WHERE token_hash=?",
                (token_hash,),
            ).fetchone()
            if not row:
                conn.commit()
                return False
            cursor = conn.execute(
                """UPDATE temporary_payment_links
                   SET status='expired', payload_json='{}'
                   WHERE token_hash=? AND status!='expired'""",
                (token_hash,),
            )
            hist = conn.execute(
                "SELECT status FROM payment_link_history WHERE gateway=? AND link_seq=?",
                (row["gateway"], int(row["link_seq"])),
            ).fetchone()
            if hist and hist["status"] in {"active", "claimed"}:
                conn.execute(
                    "UPDATE payment_link_history SET status='expired',last_updated_at=? WHERE gateway=? AND link_seq=?",
                    (now, row["gateway"], int(row["link_seq"])),
                )
                conn.execute(
                    "INSERT INTO payment_link_events "
                    "(gateway,link_seq,event,status,user_id,payment_id,created_at) "
                    "VALUES (?,?, 'expired','expired',?,?,?)",
                    (
                        row["gateway"],
                        int(row["link_seq"]),
                        row["claimed_user_id"],
                        row["payment_id"],
                        now,
                    ),
                )
            conn.commit()
            return cursor.rowcount == 1
        except Exception:
            conn.rollback()
            raise


def db_mark_temporary_payment_expiry_notice_sent(token_hash: str) -> bool:
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            """UPDATE temporary_payment_links
               SET expiry_notice_sent=1
               WHERE token_hash=? AND expiry_notice_sent=0""",
            (token_hash,),
        )
        conn.commit()
        return cursor.rowcount == 1


def db_clear_temporary_payment_messages(token_hash: str) -> None:
    with db_lock:
        conn = get_db()
        conn.execute(
            "UPDATE temporary_payment_links SET payment_message_ids_json='[]' WHERE token_hash=?",
            (token_hash,),
        )
        conn.commit()


def db_remove_temporary_payment_message(token_hash: str, message_id: int) -> None:
    with db_lock:
        conn = get_db()
        row = conn.execute(
            "SELECT payment_message_ids_json FROM temporary_payment_links WHERE token_hash=?",
            (token_hash,),
        ).fetchone()
        if not row:
            return
        try:
            ids = json.loads(row["payment_message_ids_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            ids = []
        ids = [int(item) for item in ids if int(item) != int(message_id)]
        conn.execute(
            "UPDATE temporary_payment_links SET payment_message_ids_json=? WHERE token_hash=?",
            (json.dumps(ids), token_hash),
        )
        conn.commit()


def db_increment_temporary_payment_delete_attempts(token_hash: str) -> int:
    with db_lock:
        conn = get_db()
        conn.execute(
            "UPDATE temporary_payment_links SET delete_attempts=delete_attempts+1 WHERE token_hash=?",
            (token_hash,),
        )
        conn.commit()
        row = conn.execute(
            "SELECT delete_attempts FROM temporary_payment_links WHERE token_hash=?",
            (token_hash,),
        ).fetchone()
        return int(row["delete_attempts"]) if row else 20


def db_refresh_expired_temporary_payment_links(gateway: str) -> int:
    """Reconcile expired links for one gateway and record their final transitions."""
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Unknown payment gateway")
    now = _payment_utc_now().isoformat()
    with db_lock:
        rows = (
            get_db()
            .execute(
                "SELECT token_hash FROM temporary_payment_links "
                "WHERE gateway=? AND expires_at<=? AND status!='expired'",
                (gateway, now),
            )
            .fetchall()
        )
    changed = 0
    for row in rows:
        if db_expire_temporary_payment_link(str(row["token_hash"])):
            changed += 1
    return changed


def db_get_active_temporary_payment_links(gateway: str) -> list[dict[str, Any]]:
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Unknown payment gateway")
    now = _payment_utc_now().isoformat()
    with db_lock:
        rows = (
            get_db()
            .execute(
                """SELECT link_seq, gateway, status, claimed_user_id, payment_id,
                      created_at, expires_at, duration_minutes
               FROM temporary_payment_links
               WHERE gateway=? AND expires_at>? AND status IN ('active','claimed','submitted')
               ORDER BY link_seq""",
                (gateway, now),
            )
            .fetchall()
        )
        return [dict(row) for row in rows]


PAYMENT_LINK_HISTORY_STATUSES = {
    "all",
    "active",
    "claimed",
    "submitted",
    "expired",
    "approved",
    "rejected",
}


def db_count_payment_link_history(gateway: str, status: str = "all", search: str = "") -> int:
    if gateway not in PAYMENT_GATEWAYS or status not in PAYMENT_LINK_HISTORY_STATUSES:
        raise ValueError("Invalid payment-link history filter")
    clauses = ["gateway=?"]
    params: list[Any] = [gateway]
    if status != "all":
        clauses.append("status=?")
        params.append(status)
    term = str(search or "").strip()
    if term:
        if not term.isdigit():
            return 0
        number = int(term)
        clauses.append("(link_seq=? OR claimed_user_id=?)")
        params.extend([number, number])
    with db_lock:
        row = (
            get_db()
            .execute(
                "SELECT COUNT(*) FROM payment_link_history WHERE " + " AND ".join(clauses),
                params,
            )
            .fetchone()
        )
        return int(row[0])


def db_get_payment_link_history(
    gateway: str,
    status: str = "all",
    search: str = "",
    limit: int = 3,
    offset: int = 0,
) -> list[dict[str, Any]]:
    if gateway not in PAYMENT_GATEWAYS or status not in PAYMENT_LINK_HISTORY_STATUSES:
        raise ValueError("Invalid payment-link history filter")
    clauses = ["gateway=?"]
    params: list[Any] = [gateway]
    if status != "all":
        clauses.append("status=?")
        params.append(status)
    term = str(search or "").strip()
    if term:
        if not term.isdigit():
            return []
        number = int(term)
        clauses.append("(link_seq=? OR claimed_user_id=?)")
        params.extend([number, number])
    params.extend([max(1, min(int(limit), 10)), max(0, int(offset))])
    with db_lock:
        rows = (
            get_db()
            .execute(
                "SELECT * FROM payment_link_history WHERE "
                + " AND ".join(clauses)
                + " ORDER BY link_seq DESC LIMIT ? OFFSET ?",
                params,
            )
            .fetchall()
        )
        return [dict(row) for row in rows]


def db_get_payment_link_history_by_sequence(gateway: str, link_seq: int) -> dict[str, Any] | None:
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Invalid payment gateway")
    with db_lock:
        row = (
            get_db()
            .execute(
                "SELECT * FROM payment_link_history WHERE gateway=? AND link_seq=?",
                (gateway, int(link_seq)),
            )
            .fetchone()
        )
        return dict(row) if row else None


def db_get_payment_link_events(gateway: str, link_seq: int) -> list[dict[str, Any]]:
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Unknown payment gateway")
    with db_lock:
        rows = (
            get_db()
            .execute(
                """SELECT event,status,user_id,payment_id,created_at
               FROM payment_link_events WHERE gateway=? AND link_seq=? ORDER BY id""",
                (gateway, int(link_seq)),
            )
            .fetchall()
        )
        return [dict(row) for row in rows]


def db_get_temporary_payment_link_by_hash(token_hash: str) -> dict[str, Any] | None:
    with db_lock:
        row = (
            get_db()
            .execute("SELECT * FROM temporary_payment_links WHERE token_hash=?", (token_hash,))
            .fetchone()
        )
        return dict(row) if row else None


def db_set_payment_gateway_prices(gateway: str, price_syp: int = 0, price_usd: float = 0) -> None:
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Unknown payment gateway")
    if price_syp < 0 or price_usd < 0:
        raise ValueError("Prices cannot be negative")
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO payment_gateway_settings
               (gateway, price_syp, price_usd, updated_at) VALUES (?, ?, ?, ?)
               ON CONFLICT(gateway) DO UPDATE SET
                   price_syp=excluded.price_syp, price_usd=excluded.price_usd,
                   updated_at=excluded.updated_at""",
            (gateway, int(price_syp), float(price_usd), now),
        )
        conn.commit()


def db_get_variable_payment_details() -> dict[str, Any]:
    with db_lock:
        conn = get_db()
        conn.execute("INSERT OR IGNORE INTO variable_payment_details (id) VALUES (1)")
        conn.commit()
        row = conn.execute("SELECT * FROM variable_payment_details WHERE id=1").fetchone()
        result = dict(row)
        try:
            result["entities"] = json.loads(result.pop("entities_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            result["entities"] = []
        return result


def db_set_variable_payment_details(text: str, entities: list[dict[str, Any]]) -> None:
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO variable_payment_details (id, text, entities_json, updated_at)
               VALUES (1, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET text=excluded.text,
                   entities_json=excluded.entities_json, updated_at=excluded.updated_at""",
            (text, json.dumps(entities, ensure_ascii=False), now),
        )
        conn.commit()


def db_set_variable_payment_url(url: str) -> None:
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO variable_payment_details (id, url, updated_at)
               VALUES (1, ?, ?)
               ON CONFLICT(id) DO UPDATE SET url=excluded.url, updated_at=excluded.updated_at""",
            (url, now),
        )
        conn.commit()


def db_create_broadcast(
    admin_id: int,
    message: str,
    targets: list[int],
    delete_after_minutes: int = 0,
    source_chat_id: int | None = None,
    source_message_id: int | None = None,
) -> int:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            """
            INSERT INTO broadcast_log
                (admin_id, message, target, sent_count, fail_count,
                 created_at, targets_json, last_index, status,
                 delete_after_minutes, source_chat_id, source_message_id)
            VALUES (?, ?, 'all', 0, 0, ?, ?, 0, 'running', ?, ?, ?)
            """,
            (
                admin_id,
                message,
                now,
                json.dumps(targets),
                delete_after_minutes,
                source_chat_id,
                source_message_id,
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


def db_broadcast_progress(
    broadcast_id: int,
    last_index: int,
    sent_count: int,
    fail_count: int,
    blocked_count: int = 0,
) -> None:
    with db_lock:
        conn = get_db()
        conn.execute(
            "UPDATE broadcast_log SET last_index=?,sent_count=?,fail_count=?,blocked_count=? WHERE id=?",
            (last_index, sent_count, fail_count, blocked_count, broadcast_id),
        )
        conn.commit()


def db_finish_broadcast(broadcast_id: int) -> None:
    with db_lock:
        conn = get_db()
        conn.execute("UPDATE broadcast_log SET status='completed' WHERE id=?", (broadcast_id,))
        conn.commit()


def db_pending_broadcasts() -> list[sqlite3.Row]:
    with db_lock:
        return (
            get_db()
            .execute(
                "SELECT * FROM broadcast_log WHERE status IN ('running','pending') ORDER BY id"
            )
            .fetchall()
        )


def db_schedule_temp_message_deletion(
    chat_id: int,
    message_id: int,
    delete_at: str,
) -> None:
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            INSERT INTO temp_broadcast_deletions
                (chat_id, message_id, delete_at)
            VALUES (?, ?, ?)
            """,
            (chat_id, message_id, delete_at),
        )
        conn.commit()


def db_get_due_temp_message_deletions(
    now: str,
    limit: int = 200,
) -> list[sqlite3.Row]:
    with db_lock:
        return (
            get_db()
            .execute(
                """
            SELECT id, chat_id, message_id
            FROM temp_broadcast_deletions
            WHERE delete_at <= ?
            ORDER BY delete_at
            LIMIT ?
            """,
                (now, limit),
            )
            .fetchall()
        )


def db_remove_temp_message_deletion(task_id: int) -> None:
    with db_lock:
        conn = get_db()
        conn.execute(
            "DELETE FROM temp_broadcast_deletions WHERE id=?",
            (task_id,),
        )
        conn.commit()


def db_increment_temp_message_deletion_attempt(task_id: int) -> int:
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            UPDATE temp_broadcast_deletions
            SET attempts = attempts + 1
            WHERE id = ?
            """,
            (task_id,),
        )
        row = conn.execute(
            "SELECT attempts FROM temp_broadcast_deletions WHERE id = ?",
            (task_id,),
        ).fetchone()
        conn.commit()
        return int(row[0]) if row else 0


def db_mark_user_blocked(user_id: int) -> None:
    with db_lock:
        conn = get_db()
        conn.execute("UPDATE users SET is_blocked=1 WHERE user_id=?", (user_id,))
        conn.commit()


_BROADCAST_PAID_EXCLUSION_SQL = """
(
    EXISTS (
        SELECT 1
        FROM subscriptions AS s
        WHERE s.id = (
            SELECT MAX(s2.id)
            FROM subscriptions AS s2
            WHERE s2.user_id = u.user_id
        )
          AND upper(trim(COALESCE(s.plan, ''))) = 'VIP'
          AND lower(trim(COALESCE(s.status, ''))) = 'active'
          AND (
                COALESCE(s.is_permanent, 0) = 1
                OR (
                    trim(COALESCE(s.expires_at, '')) <> ''
                    AND s.expires_at > ?
                )
          )
    )
    OR (
        NOT EXISTS (
            SELECT 1
            FROM subscriptions AS sx
            WHERE sx.user_id = u.user_id
        )
        AND lower(trim(COALESCE(u.sub_status, ''))) = 'active'
        AND upper(trim(COALESCE(u.sub_type, ''))) = 'VIP'
    )
    OR (
        lower(trim(COALESCE(u.sub_status, ''))) = 'pending'
        AND upper(trim(COALESCE(u.sub_type, ''))) = 'VIP'
    )
    OR EXISTS (
        SELECT 1 FROM payments AS p
        WHERE p.user_id = u.user_id
          AND lower(trim(COALESCE(p.status, ''))) = 'partial'
    )
    OR EXISTS (
        SELECT 1 FROM offer_payments AS op
        WHERE op.user_id = u.user_id
          AND lower(trim(COALESCE(op.status, ''))) = 'partial'
    )
    OR EXISTS (
        SELECT 1 FROM payment_transactions AS pt
        WHERE pt.user_id = u.user_id
          AND lower(trim(COALESCE(pt.status, ''))) = 'partial'
    )
    OR EXISTS (
        SELECT 1 FROM subscription_payment_status AS ps
        WHERE ps.user_id = u.user_id
          AND COALESCE(ps.enabled, 0) = 1
          AND CAST(trim(COALESCE(ps.remaining_amount, '0')) AS REAL) > 0
    )
)
"""


def db_is_broadcast_target(user_id: int) -> bool:
    """Return whether a user may receive a new or in-progress broadcast."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        row = (
            get_db()
            .execute(
                f"""
            SELECT 1
            FROM users AS u
            WHERE u.user_id = ?
              AND COALESCE(u.is_blocked, 0) = 0
              AND COALESCE(u.is_banned, 0) = 0
              AND NOT EXISTS (
                  SELECT 1 FROM bot_bans AS b
                  WHERE b.user_id = u.user_id
              )
              AND NOT {_BROADCAST_PAID_EXCLUSION_SQL}
            LIMIT 1
            """,
                (int(user_id), now),
            )
            .fetchone()
        )
        return row is not None


def db_broadcast_targets() -> list[int]:
    """Return users eligible for a broadcast, excluding active and partial payers."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        rows = (
            get_db()
            .execute(
                f"""
            SELECT u.user_id
            FROM users AS u
            WHERE COALESCE(u.is_blocked, 0) = 0
              AND COALESCE(u.is_banned, 0) = 0
              AND NOT EXISTS (
                  SELECT 1 FROM bot_bans AS b
                  WHERE b.user_id = u.user_id
              )
              AND NOT {_BROADCAST_PAID_EXCLUSION_SQL}
            ORDER BY u.user_id
            """,
                (now,),
            )
            .fetchall()
        )
        return [int(row["user_id"]) for row in rows]


def db_get_payments(
    status: str = "pending",
    query: str = "",
    limit: int = 5,
    offset: int = 0,
) -> list[sqlite3.Row]:
    allowed_statuses = {"pending", "approved", "rejected", "all"}
    if status not in allowed_statuses:
        raise ValueError("Unsupported payment status filter")
    search = query.strip()[:100]
    search_pattern = f"{search}%"
    with db_lock:
        return (
            get_db()
            .execute(
                """
            SELECT p.*,
                   COALESCE(u.first_name, '') AS first_name,
                   COALESCE(u.last_name, '') AS last_name,
                   COALESCE(u.username, '') AS username,
                   COALESCE(p.reject_reason, '') AS reject_reason
            FROM payments AS p
            LEFT JOIN users AS u ON p.user_id = u.user_id
            WHERE (?='all' OR p.status=?)
              AND (
                  ?='' OR CAST(p.id AS TEXT) LIKE ?
                  OR CAST(p.user_id AS TEXT) LIKE ?
                  OR COALESCE(p.pay_code, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(p.pay_method, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(p.sub_type, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(u.username, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(u.first_name, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(u.last_name, '') LIKE ? COLLATE NOCASE
              )
            ORDER BY p.id DESC
            LIMIT ? OFFSET ?
            """,
                (status, status, search, *(search_pattern for _ in range(8)), limit, offset),
            )
            .fetchall()
        )


def db_count_payments(status: str = "pending", query: str = "") -> int:
    allowed_statuses = {"pending", "approved", "rejected", "all"}
    if status not in allowed_statuses:
        raise ValueError("Unsupported payment status filter")
    search = query.strip()[:100]
    search_pattern = f"{search}%"
    with db_lock:
        row = (
            get_db()
            .execute(
                """
            SELECT COUNT(*)
            FROM payments AS p
            LEFT JOIN users AS u ON p.user_id = u.user_id
            WHERE (?='all' OR p.status=?)
              AND (
                  ?='' OR CAST(p.id AS TEXT) LIKE ?
                  OR CAST(p.user_id AS TEXT) LIKE ?
                  OR COALESCE(p.pay_code, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(p.pay_method, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(p.sub_type, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(u.username, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(u.first_name, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(u.last_name, '') LIKE ? COLLATE NOCASE
              )
            """,
                (status, status, search, *(search_pattern for _ in range(8))),
            )
            .fetchone()
        )
        return int(row[0])


def db_get_pending_payments(
    limit: int = 5,
    offset: int = 0,
) -> list[sqlite3.Row]:
    """Keep the original pending-only query API for existing callers."""
    return db_get_payments(status="pending", limit=limit, offset=offset)


def db_count_pending_payments() -> int:
    with db_lock:
        row = get_db().execute("SELECT COUNT(*) FROM payments WHERE status = 'pending'").fetchone()
        return int(row[0])


def db_backup_to(destination: str | Path) -> None:
    """Create a consistent SQLite snapshot, including committed WAL contents."""
    with db_lock:
        source = get_db()
        target = sqlite3.connect(str(destination), timeout=30)
        try:
            source.backup(target)
        finally:
            target.close()


# Publisher feature storage. These tables do not share data with linked_channels.
def db_upsert_publisher_channel(
    chat_id: int,
    title: str,
    username: str,
    enabled: bool,
    can_post: bool,
    can_edit: bool,
) -> None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            INSERT INTO publisher_channels
                (chat_id, title, username, enabled, can_post, can_edit, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title=excluded.title, username=excluded.username,
                enabled=excluded.enabled, can_post=excluded.can_post,
                can_edit=excluded.can_edit, updated_at=excluded.updated_at
            """,
            (chat_id, title, username, int(enabled), int(can_post), int(can_edit), now),
        )
        conn.commit()


def db_get_publisher_channels() -> list[sqlite3.Row]:
    with db_lock:
        return (
            get_db()
            .execute("SELECT * FROM publisher_channels ORDER BY title COLLATE NOCASE, chat_id")
            .fetchall()
        )


def db_toggle_publisher_channel(chat_id: int) -> bool:
    with db_lock:
        conn = get_db()
        row = conn.execute(
            "SELECT enabled FROM publisher_channels WHERE chat_id=?", (chat_id,)
        ).fetchone()
        if row is None:
            raise KeyError(chat_id)
        enabled = 0 if bool(row[0]) else 1
        conn.execute(
            "UPDATE publisher_channels SET enabled=?, updated_at=? WHERE chat_id=?",
            (enabled, datetime.datetime.now(datetime.timezone.utc).isoformat(), chat_id),
        )
        conn.commit()
        return bool(enabled)


def db_get_publisher_templates() -> list[sqlite3.Row]:
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT c.*, COALESCE(t.enabled, 0) AS template_enabled,
                          COALESCE(t.reaction_keys_json, '[]') AS reaction_keys_json,
                          COALESCE(t.link_text, '') AS link_text,
                          COALESCE(t.link_url, '') AS link_url,
                          COALESCE(t.copy_text, '') AS copy_text,
                          COALESCE(t.copy_label, '') AS copy_label
                   FROM publisher_channels AS c
                   LEFT JOIN publisher_templates AS t ON t.chat_id=c.chat_id
                  ORDER BY c.title COLLATE NOCASE, c.chat_id"""
            )
            .fetchall()
        )


def db_get_publisher_template(chat_id: int) -> sqlite3.Row | None:
    with db_lock:
        return get_db().execute(
            """SELECT c.*, COALESCE(t.enabled, 0) AS template_enabled,
                      COALESCE(t.reaction_keys_json, '[]') AS reaction_keys_json,
                      COALESCE(t.link_text, '') AS link_text,
                      COALESCE(t.link_url, '') AS link_url,
                      COALESCE(t.copy_text, '') AS copy_text,
                      COALESCE(t.copy_label, '') AS copy_label
                 FROM publisher_channels AS c
                 LEFT JOIN publisher_templates AS t ON t.chat_id=c.chat_id
                WHERE c.chat_id=?""",
            (int(chat_id),),
        ).fetchone()


def db_set_publisher_template(
    chat_id: int,
    enabled: bool,
    reaction_keys_json: str,
    link_text: str,
    link_url: str,
    copy_text: str = "",
    copy_label: str = "",
) -> None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO publisher_templates
                   (chat_id, enabled, reaction_keys_json, link_text, link_url,
                    copy_text, copy_label, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET
                   enabled=excluded.enabled,
                   reaction_keys_json=excluded.reaction_keys_json,
                   link_text=excluded.link_text,
                   link_url=excluded.link_url,
                   copy_text=excluded.copy_text,
                   copy_label=excluded.copy_label,
                   updated_at=excluded.updated_at""",
            (int(chat_id), int(enabled), reaction_keys_json, link_text, link_url,
             copy_text, copy_label, now),
        )
        conn.commit()


def db_toggle_publisher_template(chat_id: int) -> bool:
    with db_lock:
        conn = get_db()
        row = conn.execute(
            "SELECT enabled FROM publisher_templates WHERE chat_id=?", (int(chat_id),)
        ).fetchone()
        enabled = not bool(row and row[0])
        conn.execute(
            """INSERT INTO publisher_templates(chat_id, enabled, updated_at)
               VALUES (?, ?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET
                   enabled=excluded.enabled, updated_at=excluded.updated_at""",
            (int(chat_id), int(enabled), datetime.datetime.now(datetime.timezone.utc).isoformat()),
        )
        conn.commit()
        return enabled


def db_get_managed_post(chat_id: int, message_id: int) -> sqlite3.Row | None:
    with db_lock:
        return (
            get_db()
            .execute(
                "SELECT * FROM managed_posts WHERE chat_id=? AND message_id=?",
                (chat_id, message_id),
            )
            .fetchone()
        )


def db_upsert_managed_post(
    chat_id: int,
    message_id: int,
    kind: str,
    text: str,
    caption: str,
    parse_mode: str,
    media_file_id: str,
    buttons_json: str,
    reactions_enabled: bool,
    reaction_keys_json: str = "[]",
) -> None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            INSERT INTO managed_posts
                (chat_id, message_id, kind, text, caption, parse_mode, media_file_id,
                 buttons_json, reactions_enabled, reaction_keys_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, message_id) DO UPDATE SET
                kind=excluded.kind, text=excluded.text, caption=excluded.caption,
                parse_mode=excluded.parse_mode, media_file_id=excluded.media_file_id,
                buttons_json=excluded.buttons_json,
                reactions_enabled=excluded.reactions_enabled,
                reaction_keys_json=excluded.reaction_keys_json, updated_at=excluded.updated_at
            """,
            (
                chat_id,
                message_id,
                kind,
                text,
                caption,
                parse_mode,
                media_file_id,
                buttons_json,
                int(reactions_enabled),
                reaction_keys_json,
                now,
                now,
            ),
        )
        conn.commit()


def db_set_post_reaction(
    chat_id: int,
    message_id: int,
    user_id: int,
    reaction: str,
) -> dict[str, int]:
    """Toggle/change one owner's reaction and return aggregate reaction counts."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        current = conn.execute(
            "SELECT reaction FROM post_reactions WHERE chat_id=? AND message_id=? AND user_id=?",
            (chat_id, message_id, user_id),
        ).fetchone()
        if current and current[0] == reaction:
            conn.execute(
                "DELETE FROM post_reactions WHERE chat_id=? AND message_id=? AND user_id=?",
                (chat_id, message_id, user_id),
            )
        else:
            conn.execute(
                """
                INSERT INTO post_reactions(chat_id, message_id, user_id, reaction, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, message_id, user_id) DO UPDATE SET
                    reaction=excluded.reaction, updated_at=excluded.updated_at
                """,
                (chat_id, message_id, user_id, reaction, now),
            )
        rows = conn.execute(
            "SELECT reaction, COUNT(*) FROM post_reactions WHERE chat_id=? AND message_id=? GROUP BY reaction",
            (chat_id, message_id),
        ).fetchall()
        conn.commit()
        return {str(row[0]): int(row[1]) for row in rows}


def db_get_post_reaction_counts(chat_id: int, message_id: int) -> dict[str, int]:
    with db_lock:
        rows = get_db().execute(
            "SELECT reaction, COUNT(*) FROM post_reactions WHERE chat_id=? AND message_id=? GROUP BY reaction",
            (int(chat_id), int(message_id)),
        ).fetchall()
        return {str(row[0]): int(row[1]) for row in rows}


def db_get_post_reaction_log(
    limit: int = 10,
    offset: int = 0,
    chat_id: int | None = None,
    message_id: int | None = None,
) -> tuple[list[sqlite3.Row], int]:
    """Return a page of recent post reactions with available Telegram profile data."""
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    where = (
        " WHERE r.chat_id=? AND r.message_id=?"
        if chat_id is not None and message_id is not None
        else ""
    )
    params = (int(chat_id), int(message_id)) if where else ()
    with db_lock:
        conn = get_db()
        total = int(
            conn.execute("SELECT COUNT(*) FROM post_reactions AS r" + where, params).fetchone()[0]
        )
        rows = conn.execute(
            """SELECT r.chat_id, r.message_id, r.user_id, r.reaction, r.updated_at,
                      COALESCE(u.first_name, '') AS first_name,
                      COALESCE(u.last_name, '') AS last_name,
                      COALESCE(u.username, '') AS username,
                      COALESCE(u.phone, '') AS phone,
                      COALESCE(c.title, '') AS channel_title
               FROM post_reactions AS r
               LEFT JOIN users AS u ON u.user_id = r.user_id
               LEFT JOIN publisher_channels AS c ON c.chat_id = r.chat_id""" + where + """
               ORDER BY r.updated_at DESC, r.chat_id, r.message_id
               LIMIT ? OFFSET ?""",
            (*params, limit, offset),
        ).fetchall()
        return rows, total


def db_save_channel_ban_report(
    report_id: str,
    admin_id: int,
    pages: list[str],
) -> None:
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            INSERT OR REPLACE INTO channel_ban_reports
                (report_id, admin_id, pages_json, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                report_id,
                admin_id,
                json.dumps(pages, ensure_ascii=False),
                datetime.datetime.now(datetime.timezone.utc).isoformat(),
            ),
        )
        conn.commit()


def db_get_channel_ban_report(
    report_id: str,
    admin_id: int,
) -> list[str] | None:
    with db_lock:
        row = (
            get_db()
            .execute(
                """
            SELECT pages_json
            FROM channel_ban_reports
            WHERE report_id=? AND admin_id=?
            """,
                (report_id, admin_id),
            )
            .fetchone()
        )

        if row is None:
            return None

        try:
            pages = json.loads(row["pages_json"])
        except (TypeError, json.JSONDecodeError):
            logger.exception(
                "Invalid saved channel-ban report report_id=%s",
                report_id,
            )
            return None

        return pages if isinstance(pages, list) else None


SUPPORT_TICKET_OPEN_STATUSES = {"waiting_admin", "waiting_user"}


def db_create_support_ticket_with_message(
    user_id: int,
    username: str,
    first_name: str,
    message: str,
) -> tuple[int, bool]:
    """Create one open ticket per user, or append to their existing open ticket."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = conn.execute(
                "SELECT id FROM support_tickets WHERE user_id=? AND status!='closed'",
                (user_id,),
            ).fetchone()
            if current:
                ticket_id = int(current["id"])
                created = False
                conn.execute(
                    "UPDATE support_tickets SET username=?,first_name=?,status='waiting_admin',updated_at=? "
                    "WHERE id=?",
                    (username or "", first_name or "", now, ticket_id),
                )
            else:
                cursor = conn.execute(
                    """INSERT INTO support_tickets
                       (user_id,username,first_name,status,created_at,updated_at)
                       VALUES (?,?,?,'waiting_admin',?,?)""",
                    (user_id, username or "", first_name or "", now, now),
                )
                ticket_id = int(cursor.lastrowid)
                created = True
            conn.execute(
                """INSERT INTO support_ticket_messages
                   (ticket_id,sender_id,sender_role,message,created_at)
                   VALUES (?,?,'user',?,?)""",
                (ticket_id, user_id, message, now),
            )
            conn.commit()
            return ticket_id, created
        except Exception:
            conn.rollback()
            raise


def db_get_open_support_ticket(user_id: int) -> sqlite3.Row | None:
    with db_lock:
        return (
            get_db()
            .execute(
                "SELECT * FROM support_tickets WHERE user_id=? AND status!='closed' ORDER BY id DESC LIMIT 1",
                (user_id,),
            )
            .fetchone()
        )


def db_get_support_ticket(ticket_id: int) -> sqlite3.Row | None:
    with db_lock:
        return get_db().execute("SELECT * FROM support_tickets WHERE id=?", (ticket_id,)).fetchone()


def db_list_user_support_tickets(
    user_id: int,
    limit: int = 5,
    offset: int = 0,
) -> list[sqlite3.Row]:
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT * FROM support_tickets WHERE user_id=?
               ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?""",
                (user_id, limit, offset),
            )
            .fetchall()
        )


def db_count_user_support_tickets(user_id: int) -> int:
    with db_lock:
        row = (
            get_db()
            .execute("SELECT COUNT(*) FROM support_tickets WHERE user_id=?", (user_id,))
            .fetchone()
        )
        return int(row[0])


def db_list_support_tickets(
    scope: str = "open",
    query: str = "",
    limit: int = 5,
    offset: int = 0,
) -> list[sqlite3.Row]:
    if scope not in {"open", "closed", "all"}:
        raise ValueError("Unsupported support-ticket scope")
    search = query.strip()[:100]
    pattern = f"%{search}%"
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT * FROM support_tickets
               WHERE (?='all' OR (?='open' AND status!='closed') OR (?='closed' AND status='closed'))
                 AND (?='' OR CAST(id AS TEXT) LIKE ? OR CAST(user_id AS TEXT) LIKE ?
                      OR username LIKE ? COLLATE NOCASE OR first_name LIKE ? COLLATE NOCASE)
               ORDER BY CASE WHEN status='closed' THEN 1 ELSE 0 END,
                        updated_at DESC,id DESC LIMIT ? OFFSET ?""",
                (scope, scope, scope, search, *(pattern for _ in range(4)), limit, offset),
            )
            .fetchall()
        )


def db_count_support_tickets(scope: str = "open", query: str = "") -> int:
    if scope not in {"open", "closed", "all"}:
        raise ValueError("Unsupported support-ticket scope")
    search = query.strip()[:100]
    pattern = f"%{search}%"
    with db_lock:
        row = (
            get_db()
            .execute(
                """SELECT COUNT(*) FROM support_tickets
               WHERE (?='all' OR (?='open' AND status!='closed') OR (?='closed' AND status='closed'))
                 AND (?='' OR CAST(id AS TEXT) LIKE ? OR CAST(user_id AS TEXT) LIKE ?
                      OR username LIKE ? COLLATE NOCASE OR first_name LIKE ? COLLATE NOCASE)""",
                (scope, scope, scope, search, *(pattern for _ in range(4))),
            )
            .fetchone()
        )
        return int(row[0])


def db_get_support_ticket_messages(ticket_id: int) -> list[sqlite3.Row]:
    with db_lock:
        return (
            get_db()
            .execute(
                "SELECT * FROM support_ticket_messages WHERE ticket_id=? ORDER BY id",
                (ticket_id,),
            )
            .fetchall()
        )


def db_add_support_ticket_message(
    ticket_id: int,
    sender_id: int,
    sender_role: str,
    message: str,
) -> bool:
    if sender_role not in {"user", "admin"}:
        raise ValueError("Unsupported support-ticket sender role")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            ticket = conn.execute(
                "SELECT user_id,status FROM support_tickets WHERE id=?", (ticket_id,)
            ).fetchone()
            if ticket is None or ticket["status"] == "closed":
                conn.rollback()
                return False
            if sender_role == "user" and int(ticket["user_id"]) != int(sender_id):
                conn.rollback()
                return False
            next_status = "waiting_admin" if sender_role == "user" else "waiting_user"
            conn.execute(
                """INSERT INTO support_ticket_messages
                   (ticket_id,sender_id,sender_role,message,created_at)
                   VALUES (?,?,?,?,?)""",
                (ticket_id, sender_id, sender_role, message, now),
            )
            conn.execute(
                "UPDATE support_tickets SET status=?,updated_at=? WHERE id=?",
                (next_status, now, ticket_id),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def db_close_support_ticket(
    ticket_id: int,
    actor_id: int,
    actor_role: str,
) -> bool:
    if actor_role not in {"user", "admin"}:
        raise ValueError("Unsupported support-ticket actor role")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            ticket = conn.execute(
                "SELECT user_id,status FROM support_tickets WHERE id=?", (ticket_id,)
            ).fetchone()
            if ticket is None or ticket["status"] == "closed":
                conn.rollback()
                return False
            if actor_role == "user" and int(ticket["user_id"]) != int(actor_id):
                conn.rollback()
                return False
            conn.execute(
                """UPDATE support_tickets
                   SET status='closed',updated_at=?,closed_at=?,closed_by=?,closed_by_role=?
                   WHERE id=? AND status!='closed'""",
                (now, now, actor_id, actor_role, ticket_id),
            )
            actor_label = "المستخدم" if actor_role == "user" else "الإدارة"
            conn.execute(
                """INSERT INTO support_ticket_messages
                   (ticket_id,sender_id,sender_role,message,created_at)
                   VALUES (?,?,'system',?,?)""",
                (ticket_id, actor_id, f"أُغلقت المذكرة بواسطة {actor_label}.", now),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


# Persistent support conversations. The older support_tickets tables above are retained
# only as a migration source so existing records are merged without loss.
def db_get_or_create_support_conversation(
    user_id: int,
    username: str = "",
    first_name: str = "",
) -> sqlite3.Row:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO support_conversations
               (user_id,username,first_name,created_at,updated_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
                 username=CASE WHEN excluded.username!='' THEN excluded.username ELSE support_conversations.username END,
                 first_name=CASE WHEN excluded.first_name!='' THEN excluded.first_name ELSE support_conversations.first_name END""",
            (user_id, username or "", first_name or "", now, now),
        )
        conn.commit()
        return conn.execute(
            "SELECT * FROM support_conversations WHERE user_id=?", (user_id,)
        ).fetchone()


def db_get_support_conversation(conversation_id: int) -> sqlite3.Row | None:
    with db_lock:
        return (
            get_db()
            .execute("SELECT * FROM support_conversations WHERE id=?", (conversation_id,))
            .fetchone()
        )


def db_get_user_support_conversation(user_id: int) -> sqlite3.Row | None:
    with db_lock:
        return (
            get_db()
            .execute("SELECT * FROM support_conversations WHERE user_id=?", (user_id,))
            .fetchone()
        )


def db_add_support_conversation_message(
    conversation_id: int,
    sender_id: int,
    sender_role: str,
    message: str,
) -> bool:
    if sender_role not in {"user", "admin"}:
        raise ValueError("Unsupported support-conversation sender role")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conversation = conn.execute(
                "SELECT user_id FROM support_conversations WHERE id=?",
                (conversation_id,),
            ).fetchone()
            if conversation is None:
                conn.rollback()
                return False
            if sender_role == "user" and int(conversation["user_id"]) != int(sender_id):
                conn.rollback()
                return False
            conn.execute(
                """INSERT INTO support_conversation_messages
                   (conversation_id,sender_id,sender_role,message,created_at)
                   VALUES (?,?,?,?,?)""",
                (conversation_id, sender_id, sender_role, message, now),
            )
            conn.execute(
                "UPDATE support_conversations SET updated_at=? WHERE id=?",
                (now, conversation_id),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def db_get_support_conversation_messages(conversation_id: int) -> list[sqlite3.Row]:
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT * FROM support_conversation_messages
               WHERE conversation_id=? ORDER BY id""",
                (conversation_id,),
            )
            .fetchall()
        )


def db_get_support_conversation_message_page(
    conversation_id: int, page: int = -1, chunk_chars: int = 500
) -> tuple[sqlite3.Row | None, int, int, int]:
    """Fetch one bounded transcript chunk: message, page index, chunk index, page count."""
    chunk_chars = max(100, int(chunk_chars))
    with db_lock:
        conn = get_db()
        count_row = conn.execute(
            """SELECT COALESCE(SUM(MAX(1,(length(message)+?-1)/?)),0)
               FROM support_conversation_messages WHERE conversation_id=?""",
            (chunk_chars, chunk_chars, conversation_id),
        ).fetchone()
        page_count = max(1, int(count_row[0] or 0))
        if page < 0:
            page = page_count - 1
        page = max(0, min(int(page), page_count - 1))
        row = conn.execute(
            """WITH chunks AS (
                   SELECT id, MAX(1,(length(message)+?-1)/?) AS chunk_count
                   FROM support_conversation_messages WHERE conversation_id=?
               ), ranges AS (
                   SELECT id, chunk_count,
                          SUM(chunk_count) OVER (ORDER BY id) AS page_end,
                          COALESCE(SUM(chunk_count) OVER (
                              ORDER BY id ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                          ),0) AS page_start
                   FROM chunks
               )
               SELECT id, page_start FROM ranges WHERE page_end>? ORDER BY id LIMIT 1""",
            (chunk_chars, chunk_chars, conversation_id, page),
        ).fetchone()
        if row is None:
            return None, page, 0, page_count
        message = conn.execute(
            "SELECT * FROM support_conversation_messages WHERE id=?", (int(row["id"]),)
        ).fetchone()
        return message, page, page - int(row["page_start"]), page_count


def db_count_support_conversations(query: str = "") -> int:
    search = query.strip()[:100]
    pattern = f"{search}%"
    with db_lock:
        row = (
            get_db()
            .execute(
                """SELECT COUNT(*) FROM support_conversations
               WHERE ?='' OR CAST(user_id AS TEXT) LIKE ?
                 OR username LIKE ? COLLATE NOCASE OR first_name LIKE ? COLLATE NOCASE""",
                (search, pattern, pattern, pattern),
            )
            .fetchone()
        )
        return int(row[0])


def db_list_support_conversations(
    query: str = "",
    limit: int = 6,
    offset: int = 0,
) -> list[sqlite3.Row]:
    search = query.strip()[:100]
    pattern = f"{search}%"
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT c.*,
                      COALESCE((SELECT sender_role FROM support_conversation_messages m
                                WHERE m.conversation_id=c.id ORDER BY m.id DESC LIMIT 1),'none') AS last_sender_role,
                      COALESCE((SELECT message FROM support_conversation_messages m
                                WHERE m.conversation_id=c.id ORDER BY m.id DESC LIMIT 1),'') AS last_message
               FROM support_conversations c
               WHERE ?='' OR CAST(c.user_id AS TEXT) LIKE ?
                 OR c.username LIKE ? COLLATE NOCASE OR c.first_name LIKE ? COLLATE NOCASE
               ORDER BY c.updated_at DESC,c.id DESC LIMIT ? OFFSET ?""",
                (search, pattern, pattern, pattern, limit, offset),
            )
            .fetchall()
        )


def db_set_support_conversation_view(
    conversation_id: int,
    viewer_role: str,
    viewer_id: int,
    chat_id: int,
    message_id: int,
    input_mode: bool = False,
) -> None:
    if viewer_role not in {"user", "admin"}:
        raise ValueError("Unsupported support-conversation viewer role")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            "DELETE FROM support_conversation_views WHERE viewer_role=? AND viewer_id=? AND conversation_id<>?",
            (viewer_role, viewer_id, conversation_id),
        )
        conn.execute(
            "UPDATE support_conversation_views SET input_mode=0 WHERE viewer_role=? AND viewer_id=?",
            (viewer_role, viewer_id),
        )
        conn.execute(
            """INSERT INTO support_conversation_views
               (conversation_id,viewer_role,viewer_id,chat_id,message_id,input_mode,updated_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(conversation_id,viewer_role,viewer_id) DO UPDATE SET
                 chat_id=excluded.chat_id,message_id=excluded.message_id,
                 input_mode=excluded.input_mode,updated_at=excluded.updated_at""",
            (conversation_id, viewer_role, viewer_id, chat_id, message_id, int(input_mode), now),
        )
        conn.commit()


def db_clear_support_input_mode(viewer_role: str, viewer_id: int) -> None:
    if viewer_role not in {"user", "admin"}:
        return
    with db_lock:
        conn = get_db()
        conn.execute(
            "UPDATE support_conversation_views SET input_mode=0 WHERE viewer_role=? AND viewer_id=?",
            (viewer_role, viewer_id),
        )
        conn.commit()


def db_get_pending_support_input(viewer_role: str, viewer_id: int) -> sqlite3.Row | None:
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT c.*,v.chat_id AS view_chat_id,v.message_id AS view_message_id
               FROM support_conversation_views v
               JOIN support_conversations c ON c.id=v.conversation_id
               WHERE v.viewer_role=? AND v.viewer_id=? AND v.input_mode=1
               ORDER BY v.updated_at DESC LIMIT 1""",
                (viewer_role, viewer_id),
            )
            .fetchone()
        )


def db_get_support_conversation_view(
    conversation_id: int,
    viewer_role: str,
    viewer_id: int,
) -> sqlite3.Row | None:
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT * FROM support_conversation_views
               WHERE conversation_id=? AND viewer_role=? AND viewer_id=?""",
                (conversation_id, viewer_role, viewer_id),
            )
            .fetchone()
        )


def db_list_support_conversation_views(
    conversation_id: int,
    viewer_role: str,
) -> list[sqlite3.Row]:
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT * FROM support_conversation_views
               WHERE conversation_id=? AND viewer_role=? ORDER BY viewer_id""",
                (conversation_id, viewer_role),
            )
            .fetchall()
        )


def db_get_support_conversation_notification(
    conversation_id: int,
    recipient_role: str,
    recipient_id: int,
) -> sqlite3.Row | None:
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT * FROM support_conversation_notifications
               WHERE conversation_id=? AND recipient_role=? AND recipient_id=?""",
                (conversation_id, recipient_role, recipient_id),
            )
            .fetchone()
        )


def db_list_support_conversation_notifications(
    conversation_id: int,
    recipient_role: str,
) -> list[sqlite3.Row]:
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT * FROM support_conversation_notifications
               WHERE conversation_id=? AND recipient_role=? ORDER BY recipient_id""",
                (conversation_id, recipient_role),
            )
            .fetchall()
        )


def db_count_admin_support_notifications() -> int:
    with db_lock:
        return int(
            get_db()
            .execute(
                "SELECT COUNT(*) FROM support_conversation_notifications WHERE recipient_role='admin'"
            )
            .fetchone()[0]
        )


def db_set_support_conversation_notification(
    conversation_id: int,
    recipient_role: str,
    recipient_id: int,
    sender_role: str,
    chat_id: int,
    message_id: int,
    message_count: int,
) -> None:
    if recipient_role not in {"user", "admin"} or sender_role not in {"user", "admin"}:
        raise ValueError("Unsupported support-conversation notification role")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO support_conversation_notifications
               (conversation_id,recipient_role,recipient_id,sender_role,chat_id,message_id,message_count,updated_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(conversation_id,recipient_role,recipient_id) DO UPDATE SET
                 sender_role=excluded.sender_role,chat_id=excluded.chat_id,
                 message_id=excluded.message_id,message_count=excluded.message_count,
                 updated_at=excluded.updated_at""",
            (
                conversation_id,
                recipient_role,
                recipient_id,
                sender_role,
                chat_id,
                message_id,
                max(1, int(message_count)),
                now,
            ),
        )
        conn.commit()


def db_delete_support_conversation_notification(
    conversation_id: int,
    recipient_role: str,
    recipient_id: int | None = None,
) -> None:
    if recipient_role not in {"user", "admin"}:
        return
    with db_lock:
        conn = get_db()
        if recipient_id is None:
            conn.execute(
                "DELETE FROM support_conversation_notifications WHERE conversation_id=? AND recipient_role=?",
                (conversation_id, recipient_role),
            )
        else:
            conn.execute(
                """DELETE FROM support_conversation_notifications
                   WHERE conversation_id=? AND recipient_role=? AND recipient_id=?""",
                (conversation_id, recipient_role, recipient_id),
            )
        conn.commit()


# Limited-use offers and offer-only payment records. These remain separate from
# the standard payment gateway settings, temporary payment links, and payments queue.
OFFER_PAYMENT_METHODS = {"sham_usd", "sham_syp", "usdt", "visa"}
OFFER_PAYMENT_ACTIVE_STATUSES = {
    "awaiting_txid",
    "awaiting_admin_link",
    "awaiting_external_payment",
}


def db_create_offer(
    token_hash: str,
    title: str,
    capacity: int,
    expires_at: datetime.datetime | str,
    payment_settings: dict[str, dict[str, str]],
    created_by: int | None = None,
    description: str = "",
    link_token: str | None = None,
) -> tuple[int, str]:
    if not token_hash or not title.strip():
        raise ValueError("Offer token and title are required")
    if (
        link_token is not None
        and hashlib.sha256(link_token.encode("utf-8")).hexdigest() != token_hash
    ):
        raise ValueError("Offer link token does not match its hash")
    if not 1 <= int(capacity) <= 10000:
        raise ValueError("Offer capacity must be between 1 and 10000")
    if isinstance(expires_at, str):
        try:
            expires = datetime.datetime.fromisoformat(expires_at)
        except ValueError as exc:
            raise ValueError("Offer expiry must be a valid ISO date and time") from exc
    elif isinstance(expires_at, datetime.datetime):
        expires = expires_at
    else:
        raise ValueError("Offer expiry must be a datetime or ISO date and time")
    if expires.tzinfo is None:
        raise ValueError("Offer expiry must include a timezone")
    now = datetime.datetime.now(datetime.timezone.utc)
    expires = expires.astimezone(datetime.timezone.utc)
    remaining_seconds = (expires - now).total_seconds()
    if not 0 < remaining_seconds <= 10080 * 60:
        raise ValueError("Offer expiry must be within the next 10080 minutes")
    # Keep the legacy duration field populated, but new offers expire at this
    # shared deadline rather than starting a separate timer for each user.
    duration_minutes = max(1, int((remaining_seconds + 59) // 60))
    description = str(description or "").strip()
    if len(description) > 500:
        raise ValueError("Offer description must be at most 500 characters")
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            """INSERT INTO offers
               (token_hash,title,capacity,duration_minutes,payment_settings_json,created_at,expires_at,expiration_mode,status,created_by,description)
               VALUES (?,?,?,?,?,?,?,'global','active',?,?)""",
            (
                token_hash,
                title.strip()[:120],
                int(capacity),
                int(duration_minutes),
                json.dumps(payment_settings, ensure_ascii=False),
                now.isoformat(),
                expires.isoformat(),
                created_by,
                description,
            ),
        )
        offer_id = int(cursor.lastrowid)
        if link_token is not None:
            conn.execute(
                """INSERT INTO offer_links
                   (offer_id,token_hash,token_value,is_current,created_at)
                   VALUES (?,?,?,1,?)""",
                (offer_id, token_hash, link_token, now.isoformat()),
            )
        conn.commit()
        return offer_id, expires.isoformat()


def db_get_offer(offer_id: int) -> dict[str, Any] | None:
    with db_lock:
        row = (
            get_db()
            .execute(
                """SELECT o.*,
                      (SELECT COUNT(*) FROM offers AS older
                       WHERE older.created_at < o.created_at
                          OR (older.created_at = o.created_at AND older.id <= o.id)) AS display_number,
                      (SELECT COUNT(*) FROM offer_claims c WHERE c.offer_id=o.id) AS claimed_count
               FROM offers o WHERE o.id=?""",
                (int(offer_id),),
            )
            .fetchone()
        )
        return dict(row) if row else None


def db_get_offer_by_token(token_hash: str) -> dict[str, Any] | None:
    with db_lock:
        conn = get_db()
        row = conn.execute("SELECT * FROM offers WHERE token_hash=?", (token_hash,)).fetchone()
        if row is None:
            row = conn.execute(
                """SELECT o.* FROM offers o JOIN offer_links l ON l.offer_id=o.id
                   WHERE l.token_hash=? ORDER BY l.id DESC LIMIT 1""",
                (token_hash,),
            ).fetchone()
        return dict(row) if row else None


def db_get_current_offer_link(offer_id: int) -> dict[str, Any] | None:
    with db_lock:
        row = (
            get_db()
            .execute(
                """SELECT token_hash,token_value,created_at FROM offer_links
               WHERE offer_id=? AND is_current=1 AND token_value<>''
               ORDER BY id DESC LIMIT 1""",
                (int(offer_id),),
            )
            .fetchone()
        )
        return dict(row) if row else None


def db_get_or_create_offer_link(
    offer_id: int,
    token_hash: str,
    token_value: str,
    force_new: bool = False,
) -> dict[str, Any] | None:
    if not token_hash or not token_value:
        return None
    if hashlib.sha256(token_value.encode("utf-8")).hexdigest() != token_hash:
        raise ValueError("Offer link token does not match its hash")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM offers WHERE id=?", (int(offer_id),)).fetchone():
                conn.rollback()
                return None
            current = conn.execute(
                """SELECT token_hash,token_value,created_at FROM offer_links
                   WHERE offer_id=? AND is_current=1 AND token_value<>''
                   ORDER BY id DESC LIMIT 1""",
                (int(offer_id),),
            ).fetchone()
            if current and not force_new:
                conn.commit()
                return dict(current)
            conn.execute("UPDATE offer_links SET is_current=0 WHERE offer_id=?", (int(offer_id),))
            cursor = conn.execute(
                """INSERT OR IGNORE INTO offer_links
                   (offer_id,token_hash,token_value,is_current,created_at)
                   VALUES (?,?,?,1,?)""",
                (int(offer_id), token_hash, token_value, now),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return None
            row = conn.execute(
                """SELECT token_hash,token_value,created_at FROM offer_links
                   WHERE offer_id=? AND is_current=1 ORDER BY id DESC LIMIT 1""",
                (int(offer_id),),
            ).fetchone()
            conn.commit()
            return dict(row) if row else None
        except Exception:
            conn.rollback()
            raise


def db_list_offers(limit: int = 6, offset: int = 0) -> list[sqlite3.Row]:
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT o.*,
                      (SELECT COUNT(*) FROM offers AS older
                       WHERE older.created_at < o.created_at
                          OR (older.created_at = o.created_at AND older.id <= o.id)) AS display_number,
                      (SELECT COUNT(*) FROM offer_claims c WHERE c.offer_id=o.id) AS claimed_count
               FROM offers o ORDER BY o.created_at DESC,o.id DESC LIMIT ? OFFSET ?""",
                (max(1, int(limit)), max(0, int(offset))),
            )
            .fetchall()
        )


def db_count_offers() -> int:
    with db_lock:
        return int(get_db().execute("SELECT COUNT(*) FROM offers").fetchone()[0])


def db_delete_offers(offer_ids: list[int], actor_id: int) -> int:
    """Permanently delete selected offers and their dependent records atomically.

    Internal offer IDs remain stable for surviving records; the admin-facing
    display numbers are calculated from creation order and close up automatically.
    """
    selected = sorted({int(offer_id) for offer_id in offer_ids if int(offer_id) > 0})
    if not selected:
        return 0

    chunk_size = 400
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing: list[int] = []
            for start in range(0, len(selected), chunk_size):
                chunk = selected[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                existing.extend(
                    int(row[0])
                    for row in conn.execute(
                        f"SELECT id FROM offers WHERE id IN ({placeholders})", chunk
                    ).fetchall()
                )
            if not existing:
                conn.rollback()
                return 0

            payment_ids: list[int] = []
            for start in range(0, len(existing), chunk_size):
                chunk = existing[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                payment_ids.extend(
                    int(row[0])
                    for row in conn.execute(
                        f"SELECT id FROM offer_payments WHERE offer_id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                )
            for start in range(0, len(payment_ids), chunk_size):
                chunk = payment_ids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM payment_transactions WHERE source_type='offer_payment' "
                    f"AND source_id IN ({placeholders})",
                    chunk,
                )
            deleted = 0
            for start in range(0, len(existing), chunk_size):
                chunk = existing[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                cursor = conn.execute(f"DELETE FROM offers WHERE id IN ({placeholders})", chunk)
                deleted += cursor.rowcount
            db_record_admin_audit_locked(
                conn,
                int(actor_id),
                "offers_deleted",
                "offer",
                ",".join(str(offer_id) for offer_id in existing),
                {
                    "offer_ids_sample": existing[:100],
                    "count": deleted,
                    "additional_ids": max(0, len(existing) - 100),
                },
            )
            conn.commit()
            return deleted
        except Exception:
            conn.rollback()
            raise


def db_set_offer_status(offer_id: int, status: str) -> bool:
    if status not in {"active", "closed"}:
        raise ValueError("Unsupported offer status")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        if status == "closed":
            cursor = conn.execute(
                "UPDATE offers SET status='closed' WHERE id=? AND status IN ('active','sold_out')",
                (int(offer_id),),
            )
        else:
            cursor = conn.execute(
                """UPDATE offers SET status='active' WHERE id=? AND status='closed'
                   AND (expiration_mode='per_user' OR expires_at>?)""",
                (int(offer_id), now),
            )
        conn.commit()
        return cursor.rowcount == 1


def db_update_offer_expiry(offer_id: int, expires_at: datetime.datetime | str) -> bool:
    if isinstance(expires_at, str):
        try:
            deadline = datetime.datetime.fromisoformat(expires_at)
        except ValueError as exc:
            raise ValueError("Offer expiry must be a valid ISO date and time") from exc
    elif isinstance(expires_at, datetime.datetime):
        deadline = expires_at
    else:
        raise ValueError("Offer expiry must be a datetime or ISO date and time")
    if deadline.tzinfo is None:
        raise ValueError("Offer expiry must include a timezone")
    now = datetime.datetime.now(datetime.timezone.utc)
    deadline = deadline.astimezone(datetime.timezone.utc)
    remaining_seconds = (deadline - now).total_seconds()
    if not 0 < remaining_seconds <= 10080 * 60:
        raise ValueError("Offer expiry must be within the next 10080 minutes")
    duration_minutes = max(1, int((remaining_seconds + 59) // 60))
    deadline_text = deadline.isoformat()
    now_text = now.isoformat()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            offer = conn.execute(
                "SELECT status FROM offers WHERE id=?", (int(offer_id),)
            ).fetchone()
            if offer is None:
                conn.rollback()
                return False
            reopened = "active" if offer["status"] == "expired" else offer["status"]
            conn.execute(
                """UPDATE offers SET expires_at=?,duration_minutes=?,expiration_mode='global',status=?
                   WHERE id=?""",
                (deadline_text, duration_minutes, reopened, int(offer_id)),
            )
            conn.execute(
                """UPDATE offer_claims SET expires_at=?,
                       status=CASE WHEN status='expired' THEN 'open' ELSE status END,
                       expiration_notice_sent=0
                   WHERE offer_id=? AND status<>'approved'""",
                (deadline_text, int(offer_id)),
            )
            conn.execute(
                """UPDATE offer_payments SET expires_at=?,updated_at=? WHERE offer_id=?
                   AND status IN ('awaiting_txid','awaiting_admin_link','awaiting_external_payment','partial')""",
                (deadline_text, now_text, int(offer_id)),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def db_claim_offer(
    token_hash: str, user_id: int
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
    """Atomically reserve one unique user slot and start that user's offer timer."""
    now = datetime.datetime.now(datetime.timezone.utc)
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM offers WHERE token_hash=?", (token_hash,)).fetchone()
            if row is None:
                row = conn.execute(
                    """SELECT o.* FROM offers o JOIN offer_links l ON l.offer_id=o.id
                       WHERE l.token_hash=? ORDER BY l.id DESC LIMIT 1""",
                    (token_hash,),
                ).fetchone()
            if row is None:
                conn.commit()
                return None, None, "missing"
            offer = dict(row)
            expires = datetime.datetime.fromisoformat(offer["expires_at"])
            if offer["status"] == "closed":
                conn.commit()
                return offer, None, "closed"
            if offer["status"] == "expired" or (
                offer.get("expiration_mode", "global") != "per_user" and expires <= now
            ):
                conn.execute(
                    "UPDATE offers SET status='expired' WHERE id=? AND status IN ('active','sold_out')",
                    (offer["id"],),
                )
                conn.commit()
                offer["status"] = "expired"
                return offer, None, "expired"
            existing = conn.execute(
                "SELECT * FROM offer_claims WHERE offer_id=? AND user_id=?",
                (offer["id"], int(user_id)),
            ).fetchone()
            if existing:
                conn.commit()
                return offer, dict(existing), "existing"
            if offer["status"] == "sold_out":
                conn.commit()
                return offer, None, "sold_out"
            conn.execute(
                "UPDATE offer_claims SET status='expired' WHERE offer_id=? AND status NOT IN ('approved','expired','rejected','cancelled') AND expires_at<=?",
                (offer["id"], now.isoformat()),
            )
            used = int(
                conn.execute(
                    "SELECT COUNT(*) FROM offer_claims WHERE offer_id=? AND status IN ('open','awaiting_txid','awaiting_admin_link','awaiting_external_payment','pending','approved') AND expires_at>?",
                    (offer["id"], now.isoformat()),
                ).fetchone()[0]
            )
            if used >= int(offer["capacity"]):
                conn.execute("UPDATE offers SET status='sold_out' WHERE id=?", (offer["id"],))
                conn.commit()
                offer["status"] = "sold_out"
                return offer, None, "sold_out"
            claim_expires = (
                now + datetime.timedelta(minutes=int(offer["duration_minutes"]))
                if offer.get("expiration_mode") == "per_user"
                else expires
            )
            cursor = conn.execute(
                "INSERT INTO offer_claims(offer_id,user_id,claimed_at,expires_at,status) VALUES (?,?,?,?, 'open')",
                (offer["id"], int(user_id), now.isoformat(), claim_expires.isoformat()),
            )
            claim = conn.execute(
                "SELECT * FROM offer_claims WHERE id=?", (cursor.lastrowid,)
            ).fetchone()
            new_used = used + 1
            if new_used >= int(offer["capacity"]):
                conn.execute("UPDATE offers SET status='sold_out' WHERE id=?", (offer["id"],))
                offer["status"] = "sold_out"
            conn.commit()
            return offer, dict(claim), "claimed"
        except Exception:
            conn.rollback()
            raise


def db_get_offer_claim(claim_id: int, user_id: int | None = None) -> dict[str, Any] | None:
    query = """SELECT c.*,o.title,o.capacity,o.duration_minutes,o.expires_at AS offer_expires_at,
                      COALESCE(NULLIF(c.expires_at,''),o.expires_at) AS claim_expires_at,
                      o.expiration_mode,
                      o.status AS offer_status,o.payment_settings_json,o.token_hash,o.description
               FROM offer_claims c JOIN offers o ON o.id=c.offer_id WHERE c.id=?"""
    args: tuple[Any, ...] = (int(claim_id),)
    if user_id is not None:
        query += " AND c.user_id=?"
        args += (int(user_id),)
    with db_lock:
        row = get_db().execute(query, args).fetchone()
        return dict(row) if row else None


def db_set_offer_claim_view(claim_id: int, user_id: int, chat_id: int, message_id: int) -> bool:
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            "UPDATE offer_claims SET view_chat_id=?,view_message_id=? WHERE id=? AND user_id=?",
            (int(chat_id), int(message_id), int(claim_id), int(user_id)),
        )
        conn.commit()
        return cursor.rowcount == 1


def db_clear_offer_claim_view(claim_id: int, user_id: int) -> bool:
    """Clear the Telegram message reference after the offer card is deleted."""
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            "UPDATE offer_claims SET view_chat_id=NULL,view_message_id=NULL WHERE id=? AND user_id=?",
            (int(claim_id), int(user_id)),
        )
        conn.commit()
        return cursor.rowcount == 1


def db_get_offer_payment_settings(method: str) -> dict[str, str]:
    if method not in OFFER_PAYMENT_METHODS:
        raise ValueError("Unknown offer payment method")
    with db_lock:
        conn = get_db()
        conn.execute("INSERT OR IGNORE INTO offer_payment_settings(method) VALUES (?)", (method,))
        conn.commit()
        row = conn.execute(
            "SELECT * FROM offer_payment_settings WHERE method=?", (method,)
        ).fetchone()
        return dict(row)


def db_get_offer_defaults() -> dict[str, str]:
    with db_lock:
        conn = get_db()
        conn.execute("INSERT OR IGNORE INTO offer_defaults(id) VALUES (1)")
        conn.commit()
        row = conn.execute("SELECT title,description FROM offer_defaults WHERE id=1").fetchone()
        return dict(row) if row else {"title": "", "description": ""}


def db_set_offer_default(field: str, value: str, actor_id: int | None = None) -> None:
    _assert_owner(actor_id)
    if field not in {"title", "description"}:
        raise ValueError("Unsupported offer default field")
    value = str(value or "").strip()
    limit = 120 if field == "title" else 500
    if len(value) > limit:
        raise ValueError("Offer default value is too long")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute("INSERT OR IGNORE INTO offer_defaults(id) VALUES (1)")
        conn.execute(f"UPDATE offer_defaults SET {field}=?,updated_at=? WHERE id=1", (value, now))
        conn.commit()


def _assert_owner(actor_id: int | None) -> None:
    if actor_id is None:
        return  # compatibility for legacy internal/test callers
    from config import OWNER_ID

    if int(actor_id) != int(OWNER_ID):
        raise PermissionError("Only OWNER_ID may change payment destinations")


def db_set_offer_payment_settings(
    method: str,
    price: str,
    payment_code: str = "",
    wallet_bep20: str = "",
    wallet_trc20: str = "",
    actor_id: int | None = None,
) -> None:
    _assert_owner(actor_id)
    if method not in OFFER_PAYMENT_METHODS:
        raise ValueError("Unknown offer payment method")
    if (
        len(str(price)) > 40
        or len(payment_code) > 500
        or len(wallet_bep20) > 250
        or len(wallet_trc20) > 250
    ):
        raise ValueError("Offer payment setting exceeds its maximum length")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO offer_payment_settings
               (method,price,payment_code,wallet_bep20,wallet_trc20,updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(method) DO UPDATE SET price=excluded.price,
                 payment_code=excluded.payment_code,wallet_bep20=excluded.wallet_bep20,
                 wallet_trc20=excluded.wallet_trc20,updated_at=excluded.updated_at""",
            (
                method,
                str(price).strip(),
                payment_code.strip(),
                wallet_bep20.strip(),
                wallet_trc20.strip(),
                now,
            ),
        )
        conn.commit()


def db_set_offer_payment_enabled(method: str, enabled: bool, actor_id: int | None = None) -> None:
    _assert_owner(actor_id)
    if method not in OFFER_PAYMENT_METHODS:
        raise ValueError("Unknown offer payment method")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO offer_payment_settings(method,enabled,updated_at) VALUES (?,?,?)
               ON CONFLICT(method) DO UPDATE SET enabled=excluded.enabled,updated_at=excluded.updated_at""",
            (method, int(bool(enabled)), now),
        )
        conn.commit()


def db_set_offer_public_visa_url(url: str, actor_id: int | None = None) -> None:
    _assert_owner(actor_id)
    if len(url) > 2000:
        raise ValueError("Visa payment URL is too long")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO offer_payment_settings(method,public_visa_url,updated_at)
               VALUES ('visa',?,?)
               ON CONFLICT(method) DO UPDATE SET
                 public_visa_url=excluded.public_visa_url,updated_at=excluded.updated_at""",
            (url.strip(), now),
        )
        conn.commit()


def db_create_offer_payment(
    offer_id: int,
    claim_id: int,
    user_id: int,
    gateway: str,
    amount: str,
    visa_url: str = "",
) -> tuple[int | None, str]:
    if gateway not in OFFER_PAYMENT_METHODS:
        return None, "invalid_method"
    now = datetime.datetime.now(datetime.timezone.utc)
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            claim = conn.execute(
                """SELECT c.*,COALESCE(NULLIF(c.expires_at,''),o.expires_at) AS claim_expires_at,
                          o.status AS offer_status FROM offer_claims c
                   JOIN offers o ON o.id=c.offer_id WHERE c.id=? AND c.offer_id=? AND c.user_id=?""",
                (int(claim_id), int(offer_id), int(user_id)),
            ).fetchone()
            if not claim:
                conn.rollback()
                return None, "not_found"
            if (
                claim["offer_status"] in {"closed", "expired"}
                or datetime.datetime.fromisoformat(claim["claim_expires_at"]) <= now
            ):
                conn.rollback()
                return None, "expired"
            if claim["status"] == "approved":
                conn.rollback()
                return None, "approved"
            active = conn.execute(
                """SELECT id,status FROM offer_payments WHERE claim_id=?
                   AND status IN ('pending','awaiting_txid','awaiting_admin_link','awaiting_external_payment')
                   ORDER BY id DESC LIMIT 1""",
                (int(claim_id),),
            ).fetchone()
            if active and active["status"] == "pending":
                conn.rollback()
                return int(active["id"]), "pending"
            if active:
                conn.execute(
                    "UPDATE offer_payments SET status='cancelled',updated_at=? WHERE id=?",
                    (now.isoformat(), active["id"]),
                )
            status = (
                "awaiting_external_payment"
                if gateway == "visa" and visa_url
                else "awaiting_admin_link"
                if gateway == "visa"
                else "awaiting_txid"
            )
            cursor = conn.execute(
                """INSERT INTO offer_payments
                   (offer_id,claim_id,user_id,gateway,amount,status,visa_url,expires_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    int(offer_id),
                    int(claim_id),
                    int(user_id),
                    gateway,
                    str(amount),
                    status,
                    str(visa_url),
                    claim["claim_expires_at"],
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
            conn.execute("UPDATE offer_claims SET status=? WHERE id=?", (status, int(claim_id)))
            conn.commit()
            return int(cursor.lastrowid), "ok"
        except Exception:
            conn.rollback()
            raise


def db_cancel_offer_payment_attempt(claim_id: int, user_id: int) -> bool:
    """Cancel a user-editable offer payment attempt and reopen its claim."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            payment = conn.execute(
                """SELECT id FROM offer_payments
                   WHERE claim_id=? AND user_id=?
                     AND status IN ('awaiting_txid','awaiting_admin_link','awaiting_external_payment')
                   ORDER BY id DESC LIMIT 1""",
                (int(claim_id), int(user_id)),
            ).fetchone()
            if not payment:
                conn.rollback()
                return False
            conn.execute(
                "UPDATE offer_payments SET status='cancelled',updated_at=? WHERE id=?",
                (now, int(payment["id"])),
            )
            conn.execute(
                """UPDATE offer_claims SET status='open'
                   WHERE id=? AND user_id=?
                     AND status IN ('awaiting_txid','awaiting_admin_link','awaiting_external_payment')""",
                (int(claim_id), int(user_id)),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def db_get_offer_payment(payment_id: int) -> dict[str, Any] | None:
    with db_lock:
        conn = get_db()
        _expire_offer_records_locked(conn)
        row = conn.execute(
            """SELECT p.*,o.title AS offer_title,o.expires_at AS offer_expires_at,
                      c.view_chat_id,c.view_message_id,u.username,u.first_name,u.last_name
               FROM offer_payments p JOIN offers o ON o.id=p.offer_id
               JOIN offer_claims c ON c.id=p.claim_id
               LEFT JOIN users u ON u.user_id=p.user_id WHERE p.id=?""",
            (int(payment_id),),
        ).fetchone()
        return dict(row) if row else None


def db_get_active_offer_payment_for_user(user_id: int) -> dict[str, Any] | None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        row = (
            get_db()
            .execute(
                """SELECT p.* FROM offer_payments p WHERE p.user_id=?
               AND p.status IN ('awaiting_txid','awaiting_external_payment') AND p.expires_at>?
               ORDER BY p.id DESC LIMIT 1""",
                (int(user_id), now),
            )
            .fetchone()
        )
        return dict(row) if row else None


def db_attach_offer_visa_url(payment_id: int, visa_url: str) -> tuple[bool, str]:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            """UPDATE offer_payments SET visa_url=?,status='awaiting_external_payment',updated_at=?
               WHERE id=? AND status='awaiting_admin_link' AND expires_at>?""",
            (visa_url, now, int(payment_id), now),
        )
        if cursor.rowcount:
            conn.execute(
                "UPDATE offer_claims SET status='awaiting_external_payment' WHERE id=(SELECT claim_id FROM offer_payments WHERE id=?)",
                (int(payment_id),),
            )
            conn.commit()
            return True, "ok"
        row = conn.execute(
            "SELECT status,expires_at FROM offer_payments WHERE id=?", (int(payment_id),)
        ).fetchone()
        conn.commit()
        return False, "expired" if not row or str(row["expires_at"]) <= now else str(row["status"])


def db_mark_offer_visa_visited(payment_id: int, user_id: int) -> bool:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            """UPDATE offer_payments SET status='awaiting_txid',updated_at=?
               WHERE id=? AND user_id=? AND status='awaiting_external_payment' AND expires_at>?""",
            (now, int(payment_id), int(user_id), now),
        )
        if cursor.rowcount:
            conn.execute(
                "UPDATE offer_claims SET status='awaiting_txid' WHERE id=(SELECT claim_id FROM offer_payments WHERE id=?)",
                (int(payment_id),),
            )
            conn.commit()
            return True
        conn.commit()
        return False


def db_submit_offer_payment_txid(payment_id: int, user_id: int, txid: str) -> tuple[bool, str]:
    code = txid.strip()
    normalized = normalize_payment_reference(code)
    if not code or len(code) > MAX_TXID_LENGTH:
        return False, "invalid"
    now = datetime.datetime.now(datetime.timezone.utc)
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            payment = conn.execute(
                "SELECT * FROM offer_payments WHERE id=? AND user_id=?",
                (int(payment_id), int(user_id)),
            ).fetchone()
            if not payment or payment["status"] != "awaiting_txid":
                conn.rollback()
                return False, "not_waiting"
            if datetime.datetime.fromisoformat(payment["expires_at"]) <= now:
                conn.execute(
                    "UPDATE offer_payments SET status='expired',updated_at=? WHERE id=?",
                    (now.isoformat(), int(payment_id)),
                )
                conn.commit()
                return False, "expired"
            if conn.execute(
                "SELECT 1 FROM payment_transactions WHERE normalized_txid=? LIMIT 1", (normalized,)
            ).fetchone():
                conn.rollback()
                return False, "duplicate"
            conn.execute(
                "UPDATE offer_payments SET txid=?,status='pending',updated_at=? WHERE id=?",
                (code, now.isoformat(), int(payment_id)),
            )
            tx_cursor = conn.execute(
                "INSERT INTO payment_transactions(normalized_txid,raw_txid,pay_method,source_type,source_id,user_id,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    normalized,
                    code,
                    payment["gateway"] or "",
                    "offer_payment",
                    int(payment_id),
                    int(user_id),
                    "pending",
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
            conn.execute(
                "UPDATE offer_payments SET transaction_id=? WHERE id=?",
                (tx_cursor.lastrowid, int(payment_id)),
            )
            conn.execute(
                "UPDATE offer_claims SET status='pending' WHERE id=?", (int(payment["claim_id"]),)
            )
            conn.commit()
            return True, "submitted"
        except Exception:
            conn.rollback()
            raise


def db_submit_offer_payment_receipt(
    payment_id: int,
    user_id: int,
    file_id: str,
    proof_type: str,
    file_name: str = "",
    caption: str = "",
) -> tuple[bool, str]:
    if not file_id or proof_type not in {"photo", "pdf"}:
        return False, "invalid"
    if len(file_name) > 250 or len(caption) > 1000:
        return False, "invalid"
    now = datetime.datetime.now(datetime.timezone.utc)
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            payment = conn.execute(
                "SELECT * FROM offer_payments WHERE id=? AND user_id=?",
                (int(payment_id), int(user_id)),
            ).fetchone()
            if not payment or payment["status"] != "awaiting_txid":
                conn.rollback()
                return False, "not_waiting"
            gateway = str(payment["gateway"] or "")
            if not (
                (gateway.startswith("sham_") and proof_type in {"photo", "pdf"})
                or (gateway == "usdt" and proof_type == "photo")
            ):
                conn.rollback()
                return False, "invalid"
            if datetime.datetime.fromisoformat(payment["expires_at"]) <= now:
                conn.execute(
                    "UPDATE offer_payments SET status='expired',updated_at=? WHERE id=?",
                    (now.isoformat(), int(payment_id)),
                )
                conn.commit()
                return False, "expired"
            conn.execute(
                """UPDATE offer_payments SET proof_file_id=?,proof_type=?,proof_file_name=?,
                   proof_caption=?,status='pending',updated_at=? WHERE id=? AND status='awaiting_txid'""",
                (
                    file_id,
                    proof_type,
                    file_name[:250],
                    caption[:1000],
                    now.isoformat(),
                    int(payment_id),
                ),
            )
            conn.execute(
                "UPDATE offer_claims SET status='pending' WHERE id=?", (int(payment["claim_id"]),)
            )
            conn.commit()
            return True, "submitted"
        except Exception:
            conn.rollback()
            raise


def db_submit_offer_visa_paid(payment_id: int, user_id: int) -> tuple[bool, str]:
    """Record a user's return from Visa checkout; it does not verify provider payment."""
    now = datetime.datetime.now(datetime.timezone.utc)
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            payment = conn.execute(
                "SELECT claim_id,status,expires_at,gateway FROM offer_payments WHERE id=? AND user_id=?",
                (int(payment_id), int(user_id)),
            ).fetchone()
            if (
                not payment
                or payment["gateway"] != "visa"
                or payment["status"] != "awaiting_external_payment"
            ):
                conn.rollback()
                return False, "not_waiting"
            if datetime.datetime.fromisoformat(payment["expires_at"]) <= now:
                conn.execute(
                    "UPDATE offer_payments SET status='expired',updated_at=? WHERE id=?",
                    (now.isoformat(), int(payment_id)),
                )
                conn.commit()
                return False, "expired"
            conn.execute(
                "UPDATE offer_payments SET status='pending',updated_at=? WHERE id=? AND status='awaiting_external_payment'",
                (now.isoformat(), int(payment_id)),
            )
            conn.execute(
                "UPDATE offer_claims SET status='pending' WHERE id=?", (int(payment["claim_id"]),)
            )
            conn.commit()
            return True, "submitted"
        except Exception:
            conn.rollback()
            raise


def db_decide_offer_payment(
    payment_id: int,
    approved: bool,
    reject_reason: str = "",
    actor_id: int | None = None,
    acceptance_type: str = "full",
    paid_amount: str = "",
    remaining_amount: str = "",
    currency: str = "USD",
    note: str = "",
) -> bool:
    if acceptance_type not in {"full", "temporary", "partial"}:
        raise ValueError("Unsupported offer payment acceptance type")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    status = (
        "approved"
        if approved and acceptance_type != "partial"
        else ("partial" if approved else "rejected")
    )
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            payment = conn.execute(
                """SELECT p.user_id,p.claim_id,c.offer_id FROM offer_payments p
                   JOIN offer_claims c ON c.id=p.claim_id
                   WHERE p.id=? AND p.status='pending'""",
                (int(payment_id),),
            ).fetchone()
            if not payment:
                conn.rollback()
                return False
            conn.execute(
                """UPDATE offer_payments SET status=?,reject_reason=?,acceptance_type=?,updated_at=?,decided_by=?,decided_at=?
                   WHERE id=? AND status='pending'""",
                (
                    status,
                    "قيد إكمال الدفع"
                    if approved and acceptance_type == "partial"
                    else ("" if approved else (reject_reason or "")[:1000]),
                    acceptance_type,
                    now,
                    actor_id,
                    now,
                    int(payment_id),
                ),
            )
            conn.execute(
                "UPDATE payment_transactions SET status=?,updated_at=? WHERE source_type='offer_payment' AND source_id=?",
                (status, now, int(payment_id)),
            )
            if actor_id is not None:
                db_record_admin_audit_locked(
                    conn,
                    int(actor_id),
                    "offer_payment_decision",
                    "offer_payment",
                    payment_id,
                    {"approved": bool(approved), "acceptance_type": acceptance_type},
                )
            if approved:
                if acceptance_type == "partial":
                    conn.execute(
                        "UPDATE offer_claims SET status='partial' WHERE id=?",
                        (int(payment["claim_id"]),),
                    )
                    conn.execute(
                        "UPDATE users SET sub_status='pending',sub_type='VIP' WHERE user_id=?",
                        (int(payment["user_id"]),),
                    )
                    conn.execute(
                        """INSERT INTO subscription_payment_status
                           (user_id,paid_amount,remaining_amount,currency,note,enabled,updated_by,updated_at)
                           VALUES (?,?,?,?,?,?,?,?)
                           ON CONFLICT(user_id) DO UPDATE SET paid_amount=excluded.paid_amount,remaining_amount=excluded.remaining_amount,currency=excluded.currency,note=excluded.note,enabled=excluded.enabled,updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
                        (
                            int(payment["user_id"]),
                            paid_amount.strip(),
                            remaining_amount.strip(),
                            currency.strip() or "USD",
                            note[:1000],
                            1,
                            actor_id,
                            now,
                        ),
                    )
                    conn.execute(
                        "UPDATE subscriptions SET status='pending',is_permanent=0,expires_at=NULL,admin_note=?,updated_by=?,updated_at=? WHERE user_id=?",
                        (note[:1000] or "قيد إكمال الدفع", actor_id, now, int(payment["user_id"])),
                    )
                    conn.execute(
                        """INSERT INTO subscriptions
                           (user_id,plan,status,is_permanent,source,admin_note,created_at,updated_at)
                           SELECT ?, 'VIP', 'pending', 0, 'offer_payment', ?, ?, ?
                           WHERE NOT EXISTS (SELECT 1 FROM subscriptions WHERE user_id=?)""",
                        (
                            int(payment["user_id"]),
                            note[:1000] or "قيد إكمال الدفع",
                            now,
                            now,
                            int(payment["user_id"]),
                        ),
                    )
                else:
                    conn.execute(
                        "UPDATE offer_claims SET status='approved' WHERE id=?",
                        (int(payment["claim_id"]),),
                    )
                    gift_request = conn.execute(
                        """SELECT r.id,r.code,g.max_uses FROM gift_subscription_requests r
                           JOIN gift_subscription_codes g ON g.code=r.code
                           WHERE r.user_id=? AND r.offer_id=? AND r.status='pending'
                           ORDER BY r.id DESC LIMIT 1""",
                        (int(payment["user_id"]), int(payment["offer_id"])),
                    ).fetchone()
                    if gift_request:
                        completed_count = int(
                            conn.execute(
                                "SELECT COUNT(*) FROM gift_subscription_requests WHERE code=? AND status='approved'",
                                (gift_request["code"],),
                            ).fetchone()[0]
                        )
                        if completed_count < int(gift_request["max_uses"]):
                            conn.execute(
                                "UPDATE gift_subscription_requests SET status='approved',decided_at=?,decided_by=? WHERE id=? AND status='pending'",
                                (now, actor_id, int(gift_request["id"])),
                            )
                            conn.execute(
                                "UPDATE gift_subscription_codes SET used_count=? WHERE code=?",
                                (completed_count + 1, gift_request["code"]),
                            )
                    conn.execute(
                        "UPDATE users SET sub_status='active',sub_type='VIP' WHERE user_id=?",
                        (int(payment["user_id"]),),
                    )
                    expires_at = (
                        (
                            datetime.datetime.now(datetime.timezone.utc)
                            + datetime.timedelta(days=30)
                        ).isoformat()
                        if acceptance_type == "temporary"
                        else None
                    )
                    conn.execute(
                        """INSERT INTO subscriptions
                           (user_id,plan,status,is_permanent,expires_at,source,created_at,updated_at)
                           SELECT ?, 'VIP', 'active', ?, ?, 'offer_payment', ?, ?
                           WHERE NOT EXISTS (SELECT 1 FROM subscriptions WHERE user_id=?)""",
                        (
                            int(payment["user_id"]),
                            int(acceptance_type == "full"),
                            expires_at,
                            now,
                            now,
                            int(payment["user_id"]),
                        ),
                    )
                    conn.execute(
                        """UPDATE subscriptions SET status='active',is_permanent=?,expires_at=?,admin_note='',updated_by=?,updated_at=?
                           WHERE user_id=?""",
                        (
                            int(acceptance_type == "full"),
                            expires_at,
                            actor_id,
                            now,
                            int(payment["user_id"]),
                        ),
                    )
            else:
                conn.execute(
                    "UPDATE offer_claims SET status='rejected' WHERE id=?",
                    (int(payment["claim_id"]),),
                )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def db_list_offer_payments(
    offer_id: int,
    status: str = "all",
    limit: int = 6,
    offset: int = 0,
) -> list[sqlite3.Row]:
    if status not in {
        "all",
        "pending",
        "partial",
        "approved",
        "rejected",
        "awaiting_admin_link",
        "awaiting_external_payment",
        "awaiting_txid",
    }:
        raise ValueError("Unsupported offer payment status")
    with db_lock:
        conn = get_db()
        _expire_offer_records_locked(conn, int(offer_id))
        return conn.execute(
            """SELECT p.*,u.username,u.first_name,u.last_name FROM offer_payments p
               LEFT JOIN users u ON u.user_id=p.user_id
               WHERE p.offer_id=? AND (?='all' OR p.status=?)
               ORDER BY p.id DESC LIMIT ? OFFSET ?""",
            (int(offer_id), status, status, max(1, int(limit)), max(0, int(offset))),
        ).fetchall()


def db_count_offer_payments(offer_id: int, status: str = "all") -> int:
    if status not in {
        "all",
        "pending",
        "partial",
        "approved",
        "rejected",
        "awaiting_admin_link",
        "awaiting_external_payment",
        "awaiting_txid",
    }:
        raise ValueError("Unsupported offer payment status")
    with db_lock:
        conn = get_db()
        _expire_offer_records_locked(conn, int(offer_id))
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM offer_payments WHERE offer_id=? AND (?='all' OR status=?)",
                (int(offer_id), status, status),
            ).fetchone()[0]
        )


def db_count_pending_offer_payments() -> int:
    with db_lock:
        return int(
            get_db()
            .execute("SELECT COUNT(*) FROM offer_payments WHERE status='pending'")
            .fetchone()[0]
        )


def db_get_latest_offer_payment(claim_id: int) -> dict[str, Any] | None:
    with db_lock:
        row = (
            get_db()
            .execute(
                "SELECT * FROM offer_payments WHERE claim_id=? ORDER BY id DESC LIMIT 1",
                (int(claim_id),),
            )
            .fetchone()
        )
        return dict(row) if row else None


def db_expire_due_offer_claims(limit: int = 100) -> list[dict[str, Any]]:
    """Expire unsubmitted user claims and return their saved Telegram card locations."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    expirable = (
        "open",
        "awaiting_txid",
        "awaiting_admin_link",
        "awaiting_external_payment",
        "rejected",
        "expired",
    )
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """SELECT c.id,c.offer_id,c.user_id,c.view_chat_id,c.view_message_id,
                          COALESCE(NULLIF(c.expires_at,''),o.expires_at) AS effective_expires_at
                   FROM offer_claims c JOIN offers o ON o.id=c.offer_id
                   WHERE c.status IN (?,?,?,?,?,?) AND c.expiration_notice_sent=0
                     AND COALESCE(NULLIF(c.expires_at,''),o.expires_at)<=?
                   ORDER BY COALESCE(NULLIF(c.expires_at,''),o.expires_at),c.id
                   LIMIT ?""",
                (*expirable, now, max(1, int(limit))),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE offer_claims SET status='expired',expiration_notice_sent=1 WHERE id=? AND status IN (?,?,?,?,?,?)",
                    (int(row["id"]), *expirable),
                )
                conn.execute(
                    """UPDATE offer_payments SET status='expired',updated_at=?
                       WHERE claim_id=? AND status IN ('awaiting_txid','awaiting_admin_link','awaiting_external_payment')""",
                    (now, int(row["id"])),
                )
            conn.commit()
            return [dict(row) for row in rows]
        except Exception:
            conn.rollback()
            raise


def db_retry_offer_expiration_notice(claim_id: int) -> None:
    with db_lock:
        conn = get_db()
        conn.execute(
            "UPDATE offer_claims SET expiration_notice_sent=0 WHERE id=? AND status='expired'",
            (int(claim_id),),
        )
        conn.commit()


def _expire_offer_records_locked(conn: sqlite3.Connection, offer_id: int | None = None) -> None:
    """Lazily persist expiry transitions before staff read offer/payment logs."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    offer_clause = " AND offer_id=?" if offer_id is not None else ""
    args: tuple[Any, ...] = (now,)
    if offer_id is not None:
        args += (int(offer_id),)
    conn.execute(
        "UPDATE offers SET status='expired' WHERE expiration_mode='global' AND expires_at<=? AND status IN ('active','sold_out')"
        + (" AND id=?" if offer_id is not None else ""),
        args,
    )
    expired = conn.execute(
        "SELECT id,claim_id FROM offer_payments WHERE status IN ('awaiting_txid','awaiting_admin_link','awaiting_external_payment') "
        "AND expires_at<=?" + offer_clause,
        args,
    ).fetchall()
    if expired:
        ids = [int(row["id"]) for row in expired]
        claims = [int(row["claim_id"]) for row in expired]
        conn.executemany(
            "UPDATE offer_payments SET status='expired',updated_at=? WHERE id=?",
            [(now, payment_id) for payment_id in ids],
        )
        conn.executemany(
            "UPDATE offer_claims SET status='expired' WHERE id=? AND status IN ('awaiting_txid','awaiting_admin_link','awaiting_external_payment')",
            [(claim_id,) for claim_id in claims],
        )
    conn.commit()


# --- Subscription administration and user-facing status -----------------


def _subscription_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _refresh_expired_subscriptions_locked(conn: sqlite3.Connection, now: str) -> None:
    conn.execute(
        """UPDATE subscriptions SET status='expired',updated_at=?
           WHERE status='active' AND is_permanent=0 AND expires_at<=?""",
        (now, now),
    )
    conn.execute(
        """UPDATE users SET sub_status='expired'
           WHERE lower(sub_status)='active' AND user_id IN (
               SELECT s.user_id FROM subscriptions s
               WHERE s.status='expired' AND s.id=(
                   SELECT MAX(s2.id) FROM subscriptions s2 WHERE s2.user_id=s.user_id
               )
           )"""
    )


def _subscription_row_locked(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    now = _subscription_now().isoformat()
    row = conn.execute(
        "SELECT s.*,u.username,u.first_name,u.last_name FROM subscriptions s "
        "LEFT JOIN users u ON u.user_id=s.user_id WHERE s.user_id=? "
        "ORDER BY s.id DESC LIMIT 1",
        (int(user_id),),
    ).fetchone()
    if (
        row
        and row["status"] == "active"
        and not row["is_permanent"]
        and row["expires_at"]
        and row["expires_at"] <= now
    ):
        conn.execute(
            "UPDATE subscriptions SET status='expired',updated_at=? WHERE id=?", (now, row["id"])
        )
        conn.execute("UPDATE users SET sub_status='expired' WHERE user_id=?", (int(user_id),))
        row = conn.execute(
            "SELECT s.*,u.username,u.first_name,u.last_name FROM subscriptions s LEFT JOIN users u ON u.user_id=s.user_id WHERE s.id=?",
            (row["id"],),
        ).fetchone()
    return row


def db_get_subscription_status(user_id: int) -> dict[str, Any]:
    with db_lock:
        conn = get_db()
        row = _subscription_row_locked(conn, int(user_id))
        balance = conn.execute(
            "SELECT * FROM subscription_payment_status WHERE user_id=?", (int(user_id),)
        ).fetchone()
        user = conn.execute(
            "SELECT sub_status,sub_type FROM users WHERE user_id=?", (int(user_id),)
        ).fetchone()
        result = (
            dict(row)
            if row
            else {"user_id": int(user_id), "status": "none", "plan": "VIP", "is_permanent": 0}
        )
        if not row and user and str(user["sub_status"]).lower() in {"active", "pending"}:
            user_state = str(user["sub_status"]).lower()
            result.update(
                {
                    "user_id": int(user_id),
                    "plan": user["sub_type"] or "VIP",
                    "status": user_state,
                    "is_permanent": 1 if user_state == "active" else 0,
                    "source": "legacy",
                }
            )
        result["payment_status"] = dict(balance) if balance else None
        conn.commit()
        return result


def db_list_subscriptions(
    status: str = "active", query: str = "", limit: int = 10, offset: int = 0
) -> list[sqlite3.Row]:
    allowed = {"active", "pending", "expired", "revoked", "cancelled", "all"}
    if status not in allowed:
        raise ValueError("Unsupported subscription status")
    now = _subscription_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            "UPDATE subscriptions SET status='expired',updated_at=? WHERE status='active' AND is_permanent=0 AND expires_at<=?",
            (now, now),
        )
        conn.execute(
            "UPDATE users SET sub_status='expired' WHERE user_id IN (SELECT user_id FROM subscriptions WHERE status='expired') AND lower(sub_status)='active'"
        )
        conn.commit()
        term = f"%{str(query or '').strip()[:100]}%"
        return conn.execute(
            "SELECT s.*,u.username,u.first_name,u.last_name,ps.paid_amount,ps.remaining_amount,ps.currency,ps.note AS payment_note "
            "FROM subscriptions s LEFT JOIN users u ON u.user_id=s.user_id LEFT JOIN subscription_payment_status ps ON ps.user_id=s.user_id "
            "WHERE (?='all' OR s.status=?) AND (?='' OR CAST(s.user_id AS TEXT) LIKE ? OR COALESCE(u.username,'') LIKE ? OR COALESCE(u.first_name,'') LIKE ? OR COALESCE(u.last_name,'') LIKE ?) "
            "ORDER BY CASE WHEN s.status='active' THEN 0 ELSE 1 END,s.expires_at IS NULL,s.expires_at,s.id DESC LIMIT ? OFFSET?",
            (
                status,
                status,
                str(query or "").strip(),
                term,
                term,
                term,
                term,
                max(1, min(int(limit), 50)),
                max(0, int(offset)),
            ),
        ).fetchall()


def db_count_subscriptions(status: str = "active", query: str = "") -> int:
    allowed = {"active", "pending", "expired", "revoked", "cancelled", "all"}
    if status not in allowed:
        raise ValueError("Unsupported subscription status")
    term = str(query or "").strip()[:100]
    pattern = f"%{term}%"
    with db_lock:
        now = _subscription_now().isoformat()
        conn = get_db()
        conn.execute(
            "UPDATE subscriptions SET status='expired',updated_at=? WHERE status='active' AND is_permanent=0 AND expires_at<=?",
            (now, now),
        )
        conn.commit()
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM subscriptions s LEFT JOIN users u ON u.user_id=s.user_id "
                "WHERE (?='all' OR s.status=?) AND (?='' OR CAST(s.user_id AS TEXT) LIKE ? OR COALESCE(u.username,'') LIKE ? OR COALESCE(u.first_name,'') LIKE ? OR COALESCE(u.last_name,'') LIKE ?)",
                (status, status, term, pattern, pattern, pattern, pattern),
            ).fetchone()[0]
        )


def db_search_bot_users(query: str = "", limit: int = 10, offset: int = 0) -> list[sqlite3.Row]:
    """Search every recorded bot user and return the latest known subscription state."""
    term = str(query or "").strip()[:100]
    pattern = f"%{term}%"
    now = _subscription_now().isoformat()
    with db_lock:
        conn = get_db()
        _refresh_expired_subscriptions_locked(conn, now)
        rows = conn.execute(
            """SELECT u.user_id,u.username,u.first_name,u.last_name,u.last_seen,u.join_date,
                      CASE WHEN s.id IS NOT NULL
                           THEN lower(trim(COALESCE(s.status,'none')))
                           WHEN lower(trim(COALESCE(u.sub_status,''))) IN
                                ('active','pending','expired','revoked','cancelled')
                           THEN lower(trim(u.sub_status))
                           ELSE 'none' END AS status,
                      COALESCE(s.expires_at,'') AS expires_at,
                      CASE WHEN s.id IS NOT NULL THEN COALESCE(s.is_permanent,0)
                           WHEN lower(trim(COALESCE(u.sub_status,'')))='active' THEN 1
                           ELSE 0 END AS is_permanent
               FROM users u
               LEFT JOIN subscriptions s ON s.id=(
                   SELECT MAX(s2.id) FROM subscriptions s2 WHERE s2.user_id=u.user_id
               )
               WHERE (?='' OR CAST(u.user_id AS TEXT) LIKE ?
                  OR COALESCE(u.username,'') LIKE ? COLLATE NOCASE
                  OR COALESCE(u.first_name,'') LIKE ? COLLATE NOCASE
                  OR COALESCE(u.last_name,'') LIKE ? COLLATE NOCASE)
               ORDER BY COALESCE(u.last_seen,u.join_date,'') DESC,u.user_id DESC
               LIMIT ? OFFSET ?""",
            (
                term,
                pattern,
                pattern,
                pattern,
                pattern,
                max(1, min(int(limit), 50)),
                max(0, int(offset)),
            ),
        ).fetchall()
        conn.commit()
        return rows


def db_get_users_with_phone() -> list[dict[str, Any]]:
    """Return every known bot user with a phone, independent of subscription status."""
    with db_lock:
        conn = get_db()
        rows = conn.execute(
            """WITH phone_users AS (
                   SELECT user_id FROM users WHERE TRIM(COALESCE(phone,''))<>''
                   UNION
                   SELECT user_id FROM gift_subscription_requests
                   WHERE TRIM(COALESCE(phone,''))<>''
               )
               SELECT p.user_id,COALESCE(u.username,'') AS username,
                      COALESCE(u.first_name,'') AS first_name,
                      COALESCE(u.last_name,'') AS last_name,
                      COALESCE(NULLIF(TRIM(u.phone),''),(
                          SELECT NULLIF(TRIM(r.phone),'')
                          FROM gift_subscription_requests r
                          WHERE r.user_id=p.user_id AND TRIM(COALESCE(r.phone,''))<>''
                          ORDER BY r.id DESC LIMIT 1
                      ),'') AS phone
               FROM phone_users p LEFT JOIN users u ON u.user_id=p.user_id
               ORDER BY lower(COALESCE(u.first_name,'')),
                        lower(COALESCE(u.last_name,'')),p.user_id"""
        ).fetchall()
        return [dict(row) for row in rows]


def db_count_bot_users(query: str = "") -> int:
    """Count all recorded bot users matching a search string."""
    term = str(query or "").strip()[:100]
    pattern = f"%{term}%"
    now = _subscription_now().isoformat()
    with db_lock:
        conn = get_db()
        _refresh_expired_subscriptions_locked(conn, now)
        count = int(
            conn.execute(
                """SELECT COUNT(*) FROM users u
                   WHERE (?='' OR CAST(u.user_id AS TEXT) LIKE ?
                      OR COALESCE(u.username,'') LIKE ? COLLATE NOCASE
                      OR COALESCE(u.first_name,'') LIKE ? COLLATE NOCASE
                      OR COALESCE(u.last_name,'') LIKE ? COLLATE NOCASE)""",
                (term, pattern, pattern, pattern, pattern),
            ).fetchone()[0]
        )
        conn.commit()
        return count


def db_get_subscription_detail(user_id: int) -> dict[str, Any]:
    with db_lock:
        conn = get_db()
        row = _subscription_row_locked(conn, int(user_id))
        balance = conn.execute(
            "SELECT * FROM subscription_payment_status WHERE user_id=?", (int(user_id),)
        ).fetchone()
        user = conn.execute("SELECT * FROM users WHERE user_id=?", (int(user_id),)).fetchone()
        result = dict(row) if row else {}
        if user:
            result.setdefault("user_id", int(user_id))
            result.setdefault("username", user["username"])
            result.setdefault("first_name", user["first_name"])
            result.setdefault("last_name", user["last_name"])
        result["payment_status"] = dict(balance) if balance else None
        conn.commit()
        return result


def db_grant_subscription_silently(
    user_id: int,
    actor_id: int,
    days: int = 30,
    paid_amount: str | None = None,
    remaining_amount: str | None = None,
    currency: str = "USD",
    payment_note: str = "",
) -> dict[str, Any]:
    """Grant subscription access without contacting the user, optionally recording a partial payment."""
    if not 1 <= int(days) <= 3650:
        raise ValueError("Subscription duration must be between 1 and 3650 days")
    partial_payment = paid_amount is not None or remaining_amount is not None
    paid_value = str(paid_amount or "").strip()
    remaining_value = str(remaining_amount or "").strip()
    currency_value = str(currency or "USD").strip() or "USD"
    payment_note = str(payment_note or "")
    if partial_payment and (
        not paid_value
        or not remaining_value
        or len(paid_value) > 40
        or len(remaining_value) > 40
        or len(currency_value) > 12
        or len(payment_note) > 1000
    ):
        raise ValueError("Invalid partial payment details")

    now = _subscription_now()
    timestamp = now.isoformat()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = _subscription_row_locked(conn, int(user_id))
            permanent = bool(row and int(row["is_permanent"]))
            expires_at = None
            if not permanent:
                start = now
                if row and row["status"] == "active" and row["expires_at"]:
                    try:
                        start = max(now, datetime.datetime.fromisoformat(row["expires_at"]))
                    except ValueError:
                        start = now
                expires_at = (start + datetime.timedelta(days=int(days))).isoformat()

            if row:
                conn.execute(
                    """UPDATE subscriptions SET status='active',starts_at=COALESCE(starts_at,?),
                       expires_at=?,is_permanent=?,updated_by=?,updated_at=? WHERE id=?""",
                    (
                        timestamp,
                        expires_at,
                        int(permanent),
                        int(actor_id),
                        timestamp,
                        int(row["id"]),
                    ),
                )
            else:
                conn.execute(
                    """INSERT INTO subscriptions
                       (user_id,plan,status,starts_at,expires_at,is_permanent,source,
                        created_by,updated_by,created_at,updated_at)
                       VALUES (?,'VIP','active',?,?,0,'admin',?,?,?,?)""",
                    (
                        int(user_id),
                        timestamp,
                        expires_at,
                        int(actor_id),
                        int(actor_id),
                        timestamp,
                        timestamp,
                    ),
                )
            conn.execute(
                "UPDATE users SET sub_status='active',sub_type='VIP' WHERE user_id=?",
                (int(user_id),),
            )
            if partial_payment:
                enabled = int(remaining_value not in {"0", "0.0", "0.00"})
                conn.execute(
                    """INSERT INTO subscription_payment_status
                       (user_id,paid_amount,remaining_amount,currency,note,enabled,updated_by,updated_at)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(user_id) DO UPDATE SET paid_amount=excluded.paid_amount,
                       remaining_amount=excluded.remaining_amount,currency=excluded.currency,
                       note=excluded.note,enabled=excluded.enabled,updated_by=excluded.updated_by,
                       updated_at=excluded.updated_at""",
                    (
                        int(user_id),
                        paid_value,
                        remaining_value,
                        currency_value,
                        payment_note[:1000],
                        enabled,
                        int(actor_id),
                        timestamp,
                    ),
                )
            db_record_admin_audit_locked(
                conn,
                int(actor_id),
                "subscription_granted_silently",
                "user",
                user_id,
                {
                    "days": int(days),
                    "permanent": permanent,
                    "payment_type": "partial" if partial_payment else "full",
                    "remaining_amount": remaining_value if partial_payment else "",
                    "currency": currency_value if partial_payment else "",
                },
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return db_get_subscription_detail(int(user_id))


def db_extend_subscription(
    user_id: int, actor_id: int, days: int, note: str = ""
) -> dict[str, Any]:
    if not 1 <= int(days) <= 3650:
        raise ValueError("Subscription extension must be between 1 and 3650 days")
    now = _subscription_now()
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        row = _subscription_row_locked(conn, int(user_id))
        if row and int(row["is_permanent"]):
            raise ValueError("Permanent subscriptions cannot be extended")
        start = now
        if row and row["status"] == "active" and row["expires_at"]:
            try:
                start = max(now, datetime.datetime.fromisoformat(row["expires_at"]))
            except ValueError:
                start = now
        expires = start + datetime.timedelta(days=int(days))
        timestamp = now.isoformat()
        if row:
            conn.execute(
                "UPDATE subscriptions SET status='active',starts_at=COALESCE(starts_at,?),expires_at=?,updated_by=?,updated_at=?,admin_note=? WHERE id=?",
                (
                    now.isoformat(),
                    expires.isoformat(),
                    int(actor_id),
                    timestamp,
                    note[:1000],
                    int(row["id"]),
                ),
            )
        else:
            conn.execute(
                "INSERT INTO subscriptions(user_id,plan,status,starts_at,expires_at,source,created_by,updated_by,admin_note,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    int(user_id),
                    "VIP",
                    "active",
                    now.isoformat(),
                    expires.isoformat(),
                    "admin",
                    int(actor_id),
                    int(actor_id),
                    note[:1000],
                    timestamp,
                    timestamp,
                ),
            )
        conn.execute(
            "UPDATE users SET sub_status='active',sub_type='VIP' WHERE user_id=?", (int(user_id),)
        )
        db_record_admin_audit_locked(
            conn,
            int(actor_id),
            "subscription_extended",
            "user",
            user_id,
            {"days": int(days), "expires_at": expires.isoformat()},
        )
        conn.commit()
        return db_get_subscription_detail(int(user_id))


def db_set_subscription_permanent(user_id: int, actor_id: int, note: str = "") -> dict[str, Any]:
    now = _subscription_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        row = _subscription_row_locked(conn, int(user_id))
        if row:
            conn.execute(
                "UPDATE subscriptions SET status='active',is_permanent=1,expires_at=NULL,updated_by=?,updated_at=?,admin_note=? WHERE id=?",
                (int(actor_id), now, note[:1000], int(row["id"])),
            )
        else:
            conn.execute(
                "INSERT INTO subscriptions(user_id,plan,status,is_permanent,source,created_by,updated_by,admin_note,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    int(user_id),
                    "VIP",
                    "active",
                    1,
                    "admin",
                    int(actor_id),
                    int(actor_id),
                    note[:1000],
                    now,
                    now,
                ),
            )
        conn.execute(
            "UPDATE users SET sub_status='active',sub_type='VIP' WHERE user_id=?", (int(user_id),)
        )
        db_record_admin_audit_locked(
            conn, int(actor_id), "subscription_made_permanent", "user", user_id
        )
        conn.commit()
        return db_get_subscription_detail(int(user_id))


def db_revoke_subscription(user_id: int, actor_id: int, reason: str = "") -> bool:
    now = _subscription_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        row = _subscription_row_locked(conn, int(user_id))
        if (
            not row
            and not conn.execute(
                "SELECT 1 FROM users WHERE user_id=? AND lower(sub_status)='active'",
                (int(user_id),),
            ).fetchone()
        ):
            conn.rollback()
            return False
        if row:
            conn.execute(
                "UPDATE subscriptions SET status='revoked',is_permanent=0,cancelled_by=?,cancelled_at=?,cancel_reason=?,updated_by=?,updated_at=? WHERE id=?",
                (int(actor_id), now, reason[:1000], int(actor_id), now, int(row["id"])),
            )
        else:
            conn.execute(
                "INSERT INTO subscriptions(user_id,plan,status,source,cancelled_by,cancelled_at,cancel_reason,updated_by,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    int(user_id),
                    "VIP",
                    "revoked",
                    "legacy",
                    int(actor_id),
                    now,
                    reason[:1000],
                    int(actor_id),
                    now,
                    now,
                ),
            )
        conn.execute(
            "UPDATE users SET sub_status='revoked',sub_type='VIP' WHERE user_id=?", (int(user_id),)
        )
        db_record_admin_audit_locked(
            conn, int(actor_id), "subscription_revoked", "user", user_id, {"reason": reason[:1000]}
        )
        conn.commit()
        return True


def db_reactivate_subscription(user_id: int, actor_id: int, days: int = 30) -> dict[str, Any]:
    return db_extend_subscription(user_id, actor_id, days, "تواصل مع الإدارة.")


def db_set_subscription_note(user_id: int, actor_id: int, note: str) -> None:
    with db_lock:
        conn = get_db()
        row = _subscription_row_locked(conn, int(user_id))
        now = _subscription_now().isoformat()
        if row:
            conn.execute(
                "UPDATE subscriptions SET admin_note=?,updated_by=?,updated_at=? WHERE id=?",
                (note[:1000], int(actor_id), now, int(row["id"])),
            )
        else:
            conn.execute(
                "INSERT INTO subscriptions(user_id,plan,status,source,admin_note,created_by,updated_by,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    int(user_id),
                    "VIP",
                    "none",
                    "admin",
                    note[:1000],
                    int(actor_id),
                    int(actor_id),
                    now,
                    now,
                ),
            )
        db_record_admin_audit_locked(conn, int(actor_id), "admin_note_updated", "user", user_id)
        conn.commit()


def db_set_subscription_payment_status(
    user_id: int,
    actor_id: int,
    paid_amount: str,
    remaining_amount: str,
    currency: str = "USD",
    note: str = "",
) -> None:
    if (
        len(paid_amount.strip()) > 40
        or len(remaining_amount.strip()) > 40
        or len(note) > 1000
        or len(currency.strip()) > 12
    ):
        raise ValueError("Payment status value is too long")
    now = _subscription_now().isoformat()
    remaining_value = remaining_amount.strip()
    enabled = int(bool(remaining_value and remaining_value not in {"0", "0.0", "0.00"}))
    with db_lock:
        conn = get_db()
        conn.execute(
            "INSERT INTO subscription_payment_status(user_id,paid_amount,remaining_amount,currency,note,enabled,updated_by,updated_at) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET paid_amount=excluded.paid_amount,remaining_amount=excluded.remaining_amount,currency=excluded.currency,note=excluded.note,enabled=excluded.enabled,updated_by=excluded.updated_by,updated_at=excluded.updated_at",
            (
                int(user_id),
                paid_amount.strip(),
                remaining_value,
                currency.strip() or "USD",
                note[:1000],
                enabled,
                int(actor_id),
                now,
            ),
        )
        db_record_admin_audit_locked(
            conn,
            int(actor_id),
            "subscription_payment_status_updated",
            "user",
            user_id,
            {
                "paid_amount": paid_amount.strip(),
                "remaining_amount": remaining_amount.strip(),
                "currency": currency.strip() or "USD",
            },
        )
        conn.commit()


# Referral/free-subscription APIs. These deliberately derive points from referral rows,
# not from users.points, so legacy counters cannot grant access accidentally.
def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def db_get_referral_settings() -> dict[str, Any]:
    with db_lock:
        conn = get_db()
        conn.execute(
            "INSERT OR IGNORE INTO referral_settings(id,updated_at) VALUES(1,?)", (_utc_now(),)
        )
        row = conn.execute("SELECT * FROM referral_settings WHERE id=1").fetchone()
        conn.commit()
        return dict(row)


def db_set_referral_settings(
    *,
    enabled: bool | None = None,
    channel_id: int | None = None,
    count_hours: int | None = None,
    points_required: int | None = None,
    free_duration_days: int | None = None,
    actor_id: int | None = None,
) -> dict[str, Any]:
    current = db_get_referral_settings()
    values = {
        "enabled": int(current["enabled"] if enabled is None else bool(enabled)),
        "channel_id": current["channel_id"] if channel_id is None else int(channel_id),
        "count_hours": int(current["count_hours"] if count_hours is None else count_hours),
        "points_required": int(
            current["points_required"] if points_required is None else points_required
        ),
        "free_duration_days": int(
            current["free_duration_days"] if free_duration_days is None else free_duration_days
        ),
    }
    if (
        not 1 <= values["count_hours"] <= 720
        or not 1 <= values["points_required"] <= 100000
        or not 1 <= values["free_duration_days"] <= 3650
    ):
        raise ValueError("إعدادات الإحالات خارج النطاق الآمن")
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE referral_settings SET enabled=?,channel_id=?,count_hours=?,points_required=?,free_duration_days=?,updated_at=? WHERE id=1",
            (*values.values(), _utc_now()),
        )
        if actor_id is not None:
            db_record_admin_audit_locked(
                conn, int(actor_id), "referral_settings_updated", "referral_settings", 1, values
            )
        conn.commit()
    return db_get_referral_settings()


def db_change_referral_channel(
    new_channel_id: int, actor_id: int | None = None
) -> dict[str, Any] | None:
    """Switch the current channel and queue one notification per affected user."""
    new_channel_id = int(new_channel_id)
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT OR IGNORE INTO referral_settings(id,updated_at) VALUES(1,?)",
            (_utc_now(),),
        )
        current = conn.execute("SELECT channel_id FROM referral_settings WHERE id=1").fetchone()
        old_channel_id = current[0] if current else None
        if old_channel_id is not None and int(old_channel_id) == new_channel_id:
            conn.rollback()
            return None
        now = _utc_now()
        conn.execute(
            "UPDATE referral_settings SET channel_id=?,updated_at=? WHERE id=1",
            (new_channel_id, now),
        )
        cursor = conn.execute(
            "INSERT INTO referral_channel_changes(old_channel_id,new_channel_id,actor_id,created_at) VALUES(?,?,?,?)",
            (old_channel_id, new_channel_id, actor_id, now),
        )
        change_id = int(cursor.lastrowid)
        conn.execute(
            """INSERT OR IGNORE INTO referral_channel_notifications(change_id,user_id)
               SELECT ?, referrer_user_id FROM referral_invite_links
               UNION SELECT ?, referrer_user_id FROM referrals
               UNION SELECT ?, user_id FROM free_subscription_requests
                     WHERE status='pending'""",
            (change_id, change_id, change_id),
        )
        if actor_id is not None:
            db_record_admin_audit_locked(
                conn,
                int(actor_id),
                "referral_channel_changed",
                "referral_settings",
                1,
                {"old_channel_id": old_channel_id, "new_channel_id": new_channel_id},
            )
        affected = int(
            conn.execute(
                "SELECT COUNT(*) FROM referral_channel_notifications WHERE change_id=?",
                (change_id,),
            ).fetchone()[0]
        )
        conn.commit()
        return {
            "id": change_id,
            "old_channel_id": old_channel_id,
            "new_channel_id": new_channel_id,
            "affected_users": affected,
        }


def db_list_referral_channel_notifications(limit: int = 100) -> list[sqlite3.Row]:
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT n.change_id,n.user_id,c.old_channel_id,c.new_channel_id
               FROM referral_channel_notifications AS n
               JOIN referral_channel_changes AS c ON c.id=n.change_id
               WHERE n.status='pending' ORDER BY n.change_id,n.user_id LIMIT ?""",
                (max(1, min(int(limit), 500)),),
            )
            .fetchall()
        )


def db_mark_referral_channel_notification_sent(change_id: int, user_id: int) -> bool:
    with db_lock:
        conn = get_db()
        changed = conn.execute(
            "UPDATE referral_channel_notifications SET status='sent',sent_at=? WHERE change_id=? AND user_id=? AND status='pending'",
            (_utc_now(), int(change_id), int(user_id)),
        ).rowcount
        conn.commit()
        return bool(changed)


def db_get_user_invite_link(referrer_user_id: int, channel_id: int) -> sqlite3.Row | None:
    with db_lock:
        return (
            get_db()
            .execute(
                "SELECT * FROM referral_invite_links WHERE referrer_user_id=? AND channel_id=? AND status='active'",
                (int(referrer_user_id), int(channel_id)),
            )
            .fetchone()
        )


@_rollback_open_transaction_on_error
def db_create_user_invite_link(
    referrer_user_id: int, channel_id: int, invite_link: str
) -> sqlite3.Row:
    if not invite_link or len(invite_link) > 512:
        raise ValueError("رابط الدعوة غير صالح")
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM referral_invite_links WHERE referrer_user_id=? AND channel_id=? AND status='active'",
            (int(referrer_user_id), int(channel_id)),
        ).fetchone()
        if row:
            conn.commit()
            return row
        conn.execute(
            "INSERT INTO referral_invite_links(referrer_user_id,channel_id,invite_link,created_at) VALUES(?,?,?,?)",
            (int(referrer_user_id), int(channel_id), invite_link, _utc_now()),
        )
        row = conn.execute(
            "SELECT * FROM referral_invite_links WHERE id=last_insert_rowid()"
        ).fetchone()
        conn.commit()
        return row


@_rollback_open_transaction_on_error
def db_create_referral_join_request(
    referrer_user_id: int, referred_user_id: int, channel_id: int, invite_link: str
) -> tuple[bool, sqlite3.Row | None]:
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        link = conn.execute(
            "SELECT 1 FROM referral_invite_links WHERE referrer_user_id=? AND channel_id=? AND invite_link=? AND status='active'",
            (int(referrer_user_id), int(channel_id), invite_link),
        ).fetchone()
        if not link:
            conn.rollback()
            return False, None
        old = conn.execute(
            "SELECT * FROM referrals WHERE referred_user_id=? AND channel_id=?",
            (int(referred_user_id), int(channel_id)),
        ).fetchone()
        if old:
            conn.commit()
            return False, old
        conn.execute(
            "INSERT INTO referrals(referrer_user_id,referred_user_id,channel_id,invite_link,requested_at) VALUES(?,?,?,?,?)",
            (
                int(referrer_user_id),
                int(referred_user_id),
                int(channel_id),
                invite_link,
                _utc_now(),
            ),
        )
        row = conn.execute("SELECT * FROM referrals WHERE id=last_insert_rowid()").fetchone()
        conn.commit()
        return True, row


@_rollback_open_transaction_on_error
def db_mark_referral_joined(
    referred_user_id: int, channel_id: int, invite_link: str | None = None
) -> bool:
    """Count a referral once Telegram shows that the requested user joined."""
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        now = _utc_now()
        if invite_link:
            changed = conn.execute(
                """UPDATE referrals
                   SET status='counted', approved_at=COALESCE(approved_at, ?), counted_at=?
                   WHERE referred_user_id=? AND channel_id=? AND invite_link=?
                     AND status='join_requested'""",
                (now, now, int(referred_user_id), int(channel_id), invite_link),
            ).rowcount
        else:
            changed = conn.execute(
                """UPDATE referrals
                   SET status='counted', approved_at=COALESCE(approved_at, ?), counted_at=?
                   WHERE referred_user_id=? AND channel_id=? AND status='join_requested'""",
                (now, now, int(referred_user_id), int(channel_id)),
            ).rowcount
        conn.commit()
        return bool(changed)


@_rollback_open_transaction_on_error
def db_approve_referral(referral_id: int, actor_id: int, count_hours: int | None = None) -> bool:
    """Start the verification window after a channel admin accepts a join request."""
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status FROM referrals WHERE id=?", (int(referral_id),)
            ).fetchone()
            if not row or row["status"] != "join_requested":
                conn.rollback()
                return False
            configured = conn.execute(
                "SELECT count_hours FROM referral_settings WHERE id=1"
            ).fetchone()
            hours = int(count_hours or (configured[0] if configured else 48))
            if not 1 <= hours <= 720:
                raise ValueError("مدة التحقق خارج النطاق الآمن")
            now = datetime.datetime.now(datetime.timezone.utc)
            expires = (now + datetime.timedelta(hours=hours)).isoformat()
            conn.execute(
                "UPDATE referrals SET status='approved_pending',approved_at=?,count_expires_at=? WHERE id=?",
                (now.isoformat(), expires, int(referral_id)),
            )
            db_record_admin_audit_locked(
                conn, int(actor_id), "referral_approved", "referral", referral_id
            )
            conn.commit()
            return True
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise


def db_list_due_referrals(now: str | None = None, limit: int = 200) -> list[sqlite3.Row]:
    now = now or _utc_now()
    with db_lock:
        return get_db().execute(
            "SELECT * FROM referrals WHERE status='approved_pending' AND count_expires_at<=? ORDER BY id LIMIT ?",
            (now, max(1, min(int(limit), 1000))),
        ).fetchall()


@_rollback_open_transaction_on_error
def db_promote_due_referral(referral_id: int, member_present: bool) -> bool:
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status FROM referrals WHERE id=? AND status='approved_pending'",
            (int(referral_id),),
        ).fetchone()
        if not row:
            conn.rollback()
            return False
        status = "counted" if member_present else "revoked"
        now = _utc_now()
        conn.execute(
            "UPDATE referrals SET status=?,counted_at=CASE WHEN ?='counted' THEN ? ELSE counted_at END,revoked_at=CASE WHEN ?='revoked' THEN ? ELSE revoked_at END,revoke_reason=CASE WHEN ?='revoked' THEN 'لم يكتمل الانضمام' ELSE revoke_reason END WHERE id=?",
            (status, status, now, status, now, status, int(referral_id)),
        )
        conn.commit()
        return True


@_rollback_open_transaction_on_error
def db_revoke_referral_if_member_left(referral_id: int) -> bool:
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        changed = conn.execute(
            "UPDATE referrals SET status='revoked',revoked_at=?,revoke_reason='غادر القناة' WHERE id=? AND status='counted'",
            (_utc_now(), int(referral_id)),
        ).rowcount
        conn.commit()
        return bool(changed)


def db_list_active_counted_referrals(limit: int = 500, after_id: int = 0) -> list[sqlite3.Row]:
    with db_lock:
        return (
            get_db()
            .execute(
                "SELECT * FROM referrals WHERE status='counted' AND id>? ORDER BY id LIMIT ?",
                (max(0, int(after_id)), max(1, min(int(limit), 2000))),
            )
            .fetchall()
        )


def db_referral_stats(user_id: int) -> dict[str, int]:
    with db_lock:
        conn = get_db()
        counted = int(
            conn.execute(
                "SELECT COUNT(*) FROM referrals WHERE referrer_user_id=? AND status='counted'",
                (int(user_id),),
            ).fetchone()[0]
        )
        pending = int(
            conn.execute(
                "SELECT COUNT(*) FROM referrals WHERE referrer_user_id=? AND status IN ('join_requested','approved_pending')",
                (int(user_id),),
            ).fetchone()[0]
        )
        revoked = int(
            conn.execute(
                "SELECT COUNT(*) FROM referrals WHERE referrer_user_id=? AND status='revoked'",
                (int(user_id),),
            ).fetchone()[0]
        )
        used = int(
            conn.execute(
                "SELECT COALESCE(SUM(points_reserved),0) FROM free_subscription_requests WHERE user_id=? AND status='approved'",
                (int(user_id),),
            ).fetchone()[0]
        )
        return {
            "counted": counted,
            "pending": pending,
            "revoked": revoked,
            "used": used,
            "available": max(0, counted - used),
        }


def db_list_user_referrals(user_id: int, limit: int = 10, offset: int = 0) -> list[sqlite3.Row]:
    """Return only safe referral fields for the referrer-facing details view."""
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT id,status,requested_at,approved_at,count_expires_at,counted_at,revoked_at
               FROM referrals WHERE referrer_user_id=? ORDER BY id DESC LIMIT ? OFFSET ?""",
                (int(user_id), max(1, min(int(limit), 50)), max(0, int(offset))),
            )
            .fetchall()
        )


def db_count_user_referrals(user_id: int) -> int:
    with db_lock:
        return int(
            get_db()
            .execute("SELECT COUNT(*) FROM referrals WHERE referrer_user_id=?", (int(user_id),))
            .fetchone()[0]
        )


@_rollback_open_transaction_on_error
def db_create_free_subscription_request(user_id: int) -> tuple[bool, sqlite3.Row | None, str]:
    settings = db_get_referral_settings()
    if not settings.get("enabled") or not settings.get("channel_id"):
        return False, None, "نظام الاشتراك المجاني غير متاح حاليًا"
    required = int(settings["points_required"])
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM free_subscription_requests WHERE user_id=? AND status='pending'",
            (int(user_id),),
        ).fetchone():
            conn.rollback()
            return False, None, "لديك طلب معلق بالفعل"
        counted = int(
            conn.execute(
                "SELECT COUNT(*) FROM referrals WHERE referrer_user_id=? AND status='counted'",
                (int(user_id),),
            ).fetchone()[0]
        )
        used = int(
            conn.execute(
                "SELECT COALESCE(SUM(points_reserved),0) FROM free_subscription_requests WHERE user_id=? AND status='approved'",
                (int(user_id),),
            ).fetchone()[0]
        )
        if counted - used < required:
            conn.rollback()
            return False, None, "النقاط المحتسبة غير كافية"
        conn.execute(
            "INSERT INTO free_subscription_requests(user_id,points_reserved,duration_days,created_at) VALUES(?,?,?,?)",
            (int(user_id), required, int(settings["free_duration_days"]), _utc_now()),
        )
        row = conn.execute(
            "SELECT * FROM free_subscription_requests WHERE id=last_insert_rowid()"
        ).fetchone()
        conn.commit()
        return True, row, ""


@_rollback_open_transaction_on_error
def db_decide_free_subscription_request(
    request_id: int, actor_id: int, approved: bool, reason: str = ""
) -> bool:
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM free_subscription_requests WHERE id=? AND status='pending'",
            (int(request_id),),
        ).fetchone()
        if not row:
            conn.rollback()
            return False
        if approved:
            counted = int(
                conn.execute(
                    "SELECT COUNT(*) FROM referrals WHERE referrer_user_id=? AND status='counted'",
                    (row["user_id"],),
                ).fetchone()[0]
            )
            used = int(
                conn.execute(
                    "SELECT COALESCE(SUM(points_reserved),0) FROM free_subscription_requests WHERE user_id=? AND status='approved'",
                    (row["user_id"],),
                ).fetchone()[0]
            )
            if counted - used < int(row["points_reserved"]):
                conn.rollback()
                return False
        conn.execute(
            "UPDATE free_subscription_requests SET status=?,actor=?,decided_at=?,reject_reason=? WHERE id=? AND status='pending'",
            (
                "approved" if approved else "rejected",
                int(actor_id),
                _utc_now(),
                reason[:500],
                int(request_id),
            ),
        )
        db_record_admin_audit_locked(
            conn,
            int(actor_id),
            "free_subscription_approved" if approved else "free_subscription_rejected",
            "free_subscription_request",
            request_id,
        )
        conn.commit()
        return True


@_rollback_open_transaction_on_error
def db_revert_free_subscription_request(request_id: int, actor_id: int, reason: str) -> bool:
    """Return an approved claim to pending when granting the subscription fails."""
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        changed = conn.execute(
            """UPDATE free_subscription_requests
               SET status='pending',actor=NULL,decided_at=NULL,reject_reason=?
               WHERE id=? AND status='approved' AND actor=?""",
            (str(reason or "")[:500], int(request_id), int(actor_id)),
        ).rowcount
        if changed:
            db_record_admin_audit_locked(
                conn,
                int(actor_id),
                "free_subscription_grant_failed_reverted",
                "free_subscription_request",
                request_id,
                {"reason": str(reason or "")[:500]},
            )
        conn.commit()
        return bool(changed)


def db_list_free_subscription_requests(
    status: str = "pending", limit: int = 100
) -> list[sqlite3.Row]:
    with db_lock:
        return (
            get_db()
            .execute(
                "SELECT * FROM free_subscription_requests WHERE status=? ORDER BY id LIMIT ?",
                (status, max(1, min(int(limit), 500))),
            )
            .fetchall()
        )


def db_get_free_subscription_request(request_id: int) -> sqlite3.Row | None:
    with db_lock:
        return (
            get_db()
            .execute("SELECT * FROM free_subscription_requests WHERE id=?", (int(request_id),))
            .fetchone()
        )


def db_list_referrals(
    status: str = "join_requested", limit: int = 100, offset: int = 0
) -> list[sqlite3.Row]:
    allowed = {"join_requested", "approved_pending", "counted", "revoked", "rejected"}
    if status not in allowed:
        raise ValueError("Unsupported referral status")
    with db_lock:
        return (
            get_db()
            .execute(
                "SELECT * FROM referrals WHERE status=? ORDER BY id LIMIT ? OFFSET ?",
                (status, max(1, min(int(limit), 10000)), max(0, int(offset))),
            )
            .fetchall()
        )


def db_count_referrals(status: str) -> int:
    allowed = {"join_requested", "approved_pending", "counted", "revoked", "rejected"}
    if status not in allowed:
        raise ValueError("Unsupported referral status")
    with db_lock:
        return int(
            get_db()
            .execute("SELECT COUNT(*) FROM referrals WHERE status=?", (status,))
            .fetchone()[0]
        )


def db_count_free_subscription_requests(status: str = "pending") -> int:
    if status not in {"pending", "approved", "rejected"}:
        raise ValueError("Unsupported free-subscription request status")
    with db_lock:
        return int(
            get_db()
            .execute("SELECT COUNT(*) FROM free_subscription_requests WHERE status=?", (status,))
            .fetchone()[0]
        )


# Gift subscription codes -------------------------------------------------
def db_create_gift_code(
    code: str,
    duration_days: int,
    max_uses: int,
    actor_id: int,
    offer_url: str = "",
) -> dict[str, Any]:
    code = " ".join(str(code or "").upper().split())
    offer_url = str(offer_url or "").strip()
    if not 2 <= len(code) <= 80 or "\n" in code or "\r" in code:
        raise ValueError("Invalid gift code")
    if offer_url:
        valid_duration = int(duration_days) == 0
    else:
        valid_duration = 1 <= int(duration_days) <= 3650
    if not valid_duration or not 1 <= int(max_uses) <= 100000:
        raise ValueError("Invalid gift code limits")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """INSERT INTO gift_subscription_codes
                   (code,duration_days,max_uses,offer_url,created_by,created_at)
                   VALUES (?,?,?,?,?,?)""",
                (code, int(duration_days), int(max_uses), offer_url, int(actor_id), now),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {
        "code": code,
        "duration_days": int(duration_days),
        "max_uses": int(max_uses),
        "offer_url": offer_url,
    }


def db_redeem_gift_code(
    code: str, user_id: int, actor_id: int | None = None
) -> tuple[str, dict[str, Any] | None]:
    """Redeem an ordinary gift immediately; reserve offer gifts until completion."""
    code = " ".join(str(code or "").upper().split())
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM gift_subscription_requests WHERE code=? AND user_id=?", (code, int(user_id))
            ).fetchone()
            if existing:
                if str(existing["status"]) == "pending":
                    gift = conn.execute(
                        "SELECT * FROM gift_subscription_codes WHERE code=? AND status='active'",
                        (code,),
                    ).fetchone()
                    conn.commit()
                    return ("accepted", dict(gift)) if gift else ("already_used", dict(existing))
                conn.rollback()
                return "already_used", dict(existing)
            gift = conn.execute(
                "SELECT * FROM gift_subscription_codes WHERE code=? AND status='active'", (code,)
            ).fetchone()
            if not gift:
                conn.rollback()
                return "invalid", None
            if int(gift["used_count"]) >= int(gift["max_uses"]):
                conn.rollback()
                return "full", dict(gift)
            offer_id = _gift_offer_id(conn, str(gift["offer_url"])) if gift["offer_url"] else None
            if gift["offer_url"] and offer_id is None:
                conn.rollback()
                logger.warning("Gift code %s has an unresolvable offer URL", code)
                return "invalid", None
            is_offer = bool(gift["offer_url"])
            conn.execute(
                """INSERT INTO gift_subscription_requests
                   (code,user_id,offer_id,status,created_at,decided_at,decided_by)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    code,
                    int(user_id),
                    offer_id,
                    "pending" if is_offer else "approved",
                    now,
                    None if is_offer else now,
                    None if is_offer else int(actor_id or user_id),
                ),
            )
            if not is_offer:
                conn.execute("UPDATE gift_subscription_codes SET used_count=used_count+1 WHERE code=?", (code,))
            conn.commit()
            return "accepted", {
                **dict(gift),
                "offer_id": offer_id,
                "used_count": int(gift["used_count"]) + (0 if is_offer else 1),
            }
        except Exception:
            conn.rollback()
            raise


def db_get_monitoring_enabled() -> bool:
    """Return whether ordinary user messages are forwarded to administrators."""
    with db_lock:
        row = get_db().execute(
            "SELECT setting_value FROM bot_settings WHERE setting_key='monitoring_enabled'"
        ).fetchone()
        return True if row is None else str(row[0]).strip() != "0"


def db_set_monitoring_enabled(enabled: bool) -> bool:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    value = "1" if enabled else "0"
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO bot_settings(setting_key,setting_value,updated_at)
               VALUES ('monitoring_enabled',?,?)
               ON CONFLICT(setting_key) DO UPDATE SET
                   setting_value=excluded.setting_value,updated_at=excluded.updated_at""",
            (value, now),
        )
        conn.commit()
    return bool(enabled)


def db_enqueue_background_job(
    job_type: str,
    payload: dict[str, Any],
    *,
    unique_key: str | None = None,
    run_after: str | None = None,
) -> int | None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            """INSERT OR IGNORE INTO background_jobs
               (job_type,payload_json,unique_key,run_after,created_at)
               VALUES (?,?,?,?,?)""",
            (
                str(job_type),
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                unique_key,
                run_after or now,
                now,
            ),
        )
        conn.commit()
        return int(cursor.lastrowid) if cursor.rowcount else None


def db_claim_background_jobs(limit: int = 25) -> list[dict[str, Any]]:
    now = datetime.datetime.now(datetime.timezone.utc)
    now_text = now.isoformat()
    stale_before = (now - datetime.timedelta(minutes=10)).isoformat()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """UPDATE background_jobs
                   SET status='pending',locked_at=NULL
                   WHERE status='running' AND locked_at < ?""",
                (stale_before,),
            )
            rows = conn.execute(
                """SELECT * FROM background_jobs
                   WHERE status='pending' AND run_after <= ?
                   ORDER BY id LIMIT ?""",
                (now_text, max(1, min(int(limit), 100))),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE background_jobs SET status='running',locked_at=? WHERE id=?",
                    (now_text, int(row["id"])),
                )
            conn.commit()
            return [dict(row) for row in rows]
        except Exception:
            conn.rollback()
            raise


def db_complete_background_job(job_id: int) -> None:
    with db_lock:
        conn = get_db()
        conn.execute("DELETE FROM background_jobs WHERE id=?", (int(job_id),))
        conn.commit()


def db_fail_background_job(job_id: int, error: str, max_attempts: int = 8) -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    with db_lock:
        conn = get_db()
        row = conn.execute(
            "SELECT attempts FROM background_jobs WHERE id=?", (int(job_id),)
        ).fetchone()
        attempts = int(row[0]) + 1 if row else max_attempts
        if attempts >= max_attempts:
            conn.execute(
                """UPDATE background_jobs
                   SET status='failed',attempts=?,last_error=?,locked_at=NULL
                   WHERE id=?""",
                (attempts, str(error)[:500], int(job_id)),
            )
        else:
            delay = min(300, 2 ** min(attempts, 8))
            conn.execute(
                """UPDATE background_jobs
                   SET status='pending',attempts=?,run_after=?,last_error=?,locked_at=NULL
                   WHERE id=?""",
                (
                    attempts,
                    (now + datetime.timedelta(seconds=delay)).isoformat(),
                    str(error)[:500],
                    int(job_id),
                ),
            )
        conn.commit()


def db_count_gift_codes() -> int:
    with db_lock:
        return int(get_db().execute("SELECT COUNT(*) FROM gift_subscription_codes").fetchone()[0])


def db_list_gift_code_history(
    code_limit: int = 25,
    users_per_code: int = 50,
    offset: int = 0,
    user_offset: int = 0,
    request_group: str = "completed",
) -> list[dict[str, Any]]:
    """Return code history with a paged completed or phone-verified user list."""
    if request_group not in {"completed", "verified"}:
        raise ValueError("Unsupported gift request group")
    with db_lock:
        conn = get_db()
        code_offset = max(0, int(offset))
        codes = conn.execute(
            "SELECT * FROM gift_subscription_codes ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (max(1, min(int(code_limit), 100)), code_offset),
        ).fetchall()
        result = []
        for code in codes:
            status_clause = (
                "r.status='approved'"
                if request_group == "completed"
                else "r.status='pending' AND TRIM(COALESCE(r.phone,''))<>''"
            )
            requests = conn.execute(
                """SELECT r.id,r.user_id,r.status,r.created_at,r.decided_at,
                          COALESCE(NULLIF(r.phone,''),u.phone,'') AS phone,
                          u.username,u.first_name,u.last_name
                   FROM gift_subscription_requests r LEFT JOIN users u ON u.user_id=r.user_id
                   WHERE r.code=? AND """ + status_clause + " ORDER BY r.id DESC LIMIT ? OFFSET ?",
                (
                    code["code"],
                    max(1, min(int(users_per_code), 100)),
                    max(0, int(user_offset)),
                ),
            ).fetchall()
            request_count = conn.execute(
                "SELECT COUNT(*) FROM gift_subscription_requests r WHERE r.code=? AND "
                + status_clause,
                (code["code"],),
            ).fetchone()[0]
            verified_count = conn.execute(
                """SELECT COUNT(*) FROM gift_subscription_requests
                   WHERE code=? AND status='pending' AND TRIM(COALESCE(phone,''))<>''""",
                (code["code"],),
            ).fetchone()[0]
            completed_count = conn.execute(
                "SELECT COUNT(*) FROM gift_subscription_requests WHERE code=? AND status='approved'",
                (code["code"],),
            ).fetchone()[0]
            result.append(
                {
                    "code": dict(code),
                    "requests": [dict(row) for row in requests],
                    "request_count": int(request_count),
                    "completed_count": int(completed_count),
                    "verified_count": int(verified_count),
                }
            )
        return result


def db_save_user_phone(user_id: int, phone: str) -> None:
    with db_lock:
        conn = get_db()
        conn.execute("UPDATE users SET phone=? WHERE user_id=?", (str(phone)[:64], int(user_id)))
        conn.commit()


def db_mark_phone_confirmation_keyboard_shown(user_id: int) -> None:
    with db_lock:
        conn = get_db()
        conn.execute(
            "INSERT INTO phone_confirmation_keyboard_pending(user_id, shown_at) VALUES(?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET shown_at=excluded.shown_at",
            (int(user_id), datetime.datetime.now(datetime.timezone.utc).isoformat()),
        )
        conn.commit()


def db_clear_phone_confirmation_keyboard(user_id: int) -> None:
    with db_lock:
        conn = get_db()
        conn.execute(
            "DELETE FROM phone_confirmation_keyboard_pending WHERE user_id=?",
            (int(user_id),),
        )
        conn.commit()


def db_is_phone_confirmation_keyboard_pending(user_id: int) -> bool:
    with db_lock:
        return bool(
            get_db().execute(
                "SELECT 1 FROM phone_confirmation_keyboard_pending WHERE user_id=?",
                (int(user_id),),
            ).fetchone()
        )


def db_list_phone_confirmation_keyboard_users(limit: int = 5000) -> list[int]:
    with db_lock:
        rows = get_db().execute(
            "SELECT user_id FROM phone_confirmation_keyboard_pending ORDER BY shown_at LIMIT ?",
            (max(1, min(int(limit), 10000)),),
        ).fetchall()
        return [int(row[0]) for row in rows]


def db_has_approved_gift_request(user_id: int) -> bool:
    with db_lock:
        return bool(get_db().execute(
            "SELECT 1 FROM gift_subscription_requests WHERE user_id=? AND status IN ('approved','pending') AND phone='' LIMIT 1",
            (int(user_id),),
        ).fetchone())


def db_get_approved_gift_offer(user_id: int) -> str | None:
    """Return an offer URL awaiting phone verification for this user, if any."""
    with db_lock:
        row = get_db().execute(
            """SELECT c.offer_url
               FROM gift_subscription_requests r
               JOIN gift_subscription_codes c ON c.code=r.code
               WHERE r.user_id=? AND r.status IN ('approved','pending') AND r.phone='' AND c.offer_url<>''
               ORDER BY r.id DESC LIMIT 1""",
            (int(user_id),),
        ).fetchone()
        return str(row[0]) if row and row[0] else None


def db_record_gift_phone(user_id: int, phone: str) -> None:
    with db_lock:
        conn = get_db()
        conn.execute(
            "UPDATE gift_subscription_requests SET phone=? WHERE user_id=? AND status IN ('approved','pending') AND phone=''",
            (str(phone)[:64], int(user_id)),
        )
        conn.commit()


def db_get_referral_promoter_stats(limit: int = 25, offset: int = 0) -> list[sqlite3.Row]:
    """Return promoters ranked by verified counted referrals, including active invite links."""
    with db_lock:
        return (
            get_db()
            .execute(
                """SELECT l.referrer_user_id,l.invite_link,l.channel_id,l.created_at,l.status,
                      COUNT(CASE WHEN r.status='counted' THEN 1 END) AS counted,
                      COUNT(CASE WHEN r.status IN ('join_requested','approved_pending') THEN 1 END) AS pending,
                      COUNT(r.id) AS total
               FROM referral_invite_links l LEFT JOIN referrals r
                 ON r.referrer_user_id=l.referrer_user_id AND r.channel_id=l.channel_id
               GROUP BY l.id ORDER BY counted DESC,total DESC,l.created_at ASC
               LIMIT ? OFFSET ?""",
                (max(1, min(int(limit), 50)), max(0, int(offset))),
            )
            .fetchall()
        )
