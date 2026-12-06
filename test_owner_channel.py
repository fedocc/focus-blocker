"""An explicitly approved personal channel remains bounded to its own uploads."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import focus_youtube_guard as guard


class OwnerChannelTests(unittest.TestCase):
    def test_owner_exception_is_pinned_and_preserves_existing_daily_usage(self):
        policy = json.loads((Path(__file__).parent / 'youtube-policy.json').read_text())
        channel = next(c for c in policy['channels'] if c['id'] == 'UCWk487PHAlYJlA0qEYg2Tfg')
        self.assertEqual(channel['handle'], 'voronovich69')
        self.assertEqual(channel['approval'], 'explicit_owner_exception_2026-12-06')
        playlist = next(p for p in policy['playlists'] if p['id'] == channel['uploads_playlist_id'])
        self.assertEqual(playlist['owner_id'], channel['id'])
        self.assertTrue(playlist['auto_refresh'])
        usage = {'last_regular_opened_at': 1000, 'counts': {playlist['videos'][0]['id']: 99}}
        before = copy.deepcopy(usage)
        scope = guard.make_scope({'channel_id': channel['id']}, policy, usage, 1001)
        self.assertTrue(scope['persistent_study'])
        self.assertIsNone(scope['seconds'])
        self.assertEqual(usage, before)
        for video in (playlist['videos'][0], playlist['videos'][len(playlist['videos']) // 2], playlist['videos'][-1]):
            self.assertTrue(guard.url_allowed(scope, 'https://www.youtube.com/watch?v=' + video['id']))
        self.assertTrue(guard.url_allowed(scope, 'https://www.youtube.com/@voronovich69/videos'))
        for url in ('https://www.youtube.com/', 'https://www.youtube.com/results?search_query=voronovich',
                    'https://www.youtube.com/watch?v=aaaaaaaaaaa&list=' + playlist['id'],
                    'https://www.youtube.com/@voronovich69-other/videos'):
            self.assertFalse(guard.url_allowed(scope, url), url)
        with tempfile.TemporaryDirectory() as folder, patch.object(guard, 'POLICY', Path(folder) / 'policy.json'):
            guard.POLICY.write_text(json.dumps(policy))
            self.assertEqual(guard.read_policy()['channels'], policy['channels'])


if __name__ == '__main__':
    unittest.main()
