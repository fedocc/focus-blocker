"""Bulk observation must remain complete and reject mismatched tab identities."""
import json
import sys
import unittest
from unittest.mock import patch

import focus_gui_script as gui
import focus_youtube_guard as guard


def as_list(items):
    return '{' + ', '.join(as_list(item) if isinstance(item, (list, tuple)) else json.dumps(item)
                           for item in items) + '}'


class DiaSnapshotTests(unittest.TestCase):
    def test_large_inventory_keeps_background_forbidden_tab_and_stable_close_id(self):
        sep = chr(31)
        url = 'https://www.youtube.com/watch?v=aaaaaaaaaaa'
        output = sep.join(('T', 'Dia', 'window-2', 'background-id', url)) + '\n'
        output += sep.join(('B', 'Dia', '500')) + '\n'
        with patch.object(guard, 'browser_processes', return_value={'Dia'}), \
                patch.object(guard, 'user_script', return_value=output) as query:
            report = guard._browser_report(False, only_browser='Dia')
        self.assertEqual(report[0]['total_tabs'], 500)
        self.assertEqual(guard.targets_for(report, guard.is_youtube_surface), [
            {'application': 'Dia', 'kind': 'id', 'window': 'window-2',
             'tab': 'background-id', 'url': url}])
        source = query.call_args.args[0]
        # All remote property reads precede the per-tab local formatting loop.
        loop = source.split('repeat with tabIndex from 1 to count tabIds', 1)[1].split('end repeat', 1)[0]
        self.assertNotIn('URL of', loop)
        self.assertNotIn('id of', loop)
        self.assertNotIn('repeat with t in tabs', source)


@unittest.skipUnless(sys.platform == 'darwin', 'AppleScript interpreter required')
class DiaSnapshotRaceTests(unittest.TestCase):
    def setUp(self):
        self.session = gui.ScriptSession(gui.worker_command())
        self.addCleanup(self.session.close)

    def snapshot(self, ids=('a', 'b'), urls=None, checked_ids=None,
                 windows=('w',), checked_windows=None, additional_profiles=(),
                 checked_profile_names=None, final_profile_ids=None,
                 native_url=None, native_windows=None):
        # Exercise the actual formatting and consistency checks with local
        # arrays. No browser is opened, read, navigated or closed by this test.
        urls = urls if urls is not None else ('https://example.com/', 'https://www.youtube.com/watch?v=aaaaaaaaaaa')
        checked_ids = checked_ids if checked_ids is not None else ids
        checked_windows = checked_windows if checked_windows is not None else windows
        profile_ids = [ids] + [item[0] for item in additional_profiles]
        profile_urls = [urls] + [item[1] for item in additional_profiles]
        profile_names = ['profile-' + str(i) for i in range(len(profile_ids))]
        checked_profile_names = profile_names if checked_profile_names is None else checked_profile_names
        checked_profile_ids = [checked_ids] + profile_ids[1:]
        final_profile_ids = profile_ids if final_profile_ids is None else final_profile_ids
        source = '\n'.join(guard._dia_snapshot_lines('if tabUrl contains "youtube.com" then', native=True))
        substitutions = {
            'if application "Dia" is running then': 'if true then',
            'tell application "Dia"': 'tell current application',
            'get id of every window': as_list(windows),
            'get name of every profile of window id windowId': as_list(profile_names),
            'get id of every tab of profile profileIndex of window id windowId':
                '(item profileIndex of ' + as_list(profile_ids) + ')',
            'get URL of every tab of profile profileIndex of window id windowId':
                '(item profileIndex of ' + as_list(profile_urls) + ')',
        }
        # The second reads model a changed collection between Apple Events.
        source = source.replace('set checkedTabIds to get id of every tab of profile profileIndex of window id windowId',
                                'set checkedTabIds to item profileIndex of ' + as_list(checked_profile_ids))
        source = source.replace('if profileNames is not (get name of every profile of window id windowId)',
                                'if profileNames is not ' + as_list(checked_profile_names))
        source = source.replace('if (item profileIndex of profileTabIds) is not (get id of every tab of profile profileIndex of window id windowId)',
                                'if (item profileIndex of profileTabIds) is not (item profileIndex of ' + as_list(final_profile_ids) + ')')
        source = source.replace('set checkedWindowIds to get id of every window',
                                'set checkedWindowIds to ' + as_list(checked_windows))
        for before, after in substitutions.items():
            source = source.replace(before, after)
        metadata = '\n'.join(guard._dia_native_url_lines(
            {w: native_url or '' for w in (windows if native_windows is None else native_windows)}))
        source = metadata + '\nset reportText to ""\nset sep to ASCII character 31\n' + source + '\nreturn reportText'
        return self.session.run(source, timeout=5)

    def test_complete_local_snapshot_includes_background_url_and_total(self):
        output = self.snapshot()
        self.assertIn('T\x1fDia\x1fw\x1fb\x1fhttps://www.youtube.com/watch?v=aaaaaaaaaaa\n', output)
        self.assertIn('B\x1fDia\x1f2\n', output)
        self.assertNotIn('example.com', output)

    def test_pinned_tab_in_another_profile_is_not_lost(self):
        url = 'https://www.youtube.com/watch?v=bbbbbbbbbbb'
        output = self.snapshot(additional_profiles=((('pinned',), (url,)),))
        self.assertIn('T\x1fDia\x1fw\x1fpinned\x1f' + url + '\n', output)
        self.assertIn('B\x1fDia\x1f3\n', output)

    def test_profile_reordering_or_late_tab_change_rejects_partial_result(self):
        other = ((('pinned',), ('https://www.youtube.com/watch?v=bbbbbbbbbbb',)),)
        for change in ({'checked_profile_names': ('profile-1', 'profile-0')},
                       {'final_profile_ids': (('pinned',), ('a', 'b'))}):
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, r'\(-1728\)'):
                self.snapshot(additional_profiles=other, **change)

    def test_native_url_overrules_stale_allowed_pinned_address(self):
        actual = 'https://www.youtube.com/shorts/forbidden00'
        output = self.snapshot(native_url=actual)
        self.assertIn('D\x1fDia\x1fw\x1fnative-document\x1f' + actual + '\n', output)

    def test_background_window_keeps_full_script_inventory_without_native_metadata(self):
        output = self.snapshot(native_windows=())
        self.assertIn('T\x1fDia\x1fw\x1fb\x1fhttps://www.youtube.com/watch?v=aaaaaaaaaaa\n', output)
        self.assertNotIn('D\x1f', output)
        self.assertIn('B\x1fDia\x1f2\n', output)

    def test_empty_or_other_document_needs_no_scripted_active_tab(self):
        for url in ('', 'https://example.com/'):
            self.assertNotIn('D\x1f', self.snapshot(native_url=url))
        source = '\n'.join(guard._dia_snapshot_lines('if true then', native=True))
        self.assertNotIn('active tab', source)

    def test_empty_window_and_window_focus_reordering_are_valid(self):
        self.assertIn('B\x1fDia\x1f0\n', self.snapshot(ids=(), urls=()))
        self.assertIn('B\x1fDia\x1f4\n', self.snapshot(windows=('w', 'x'), checked_windows=('x', 'w')))

    def test_reorder_insertion_or_missing_url_cannot_return_partial_success(self):
        for change in ({'checked_ids': ('b', 'a')}, {'checked_ids': ('a', 'b', 'c')},
                       {'urls': ('https://example.com/',)}, {'checked_windows': ()},
                       {'checked_windows': ('replacement',)}):
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, r'\(-1728\)'):
                self.snapshot(**change)


if __name__ == '__main__':
    unittest.main()
