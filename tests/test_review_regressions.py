import io
import json
import os
import tempfile
import unittest
from base64 import b64decode
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from requests.exceptions import ReadTimeout
from spotipy.exceptions import SpotifyException

import importer
from tests.test_importer import (
    FakeSpotify, FakeYandex, make_importer, sp_album, sp_track, ya_album, ya_playlist, ya_track,
)


class SpotifyRetryTest(unittest.TestCase):
    def test_adapter_leaves_rate_limits_and_ambiguous_posts_to_the_importer(self):
        client = importer.SpotifyClient(auth='test')
        with client._session as session:
            policy = session.get_adapter('https://api.spotify.com').max_retries
            self.assertFalse(policy.is_retry('GET', 429, has_retry_after=True))
            self.assertFalse(policy.is_retry('POST', 503, has_retry_after=True))
            self.assertTrue(policy.is_retry('PUT', 503))
            self.assertFalse(policy.raise_on_status)
            self.assertEqual(policy.other, 0)

    def test_short_rate_limit_is_retried_but_repeated_limits_are_bounded(self):
        error = SpotifyException(429, -1, 'limited', headers={'Retry-After': '1'})
        limited_call = iter((error, error, error, AssertionError('retried past the limit')))
        with patch('importer.sleep') as sleep, patch('importer.MAX_REQUEST_RETRIES', 2):
            with self.assertRaises(importer.RateLimitExceeded) as result:
                importer.handle_spotify_exception(lambda: self.raise_error(next(limited_call)))()
        self.assertEqual(result.exception.retry_after, 1)
        self.assertEqual(sleep.call_count, 2)

    def test_invalid_rate_limit_header_uses_unknown_delay(self):
        error = SpotifyException(429, -1, 'limited', headers={'Retry-After': 'NaN'})
        with self.assertRaises(importer.RateLimitExceeded) as result:
            importer.handle_spotify_exception(lambda: self.raise_error(error))()
        self.assertIsNone(result.exception.retry_after)

    def test_retry_after_accepts_legacy_parser_error_for_invalid_date(self):
        with patch('importer.parsedate_to_datetime', side_effect=TypeError):
            self.assertIsNone(importer.retry_after_seconds({'Retry-After': 'not a date'}))

    @staticmethod
    def raise_error(error):
        raise error


class JournalReviewTest(unittest.TestCase):
    def test_resume_after_truncated_utf8_preserves_the_next_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'progress.jsonl'
            path.write_bytes(b'{"t":"item","k":"like:1"}\n{"t":"item","k":"like:2","nf":"\xd0')
            progress = importer.Progress(path)
            progress.mark('like:2', 'Трек')
            reloaded = importer.Progress(path)
            self.assertEqual(reloaded.done, {'like:1', 'like:2'})
            self.assertEqual(reloaded.not_found, {'like:2': 'Трек'})

    def test_accepts_valid_last_line_without_newline_and_ignores_invalid_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'progress.jsonl'
            path.write_text('[]\n{"t":[]}\n{"t":"item","k":[]}\n{"t":"item","k":"like:1"}', encoding='utf-8')
            progress = importer.Progress(path)
            progress.mark('like:2')
            self.assertEqual(importer.Progress(path).done, {'like:1', 'like:2'})

    def test_failed_journal_write_is_not_reported_as_done_in_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            progress = importer.Progress(Path(tmp) / 'progress.jsonl')
            with patch.object(progress, '_append', side_effect=OSError):
                with self.assertRaises(OSError):
                    progress.mark('like:1', 'missing')
                with self.assertRaises(OSError):
                    progress.set_playlist(7, 'pl-1')
            self.assertFalse(progress.is_done('like:1'))
            self.assertEqual(progress.not_found, {})
            self.assertIsNone(progress.playlist_id(7))

    def test_account_binding_persists_and_rejects_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'progress.jsonl'
            importer.Progress(path).bind('spotify-a', 'yandex-a')
            importer.Progress(path).bind('spotify-a', 'yandex-a')
            for accounts in [('spotify-b', 'yandex-a'), ('spotify-a', 'yandex-b')]:
                with self.subTest(accounts=accounts), self.assertRaisesRegex(ValueError, 'different accounts'):
                    importer.Progress(path).bind(*accounts)


class PlaylistReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.song = ya_track('Song', ['Band'])
        self.other = ya_track('Other', ['Band'], id=2)
        self.results = {
            'Band Song': [sp_track('Song', ['Band'], 200_000, 'song')],
            'Band Other': [sp_track('Other', ['Band'], 200_000, 'other')],
        }

    def test_new_playlist_keeps_source_order_and_repeated_occurrences_on_resume(self):
        spotify = FakeSpotify(self.results)
        source = FakeYandex(playlists=[ya_playlist(7, 'Mix', [self.song, self.song, self.other])])
        first = make_importer(spotify, self.tmp.name, yandex=source, chunk=1)
        first.import_playlists()
        make_importer(spotify, self.tmp.name, yandex=source, chunk=1).import_playlists()
        self.assertEqual(spotify.saved, [['song'], ['song'], ['other']])
        self.assertEqual(spotify.created_playlists, ['Mix'])

    def test_legacy_playlist_progress_is_reused_without_backfilling_ambiguous_duplicates(self):
        path = Path(self.tmp.name) / 'progress.jsonl'
        path.write_text('{"t":"playlist","kind":"7","id":"legacy"}\n'
                        '{"t":"item","k":"pl:7:1"}\n', encoding='utf-8')
        spotify = FakeSpotify(self.results)
        source = FakeYandex(playlists=[ya_playlist(7, 'Mix', [self.song, self.song, self.other])])
        make_importer(spotify, self.tmp.name, yandex=source, chunk=1).import_playlists()
        self.assertEqual(spotify.saved, [['other']])
        self.assertEqual(spotify.created_playlists, [])

    def test_ambiguous_append_timeout_is_not_resent_in_same_run(self):
        spotify = FakeSpotify(self.results)
        source = FakeYandex(playlists=[ya_playlist(7, 'Mix', [self.song])])
        with patch.object(spotify, 'playlist_add_items', side_effect=ReadTimeout) as append:
            with self.assertRaises(ReadTimeout):
                make_importer(spotify, self.tmp.name, yandex=source).import_playlists()
        append.assert_called_once()

    def test_resume_reconciles_ambiguous_append_before_writing(self):
        source = FakeYandex(playlists=[ya_playlist(7, 'Mix', [self.song, self.other])])
        for committed in (False, True):
            with self.subTest(committed=committed), tempfile.TemporaryDirectory() as workdir:
                spotify = FakeSpotify(self.results)
                original_append = spotify.playlist_add_items

                def lose_response(playlist_id, tracks):
                    if committed:
                        original_append(playlist_id, tracks)
                    raise ReadTimeout

                with patch.object(spotify, 'playlist_add_items', side_effect=lose_response):
                    with self.assertRaises(ReadTimeout):
                        make_importer(spotify, workdir, yandex=source, chunk=1).import_playlists()
                make_importer(spotify, workdir, yandex=source, chunk=1).import_playlists()
                self.assertEqual(spotify.saved, [['song'], ['other']])
                self.assertEqual(spotify.created_playlists, ['Mix'])

    def test_resume_refuses_to_guess_after_conflicting_remote_changes(self):
        spotify = FakeSpotify(self.results)
        source = FakeYandex(playlists=[ya_playlist(7, 'Mix', [self.song])])
        with patch.object(spotify, 'playlist_add_items', side_effect=ReadTimeout):
            with self.assertRaises(ReadTimeout):
                make_importer(spotify, self.tmp.name, yandex=source).import_playlists()
        spotify.playlist_add_items('pl-1', ['unrelated'])
        with self.assertRaisesRegex(ValueError, 'Cannot verify'):
            make_importer(spotify, self.tmp.name, yandex=source).import_playlists()
        self.assertEqual(spotify.saved, [['unrelated']])

    def test_existing_ordered_playlist_refuses_to_append_after_external_removal(self):
        spotify = FakeSpotify(self.results)
        first = FakeYandex(playlists=[ya_playlist(7, 'Mix', [self.song])])
        second = FakeYandex(playlists=[ya_playlist(7, 'Mix', [self.song, self.other])])
        make_importer(spotify, self.tmp.name, yandex=first).import_playlists()
        spotify.playlist_contents['pl-1'].clear()
        with self.assertRaisesRegex(ValueError, 'changed since'):
            make_importer(spotify, self.tmp.name, yandex=second).import_playlists()
        self.assertEqual(spotify.saved, [['song']])

    def test_legacy_playlist_reconciles_using_existing_remote_count(self):
        progress = Path(self.tmp.name) / 'progress.jsonl'
        progress.write_text('{"t":"playlist","kind":"7","id":"legacy"}\n'
                            '{"t":"item","k":"pl:7:2"}\n', encoding='utf-8')
        spotify = FakeSpotify(self.results)
        spotify.playlist_contents['legacy'] = ['other', 'another']
        source = FakeYandex(playlists=[ya_playlist(7, 'Mix', [self.song, self.other])])
        original_append = spotify.playlist_add_items

        def lose_response(playlist_id, tracks):
            original_append(playlist_id, tracks)
            raise ReadTimeout

        with patch.object(spotify, 'playlist_add_items', side_effect=lose_response):
            with self.assertRaises(ReadTimeout):
                make_importer(spotify, self.tmp.name, yandex=source).import_playlists()
        make_importer(spotify, self.tmp.name, yandex=source).import_playlists()
        self.assertEqual(spotify.playlist_contents['legacy'], ['other', 'another', 'song'])

    def test_unavailable_source_entries_do_not_abort_the_rest(self):
        spotify = FakeSpotify(self.results)
        source = FakeYandex(playlists=[ya_playlist(7, 'Mix', [None, self.song])],
                            albums=[None], artists=[None])
        run = make_importer(spotify, self.tmp.name, yandex=source)
        run.import_playlists()
        run.import_albums()
        run.import_artists()
        self.assertEqual(spotify.saved, [['song']])
        self.assertEqual(len(run.not_imported['Playlist: Mix [7]']), 1)
        self.assertEqual(len(run.not_imported['Albums']), 1)
        self.assertEqual(len(run.not_imported['Artists']), 1)

    def test_cover_is_valid_and_fits_spotify_without_changing_source(self):
        path = Path(self.tmp.name) / 'cover.png'
        original = Image.frombytes('RGB', (800, 800), os.urandom(800 * 800 * 3))
        original.save(path)
        before = path.read_bytes()
        cover = importer.encode_file_base64_jpeg(path)
        self.assertLessEqual(len(cover), 256_000)
        self.assertEqual(path.read_bytes(), before)
        with Image.open(io.BytesIO(b64decode(cover))) as image:
            self.assertEqual(image.format, 'JPEG')
            image.load()

    def test_bad_cover_does_not_block_track_import(self):
        from tests.test_importer import FakeCover

        spotify = FakeSpotify(self.results, cover_errors=[SpotifyException(413, -1, 'too large')])
        source = FakeYandex(playlists=[ya_playlist(7, 'Mix', [self.song], cover=FakeCover())])
        run = make_importer(spotify, self.tmp.name, yandex=source)
        run.import_playlists()
        self.assertEqual(spotify.saved, [['song']])
        self.assertTrue(run.has_retryable_failures)
        self.assertFalse(run.progress.is_done('cover:7'))


class MatchingReviewTest(unittest.TestCase):
    def test_rejects_wrong_title_even_with_same_artist_and_duration(self):
        track = ya_track('Song', ['Band'])
        found = [sp_track('Other song', ['Band'], 200_000, 'wrong')]
        self.assertIsNone(importer.pick_match(track, found))

    def test_rejects_wrong_album_even_with_same_artist_and_track_count(self):
        album = ya_album('Album', ['Band'], 10)
        self.assertIsNone(importer.pick_match(album, [sp_album('Other album', ['Band'], 10, 'wrong')]))

    def test_title_comparison_tolerates_punctuation_and_missing_candidate_duration(self):
        track = ya_track('Song – Part 1', ['Band'])
        candidates = [None, sp_track('Song - Part 1', ['Band'], None, 'right')]
        self.assertEqual(importer.pick_match(track, candidates), 'right')

    def test_prefers_exact_punctuation_when_other_signals_tie(self):
        track = ya_track('A/B', ['Band'])
        candidates = [sp_track('A B', ['Band'], 200_000, 'wrong'),
                      sp_track('A/B', ['Band'], 200_000, 'right')]
        self.assertEqual(importer.pick_match(track, candidates), 'right')

    def test_accepts_a_title_made_of_punctuation(self):
        track = ya_track('?', ['Band'])
        self.assertEqual(importer.pick_match(track, [sp_track('?', ['Band'], 200_000, 'right')]), 'right')

    def test_prefers_yandex_version_when_spotify_places_it_in_the_title(self):
        track = ya_track('Song', ['Band'])
        track.version = '2011 Remaster'
        candidates = [sp_track('Song', ['Band'], 200_000, 'base'),
                      sp_track('Song - 2011 Remaster', ['Band'], 200_000, 'right')]
        self.assertEqual(importer.pick_match(track, candidates), 'right')


class JsonReviewTest(unittest.TestCase):
    def test_json_mode_ignores_yandex_token_and_uses_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'tracks.json'
            path.write_text(json.dumps([{'artist': 'Band', 'track': 'Song'}]), encoding='utf-8')
            spotify = FakeSpotify({'Band Song': [{'id': 'song'}]})
            argv = ['-u', 'user', '--id', 'cid', '--secret', 'sec', '-t', 'expired',
                    '-p', str(Path(tmp) / 'json-progress.jsonl'), '-j', str(path)]
            with patch('importer.SpotifyOAuth'), patch('importer.SpotifyClient', return_value=spotify), \
                    patch('importer.cache_writable', return_value=True), patch('importer.create_yandex_client') as yandex:
                self.assertEqual(importer.main(argv), 0)
            yandex.assert_not_called()
            self.assertEqual(spotify.saved, [['song']])
            self.assertTrue((Path(tmp) / 'json-progress.jsonl').is_file())

    def test_json_validation_precedes_spotify_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'tracks.json'
            path.write_text('[{"artist":"Band","track":"Song"},{"track":"Oops"}]', encoding='utf-8')
            argv = ['-u', 'user', '--id', 'cid', '--secret', 'sec', '-j', str(path)]
            with patch('importer.SpotifyOAuth') as oauth, self.assertLogs('importer', level='ERROR') as logs:
                self.assertEqual(importer.main(argv), 1)
            oauth.assert_not_called()
            self.assertIn('JSON entry 2', '\n'.join(logs.output))

    def test_json_auth_error_does_not_create_empty_playlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'tracks.json'
            path.write_text('[{"artist":"Band","track":"Song"}]', encoding='utf-8')
            spotify = FakeSpotify(search_error=SpotifyException(403, -1, 'forbidden'))
            with self.assertRaises(SpotifyException):
                make_importer(spotify, tmp).import_from_json(path)
            self.assertEqual(spotify.created_playlists, [])
