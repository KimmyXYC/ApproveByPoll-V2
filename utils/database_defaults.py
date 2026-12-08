MIN_VOTE_TIME = 30
MAX_VOTE_TIME = 30 * 24 * 60 * 60

MIN_CAPTCHA_TIMEOUT = 30
MAX_CAPTCHA_TIMEOUT = 300
CAPTCHA_MODES = ("math", "emoji", "image")

CAPTCHA_COLUMNS = {
    "captcha_enabled": "BOOLEAN NOT NULL DEFAULT FALSE",
    "captcha_timeout": (
        "INTEGER NOT NULL DEFAULT 180 "
        f"CHECK (captcha_timeout BETWEEN {MIN_CAPTCHA_TIMEOUT} AND {MAX_CAPTCHA_TIMEOUT})"
    ),
    "captcha_mode": (
        "VARCHAR(16) NOT NULL DEFAULT 'math' "
        "CHECK (captcha_mode IN (" + ", ".join(map(repr, CAPTCHA_MODES)) + "))"
    ),
}

DEFAULT_GROUP_SETTINGS = {
    "vote_to_join": True,
    "vote_time": 600,
    "pin_msg": False,
    "clean_pinned_message": False,
    "anonymous_vote": True,
    "advanced_vote": False,
    "language": "en_US",
    "mini_voters": 3,
    "captcha_enabled": False,
    "captcha_timeout": 180,
    "captcha_mode": "math",
}
