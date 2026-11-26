# meet

meet is a narrow service of video meetings for any number of consumers, none
of them special. A consumer creates a meeting; a meeting has one main room and
may have more; a participant enters it under a role, as an opaque id the
consumer gives, and meet reports the events of the meeting as facts -- who
entered and left which room and when, when the meeting was closed and by
whom -- never what they mean: what a fact means is the consumer's to decide.
What depends on a consumer's business comes as a parameter of its request,
each with a safe default of meet. The deploy machine of Primer installs it from
`primer.yaml` as a service (`kind: service`); it started as a copy of
`primer-blank@754f856`.

- `primer.yaml` -- what the machine installs: the stack `meet`
  (`docker-compose.yml`), its services `app` and `db`; `persistent: true` --
  the database outlives `destroy` and `reinstall`. Its environment:
  `POSTGRES_PASSWORD`, minted by the machine, and `MEET_CONSUMER_KEYS`, a
  secret file the owner gives in the passport -- the consumers of meet and
  their keys, one `<consumer id>:<key>` per line, one or two keys each; the
  app reads it at `/run/secrets/consumer_keys` once at start and does not
  start on a file it cannot use.
- `backend/` -- the app: FastAPI, SQLAlchemy (async), Postgres, alembic.
  `primer_report/` serves `/health` and `/ready` and writes JSON logs with
  `X-Request-ID` -- a copy of `primer-blank@754f856:backend/primer_report`,
  byte for byte. `/health` reports the edition `standard` and the modules
  `meetings`, `entry`, `events`; `/ready` is 200 only when the database is at
  the head of the migrations. The tables -- meetings, rooms, participants,
  events -- hold every row with its consumer, and `app/store.py` reads and
  writes them for one consumer at a time.
- `probes/` -- checks of the built image and of the compose file; they need
  a docker daemon.
- `ci/` -- checks of the repository, each with `--selftest`:
  `check_image_pins.py` (every image pinned by tag and digest),
  `check_consumer_words.py` (no word of a consumer of meet anywhere in the
  repository), `check_config.py` (`primer.yaml`, compose, the app's
  settings and the paths of its secret files agree).

CI (`.github/workflows/ci.yml`) runs four jobs: backend (ruff, mypy, pytest
against Postgres), checks of the repository, image (the pins resolve, the
probes) and `pridem check` of the repository at the machine's release `v0.1.10`.

## Tests on your machine

Python 3.12 exactly, Postgres 16; every package is installed by its hash.
Names and password are those of `.github/workflows/ci.yml`:

```
sudo -u postgres psql -c "CREATE USER meet PASSWORD 'ci-only-password'" \
                      -c "CREATE DATABASE meet_test OWNER meet"

cd backend
python3.12 -m venv .venv
export PATH="$PWD/.venv/bin:$PATH"
pip install --require-hashes -r requirements-dev.lock
export DATABASE_URL=postgresql+asyncpg://meet:ci-only-password@127.0.0.1:5432/meet_test
ruff check . ../probes ../ci && ruff format --check . ../probes ../ci
mypy . && mypy ../probes ../ci
python -m pytest tests/

cd ..
python ci/check_image_pins.py --selftest && python ci/check_image_pins.py
python ci/check_consumer_words.py --selftest && python ci/check_consumer_words.py
python ci/check_config.py --selftest && python ci/check_config.py
```

The suite refuses a database whose name does not end with `_test`.
`pridem check` of the repository: install the machine as the job `check` of
CI does, then `pridem check "$PWD"`; it needs the `docker compose` binary, not
a daemon.
