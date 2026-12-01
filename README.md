# yandex2spotify

> Русский гайд со всеми шагами: [GUIDE.md](GUIDE.md)

Moves your Yandex Music library to Spotify: liked tracks, playlists with covers, liked albums and followed artists.

A reworked fork of [MarshalX/yandex2spotify](https://github.com/MarshalX/yandex2spotify). What's different:

- **Resumable imports.** Library writes and JSON search results are recorded in `progress.jsonl`. A long or unknown Spotify rate limit stops the run. The same command can resume with the same journal. If Spotify's response to playlist creation or an append is lost, the next run checks Spotify before writing.
- **Matching.** Yandex tracks and albums need a matching title plus an artist match or a matching duration (±3 s) or track count, respectively. Artist subscriptions and JSON entries use the first search result. Review the final report for unmatched items.
- **Playlist order.** New playlists follow the Yandex playlist order and retain repeated tracks. Playlists created by older releases keep their previous import order. Covers are converted to JPEG within Spotify's upload limit.
- **Errors and reporting.** Temporary Spotify failures leave items available for retry. Authorization errors (401/403) stop the run, and recoverable partial failures return exit code 1. Spotify rate limits that stop the run return exit code 2.
- **Spotify request limits per endpoint** (library saves and artist follows 40, playlist items 100) are respected regardless of `--chunk`.
- **Yandex network retries.** Requests use a 15-second timeout and retry network failures up to five times with pauses of 1, 2, 4, 8 and 16 seconds, including during initialization. Invalid requests, missing resources and authorization errors are not retried. If retries are exhausted, run the same command with the same progress journal after the connection recovers.
- **Credentials from `.env` or environment variables**, so you can keep tokens out of command arguments.
- **Tests** (`unittest`, no extra dependencies).

Requires Python 3.9+ and a Spotify account. Spotify requires the *owner* of a development-mode app to have Premium.

## Setup

**1. Spotify app.** Go to the [Developer Dashboard](https://developer.spotify.com/dashboard) → *Create app*. Add `https://open.spotify.com` under *Redirect URIs*, tick *Web API*, save. Copy *Client ID* and *Client Secret* from *Settings*.

**2. Yandex Music token.** Open

```
https://oauth.yandex.ru/authorize?response_type=token&client_id=23cabbbdc6cd418abb4b39c32c41195d
```

log in, and copy the `access_token=…` value from the address bar of the page you land on. This is the OAuth client of Yandex Music itself — there is no way to register a third-party app with a music scope, see [this discussion](https://github.com/MarshalX/yandex-music-api/discussions/513).

**3. Install.**

```bash
pip install -r requirements.txt
```

## Usage

```bash
export SPOTIFY_CLIENT_ID=...
export SPOTIFY_CLIENT_SECRET=...
export YANDEX_TOKEN=...
python3 importer.py -u <any-name>
```

To use a file, copy [`.env.example`](.env.example) to `.env` in the directory where you run the importer and fill in your values. Environment variables take precedence over the file, and `--id`, `--secret` and `-t` take precedence over both.

`-u` is the name of the Spotify token cache file.

On the first run a browser opens with Spotify's consent screen. After *Agree* you are redirected to `open.spotify.com/?code=…` — copy that URL right away (the web player may strip it after loading) and paste it into the terminal prompt.

You can also register a [loopback redirect URI](https://developer.spotify.com/documentation/web-api/concepts/redirect_uri) such as `http://127.0.0.1:8888/callback` and set `SPOTIFY_REDIRECT_URI` in `.env` or pass `--redirect-uri` with that exact value. Spotipy can then receive the authorization code locally.

When a rate limit stops the import and Spotify provides a valid delay, the log includes the earliest retry time:

```
Spotify выдал лимит: ждать 86400 с
Возвращаться после 2026-09-13 14:07:41
Продолжите с журналом progress.jsonl, запустив ту же команду.
```

Spotify's [rate limits](https://developer.spotify.com/documentation/web-api/concepts/rate-limits) vary by app and endpoint. Run the same command after the reported time. Use one journal per Yandex and Spotify account pair. On the first run with this version, an older journal is associated with the accounts currently in use, so resume with the original pair. Run one importer per journal and leave playlist edits until the import ends.

Spotify playlists created by the script are public. New playlists briefly use a unique name beginning with `yandex2spotify import`. The script saves the playlist ID before renaming it to the intended title. After a lost response, rerun with the same journal and leave the temporary name in place so the script can find it. If the script still cannot find the playlist, check Spotify for the temporary name printed in the error. Pass that exact name in quotes to `--retry-playlist-create` only after confirming it is absent.

### Import from JSON

```bash
python3 importer.py -u <any-name> -j tracks.json -p json-progress.jsonl
```

Use an array of objects such as `[{"artist": "Artist", "track": "Song"}]`. Spotify credentials are sufficient. Keep the same ordered list and journal to resume, even if the file is moved or reformatted. Each list has its own progress, including repeated rows. Rerunning a completed list with the same journal reuses its result. For a separate copy or to start over with a fresh search, use a new journal path. The script prints the Spotify playlist URL once the searches finish and at least one track matches.

### Options

| Flag | Meaning |
|---|---|
| `-i likes playlists albums artists` | Skip sections (any subset) |
| `-p FILE` | Progress journal path (default `progress.jsonl`) — use one per account pair or Spotify account in JSON mode |
| `--start-after "Artist - Title"` | Skip everything up to and including this item |
| `-c N` | Batch size for save requests, 1–100 (capped at 40 for library requests and 100 for playlist items) |
| `-S` | Don't retry a multi-artist track with only the first artist |
| `-T SEC` | Spotify request timeout |
| `--redirect-uri URI` | Exact redirect URI registered with the Spotify app |
| `-j FILE` | Import or resume a JSON track list |
| `--retry-playlist-create NAME` | Retry creation for the exact temporary name after confirming it is absent in Spotify |

### Tests

```bash
python -m unittest discover -s tests -t .
```

## License

MIT. Original work © 2020 Pavel Lamonov ([MarshalX](https://github.com/MarshalX)); modifications © 2026 Roman Buevich. See [LICENSE.md](LICENSE.md).
