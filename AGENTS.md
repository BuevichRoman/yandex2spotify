# yandex2spotify

- `importer.py` is the CLI and the Yandex Music and Spotify integration. `README.md` and `GUIDE.md` document setup and recovery.
- Install dependencies with `python -m pip install -r requirements.txt`. Run `python -m unittest discover -s tests -t .` before publishing. The suite uses test doubles for both services and needs no credentials.
- Preserve compatibility with existing progress journals. Test API payloads and retry behavior with controlled responses before changing them.
- Keep token caches, `.env` files, progress journals and per-client data out of commits. Use temporary paths for generated test files.
- Keep local changes intact and limit parallel edits to independently owned paths. The lead verifies the final diff and publishes to `origin` when requested.
