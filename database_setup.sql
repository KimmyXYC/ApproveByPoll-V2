CREATE TABLE IF NOT EXISTS setting (
    group_id BIGINT PRIMARY KEY,
    vote_to_join BOOLEAN NOT NULL DEFAULT TRUE,
    vote_time INTEGER NOT NULL DEFAULT 600 CHECK (vote_time BETWEEN 30 AND 2592000),
    pin_msg BOOLEAN NOT NULL DEFAULT FALSE,
    clean_pinned_message BOOLEAN NOT NULL DEFAULT FALSE,
    anonymous_vote BOOLEAN NOT NULL DEFAULT TRUE,
    advanced_vote BOOLEAN NOT NULL DEFAULT FALSE,
    language VARCHAR(16) NOT NULL DEFAULT 'en_US',
    mini_voters INTEGER NOT NULL DEFAULT 3 CHECK (mini_voters BETWEEN 1 AND 500),
    captcha_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    captcha_timeout INTEGER NOT NULL DEFAULT 180 CHECK (captcha_timeout BETWEEN 30 AND 300),
    captcha_mode VARCHAR(16) NOT NULL DEFAULT 'math' CHECK (captcha_mode IN ('math', 'emoji', 'image'))
);

CREATE TABLE IF NOT EXISTS join_request (
    uuid UUID PRIMARY KEY,
    group_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    request_time TIMESTAMPTZ(0) NOT NULL,
    waiting BOOLEAN NOT NULL,
    result BOOLEAN NULL,
    admin BIGINT NULL,
    yes_votes INTEGER NULL,
    no_votes INTEGER NULL
);
