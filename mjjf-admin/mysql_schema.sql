CREATE TABLE IF NOT EXISTS accounts (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    username VARCHAR(40) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS instance_admin (
    singleton INT NOT NULL PRIMARY KEY CHECK (singleton = 1),
    account_id BIGINT NOT NULL,
    FOREIGN KEY (account_id) REFERENCES accounts(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS events (
    id CHAR(36) NOT NULL PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    name VARCHAR(80) NOT NULL,
    ruleset VARCHAR(64) NOT NULL,
    round_count INT NOT NULL CHECK (round_count BETWEEN 1 AND 100),
    hands_per_round INT NULL CHECK (hands_per_round BETWEEN 1 AND 32),
    status VARCHAR(16) NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'running', 'finished')),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    planned_start_at DATETIME NULL,
    planned_end_at DATETIME NULL,
    started_at DATETIME NULL,
    KEY events_owner (owner_id, created_at DESC),
    FOREIGN KEY (owner_id) REFERENCES accounts(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS event_reviewers (
    event_id CHAR(36) NOT NULL,
    account_id BIGINT NOT NULL,
    PRIMARY KEY (event_id, account_id),
    KEY events_by_reviewer (account_id, event_id),
    FOREIGN KEY (event_id) REFERENCES events(id),
    FOREIGN KEY (account_id) REFERENCES accounts(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE OR REPLACE SQL SECURITY INVOKER VIEW event_access (event_id, account_id, `role`) AS
    SELECT id, owner_id, 'owner' FROM events
    UNION ALL SELECT event_id, account_id, 'reviewer' FROM event_reviewers;

CREATE TABLE IF NOT EXISTS participants (
    event_id CHAR(36) NOT NULL,
    code VARCHAR(64) NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (event_id, code),
    FOREIGN KEY (event_id) REFERENCES events(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS team_members (
    event_id CHAR(36) NOT NULL,
    player_code VARCHAR(64) NOT NULL,
    team_code VARCHAR(64) NOT NULL,
    team_name TEXT NOT NULL,
    PRIMARY KEY (event_id, player_code),
    FOREIGN KEY (event_id, player_code) REFERENCES participants(event_id, code) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS legacy_archives (
    id CHAR(36) NOT NULL PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    name VARCHAR(80) NOT NULL,
    archive_digest CHAR(64) NOT NULL,
    contents LONGTEXT NOT NULL,
    imported_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE (owner_id, archive_digest),
    FOREIGN KEY (owner_id) REFERENCES accounts(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS event_rounds (
    event_id CHAR(36) NOT NULL,
    number INT NOT NULL,
    state VARCHAR(16) NOT NULL DEFAULT 'draft' CHECK (state IN ('draft', 'open', 'locked')),
    seat_revision INT NOT NULL DEFAULT 1,
    token_digest CHAR(64) UNIQUE,
    open_event_id CHAR(36) GENERATED ALWAYS AS (CASE WHEN state = 'open' THEN event_id END) STORED,
    PRIMARY KEY (event_id, number),
    UNIQUE KEY one_open_round (open_event_id),
    FOREIGN KEY (event_id) REFERENCES events(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS round_link_nonces (
    event_id CHAR(36) NOT NULL,
    round_number INT NOT NULL,
    nonce CHAR(64) NOT NULL,
    PRIMARY KEY (event_id, round_number),
    FOREIGN KEY (event_id, round_number) REFERENCES event_rounds(event_id, number) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS round_tables (
    event_id CHAR(36) NOT NULL,
    round_number INT NOT NULL,
    table_number INT NOT NULL,
    seat_codes TEXT NOT NULL,
    resolved_reason TEXT,
    PRIMARY KEY (event_id, round_number, table_number),
    FOREIGN KEY (event_id, round_number) REFERENCES event_rounds(event_id, number)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS submissions (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    event_id CHAR(36) NOT NULL,
    round_number INT NOT NULL,
    table_number INT NOT NULL,
    seat_revision INT NOT NULL,
    score MEDIUMTEXT NOT NULL,
    score_digest CHAR(64) NOT NULL,
    kind VARCHAR(16) NOT NULL CHECK (kind IN ('new', 'correction')),
    state VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'approved', 'rejected', 'superseded')),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    KEY submissions_by_table (event_id, round_number, table_number, state),
    KEY submissions_by_round_id (event_id, round_number, id DESC),
    KEY submissions_by_event_id (event_id, id),
    FOREIGN KEY (event_id, round_number, table_number) REFERENCES round_tables(event_id, round_number, table_number)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS submission_order (
    id INT PRIMARY KEY CHECK (id = 1)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS mcr_table_records (
    event_id CHAR(36) NOT NULL,
    round_number INT NOT NULL,
    table_number INT NOT NULL,
    revision INT NOT NULL,
    hands MEDIUMTEXT NOT NULL,
    submission_id BIGINT NULL,
    PRIMARY KEY (event_id, round_number, table_number),
    FOREIGN KEY (submission_id) REFERENCES submissions(id),
    FOREIGN KEY (event_id, round_number, table_number)
        REFERENCES round_tables(event_id, round_number, table_number) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

INSERT INTO submission_order (id) VALUES (1) ON DUPLICATE KEY UPDATE id = id;

CREATE TABLE IF NOT EXISTS manual_submissions (
    submission_id BIGINT PRIMARY KEY,
    reason TEXT NOT NULL,
    FOREIGN KEY (submission_id) REFERENCES submissions(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS submission_requests (
    event_id CHAR(36) NOT NULL,
    request_id CHAR(36) NOT NULL,
    submission_id BIGINT NOT NULL,
    PRIMARY KEY (event_id, request_id),
    FOREIGN KEY (event_id) REFERENCES events(id),
    FOREIGN KEY (submission_id) REFERENCES submissions(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS official_results (
    event_id CHAR(36) NOT NULL,
    round_number INT NOT NULL,
    table_number INT NOT NULL,
    revision INT NOT NULL,
    submission_id BIGINT NOT NULL UNIQUE,
    reviewer_id BIGINT NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (event_id, round_number, table_number, revision),
    FOREIGN KEY (submission_id) REFERENCES submissions(id),
    FOREIGN KEY (reviewer_id) REFERENCES accounts(id),
    FOREIGN KEY (event_id, round_number, table_number) REFERENCES round_tables(event_id, round_number, table_number)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS ranking_snapshots (
    event_id CHAR(36) NOT NULL,
    round_number INT NOT NULL,
    version INT NOT NULL,
    invalidated INT NOT NULL DEFAULT 0 CHECK (invalidated IN (0, 1)),
    contents LONGTEXT NOT NULL,
    confirmed_by BIGINT NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (event_id, round_number, version),
    FOREIGN KEY (confirmed_by) REFERENCES accounts(id),
    FOREIGN KEY (event_id, round_number) REFERENCES event_rounds(event_id, number)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS audit_events (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    event_id CHAR(36) NOT NULL,
    account_id BIGINT NOT NULL,
    action VARCHAR(64) NOT NULL,
    contents MEDIUMTEXT NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    FOREIGN KEY (event_id) REFERENCES events(id),
    FOREIGN KEY (account_id) REFERENCES accounts(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS notice_reads (
    account_id BIGINT NOT NULL,
    event_id CHAR(36) NOT NULL,
    through_id BIGINT NOT NULL,
    PRIMARY KEY (account_id, event_id),
    FOREIGN KEY (account_id) REFERENCES accounts(id),
    FOREIGN KEY (event_id) REFERENCES events(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
