import json
import os
from urllib import error, request
from .policy import live_runtime


class DeliveryError(Exception):
    def __init__(self, code, retryable=False, retry_after=0):
        self.code, self.retryable, self.retry_after = code, retryable, retry_after
        super().__init__(code)


def send(payload, key):
    # The final boundary is independent of administrator mode and caller behavior.
    # A local process cannot reach urllib even if the database has live settings.
    if not live_runtime():
        raise DeliveryError('local_delivery_prohibited')
    from .models import NotificationMessage
    from .policy import blocked
    message = NotificationMessage.objects.select_related('event__domain__region__organization', 'recipient').filter(pk=key).first()
    if message is None or blocked(message):
        raise DeliveryError('delivery_safety_blocked')
    if message.delivery_payload != payload:
        raise DeliveryError('delivery_payload_mismatch')
    api_key = os.environ.get('RESEND_API_KEY', '')
    if not api_key:
        raise DeliveryError('provider_secret_missing')
    req = request.Request('https://api.resend.com/emails',
        data=json.dumps(payload).encode(), method='POST', headers={
            'Authorization': 'Bearer ' + api_key, 'Content-Type': 'application/json',
            'Idempotency-Key': str(key), 'User-Agent': 'AtlasNotifications/1'})
    try:
        with request.urlopen(req, timeout=15) as response:
            return json.load(response)['id']
    except error.HTTPError as exc:
        retry_after = exc.headers.get('Retry-After', '0')
        retry_after = int(retry_after) if retry_after.isdigit() else 0
        raise DeliveryError(f'provider_http_{exc.code}', exc.code in (408, 409, 429) or exc.code >= 500, retry_after) from None
    except (error.URLError, TimeoutError, OSError, ValueError, KeyError, TypeError):
        raise DeliveryError('provider_response_uncertain', True) from None
