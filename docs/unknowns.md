# What we don't know about TfL's data

TfL doesn't document these, and we haven't seen an example. Each entry says what the code
assumes, what happens if that's wrong, and how to find out. When one is settled, add a
saved reply to `tests/fixtures` with a test, and remove the entry.

Last reviewed: 29 December 2026.

## How a strike is shown once it's called off

- **Assumed:** the entry may be removed, or reworded, or have its dates changed.
- **If it's removed:** the strike alert says it's no longer listed, after two checks.
- **If it's reworded:** the alert passes on the new text. The calendar and the sensors
  still count it as a strike, as any mention of one does. That could be wrong for days.
- **To find out:** the integration records each change. After a strike is called off, look
  at `strike_history` in the diagnostics. The next ones listed are on 17–18 and 23–24
  February 2027. The API keeps no history of past strikes, so it has to be running then.

## Whether times are in UTC in summer

- **Assumed:** times ending in `Z` are UTC, as they say. In winter there's no difference.
- **If they're London times:** every planned closure in summer is an hour out.
- **To find out:** once closures after 28 March 2027 are listed, compare an entry's
  `validityPeriods` with the times in its text. A closure for the whole day starts at
  04:30 in winter. In summer it should be 03:30 if it's UTC.

## Whether one text is used for two severities

- **Assumed:** it can be, such as "severe delays here, minor delays on the rest" listed once
  for each. Entries are kept apart by severity as well as by text.
- **If it never happens:** nothing goes wrong.
- **To find out:** look for a line with two entries that share a `reason` but not a
  `statusSeverity`, on a day with severe delays.

## Whether "Service Closed" is used during a strike

- **Assumed:** severity 20 is the normal state overnight, unless its text mentions a strike.
- **If a strike day has severity 20 and no text:** the live status reads as good service.
  The planned entry for the strike still counts for trips.
- **To find out:** look at the live status of a line that's shut by a strike.

## Whether a line can come back with no status

- **Assumed:** in the live status this is a fault, so entities become unavailable. For
  planned works, it means that there are none.
- **If it's normal in the live status:** entities would be unavailable when all is well.
- **To find out:** look for "Empty status for" in Home Assistant's log.

## Which trains use which part of Liverpool Street

- **Assumed:** Elizabeth line trains use its own station there, as TfL lists nearly all of
  its routes that way. A few are listed from the main line station.
- **If you use one of those few:** a closure of just that stretch isn't noticed.
- **To find out:** see how TfL words a closure between the main line station and Stratford.
