"""SQLite storage for the sample tracker."""
import sqlite3

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS parties (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL UNIQUE COLLATE NOCASE,
    party_type     TEXT NOT NULL,              -- vendor | customer | internal | other
    contact_person TEXT,
    email          TEXT,
    phone          TEXT,
    address        TEXT,
    notes          TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    created_by     TEXT
);

CREATE TABLE IF NOT EXISTS samples (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    code             TEXT NOT NULL UNIQUE,     -- e.g. SMP-2026-0001
    name             TEXT NOT NULL,
    category         TEXT,
    part_number      TEXT,
    unit             TEXT NOT NULL DEFAULT 'pcs',
    storage_location TEXT,
    description      TEXT,
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    created_by       TEXT
);

-- Every change in quantity is a movement. Movements are never deleted,
-- only voided, so the history is always complete.
CREATE TABLE IF NOT EXISTS movements (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    sample_id       INTEGER NOT NULL REFERENCES samples(id),
    movement_type   TEXT NOT NULL,
    quantity        INTEGER NOT NULL CHECK (quantity > 0),
    party_id        INTEGER REFERENCES parties(id),
    movement_date   TEXT NOT NULL,
    reference       TEXT,                      -- PO / invoice / request no.
    carrier         TEXT,
    tracking_number TEXT,
    source_movement_id INTEGER REFERENCES movements(id),  -- receipt a redirect came from
    notes           TEXT,
    handled_by      TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    voided          INTEGER NOT NULL DEFAULT 0,
    void_reason     TEXT,
    voided_by       TEXT,
    voided_at       TEXT
);

CREATE INDEX IF NOT EXISTS idx_movements_sample ON movements(sample_id);
CREATE INDEX IF NOT EXISTS idx_movements_party ON movements(party_id);
CREATE INDEX IF NOT EXISTS idx_movements_date ON movements(movement_date);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL DEFAULT (datetime('now')),
    user_name   TEXT,
    entity      TEXT NOT NULL,                 -- sample | party | movement
    entity_id   INTEGER,
    action      TEXT NOT NULL,                 -- create | update | void
    details     TEXT                           -- JSON
);

CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_log(entity, entity_id);

-- Packages on their way to us (inbound) or from us (outbound), tracked by carrier tracking number.
CREATE TABLE IF NOT EXISTS packages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    direction       TEXT NOT NULL,             -- inbound | outbound
    tracking_number TEXT NOT NULL,
    carrier         TEXT,                      -- ups | fedex | usps | dhl | amazon | postal | other code
    counterparty    TEXT,                      -- who it is from (inbound) or going to (outbound)
    party_id        INTEGER REFERENCES parties(id),
    contents        TEXT NOT NULL,
    reference       TEXT,
    notes           TEXT,
    status          TEXT NOT NULL DEFAULT 'pending',
    status_detail   TEXT,                      -- latest carrier event text
    last_location   TEXT,
    eta             TEXT,
    delivered_at    TEXT,
    last_event_at   TEXT,
    last_checked_at TEXT,
    tracking_error  TEXT,
    archived        INTEGER NOT NULL DEFAULT 0,
    movement_id     INTEGER REFERENCES movements(id),  -- receipt / send-out logged for this package
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    created_by      TEXT,
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_packages_tracking ON packages(tracking_number);

CREATE TABLE IF NOT EXISTS package_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    package_id  INTEGER NOT NULL REFERENCES packages(id),
    occurred_at TEXT,
    status      TEXT,
    description TEXT,
    location    TEXT,
    UNIQUE (package_id, occurred_at, description)
);
"""


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    get_db().executescript(SCHEMA)
