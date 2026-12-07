from __future__ import annotations

import pytest

from app.security import (
    CredentialCipher,
    CredentialError,
    csrf_matches,
    new_csrf_token,
    verify_admin_password,
)


def test_credential_cipher_roundtrip():
    cipher = CredentialCipher("secret")
    token = cipher.encrypt("пароль")
    assert token.startswith("v1:")
    assert cipher.decrypt(token) == "пароль"
    assert CredentialCipher("secret").decrypt(token) == "пароль"
    with pytest.raises(CredentialError):
        CredentialCipher("other").decrypt(token)
    with pytest.raises(CredentialError):
        cipher.decrypt("")
    with pytest.raises(ValueError):
        CredentialCipher("")


def test_admin_password_and_csrf_comparison_supports_unicode():
    assert verify_admin_password("пароль", "пароль") is True
    assert verify_admin_password("пароль", "інший") is False
    assert verify_admin_password("", "") is False
    token = new_csrf_token()
    assert csrf_matches(token, token) is True
    assert csrf_matches(token, token + "x") is False
    assert csrf_matches(None, token) is False
