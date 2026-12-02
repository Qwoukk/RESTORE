"""Схема заявок, диалогов продавцов и подписок."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS seller_profiles (
    telegram_id INTEGER PRIMARY KEY REFERENCES users(telegram_id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS seller_applications (
    id INTEGER PRIMARY KEY,
    seller_id INTEGER NOT NULL REFERENCES seller_profiles(telegram_id),
    username TEXT NOT NULL,
    shop TEXT NOT NULL,
    representative TEXT NOT NULL,
    assortment TEXT NOT NULL,
    city TEXT,
    comment TEXT,
    terms_version INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    reviewer_id INTEGER,
    telegram_chat_id INTEGER,
    reason TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS seller_application_open_channel_lower
ON seller_applications(lower(username)) WHERE status NOT IN ('rejected', 'needs_revision');
CREATE INDEX IF NOT EXISTS seller_application_owner ON seller_applications(seller_id, id);
CREATE TABLE IF NOT EXISTS seller_application_sequence (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    last_id INTEGER NOT NULL
);
INSERT INTO seller_application_sequence
SELECT 1, COALESCE(MAX(id), 0) FROM seller_applications WHERE 1=1 ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS support_dialogs (
    application_id INTEGER PRIMARY KEY REFERENCES seller_applications(id),
    is_open INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS dialog_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL REFERENCES support_dialogs(application_id),
    sender_id INTEGER NOT NULL,
    from_admin INTEGER NOT NULL,
    body TEXT NOT NULL,
    kind TEXT NOT NULL,
    file_id TEXT,
    source_message_id INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(sender_id, source_message_id)
);
CREATE INDEX IF NOT EXISTS dialog_history ON dialog_messages(application_id, id);
CREATE TABLE IF NOT EXISTS subscriptions (
    application_id INTEGER PRIMARY KEY REFERENCES seller_applications(id),
    channel_id INTEGER UNIQUE REFERENCES channels(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending_payment',
    expires_at TEXT,
    refresh_reference TEXT
);
CREATE TABLE IF NOT EXISTS subscription_payments (
    reference TEXT PRIMARY KEY,
    application_id INTEGER NOT NULL REFERENCES subscriptions(application_id) ON DELETE CASCADE,
    admin_id INTEGER NOT NULL,
    amount_kopecks INTEGER NOT NULL CHECK(amount_kopecks > 0),
    paid_on TEXT NOT NULL,
    months INTEGER NOT NULL CHECK(months BETWEEN 1 AND 12),
    starts_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    confirmed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS subscription_expiry ON subscriptions(status, expires_at);
CREATE TABLE IF NOT EXISTS subscription_reminders (
    application_id INTEGER NOT NULL REFERENCES subscriptions(application_id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL,
    days INTEGER NOT NULL,
    PRIMARY KEY(application_id, expires_at, days)
);
"""
