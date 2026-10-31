import base64
import hashlib
import hmac
import json
import os
import time
from django.db import transaction
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from .models import AddressSuppression, NotificationMessage, ProviderEvent
from .policy import live_runtime


@csrf_exempt
def resend_webhook(request):
    # Provider-signed endpoint only; no session-authenticated mutations here.
    if request.method != 'POST' or not live_runtime():
        return HttpResponse(status=404)
    key = os.environ.get('RESEND_WEBHOOK_SECRET', '')
    event_id = request.headers.get('svix-id', '')
    stamp = request.headers.get('svix-timestamp', '')
    try:
        if len(request.body) > 262144 or not key or abs(time.time() - int(stamp)) > 300:
            return HttpResponse(status=400)
        secret = base64.b64decode(key.removeprefix('whsec_'), validate=True)
        signature = base64.b64encode(hmac.new(secret, event_id.encode() + b'.' + stamp.encode() + b'.' + request.body, hashlib.sha256).digest()).decode()
        if not any(hmac.compare_digest(candidate, 'v1,' + signature) for candidate in request.headers.get('svix-signature', '').split()):
            return HttpResponse(status=401)
        payload = json.loads(request.body)
        with transaction.atomic():
            _, created = ProviderEvent.objects.get_or_create(key=event_id)
            if not created:
                return HttpResponse(status=200)
            message = NotificationMessage.objects.select_for_update().filter(provider_id=payload.get('data', {}).get('email_id')).first()
            if message is None:
                # Retrying permits reconciliation when the webhook preceded acceptance storage.
                transaction.set_rollback(True)
                return HttpResponse(status=503)
            kind = payload.get('type')
            if kind == 'email.delivered' and message.status != 'FAILED':
                message.status = 'DELIVERED'
            elif kind == 'email.suppressed':
                message.status, message.reason = 'SUPPRESSED', 'provider_suppressed'
                AddressSuppression.objects.get_or_create(email=message.email.casefold(), defaults={'reason': kind})
            elif kind in ('email.bounced', 'email.complained', 'email.failed'):
                message.status, message.reason = 'FAILED', kind
                if kind != 'email.failed':
                    AddressSuppression.objects.get_or_create(email=message.email.casefold(), defaults={'reason': kind})
            message.save(update_fields=['status', 'reason', 'updated_at'])
    except (ValueError, TypeError, KeyError):
        return HttpResponse(status=400)
    return HttpResponse(status=200)
