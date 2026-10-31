from django.urls import path
from . import api
from .webhooks import resend_webhook

urlpatterns = [
    path('settings/', api.settings_view),
    path('allowlist/', api.allowlist),
    path('domains/<int:domain_id>/', api.domain_settings),
    path('history/', api.history),
    path('audit/', api.audit_history),
    path('history/<uuid:message_id>/review/', api.review),
    path('test/', api.test_message),
    path('webhooks/resend/', resend_webhook),
]
