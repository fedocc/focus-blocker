"""Bulk observation must remain complete and reject mismatched tab identities."""
import json
import sys
import unittest
from unittest.mock import patch

import focus_gui_script as gui
import focus_youtube_guard as guard


def as_list(items):
    return '{' + ', '.join(json.dumps(item) for item in items) + '}'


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
                 windows=('w',), checked_windows=None):
        # Exercise the actual formatting and consistency checks with local
        # arrays. No browser is opened, read, navigated or closed by this test.
        urls = urls if urls is not None else ('https://example.com/', 'https://www.youtube.com/watch?v=aaaaaaaaaaa')
        checked_ids = checked_ids if checked_ids is not None else ids
        checked_windows = checked_windows if checked_windows is not None else windows
        source = '\n'.join(guard._dia_snapshot_lines('if tabUrl contains "youtube.com" then'))
        substitutions = {
            'if application "Dia" is running then': 'if true then',
            'tell application "Dia"': 'tell current application',
            'get id of every window': as_list(windows),
            'get id of every tab of window id windowId': as_list(ids),
            'get URL of every tab of window id windowId': as_list(urls),
        }
        # The second reads model a changed collection between Apple Events.
        source = source.replace('set checkedTabIds to get id of every tab of window id windowId',
                                'set checkedTabIds to ' + as_list(checked_ids))
        source = source.replace('set checkedWindowIds to get id of every window',
                                'set checkedWindowIds to ' + as_list(checked_windows))
        for before, after in substitutions.items():
            source = source.replace(before, after)
        source = 'set reportText to ""\nset sep to ASCII character 31\n' + source + '\nreturn reportText'
        return self.session.run(source, timeout=5)

    def test_complete_local_snapshot_includes_background_url_and_total(self):
        output = self.snapshot()
        self.assertIn('T\x1fDia\x1fw\x1fb\x1fhttps://www.youtube.com/watch?v=aaaaaaaaaaa\n', output)
        self.assertIn('B\x1fDia\x1f2\n', output)
        self.assertNotIn('example.com', output)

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
