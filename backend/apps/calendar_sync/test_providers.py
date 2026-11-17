import json
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from .providers import GoogleProvider, ICloudProvider, OutlookProvider, event_ics


class ProviderAdapterTests(SimpleTestCase):
    def test_google_creates_atlas_shifts_secondary_calendar(self):
        provider = GoogleProvider({'access_token': 'token', 'expires_at': 99999999999})
        with patch('apps.calendar_sync.providers._request', return_value=(200, {}, json.dumps({'id': 'google-calendar'}).encode())) as request:
            calendar_id = provider.ensure_calendar(SimpleNamespace(external_calendar_id=''))
        self.assertEqual(calendar_id, 'google-calendar')
        self.assertEqual(request.call_args.kwargs['data']['summary'], 'Atlas Shifts')
        self.assertIn('/calendars', request.call_args.args[1])

    def test_outlook_creates_atlas_shifts_calendar(self):
        provider = OutlookProvider({'access_token': 'token', 'expires_at': 99999999999})
        with patch('apps.calendar_sync.providers._request', return_value=(201, {}, json.dumps({'id': 'outlook-calendar'}).encode())) as request:
            calendar_id = provider.ensure_calendar(SimpleNamespace(external_calendar_id=''))
        self.assertEqual(calendar_id, 'outlook-calendar')
        self.assertEqual(request.call_args.kwargs['data'], {'name': 'Atlas Shifts'})

    def test_caldav_event_is_one_way_assignment_event(self):
        value = event_ics({
            'key': 'assignment-7', 'title': 'AH — Day', 'description': 'Atlas published shift',
            'location': 'Atlas Hospital', 'start': '2037-01-01T12:00:00+00:00',
            'end': '2037-01-01T21:00:00+00:00', 'timezone': 'America/New_York',
        })
        self.assertIn('UID:assignment-7@atlasscheduling.com', value)
        self.assertIn('DTSTART:20370101T120000Z', value)
        self.assertIn('SUMMARY:AH — Day', value)

    def test_icloud_reuses_existing_atlas_shifts_calendar(self):
        principal = b'''<d:multistatus xmlns:d="DAV:"><d:response><d:propstat><d:prop><d:current-user-principal><d:href>/123/principal/</d:href></d:current-user-principal></d:prop></d:propstat></d:response></d:multistatus>'''
        home = b'''<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:response><d:propstat><d:prop><c:calendar-home-set><d:href>/123/calendars/</d:href></c:calendar-home-set></d:prop></d:propstat></d:response></d:multistatus>'''
        listing = b'''<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:response><d:href>/123/calendars/atlas/</d:href><d:propstat><d:prop><d:displayname>Atlas Shifts</d:displayname><d:resourcetype><d:collection/><c:calendar/></d:resourcetype></d:prop></d:propstat></d:response></d:multistatus>'''
        provider = ICloudProvider({'apple_id': 'user@icloud.com', 'app_password': 'app-password'})
        with patch('apps.calendar_sync.providers._request', side_effect=[(207, {}, principal), (207, {}, home), (207, {}, listing)]):
            calendar_url = provider.ensure_calendar(SimpleNamespace(external_calendar_url=''))
        self.assertEqual(calendar_url, 'https://caldav.icloud.com/123/calendars/atlas/')
