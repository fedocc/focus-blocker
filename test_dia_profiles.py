"""Dia pinned/favorite tabs live in profile.tabs, not window.tabs."""
import unittest
from unittest.mock import patch

import focus_youtube_guard as guard


class DiaProfileTests(unittest.TestCase):
    def target(self, name='Dia'):
        return {'application': name, 'kind': 'id', 'window': 'window-1',
                'tab': 'pinned-1', 'url': 'https://www.youtube.com/watch?v=aaaaaaaaaaa'}

    def test_pinned_video_is_observed_in_all_profiles_with_bulk_reads(self):
        output = 'T\x1fDia\x1fwindow-1\x1fpinned-1\x1fhttps://www.youtube.com/watch?v=aaaaaaaaaaa\nB\x1fDia\x1f60\n'
        with patch.object(guard, 'browser_processes', return_value={'Dia'}), \
                patch.object(guard, 'guard_browser_surfaces'), \
                patch.object(guard, 'user_script', return_value=output) as script:
            report = guard.browser_report()
        self.assertEqual(guard.targets_for(report, guard.is_youtube_surface), [self.target()])
        source = script.call_args.args[0]
        # A window-only scan silently loses every pinned and favorite tab.
        collection = 'every tab of profile profileIndex of window id windowId'
        self.assertIn('get URL of ' + collection, source)
        self.assertGreaterEqual(source.count('get id of ' + collection), 3)
        self.assertNotIn('every tab of window id windowId', source)
        self.assertIn('Dia profiles changed during inspection', source)
        self.assertNotIn('repeat with t in tabs', source)

    def test_profile_switch_race_requires_a_complete_retry(self):
        with patch.object(guard, 'browser_processes', return_value={'Dia'}), \
                patch.object(guard, 'guard_browser_surfaces'), \
                patch.object(guard.time, 'sleep'), \
                patch.object(guard, 'user_script', side_effect=[
                    RuntimeError('Dia profiles changed during inspection (-1728)'),
                    'B\x1fDia\x1f60\n']) as script:
            report = guard.browser_report()
        self.assertEqual(report.errors, {})
        self.assertEqual(script.call_count, 2)

    def test_pinned_close_searches_profiles_by_the_observed_tab_id(self):
        with patch.object(guard, 'user_script', return_value='OK') as script:
            guard.close_tabs([self.target()])
        source = script.call_args.args[0]
        self.assertIn('repeat with p in profiles of w\nset tabIndex to 0\nrepeat with t in tabs of p', source)
        self.assertIn('if ((id of w) as text) is "window-1" then', source)
        self.assertIn('if tabId is "pinned-1" then\nclose t', source)

    def test_homepage_race_keeps_url_guard_for_pinned_tabs(self):
        target = dict(self.target(), url='https://www.youtube.com/')
        with patch.object(guard, 'user_script', return_value='OK') as script:
            guard.close_tabs([target], require_unchanged=True)
        source = script.call_args.args[0]
        self.assertIn('repeat with t in tabs of p', source)
        self.assertIn('if tabId is "pinned-1" and ((URL of t) as text) is "https://www.youtube.com/" then', source)
        self.assertIn('if not targetClosed then error', source)

    def test_pinned_lecture_reload_requires_the_same_id_and_url(self):
        with patch.object(guard, 'user_script', return_value='OK') as script:
            guard.refresh_tabs([self.target()])
        source = script.call_args.args[0]
        self.assertIn('repeat with t in tabs of p', source)
        self.assertIn('if tabId is "pinned-1" and ((URL of t) as text) is', source)

    def test_other_browsers_keep_their_existing_close_collection(self):
        for name in ('Arc', 'Google Chrome'):
            with self.subTest(name=name), patch.object(guard, 'user_script', return_value='OK') as script:
                guard.close_tabs([self.target(name)])
            self.assertIn('repeat with t in tabs of w', script.call_args.args[0])
            self.assertNotIn('profiles of w', script.call_args.args[0])

    def test_native_document_reply_must_be_complete_and_unambiguous(self):
        values = [None, {}, [{'window': 'w', 'url': 'https://youtube.com/'}] * 2,
                  [{'window': 'w', 'url': 'https://youtube.com/\nforged'}],
                  [{'window': 'w', 'url': 1}]]
        for value in values:
            with self.subTest(value=value), patch.object(guard, 'check_native_previews', return_value={'documents': value}):
                with self.assertRaises(RuntimeError):
                    guard._dia_document_report()

    def test_transient_native_window_failure_retries_a_fresh_snapshot(self):
        with patch.object(guard, 'browser_processes', return_value={'Dia'}), \
                patch.object(guard, 'guard_browser_surfaces'), \
                patch.object(guard, '_dia_document_guard_enabled', return_value=True), \
                patch.object(guard.time, 'sleep'), \
                patch.object(guard, 'check_native_previews', side_effect=[
                    RuntimeError('Focus Window Guard: Не удалось прочитать окна Dia'),
                    {'documents': []}]) as native, \
                patch.object(guard, 'user_script', return_value='B\x1fDia\x1f0\n') as script:
            report = guard.browser_report()
        self.assertEqual(report.errors, {})
        self.assertEqual(native.call_count, 2)
        script.assert_called_once()

    def test_native_permission_denial_is_not_downgraded_to_a_window_race(self):
        with patch.object(guard, 'check_native_previews', side_effect=RuntimeError('Включи Focus Dia Guard')):
            with self.assertRaises(RuntimeError) as error:
                guard._dia_document_report()
        self.assertNotIn('(-1728)', str(error.exception))

    def test_native_document_reply_is_from_the_dedicated_signed_helper(self):
        with patch.object(guard, 'check_native_previews', return_value={
                'documents': [{'window': 'w', 'url': 'https://www.youtube.com/shorts/aaaaaaaaaaa'}]}) as native:
            self.assertEqual(guard._dia_document_report(), {'w': 'https://www.youtube.com/shorts/aaaaaaaaaaa'})
        self.assertEqual(native.call_args.args[0].name, 'FocusDiaDocuments')
        self.assertEqual(native.call_args.args[1].name, 'dia-document-guard-identity.json')

    def test_native_home_close_preserves_the_url_race_check(self):
        target = dict(self.target(), url='https://www.youtube.com/', native_document=True)
        writes = []
        with patch.object(guard, '_dia_document_report', side_effect=[{target['window']: target['url']}, {}]), \
                patch.object(guard, 'atomic_json', side_effect=lambda path, value, mode: writes.append((path, value, mode))), \
                patch.object(guard, 'check_native_previews', side_effect=lambda *args, **kwargs: {'closed': True, 'nonce': writes[-1][1]['nonce']}) as native, \
                patch.object(guard, 'user_script', return_value='OK') as script:
            guard.close_tabs([target], require_unchanged=True)
        script.assert_not_called()
        self.assertEqual(native.call_args.kwargs, {'request': b'2'})
        self.assertEqual(writes[0][0].name, 'dia-document-close-request.json')
        self.assertEqual(writes[0][2], 0o444)
        self.assertEqual(writes[0][1]['url'], target['url'])
        with patch.object(guard, '_dia_document_report', return_value={target['window']: 'https://www.youtube.com/watch?v=bbbbbbbbbbb'}), \
                patch.object(guard, 'atomic_json') as write, \
                patch.object(guard, 'user_script') as script:
            guard.close_tabs([target], require_unchanged=True)
            script.assert_not_called()
            write.assert_not_called()

    def test_native_close_race_rechecks_the_current_document_without_closing_it(self):
        target = dict(self.target(), native_document=True)
        changed = 'https://www.youtube.com/watch?v=bbbbbbbbbbb'
        with patch.object(guard, '_dia_document_report', side_effect=[{target['window']: target['url']}, {target['window']: changed}]), \
                patch.object(guard, 'atomic_json'), \
                patch.object(guard, 'check_native_previews', side_effect=RuntimeError('Страница Dia изменилась перед закрытием')) as native:
            guard.close_tabs([target])
        native.assert_called_once()
        # An unchanged denied page remains a failure; an AX error is not an allowance.
        with patch.object(guard, '_dia_document_report', return_value={target['window']: target['url']}), \
                patch.object(guard, 'atomic_json'), \
                patch.object(guard, 'check_native_previews', side_effect=RuntimeError('cannot close')):
            with self.assertRaisesRegex(RuntimeError, 'cannot close'):
                guard.close_tabs([target])

    def test_native_close_must_acknowledge_the_exact_root_request(self):
        target = dict(self.target(), native_document=True)
        with patch.object(guard, '_dia_document_report', return_value={target['window']: target['url']}), \
                patch.object(guard, 'atomic_json'), \
                patch.object(guard, 'check_native_previews', return_value={'closed': True, 'nonce': 'wrong-request'}):
            with self.assertRaisesRegex(RuntimeError, 'did not confirm'):
                guard.close_tabs([target])


if __name__ == '__main__':
    unittest.main()
