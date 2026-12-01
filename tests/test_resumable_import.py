import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from requests.exceptions import ReadTimeout
from spotipy.exceptions import SpotifyException

import importer
from tests.test_importer import FakeSpotify, FakeYandex, make_importer, ya_playlist


class ResumableImportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'tracks.json'
        self.path.write_text(json.dumps([
            {'artist': 'Band', 'track': track} for track in ('A', 'Missing', 'B', 'A')
        ]), encoding='utf-8')
        self.spotify = FakeSpotify({'Band A': [{'id': 'a'}], 'Band B': [{'id': 'b'}]})

    def run_json(self):
        return make_importer(self.spotify, self.tmp.name, chunk=1).import_from_json(self.path)

    def test_search_resumes_and_preserves_order_duplicates_and_report(self):
        search = self.spotify.search

        def interrupted(query, **kwargs):
            if query == 'Band B':
                raise importer.RateLimitExceeded(3600)
            return search(query, **kwargs)

        with patch.object(self.spotify, 'search', side_effect=interrupted):
            with self.assertRaises(importer.RateLimitExceeded):
                self.run_json()
        self.assertEqual(self.spotify.create_names, [])
        with self.assertLogs('importer', level='INFO') as logs:
            self.run_json()
        self.assertIn('INFO:importer:Band Missing', logs.output)
        self.run_json()
        self.assertEqual(self.spotify.queries, ['Band A', 'Band Missing', 'Band B', 'Band A'])
        self.assertEqual(self.spotify.created_playlists, ['Imported from JSON'])
        self.assertEqual(self.spotify.playlist_contents['pl-1'], ['a', 'b', 'a'])

    def test_missing_and_failed_searches_do_not_create_empty_or_partial_playlist(self):
        search = self.spotify.search

        def interrupted(query, **kwargs):
            if query == 'Band B':
                raise SpotifyException(503, -1, 'temporarily unavailable')
            return search(query, **kwargs)

        with patch.object(self.spotify, 'search', side_effect=interrupted):
            self.run_json()
        self.assertEqual(self.spotify.create_names, [])
        self.run_json()
        self.assertEqual(self.spotify.playlist_contents['pl-1'], ['a', 'b', 'a'])

    def test_incomplete_search_response_is_not_remembered_as_not_found(self):
        search = self.spotify.search

        def partial_response(query, **kwargs):
            if query == 'Band B':
                return {'tracks': {}}
            return search(query, **kwargs)

        with patch.object(self.spotify, 'search', side_effect=partial_response):
            self.run_json()
        self.assertEqual(self.spotify.create_names, [])
        self.run_json()
        self.assertEqual(self.spotify.playlist_contents['pl-1'], ['a', 'b', 'a'])

    def test_all_missing_is_a_finished_import_without_a_playlist(self):
        self.spotify.search_results = {}
        self.run_json()
        self.run_json()
        self.assertEqual(len(self.spotify.queries), 4)
        self.assertEqual(self.spotify.create_names, [])

    def test_ambiguous_append_is_reconciled_without_repeat(self):
        append = self.spotify.playlist_add_items

        def lose_response(playlist_id, tracks):
            append(playlist_id, tracks)
            raise ReadTimeout

        with patch.object(self.spotify, 'playlist_add_items', side_effect=lose_response):
            with self.assertRaises(ReadTimeout):
                self.run_json()
        self.run_json()
        self.assertEqual(self.spotify.playlist_contents['pl-1'], ['a', 'b', 'a'])
        self.assertEqual(len(self.spotify.create_names), 1)

    def test_append_that_did_not_commit_is_retried_on_next_run(self):
        with patch.object(self.spotify, 'playlist_add_items', side_effect=ReadTimeout):
            with self.assertRaises(ReadTimeout):
                self.run_json()
        self.run_json()
        self.assertEqual(self.spotify.playlist_contents['pl-1'], ['a', 'b', 'a'])
        self.assertEqual(len(self.spotify.create_names), 1)

    def test_append_rechecks_an_initially_stale_playlist_read(self):
        append = self.spotify.playlist_add_items
        read = self.spotify.playlist_items

        def lose_response(playlist_id, tracks):
            append(playlist_id, tracks)
            raise ReadTimeout

        with patch.object(self.spotify, 'playlist_add_items', side_effect=lose_response):
            with self.assertRaises(ReadTimeout):
                self.run_json()
        calls = 0

        def stale_first_read(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {'total': 0, 'items': []}
            return read(*args, **kwargs)

        with patch.object(self.spotify, 'playlist_items', side_effect=stale_first_read), patch('importer.sleep'):
            self.run_json()
        self.assertEqual(self.spotify.playlist_contents['pl-1'], ['a', 'b', 'a'])

    def test_json_recovers_owned_creation_on_later_page(self):
        create = self.spotify.current_user_playlist_create

        def lose_response(name):
            create(name)
            self.spotify.other_playlists = [
                {'id': f'foreign-{i}', 'name': name, 'owner': {'id': 'other'}} for i in range(50)
            ]
            self.spotify.other_playlists.append({'id': 'unrelated', 'name': 'Imported from JSON',
                                                  'owner': {'id': 'user'}})
            raise ReadTimeout

        with patch.object(self.spotify, 'current_user_playlist_create', side_effect=lose_response):
            with self.assertRaises(ReadTimeout):
                self.run_json()
        self.run_json()
        self.assertEqual(self.spotify.created_playlists, ['Imported from JSON'])
        self.assertEqual(len(self.spotify.create_names), 1)
        self.assertEqual(self.spotify.playlist_contents['pl-1'], ['a', 'b', 'a'])

    def test_creation_lookup_follows_short_page_continuation(self):
        create = self.spotify.current_user_playlist_create

        def lose_response(name):
            create(name)
            raise ReadTimeout

        with patch.object(self.spotify, 'current_user_playlist_create', side_effect=lose_response):
            with self.assertRaises(ReadTimeout):
                self.run_json()
        marker, = self.spotify.create_names
        first = {'items': [{'name': 'other'}], 'next': 'https://api.spotify.com/v1/me/playlists?offset=1&limit=1'}
        last = {'items': [{'id': 'pl-1', 'name': marker, 'owner': {'id': 'user'}}], 'next': None}
        with patch.object(self.spotify, 'current_user_playlists', side_effect=[first, last]) as listing:
            self.run_json()
        self.assertEqual([call.kwargs['offset'] for call in listing.call_args_list], [0, 1])
        self.assertEqual(self.spotify.created_playlists, ['Imported from JSON'])

    def test_json_identity_uses_ordered_fields_and_ignores_formatting(self):
        entries = [{'artist': 'Band A', 'track': 'B'}]
        self.spotify.search_results = {'Band A B': [{'id': 'ab'}]}
        self.path.write_text(json.dumps(entries), encoding='utf-8')
        self.run_json()
        self.path.write_text(json.dumps(entries, indent=4), encoding='utf-8')
        self.run_json()
        self.assertEqual(len(self.spotify.create_names), 1)
        self.path.write_text(json.dumps([{'artist': 'Band', 'track': 'A B'}]), encoding='utf-8')
        self.run_json()
        self.assertEqual(len(self.spotify.create_names), 2)

    def test_yandex_does_not_repeat_inconclusive_create_without_explicit_retry(self):
        yandex = FakeYandex(playlists=[ya_playlist(7, 'Mix', [])])

        def run(*, retry=None):
            instance = make_importer(self.spotify, self.tmp.name, yandex=yandex)
            instance.retry_playlist_create = retry
            instance.import_playlists()

        with patch.object(self.spotify, 'current_user_playlist_create', side_effect=ReadTimeout):
            with self.assertRaises(ReadTimeout):
                run()
        with self.assertRaisesRegex(ValueError, 'retry-playlist-create'):
            run()
        with self.assertRaisesRegex(ValueError, 'retry-playlist-create'):
            run(retry='a different temporary name')
        self.assertEqual(self.spotify.create_names, [])
        marker, = importer.Progress(Path(self.tmp.name) / 'progress.jsonl').pending_creates.values()
        run(retry=marker)
        self.assertEqual(self.spotify.created_playlists, ['Mix'])

    def test_multiple_owned_markers_block_even_an_explicit_retry(self):
        create = self.spotify.current_user_playlist_create

        def lose_response(name):
            create(name)
            create(name)
            raise ReadTimeout

        with patch.object(self.spotify, 'current_user_playlist_create', side_effect=lose_response):
            with self.assertRaises(ReadTimeout):
                self.run_json()
        instance = make_importer(self.spotify, self.tmp.name)
        instance.retry_playlist_create = self.spotify.create_names[0]
        with self.assertRaisesRegex(ValueError, 'more than one'):
            instance.import_from_json(self.path)
        self.assertEqual(len(self.spotify.create_names), 2)
        self.assertEqual(self.spotify.saved, [])

    def test_rejection_of_explicit_retry_keeps_original_uncertainty(self):
        with patch.object(self.spotify, 'current_user_playlist_create', side_effect=ReadTimeout):
            with self.assertRaises(ReadTimeout):
                self.run_json()
        instance = make_importer(self.spotify, self.tmp.name)
        instance.retry_playlist_create, = instance.progress.pending_creates.values()
        rejected = SpotifyException(403, -1, 'forbidden')
        with patch.object(self.spotify, 'current_user_playlist_create', side_effect=rejected):
            with self.assertRaises(SpotifyException):
                instance.import_from_json(self.path)
        with self.assertRaisesRegex(ValueError, 'retry-playlist-create'):
            self.run_json()
        self.assertEqual(self.spotify.create_names, [])

    def test_definitely_rejected_initial_create_can_be_retried_normally(self):
        rejected = SpotifyException(403, -1, 'forbidden')
        with patch.object(self.spotify, 'current_user_playlist_create', side_effect=rejected):
            with self.assertRaises(SpotifyException):
                self.run_json()
        self.run_json()
        self.assertEqual(self.spotify.created_playlists, ['Imported from JSON'])

    def test_rename_response_loss_does_not_send_another_write_if_name_is_already_final(self):
        change = self.spotify.playlist_change_details

        def lose_response(playlist_id, name):
            change(playlist_id, name)
            raise ReadTimeout

        with patch.object(self.spotify, 'playlist_change_details', side_effect=lose_response) as rename, \
                patch('importer.MAX_REQUEST_RETRIES', 0):
            with self.assertRaises(ReadTimeout):
                self.run_json()
            self.run_json()
        rename.assert_called_once()
        self.assertEqual(self.spotify.created_playlists, ['Imported from JSON'])
        self.assertEqual(self.spotify.playlist_contents['pl-1'], ['a', 'b', 'a'])

    def test_another_spotify_account_cannot_resume_same_json_journal(self):
        self.run_json()
        with patch.object(self.spotify, 'me', return_value={'id': 'different'}):
            with self.assertRaisesRegex(ValueError, 'different Spotify account'):
                self.run_json()

    def test_cli_rejects_input_as_journal_before_authorizing(self):
        argv = ['-u', 'user', '--id', 'cid', '--secret', 'sec',
                '-j', str(self.path), '-p', str(self.path)]
        before = self.path.read_bytes()
        with patch('importer.SpotifyOAuth') as oauth, patch('importer.SpotifyClient'), \
                self.assertLogs('importer', level='ERROR') as logs:
            self.assertEqual(importer.main(argv), 1)
        oauth.assert_not_called()
        self.assertIn('The JSON input and progress journal must be different files.', '\n'.join(logs.output))
        self.assertEqual(self.path.read_bytes(), before)

    def test_progress_also_rejects_an_alias_of_the_input(self):
        alias = Path(self.tmp.name) / 'alias.jsonl'
        os.link(self.path, alias)
        with self.assertRaisesRegex(ValueError, 'different files'):
            importer.read_json_tracks(self.path, alias)
