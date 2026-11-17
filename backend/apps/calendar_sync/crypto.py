import base64
import hashlib
import json

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


def _fernet():
    configured = getattr(settings, 'ATLAS_CALENDAR_SYNC_ENCRYPTION_KEY', '').strip()
    if configured:
        key = configured.encode()
    else:
        key = base64.urlsafe_b64encode(hashlib.sha256(settings.SECRET_KEY.encode()).digest())
    try:
        return Fernet(key)
    except (TypeError, ValueError) as exc:
        raise ImproperlyConfigured('ATLAS_CALENDAR_SYNC_ENCRYPTION_KEY must be a Fernet key.') from exc


def encrypt_json(value):
    return _fernet().encrypt(json.dumps(value, separators=(',', ':')).encode()).decode()


def decrypt_json(value):
    try:
        return json.loads(_fernet().decrypt(value.encode()).decode())
    except (InvalidToken, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError('Stored calendar credentials could not be decrypted.') from exc


def encrypt_text(value):
    return _fernet().encrypt(value.encode()).decode()


def decrypt_text(value):
    try:
        return _fernet().decrypt(value.encode()).decode()
    except (InvalidToken, ValueError, TypeError) as exc:
        raise ValueError('Stored calendar feed token could not be decrypted.') from exc
