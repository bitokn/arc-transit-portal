# Shared test cases

The server (Python) and the browser version (JavaScript) each have their own tap pairing, route
matching and ride ledger. `cases.json` is the one description of how both must behave.
`tests/test_conformance.py` and `demo/tests/conformance.test.mjs` run every case against their
engine, so the normal test commands and CI already include them.

**Changing how rides are paired, matched, merged or edited? Change `cases.json` first, then both
engines.**

## A case

- `steps` run in order on an empty ledger:
  - `import`: the lines of an Arc export, newest first, as myarc.ca writes them. Optional `header`
    and `options` (`auto_pick_first`, `allow_time_shift`).
  - `edit` (with `set`), `choose` (with `route` and `direction`), `accept_suggestion`, `delete`,
    `restore`: what a person does to the ride that was boarded at the given time.
  - `result`: `ok` if left out, or `warning` (import blocked) or `error` (refused, nothing saved).
- `rides` is the whole ledger afterwards, deleted rides included, ordered by boarding time. Only
  the fields listed for a ride are compared. `candidates` is its route choices, in order.

`patterns` is the timetable all cases use. LRT lines come from each engine.

## Known gaps

`known_gap` says how an engine still gets a case wrong. The case must then fail in that engine:
once the engine is fixed, the test fails until the marker is removed. Never add a marker to make
a change pass.
