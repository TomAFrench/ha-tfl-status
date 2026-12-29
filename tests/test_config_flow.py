"""Tests of adding, changing and removing journeys through the UI's flows."""

from typing import Any

from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest

from custom_components.tfl_status.api import LineRoute
from custom_components.tfl_status.config_flow import _return_name
from custom_components.tfl_status.const import (
    DOMAIN,
    SUBENTRY_COMMUTE,
    SUBENTRY_JOURNEY,
)

from .conftest import (
    BETHNAL_GREEN,
    CENTRAL_TO_WORK,
    HACKNEY_DOWNS,
    LIVERPOOL_ST_TUBE,
    OXFORD_CIRCUS,
    WEAVER_TO_HOME,
    WEAVER_TO_WORK,
    journey_subentry,
    make_leg,
)

TIMES = {
    "days": ["mon", "fri"],
    "window_start": "07:00:00",
    "window_end": "09:30:00",
    "lead_minutes": 60,
}
LIVERPOOL_ST_PLACE, BANK = "HUBLST", "HUBBAN"
ONE_WAY = {"return": {"add_return": False}}
TO_WORK = {
    "name": "Home to work",
    "origin": HACKNEY_DOWNS,
    "changes": [LIVERPOOL_ST_PLACE],
    "destination": OXFORD_CIRCUS,
    **TIMES,
}


def defaults(result: dict[str, Any]) -> dict[str, Any]:
    """Return what a form is filled in with."""
    found = {}
    for key in result["data_schema"].schema:
        if callable(key.default):
            found[str(key)] = key.default()
        elif (value := (key.description or {}).get("suggested_value")) is not None:
            found[str(key)] = value
    return found


async def start(hass: HomeAssistant, entry: Any) -> tuple[dict[str, Any], Any]:
    """Open the page for a new journey. Return it, and a function to submit it."""
    flows = hass.config_entries.subentries
    result = await flows.async_init(
        (entry.entry_id, SUBENTRY_JOURNEY), context={"source": SOURCE_USER}
    )

    async def answer(**values: Any) -> dict[str, Any]:
        return await flows.async_configure(result["flow_id"], values)

    return result, answer


async def test_add_integration(hass: HomeAssistant, tfl) -> None:
    """It checks TfL, recovers from a failure, and can only be added once."""
    flows = hass.config_entries.flow
    result = await flows.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM

    tfl.mocker.clear_requests()
    tfl.mocker.get(
        "https://api.tfl.gov.uk/Line/Mode/tube,overground,dlr,elizabeth-line,tram",
        status=500,
    )
    result = await flows.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "cannot_connect"}

    tfl.apply()
    result = await flows.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].state is ConfigEntryState.LOADED
    assert tfl.count("/Status") == 0  # No journeys yet, so nothing to ask for

    result = await flows.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["reason"] == "single_instance_allowed"


async def test_add_journey_with_a_change(hass: HomeAssistant, tfl, setup) -> None:
    """One page is enough, as the lines are worked out. Mistakes can be corrected."""
    entry = await setup()
    result, answer = await start(hass, entry)
    assert result["step_id"] == "new"
    assert "origin" not in defaults(result)

    async def error(**changes: Any) -> str:
        values = {**TO_WORK, **ONE_WAY, **changes}
        result = await answer(**{k: v for k, v in values.items() if v is not None})
        assert result["step_id"] == "new"
        assert defaults(result)["name"] == "Home to work"  # Nothing typed is lost
        return result["errors"]["base"]

    assert await error(origin=None) == "missing_station"
    assert await error(destination=HACKNEY_DOWNS) == "same_station"
    assert await error(changes=[]) == "no_direct_train"
    assert await error(changes=[BANK]) == "no_direct_train"
    assert await error(changes=[LIVERPOOL_ST_PLACE] * 2) == "no_direct_train"
    assert await error(days=[]) == "no_days"
    assert await error(window_end="07:00:00") == "same_time"

    result = await answer(**TO_WORK, **ONE_WAY)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    # It reloaded by itself, and the new journey is there.
    assert hass.states.get("sensor.home_to_work_status").state == "good_service"
    (subentry,) = entry.subentries.values()
    by_hand = [make_leg(*leg).as_dict() for leg in (WEAVER_TO_WORK, CENTRAL_TO_WORK)]
    assert subentry.data["legs"] == by_hand
    assert set(subentry.data) == {"legs", *TIMES}
    assert tfl.count("/StopPoints") == 3  # Once for each line, however many tries


async def test_error_names_the_stations(hass: HomeAssistant, setup) -> None:
    """It says which part of the journey doesn't work."""
    _, answer = await start(hass, await setup())
    result = await answer(**{**TO_WORK, "changes": [BANK]}, **ONE_WAY)
    names = result["description_placeholders"]
    assert (names["origin"], names["destination"]) == ("Hackney Downs", "Bank")


async def test_walk_between_stations(hass: HomeAssistant, tfl, setup) -> None:
    """The two Bethnal Greens are apart, but close enough to walk."""
    entry = await setup()
    _, answer = await start(hass, entry)
    walk = [BETHNAL_GREEN, "940GZZLUBLG"]
    result = await answer(**{**TO_WORK, "changes": walk}, **ONE_WAY)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    (subentry,) = entry.subentries.values()
    ends = [(leg["origin"], leg["destination"]) for leg in subentry.data["legs"]]
    assert ends == [(HACKNEY_DOWNS, walk[0]), (walk[1], OXFORD_CIRCUS)]
    # Both are filled in when changing it.
    result = await entry.start_subentry_reconfigure_flow(hass, subentry.subentry_id)
    assert defaults(result)["changes"] == walk
    # Walking all the way isn't a journey.
    result = await answer_reconfigure(
        hass, result, origin=walk[0], changes=[], destination=walk[1]
    )
    assert result["errors"] == {"base": "no_direct_train"}


async def answer_reconfigure(
    hass: HomeAssistant, result: dict[str, Any], **changes: Any
) -> dict[str, Any]:
    """Submit a filled-in form with some changes."""
    return await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**defaults(result), **changes}
    )


async def test_choice_of_lines(hass: HomeAssistant, tfl, setup) -> None:
    """If two lines run between the same stations, it asks which."""
    tfl.lines.append({"id": "twin", "name": "Twin", "same_as": "central"})
    tfl.stops["twin"] = tfl.stops["central"]
    tfl.apply()
    entry = await setup()
    _, answer = await start(hass, entry)
    result = await answer(**TO_WORK, **ONE_WAY)
    assert result["step_id"] == "line"
    assert result["description_placeholders"] == {
        "origin": "Liverpool Street",
        "destination": "Oxford Circus",
    }
    options = result["data_schema"].schema["line"].config["options"]
    assert [option["label"] for option in options] == ["Central", "Twin"]
    result = await answer(line="central")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    (subentry,) = entry.subentries.values()
    assert [leg["line_id"] for leg in subentry.data["legs"]] == ["weaver", "central"]
    # It remembers the line when the journey is changed.
    result = await entry.start_subentry_reconfigure_flow(hass, subentry.subentry_id)
    result = await answer_reconfigure(hass, result)
    assert defaults(result) == {"line": "central"}


async def test_change_journey(hass: HomeAssistant, tfl, setup) -> None:
    """The old answers are filled in, and a change can be dropped."""
    entry = await setup(journey_subentry("To work", WEAVER_TO_WORK, CENTRAL_TO_WORK))
    (subentry_id,) = entry.subentries
    result = await entry.start_subentry_reconfigure_flow(hass, subentry_id)
    assert defaults(result) == {
        "name": "To work",
        "origin": HACKNEY_DOWNS,
        "changes": [LIVERPOOL_ST_PLACE],
        "destination": OXFORD_CIRCUS,
        "days": ["mon", "tue", "wed", "thu", "fri"],
        "window_start": "07:00:00",
        "window_end": "09:30:00",
        "lead_minutes": 90,
    }
    result = await answer_reconfigure(
        hass, result, name="Commute", changes=[], destination=LIVERPOOL_ST_PLACE
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    subentry = entry.subentries[subentry_id]
    assert subentry.title == "Commute"
    assert subentry.data["legs"] == [make_leg(*WEAVER_TO_WORK).as_dict()]
    assert entry.runtime_data.live.line_ids == {"weaver"}


async def test_change_journey_after_a_station_goes(
    hass: HomeAssistant, tfl, setup
) -> None:
    """If TfL no longer lists a station, it's left empty, and you're told which."""
    entry = await setup(journey_subentry("To work", WEAVER_TO_WORK, CENTRAL_TO_WORK))
    (subentry_id,) = entry.subentries
    everything = tfl.stops
    for gone, name, blank in (
        (HACKNEY_DOWNS, "Hackney Downs", "origin"),
        (OXFORD_CIRCUS, "Oxford Circus", "destination"),
    ):
        tfl.stops = {
            line: [stop for stop in stops if stop["id"] != gone]
            for line, stops in everything.items()
        }
        tfl.apply()
        hass.data.pop("tfl_status_network", None)
        result = await entry.start_subentry_reconfigure_flow(hass, subentry_id)
        assert result["errors"] == {"base": "station_gone"}
        assert result["description_placeholders"] == {"stations": name}
        ends = {"origin": HACKNEY_DOWNS, "destination": OXFORD_CIRCUS}
        del ends[blank]
        filled = defaults(result)
        assert {k: filled[k] for k in ends} == ends
        assert blank not in filled
        assert filled["changes"] == [LIVERPOOL_ST_PLACE]


async def test_stations_are_fetched_once_a_day(hass: HomeAssistant, tfl, setup) -> None:
    """TfL limits requests, but a new station shouldn't take for ever to show up."""
    entry = await setup()
    await start(hass, entry)
    fetched = tfl.count("StopPoints")
    await start(hass, entry)
    assert tfl.count("StopPoints") == fetched > 0
    when, network = hass.data["tfl_status_network"]
    hass.data["tfl_status_network"] = (when - 25 * 3600, network)
    await start(hass, entry)
    assert tfl.count("StopPoints") == 2 * fetched


async def test_names_cannot_be_blank(hass: HomeAssistant, tfl, setup) -> None:
    """A name of just spaces is refused, and spaces around one are dropped."""
    entry = await setup(
        journey_subentry("There", WEAVER_TO_WORK),
        journey_subentry("Back", WEAVER_TO_HOME, start="16:30:00", end="19:00:00"),
    )
    there, back = entry.subentries
    flows = hass.config_entries.subentries

    async def names(kind: str, *steps: dict[str, Any], **answers: Any) -> None:
        result = await flows.async_init(
            (entry.entry_id, kind), context={"source": SOURCE_USER}
        )
        for step in steps:
            await flows.async_configure(result["flow_id"], step)
        blank = await flows.async_configure(
            result["flow_id"], {**answers, "name": "  "}
        )
        assert blank["errors"] == {"base": "no_name"}
        done = await flows.async_configure(
            result["flow_id"], {**answers, "name": " Trip "}
        )
        assert done["title"] == "Trip"
        await hass.async_block_till_done()

    await names(SUBENTRY_COMMUTE, outbound=there, inbound=back)
    await names(SUBENTRY_JOURNEY, {"next_step_id": "new"}, **TO_WORK, **ONE_WAY)
    await names(
        SUBENTRY_JOURNEY, {"next_step_id": "reverse"}, {"journey": there}, **HOME_TIMES
    )


async def test_add_and_change_commute(hass: HomeAssistant, tfl, setup) -> None:
    """A journey and its reverse are filled in, whichever was added first."""
    entry = await setup(
        journey_subentry("Back", WEAVER_TO_HOME, start="16:30:00", end="19:00:00"),
        journey_subentry("Shops", CENTRAL_TO_WORK),
        journey_subentry("There", WEAVER_TO_WORK),
    )
    ids = {s.title: s.subentry_id for s in entry.subentries.values()}
    flows = hass.config_entries.subentries
    result = await flows.async_init(
        (entry.entry_id, SUBENTRY_COMMUTE), context={"source": SOURCE_USER}
    )
    pair = {"outbound": ids["There"], "inbound": ids["Back"]}
    assert defaults(result) == pair
    result = await flows.async_configure(
        result["flow_id"], {"name": "Office", **pair, "inbound": ids["There"]}
    )
    assert result["errors"] == {"base": "same_journey"}
    result = await flows.async_configure(result["flow_id"], {"name": "Office", **pair})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert hass.states.get("sensor.office_can_i_travel_today") is not None

    commute = next(s for s in entry.subentries.values() if s.title == "Office")
    result = await entry.start_subentry_reconfigure_flow(hass, commute.subentry_id)
    assert defaults(result) == {"name": "Office", **pair}
    changed = {"outbound": ids["Shops"], "inbound": ids["Back"]}
    result = await flows.async_configure(
        result["flow_id"], {"name": "Office", **changed}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert dict(entry.subentries[commute.subentry_id].data) == changed


async def test_commute_needs_two_journeys(hass: HomeAssistant, setup) -> None:
    """It says what to do first."""
    entry = await setup(journey_subentry("There", WEAVER_TO_WORK))
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_COMMUTE), context={"source": SOURCE_USER}
    )
    assert result["reason"] == "needs_two_journeys"


HOME_TIMES = {**TIMES, "window_start": "16:30:00", "window_end": "19:00:00"}
CENTRAL_TO_HOME = ("central", OXFORD_CIRCUS, LIVERPOOL_ST_TUBE)


def check_way_home(data: Any) -> None:
    """Check it matches the legs you'd get by adding the way back by hand."""
    by_hand = [make_leg(*leg).as_dict() for leg in (CENTRAL_TO_HOME, WEAVER_TO_HOME)]
    assert data["legs"] == by_hand
    assert {key: data[key] for key in HOME_TIMES} == HOME_TIMES
    assert set(data) == {"legs", *HOME_TIMES}


async def test_add_journey_and_return(hass: HomeAssistant, tfl, setup) -> None:
    """Both directions are added from one page, each with its own times."""
    entry = await setup()
    _, answer = await start(hass, entry)
    home = {"add_return": True, "window_start": "16:30:00", "window_end": "19:00:00"}

    result = await answer(**TO_WORK, **{"return": {"add_return": True}})
    assert result["errors"] == {"base": "missing_return_times"}
    same = {**home, "window_end": "16:30:00"}
    result = await answer(**TO_WORK, **{"return": same})
    assert result["errors"] == {"base": "same_time"}
    assert not entry.subentries  # Nothing is saved until it all works

    result = await answer(**TO_WORK, **{"return": home})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    out, back = entry.subentries.values()
    assert (out.title, back.title) == ("Home to work", "Work to home")
    assert out.data["window_start"] == "07:00:00"
    check_way_home(back.data)
    for name in ("home_to_work", "work_to_home"):
        assert hass.states.get(f"sensor.{name}_status").state == "good_service"


async def test_reverse_existing_journey(hass: HomeAssistant, tfl, setup) -> None:
    """A journey can be reversed later, once TfL answers."""
    entry = await setup(journey_subentry("Commute", WEAVER_TO_WORK, CENTRAL_TO_WORK))
    (original,) = entry.subentries.values()
    flows = hass.config_entries.subentries
    result = await flows.async_init(
        (entry.entry_id, SUBENTRY_JOURNEY), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU

    async def answer(**values: Any) -> dict[str, Any]:
        return await flows.async_configure(result["flow_id"], values)

    result = await answer(next_step_id="reverse")
    assert defaults(result) == {"journey": original.subentry_id}
    tfl.mocker.clear_requests()
    tfl.mocker.get(
        "https://api.tfl.gov.uk/Line/Mode/tube,overground,dlr,elizabeth-line,tram",
        status=500,
    )
    result = await answer(journey=original.subentry_id)
    assert result["errors"] == {"base": "cannot_connect"}
    tfl.apply()
    result = await answer(journey=original.subentry_id)
    assert defaults(result)["name"] == "Commute (return)"
    result = await answer(name="Commute home", **HOME_TIMES)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    first, second = entry.subentries.values()
    assert first == original
    check_way_home(second.data)


async def test_no_direct_train_back(
    hass: HomeAssistant, tfl, setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some loops only run one way. The journey itself can still be saved."""
    entry = await setup()
    _, answer = await start(hass, entry)
    original = LineRoute.paths

    def one_way(self: LineRoute, origin: str, destination: str) -> list[Any]:
        return [] if origin == OXFORD_CIRCUS else original(self, origin, destination)

    monkeypatch.setattr(LineRoute, "paths", one_way)
    home = {"add_return": True, "window_start": "16:30:00", "window_end": "19:00:00"}
    result = await answer(**TO_WORK, **{"return": home})
    assert result["step_id"] == "new"
    assert result["errors"] == {"base": "no_return"}
    assert result["description_placeholders"]["origin"] == "Oxford Circus"
    assert not entry.subentries
    result = await answer(**TO_WORK, **ONE_WAY)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert [s.title for s in entry.subentries.values()] == ["Home to work"]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Home to work", "Work to home"),
        ("Edmonton Green to Oxford Circus", "Oxford Circus to Edmonton Green"),
        ("Commute", "Commute (return)"),
    ],
)
def test_return_name(name: str, expected: str) -> None:
    """The suggested name reads naturally."""
    assert _return_name(name) == expected


async def test_tfl_down_when_adding_journey(hass: HomeAssistant, tfl, setup) -> None:
    """The flow stops with a reason."""
    entry = await setup()
    tfl.mocker.clear_requests()
    tfl.mocker.get(
        "https://api.tfl.gov.uk/Line/Mode/tube,overground,dlr,elizabeth-line,tram",
        status=500,
    )
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_JOURNEY), context={"source": SOURCE_USER}
    )
    assert result["reason"] == "cannot_connect"


async def test_tfl_goes_down_part_way(hass: HomeAssistant, tfl, setup) -> None:
    """What was entered is kept, to try again."""
    _, answer = await start(hass, await setup())
    tfl.mocker.clear_requests()
    tfl.mocker.get(
        "https://api.tfl.gov.uk/Line/weaver/Route/Sequence/inbound", status=500
    )
    result = await answer(**TO_WORK, **ONE_WAY)
    assert result["errors"] == {"base": "cannot_connect"}
    assert defaults(result)["origin"] == HACKNEY_DOWNS
    tfl.apply()
    result = await answer(**TO_WORK, **ONE_WAY)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_remove_journey(hass: HomeAssistant, setup) -> None:
    """Its entities go with it, and the other journey stays."""
    entry = await setup(
        journey_subentry("One", WEAVER_TO_WORK),
        journey_subentry("Two", CENTRAL_TO_WORK),
    )
    first = next(iter(entry.subentries))
    hass.config_entries.async_remove_subentry(entry, first)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.one_status") is None
    assert hass.states.get("sensor.two_status").state == "good_service"


async def test_calendar_link_options(hass: HomeAssistant, setup) -> None:
    """The link can be turned on, kept, replaced and turned off."""
    entry = await setup()
    hass.config.external_url = "https://example.ui.nabu.casa"
    flows = hass.config_entries.options

    async def submit(**values: bool) -> str | None:
        result = await flows.async_init(entry.entry_id)
        result = await flows.async_configure(result["flow_id"], values)
        if result["type"] is FlowResultType.FORM:
            url = result["description_placeholders"]["url"]
            assert url.startswith("https://example.ui.nabu.casa/api/tfl_status/")
            await flows.async_configure(result["flow_id"], {})
            assert entry.options["ical_token"] in url
        await hass.async_block_till_done()
        return entry.options.get("ical_token")

    first = await submit(ical_enabled=True)
    assert first and len(first) > 40
    assert await submit(ical_enabled=True, ical_reset=False) == first
    assert await submit(ical_enabled=True, ical_reset=True) not in (None, first)
    assert await submit(ical_enabled=False, ical_reset=False) is None


@pytest.mark.parametrize(
    ("internal", "external", "step", "start"),
    [
        ("http://10.0.0.5:8123", "https://ha.example.com", "link", "https://ha."),
        ("http://10.0.0.5:8123", None, "link_local", "http://10.0.0.5:8123/"),
    ],
)
async def test_link_works_as_soon_as_it_is_shown(
    hass: HomeAssistant, setup, hass_client_no_auth, internal, external, step, start
) -> None:
    """Nobody should have to submit the page first, or wait for a reload."""
    await hass.config.async_update(internal_url=internal, external_url=external)
    entry = await setup(journey_subentry("Work", WEAVER_TO_WORK))
    client = await hass_client_no_auth()
    flows = hass.config_entries.options
    flow = await flows.async_init(entry.entry_id)
    loaded = entry.runtime_data
    result = await flows.async_configure(flow["flow_id"], {"ical_enabled": True})
    assert result["step_id"] == step
    url = result["description_placeholders"]["url"]
    assert url.startswith(start)
    path = url[url.index("/api/") :]
    assert (await client.get(path)).status == 200
    await hass.async_block_till_done()
    assert entry.runtime_data is loaded
    flows.async_abort(flow["flow_id"])
    assert (await client.get(path)).status == 200


@pytest.mark.parametrize("failing", ["live_status", "planned_status"])
async def test_link_while_tfl_is_down(
    hass: HomeAssistant, tfl, setup, hass_client_no_auth, failing
) -> None:
    """The page says that the link has to wait, as it gives an error until then."""
    setattr(tfl, failing, 500)
    tfl.apply()
    entry = await setup(journey_subentry("Work", WEAVER_TO_WORK))
    client = await hass_client_no_auth()
    flows = hass.config_entries.options

    async def show_link() -> tuple[dict[str, str] | None, int]:
        flow = await flows.async_init(entry.entry_id)
        values = {"ical_enabled": True}
        if entry.options:
            values["ical_reset"] = False
        result = await flows.async_configure(flow["flow_id"], values)
        url = result["description_placeholders"]["url"]
        response = await client.get(url[url.index("/api/") :])
        return result["errors"], response.status

    assert await show_link() == ({"base": "not_ready"}, 503)
    setattr(tfl, failing, 200)
    tfl.apply()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert await show_link() == ({}, 200)
