"""Constants for the TfL Journey Status integration."""

from datetime import timedelta

DOMAIN = "tfl_status"
SUBENTRY_JOURNEY = "journey"
SUBENTRY_COMMUTE = "commute"

CONF_OUTBOUND = "outbound"
CONF_INBOUND = "inbound"
CONF_LEGS = "legs"
CONF_DAYS = "days"
CONF_WINDOW_START = "window_start"
CONF_WINDOW_END = "window_end"
CONF_LEAD_MINUTES = "lead_minutes"
CONF_ICAL_TOKEN = "ical_token"

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DEFAULT_LEAD_MINUTES = 90

# Fast while a trip is coming up or under way, slow the rest of the time.
ACTIVE_INTERVAL = timedelta(minutes=5)
IDLE_INTERVAL = timedelta(minutes=30)
PLANNED_INTERVAL = timedelta(hours=6)
# Strikes are often called off at the last minute, so watch closely as one gets near.
RETRY_INTERVAL = timedelta(minutes=10)  # If planned works can't be fetched
STRIKE_INTERVAL = timedelta(minutes=30)
STRIKE_NEAR = timedelta(days=3)
PLANNED_LOOKAHEAD = timedelta(days=60)
