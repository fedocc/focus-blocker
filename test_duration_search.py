"""A bot-blocked watch page can use exact, bounded public search metadata."""
import json
import unittest
from unittest.mock import Mock, patch

import focus_youtube_guard as guard

VIDEO = 'Q4_9WNaPx58'
OTHER = 'aaaaaaaaaaa'


def video_renderer(video=VIDEO, endpoint=VIDEO, length='27:56'):
    return {'videoRenderer': {'videoId': video, 'title': {'simpleText': VIDEO},
            'lengthText': {'simpleText': length},
            'navigationEndpoint': {'watchEndpoint': {'videoId': endpoint}}}}


def search_html(*entries):
    data = {'contents': {'twoColumnSearchResultsRenderer': {'primaryContents': {
        'sectionListRenderer': {'contents': [{'itemSectionRenderer': {'contents': list(entries)}}]}}}}}
    return 'var ytInitialData = ' + json.dumps(data) + ';'


BOT = 'var ytInitialPlayerResponse = ' + json.dumps({
    'playabilityStatus': {'status': 'LOGIN_REQUIRED', 'reason': 'Sign in to confirm you’re not a bot'}})


class SearchDurationTests(unittest.TestCase):
    def test_real_failure_shape_recovers_without_trusting_the_caller_duration(self):
        seconds = guard.verified_video_seconds(VIDEO, lambda: BOT, lambda: search_html(video_renderer()))
        self.assertEqual(seconds, 1796)  # 27:56 plus the existing two-minute buffer.
        scope = guard.make_scope({'video_id': VIDEO, 'seconds': 21600}, {'playlists': []}, {}, 1000,
                                 verified_seconds=seconds)
        self.assertEqual(scope['seconds'], 1796)
        self.assertEqual(scope['allowed_ids'], [VIDEO])

    def test_other_ids_title_spoofs_and_invalid_durations_never_verify(self):
        entries = [video_renderer(video=OTHER), video_renderer(endpoint=OTHER)]
        entries.extend(video_renderer(length=value) for value in ('0:00', '27:99', 'LIVE', '24:00:01', True, None, 1676))
        for entry in entries:
            with self.subTest(entry=entry):
                self.assertIsNone(guard.verified_video_seconds(VIDEO, lambda: BOT, lambda: search_html(entry)))

    def test_ambiguous_duration_is_rejected_and_nonresult_renderers_are_ignored(self):
        self.assertIsNone(guard._search_video_seconds(VIDEO, search_html(video_renderer(), video_renderer(length='28:56'))))
        outside = 'var ytInitialData = ' + json.dumps({'sidebar': video_renderer()})
        self.assertIsNone(guard._search_video_seconds(VIDEO, outside))
        self.assertEqual(guard._search_video_seconds(VIDEO, search_html(video_renderer(), video_renderer())), 1676)

    def test_hour_duration_is_capped_and_missing_both_sources_preserves_refusal(self):
        self.assertEqual(guard.verified_video_seconds(VIDEO, lambda: BOT,
                         lambda: search_html(video_renderer(length='8:00:00'))), 21600)
        self.assertIsNone(guard.verified_video_seconds(VIDEO, Mock(side_effect=TimeoutError()),
                                                     Mock(side_effect=TimeoutError())))
        with self.assertRaisesRegex(RuntimeError, 'попытка не использована'):
            guard.make_scope({'video_id': VIDEO}, {'playlists': []}, {}, 1000)

    def test_verified_watch_metadata_stays_preferred(self):
        watch = 'var ytInitialPlayerResponse = ' + json.dumps({
            'playabilityStatus': {'status': 'OK'}, 'videoDetails': {'videoId': VIDEO, 'lengthSeconds': '600'}})
        search = Mock(side_effect=AssertionError('Unexpected fallback'))
        self.assertEqual(guard.verified_video_seconds(VIDEO, lambda: watch, search), 720)
        search.assert_not_called()

    def test_production_fallback_fetches_only_two_cookie_free_public_pages(self):
        responses = []
        for html in (BOT, search_html(video_renderer())):
            response = Mock(); response.read.return_value = html.encode()
            context = Mock(); context.__enter__ = Mock(return_value=response); context.__exit__ = Mock(return_value=False)
            responses.append(context)
        opener = Mock(); opener.open.side_effect = responses
        with patch.object(guard, 'build_opener', return_value=opener) as build:
            self.assertEqual(guard.verified_video_seconds(VIDEO), 1796)
        requests = [call.args[0] for call in opener.open.call_args_list]
        self.assertEqual([r.full_url for r in requests], [
            'https://www.youtube.com/watch?v=' + VIDEO + '&hl=en',
            'https://www.youtube.com/results?search_query=' + VIDEO + '&hl=en'])
        self.assertTrue(all(r.get_header('Cookie') is None for r in requests))
        self.assertTrue(all(call.kwargs == {'timeout': 5} for call in opener.open.call_args_list))
        self.assertTrue(all(call.args[0].proxies == {} for call in build.call_args_list))


if __name__ == '__main__':
    unittest.main()
