from __future__ import annotations

import ssl
from contextlib import contextmanager
from typing import Any, Iterator

from imapclient import IMAPClient

from .config import Settings


def build_ssl_context(account: dict[str, Any]) -> ssl.SSLContext:
    verify = bool(account.get("verify_tls", 1))
    if verify:
        context = ssl.create_default_context()
    else:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE

    if bool(account.get("allow_legacy_tls", 0)):
        try:
            context.minimum_version = ssl.TLSVersion.TLSv1
        except (AttributeError, ValueError):
            pass
        try:
            context.set_ciphers("DEFAULT@SECLEVEL=1")
        except ssl.SSLError:
            pass
    return context


@contextmanager
def imap_session(
    account: dict[str, Any],
    password: str,
    settings: Settings,
) -> Iterator[IMAPClient]:
    host = str(account["host"]).strip()
    port = int(account.get("port") or 993)
    mode = str(account.get("ssl_mode") or "ssl")
    timeout = settings.imap_timeout
    context = build_ssl_context(account)
    client: IMAPClient | None = None

    try:
        if mode == "ssl":
            client = IMAPClient(
                host,
                port,
                ssl=True,
                ssl_context=context,
                timeout=timeout,
            )
        elif mode == "starttls":
            client = IMAPClient(host, port, ssl=False, timeout=timeout)
            client.starttls(ssl_context=context)
        elif mode == "none":
            client = IMAPClient(host, port, ssl=False, timeout=timeout)
        else:
            raise ValueError(f"Невідомий режим TLS: {mode}")

        # Keep INTERNALDATE timezone-aware so APPEND reproduces the exact
        # instant on the target server.
        client.normalise_times = False
        client.login(str(account["username"]), password)
        yield client
    finally:
        if client is not None:
            try:
                client.logout()
            except Exception:
                pass
            try:
                client.shutdown()
            except Exception:
                pass


def test_connection(
    account: dict[str, Any],
    password: str,
    settings: Settings,
) -> dict[str, Any]:
    with imap_session(account, password, settings) as client:
        folders = client.list_folders()
        capabilities = client.capabilities()
    return {
        "folder_count": len(folders),
        "capabilities": sorted(
            item.decode("ascii", errors="replace") if isinstance(item, bytes) else str(item)
            for item in capabilities
        ),
    }
