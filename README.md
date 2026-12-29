# TfL Journey Status for Home Assistant

[![Checks](https://github.com/TomAFrench/ha-tfl-status/actions/workflows/checks.yml/badge.svg)](https://github.com/TomAFrench/ha-tfl-status/actions/workflows/checks.yml)

Tells you whether there is disruption between the stations you travel between, not just
somewhere on the line. It covers the Tube, Overground, DLR, Elizabeth line and trams, and
journeys can change between lines. It uses TfL's public API, with no account or key.

## Install

Needs Home Assistant 2026.10 or later.

1. Add this repository to [HACS](https://hacs.xyz), download it, and restart Home
   Assistant.

   [![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=TomAFrench&repository=ha-tfl-status&category=integration)

   If the button doesn't work, open HACS, choose **Custom repositories** from the
   three-dot menu, and add `https://github.com/TomAFrench/ha-tfl-status` as an
   **Integration**. To install without HACS, copy `custom_components/tfl_status` into the
   `custom_components` folder of your config instead.
2. Go to **Settings > Devices & services > Add integration** and choose
   **TfL Journey Status**.
3. Select **Add journey**. Choose the stations you travel from and to, every station where
   you change, and when you travel. The lines are worked out for you. You're only asked if
   more than one runs directly between two of your stations.

   If you walk between two stations to change, add both.

   A journey goes one way, so to track your trip home as well, turn on **Add the way
   back too** and enter its times.

To reverse a journey you've already added, select **Add journey** and choose **Way back
for a journey you've added**. The two are separate from then on, so changing one doesn't
change the other.

To remove it, delete the integration, then remove it in HACS (or delete the folder) and
restart.

## What each journey gets

| Entity | Meaning |
| --- | --- |
| Status | Worst disruption right now: good service, minor, severe or no service. Its attributes have TfL's text, and any `knock_ons`. |
| Disrupted now | On if anything affects the journey right now, at any time of day. |
| Trip at risk | On only from your alert time until the end of your travel times, if the rest of the trip is affected. |
| Trip alert | An event for notifications: `disrupted`, `worsened` or `cleared`. |

Knock-ons are closures elsewhere on the line that may mean fewer trains for you. They
don't count as disruption.

## Commutes

A commute combines a journey there and a journey back into one sensor that answers "can I
go to the office today?" Add both journeys, then select **Add commute**. If two journeys
are the reverse of each other, they're filled in for you.

Its **Can I travel today** sensor shows the worst of the trips you still have to make:

| State | Shown as |
| --- | --- |
| `good_service` | Yes |
| `minor` | Yes, with minor disruption |
| `severe` | Maybe, there's severe disruption |
| `no_service` | No, part of the route has no service |
| `no_trip` | No more trips today |

Its `outbound` and `inbound` attributes say which way is affected, and why.

Until a trip's alert time, only planned closures and strikes count towards it. A fault at
7:00 affects your trip in, but isn't held against your trip home, as it will probably be
fixed by then. Once you've travelled in, only the trip home counts.

If you delete one of the two journeys, the sensor becomes unavailable until you choose
another under **Change commute**.

## Notifications

HACS doesn't install the notification blueprint, so import it separately:

[![Import blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2FTomAFrench%2Fha-tfl-status%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Ftfl_status%2Ftrip_alert.yaml)

Create an automation from **TfL trip alert**, choose your journeys' Trip alert entities
and the **Strike alert** entity, and set the action to notify your phone with `{{ title }}` and `{{ message }}`.

You're told once when a trip is disrupted, again if it gets worse, and when it clears.

**Strike alert** covers the lines on all of your journeys. It fires when TfL lists a strike
in the next 60 days (`announced`), changes its dates or wording (`updated`), or stops
listing it before it starts (`unlisted`). The strike may be off, but check the
news before relying on that. You're told after two checks in a row agree, which adds
about 30 minutes. Read the message of an update too, as TfL may reword a strike's entry to
say that it's off.

### What TfL says when a strike is called off

We don't yet know how TfL shows this, so the integration records what it says. For each
line with a strike, it keeps TfL's entries about it, plus anything else planned for the
same dates, and adds a new version whenever they change. It also keeps what the live
status says about strikes. Each version has the times it was first and last seen.

To see it, open the integration's page, choose **Download diagnostics** from its menu, and
look for `strike_history`. That part names your lines but not your stations or times. The
rest of the file does include your journeys, so share only that part.

## Calendar apps

The **Planned disruption** calendar has the closures and strikes in the next 60 days that
affect any of your journeys, including those outside your travel times. There's one calendar
for all of them, so each strike or closure is listed once, with the journeys it affects.

Under **Configure**, turn on the iCal link and subscribe to it in your calendar app. The
app must be able to reach your Home Assistant. With Home Assistant Cloud, remote access
has to be on. The page says so if the link only works at home. Anyone with the link can read the calendar, so keep it private. You can
replace it in the same place. Calendar apps choose how often to refresh, and some take
up to a day.

## How it decides

- A closure counts if it covers two neighbouring stations on your journey, in your
  direction. One station isn't enough, as the closure may run the other way from there.
- If TfL doesn't say where a problem is, it counts for the whole line.
- A strike on your line always counts.
- Where a line has two branches between your stations, both must be affected at the same
  time. If they are, it's as bad as the better one, as you can still go that way.
- Live status is checked every 5 minutes from your alert time until you've travelled, and
  every 30 minutes otherwise. Planned works are checked every 6 hours, or every
  30 minutes from 3 days before a strike on your lines until it's over, as strikes are
  often called off late. One request covers all of your journeys.

Limits: bank holidays are treated as normal days, and closures of a station itself (when
trains don't stop) aren't checked. If TfL changes a line's route, go through
**Change journey** again.

Some of what TfL sends is undocumented. [What we don't know](docs/unknowns.md) lists what the
integration assumes, and how to check.

## Development

```sh
git clone https://github.com/TomAFrench/ha-tfl-status
cd ha-tfl-status
uv sync
uv run pytest -n auto
uv run ruff check . && uv run ruff format --check .
```

The tests run inside a real Home Assistant core, using
[pytest-homeassistant-custom-component](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component).
TfL is replaced with responses saved on 29 December 2026.

Powered by TfL Open Data.

### Releases

[release-please](https://github.com/googleapis/release-please) keeps a pull request open with
the next version and changelog. Merge it to make the release. To run the checks on it first,
select **Approve workflows to run** in the pull request.

It works out the version from commit messages on `main`. Pull requests are squash-merged, so
those are their titles, which CI checks. Start them with `feat:` for something new, `fix:` for
a bug, or `docs:`, `test:`, `ci:` or `chore:` for the rest, which don't make a release. Add
`!`, as in `feat!:`, if people will have to change something.

## Licence

[MIT](LICENSE)
