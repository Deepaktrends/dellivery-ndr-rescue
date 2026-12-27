"""Encrypt evaluator TMS keys before storing them in Conversation.

Uses an authenticated-encryption library. The Fernet key must be stored outside
Neon and the repository. This module performs no logging. Evaluator routes still
must authenticate/scope access and call this helper explicitly.
"""
import json
import os

from cryptography.fernet import Fernet, InvalidToken


class KeyVaultError(Exception):
    """Credential configuration, decoding, or binding failed."""


class TMSKeyVault:
    def __init__(self, encryption_key: str | bytes | None = None):
        configured = encryption_key if encryption_key is not None else os.getenv('TMS_KEY_ENCRYPTION_KEY')
        if not configured or not isinstance(configured, (str, bytes)):
            raise KeyVaultError('TMS key encryption is not configured')
        try:
            key_bytes = configured.encode('ascii') if isinstance(configured, str) else configured
            self._cipher = Fernet(key_bytes)
        except (TypeError, ValueError, UnicodeEncodeError):
            raise KeyVaultError('TMS key encryption is not configured correctly') from None

    @staticmethod
    def _validate_scope(tenant_id: str, conversation_id: str) -> None:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise KeyVaultError('Credential scope is invalid')
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise KeyVaultError('Credential scope is invalid')

    def encrypt(self, api_key: str, *, tenant_id: str, conversation_id: str) -> str:
        self._validate_scope(tenant_id, conversation_id)
        if not isinstance(api_key, str) or not api_key.strip():
            raise KeyVaultError('TMS key is missing')
        payload = json.dumps({'version': 1, 'tenant_id': tenant_id,
                              'conversation_id': conversation_id, 'api_key': api_key},
                             separators=(',', ':'), ensure_ascii=True).encode('utf-8')
        return self._cipher.encrypt(payload).decode('ascii')

    def decrypt(self, ciphertext: str, *, tenant_id: str, conversation_id: str) -> str:
        self._validate_scope(tenant_id, conversation_id)
        if not isinstance(ciphertext, str) or not ciphertext:
            raise KeyVaultError('Stored TMS credential is unavailable')
        try:
            payload = json.loads(self._cipher.decrypt(ciphertext.encode('ascii')).decode('utf-8'))
        except (InvalidToken, ValueError, TypeError, UnicodeError):
            raise KeyVaultError('Stored TMS credential cannot be decrypted') from None
        if (not isinstance(payload, dict) or payload.get('version') != 1 or
                payload.get('tenant_id') != tenant_id or
                payload.get('conversation_id') != conversation_id or
                not isinstance(payload.get('api_key'), str) or not payload['api_key'].strip()):
            raise KeyVaultError('Stored TMS credential scope is invalid')
        return payload['api_key']
