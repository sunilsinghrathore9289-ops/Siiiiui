import aiosqlite
import json
import os
from config import DATA_DIR

DB_PATH = os.path.join(DATA_DIR, "bot.db")


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                user_id     INTEGER PRIMARY KEY,
                username    TEXT,
                phone       TEXT,
                state       TEXT DEFAULT 'idle',
                phone_code_hash TEXT,
                is_banned   INTEGER DEFAULT 0,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS accounts (
                user_id     INTEGER PRIMARY KEY,
                phone       TEXT NOT NULL,
                added_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS messages (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id              INTEGER NOT NULL,
                content              TEXT,
                media_path           TEXT,
                media_type           TEXT,
                link_preview_disabled INTEGER DEFAULT 0,
                created_at           TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS campaigns (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                status      TEXT DEFAULT 'idle',
                total       INTEGER DEFAULT 0,
                sent        INTEGER DEFAULT 0,
                started_at  TIMESTAMP,
                updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS premium (
                user_id     INTEGER PRIMARY KEY,
                plan_key    TEXT,
                days        INTEGER,
                starts_at   TIMESTAMP,
                expires_at  TIMESTAMP,
                is_active   INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS payments (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                plan_key    TEXT NOT NULL,
                amount      INTEGER NOT NULL,
                utr         TEXT,
                status      TEXT DEFAULT 'pending',
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                reviewed_at TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS gift_codes (
                code        TEXT PRIMARY KEY,
                days        INTEGER NOT NULL,
                max_uses    INTEGER DEFAULT 1,
                used        INTEGER DEFAULT 0,
                used_by     INTEGER,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS stats (
                user_id     INTEGER PRIMARY KEY,
                total_sent  INTEGER DEFAULT 0,
                plans_bought INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS settings (
                key         TEXT PRIMARY KEY,
                value       TEXT
            );

            CREATE TABLE IF NOT EXISTS admins (
                user_id     INTEGER PRIMARY KEY,
                added_by    INTEGER,
                added_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS custom_buttons (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                label       TEXT NOT NULL,
                url         TEXT NOT NULL,
                position    INTEGER DEFAULT 0,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS referrals (
                referred_user_id  INTEGER PRIMARY KEY,
                referrer_id       INTEGER NOT NULL,
                status            TEXT DEFAULT 'pending',
                account_added     INTEGER DEFAULT 0,
                dm_sent           INTEGER DEFAULT 0,
                created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                completed_at      TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS user_private_joins (
                user_id      INTEGER NOT NULL,
                channel_link TEXT NOT NULL,
                joined_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, channel_link)
            );

            CREATE TABLE IF NOT EXISTS used_utrs (
                utr         TEXT PRIMARY KEY,
                user_id     INTEGER NOT NULL,
                used_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        await db.commit()
        await db.executescript("""
            CREATE TABLE IF NOT EXISTS auto_reply (
                user_id      INTEGER PRIMARY KEY,
                media_type   TEXT DEFAULT 'text',
                file_id      TEXT,
                content      TEXT,
                enabled      INTEGER DEFAULT 1,
                created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        await db.commit()
        await db.executescript("""
            CREATE TABLE IF NOT EXISTS channel_promo_orders (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id         INTEGER NOT NULL,
                channel_link    TEXT NOT NULL,
                member_count    INTEGER NOT NULL,
                price_per_member REAL NOT NULL,
                total_price     REAL NOT NULL,
                order_id        TEXT NOT NULL,
                utr             TEXT,
                status          TEXT DEFAULT 'pending',
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                reviewed_at     TIMESTAMP
            );
        """)
        await db.commit()
        # Migrations for existing databases
        for migration in [
            "ALTER TABLE gift_codes ADD COLUMN max_uses INTEGER DEFAULT 1",
            "ALTER TABLE messages ADD COLUMN link_preview_disabled INTEGER DEFAULT 0",
            "CREATE TABLE IF NOT EXISTS used_utrs (utr TEXT PRIMARY KEY, user_id INTEGER NOT NULL, used_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "ALTER TABLE payments ADD COLUMN order_id TEXT DEFAULT ''",
            "ALTER TABLE payments ADD COLUMN screenshot_file_id TEXT",
            "ALTER TABLE channel_promo_orders ADD COLUMN screenshot_file_id TEXT",
            "ALTER TABLE users ADD COLUMN jd_free_dm_used INTEGER DEFAULT 0",
            "ALTER TABLE messages ADD COLUMN reply_to_index INTEGER DEFAULT NULL",
            # Premium improvements: store amount paid and track expiry notification
            "ALTER TABLE premium ADD COLUMN amount_paid REAL DEFAULT 0",
            "ALTER TABLE premium ADD COLUMN expiry_notified INTEGER DEFAULT 0",
            # Ads feature — CREATE TABLE must come before the ALTER so fresh installs
            # get the column directly; the ALTER is kept so existing DBs are upgraded.
            """CREATE TABLE IF NOT EXISTS ads (
                user_id       INTEGER PRIMARY KEY,
                media_type    TEXT DEFAULT 'text',
                file_id       TEXT,
                content       TEXT,
                target        TEXT DEFAULT 'both',
                delay_minutes INTEGER DEFAULT 5,
                link_preview  INTEGER DEFAULT 0,
                is_active     INTEGER DEFAULT 1,
                created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            # For existing installs created before link_preview was added to the DDL
            "ALTER TABLE ads ADD COLUMN link_preview INTEGER DEFAULT 0",
            # Store JSON-encoded PTB entities so ads preserve all Telegram formatting
            "ALTER TABLE ads ADD COLUMN entities TEXT DEFAULT NULL",
            # Ads Logs
            """CREATE TABLE IF NOT EXISTS ad_logs (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id       INTEGER NOT NULL,
                run_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                delay_minutes INTEGER DEFAULT 5,
                target        TEXT DEFAULT 'both',
                total_chats   INTEGER DEFAULT 0,
                sent_chats    INTEGER DEFAULT 0,
                failed_chats  INTEGER DEFAULT 0,
                total_groups  INTEGER DEFAULT 0,
                sent_groups   INTEGER DEFAULT 0,
                failed_groups INTEGER DEFAULT 0
            )""",
            """CREATE TABLE IF NOT EXISTS ad_log_failures (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                log_id  INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                name    TEXT,
                reason  TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS ad_log_replies (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                log_id      INTEGER,
                from_user   TEXT,
                chat_name   TEXT,
                detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS ad_log_mentions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                log_id      INTEGER,
                from_user   TEXT,
                chat_name   TEXT,
                detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            # ── Agent Management System ────────────────────────────────────────
            """CREATE TABLE IF NOT EXISTS agents (
                user_id  INTEGER PRIMARY KEY,
                username TEXT DEFAULT '',
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS agent_orders (
                id                       INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id                 INTEGER NOT NULL,
                channel_link             TEXT NOT NULL,
                member_target            INTEGER NOT NULL,
                payment_amount           REAL NOT NULL,
                status                   TEXT DEFAULT 'pending',
                completion_screenshot_id TEXT,
                payment_qr_id            TEXT,
                payment_screenshot_id    TEXT,
                created_at               TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at               TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
        ]:
            try:
                await db.execute(migration)
                await db.commit()
            except Exception:
                pass


# ── Auto Reply ────────────────────────────────────────────────────────────────
async def get_auto_reply(user_id):
    return await _fetchone(
        "SELECT * FROM auto_reply WHERE user_id=? AND enabled=1", (user_id,)
    )


async def set_auto_reply(user_id, media_type: str, file_id: str | None, content: str | None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO auto_reply (user_id, media_type, file_id, content, enabled)
            VALUES (?, ?, ?, ?, 1)
            ON CONFLICT(user_id) DO UPDATE SET
                media_type=excluded.media_type,
                file_id=excluded.file_id,
                content=excluded.content,
                enabled=1,
                created_at=CURRENT_TIMESTAMP
        """, (user_id, media_type, file_id, content))
        await db.commit()


async def delete_auto_reply(user_id):
    await _execute("UPDATE auto_reply SET enabled=0 WHERE user_id=?", (user_id,))


async def _fetchone(query, params=()):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(query, params) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def _fetchall(query, params=()):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(query, params) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


async def _execute(query, params=()):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(query, params)
        await db.commit()


# ── Users ─────────────────────────────────────────────────────────────────────
async def get_user(user_id):
    return await _fetchone("SELECT * FROM users WHERE user_id=?", (user_id,))


async def upsert_user(user_id, **fields):
    existing = await get_user(user_id)
    if existing:
        if not fields:
            return
        set_clause = ", ".join(f"{k}=?" for k in fields)
        await _execute(f"UPDATE users SET {set_clause} WHERE user_id=?",
                       list(fields.values()) + [user_id])
    else:
        fields["user_id"] = user_id
        cols = ", ".join(fields.keys())
        ph = ", ".join("?" for _ in fields)
        await _execute(f"INSERT INTO users ({cols}) VALUES ({ph})", list(fields.values()))


async def get_all_users():
    return await _fetchall("SELECT * FROM users ORDER BY created_at DESC")


async def ban_user(user_id, banned=True):
    await _execute("UPDATE users SET is_banned=? WHERE user_id=?", (1 if banned else 0, user_id))


# ── Accounts ──────────────────────────────────────────────────────────────────
async def get_account(user_id):
    return await _fetchone("SELECT * FROM accounts WHERE user_id=?", (user_id,))


async def add_account(user_id, phone):
    existing = await get_account(user_id)
    if existing:
        await _execute("UPDATE accounts SET phone=?, added_at=CURRENT_TIMESTAMP WHERE user_id=?",
                       (phone, user_id))
    else:
        await _execute("INSERT INTO accounts (user_id, phone) VALUES (?,?)", (user_id, phone))


async def remove_account(user_id):
    await _execute("DELETE FROM accounts WHERE user_id=?", (user_id,))


# ── Messages ──────────────────────────────────────────────────────────────────
async def get_user_messages(user_id):
    return await _fetchall("SELECT * FROM messages WHERE user_id=? ORDER BY id", (user_id,))


async def add_message(user_id, content=None, media_path=None, media_type=None,
                      link_preview_disabled=False, reply_to_index=None):
    await _execute(
        "INSERT INTO messages (user_id, content, media_path, media_type, "
        "link_preview_disabled, reply_to_index) VALUES (?,?,?,?,?,?)",
        (user_id, content, media_path, media_type,
         1 if link_preview_disabled else 0, reply_to_index)
    )


async def clear_messages(user_id):
    await _execute("DELETE FROM messages WHERE user_id=?", (user_id,))


# ── Campaigns ─────────────────────────────────────────────────────────────────
async def get_campaign(user_id):
    return await _fetchone(
        "SELECT * FROM campaigns WHERE user_id=? ORDER BY id DESC LIMIT 1", (user_id,))


async def create_campaign(user_id):
    await _execute(
        "INSERT INTO campaigns (user_id, status, started_at) VALUES (?,?,CURRENT_TIMESTAMP)",
        (user_id, "running"))
    return await get_campaign(user_id)


async def update_campaign(user_id, **fields):
    camp = await get_campaign(user_id)
    if not camp:
        return
    set_clause = ", ".join(f"{k}=?" for k in fields)
    await _execute(
        f"UPDATE campaigns SET {set_clause}, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        list(fields.values()) + [camp["id"]])


# ── Premium ───────────────────────────────────────────────────────────────────
async def get_premium(user_id):
    return await _fetchone("SELECT * FROM premium WHERE user_id=?", (user_id,))


async def set_premium(user_id, plan_key, days, amount_paid: float = 0):
    """
    Activate or renew premium for a user.

    Uses hours instead of days to avoid SQLite rounding issues that caused
    1-day plans to expire immediately (e.g. '+1 days' at 23:59 UTC could
    expire within seconds on some SQLite builds). Storing as hours ensures
    a 1-day plan always grants exactly 24 hours.
    """
    hours = int(round(float(days) * 24))
    await _execute("""
        INSERT INTO premium (user_id, plan_key, days, starts_at, expires_at, is_active, amount_paid, expiry_notified)
        VALUES (?, ?, ?,
            CURRENT_TIMESTAMP,
            datetime(CURRENT_TIMESTAMP, '+' || ? || ' hours'),
            1, ?, 0)
        ON CONFLICT(user_id) DO UPDATE SET
            plan_key=excluded.plan_key,
            days=excluded.days,
            starts_at=excluded.starts_at,
            expires_at=excluded.expires_at,
            is_active=1,
            amount_paid=excluded.amount_paid,
            expiry_notified=0
    """, (user_id, plan_key, days, hours, amount_paid))


async def check_premium_active(user_id):
    row = await _fetchone(
        "SELECT * FROM premium WHERE user_id=? AND is_active=1 AND expires_at > CURRENT_TIMESTAMP",
        (user_id,))
    return row is not None


# ── Payments ──────────────────────────────────────────────────────────────────
async def create_payment(user_id, plan_key, amount, order_id: str = ""):
    await _execute(
        "INSERT INTO payments (user_id, plan_key, amount, order_id) VALUES (?,?,?,?)",
        (user_id, plan_key, amount, order_id))
    return await _fetchone(
        "SELECT * FROM payments WHERE user_id=? ORDER BY id DESC LIMIT 1", (user_id,))


async def update_payment(payment_id, **fields):
    set_clause = ", ".join(f"{k}=?" for k in fields)
    await _execute(
        f"UPDATE payments SET {set_clause} WHERE id=?",
        list(fields.values()) + [payment_id])


async def get_pending_payments():
    return await _fetchall(
        "SELECT p.*, u.username FROM payments p LEFT JOIN users u ON p.user_id=u.user_id "
        "WHERE p.status='pending' ORDER BY p.created_at")


async def get_all_payments():
    return await _fetchall(
        "SELECT p.*, u.username FROM payments p LEFT JOIN users u ON p.user_id=u.user_id "
        "ORDER BY p.created_at DESC")


async def get_payment(payment_id):
    return await _fetchone("SELECT * FROM payments WHERE id=?", (payment_id,))


# ── Stats ─────────────────────────────────────────────────────────────────────
async def get_stats(user_id):
    return await _fetchone("SELECT * FROM stats WHERE user_id=?", (user_id,))


async def increment_sent(user_id, count=1):
    existing = await get_stats(user_id)
    if existing:
        await _execute("UPDATE stats SET total_sent=total_sent+? WHERE user_id=?", (count, user_id))
    else:
        await _execute("INSERT INTO stats (user_id, total_sent) VALUES (?,?)", (user_id, count))


async def increment_plans(user_id):
    existing = await get_stats(user_id)
    if existing:
        await _execute("UPDATE stats SET plans_bought=plans_bought+1 WHERE user_id=?", (user_id,))
    else:
        await _execute("INSERT INTO stats (user_id, plans_bought) VALUES (?,1)", (user_id,))


# ── Gift codes ────────────────────────────────────────────────────────────────
async def create_gift_code(code, days, max_uses=1):
    await _execute(
        "INSERT INTO gift_codes (code, days, max_uses) VALUES (?,?,?)",
        (code, days, max_uses)
    )


async def use_gift_code(code, user_id):
    row = await _fetchone(
        "SELECT * FROM gift_codes WHERE code=? AND used < max_uses", (code,))
    if not row:
        return None
    await _execute(
        "UPDATE gift_codes SET used=used+1, used_by=? WHERE code=?", (user_id, code))
    return row


# ── Custom Buttons ────────────────────────────────────────────────────────────
async def get_custom_buttons() -> list:
    return await _fetchall(
        "SELECT * FROM custom_buttons ORDER BY position ASC, id ASC")


async def add_custom_button(label: str, url: str) -> dict:
    await _execute(
        "INSERT INTO custom_buttons (label, url, position) VALUES (?,?,?)",
        (label, url, int(1e9))
    )
    return await _fetchone(
        "SELECT * FROM custom_buttons ORDER BY id DESC LIMIT 1")


async def remove_custom_button(button_id: int):
    await _execute("DELETE FROM custom_buttons WHERE id=?", (button_id,))


# ── Settings ──────────────────────────────────────────────────────────────────
async def get_setting(key: str, default=None):
    row = await _fetchone("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else default


async def set_setting(key: str, value: str):
    await _execute("""
        INSERT INTO settings (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
    """, (key, value))


# ── Plans (DB-backed, falls back to config defaults) ──────────────────────────
async def get_plans() -> dict:
    """Return active plans dict. Falls back to config.PLANS if none saved in DB."""
    from config import PLANS as _DEF
    raw = await get_setting("plans", None)
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            pass
    return {k: dict(v) for k, v in _DEF.items()}


async def save_plans(plans: dict):
    """Persist plans dict to the settings table."""
    await set_setting("plans", json.dumps(plans))


async def get_force_join_channels() -> list:
    raw = await get_setting("force_join_channels", "[]")
    try:
        return json.loads(raw)
    except Exception:
        return []


def _is_private_channel_link(text: str) -> bool:
    """Return True if the text looks like a private Telegram invite link."""
    return ("t.me/+" in text or "t.me/joinchat/" in text
            or text.startswith("https://t.me/+") or "joinchat" in text)


def normalize_channel_input(text: str) -> str:
    """
    Normalize admin input into a stored key.
    Private invite links → kept as full https:// URL.
    Public usernames    → stripped of @ and spaces.
    """
    text = text.strip()
    # Ensure invite links always start with https://
    if _is_private_channel_link(text):
        if not text.startswith("http"):
            text = "https://" + text
        return text
    # Public username: strip leading @
    return text.lstrip("@")


async def add_force_join_channel(channel: str):
    channel = normalize_channel_input(channel)
    channels = await get_force_join_channels()
    if channel and channel not in channels:
        channels.append(channel)
        await set_setting("force_join_channels", json.dumps(channels))
    return channels


async def remove_force_join_channel_by_index(index: int):
    """Remove the channel at position `index` in the list."""
    channels = await get_force_join_channels()
    if 0 <= index < len(channels):
        channels.pop(index)
        await set_setting("force_join_channels", json.dumps(channels))
    return channels


async def remove_force_join_channel(channel: str):
    """Legacy: remove by exact string match (kept for compatibility)."""
    channels = await get_force_join_channels()
    channels = [c for c in channels if c.lower() != channel.lower()]
    await set_setting("force_join_channels", json.dumps(channels))
    return channels


# ── Private-channel join tracking (trust-based, bot can't verify otherwise) ────
async def get_jd_free_dm_used(user_id: int) -> bool:
    """Return True if this user has already consumed their one-time free JD allowance."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT jd_free_dm_used FROM users WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
            return bool(row and row[0])


async def set_jd_free_dm_used(user_id: int):
    """Mark the user as having consumed their one-time free JD allowance."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET jd_free_dm_used = 1 WHERE user_id = ?", (user_id,)
        )
        await db.commit()


async def mark_private_joined(user_id: int, channel_link: str):
    await _execute("""
        INSERT INTO user_private_joins (user_id, channel_link)
        VALUES (?, ?)
        ON CONFLICT DO NOTHING
    """, (user_id, channel_link))


async def get_user_private_joins(user_id: int) -> set:
    rows = await _fetchall(
        "SELECT channel_link FROM user_private_joins WHERE user_id=?", (user_id,))
    return {r["channel_link"] for r in rows}


# ── Admins ────────────────────────────────────────────────────────────────────
async def get_extra_admins() -> list:
    rows = await _fetchall("SELECT user_id, added_at FROM admins ORDER BY added_at")
    return rows


async def add_extra_admin(user_id: int, added_by: int):
    await _execute("""
        INSERT INTO admins (user_id, added_by) VALUES (?, ?)
        ON CONFLICT(user_id) DO NOTHING
    """, (user_id, added_by))


async def remove_extra_admin(user_id: int):
    await _execute("DELETE FROM admins WHERE user_id=?", (user_id,))


async def is_extra_admin(user_id: int) -> bool:
    row = await _fetchone("SELECT 1 FROM admins WHERE user_id=?", (user_id,))
    return row is not None


# ── Referrals ──────────────────────────────────────────────────────────────────
async def set_referral(referred_user_id: int, referrer_id: int):
    """Record a referral. Silently ignored if this user was already referred."""
    await _execute("""
        INSERT INTO referrals (referred_user_id, referrer_id)
        VALUES (?, ?)
        ON CONFLICT(referred_user_id) DO NOTHING
    """, (referred_user_id, referrer_id))


async def get_referral_by_referred(referred_user_id: int):
    return await _fetchone(
        "SELECT * FROM referrals WHERE referred_user_id=?", (referred_user_id,))


async def get_referrer_stats(referrer_id: int) -> dict:
    rows = await _fetchall(
        "SELECT status FROM referrals WHERE referrer_id=?", (referrer_id,))
    completed = sum(1 for r in rows if r["status"] == "completed")
    pending   = sum(1 for r in rows if r["status"] != "completed")
    return {"completed": completed, "pending": pending, "total": len(rows)}


async def mark_referral_account_added(referred_user_id: int):
    """Call after a referred user successfully adds their Telegram account."""
    await _execute("""
        UPDATE referrals SET account_added=1
        WHERE referred_user_id=? AND status='pending'
    """, (referred_user_id,))


async def try_complete_referral(referred_user_id: int) -> dict | None:
    """
    Atomically complete the referral if:
      - This user was referred by someone
      - They have already added an account (account_added=1)
      - The referral hasn't been completed yet (status='pending', dm_sent=0)

    Returns a dict with referrer_id and reward_days on success, None otherwise.
    """
    row = await _fetchone(
        "SELECT * FROM referrals WHERE referred_user_id=? AND status='pending' AND account_added=1 AND dm_sent=0",
        (referred_user_id,))
    if not row:
        return None

    reward_days = await get_referral_reward_days()
    await _execute("""
        UPDATE referrals
        SET status='completed', dm_sent=1, completed_at=CURRENT_TIMESTAMP
        WHERE referred_user_id=? AND status='pending'
    """, (referred_user_id,))

    # Fetch referred user info for notification message
    referred = await _fetchone("SELECT username FROM users WHERE user_id=?", (referred_user_id,))
    referred_name = f"@{referred['username']}" if referred and referred.get("username") else f"User {referred_user_id}"

    return {
        "referrer_id": row["referrer_id"],
        "reward_days":  reward_days,
        "referred_name": referred_name,
    }


async def get_all_referrals_admin() -> list:
    return await _fetchall("""
        SELECT r.*, u1.username AS referred_username, u2.username AS referrer_username
        FROM referrals r
        LEFT JOIN users u1 ON r.referred_user_id = u1.user_id
        LEFT JOIN users u2 ON r.referrer_id      = u2.user_id
        ORDER BY r.created_at DESC
    """)


async def get_referral_reward_days() -> int:
    val = await get_setting("referral_reward_days", "1")
    try:
        return max(1, int(val))
    except Exception:
        return 1


async def set_referral_reward_days(days: int):
    await set_setting("referral_reward_days", str(days))


# ── Bot username (used for referral links) ─────────────────────────────────────

async def get_bot_username() -> str:
    """Return the bot username stored in the DB (set via admin panel).
    Falls back to empty string — caller should then use the BOT_USERNAME env var."""
    return (await get_setting("bot_username", "")).lstrip("@").strip()


async def set_bot_username(username: str):
    """Persist the bot username. Leading '@' is stripped automatically."""
    await set_setting("bot_username", username.lstrip("@").strip())


# ── Milestone referral rewards ─────────────────────────────────────────────────
# Hardcoded defaults — used when no DB value has been set yet.
REFERRAL_MILESTONES: dict[int, int] = {
    5:  1,
    10: 3,
    15: 7,
    20: 15,
    25: 30,
}


async def get_referral_milestones() -> dict[int, int]:
    """Return the milestone table {refs_needed: bonus_days} from the DB.
    Falls back to the hardcoded REFERRAL_MILESTONES defaults."""
    raw = await get_setting("referral_milestones", None)
    if raw:
        try:
            data = json.loads(raw)
            return {int(k): int(v) for k, v in data.items()}
        except Exception:
            pass
    return dict(REFERRAL_MILESTONES)


async def set_referral_milestones(milestones: dict[int, int]):
    """Persist a new milestone table to the DB."""
    await set_setting(
        "referral_milestones",
        json.dumps({str(k): v for k, v in sorted(milestones.items())}),
    )


async def get_milestone_bonus_async(completed_refs: int) -> int:
    """Return how many bonus days this exact completed_refs count unlocks (0 if not a milestone)."""
    milestones = await get_referral_milestones()
    return milestones.get(completed_refs, 0)


async def get_milestone_total_days_async(completed_refs: int) -> int:
    """Return the cumulative milestone days earned for the given ref count."""
    milestones = await get_referral_milestones()
    days = 0
    for threshold, d in milestones.items():
        if completed_refs >= threshold:
            days = d
    return days


async def get_next_milestone_async(completed_refs: int) -> tuple[int, int] | None:
    """Return (refs_needed, days) for the next milestone, or None if all milestones reached."""
    milestones = await get_referral_milestones()
    for threshold, d in sorted(milestones.items()):
        if completed_refs < threshold:
            return threshold, d
    return None


# ── Sync shims kept for backward compatibility ─────────────────────────────────
def get_milestone_bonus(completed_refs: int) -> int:
    return REFERRAL_MILESTONES.get(completed_refs, 0)


def get_milestone_total_days(completed_refs: int) -> int:
    days = 0
    for threshold, d in REFERRAL_MILESTONES.items():
        if completed_refs >= threshold:
            days = d
    return days


def get_next_milestone(completed_refs: int) -> tuple[int, int] | None:
    for threshold, d in sorted(REFERRAL_MILESTONES.items()):
        if completed_refs < threshold:
            return threshold, d
    return None


async def is_utr_used(utr: str) -> bool:
    row = await _fetchone("SELECT 1 FROM used_utrs WHERE utr=?", (utr,))
    return row is not None


async def mark_utr_used(utr: str, user_id: int):
    await _execute(
        "INSERT INTO used_utrs (utr, user_id) VALUES (?, ?) ON CONFLICT(utr) DO NOTHING",
        (utr, user_id)
    )


async def get_linked_accounts_list() -> list:
    return await _fetchall("""
        SELECT a.user_id, a.phone, a.added_at, u.username
        FROM accounts a
        LEFT JOIN users u ON a.user_id = u.user_id
        ORDER BY a.added_at DESC
    """)


async def get_maintenance_mode() -> bool:
    val = await get_setting("maintenance_mode", "0")
    return val == "1"


async def set_maintenance_mode(on: bool):
    await set_setting("maintenance_mode", "1" if on else "0")


async def extend_premium(user_id: int, days: int, plan_key: str = "referral"):
    """Add `days` to the user's current premium, or create a new one if none active."""
    existing = await _fetchone(
        "SELECT * FROM premium WHERE user_id=? AND is_active=1 AND expires_at > CURRENT_TIMESTAMP",
        (user_id,))
    hours = int(round(float(days) * 24))
    if existing:
        await _execute("""
            UPDATE premium
            SET expires_at = datetime(expires_at, '+' || ? || ' hours'),
                days       = days + ?,
                expiry_notified = 0
            WHERE user_id=?
        """, (hours, days, user_id))
    else:
        await set_premium(user_id, plan_key, days)


async def get_users_to_notify_expired() -> list:
    """
    Return premium rows where:
      - is_active = 1 (was active, not already revoked)
      - expires_at <= CURRENT_TIMESTAMP (subscription has now lapsed)
      - expiry_notified = 0 (notification not yet sent)
    Also marks them as notified and revokes is_active atomically.
    """
    rows = await _fetchall("""
        SELECT p.user_id, p.plan_key, p.days, p.expires_at, p.amount_paid,
               u.username
        FROM premium p
        LEFT JOIN users u ON p.user_id = u.user_id
        WHERE p.is_active = 1
          AND p.expires_at <= CURRENT_TIMESTAMP
          AND p.expiry_notified = 0
    """)
    if rows:
        for row in rows:
            await _execute("""
                UPDATE premium
                SET is_active = 0, expiry_notified = 1
                WHERE user_id = ?
            """, (row["user_id"],))
    return rows


# ── Dynamic Free Limit ────────────────────────────────────────────────────────
async def get_free_limit() -> int:
    """Return the current free DM limit (admin-configurable, fallback 100)."""
    val = await get_setting("free_dm_limit", "100")
    try:
        return max(1, int(val))
    except Exception:
        return 100


async def set_free_limit(n: int):
    await set_setting("free_dm_limit", str(max(1, n)))


# ── Advanced Admin Helpers ────────────────────────────────────────────────────
async def get_all_premium_users() -> list:
    """Return all users with currently active premium, sorted by expiry."""
    return await _fetchall("""
        SELECT p.user_id, p.plan_key, p.days, p.expires_at,
               u.username
        FROM premium p
        LEFT JOIN users u ON p.user_id = u.user_id
        WHERE p.is_active = 1 AND p.expires_at > CURRENT_TIMESTAMP
        ORDER BY p.expires_at ASC
    """)


async def get_accounts_count() -> int:
    """Total number of Telegram accounts linked across all users."""
    row = await _fetchone("SELECT COUNT(*) AS cnt FROM accounts")
    return row["cnt"] if row else 0


async def get_total_dms_sent() -> int:
    """Sum of all DMs sent by all users across all time."""
    row = await _fetchone("SELECT SUM(total_sent) AS total FROM stats")
    return int(row["total"]) if row and row["total"] else 0


async def get_active_campaigns_count() -> int:
    """Number of currently running campaigns."""
    row = await _fetchone(
        "SELECT COUNT(*) AS cnt FROM campaigns WHERE status='running'")
    return row["cnt"] if row else 0


async def get_new_users_today() -> int:
    """Users who joined today."""
    row = await _fetchone(
        "SELECT COUNT(*) AS cnt FROM users WHERE DATE(created_at) = DATE('now')")
    return row["cnt"] if row else 0


async def revoke_premium(user_id: int):
    """Immediately expire a user's premium (sets is_active=0, expires_at=now)."""
    await _execute(
        "UPDATE premium SET is_active=0, expires_at=CURRENT_TIMESTAMP WHERE user_id=?",
        (user_id,))


async def reset_user_sends(user_id: int):
    """Reset a user's total_sent counter back to zero."""
    await _execute(
        "UPDATE stats SET total_sent=0 WHERE user_id=?", (user_id,))


# ── Ads Branding (admin-configurable, applied to free users only) ─────────────
async def get_ads_branding_enabled() -> bool:
    return (await get_setting("ads_branding_enabled", "1")) == "1"

async def set_ads_branding_enabled(on: bool):
    await set_setting("ads_branding_enabled", "1" if on else "0")

async def get_ads_bio_update_enabled() -> bool:
    return (await get_setting("ads_bio_update_enabled", "1")) == "1"

async def set_ads_bio_update_enabled(on: bool):
    await set_setting("ads_bio_update_enabled", "1" if on else "0")

async def get_ads_branding_username() -> str:
    return await get_setting("ads_branding_username", "ForwardDmsBot")

async def set_ads_branding_username(username: str):
    await set_setting("ads_branding_username", username.lstrip("@").strip())

async def get_ads_branding_text() -> str:
    uname = await get_ads_branding_username()
    default = f"This ad sent via @{uname}"
    return await get_setting("ads_branding_text", default)

async def set_ads_branding_text(text: str):
    await set_setting("ads_branding_text", text.strip())

async def get_ads_branding_bio() -> str:
    return await get_setting("ads_branding_bio", "📢🎙️ Ads via Forward DMs Bot")

async def set_ads_branding_bio(text: str):
    await set_setting("ads_branding_bio", text.strip())


# ── Watermark ──────────────────────────────────────────────────────────────────
async def get_watermark_enabled() -> bool:
    val = await get_setting("watermark_enabled", "0")
    return val == "1"


async def set_watermark_enabled(on: bool):
    await set_setting("watermark_enabled", "1" if on else "0")


async def get_watermark_username() -> str:
    return await get_setting("watermark_username", "")


async def set_watermark_username(username: str):
    await set_setting("watermark_username", username.lstrip("@"))


# ── Ads ───────────────────────────────────────────────────────────────────────
async def get_ad(user_id: int) -> dict | None:
    return await _fetchone("SELECT * FROM ads WHERE user_id=?", (user_id,))


async def set_ad(user_id: int, media_type: str, file_id: str | None, content: str | None,
                 target: str, delay_minutes: int, link_preview: bool = False,
                 entities: str | None = None):
    await _execute("""
        INSERT INTO ads (user_id, media_type, file_id, content, target, delay_minutes, link_preview, entities, is_active)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
        ON CONFLICT(user_id) DO UPDATE SET
            media_type=excluded.media_type,
            file_id=excluded.file_id,
            content=excluded.content,
            target=excluded.target,
            delay_minutes=excluded.delay_minutes,
            link_preview=excluded.link_preview,
            entities=excluded.entities,
            is_active=1
    """, (user_id, media_type, file_id, content, target, delay_minutes, int(link_preview), entities))


async def delete_ad(user_id: int):
    await _execute("UPDATE ads SET is_active=0 WHERE user_id=?", (user_id,))


async def get_all_active_ads() -> list:
    return await _fetchall("SELECT * FROM ads WHERE is_active=1")


# ── Ad Logs ───────────────────────────────────────────────────────────────────
async def create_ad_log(
    user_id: int,
    delay_minutes: int,
    target: str,
    total_chats: int,
    sent_chats: int,
    failed_chats: int,
    total_groups: int,
    sent_groups: int,
    failed_groups: int,
) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """INSERT INTO ad_logs
               (user_id, delay_minutes, target,
                total_chats, sent_chats, failed_chats,
                total_groups, sent_groups, failed_groups)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (user_id, delay_minutes, target,
             total_chats, sent_chats, failed_chats,
             total_groups, sent_groups, failed_groups),
        )
        await db.commit()
        return cur.lastrowid


async def add_ad_log_failure(log_id: int, user_id: int, name: str, reason: str):
    await _execute(
        "INSERT INTO ad_log_failures (log_id, user_id, name, reason) VALUES (?,?,?,?)",
        (log_id, user_id, name, reason),
    )


async def get_ad_logs(user_id: int, limit: int = 5, offset: int = 0) -> list:
    return await _fetchall(
        "SELECT * FROM ad_logs WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
        (user_id, limit, offset),
    )


async def get_ad_log_count(user_id: int) -> int:
    row = await _fetchone(
        "SELECT COUNT(*) as cnt FROM ad_logs WHERE user_id=?", (user_id,)
    )
    return row["cnt"] if row else 0


async def get_ad_log_failures(log_id: int) -> list:
    return await _fetchall(
        "SELECT * FROM ad_log_failures WHERE log_id=? ORDER BY id", (log_id,)
    )


async def stage_ad_reply(user_id: int, from_user: str, chat_name: str):
    await _execute(
        "INSERT INTO ad_log_replies (user_id, from_user, chat_name) VALUES (?,?,?)",
        (user_id, from_user, chat_name),
    )


async def stage_ad_mention(user_id: int, from_user: str, chat_name: str):
    await _execute(
        "INSERT INTO ad_log_mentions (user_id, from_user, chat_name) VALUES (?,?,?)",
        (user_id, from_user, chat_name),
    )


async def flush_staged_replies(user_id: int, log_id: int) -> int:
    """Assign all un-logged staged replies to log_id. Returns count."""
    await _execute(
        "UPDATE ad_log_replies SET log_id=? WHERE user_id=? AND log_id IS NULL",
        (log_id, user_id),
    )
    row = await _fetchone(
        "SELECT COUNT(*) as cnt FROM ad_log_replies WHERE log_id=?", (log_id,)
    )
    return row["cnt"] if row else 0


async def flush_staged_mentions(user_id: int, log_id: int) -> int:
    """Assign all un-logged staged mentions to log_id. Returns count."""
    await _execute(
        "UPDATE ad_log_mentions SET log_id=? WHERE user_id=? AND log_id IS NULL",
        (log_id, user_id),
    )
    row = await _fetchone(
        "SELECT COUNT(*) as cnt FROM ad_log_mentions WHERE log_id=?", (log_id,)
    )
    return row["cnt"] if row else 0


async def get_ad_log_replies(log_id: int) -> list:
    return await _fetchall(
        "SELECT * FROM ad_log_replies WHERE log_id=? ORDER BY id", (log_id,)
    )


async def get_ad_log_mentions(log_id: int) -> list:
    return await _fetchall(
        "SELECT * FROM ad_log_mentions WHERE log_id=? ORDER BY id", (log_id,)
    )


# ── Channel Promo Orders ───────────────────────────────────────────────────────
async def get_promo_price_per_member() -> float:
    val = await get_setting("promo_price_per_member", "0.05")
    try:
        return float(val)
    except Exception:
        return 0.05


async def set_promo_price_per_member(price: float):
    await set_setting("promo_price_per_member", str(round(price, 4)))


async def create_promo_order(
    user_id: int,
    channel_link: str,
    member_count: int,
    price_per_member: float,
    total_price: float,
    order_id: str,
) -> dict:
    await _execute(
        """INSERT INTO channel_promo_orders
           (user_id, channel_link, member_count, price_per_member, total_price, order_id)
           VALUES (?,?,?,?,?,?)""",
        (user_id, channel_link, member_count, price_per_member, total_price, order_id),
    )
    return await _fetchone(
        "SELECT * FROM channel_promo_orders WHERE order_id=?", (order_id,)
    )


async def update_promo_order(order_id: str, **fields):
    set_clause = ", ".join(f"{k}=?" for k in fields)
    await _execute(
        f"UPDATE channel_promo_orders SET {set_clause} WHERE order_id=?",
        list(fields.values()) + [order_id],
    )


async def get_pending_promo_orders() -> list:
    return await _fetchall(
        """SELECT p.*, u.username FROM channel_promo_orders p
           LEFT JOIN users u ON p.user_id = u.user_id
           WHERE p.status='pending' ORDER BY p.created_at"""
    )


async def get_all_promo_orders() -> list:
    return await _fetchall(
        """SELECT p.*, u.username FROM channel_promo_orders p
           LEFT JOIN users u ON p.user_id = u.user_id
           ORDER BY p.created_at DESC"""
    )


async def get_promo_order_by_id(order_id: str) -> dict | None:
    return await _fetchone(
        "SELECT * FROM channel_promo_orders WHERE order_id=?", (order_id,)
    )


# ── Agent Management ───────────────────────────────────────────────────────────

async def add_agent(user_id: int, username: str = "") -> None:
    await _execute(
        "INSERT INTO agents (user_id, username) VALUES (?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username",
        (user_id, username or ""),
    )


async def remove_agent(user_id: int) -> None:
    await _execute("DELETE FROM agents WHERE user_id=?", (user_id,))


async def get_all_agents() -> list:
    return await _fetchall("SELECT * FROM agents ORDER BY added_at")


async def is_agent(user_id: int) -> bool:
    row = await _fetchone("SELECT 1 FROM agents WHERE user_id=?", (user_id,))
    return row is not None


async def get_agent(user_id: int) -> dict | None:
    return await _fetchone("SELECT * FROM agents WHERE user_id=?", (user_id,))


async def create_agent_order(
    agent_id: int,
    channel_link: str,
    member_target: int,
    payment_amount: float,
) -> dict:
    await _execute(
        """INSERT INTO agent_orders (agent_id, channel_link, member_target, payment_amount)
           VALUES (?,?,?,?)""",
        (agent_id, channel_link, member_target, payment_amount),
    )
    row = await _fetchone(
        "SELECT * FROM agent_orders WHERE agent_id=? ORDER BY id DESC LIMIT 1",
        (agent_id,),
    )
    return row


async def get_agent_order(order_id: int) -> dict | None:
    return await _fetchone("SELECT * FROM agent_orders WHERE id=?", (order_id,))


async def update_agent_order(order_id: int, **fields) -> None:
    fields["updated_at"] = "CURRENT_TIMESTAMP"
    set_clause = ", ".join(
        f"{k}=CURRENT_TIMESTAMP" if v == "CURRENT_TIMESTAMP" else f"{k}=?"
        for k, v in fields.items()
    )
    values = [v for v in fields.values() if v != "CURRENT_TIMESTAMP"]
    await _execute(
        f"UPDATE agent_orders SET {set_clause} WHERE id=?",
        values + [order_id],
    )


async def get_agent_orders_by_status(agent_id: int, status: str) -> list:
    return await _fetchall(
        "SELECT * FROM agent_orders WHERE agent_id=? AND status=? ORDER BY id DESC",
        (agent_id, status),
    )


async def get_all_agent_orders_by_status(status: str) -> list:
    """Return all orders across all agents matching *status*, newest first."""
    return await _fetchall(
        """SELECT ao.*, a.username as agent_username
           FROM agent_orders ao
           LEFT JOIN agents a ON ao.agent_id = a.user_id
           WHERE ao.status=? ORDER BY ao.id DESC""",
        (status,),
    )
