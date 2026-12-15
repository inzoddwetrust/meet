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
  (`docker-compose.yml`) -- `app` and `db`, and Jitsi: `prosody`, `jicofo`,
  `jvb`, `web` (images of the release `stable-11509-1`) and `turn` (coturn),
  pinned by tag and digest; `persistent: true` -- the database and the
  volumes outlive `destroy` and `reinstall`. Its environment:
  `POSTGRES_PASSWORD`, `MEET_JWT_SECRET` (signs the entry tokens; prosody
  checks them with it), `JICOFO_AUTH_PASSWORD`, `JVB_AUTH_PASSWORD`,
  `TURN_SECRET`, `MEET_PROSODY_SECRET` (prosody shows it on app's internal path) -- minted by the machine; `MEET_PUBLIC_HOST` -- the domain
  `meet` of the passport; `MEET_PUBLIC_IP` -- the box's public address, a
  parameter; and `MEET_CONSUMER_KEYS`, a secret file the owner gives in the
  passport -- the consumers of meet and their keys, one `<consumer id>:<key>`
  per line, one or two keys each; the app reads it at
  `/run/secrets/consumer_keys` once at start and does not start on a file it
  cannot use. `host`: the domains `meet` (Jitsi's web; its BOSH at
  `/http-bind`, unbuffered, read for 150 s) and `api` (the app, only `/v1/` opened: `only: true`); the ports
  of the video bridge (10000/udp) and of TURN (3478 udp and tcp, relay
  49160--49199/udp). Entry is by the app's token only: no guests, no empty
  token; signalling is BOSH, no WebSocket. An entry gives the client what it
  connects by: the address of the signalling with its room
  (`https://<meet>/http-bind?room=<room>`), the XMPP domain, the domain of
  the rooms and the stack's STUN (coturn, `stun:<meet>:3478`) -- the
  constants of `backend/app/entry_token.py`. prosody asks the app before it
  makes a conference (`mod_reservations`) and tells it who enters and leaves
  each room and when a room is destroyed (meet's own module
  `prosody/mod_meet.lua`, mounted read-only) -- on the app's internal path
  `/internal/prosody/`, which the public route never reaches.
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
  settings, the paths of its secret files, prosody's token settings and the
  domains and STUN port an entry gives agree), `check_stack.py` (the stack
  with Jitsi, up: run by CI, needs a docker daemon; its `--selftest` runs
  anywhere).

CI (`.github/workflows/ci.yml`) runs five jobs: backend (ruff, mypy, pytest
against Postgres), checks of the repository, the stack with Jitsi (up with
throwaway values, healthy; prosody takes the app's token and refuses none and
another secret's; its modules are those of the release; a host in by the token
over BOSH, connected by what its entry gives -- entered, left, and the end
for everyone -- read back from the feed; coturn answers STUN on the port the
entry gives; stopped and up again),
image (the pins resolve, the probes) and `pridem check` of the repository at
the machine's release `v0.1.25`.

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
