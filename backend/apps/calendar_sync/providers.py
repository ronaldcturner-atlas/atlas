import base64
import json
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

from django.conf import settings


class ProviderError(RuntimeError):
    pass


def _request(method, url, *, headers=None, data=None, expected=(200, 201, 204, 207)):
    body = None if data is None else (data if isinstance(data, bytes) else json.dumps(data).encode())
    request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read()
            if response.status not in expected:
                raise ProviderError(f'Calendar provider returned HTTP {response.status}.')
            return response.status, dict(response.headers), raw
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors='replace')[:500]
        raise ProviderError(f'Calendar provider returned HTTP {exc.code}: {detail}') from exc
    except urllib.error.URLError as exc:
        raise ProviderError(f'Calendar provider could not be reached: {exc.reason}') from exc


class OAuthProvider:
    token_url = ''
    client_id_setting = ''
    client_secret_setting = ''

    def __init__(self, credentials):
        self.credentials = credentials
        self.credentials_changed = False

    def access_token(self):
        expires_at = self.credentials.get('expires_at', 0)
        if self.credentials.get('access_token') and expires_at > datetime.now(timezone.utc).timestamp() + 60:
            return self.credentials['access_token']
        values = {
            'client_id': getattr(settings, self.client_id_setting),
            'client_secret': getattr(settings, self.client_secret_setting),
            'refresh_token': self.credentials.get('refresh_token', ''),
            'grant_type': 'refresh_token',
        }
        if not values['refresh_token']:
            raise ProviderError('Calendar authorization expired. Reconnect this calendar.')
        _, _, raw = _request('POST', self.token_url, headers={'Content-Type': 'application/x-www-form-urlencoded'}, data=urllib.parse.urlencode(values).encode())
        result = json.loads(raw)
        self.credentials.update(result)
        self.credentials['expires_at'] = datetime.now(timezone.utc).timestamp() + int(result.get('expires_in', 3600))
        self.credentials_changed = True
        return self.credentials['access_token']

    def headers(self):
        return {'Authorization': f'Bearer {self.access_token()}', 'Content-Type': 'application/json'}


class GoogleProvider(OAuthProvider):
    token_url = 'https://oauth2.googleapis.com/token'
    client_id_setting = 'ATLAS_GOOGLE_CALENDAR_CLIENT_ID'
    client_secret_setting = 'ATLAS_GOOGLE_CALENDAR_CLIENT_SECRET'
    base = 'https://www.googleapis.com/calendar/v3'

    def ensure_calendar(self, connection):
        if connection.external_calendar_id:
            return connection.external_calendar_id
        _, _, raw = _request('POST', f'{self.base}/calendars', headers=self.headers(), data={'summary': 'Atlas Shifts', 'description': 'Published Atlas work assignments'})
        return json.loads(raw)['id']

    def create_event(self, calendar_id, payload):
        _, _, raw = _request('POST', f'{self.base}/calendars/{urllib.parse.quote(calendar_id, safe="")}/events', headers=self.headers(), data=self._event(payload))
        return json.loads(raw)['id']

    def update_event(self, calendar_id, event_id, payload):
        _request('PUT', f'{self.base}/calendars/{urllib.parse.quote(calendar_id, safe="")}/events/{urllib.parse.quote(event_id, safe="")}', headers=self.headers(), data=self._event(payload))

    def delete_event(self, calendar_id, event_id):
        try:
            _request('DELETE', f'{self.base}/calendars/{urllib.parse.quote(calendar_id, safe="")}/events/{urllib.parse.quote(event_id, safe="")}', headers=self.headers())
        except ProviderError as exc:
            if 'HTTP 404' not in str(exc) and 'HTTP 410' not in str(exc):
                raise

    @staticmethod
    def _event(payload):
        return {'summary': payload['title'], 'description': payload['description'], 'location': payload['location'],
                'start': {'dateTime': payload['start'], 'timeZone': payload['timezone']},
                'end': {'dateTime': payload['end'], 'timeZone': payload['timezone']},
                'extendedProperties': {'private': {'atlasAssignmentKey': payload['key']}}}


class OutlookProvider(OAuthProvider):
    token_url = 'https://login.microsoftonline.com/common/oauth2/v2.0/token'
    client_id_setting = 'ATLAS_MICROSOFT_CALENDAR_CLIENT_ID'
    client_secret_setting = 'ATLAS_MICROSOFT_CALENDAR_CLIENT_SECRET'
    base = 'https://graph.microsoft.com/v1.0/me'

    def ensure_calendar(self, connection):
        if connection.external_calendar_id:
            return connection.external_calendar_id
        _, _, raw = _request('POST', f'{self.base}/calendars', headers=self.headers(), data={'name': 'Atlas Shifts'})
        return json.loads(raw)['id']

    def create_event(self, calendar_id, payload):
        _, _, raw = _request('POST', f'{self.base}/calendars/{urllib.parse.quote(calendar_id, safe="")}/events', headers=self.headers(), data=self._event(payload))
        return json.loads(raw)['id']

    def update_event(self, calendar_id, event_id, payload):
        _request('PATCH', f'{self.base}/calendars/{urllib.parse.quote(calendar_id, safe="")}/events/{urllib.parse.quote(event_id, safe="")}', headers=self.headers(), data=self._event(payload))

    def delete_event(self, calendar_id, event_id):
        try:
            _request('DELETE', f'{self.base}/calendars/{urllib.parse.quote(calendar_id, safe="")}/events/{urllib.parse.quote(event_id, safe="")}', headers=self.headers())
        except ProviderError as exc:
            if 'HTTP 404' not in str(exc):
                raise

    @staticmethod
    def _event(payload):
        def graph_time(value):
            parsed = datetime.fromisoformat(value).astimezone(timezone.utc)
            return parsed.replace(tzinfo=None).isoformat(timespec='seconds')
        return {'subject': payload['title'], 'body': {'contentType': 'text', 'content': payload['description']},
                'location': {'displayName': payload['location']}, 'showAs': 'busy',
                'start': {'dateTime': graph_time(payload['start']), 'timeZone': 'UTC'},
                'end': {'dateTime': graph_time(payload['end']), 'timeZone': 'UTC'},
                'singleValueLegacyExtendedProperties': [{'id': 'String {66f5a359-4659-4830-9070-00040ec6ac6e} Name AtlasAssignmentKey', 'value': payload['key']}]}


class ICloudProvider:
    DAV = 'DAV:'
    CALDAV = 'urn:ietf:params:xml:ns:caldav'

    def __init__(self, credentials):
        self.credentials = credentials
        self.credentials_changed = False

    def headers(self, content_type='application/xml; charset=utf-8'):
        token = base64.b64encode(f"{self.credentials['apple_id']}:{self.credentials['app_password']}".encode()).decode()
        return {'Authorization': f'Basic {token}', 'Content-Type': content_type}

    def _propfind(self, url, properties, depth='0'):
        root = ET.Element(f'{{{self.DAV}}}propfind')
        prop = ET.SubElement(root, f'{{{self.DAV}}}prop')
        for namespace, name in properties:
            ET.SubElement(prop, f'{{{namespace}}}{name}')
        _, _, raw = _request('PROPFIND', url, headers={**self.headers(), 'Depth': depth}, data=ET.tostring(root), expected=(207,))
        return ET.fromstring(raw)

    def ensure_calendar(self, connection):
        if connection.external_calendar_url:
            return connection.external_calendar_url
        principal_doc = self._propfind('https://caldav.icloud.com/', [(self.DAV, 'current-user-principal')])
        href = principal_doc.find(f'.//{{{self.DAV}}}current-user-principal/{{{self.DAV}}}href')
        if href is None or not href.text:
            raise ProviderError('iCloud did not return a CalDAV principal.')
        principal_url = urllib.parse.urljoin('https://caldav.icloud.com/', href.text)
        home_doc = self._propfind(principal_url, [(self.CALDAV, 'calendar-home-set')])
        home = home_doc.find(f'.//{{{self.CALDAV}}}calendar-home-set/{{{self.DAV}}}href')
        if home is None or not home.text:
            raise ProviderError('iCloud did not return a CalDAV calendar home.')
        home_url = urllib.parse.urljoin(principal_url, home.text)
        listing = self._propfind(home_url, [(self.DAV, 'displayname'), (self.DAV, 'resourcetype')], depth='1')
        for response in listing.findall(f'.//{{{self.DAV}}}response'):
            name = response.find(f'.//{{{self.DAV}}}displayname')
            calendar = response.find(f'.//{{{self.CALDAV}}}calendar')
            item_href = response.find(f'{{{self.DAV}}}href')
            if name is not None and name.text == 'Atlas Shifts' and calendar is not None and item_href is not None:
                return urllib.parse.urljoin(home_url, item_href.text)
        calendar_url = urllib.parse.urljoin(home_url.rstrip('/') + '/', 'atlas-shifts/')
        body = b'<?xml version="1.0" encoding="utf-8"?><mkcalendar xmlns="urn:ietf:params:xml:ns:caldav" xmlns:d="DAV:"><d:set><d:prop><d:displayname>Atlas Shifts</d:displayname><calendar-description>Published Atlas work assignments</calendar-description></d:prop></d:set></mkcalendar>'
        _request('MKCALENDAR', calendar_url, headers=self.headers(), data=body, expected=(201, 204))
        return calendar_url

    def create_event(self, calendar_url, payload):
        event_url = urllib.parse.urljoin(calendar_url.rstrip('/') + '/', f"{payload['key']}.ics")
        _request('PUT', event_url, headers=self.headers('text/calendar; charset=utf-8'), data=event_ics(payload).encode(), expected=(201, 204))
        return event_url

    def update_event(self, calendar_url, event_id, payload):
        _request('PUT', event_id, headers=self.headers('text/calendar; charset=utf-8'), data=event_ics(payload).encode(), expected=(201, 204))

    def delete_event(self, calendar_url, event_id):
        try:
            _request('DELETE', event_id, headers=self.headers(), expected=(200, 204))
        except ProviderError as exc:
            if 'HTTP 404' not in str(exc):
                raise


def _ical_escape(value):
    return str(value).replace('\\', '\\\\').replace('\n', '\\n').replace(',', '\\,').replace(';', '\\;')


def event_ics(payload):
    def stamp(value):
        return datetime.fromisoformat(value).astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    return '\r\n'.join(['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//Atlas Scheduling//Atlas Shifts//EN', 'BEGIN:VEVENT',
        f"UID:{payload['key']}@atlasscheduling.com", f"DTSTAMP:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART:{stamp(payload['start'])}", f"DTEND:{stamp(payload['end'])}", f"SUMMARY:{_ical_escape(payload['title'])}",
        f"DESCRIPTION:{_ical_escape(payload['description'])}", f"LOCATION:{_ical_escape(payload['location'])}", 'END:VEVENT', 'END:VCALENDAR', ''])


def provider_for(connection, credentials):
    from .models import CalendarConnection
    return {
        CalendarConnection.Provider.GOOGLE: GoogleProvider,
        CalendarConnection.Provider.OUTLOOK: OutlookProvider,
        CalendarConnection.Provider.ICLOUD: ICloudProvider,
    }[connection.provider](credentials)
