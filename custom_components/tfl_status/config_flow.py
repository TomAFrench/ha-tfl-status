"""Config flow. The integration is added once, then has a subentry for each journey."""

from __future__ import annotations

from datetime import time, timedelta
from itertools import combinations
import re
import secrets
from types import MappingProxyType
from typing import Any, override

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentry,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TimeSelector,
)
from homeassistant.util.hass_dict import HassKey
import probatio as vol

from .api import TflClient, TflError
from .const import (
    CONF_DAYS,
    CONF_ICAL_TOKEN,
    CONF_INBOUND,
    CONF_LEAD_MINUTES,
    CONF_LEGS,
    CONF_OUTBOUND,
    CONF_WINDOW_END,
    CONF_WINDOW_START,
    DEFAULT_LEAD_MINUTES,
    DOMAIN,
    SUBENTRY_COMMUTE,
    SUBENTRY_JOURNEY,
    WEEKDAYS,
)
from .ical import FEED_PATH, feed_is_ready
from .models import Leg
from .network import Network, NoDirectTrainError

CONF_LINE = "line"
CONF_ORIGIN = "origin"
CONF_DESTINATION = "destination"
CONF_CHANGES = "changes"
CONF_RETURN = "return"
CONF_ADD_RETURN = "add_return"
CONF_JOURNEY = "journey"
CONF_ICAL_ENABLED = "ical_enabled"
CONF_ICAL_RESET = "ical_reset"

_NETWORK: HassKey[tuple[float, Network]] = HassKey(f"{DOMAIN}_network")
_NETWORK_MAX_AGE = timedelta(days=1).total_seconds()


class TflConfigFlow(ConfigFlow, domain=DOMAIN):
    """Adds the integration."""

    VERSION = 1

    @classmethod
    @callback
    @override
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return the subentry flows."""
        return {SUBENTRY_JOURNEY: JourneyFlow, SUBENTRY_COMMUTE: CommuteFlow}

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return TflOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Check that TfL can be reached. There is nothing to fill in."""
        errors = {}
        if user_input is not None:
            try:
                await TflClient(async_get_clientsession(self.hass)).lines()
            except TflError:
                errors["base"] = "cannot_connect"
            else:
                return self.async_create_entry(title="TfL Journey Status", data={})
        return self.async_show_form(step_id="user", errors=errors)


class TflOptionsFlow(OptionsFlow):
    """Turns the iCal feed on and off, and shows its link."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose whether to have a feed."""
        token = self.config_entry.options.get(CONF_ICAL_TOKEN)
        if user_input is not None:
            if not user_input[CONF_ICAL_ENABLED]:
                return self.async_create_entry(data={})
            if token is None or user_input.get(CONF_ICAL_RESET):
                token = secrets.token_urlsafe(32)
            # Save it before showing the link, so that the link works straight away.
            self.hass.config_entries.async_update_entry(
                self.config_entry, options={CONF_ICAL_TOKEN: token}
            )
            return self._show_link(token)

        fields: dict[Any, Any] = {
            vol.Required(
                CONF_ICAL_ENABLED, default=token is not None
            ): BooleanSelector()
        }
        if token is not None:
            fields[vol.Required(CONF_ICAL_RESET, default=False)] = BooleanSelector()
        return self.async_show_form(step_id="init", data_schema=vol.Schema(fields))

    def _show_link(self, token: str) -> ConfigFlowResult:
        """Show the link, and say so if it only works at home."""
        step = "link"
        try:
            base = get_url(self.hass, allow_internal=False, prefer_cloud=True)
        except NoURLAvailableError:
            step = "link_local"
            try:
                base = get_url(self.hass)
            except NoURLAvailableError:
                base = "http://YOUR-HOME-ASSISTANT:8123"
        return self.async_show_form(
            step_id=step,
            errors={} if feed_is_ready(self.config_entry) else {"base": "not_ready"},
            description_placeholders={"url": base + FEED_PATH.format(token=token)},
        )

    async def async_step_link(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Finish. The link is already saved."""
        return self.async_create_entry(data=dict(self.config_entry.options))

    async_step_link_local = async_step_link


class JourneyFlow(ConfigSubentryFlow):
    """Adds or changes a journey, on one page unless there are lines to choose from."""

    def __init__(self) -> None:
        """Start with nothing."""
        self._network: Network
        self._form = "new"
        self._answers: dict[str, Any] = {}
        self._options: list[list[Leg]] = []  # The lines to choose from for each leg
        self._legs: list[Leg] = []
        self._old_lines: dict[tuple[str, str], str] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Offer to reverse a journey, if there are any."""
        if not _journeys(self._get_entry()):
            return await self.async_step_new()
        return self.async_show_menu(step_id="user", menu_options=["new", "reverse"])

    async def async_step_new(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add a journey, and maybe the way back."""
        return await self._async_journey_step("new", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change a journey, with the old answers filled in."""
        return await self._async_journey_step("reconfigure", user_input)

    async def _async_journey_step(
        self, form: str, user_input: dict[str, Any] | None
    ) -> SubentryFlowResult:
        self._form = form
        try:
            self._network = await _async_network(self.hass)
        except TflError:
            return self.async_abort(reason="cannot_connect")
        if user_input is None:
            if form == "reconfigure":
                self._answers, gone = self._old_answers()
                if gone:
                    return self._show_journey(
                        "station_gone", {"stations": ", ".join(gone)}
                    )
            return self._show_journey()

        user_input = _tidy_name(user_input)
        self._answers = user_input
        if error := _check_journey(user_input):
            return self._show_journey(error)
        places = [
            user_input[CONF_ORIGIN],
            *user_input.get(CONF_CHANGES, []),
            user_input[CONF_DESTINATION],
        ]
        try:
            self._options = await self._network.legs(places)
        except TflError:
            return self._show_journey("cannot_connect")
        except NoDirectTrainError as err:
            return self._show_journey("no_direct_train", err.names)
        self._legs = []
        return await self._async_choose_lines()

    def _old_answers(self) -> tuple[dict[str, Any], list[str]]:
        """Return what would have been entered for the journey being changed.

        Also returns the names of any stations that TfL no longer lists.
        """
        subentry = self._get_reconfigure_subentry()
        legs = [Leg.from_dict(leg) for leg in subentry.data[CONF_LEGS]]
        self._old_lines = {(leg.origin, leg.destination): leg.line_id for leg in legs}
        answers = {CONF_NAME: subentry.title, **subentry.data}
        places = self._network.places_on(legs)
        ids = [place for place, _ in places]
        answers[CONF_ORIGIN] = ids[0]
        answers[CONF_CHANGES] = [place for place in ids[1:-1] if place]
        answers[CONF_DESTINATION] = ids[-1]
        return answers, [name for place, name in places if not place]

    def _show_journey(
        self, error: str | None = None, placeholders: dict[str, str] | None = None
    ) -> SubentryFlowResult:
        """Show the main page."""
        answers = self._answers
        names = {place.id: place.name for place in self._network.places.values()}
        fields = {
            vol.Required(
                CONF_NAME, default=answers.get(CONF_NAME, vol.UNDEFINED)
            ): TextSelector(),
            # These are checked by us. If they were required, Home Assistant would
            # fill in the first station in the alphabet.
            _optional(CONF_ORIGIN, answers): _dropdown(names),
            _optional(CONF_CHANGES, answers): _dropdown(names, multiple=True),
            _optional(CONF_DESTINATION, answers): _dropdown(names),
            **_times_fields(answers),
        }
        if self._form == "new":
            back = answers.get(CONF_RETURN, {})
            fields[vol.Required(CONF_RETURN)] = section(
                vol.Schema(
                    {
                        vol.Required(
                            CONF_ADD_RETURN, default=back.get(CONF_ADD_RETURN, False)
                        ): BooleanSelector(),
                        _optional(CONF_WINDOW_START, back): TimeSelector(),
                        _optional(CONF_WINDOW_END, back): TimeSelector(),
                    }
                ),
                # Open it if it's in use, as there may be an error to put right.
                {"collapsed": not back.get(CONF_ADD_RETURN)},
            )
        return self.async_show_form(
            step_id=self._form,
            data_schema=vol.Schema(fields),
            errors={"base": error} if error else {},
            description_placeholders=placeholders,
        )

    async def _async_choose_lines(self) -> SubentryFlowResult:
        """Go through the legs, stopping where there is a choice of lines."""
        for options in self._options[len(self._legs) :]:
            if len(options) > 1:
                return await self.async_step_line()
            self._legs.append(options[0])
        return await self._async_save()

    async def async_step_line(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Choose between the lines that run directly between two stations."""
        options = {leg.line_id: leg for leg in self._options[len(self._legs)]}
        if user_input is not None:
            self._legs.append(options[user_input[CONF_LINE]])
            return await self._async_choose_lines()
        old = next(
            (
                line
                for line, leg in options.items()
                if self._old_lines.get((leg.origin, leg.destination)) == line
            ),
            vol.UNDEFINED,
        )
        first = next(iter(options.values()))
        return self.async_show_form(
            step_id="line",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LINE, default=old): _dropdown(
                        {line: leg.line_name for line, leg in options.items()}
                    )
                }
            ),
            description_placeholders={
                "origin": first.origin_name,
                "destination": first.destination_name,
            },
        )

    async def _async_save(self) -> SubentryFlowResult:
        """Save the journey, and the way back if it was asked for."""
        name = self._answers[CONF_NAME]
        data = _journey_data(self._legs, self._answers)
        if self._form == "reconfigure":
            # The entry's update listener reloads it.
            return self.async_update_and_abort(
                self._get_entry(),
                self._get_reconfigure_subentry(),
                title=name,
                data=data,
            )
        back = self._answers[CONF_RETURN]
        if not back[CONF_ADD_RETURN]:
            return self.async_create_entry(title=name, data=data)
        try:
            legs = await self._network.reverse(self._legs)
        except TflError:
            return self._show_journey("cannot_connect")
        except NoDirectTrainError as err:
            return self._show_journey("no_return", err.names)
        # A flow can only save one journey itself, so the first is added directly.
        self.hass.config_entries.async_add_subentry(
            self._get_entry(),
            ConfigSubentry(
                data=MappingProxyType(data),
                subentry_type=SUBENTRY_JOURNEY,
                title=name,
                unique_id=None,
            ),
        )
        return self.async_create_entry(
            title=_return_name(name), data=_journey_data(legs, {**data, **back})
        )

    async def async_step_reverse(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Choose a journey to add the way back for."""
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        journeys = _journeys(self._get_entry())
        if user_input is not None:
            journey = journeys[user_input[CONF_JOURNEY]]
            legs = [Leg.from_dict(leg) for leg in journey.data[CONF_LEGS]]
            try:
                network = await _async_network(self.hass)
                self._legs = await network.reverse(legs)
            except TflError:
                errors["base"] = "cannot_connect"
            except NoDirectTrainError as err:
                errors["base"] = "no_return"
                placeholders = err.names
            else:
                # The times are left to fill in, as they can't be guessed.
                self._answers = {
                    CONF_NAME: _return_name(journey.title),
                    CONF_DAYS: journey.data[CONF_DAYS],
                    CONF_LEAD_MINUTES: journey.data[CONF_LEAD_MINUTES],
                }
                return await self.async_step_return()
        names = {key: journey.title for key, journey in journeys.items()}
        return self.async_show_form(
            step_id="reverse",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_JOURNEY,
                        default=next(iter(names)) if len(names) == 1 else vol.UNDEFINED,
                    ): _dropdown(names)
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_return(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Name the way back and choose its times, then save."""
        error = None
        if user_input is not None:
            user_input = _tidy_name(user_input)
            if not (error := _check_name(user_input) or _check_times(user_input)):
                return self.async_create_entry(
                    title=user_input[CONF_NAME],
                    data=_journey_data(self._legs, user_input),
                )
            self._answers = user_input
        return self.async_show_form(
            step_id="return",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_NAME, default=self._answers[CONF_NAME]
                    ): TextSelector(),
                    **_times_fields(self._answers),
                }
            ),
            errors={"base": error} if error else {},
            description_placeholders={
                "route": " → ".join(
                    [self._legs[0].origin_name]
                    + [leg.destination_name for leg in self._legs]
                )
            },
        )


async def _async_network(hass: HomeAssistant) -> Network:
    """Return TfL's stations and lines, fetched at most once a day.

    It takes a request for each line, and TfL limits how many we can make.
    """
    now = hass.loop.time()
    if (cached := hass.data.get(_NETWORK)) and now - cached[0] < _NETWORK_MAX_AGE:
        return cached[1]
    network = await Network.load(TflClient(async_get_clientsession(hass)))
    hass.data[_NETWORK] = (now, network)
    return network


def _journey_data(legs: list[Leg], times: dict[str, Any]) -> dict[str, Any]:
    """Return the journey to store."""
    return {
        CONF_LEGS: [leg.as_dict() for leg in legs],
        CONF_DAYS: times[CONF_DAYS],
        CONF_WINDOW_START: times[CONF_WINDOW_START],
        CONF_WINDOW_END: times[CONF_WINDOW_END],
        CONF_LEAD_MINUTES: int(times[CONF_LEAD_MINUTES]),
    }


class CommuteFlow(ConfigSubentryFlow):
    """Ties a journey there and a journey back together."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add a commute."""
        return self._step("user", user_input, {})

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change a commute."""
        subentry = self._get_reconfigure_subentry()
        old = {CONF_NAME: subentry.title, **subentry.data}
        return self._step("reconfigure", user_input, old)

    def _step(
        self, step_id: str, user_input: dict[str, Any] | None, old: dict[str, Any]
    ) -> SubentryFlowResult:
        journeys = _journeys(self._get_entry())
        if len(journeys) < 2:
            return self.async_abort(reason="needs_two_journeys")
        errors = {}
        if user_input is not None:
            user_input = _tidy_name(user_input)
            data = {key: user_input[key] for key in (CONF_OUTBOUND, CONF_INBOUND)}
            if error := _check_name(user_input):
                errors["base"] = error
            elif data[CONF_OUTBOUND] == data[CONF_INBOUND]:
                errors["base"] = "same_journey"
            elif step_id == "reconfigure":
                return self.async_update_and_abort(
                    self._get_entry(),
                    self._get_reconfigure_subentry(),
                    title=user_input[CONF_NAME],
                    data=data,
                )
            else:
                return self.async_create_entry(title=user_input[CONF_NAME], data=data)

        filled = user_input or old or _suggest_commute(journeys)
        names = {key: journey.title for key, journey in journeys.items()}

        def default(key: str) -> Any:
            return filled[key] if filled.get(key) in names else vol.UNDEFINED

        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_NAME, default=filled.get(CONF_NAME, vol.UNDEFINED)
                    ): TextSelector(),
                    vol.Required(
                        CONF_OUTBOUND, default=default(CONF_OUTBOUND)
                    ): _dropdown(names),
                    vol.Required(
                        CONF_INBOUND, default=default(CONF_INBOUND)
                    ): _dropdown(names),
                }
            ),
            errors=errors,
        )


def _journeys(entry: ConfigEntry) -> dict[str, ConfigSubentry]:
    """Return the journeys that have been added."""
    return {
        subentry.subentry_id: subentry
        for subentry in entry.get_subentries_of_type(SUBENTRY_JOURNEY)
    }


def _suggest_commute(journeys: dict[str, ConfigSubentry]) -> dict[str, str]:
    """Return two journeys that are each other's reverse, the earlier one first."""

    def ends(key: str) -> tuple[str, str]:
        legs = journeys[key].data[CONF_LEGS]
        return legs[0]["origin"], legs[-1]["destination"]

    by_time = sorted(journeys, key=lambda key: journeys[key].data[CONF_WINDOW_START])
    for outbound, inbound in combinations(by_time, 2):
        if ends(outbound) == ends(inbound)[::-1]:
            return {CONF_OUTBOUND: outbound, CONF_INBOUND: inbound}
    return {}


def _return_name(name: str) -> str:
    """Suggest a name for the way back: "Home to work" becomes "Work to home"."""
    if not (match := re.fullmatch(r"(.+?) to (.+)", name.strip())):
        return f"{name} (return)"
    start, end = match.groups()
    if end[0].islower():  # Not a place name, so the other one probably isn't either
        start = start[0].lower() + start[1:]
    return f"{end[0].upper()}{end[1:]} to {start}"


def _check_journey(answers: dict[str, Any]) -> str | None:
    """Return what is wrong with the main page, apart from the route."""
    if error := _check_name(answers):
        return error
    if not (answers.get(CONF_ORIGIN) and answers.get(CONF_DESTINATION)):
        return "missing_station"
    if answers[CONF_ORIGIN] == answers[CONF_DESTINATION]:
        return "same_station"
    if error := _check_times(answers):
        return error
    back = answers.get(CONF_RETURN, {})
    if back.get(CONF_ADD_RETURN):
        if not (back.get(CONF_WINDOW_START) and back.get(CONF_WINDOW_END)):
            return "missing_return_times"
        return _check_times({**answers, **back})
    return None


def _tidy_name(answers: dict[str, Any]) -> dict[str, Any]:
    """Return the answers without spaces around the name."""
    return {**answers, CONF_NAME: answers[CONF_NAME].strip()}


def _check_name(answers: dict[str, Any]) -> str | None:
    """Return what is wrong with the name."""
    return None if answers[CONF_NAME] else "no_name"


def _check_times(answers: dict[str, Any]) -> str | None:
    """Return what is wrong with the days and times."""
    if not answers[CONF_DAYS]:
        return "no_days"
    start, end = answers[CONF_WINDOW_START], answers[CONF_WINDOW_END]
    if time.fromisoformat(start) == time.fromisoformat(end):
        return "same_time"
    return None


def _optional(key: str, answers: dict[str, Any]) -> vol.Optional:
    """Return a field that can be left empty, or cleared once it's filled in."""
    return vol.Optional(key, description={"suggested_value": answers.get(key)})


def _times_fields(old: dict[str, Any]) -> dict[Any, Any]:
    """Return the fields for when a journey is made."""
    return {
        vol.Required(CONF_DAYS, default=old.get(CONF_DAYS, WEEKDAYS[:5])): (
            SelectSelector(
                SelectSelectorConfig(
                    options=WEEKDAYS, multiple=True, translation_key="days"
                )
            )
        ),
        vol.Required(
            CONF_WINDOW_START, default=old.get(CONF_WINDOW_START, vol.UNDEFINED)
        ): TimeSelector(),
        vol.Required(
            CONF_WINDOW_END, default=old.get(CONF_WINDOW_END, vol.UNDEFINED)
        ): TimeSelector(),
        vol.Required(
            CONF_LEAD_MINUTES,
            default=old.get(CONF_LEAD_MINUTES, DEFAULT_LEAD_MINUTES),
        ): NumberSelector(
            NumberSelectorConfig(
                min=0,
                max=720,
                step=5,
                unit_of_measurement="min",
                mode=NumberSelectorMode.BOX,
            )
        ),
    }


def _dropdown(names: dict[str, str], multiple: bool = False) -> SelectSelector:
    """Return a dropdown of names, in alphabetical order."""
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                SelectOptionDict(value=value, label=label)
                for value, label in sorted(names.items(), key=lambda item: item[1])
            ],
            mode=SelectSelectorMode.DROPDOWN,
            multiple=multiple,
        )
    )
