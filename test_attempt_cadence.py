"""Calendar boundaries preserve existing reservations and independent quotas."""
import copy
import contextlib
import io
import datetime as dt
import unittest
from unittest.mock import patch

import focus_open as client
import focus_service_policy as social
import focus_youtube_guard as youtube


class AttemptCadenceTests(unittest.TestCase):
    def moment(self, day, hour=0, minute=0):
        return dt.datetime.fromisoformat(day).replace(hour=hour, minute=minute, tzinfo=social.TIMEZONE)

    def test_existing_late_youtube_use_blocks_tomorrow_until_day_after_midnight(self):
        opened = self.moment('2026-12-10', 23, 59).timestamp()
        usage = {'last_regular_opened_at': opened, 'counts': {'aaaaaaaaaaa': 1}}
        before = copy.deepcopy(usage)
        for now in (opened, self.moment('2026-12-11').timestamp(),
                    self.moment('2026-12-11', 23, 59).timestamp()):
            self.assertFalse(youtube.daily_slot_available(usage, 'last_regular_opened_at', now))
        # 21:00 UTC is midnight in Moscow; this is a calendar rule, not 48h.
        boundary = dt.datetime(2026, 12, 11, 21, tzinfo=dt.timezone.utc).timestamp()
        self.assertTrue(youtube.daily_slot_available(usage, 'last_regular_opened_at', boundary))
        self.assertEqual(usage, before)

    def test_feed_and_saved_still_have_independent_daily_slots(self):
        opened = self.moment('2026-12-10', 23, 59).timestamp()
        usage = {'last_regular_opened_at': opened, 'last_feed_opened_at': opened,
                 'last_saved_opened_at': opened}
        now = self.moment('2026-12-11').timestamp()
        self.assertFalse(youtube.daily_slot_available(usage, 'last_regular_opened_at', now))
        for key in youtube.BROWSING_USAGE_KEYS.values():
            self.assertTrue(youtube.daily_slot_available(usage, key, now))

    def test_legacy_instagram_day_only_record_survives_month_and_year_boundaries(self):
        usage = {'schema_version': 1, 'services': {'instagram': {'last_day': '2026-12-31'}}}
        before = copy.deepcopy(usage)
        with self.assertRaisesRegex(RuntimeError, '2027-01-02'):
            social.validate('instagram', 120, usage, self.moment('2027-01-01', 23, 59).timestamp())
        social.validate('instagram', 120, usage, self.moment('2027-01-02').timestamp())
        self.assertEqual(usage, before)

    def test_other_services_and_durations_are_unchanged(self):
        opened = self.moment('2026-12-10', 23, 59).timestamp()
        now = self.moment('2026-12-11').timestamp()
        for service, seconds in social.DURATIONS.items():
            usage = social.reserve(service, {'schema_version': 1, 'services': {}}, opened)
            if service == 'instagram':
                with self.assertRaises(RuntimeError):
                    social.validate(service, seconds, usage, now)
            else:
                social.validate(service, seconds, usage, now)
            with self.assertRaises(ValueError):
                social.validate(service, seconds + 1, usage, now + 86400)

    def test_terminal_uses_protected_youtube_date_before_any_stop_or_grant(self):
        last = self.moment('2026-12-10', 11, 19)
        status = {'usage': {'last_regular_opened_at': last.timestamp()},
                  'daily_available': {'youtube': False}}
        with patch.object(client, 'helper_json') as rpc:
            with self.assertRaisesRegex(client.FocusOpenError, '2026-12-12'):
                client.require_service_slot({'services': {}}, 'youtube', status)
        rpc.assert_not_called()

    def test_local_client_fallback_uses_two_days_only_for_requested_services(self):
        last = self.moment('2026-12-10', 23, 59)
        now = self.moment('2026-12-11')
        for service in ('youtube', 'instagram', 'x', 'telegram', 'tiktok'):
            state = {'services': {service: {'last_opened_at': last.isoformat()}}}
            if service in ('youtube', 'instagram'):
                with self.assertRaises(client.FocusOpenError):
                    client.ensure_cooldown_allows(state, service, now)
            else:
                client.ensure_cooldown_allows(state, service, now)

    def test_status_uses_protected_cadence_even_with_an_empty_client_state(self):
        output = io.StringIO()
        protected = {'daily_available': {'youtube': False, 'instagram': False},
                     'usage': {'last_regular_opened_at': self.moment('2026-12-10', 23, 59).timestamp()}}
        with patch.object(client, 'load_state', return_value={'services': {}}), \
                patch.object(client, 'helper_json', return_value=protected), \
                patch.object(client, 'service_block_status', return_value='blocked'), \
                contextlib.redirect_stdout(output):
            client.print_status()
        lines = output.getvalue().splitlines()
        for name in ('YouTube', 'Instagram'):
            line = next(line for line in lines if line.startswith(name + ':'))
            self.assertIn('раз в два', line)
            self.assertNotIn('доступен сегодня', line)
        self.assertIn('2026-12-12', output.getvalue())
