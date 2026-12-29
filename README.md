# anki-crosspoint-api

Syncs Anki flashcards with a CrossPoint e-reader. It runs next to a self-hosted
Anki sync server and syncs with it as one more Anki client.

1. The reader sends the answers it has saved.
2. The service replays each one in Anki's own engine, at the time it was given,
   and syncs.
3. The reader downloads the cards for the next days.

The reader has no Anki code. The two files it exchanges with this service are
described in crosspoint-reader's
[docs/flashcard-formats.md](https://github.com/iBelieve/crosspoint-reader/blob/develop/docs/flashcard-formats.md).

## Safety

- The collection is backed up to `/data/backups` before answers are replayed.
- Every answer log received is kept in `/data/answers`, up to the last 500.
- Sending the same answers again does nothing.
- If Anki has a later review of a card, or the card is suspended, the reader's
  answer is added to its history and the schedule stays as it is.
- Burying, suspending, flagging (in red) and marking on the reader do the same in
  Anki, once each. Burying ends with the day it was done on, as in Anki, and is
  dropped if the card was reviewed in Anki after it.
- Answers for deleted or damaged cards, over a year old, or refused by Anki are
  skipped and logged. The reader deletes its copy, so they stay only in
  `/data/answers`. One dated in the future, by a fast clock, counts as given now.
- Cards with a side that has no text (only a picture) or with LaTeX are left out of
  the card file and logged, and so are damaged ones.
- The service never does a full upload. If the sync server asks for one, the
  sync fails.

## API

Both calls need `Authorization: Bearer <READER_TOKEN>`. An error has a status
other than 200 and a JSON body with `error`.

| Call | Body | Result |
|---|---|---|
| `POST /api/v1/answers` | the reader's answer log | counts as JSON: `received`, `damaged`, `replayed`, `already_recorded`, `history_only`, `outdated`, `actions`, `skipped` |
| `GET /api/v1/cards` | | a new card file |

After a 200 the reader may delete the answers it sent. `GET /healthz` needs no
token.

## Settings

[config.toml](config.toml) says which decks to send, for how many days, and how
to build a card from each note type.

| Variable | Meaning |
|---|---|
| `TZ` | your time zone, such as `America/Chicago`; Anki starts new days by it |
| `ANKI_SYNC_URL` | the sync server, such as `http://anki.example.com/` |
| `ANKI_SYNC_USERNAME`, `ANKI_SYNC_PASSWORD` | the Anki sync account |
| `READER_TOKEN` | at least 32 characters; make one with `openssl rand -hex 32` |
| `DATA_DIR` | default `/data`; needs to be kept between deploys |
| `PORT` | default 5000 |

## Deploying with Dokku

Try it first with a copy of the collection on a separate sync server. When
`ANKI_SYNC_URL` changes, the service drops its collection and downloads the new
one.

```sh
dokku apps:create flashcards
dokku storage:ensure-directory flashcards
dokku storage:mount flashcards /var/lib/dokku/data/storage/flashcards:/data
dokku config:set flashcards TZ=America/Chicago ANKI_SYNC_URL=... ANKI_SYNC_USERNAME=... ANKI_SYNC_PASSWORD=... READER_TOKEN=...
dokku nginx:set flashcards proxy-read-timeout 300s
dokku ps:scale flashcards web=1
dokku checks:disable flashcards
dokku domains:set flashcards flashcards.example.com
```

Then push this repository to the app and turn on HTTPS. The reader accepts only
certificates from Let's Encrypt. An address that is not reachable from the
internet needs the plugin's DNS challenge.

```sh
dokku letsencrypt:enable flashcards
dokku ports:report flashcards   # should list http:80:5000 and https:443:5000
```

Only one copy may run at a time, because Anki locks the collection; that is why
zero-downtime deploys are turned off.

## Development

```sh
uv sync
bin/test                # needs a C compiler and Linux
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

The tests run the real Anki engine and sync server with made-up cards. To try a
copy of a real collection, on this computer only:

```sh
uv run python tools/try_collection.py copy.anki2
```

- `native/clockshim.c` changes the clock that Anki sees. Anki works out
  intervals from the current time, so an answer from yesterday has to be
  replayed with yesterday's clock. The work runs in a process of its own, so
  nothing else is affected.
- `anki` is pinned exactly, because the engine uses private parts of it.
- After a change to the file formats, run
  `uv run python tests/fixtures/make_fixtures.py` and copy both files to
  `test/flashcards/fixtures` in crosspoint-reader.

## License

AGPL-3.0-or-later, as Anki is.
