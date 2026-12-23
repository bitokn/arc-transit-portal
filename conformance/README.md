# Shared test cases

The server (Python) and the browser version (JavaScript) each have their own tap pairing, route
matching and ride ledger. `cases.json` is the one description of how both must behave.
`tests/test_conformance.py` and `demo/tests/conformance.test.mjs` run every case against their
engine, so the normal test commands and CI already include them. Both engines pass every case;
there is no way to mark one as an expected failure.

**Changing how rides are paired, matched, merged or edited? Change `cases.json` first, then both
engines.**

## A case

- `steps` run in order on an empty ledger:
  - `import`: the lines of an Arc export, newest first, as myarc.ca writes them. Optional `header`
    and `options` (`auto_pick_first`, `allow_time_shift`).
  - `edit` (with `set`), `choose` (with `route` and `direction`), `accept_suggestion`, `delete`,
    `restore`: what a person does to the ride that was boarded at the given time. Confirming a
    ride without a route looks the route up from its stops. Setting a waiting status asks about the
    ride again, as if it were new; that is how the server undoes an answer.
  - `result`: `ok` if left out, or `warning` (import blocked) or `error` (refused, nothing saved).
- `rides` is the whole ledger afterwards, deleted rides included, ordered by boarding time. Only
  the fields listed for a ride are compared. `candidates` is its route choices, in order. `likely`
  says whether the best guess is strong: only one route fits, or past rides clearly favour it.

`auto_pick_first` accepts the likely routes of the import and marks them as guessed. The browser
version has a button for that instead, so its test accepts them right after the import.

Guessing a missing exit from the next boarding exists only in the browser version. It is described
in `demo/js/guesses.js` and tested in `demo/tests/guesses.test.mjs`.

`patterns` is the timetable all cases use. LRT lines come from each engine. `linked_stops` says
which stops a ride from (or, with `before`, to) a stop can have at its other end. `calendar_cases` pins
per-month route colors, direction shading, ride ordering, and Monday-first week layouts across
`app/calendar_render.py` and `demo/js/calendar.js`.
