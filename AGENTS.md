# AGENTS.md

Guidelines for anyone (human or agent) maintaining `bitokn/arc-transit-portal`.

## Architecture & Direction

1. **The browser version (`demo/`) is the public product.** Anyone can use it on GitHub Pages, and
   their rides never leave their device (enforced by a strict CSP `<meta>` policy and self-hosted
   assets).
2. **The server (`app/`) is a private single-owner sync box.** It fetches from `myarc.ca`, stores
   the owner's SQLite ledger, and serves the phone widget. It exposes no public converter or API
   explorer to strangers.
3. **One shared specification keeps both engines aligned:** `conformance/cases.json` defines tap
   pairing, route matching, what past rides say about an unclear one, merging, ride editing, stop
   normalization, and calendar layout/color parity across both Python (`app/`) and JavaScript
   (`demo/js/`). Only the browser version guesses a missing exit from the next boarding
   (`demo/js/guesses.js`), because many people who use it never tap off.
4. **Fail closed when uncertain.** Refuse to start on unsafe server configuration, keep ambiguous
   or incomplete rides in the review queue instead of auto-confirming guesses, and never report
   success when a save or import failed. A guess somebody accepted stays marked (`is_guessed`), a
   real exit tap replaces it, and it never counts as history for the next guess.
5. **Do not merge the two UIs or rewrite one engine into the other language** without explicit
   owner approval.
6. **The two pages share one look.** `app/static/styles.css` and `demo/styles.css` are the same
   file: change one, copy it over the other (`tests/test_shared_look.py` compares them). A function
   with the same name in `app/static/app.js` and `demo/js/app.js` does the same job on both pages,
   so fix it in both.

## Operational & Privacy Rules

- **The owner merges and deploys.** Never push to `main`, deploy to the live VM, or touch the
  production ledger without explicit go-ahead for that step. A merge to `main` does two of these at
  once: it publishes the public page and updates the server (`.github/workflows/deploy.yml`).
- **Workflow logs are public.** Never let a workflow print the server's name, address or log, or
  anything from the ledger (`deploy/from_github.sh` filters what it shows).
- **Never log in to `myarc.ca` from tests or experiments.** Repeated failed logins can lock the
  owner's real account. Always use mocked HTTP sessions in tests.
- **No real personal data anywhere.** Never put real Arc exports, ledgers, personal emails, tokens,
  IP addresses, or real ride details into the repository, issues, pull requests, or logs.
- **Schema changes use `PRAGMA user_version` migrations.** Add a new numbered migration step in
  `app/db.py` (`MIGRATIONS`) so existing databases upgrade atomically in a transaction.
- **Keep middleware as plain ASGI.** Avoid `@app.middleware("http")` (`BaseHTTPMiddleware`), which
  interferes with `BodyLimitMiddleware` 413 responses.
- **Keep `app/main.py` side-effect free at import time.** Start uvicorn with
  `--factory app.main:create_app`.
- **Keep dependencies and CI actions pinned.** Update `requirements.lock`, `requirements-dev.lock`
  (verified for Python 3.11.2+ and 3.12), and full 40-character GitHub Action commit SHAs.

## Development Workflow

- **Never skip or weaken existing tests to get a pass.**
- **To change ride pairing, matching, merging, editing, or calendar rules:** update
  `conformance/cases.json` first, then update both Python and JavaScript engines until both pass.
- **Keep pull requests small and focused** (one change or finding per PR) and state clearly what
  was tested and what could not be verified locally.
- **Run all checks before committing:**

```bash
ruff check app scripts tests
ruff format --check app scripts tests
mypy
pytest -v
node --test demo/tests/*.test.mjs
python3 scripts/build_demo_data.py --offline
```
