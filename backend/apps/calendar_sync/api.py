import hashlib
import json
import secrets
import urllib.parse
from datetime import datetime, timezone

from django.conf import settings
from django.core import signing
from django.http import HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone as django_timezone
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from .crypto import decrypt_text, encrypt_json, encrypt_text
from .models import CalendarConnection, CalendarFeedToken
from .providers import _request
from .service import enqueue_user_sync
from .state import assignment_payload, live_assignments_for_user


class CsrfProtectedSessionAuthentication(SessionAuthentication):
    pass


def _connection_payload(connection):
    return {
        'id': connection.id,
        'provider': connection.provider,
        'provider_label': connection.get_provider_display(),
        'status': connection.status,
        'account_label': connection.account_label,
        'calendar_name': 'Atlas Shifts',
        'last_synced_at': connection.last_synced_at,
        'last_error': connection.last_error,
    }


def _public_url(path):
    return f"{settings.ATLAS_PUBLIC_APPLICATION_URL}{path}"


def _feed_token(user):
    try:
        record = user.calendar_feed_token
        return record, decrypt_text(record.token_ciphertext)
    except CalendarFeedToken.DoesNotExist:
        raw = secrets.token_urlsafe(32)
        record = CalendarFeedToken.objects.create(
            user=user, token_hash=hashlib.sha256(raw.encode()).hexdigest(), token_ciphertext=encrypt_text(raw),
        )
        return record, raw


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def calendar_sync_settings(request):
    _, feed_token = _feed_token(request.user)
    feed_url = _public_url(reverse('calendar_feed', args=[feed_token]))
    return Response({
        'calendar_name': 'Atlas Shifts',
        'direction': 'ONE_WAY',
        'connections': [_connection_payload(row) for row in request.user.calendar_connections.order_by('provider')],
        'providers': {
            'GOOGLE': {'configured': bool(settings.ATLAS_GOOGLE_CALENDAR_CLIENT_ID and settings.ATLAS_GOOGLE_CALENDAR_CLIENT_SECRET)},
            'OUTLOOK': {'configured': bool(settings.ATLAS_MICROSOFT_CALENDAR_CLIENT_ID and settings.ATLAS_MICROSOFT_CALENDAR_CLIENT_SECRET)},
            'ICLOUD': {'configured': True},
        },
        'private_ics_url': feed_url,
    })


def _oauth_details(request, provider):
    callback = _public_url(reverse('calendar_oauth_callback', args=[provider.lower()]))
    state = signing.dumps({'user_id': request.user.id, 'provider': provider}, salt='atlas-calendar-oauth', compress=True)
    if provider == CalendarConnection.Provider.GOOGLE:
        values = {
            'client_id': settings.ATLAS_GOOGLE_CALENDAR_CLIENT_ID, 'redirect_uri': callback,
            'response_type': 'code', 'access_type': 'offline', 'prompt': 'consent',
            'scope': 'https://www.googleapis.com/auth/calendar.app.created', 'state': state,
        }
        return 'https://accounts.google.com/o/oauth2/v2/auth?' + urllib.parse.urlencode(values), callback
    values = {
        'client_id': settings.ATLAS_MICROSOFT_CALENDAR_CLIENT_ID, 'redirect_uri': callback,
        'response_type': 'code', 'response_mode': 'query', 'prompt': 'consent',
        'scope': 'offline_access Calendars.ReadWrite User.Read', 'state': state,
    }
    return 'https://login.microsoftonline.com/common/oauth2/v2.0/authorize?' + urllib.parse.urlencode(values), callback


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def calendar_oauth_start(request, provider):
    provider = provider.upper()
    if provider not in (CalendarConnection.Provider.GOOGLE, CalendarConnection.Provider.OUTLOOK):
        return Response({'detail': 'Unsupported OAuth calendar provider.'}, status=status.HTTP_400_BAD_REQUEST)
    client_id = settings.ATLAS_GOOGLE_CALENDAR_CLIENT_ID if provider == CalendarConnection.Provider.GOOGLE else settings.ATLAS_MICROSOFT_CALENDAR_CLIENT_ID
    if not client_id:
        return Response({'detail': f'{CalendarConnection.Provider(provider).label} connection is not configured on this Atlas installation.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    authorization_url, _ = _oauth_details(request, provider)
    return Response({'authorization_url': authorization_url})


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def calendar_oauth_callback(request, provider):
    provider = provider.upper()
    try:
        state = signing.loads(request.query_params.get('state', ''), salt='atlas-calendar-oauth', max_age=900)
    except signing.BadSignature:
        return Response({'detail': 'Calendar authorization state is invalid or expired.'}, status=status.HTTP_400_BAD_REQUEST)
    if state != {'user_id': request.user.id, 'provider': provider}:
        return Response({'detail': 'Calendar authorization does not match this account.'}, status=status.HTTP_403_FORBIDDEN)
    code = request.query_params.get('code')
    if not code:
        return redirect(_public_url('/calendar-sync?error=' + urllib.parse.quote(request.query_params.get('error_description', 'Calendar authorization was cancelled.'))))
    _, callback = _oauth_details(request, provider)
    if provider == CalendarConnection.Provider.GOOGLE:
        token_url = 'https://oauth2.googleapis.com/token'
        values = {'client_id': settings.ATLAS_GOOGLE_CALENDAR_CLIENT_ID, 'client_secret': settings.ATLAS_GOOGLE_CALENDAR_CLIENT_SECRET,
                  'code': code, 'redirect_uri': callback, 'grant_type': 'authorization_code'}
    else:
        token_url = 'https://login.microsoftonline.com/common/oauth2/v2.0/token'
        values = {'client_id': settings.ATLAS_MICROSOFT_CALENDAR_CLIENT_ID, 'client_secret': settings.ATLAS_MICROSOFT_CALENDAR_CLIENT_SECRET,
                  'code': code, 'redirect_uri': callback, 'grant_type': 'authorization_code', 'scope': 'offline_access Calendars.ReadWrite User.Read'}
    try:
        _, _, raw = _request('POST', token_url, headers={'Content-Type': 'application/x-www-form-urlencoded'}, data=urllib.parse.urlencode(values).encode())
        credentials = json.loads(raw)
        credentials['expires_at'] = datetime.now(timezone.utc).timestamp() + int(credentials.get('expires_in', 3600))
        connection, _ = CalendarConnection.objects.update_or_create(user=request.user, provider=provider, defaults={
            'credential_ciphertext': encrypt_json(credentials), 'status': CalendarConnection.Status.ACTIVE, 'last_error': '',
        })
        enqueue_user_sync(request.user.id, 'connection-created')
    except Exception as exc:
        return redirect(_public_url('/calendar-sync?error=' + urllib.parse.quote(str(exc))))
    return redirect(_public_url('/calendar-sync?connected=' + provider.lower()))


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def icloud_connect(request):
    apple_id = str(request.data.get('apple_id', '')).strip()
    app_password = str(request.data.get('app_password', '')).strip()
    if not apple_id or not app_password:
        return Response({'detail': 'Enter your Apple Account email and an app-specific password.'}, status=status.HTTP_400_BAD_REQUEST)
    connection, _ = CalendarConnection.objects.update_or_create(user=request.user, provider=CalendarConnection.Provider.ICLOUD, defaults={
        'credential_ciphertext': encrypt_json({'apple_id': apple_id, 'app_password': app_password}),
        'account_label': apple_id, 'status': CalendarConnection.Status.ACTIVE, 'last_error': '',
    })
    enqueue_user_sync(request.user.id, 'connection-created')
    return Response(_connection_payload(connection), status=status.HTTP_201_CREATED)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def calendar_sync_now(request):
    if not request.user.calendar_connections.exists():
        return Response({'detail': 'Connect a calendar before syncing.'}, status=status.HTTP_400_BAD_REQUEST)
    job = enqueue_user_sync(request.user.id, 'manual-sync')
    return Response({'detail': 'Calendar sync queued.', 'job_id': str(job.id) if job else None})


@api_view(['DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def calendar_disconnect(request, connection_id):
    connection = request.user.calendar_connections.filter(id=connection_id).first()
    if not connection:
        return Response({'detail': 'Calendar connection not found.'}, status=status.HTTP_404_NOT_FOUND)
    connection.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def rotate_calendar_feed(request):
    raw = secrets.token_urlsafe(32)
    CalendarFeedToken.objects.update_or_create(user=request.user, defaults={
        'token_hash': hashlib.sha256(raw.encode()).hexdigest(), 'token_ciphertext': encrypt_text(raw),
    })
    return Response({'private_ics_url': _public_url(reverse('calendar_feed', args=[raw]))})


@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def calendar_feed(request, token):
    record = CalendarFeedToken.objects.select_related('user').filter(token_hash=hashlib.sha256(token.encode()).hexdigest()).first()
    if not record or not secrets.compare_digest(record.token_hash, hashlib.sha256(token.encode()).hexdigest()):
        return Response({'detail': 'Calendar feed not found.'}, status=status.HTTP_404_NOT_FOUND)
    lines = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'CALSCALE:GREGORIAN', 'METHOD:PUBLISH', 'PRODID:-//Atlas Scheduling//Private Shifts//EN', 'X-WR-CALNAME:Atlas Shifts']
    for assignment in live_assignments_for_user(record.user):
        payload = assignment_payload(assignment)
        def stamp(value):
            return datetime.fromisoformat(value).astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        def escape(value):
            return str(value).replace('\\', '\\\\').replace('\n', '\\n').replace(',', '\\,').replace(';', '\\;')
        lines.extend(['BEGIN:VEVENT', f"UID:{payload['key']}@atlasscheduling.com", f"DTSTAMP:{django_timezone.now().strftime('%Y%m%dT%H%M%SZ')}",
                      f"DTSTART:{stamp(payload['start'])}", f"DTEND:{stamp(payload['end'])}", f"SUMMARY:{escape(payload['title'])}",
                      f"DESCRIPTION:{escape(payload['description'])}", f"LOCATION:{escape(payload['location'])}", 'END:VEVENT'])
    lines.extend(['END:VCALENDAR', ''])
    response = HttpResponse('\r\n'.join(lines), content_type='text/calendar; charset=utf-8')
    response['Content-Disposition'] = 'inline; filename="atlas-shifts.ics"'
    response['Cache-Control'] = 'private, no-store'
    return response
