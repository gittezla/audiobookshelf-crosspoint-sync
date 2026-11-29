# audiobookshelf-crosspoint-sync

Listen to a book on the way home, continue reading it on your e-ink reader at exactly that sentence, and the other way round. Self-hosted, offline transcription, no cloud speech service, and you trigger it by telling Claude "audiobook to e-book".

It connects [Audiobookshelf](https://www.audiobookshelf.org) (your audiobooks) with [CrossPoint](https://github.com/crosspoint-reader/crosspoint-reader) e-readers (Xteink X3, X4, X4 Pro and others) through [CrossPoint Sync](https://github.com/crosspoint-reader/crosspoint-sync). Everything runs in Docker on a NAS or home server. Whisper transcribes your audiobooks on the CPU, the sync looks up which words are spoken at your position, finds exactly these words in the EPUB, and sets the other side.

```
"audiobook to e-book"                                                             "e-book to audiobook"

  Audiobookshelf ──> second 14,663                        page on the reader <── CrossPoint reader
                          │                                       │                (Sync Progress)
                          ▼                                       ▼
                 words spoken there                       words on that page
                 (Whisper, on your NAS)                           │
                          │                                       │
                          └────────> same words found <───────────┘
                          ┌───────── on the other side ───────────┐
                          ▼                                       ▼
                 place in the EPUB                     second in the audiobook
                          │                                       │
                          ▼                                       ▼
  CrossPoint Sync ──> reader opens that page        Audiobookshelf ──> app continues there
                      (1.5 pages earlier)                              (1 minute earlier)
```

## Why not just use the percentage or the chapter?

Because neither works for audiobooks.

- **Percentages drift.** Credits, forewords, appendices and changes in narration speed add up. In my library, converting time to percent landed 20 pages away on average (median).
- **Chapter numbers lie.** Many audiobooks, especially from Audible, are cut into dozens of short pieces. In one of mine the audio file says "Chapter 56" where the narrator says "Chapter Thirteen".

Words do not drift. A few seconds of speech identify a place in a book almost like a fingerprint, even if the speech recognition gets a third of the words wrong. And if the match is not certain, nothing is written. There is no fallback to guessing.

## What you need

- A NAS or home server with Docker Compose v2, x86_64 or ARM64, with about 1.5 GB of free memory. Mine is a small Intel N100 NAS.
- Your audiobooks as DRM-free files (mp3, m4b, m4a, flac, ogg, opus) and the matching EPUBs.
- An e-reader with CrossPoint, or another reader that talks to CrossPoint Sync.
- Optional: Claude or any other MCP client. There is a command line as well.

### Which readers work

Everything that runs [CrossPoint](https://crosspointreader.com) and can therefore talk to CrossPoint Sync. According to the project that currently includes the Xteink X3, X4, X4 Pro and X4 Classic, Seeed reTerminal Sticky, M5PaperMono, Metalio E-Ink 4, EEGOREAD A4 and Boox Picco. I only own and tested the **Xteink X4 Pro**.

CrossPoint Sync also speaks the KOSync protocol, so **KOReader** devices (Kobo, Kindle, PocketBook, Android) may work too. Reading their position is implemented and covered by a test, but I have no such device. Reports are welcome.

## Audiobooks and EPUBs

**Audiobooks.** One folder per book, with one or more audio files in it:

```
audiobooks/
├── Author/
│   └── Book Title/
│       └── Book Title.m4b
└── Series/
    ├── Book 1/
    │   ├── 01.mp3
    │   └── 02.mp3
    └── Book 2/
        └── Book 2.mp3
```

If you bought your audiobooks at Audible, [Libation](https://github.com/rmcrackan/Libation) can download and archive your own library. Let it create one folder per book and point `AUDIOBOOKS_DIR` at the result, or copy finished books over. The folder is mounted read-only everywhere, nothing is ever changed in it. Please only use books you have bought, and check what your local law says about backups.

**EPUBs.** Put them into `ebooks/` (or set `EBOOKS_DIR`). The **file name has to be the same as on the reader**, because CrossPoint recognises a book by its file name. Only a trailing `[id]` in brackets, as some shops add it, may be missing on one side. It has to be the same edition in the same language as the audiobook, and unabridged.

You do not need an EPUB for every audiobook. Transcribe now, buy the e-book later, and the pairing works immediately.

## Setup

### 1. Get the files

```bash
git clone https://github.com/gittezla/audiobookshelf-crosspoint-sync.git
cd audiobookshelf-crosspoint-sync
cp .env.example .env
```

Edit `.env`: `TZ`, `BIND_IP` (the LAN address of your server), `AUDIOBOOKS_DIR`, and `PUID`/`PGID` of a user that may read the audiobooks.

Already running Audiobookshelf or CrossPoint Sync? Remove that service from `docker-compose.yaml` and set `ABS_URL` or `CROSSPOINT_URL` instead. The audiobook folder must then be mounted into the transcriber at the same path as in your Audiobookshelf container.

### 2. Start Audiobookshelf and CrossPoint Sync

```bash
docker compose up -d audiobookshelf crosspoint-sync
```

- **Audiobookshelf**, `http://<server>:13378`: create the admin account, add a library of type Books with the folder `/audiobooks`, let it scan. Then create an API key (Settings, API Keys) and put it into `secrets/abs_token`. Use the user whose listening position you want to sync.
- **CrossPoint Sync**, `http://<server>:8098/app/`: create an account. Put the user name into `.env` (`CROSSPOINT_USER`) and the password into `secrets/crosspoint_password`. Then set `CROSSPOINT_REGISTRATION_DISABLED=true`.
- **MCP password**: `openssl rand -hex 32 > secrets/mcp_token`

### 3. Connect the reader

On the reader, under Settings, Connectivity, CrossPoint Sync:

| Setting | Value |
| --- | --- |
| Username, Password | your CrossPoint Sync account |
| Sync Server URL | `http://<server>:8098` |
| Server Type | CrossPoint |
| Send Metadata | on (this is how the file name gets to the server) |
| Sync Behavior | **Ask every time** (see below) |

Run Authenticate. Copy a book to the reader, open it, and run **Sync Progress** once from the reader menu. From then on the server knows it.

### 4. Build and start the rest

```bash
docker compose up -d --build
docker compose logs -f transcriber sync
```

The first build downloads the Whisper model (about 150 MB for `base`) and bakes it into the image. At runtime the transcriber has no internet access at all.

### 5. Connect Claude

**Claude Code** on your computer:

```bash
claude mcp add --transport http audiobook-sync http://<server>:8765/mcp --header "Authorization: Bearer <content of secrets/mcp_token>"
```

Add the address to `ALLOWED_HOSTS` in `.env`, for example `ALLOWED_HOSTS=localhost:8765,192.168.1.10:8765`, and restart.

**claude.ai, desktop and phone** need a server they can reach from outside. Do not publish the port. Use a Cloudflare Tunnel with Cloudflare Access in front; I described that setup step by step in **[nas-mcp-server](https://github.com/gittezla/nas-mcp-server)**. With that running:

1. Add another public hostname to the same tunnel, for example `sync.example.com`, service `http://audiobook-sync:8000`, and an Access application for it like the first one.
2. Fill in `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD`, `ALLOWED_EMAILS` and `ALLOWED_HOSTS=sync.example.com` in `.env`.
3. Start with the override file. It joins the tunnel's network and switches to checking the Access login on every request:

   ```bash
   docker compose -f docker-compose.yaml -f docker-compose.cloudflare.yaml up -d
   ```
4. Add `https://sync.example.com/mcp` as a custom connector in Claude.

It helps Claude to know how you talk about this. [docs/claude-skill.md](docs/claude-skill.md) is a ready-made skill for it.

**Without Claude**, on the command line:

```bash
docker compose exec sync python -m absync.cli status "Book Title"
docker compose exec sync python -m absync.cli to-reader "Book Title" --confirm
docker compose exec sync python -m absync.cli to-audiobook "Book Title" --confirm
```

## Using it

Every sync starts with a preview that shows the sentence it has found. Only after that (`confirm`) something is written.

### Listened, want to read on

1. Pause the audiobook, so the app uploads its position.
2. Tell Claude: *"audiobook to e-book, Book Title"*.
3. On the reader, inside the book: **Sync Progress**, then **Apply Remote**.

You land one and a half pages before the sentence you heard, so you can find your way back in.

### Read, want to listen on

1. On the reader, inside the book: **Sync Progress** (Upload Local).
2. Tell Claude: *"e-book to audiobook, Book Title"*.
3. Open the audiobook again in the app. It starts one minute before the page you were on.

### The narrator has just said "Chapter Fourteen"

Pause and say: *"audiobook to e-book, the audiobook is at the beginning of chapter 14"*. The reader goes to the beginning of that chapter, without any transcription. "14", "Fourteen", "XIV" and "Prologue" all work, in English and German. If a number exists several times (omnibus, several parts), you get a choice. It is the chapter the narrator announces, never the number shown by the audiobook app.

### The first time with a book

There is no list to maintain. The first sync of an audiobook listens to a stretch from its middle, looks for it in all your EPUBs and suggests the one that contains it. You confirm once. This also works with different titles, and with an omnibus that contains several novels.

### Transcription in advance

Transcribed stretches are looked up in a fraction of a second. A place that is not transcribed yet is transcribed on the spot, which takes 5 to 20 seconds. So you can start right away, the transcription in advance is only there for speed.

`TRANSCRIBE` in `.env` decides what is worked off in the background:

- `matched` (default): audiobooks for which there is an EPUB with the same title, and all paired books
- `all`: everything
- `manual`: only what you ask for ("transcribe Book Title first") and paired books

The list is updated once an hour. Ask *"how far is the transcription?"* for the progress.

### Listening apps

Any app that syncs with Audiobookshelf works for listening. The delicate part is the way back, because an app that still has the book loaded may not notice that the position has changed on the server, play from its own old place and upload that again:

- **[Lissen](https://github.com/GrakovNe/lissen-android)** (Android): swipe the mini player away *before* syncing, and open the book again afterwards. Known as [issue 588](https://github.com/GrakovNe/lissen-android/issues/588).
- **Official Audiobookshelf app** (Android, beta): according to its source code it fetches the server position when you come back to the app and jumps there while paused. Starting from the notification or the headphones without opening the app does not do that.

If a place gets overwritten anyway, the result of the sync names the chapter mark of the audio file, so you can jump there by hand.

## Tools

| Tool | What it does |
| --- | --- |
| `sync_status` | compare both positions, changes nothing |
| `sync_to_reader` | audiobook position to the reader, or the beginning of an announced chapter |
| `sync_to_audiobook` | reader position to the audiobook |
| `list_books` | audiobooks and the EPUB each one is paired with |
| `unpair` | forget a wrong pairing |
| `transcription_status`, `transcription_add`, `transcription_remove` | what is transcribed in advance |

## Settings

Everything is in `.env`, see [.env.example](.env.example).

| Variable | Default | Meaning |
| --- | --- | --- |
| `BIND_IP` | `127.0.0.1` | Address the ports are bound to. Your LAN address, never a public one. |
| `AUDIOBOOKS_DIR`, `EBOOKS_DIR` | `./audiobooks`, `./ebooks` | Your books, mounted read-only |
| `PUID`, `PGID` | `1000` | User that may read the audiobooks |
| `TRANSCRIBE` | `matched` | `matched`, `all` or `manual` |
| `WHISPER_MODEL` | `base` | `tiny` to `large-v3`. `base` is enough: the words only have to be recognised again, not written correctly. |
| `DEFAULT_LANGUAGE` | `en` | Used if Audiobookshelf does not know the language of a book |
| `TRANSCRIBE_CPUS`, `TRANSCRIBE_THREADS` | `1.5`, `2` | How much CPU the transcription may use |
| `PAUSE_AT_CELSIUS`, `PAUSE_AT_LOAD`, `KEEP_FREE_MB` | `80`, `6`, `900` | It pauses when the machine is hot, busy or short of memory |
| `REWIND_SECONDS`, `REWIND_PAGES` | `60`, `1.5` | How much is repeated after a sync |
| `ALLOWED_HOSTS` | `localhost:8765` | Host names under which the MCP server is called |
| `AUTH_MODE` | `token` | `token`, or `cloudflare` through the override file |

## Numbers

Measured on an Intel N100 NAS with 8 GB of memory, German audiobooks, Whisper `base` (int8, CPU only):

| | |
| --- | --- |
| Transcription with 1.5 CPUs, lowest priority | about 5 times real time, so about 2.5 hours for a 12 hour book |
| Memory of the transcriber | about 530 MB, released when there is nothing to do |
| 12 test excerpts of 45 seconds from two books | 12 of 12 places found (`base`, `small` and a commercial cloud service alike) |
| One place every minute of a transcribed book (145) | 145 found, all in the right order |
| Time to look up a transcribed place | 0.1 seconds |
| Audiobook to text and back (40 random places) | 0.5 seconds off (median), 8.5 seconds at most |

The CPU of such a small machine gets warm. With two full cores mine jumped to 88 °C, which is why the default is 1.5 CPUs plus a pause at 80 °C.

## Status

The same approach has been running since November 2026 as part of my own larger MCP server. This repository is a standalone, cleaned-up version of it, and it is young. Before publishing it was checked like this:

- 78 automated tests with synthetic books, fake services and simulated recognition errors (`tests/`)
- positions compared with a re-implementation of how the CrossPoint firmware resolves them: 1320 of 1320 random places and 1313 of 1313 chapter beginnings in 22 real EPUBs
- both images built and started on the NAS, checked for health, access control and isolation, and real audio excerpts transcribed
- all sync functions run against my real Audiobookshelf and CrossPoint Sync with writing blocked, with the same result as the version I use

Not repeated for this version: a complete fresh installation including creating the accounts, the Cloudflare part, ARM64, and KOReader devices. Please open an issue if something does not work.

## Things that cost me time

- **The rewind must not add up.** Sync to the reader, sync back without having read, and you are a minute and a page earlier every time. The server therefore remembers where it has put you and refuses to sync back from a place you have not moved from.
- **Smart sync on the reader undoes the rewind.** If the target is before the reader's own place, Smart sync uploads the own place instead. Set Sync Behavior to "Ask every time" and choose Apply Remote.
- **`isFinished: false` is not harmless.** Sending it to Audiobookshelf for a finished book resets the position to zero. It is never sent here.
- **The reader identifies books by file name.** Rename a file on the reader and it is another book.
- **CrossPoint resolves character offsets, not just paragraphs.** Pointing at the beginning of a paragraph can be a whole page too early. The position written here points at the character.
- **An omnibus contains "Chapter 14" several times.** If the novel you listen to has only 13 chapters, a naive search happily finds chapter 14 of another one. Here only the novel named in the title of the audiobook counts.
- **Similar titles are usually other books.** Only equal titles, contained titles and titles with a series name in front or behind are accepted.
- **Networks.** If Docker runs out of address pools it may pick a network that collides with your LAN. Add a fixed `ipam` subnet to the networks in `docker-compose.yaml` in that case.

## How is this different from...

- **the Audiobookshelf connector built into CrossPoint Sync?** That one needs no setup and runs automatically, but it works with the reading percentage. Use that if roughly the right chapter is good enough.
- **Storyteller?** [Storyteller](https://storyteller-platform.dev) aligns audiobook and e-book into one synchronised book that you read in its own app. Here you keep your EPUB, your reader and your audiobook app, and only the position moves.

How the matching works in detail is in [docs/how-it-works.md](docs/how-it-works.md).

## Security

- The transcriber sits in an internal network without internet and without a published port. It can read the audiobooks and nothing else.
- All long-running containers run without root, with read-only file systems and without Linux capabilities where the images allow it. Audiobooks and EPUBs are mounted read-only.
- The MCP server refuses to start without a password or Cloudflare Access, and checks the Host header.
- Transcripts stay in `data/transcripts` on your machine. They contain the text of your books, so do not publish them.
- Back up `data/sync` (pairings) and `data/audiobookshelf/config`. Transcripts can be calculated again.

## Development

```bash
pip install -r sync/requirements.txt pytest numpy av
python -m pytest tests
```

The tests need neither Docker nor Whisper nor any real book. They take about four minutes, most of it for generating audio files.

## Credits and license

- [Audiobookshelf](https://github.com/advplyr/audiobookshelf), [CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader) and [CrossPoint Sync](https://github.com/crosspoint-reader/crosspoint-sync), [faster-whisper](https://github.com/SYSTRAN/faster-whisper), [PyAV](https://github.com/PyAV-Org/PyAV), [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk).
- Not affiliated with any of these projects, nor with Audible, Xteink, Cloudflare or Anthropic.
- Released under the [MIT License](LICENSE).
