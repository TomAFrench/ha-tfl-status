"""iCal feed of planned disruption, for calendar apps to subscribe to."""

from __future__ import annotations

from datetime import UTC, datetime
import hmac
from http import HTTPStatus

from aiohttp import web
from homeassistant.components.calendar import CalendarEvent
from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util

from .calendar import planned_events
from .const import CONF_ICAL_TOKEN, DOMAIN
from .coordinator import TflConfigEntry

FEED_PATH = "/api/tfl_status/{token}/journeys.ics"


def feed_is_ready(entry: TflConfigEntry) -> bool:
    """Return whether there is anything to serve yet."""
    return (
        entry.state is ConfigEntryState.LOADED
        and entry.runtime_data.planned.data is not None
    )


class JourneyCalendarView(HomeAssistantView):
    """Serves the feed. Calendar apps can't log in, so the URL holds a secret token."""

    url = FEED_PATH
    name = "api:tfl_status:ical"
    requires_auth = False

    async def get(self, request: web.Request, token: str) -> web.Response:
        """Return all journeys' planned disruption."""
        for entry in request.app[KEY_HASS].config_entries.async_entries(DOMAIN):
            expected = entry.options.get(CONF_ICAL_TOKEN)
            if expected and hmac.compare_digest(expected.encode(), token.encode()):
                break
        else:
            return web.Response(status=HTTPStatus.NOT_FOUND)

        # An error makes apps keep what they have. An empty calendar would clear it.
        if not feed_is_ready(entry):
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

        data = entry.runtime_data
        # Two journeys may have the same name, so fall back to telling them apart by ID.
        journeys = {}
        for subentry_id, journey in data.journeys.items():
            title = entry.subentries[subentry_id].title
            journeys[title if title not in journeys else subentry_id] = journey
        return web.Response(
            body=to_ical(planned_events(journeys, data.planned.data)).encode(),
            content_type="text/calendar",
            charset="utf-8",
            headers={"Cache-Control": "private, max-age=3600"},
        )


def to_ical(events: list[CalendarEvent]) -> str:
    """Return events in iCalendar format (RFC 5545)."""
    now = _utc(dt_util.utcnow())
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//ha-tfl-status//EN",
        "CALSCALE:GREGORIAN",
        "X-WR-CALNAME:TfL planned disruption",
        "REFRESH-INTERVAL;VALUE=DURATION:PT6H",
        "X-PUBLISHED-TTL:PT6H",
    ]
    for event in events:
        lines += [
            "BEGIN:VEVENT",
            f"UID:{event.uid}",
            f"DTSTAMP:{now}",
            f"DTSTART:{_utc(event.start)}",
            f"DTEND:{_utc(event.end)}",
            f"SUMMARY:{_escape(event.summary)}",
            f"DESCRIPTION:{_escape(event.description or '')}",
            "TRANSP:TRANSPARENT",  # Don't show the person as busy
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "".join(f"{_fold(line)}\r\n" for line in lines)


def _utc(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _escape(text: str) -> str:
    for char in "\\;,":
        text = text.replace(char, f"\\{char}")
    return text.replace("\r", "").replace("\n", "\\n")


def _fold(line: str) -> str:
    """Split a line so that none is over 75 bytes, without splitting a character."""
    parts = [""]
    size = 0
    for char in line:
        width = len(char.encode())
        if size + width > 75:
            parts.append(" ")
            size = 1
        parts[-1] += char
        size += width
    return "\r\n".join(parts)
