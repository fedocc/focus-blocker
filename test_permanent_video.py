"""Permanent video blocks cover network names and only the intended VK pages."""
import copy
import json
import unittest
from unittest.mock import patch

import focus_service_policy as policy
import focus_open as client
import install
from test_youtube_guard import guard, helper, VIDEO
import test_youtube_guard as fixtures


class PermanentVideoPolicyTests(unittest.TestCase):
    def test_platform_subdomains_and_vk_video_modal_are_controlled(self):
        cases = {
            'rutube': ('https://rutube.ru/', 'https://m.rutube.ru/video/example/',
                       'https://rutube.ru/play/embed/123', 'https://player.rutube.ru/',
                       'https://rutube.sport/'),
            'vkvideo': ('https://vkvideo.ru/', 'https://vkvideo.com/video-1_2',
                        'https://video.vk.com/', 'https://m.vk.com/videos-123',
                        'https://vk.com/video_ext.php?oid=-1&id=2',
                        'https://vk.com/clips', 'https://vk.com/clip-1_2',
                        'https://vk.com/feed?z=video-1_2%2Fmore',
                        'https://vk.com/im?z=clip-1_2', 'https://vk.com/%76ideo-1_2'),
        }
        for service, urls in cases.items():
            for url in urls:
                with self.subTest(url=url):
                    self.assertEqual(policy.service_for_url(url), service)
                    self.assertTrue(guard.is_controlled_url(url))

    def test_unrelated_vk_pages_and_lookalike_hosts_stay_untouched(self):
        for url in ('https://vk.com/', 'https://vk.com/im', 'https://vk.com/id1',
                    'https://vk.com/feed?z=photo-1_2', 'https://vk.com/videographer',
                    'https://rutube.ru.example.org/', 'https://notrutube.ru/',
                    'https://vkvideo.com.example.org/video-1',
                    'https://rutube.ru@example.org/'):
            with self.subTest(url=url):
                self.assertIsNone(policy.service_for_url(url))
                self.assertFalse(guard.is_controlled_url(url))

    def test_permanent_hosts_are_shared_by_installation_and_status(self):
        self.assertEqual(install.RUTUBE_DOMAINS, policy.PERMANENT_DOMAINS['rutube'])
        self.assertEqual(install.VKVIDEO_DOMAINS, policy.PERMANENT_DOMAINS['vkvideo'])
        for service, domains in policy.PERMANENT_DOMAINS.items():
            self.assertEqual(client.PERMANENT_BLOCKS[service].allowed_domains, domains)
            self.assertNotIn(service, policy.DURATIONS)
            self.assertNotIn(service, helper.TEMPORARY_SERVICES)

    def test_upgrade_fills_missing_hosts_preserves_custom_rules_and_is_idempotent(self):
        old = ('127.0.0.1 localhost\n# === FOCUS_BLOCK:VKVIDEO START ===\n'
               '# TEMP_FOCUS_UNLOCK 127.0.0.1 vkvideo.ru\n'
               '127.0.0.1 custom-block.example\n# === FOCUS_BLOCK:VKVIDEO END ===\n')
        new = helper.enforce_permanent_text(old)
        self.assertIn('127.0.0.1 custom-block.example\n', new)
        self.assertIn('127.0.0.1 localhost\n', new)
        self.assertNotIn(helper.PREFIX, new)
        for domains in policy.PERMANENT_DOMAINS.values():
            for ip in ('127.0.0.1', '::1'):
                for domain in domains:
                    self.assertIn(ip + ' ' + domain + '\n', new)
        self.assertEqual(helper.enforce_permanent_text(new), new)

    def test_incomplete_or_duplicate_hosts_markers_fail_closed(self):
        for text in ('# === FOCUS_BLOCK:RUTUBE START ===\n',
                     '# === FOCUS_BLOCK:RUTUBE END ===\n',
                     '# === FOCUS_BLOCK:RUTUBE START ===\n' * 2):
            with self.subTest(text=text), self.assertRaises(RuntimeError):
                helper.enforce_permanent_text(text)


class PermanentVideoRootTests(unittest.TestCase):
    setUp = fixtures.RootIntegrationTests.setUp
    tabs = fixtures.RootIntegrationTests.tabs

    def test_permanent_pages_close_without_touching_lecture_or_social_deadline(self):
        helper.lease('telegram', 420)
        before = copy.deepcopy(helper.read_lease())
        lecture = 'https://youtu.be/' + VIDEO
        social = 'https://web.telegram.org/k/'
        vk = 'https://vk.com/feed?z=video-1_2'
        rutube = 'https://rutube.ru/video/example/'
        self.report.side_effect = [self.tabs(vk, rutube, lecture, social),
                                   self.tabs(rutube, lecture, social), self.tabs(lecture, social)]
        self.assertTrue(helper.guard_cycle())
        self.assertEqual({call.args[0][0]['url'] for call in self.close.call_args_list}, {vk, rutube})
        after = helper.read_lease()
        for key in ('started_at', 'deadline', 'started_monotonic', 'deadline_monotonic'):
            self.assertEqual(after[key], before[key])
        self.force.assert_not_called()

    def test_still_present_video_cannot_be_reported_as_healthy(self):
        self.report.return_value = self.tabs('https://rutube.ru/video/example/')
        self.assertFalse(helper.guard_cycle())
        self.assertFalse(json.loads(guard.HEALTH.read_text())['ok'])
        self.force.assert_called_with({'Arc'})

    def test_ordinary_or_administrative_lease_cannot_authorize_permanent_services(self):
        for service in policy.PERMANENT_DOMAINS:
            with self.subTest(service=service), self.assertRaises(ValueError):
                helper.lease(service, 900)


if __name__ == '__main__':
    unittest.main()
