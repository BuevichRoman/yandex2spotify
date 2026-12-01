import os
import re
import sys
import json
import argparse
import logging
from base64 import b64encode
from io import BytesIO
from tempfile import TemporaryDirectory
from time import sleep
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
from math import ceil, isfinite
from pathlib import Path
from unicodedata import normalize
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import spotipy
from PIL import Image
from requests.exceptions import ConnectTimeout, ReadTimeout
from spotipy.exceptions import SpotifyException
from spotipy.oauth2 import SpotifyOAuth
from yandex_music import Client, Album, Artist
from yandex_music.exceptions import BadRequestError, NetworkError, NotFoundError
from yandex_music.utils.request import Request

REDIRECT_URI = 'https://open.spotify.com'
MAX_REQUEST_RETRIES = 5
MAX_RATE_LIMIT_WAIT = 300
RETRY_STATUS_FORCELIST = (500, 502, 503, 504)
# Разница длительности, при которой считаем, что это та же запись (не live/karaoke/cover)
MATCH_DURATION_TOLERANCE_MS = 3000
# Maximum items per Spotify request.
MAX_IDS_LIBRARY = 40
MAX_IDS_PLAYLIST_ADD = 100
MAX_COVER_BYTES = 256_000
MAX_SEARCH_LENGTH = 100
PLAYLIST_PAGE_SIZE = 50
MAX_PLAYLIST_OFFSET = 100_000
PLAYLIST_RECOVERY_RECHECK_DELAY = 1
REJECTED_PLAYLIST_REQUESTS = (400, 401, 403, 404)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


class SpotifyClient(spotipy.Spotify):
    default_retry_codes = RETRY_STATUS_FORCELIST

    def _build_session(self):
        super()._build_session()
        for adapter in self._session.adapters.values():
            adapter.max_retries = adapter.max_retries.new(
                # POST may already have created a playlist or appended tracks.
                allowed_methods=frozenset({'GET', 'PUT', 'DELETE'}),
                # urllib3 otherwise retries 429 even outside status_forcelist.
                respect_retry_after_header=False,
                status_forcelist=tuple(status for status in adapter.max_retries.status_forcelist if status != 429),
                # Let Spotipy see the final HTTP status instead of converting
                # urllib3's exhausted status retries into a synthetic 429.
                raise_on_status=False,
                other=0,
            )

    def playlist_add_items(self, playlist_id, items, position=None):
        # Spotipy 2.26 sends a bare array to /items; Spotify requires {"uris": [...]}.
        playlist_id = self._get_id('playlist', playlist_id)
        data = {'uris': [self._get_uri('track', item) for item in items]}
        if position is not None:
            data['position'] = position
        return self._post(f'playlists/{playlist_id}/items', payload=data)


class YandexRequest(Request):
    def _request_wrapper(self, *args, **kwargs):
        for attempt in range(MAX_REQUEST_RETRIES + 1):
            try:
                return super()._request_wrapper(*args, **kwargs)
            except (BadRequestError, NotFoundError):
                raise
            except NetworkError:
                # TimedOutError is also a NetworkError. Retry only the failed request,
                # so already confirmed Spotify writes and their journal remain intact.
                if attempt == MAX_REQUEST_RETRIES:
                    raise
                delay = min(2 ** attempt, 16)
                logger.warning(f'Yandex request failed. Retry {attempt + 1}/{MAX_REQUEST_RETRIES} in {delay} s...')
                sleep(delay)


def create_yandex_client(token):
    return Client(token, request=YandexRequest(timeout=15)).init()


class Progress:
    """Журнал уже обработанных объектов. Append-only JSONL, переживает падения."""

    def __init__(self, path):
        self.path = path
        self.done = set()
        self.playlists = {}
        self.ordered_playlists = set()
        self.pending_batches = {}
        self.pending_creates = {}
        self.playlist_counts = {}
        self.accounts = None
        self.spotify_account = None
        self.json_matches = {}
        # key -> label: чего в Spotify нет; хранится, чтобы итоговый отчёт был полным после resume
        self.not_found = {}

        if os.path.exists(path):
            with open(path, 'rb') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if not isinstance(rec, dict):
                        continue
                    if rec.get('t') == 'item' and isinstance(rec.get('k'), str):
                        self.done.add(rec['k'])
                        if isinstance(rec.get('nf'), str):
                            self.not_found[rec['k']] = rec['nf']
                    elif rec.get('t') == 'playlist' and isinstance(rec.get('kind'), (str, int)) and isinstance(rec.get('id'), str):
                        self._remember_playlist(rec)
                    elif rec.get('t') == 'accounts' and all(isinstance(rec.get(name), str) for name in ('spotify', 'yandex')):
                        self.accounts = (rec['spotify'], rec['yandex'])
                        self.spotify_account = rec['spotify']
                    elif rec.get('t') == 'spotify_account' and isinstance(rec.get('id'), str):
                        self.spotify_account = rec['id']
                    elif rec.get('t') in ('playlist_batch', 'playlist_batch_result'):
                        self._remember_playlist_batch(rec)
                    elif rec.get('t') in ('playlist_create', 'playlist_create_finished'):
                        self._remember_playlist_create(rec)
                    elif rec.get('t') == 'json_match' and isinstance(rec.get('k'), str) and (
                            rec.get('id') is None or isinstance(rec.get('id'), str)) and 'id' in rec:
                        self.json_matches[rec['k']] = rec['id']
            logger.info(f'Progress loaded: {len(self.done)} items, {len(self.playlists)} playlists')

    def _append(self, rec):
        with open(self.path, 'a+b') as f:
            delimiter = b''
            if f.tell():
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b'\n':
                    delimiter = b'\n'
            f.write(delimiter + (json.dumps(rec, ensure_ascii=False) + '\n').encode('utf-8'))
            f.flush()
            os.fsync(f.fileno())

    def bind(self, spotify_id, yandex_id):
        accounts = (str(spotify_id), str(yandex_id))
        self._check_spotify_account(accounts[0])
        if self.accounts is None:
            self._append({'t': 'accounts', 'spotify': accounts[0], 'yandex': accounts[1]})
            self.accounts = accounts
            self.spotify_account = accounts[0]
        elif self.accounts != accounts:
            raise ValueError(f'The progress journal {self.path} belongs to different accounts. Use -p with another journal.')

    def _check_spotify_account(self, spotify_id):
        if self.spotify_account is not None and self.spotify_account != spotify_id:
            raise ValueError(f'The progress journal {self.path} belongs to different accounts '
                             '(different Spotify account). Use -p with another journal.')

    def bind_spotify(self, spotify_id):
        spotify_id = str(spotify_id)
        self._check_spotify_account(spotify_id)
        if self.spotify_account is None:
            self._append({'t': 'spotify_account', 'id': spotify_id})
            self.spotify_account = spotify_id

    def is_done(self, key):
        return key is not None and key in self.done

    def mark(self, key, not_found=None):
        if key is None or key in self.done:
            return
        rec = {'t': 'item', 'k': key}
        if not_found is not None:
            rec['nf'] = not_found
        self._append(rec)
        self.done.add(key)
        if not_found is not None:
            self.not_found[key] = not_found

    def playlist_id(self, kind):
        return self.playlists.get(str(kind))

    def _remember_playlist(self, rec):
        kind = str(rec['kind'])
        self.playlists[kind] = rec['id']
        if rec.get('ordered'):
            self.ordered_playlists.add(kind)
        else:
            self.ordered_playlists.discard(kind)

    def set_playlist(self, kind, spotify_id):
        rec = {'t': 'playlist', 'kind': str(kind), 'id': spotify_id, 'ordered': True}
        self._append(rec)
        self._remember_playlist(rec)

    def _remember_playlist_create(self, rec):
        kind = rec.get('kind')
        if isinstance(kind, str):
            if rec['t'] == 'playlist_create_finished':
                self.pending_creates.pop(kind, None)
            elif isinstance(rec.get('name'), str) and rec['name']:
                self.pending_creates[kind] = rec['name']

    def begin_playlist_create(self, kind):
        name = f'yandex2spotify import {uuid4().hex}'
        rec = {'t': 'playlist_create', 'kind': kind, 'name': name}
        self._append(rec)
        self._remember_playlist_create(rec)
        return name

    def finish_playlist_create(self, kind):
        rec = {'t': 'playlist_create_finished', 'kind': kind}
        self._append(rec)
        self._remember_playlist_create(rec)

    def remember_json_match(self, key, spotify_id):
        self._append({'t': 'json_match', 'k': key, 'id': spotify_id})
        self.json_matches[key] = spotify_id

    def _remember_playlist_batch(self, rec):
        kind = rec.get('kind')
        if not isinstance(kind, str):
            return
        if rec['t'] == 'playlist_batch':
            keys, ids, offset = rec.get('keys'), rec.get('ids'), rec.get('offset')
            if (isinstance(offset, int) and offset >= 0 and isinstance(keys, list) and isinstance(ids, list) and ids
                    and len(keys) == len(ids) and all(key is None or isinstance(key, str) for key in keys)
                    and all(isinstance(item_id, str) for item_id in ids)):
                self.pending_batches[kind] = rec
        else:
            batch = self.pending_batches.pop(kind, None)
            if batch and rec.get('saved') is True:
                self.playlist_counts[kind] = batch['offset'] + len(batch['ids'])
                self.done.update(key for key in batch['keys'] if key is not None)

    def begin_playlist_batch(self, kind, ids, keys, offset):
        rec = {'t': 'playlist_batch', 'kind': kind, 'ids': ids, 'keys': keys, 'offset': offset}
        self._append(rec)
        self._remember_playlist_batch(rec)

    def finish_playlist_batch(self, kind, *, saved):
        rec = {'t': 'playlist_batch_result', 'kind': kind, 'saved': saved}
        self._append(rec)
        self._remember_playlist_batch(rec)


def label_key(text):
    """Ключ для сравнения строки вида "Артист - Название" из лога."""
    return re.sub(r'\s+', ' ', str(text or '')).strip().casefold()


def _names_overlap(yandex_artists, spotify_artists):
    """Совпадение имён точное, либо подстрокой для случаев вида "KINO (Кино)".
    Подстрока только от 3 символов — иначе "Ю" совпадёт с любой Юлией."""
    ya = [label_key(a.name) for a in yandex_artists if a is not None]
    sp = [label_key(a.get('name')) for a in spotify_artists if isinstance(a, dict)]
    for y in ya:
        for s in sp:
            if not y or not s:
                continue
            if y == s:
                return True
            if min(len(y), len(s)) >= 3 and (y in s or s in y):
                return True
    return False


def title_key(title):
    text = normalize('NFKC', label_key(title))
    return re.sub(r'[\W_]+', ' ', text).strip() or text


def title_with_version(item):
    version = getattr(item, 'version', None)
    if item.title and version and not title_key(item.title).endswith(' ' + title_key(version)):
        return f'{item.title} - {version}'
    return item.title


def pick_match(item, candidates):
    """Выбрать из результатов поиска Spotify тот, что реально соответствует объекту Яндекса.

    Треки: название и хотя бы один сигнал — длительность ±3с или совпадение артиста.
    Альбомы: то же, но вместо длительности — число треков (у Spotify нет duration у альбома).
    Одного названия недостаточно — так отсеиваются караоке/каверы/live-версии/трибьюты.
    Строки (JSON) и артисты — без проверки, берётся первый результат.
    """
    candidates = [candidate for candidate in candidates if isinstance(candidate, dict) and candidate.get('id')]
    if isinstance(item, (str, Artist)):
        return candidates[0]['id'] if candidates else None

    def size_matches(cand):
        if isinstance(item, Album):
            return item.track_count is not None and cand.get('total_tracks') == item.track_count
        duration = cand.get('duration_ms')
        return (item.duration_ms is not None and isinstance(duration, (int, float))
                and abs(duration - item.duration_ms) <= MATCH_DURATION_TOLERANCE_MS)

    title = title_key(item.title)
    versioned_title = title_with_version(item)
    versioned_key = title_key(versioned_title)
    best_id, best_score = None, (0, False, False)
    for cand in candidates:
        candidate_title = title_key(cand.get('name'))
        if not candidate_title or candidate_title not in (title, versioned_key):
            continue
        signals = int(size_matches(cand)) + int(_names_overlap(item.artists or [], cand.get('artists') or []))
        if not signals:
            continue
        has_version = candidate_title == versioned_key and versioned_key != title
        exact = versioned_title if has_version else item.title
        score = (signals, has_version, label_key(exact) == label_key(cand.get('name')))
        if score > best_score:
            best_id, best_score = cand['id'], score

    return best_id


def chunks(lst, n):
    """Yield successive n-sized chunks from lst."""
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def cache_writable(path):
    """spotipy при ошибке записи кэша токена пишет только warning, и авторизация идёт по кругу — проверяем заранее."""
    existed = os.path.exists(path)
    try:
        with open(path, 'a'):
            pass
        if not existed:
            os.remove(path)
    except OSError:
        return False
    return True


def encode_file_base64_jpeg(filename):
    raw = Path(filename).read_bytes()
    with Image.open(BytesIO(raw)) as image:
        image.load()
        if image.format == 'JPEG' and len(raw) * 4 <= MAX_COVER_BYTES * 3:
            return b64encode(raw)
        image.thumbnail((400, 400))
        with image.convert('RGB') as rgb:
            for quality in (85, 70, 55, 40):
                with BytesIO() as output:
                    rgb.save(output, 'JPEG', quality=quality, optimize=True)
                    encoded = b64encode(output.getvalue())
                if len(encoded) <= MAX_COVER_BYTES:
                    return encoded
    raise ValueError('Playlist cover exceeds the Spotify size limit.')


def retry_after_seconds(headers):
    raw = (headers or {}).get('retry-after')
    if raw is None:
        raw = (headers or {}).get('Retry-After')
    try:
        delay = int(raw)
        return delay if delay >= 0 else None
    except (TypeError, ValueError):
        if not isinstance(raw, str):
            return None
        try:
            date = parsedate_to_datetime(raw)
            return max(0, ceil(date.timestamp() - datetime.now().timestamp()))
        except (TypeError, ValueError, OverflowError, OSError):
            return None


def handle_spotify_exception(func, *, retry_timeouts=True):
    def wrapper(*args, **kwargs):
        for attempt in range(MAX_REQUEST_RETRIES + 1):
            try:
                return func(*args, **kwargs)
            except SpotifyException as exception:
                if exception.http_status != 429:
                    raise
                retry_after = retry_after_seconds(exception.headers)
                if retry_after is None or retry_after > MAX_RATE_LIMIT_WAIT or attempt == MAX_REQUEST_RETRIES:
                    raise RateLimitExceeded(retry_after) from exception

                logger.info(f'Rate limited, sleeping {retry_after} s...')
                sleep(retry_after + 1)
            except ReadTimeout:
                if not retry_timeouts or attempt == MAX_REQUEST_RETRIES:
                    raise
                logger.info(f'Read timed out. Retrying #{attempt + 1}...')

    return wrapper


class RateLimitExceeded(Exception):
    def __init__(self, retry_after):
        self.retry_after = retry_after
        try:
            self.resume_at = datetime.now() + timedelta(seconds=retry_after) if retry_after is not None else None
        except OverflowError:
            self.resume_at = None
        super().__init__(f'Rate limit: retry after {retry_after} s')


class NotFoundException(SpotifyException):
    def __init__(self, item_name):
        self.item_name = item_name


class Importer:
    def __init__(self, spotify_client, yandex_client: Client, ignore_list, strict_search, chunk_size, progress,
                 start_after=None, retry_playlist_create=None):
        self.spotify_client = spotify_client
        self.yandex_client = yandex_client
        self.chunk_size = chunk_size
        self.progress = progress
        self._start_after = start_after
        self.retry_playlist_create = retry_playlist_create

        self._importing_items = {
            'likes': self.import_likes,
            'playlists': self.import_playlists,
            'albums': self.import_albums,
            'artists': self.import_artists
        }

        for item in ignore_list:
            self._importing_items.pop(item, None)

        self._strict_search = strict_search

        self.user = handle_spotify_exception(spotify_client.me)()['id']
        logger.info(f'User ID: {self.user}')
        logger.info(f'Chunk size: {self.chunk_size}')

        self.not_imported = {}
        self.has_retryable_failures = False

    def _item_label(self, item):
        if item is None:
            return 'Unavailable source item (missing Yandex metadata)'
        if isinstance(item, str):
            return item
        if isinstance(item, Artist):
            return item.name
        names = ', '.join(artist.name for artist in (item.artists or []) if artist and artist.name)
        return f'{names} - {item.title}' if names else (item.title or f'Yandex item {item.id}')

    def _apply_start_after(self, items):
        """Отрезать всё до маркера включительно. Срабатывает один раз."""
        target = label_key(self._start_after)
        for idx, item in enumerate(items):
            if label_key(self._item_label(item)) == target:
                self._start_after = None
                logger.info(f'Start-after marker found at #{idx + 1}, resuming from #{idx + 2}')
                return items[idx + 1:]

        logger.warning(
            f'Start-after marker "{target}" not found in this section — processing it in full. '
            f'Use -i to skip sections that are already done.')
        return items

    def _import_item(self, item):
        # if the item is a string, it is a query from the JSON file
        if isinstance(item, str):
            query = item
            item_name = item
            type_ = 'track'  # Default type for string items
            artists = []  # Default artists for string items
        # else it is an object from Yandex
        else:
            type_ = item.__class__.__name__.casefold()
            item_name = self._item_label(item)
            artists = [] if isinstance(item, Artist) else [artist for artist in (item.artists or []) if artist and artist.name]
            query = item.name if isinstance(item, Artist) else f'{", ".join(a.name for a in artists)} {title_with_version(item) or ""}'

        def find(query):
            query = query.strip()[:MAX_SEARCH_LENGTH]
            if not query:
                return None
            logger.info(f'Searching "{query}"...')
            found = handle_spotify_exception(self.spotify_client.search)(query, type=type_)
            result = found.get(f'{type_}s') if isinstance(found, dict) else None
            candidates = result.get('items') if isinstance(result, dict) else None
            if not isinstance(candidates, list):
                raise SpotifyException(502, -1, f'Spotify returned an incomplete {type_} search response')
            return pick_match(item, candidates)

        logger.info(f'Importing {type_}: {item_name}...')
        spotify_id = find(query or '')

        # ничего подходящего среди результатов — пробуем без второстепенных артистов
        if spotify_id is None and not self._strict_search and not isinstance(item, Artist) and len(artists) > 1:
            spotify_id = find(f'{artists[0].name} {title_with_version(item) or ""}')

        if spotify_id is None:
            raise NotFoundException(item_name)

        return spotify_id

    def _add_items_to_spotify(self, items, not_imported_section, save_items_callback, key_prefix,
                              max_ids=MAX_IDS_LIBRARY, playlist_order=None):
        buffer = []
        skipped = 0
        saved = 0
        chunk_size = min(self.chunk_size, max_ids)

        if not playlist_order:
            items = items[::-1]
        skip_through = len(items) - len(self._apply_start_after(items)) if self._start_after else 0
        occurrences = {}

        def flush():
            nonlocal saved
            if not buffer:
                return True
            try:
                ids = [spotify_id for spotify_id, _, _ in buffer]
                keys = [key for _, key, _ in buffer]
                save_items_callback(self, ids, keys)
            except SpotifyException as exception:
                if exception.http_status in (401, 403) or (playlist_order is not None and exception.http_status not in (400, 404)):
                    raise
                # батч не записался — сбрасываем его целиком без отметки, иначе он будет
                # расти и падать на каждом следующем треке; повторим при следующем запуске
                logger.warning(f'Batch of {len(buffer)} not saved (Spotify {exception.http_status}: {exception.msg}) — will retry next run')
                self.has_retryable_failures = True
                not_imported_section.extend(label for _, _, label in buffer)
                buffer.clear()
                return False
            # отмечаем только после подтверждённой записи в Spotify
            if playlist_order is None:
                for key in keys:
                    self.progress.mark(key)
            saved += len(buffer)
            buffer.clear()
            return True

        for index, item in enumerate(items):
            key = None
            if getattr(item, 'id', None) is not None:
                key = f'{key_prefix}:{item.id}'
                if playlist_order:
                    occurrences[key] = occurrences.get(key, 0) + 1
                    if occurrences[key] > 1:
                        key = f'{key}:{occurrences[key]}'
            if index < skip_through:
                continue
            if item is None:
                not_imported_section.append(self._item_label(item))
                continue
            if self.progress.is_done(key):
                skipped += 1
                if key in self.progress.not_found:
                    not_imported_section.append(self.progress.not_found[key])
                continue

            try:
                spotify_id = self._import_item(item)
            except NotFoundException as exception:
                not_imported_section.append(exception.item_name)
                # не искать снова то, чего в Spotify нет; название — для итогового отчёта
                self.progress.mark(key, not_found=exception.item_name)
                logger.warning('NO')
            except SpotifyException as exception:
                # 401/403 — проблема авторизации, а не трека: дальше всё упадёт так же
                if exception.http_status in (401, 403):
                    raise
                # прочее (5xx после ретраев, 400) — НЕ помечаем, повторим при следующем запуске
                self.has_retryable_failures = True
                not_imported_section.append(self._item_label(item))
                logger.warning(f'NO (Spotify {exception.http_status}: {exception.msg}) — will retry next run')
                if playlist_order is not None:
                    break
            else:
                buffer.append((spotify_id, key, self._item_label(item)))
                logger.info('OK')
                if len(buffer) >= chunk_size and not flush() and playlist_order is not None:
                    break

        flush()

        if skipped:
            logger.info(f'Skipped {skipped} already imported items')
        if not saved:
            logger.info('No valid Spotify items to add.')



    def import_likes(self):
        self.not_imported['Likes'] = []

        likes_tracks = self.yandex_client.users_likes_tracks().tracks
        ids = [f'{track.id}:{track.album_id}' if track.album_id else str(track.id) for track in likes_tracks]
        tracks = self.yandex_client.tracks(ids) if ids else []
        logger.info('Importing liked tracks...')

        def save_tracks_callback(importer, spotify_tracks, _keys):
            logger.info(f'Saving {len(spotify_tracks)} tracks...')
            handle_spotify_exception(importer.spotify_client.current_user_saved_tracks_add)(spotify_tracks)
            logger.info('OK')

        self._add_items_to_spotify(tracks, self.not_imported['Likes'], save_tracks_callback, key_prefix='like')

    def _recover_playlist_batch(self, kind, playlist_id):
        batch = self.progress.pending_batches.get(kind)
        if batch is None:
            return

        get_page = handle_spotify_exception(self.spotify_client.playlist_items)
        offset, ids = batch['offset'], batch['ids']
        for expected in chunks(ids, 50):
            page = get_page(playlist_id, offset=offset, limit=len(expected))
            if offset == batch['offset'] and page['total'] == offset:
                sleep(PLAYLIST_RECOVERY_RECHECK_DELAY)
                page = get_page(playlist_id, offset=offset, limit=len(expected))
                if page['total'] == offset:
                    self.progress.finish_playlist_batch(kind, saved=False)
                    return
            if page['total'] != batch['offset'] + len(ids) or len(page['items']) != len(expected):
                break
            for entry, item_id in zip(page['items'], expected):
                item = (entry or {}).get('item') or (entry or {}).get('track') or {}
                if item_id not in (item.get('id'), (item.get('linked_from') or {}).get('id')):
                    break
            else:
                offset += len(expected)
                continue
            break
        else:
            self.progress.finish_playlist_batch(kind, saved=True)
            logger.info(f'Confirmed the previous batch in Spotify playlist {playlist_id}')
            return

        raise ValueError(f'Cannot verify the last batch in https://open.spotify.com/playlist/{playlist_id}. '
                         'Keep the journal and check the playlist for edits before resuming.')

    def _save_playlist_batch(self, kind, playlist_id, tracks, keys, offset):
        self.progress.begin_playlist_batch(kind, tracks, keys, offset)
        try:
            handle_spotify_exception(self.spotify_client.playlist_add_items,
                                     retry_timeouts=False)(playlist_id, tracks)
        except RateLimitExceeded:
            self.progress.finish_playlist_batch(kind, saved=False)
            raise
        except SpotifyException as error:
            if error.http_status in REJECTED_PLAYLIST_REQUESTS:
                self.progress.finish_playlist_batch(kind, saved=False)
            raise
        self.progress.finish_playlist_batch(kind, saved=True)

    def _find_created_playlist(self, temporary_name):
        list_playlists = handle_spotify_exception(self.spotify_client.current_user_playlists)
        matches = set()
        offset = 0
        while True:
            page = list_playlists(limit=PLAYLIST_PAGE_SIZE, offset=offset)
            items, next_page = page['items'], page['next']
            if not isinstance(items, list) or (next_page is not None and (not items or not isinstance(next_page, str))):
                raise ValueError('Spotify returned an incomplete playlist listing. Retry with the same journal.')
            for playlist in items:
                if not playlist or playlist.get('name') != temporary_name:
                    continue
                owner = (playlist.get('owner') or {}).get('id')
                playlist_id = playlist.get('id')
                if not owner or (owner == self.user and (not isinstance(playlist_id, str) or not playlist_id)):
                    raise ValueError('Spotify returned incomplete information about the pending playlist.')
                if owner == self.user:
                    matches.add(playlist_id)
            if next_page is None:
                if len(matches) > 1:
                    raise ValueError(f'Spotify returned more than one owned playlist named "{temporary_name}". '
                                     'Keep the journal and resolve the duplicate in Spotify before resuming.')
                return next(iter(matches), None)
            offsets = parse_qs(urlsplit(next_page).query).get('offset', [])
            if len(offsets) != 1 or not offsets[0].isascii() or not offsets[0].isdigit():
                raise ValueError('Spotify returned an invalid playlist continuation. Retry with the same journal.')
            next_offset = int(offsets[0])
            if not offset < next_offset <= MAX_PLAYLIST_OFFSET:
                raise ValueError('Spotify returned an invalid playlist continuation. Retry with the same journal.')
            offset = next_offset

    def _get_or_create_playlist(self, kind, title):
        playlist_id = self.progress.playlist_id(kind)
        temporary_name = self.progress.pending_creates.get(kind)
        if playlist_id and temporary_name is None:
            return playlist_id, None
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f'The source playlist {kind} has no name.')

        if playlist_id:
            current = handle_spotify_exception(self.spotify_client.playlist)(playlist_id, fields='name')
            current_name = current['name']
            if not isinstance(current_name, str):
                raise ValueError(f'Spotify did not return the name of playlist {playlist_id}.')
            offset = None
        else:
            offset = None
            new_intent = temporary_name is None
            if new_intent:
                temporary_name = self.progress.begin_playlist_create(kind)
            else:
                playlist_id = self._find_created_playlist(temporary_name)
                if not playlist_id and self.retry_playlist_create != temporary_name:
                    raise ValueError(f'Spotify has not confirmed creation of "{title}". Check for "{temporary_name}" '
                                     'in your account. If it is absent, pass that name to --retry-playlist-create.')
            if not playlist_id:
                try:
                    created = handle_spotify_exception(self.spotify_client.current_user_playlist_create,
                                                       retry_timeouts=False)(temporary_name)
                except (ConnectTimeout, RateLimitExceeded):
                    if new_intent:
                        self.progress.finish_playlist_create(kind)
                    raise
                except SpotifyException as error:
                    if new_intent and error.http_status in REJECTED_PLAYLIST_REQUESTS:
                        self.progress.finish_playlist_create(kind)
                    raise
                playlist_id = created.get('id')
                if not isinstance(playlist_id, str) or not playlist_id:
                    raise ValueError('Spotify did not return an ID for the new playlist.')
                offset = 0
            self.progress.set_playlist(kind, playlist_id)
            current_name = temporary_name

        # Record the ID before removing the only remote link to the creation intent.
        if current_name == temporary_name:
            handle_spotify_exception(self.spotify_client.playlist_change_details)(playlist_id, name=title)
        self.progress.finish_playlist_create(kind)
        return playlist_id, offset

    def _playlist_append_offset(self, kind, playlist_id):
        page = handle_spotify_exception(self.spotify_client.playlist_items)(playlist_id, limit=1)
        offset = page['total']
        if kind in self.progress.ordered_playlists and offset != self.progress.playlist_counts.get(kind, 0):
            raise ValueError(f'Spotify playlist {playlist_id} changed since the last run. '
                             'Restore its imported tracks before appending more.')
        return offset

    def import_playlists(self):
        playlists = self.yandex_client.users_playlists_list()
        for playlist in playlists:
            kind = str(playlist.kind)
            spotify_playlist_id, offset = self._get_or_create_playlist(kind, playlist.title)

            ordered = kind in self.progress.ordered_playlists
            self._recover_playlist_batch(kind, spotify_playlist_id)

            # обложка журналируется отдельно: если её загрузка упала, плейлист уже есть
            # и при повторном запуске не задублируется, а обложку догрузим
            cover_key = f'cover:{playlist.kind}'
            if playlist.cover and playlist.cover.type == 'pic' and not self.progress.is_done(cover_key):
                try:
                    with TemporaryDirectory() as workdir:
                        filename = str(Path(workdir) / 'cover')
                        playlist.cover.download(filename, size='400x400')
                        image = encode_file_base64_jpeg(filename)
                    handle_spotify_exception(self.spotify_client.playlist_upload_cover_image)(spotify_playlist_id, image)
                except SpotifyException as error:
                    if error.http_status not in (400, 404, 413):
                        raise
                    self.has_retryable_failures = True
                    logger.warning(f'Spotify rejected the cover for {playlist.title}: {error}')
                except (NotFoundError, OSError, ValueError) as error:
                    self.has_retryable_failures = True
                    logger.warning(f'Cannot use cover for {playlist.title}: {error}')
                else:
                    self.progress.mark(cover_key)

            logger.info(f'Importing playlist {playlist.title}...')

            unimported = self.not_imported.setdefault(f'Playlist: {playlist.title} [{playlist.kind}]', [])

            playlist_tracks = playlist.fetch_tracks()
            if not playlist.collective:
                tracks = [track.track for track in playlist_tracks]
            elif playlist.collective and playlist_tracks:
                fetched = self.yandex_client.tracks([track.track_id for track in playlist_tracks])
                tracks_by_id = {str(track.id): track for track in fetched}
                tracks = [tracks_by_id.get(str(track.id)) for track in playlist_tracks]
            else:
                tracks = []

            def save_tracks_callback(importer, spotify_tracks, keys):
                nonlocal offset
                if offset is None:
                    offset = self._playlist_append_offset(kind, spotify_playlist_id)
                logger.info(f'Saving {len(spotify_tracks)} tracks in playlist {playlist.title}...')
                importer._save_playlist_batch(kind, spotify_playlist_id, spotify_tracks, keys, offset)
                offset += len(spotify_tracks)
                logger.info('OK')

            self._add_items_to_spotify(tracks, unimported, save_tracks_callback, key_prefix=f'pl:{playlist.kind}',
                                      max_ids=MAX_IDS_PLAYLIST_ADD, playlist_order=ordered)

    def import_albums(self):
        self.not_imported['Albums'] = []

        likes_albums = self.yandex_client.users_likes_albums()
        albums = [album.album for album in likes_albums]
        logger.info('Importing albums...')

        def save_albums_callback(importer, spotify_albums, _keys):
            logger.info(f'Saving {len(spotify_albums)} albums...')
            handle_spotify_exception(importer.spotify_client.current_user_saved_albums_add)(spotify_albums)
            logger.info('OK')

        self._add_items_to_spotify(albums, self.not_imported['Albums'], save_albums_callback, key_prefix='album')

    def import_artists(self):
        self.not_imported['Artists'] = []

        likes_artists = self.yandex_client.users_likes_artists()
        artists = [artist.artist for artist in likes_artists]
        logger.info('Importing artists...')

        def save_artists_callback(importer, spotify_artists, _keys):
            logger.info(f'Saving {len(spotify_artists)} artists...')
            handle_spotify_exception(importer.spotify_client.user_follow_artists)(spotify_artists)
            logger.info('OK')

        self._add_items_to_spotify(artists, self.not_imported['Artists'], save_artists_callback, key_prefix='artist')

    def import_all(self):
        for item in self._importing_items.values():
            item()

        self.print_not_imported()

    def print_not_imported(self):
        logger.error('Not imported items:')
        for section, items in self.not_imported.items():
            logger.info(f'{section}:')
            for item in items:
                logger.info(item)

    def import_from_json(self, file_path):
        self.import_json_tracks(read_json_tracks(file_path, self.progress.path))

    def import_json_tracks(self, tracks):
        self.progress.bind_spotify(self.user)
        digest = sha256(json.dumps(tracks, ensure_ascii=False).encode('utf-8')).hexdigest()
        kind = f'json:{digest}'
        matches = []
        not_imported = []
        search_failed = False

        for index, (artist, title) in enumerate(tracks):
            query = f'{artist} {title}'
            key = f'{kind}:{index}'
            if key not in self.progress.json_matches:
                try:
                    track_id = self._import_item(query)
                except NotFoundException:
                    track_id = None
                except SpotifyException as error:
                    if error.http_status in (401, 403):
                        raise
                    search_failed = self.has_retryable_failures = True
                    not_imported.append(query)
                    logger.warning(f'NO (Spotify {error.http_status}: {error.msg})')
                    continue
                self.progress.remember_json_match(key, track_id)
            track_id = self.progress.json_matches[key]
            if track_id is None:
                not_imported.append(query)
            else:
                matches.append((key, track_id))

        if matches and not search_failed:
            playlist_id, offset = self._get_or_create_playlist(kind, 'Imported from JSON')
            logger.info(f'Spotify playlist: https://open.spotify.com/playlist/{playlist_id}')
            self._recover_playlist_batch(kind, playlist_id)
            remaining = [(key, track_id) for key, track_id in matches if not self.progress.is_done(key)]
            if remaining and offset is None:
                offset = self._playlist_append_offset(kind, playlist_id)
            for batch in chunks(remaining, min(self.chunk_size, MAX_IDS_PLAYLIST_ADD)):
                keys, ids = map(list, zip(*batch))
                logger.info(f'Saving {len(ids)} tracks...')
                self._save_playlist_batch(kind, playlist_id, ids, keys, offset)
                offset += len(ids)

        logger.error('Not imported tracks:')
        for track in not_imported:
            logger.info(track)


def read_json_tracks(file_path, progress_path=None):
    source = Path(file_path)
    if progress_path is not None:
        journal = Path(progress_path)
        if source.resolve() == journal.resolve() or (journal.exists() and source.exists() and source.samefile(journal)):
            raise ValueError('The JSON input and progress journal must be different files.')
    with source.open('r', encoding='utf-8-sig') as file:
        tracks = json.load(file)
    if not isinstance(tracks, list):
        raise ValueError('The JSON import expects an array of tracks.')
    entries = []
    for index, track in enumerate(tracks, start=1):
        if not isinstance(track, dict) or not all(isinstance(track.get(key), str) and track[key].strip()
                                                  for key in ('artist', 'track')):
            raise ValueError(f'JSON entry {index} must have non-empty "artist" and "track" strings.')
        entries.append((track['artist'].strip(), track['track'].strip()))
    return entries


def _read_dotenv():
    try:
        lines = Path('.env').read_text(encoding='utf-8-sig').splitlines()
    except FileNotFoundError:
        return {}

    values = {}
    for line in lines:
        key, separator, value = line.strip().partition('=')
        key, value = key.strip(), value.strip()
        if not separator or not key or key.startswith('#'):
            continue
        if len(value) >= 2 and value[0] in ('"', "'") and value[-1] == value[0]:
            value = value[1:-1]
        if value:
            values[key] = value
    return values


def build_parser():
    parser = argparse.ArgumentParser(description='Import a Yandex Music library or JSON track list to Spotify')
    parser.add_argument('-u', '-s', '--spotify', required=True, help='Local name for the Spotify authorization cache')

    try:
        defaults = {**_read_dotenv(), **os.environ}
    except UnicodeDecodeError:
        parser.error('Cannot read .env: save the file as UTF-8.')
    except OSError as error:
        parser.error(f'Cannot read .env: {error.strerror}')

    env_id = defaults.get('SPOTIFY_CLIENT_ID') or None
    env_secret = defaults.get('SPOTIFY_CLIENT_SECRET') or None
    env_token = defaults.get('YANDEX_TOKEN') or None

    spotify_oauth = parser.add_argument_group('spotify_oauth')
    spotify_oauth.add_argument('--id', required=env_id is None, default=env_id,
                               help='Client ID of your Spotify app (or SPOTIFY_CLIENT_ID from the environment or .env)')
    spotify_oauth.add_argument('--secret', required=env_secret is None, default=env_secret,
                               help='Client Secret of your Spotify app (or SPOTIFY_CLIENT_SECRET from the environment or .env)')
    spotify_oauth.add_argument('--redirect-uri', default=defaults.get('SPOTIFY_REDIRECT_URI') or REDIRECT_URI,
                               help='Redirect URI registered in your Spotify app (or SPOTIFY_REDIRECT_URI)')

    parser.add_argument('-t', '--token', default=env_token,
                        help='Token from music.yandex.com account (or YANDEX_TOKEN from the environment or .env)')

    parser.add_argument('-i', '--ignore', nargs='+', help='Don\'t import some items',
                        choices=['likes', 'playlists', 'albums', 'artists'], default=[])

    parser.add_argument('-T', '--timeout', help='Request timeout for spotify', type=float, default=10)

    parser.add_argument('-S', '--strict-artists-search', action='store_true',
                        help='Don\'t retry with only the first artist when a multi-artist track isn\'t found')

    parser.add_argument('-j', '--json-path', help='JSON file to import tracks from')

    parser.add_argument('--start-after', metavar='"Artist - Title"',
                        help='Skip everything up to and including this item, then resume. '
                             'Takes the exact string from the log line "Importing track: ..."')

    parser.add_argument('-p', '--progress', default='progress.jsonl',
                        help='Path to the progress journal for library or JSON (default: progress.jsonl)')

    parser.add_argument('--retry-playlist-create', metavar='TEMPORARY_NAME',
                        help='Retry creation for this exact temporary name after confirming it is absent in Spotify')

    parser.add_argument(
        '-c', '--chunk',
        help=f'Batch size for Spotify save/add requests (1..{MAX_IDS_PLAYLIST_ADD}); '
             f'capped per endpoint: library {MAX_IDS_LIBRARY}, playlists {MAX_IDS_PLAYLIST_ADD}',
        type=int,
        default=40
    )
    return parser


def main(argv=None):
    parser = build_parser()
    arguments = parser.parse_args(argv)

    if not 1 <= arguments.chunk <= MAX_IDS_PLAYLIST_ADD:
        parser.error(f'The -c/--chunk argument must be between 1 and {MAX_IDS_PLAYLIST_ADD}.')
    if not isfinite(arguments.timeout) or arguments.timeout <= 0:
        parser.error('The -T/--timeout argument must be a positive number.')
    if not arguments.spotify.strip() or '/' in arguments.spotify or '\\' in arguments.spotify:
        parser.error('The -u/--spotify argument must be a name without path separators.')

    json_mode = arguments.json_path is not None

    try:
        if not json_mode and not arguments.token:
            raise ValueError('Either the -t (token) or -j (json_path) argument must be specified.')
        json_tracks = read_json_tracks(arguments.json_path, arguments.progress) if json_mode else None
        cache_path = f'.cache-{arguments.spotify}'
        if not cache_writable(cache_path):
            logger.error(f'Не могу создать файл авторизации Spotify: {os.path.abspath(cache_path)}')
            logger.error('Запустите скрипт из папки, в которую можно записывать файлы.')
            return 1

        auth_manager = SpotifyOAuth(
            client_id=arguments.id,
            client_secret=arguments.secret,
            redirect_uri=arguments.redirect_uri,
            scope='playlist-modify-public, user-library-modify, user-follow-modify, ugc-image-upload',
            username=arguments.spotify,
        )

        spotify = SpotifyClient(auth_manager=auth_manager, requests_timeout=arguments.timeout)
        yandex = None if json_mode else create_yandex_client(arguments.token)
        progress = Progress(arguments.progress)
        run = Importer(spotify, yandex, arguments.ignore, arguments.strict_artists_search,
                       arguments.chunk, progress, arguments.start_after, arguments.retry_playlist_create)

        if json_mode:
            run.import_json_tracks(json_tracks)
        else:
            progress.bind(run.user, yandex.me.account.uid)
            run.import_all()
        return int(run.has_retryable_failures)
    except RateLimitExceeded as e:
        logger.error('=' * 60)
        if e.resume_at is not None:
            logger.error(f'Spotify выдал лимит: ждать {e.retry_after} с')
            logger.error(f'Возвращаться после {e.resume_at.strftime("%Y-%m-%d %H:%M:%S")}')
        else:
            logger.error('Spotify выдал 429. Длительность ожидания неизвестна.')
        logger.error(f'Продолжите с журналом {arguments.progress}, запустив ту же команду.')
        logger.error('=' * 60)
        return 2
    except KeyboardInterrupt:
        logger.warning('Импорт прерван.')
        logger.warning(f'Для продолжения используйте журнал {arguments.progress}.')
        return 130
    except Exception:
        logger.exception('An unexpected error occurred')
        return 1


if __name__ == '__main__':
    sys.exit(main())
