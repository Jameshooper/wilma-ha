"""Constants for the Wilma integration."""

DOMAIN = "wilma"

CONF_BASE_URL = "base_url"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_TOTP_SECRET = "totp_secret"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_CHILDREN = "children"  # every child found on the account
CONF_SELECTED_CHILDREN = "selected_children"  # child ids that get entities
CONF_SENDER_FILTERS = "sender_filters"
CONF_MESSAGE_LIMIT = "message_limit"

DEFAULT_SCAN_INTERVAL = 14400  # 4 hours
DEFAULT_MESSAGE_LIMIT = 10

HOMEWORK_LOOKBACK_DAYS = 14
ATTENDANCE_LOOKBACK_DAYS = 30
NEWS_LIMIT = 10
GRADES_LIMIT = 15

EVENT_NEW_EXAM = "wilma_new_exam"
EVENT_NEW_MESSAGE = "wilma_new_message"
EVENT_NEW_HOMEWORK = "wilma_new_homework"

# Triage buckets for the "Actionable summary" sensor.
TRIAGE_ALWAYS = "always"
TRIAGE_BRIEF = "brief"
