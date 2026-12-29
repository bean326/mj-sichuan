CREATE TABLE IF NOT EXISTS event_reviewers (
    event_id TEXT NOT NULL REFERENCES events(id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    PRIMARY KEY (event_id, account_id)
);
CREATE INDEX IF NOT EXISTS events_by_reviewer ON event_reviewers(account_id, event_id);
CREATE VIEW IF NOT EXISTS event_access AS
    SELECT id AS event_id, owner_id AS account_id, 'owner' AS role FROM events
    UNION ALL SELECT event_id, account_id, 'reviewer' AS role FROM event_reviewers;
CREATE TABLE IF NOT EXISTS participants (
    event_id TEXT NOT NULL REFERENCES events(id),
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (event_id, code)
);
CREATE TABLE IF NOT EXISTS team_members (
    event_id TEXT NOT NULL,
    player_code TEXT NOT NULL,
    team_code TEXT NOT NULL,
    team_name TEXT NOT NULL,
    PRIMARY KEY (event_id, player_code),
    FOREIGN KEY (event_id, player_code) REFERENCES participants(event_id, code) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS legacy_archives (
    id TEXT NOT NULL PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES accounts(id),
    name TEXT NOT NULL,
    archive_digest TEXT NOT NULL,
    contents TEXT NOT NULL,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (owner_id, archive_digest)
);
CREATE TABLE IF NOT EXISTS event_rounds (
    event_id TEXT NOT NULL REFERENCES events(id),
    number INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'draft' CHECK (state IN ('draft', 'open', 'locked')),
    seat_revision INTEGER NOT NULL DEFAULT 1,
    token_digest TEXT UNIQUE,
    PRIMARY KEY (event_id, number)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_round ON event_rounds(event_id) WHERE state = 'open';
CREATE TABLE IF NOT EXISTS round_link_nonces (
    event_id TEXT NOT NULL,
    round_number INTEGER NOT NULL,
    nonce TEXT NOT NULL,
    PRIMARY KEY (event_id, round_number),
    FOREIGN KEY (event_id, round_number) REFERENCES event_rounds(event_id, number) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS round_tables (
    event_id TEXT NOT NULL,
    round_number INTEGER NOT NULL,
    table_number INTEGER NOT NULL,
    seat_codes TEXT NOT NULL,
    resolved_reason TEXT,
    PRIMARY KEY (event_id, round_number, table_number),
    FOREIGN KEY (event_id, round_number) REFERENCES event_rounds(event_id, number)
);
CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    round_number INTEGER NOT NULL,
    table_number INTEGER NOT NULL,
    seat_revision INTEGER NOT NULL,
    score TEXT NOT NULL,
    score_digest TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('new', 'correction')),
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'approved', 'rejected', 'superseded')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (event_id, round_number, table_number) REFERENCES round_tables(event_id, round_number, table_number)
);
CREATE INDEX IF NOT EXISTS submissions_by_table ON submissions(event_id, round_number, table_number, state);
CREATE INDEX IF NOT EXISTS submissions_by_round_id ON submissions(event_id, round_number, id DESC);
CREATE INDEX IF NOT EXISTS pending_submission_ids ON submissions(id) WHERE state = 'pending';
CREATE TABLE IF NOT EXISTS manual_submissions (
    submission_id INTEGER PRIMARY KEY REFERENCES submissions(id),
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS submission_requests (
    event_id TEXT NOT NULL REFERENCES events(id),
    request_id TEXT NOT NULL,
    submission_id INTEGER NOT NULL REFERENCES submissions(id),
    PRIMARY KEY (event_id, request_id)
);
CREATE TABLE IF NOT EXISTS official_results (
    event_id TEXT NOT NULL,
    round_number INTEGER NOT NULL,
    table_number INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    submission_id INTEGER NOT NULL UNIQUE REFERENCES submissions(id),
    reviewer_id INTEGER NOT NULL REFERENCES accounts(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (event_id, round_number, table_number, revision),
    FOREIGN KEY (event_id, round_number, table_number) REFERENCES round_tables(event_id, round_number, table_number)
);
CREATE TABLE IF NOT EXISTS ranking_snapshots (
    event_id TEXT NOT NULL,
    round_number INTEGER NOT NULL,
    version INTEGER NOT NULL,
    invalidated INTEGER NOT NULL DEFAULT 0 CHECK (invalidated IN (0, 1)),
    contents TEXT NOT NULL,
    confirmed_by INTEGER NOT NULL REFERENCES accounts(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (event_id, round_number, version),
    FOREIGN KEY (event_id, round_number) REFERENCES event_rounds(event_id, number)
);
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL REFERENCES events(id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    action TEXT NOT NULL,
    contents TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS notice_reads (
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    event_id TEXT NOT NULL REFERENCES events(id),
    through_id INTEGER NOT NULL,
    PRIMARY KEY (account_id, event_id)
);
CREATE TABLE IF NOT EXISTS mcr_table_records (
    event_id TEXT NOT NULL,
    round_number INTEGER NOT NULL,
    table_number INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    hands TEXT NOT NULL,
    submission_id INTEGER REFERENCES submissions(id),
    PRIMARY KEY (event_id, round_number, table_number),
    FOREIGN KEY (event_id, round_number, table_number)
        REFERENCES round_tables(event_id, round_number, table_number) ON DELETE CASCADE
);

