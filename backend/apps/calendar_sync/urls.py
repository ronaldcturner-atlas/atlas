from django.urls import path

from . import api

urlpatterns = [
    path('', api.calendar_sync_settings, name='calendar_sync_settings'),
    path('oauth/<str:provider>/start/', api.calendar_oauth_start, name='calendar_oauth_start'),
    path('oauth/<str:provider>/callback/', api.calendar_oauth_callback, name='calendar_oauth_callback'),
    path('icloud/connect/', api.icloud_connect, name='icloud_connect'),
    path('sync/', api.calendar_sync_now, name='calendar_sync_now'),
    path('connections/<int:connection_id>/', api.calendar_disconnect, name='calendar_disconnect'),
    path('feed/rotate/', api.rotate_calendar_feed, name='rotate_calendar_feed'),
    path('feed/<str:token>/atlas-shifts.ics', api.calendar_feed, name='calendar_feed'),
]
