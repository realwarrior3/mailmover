from __future__ import annotations

import socket
import ssl
import threading
import time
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


def _resolve_with_timeout(host: str, port: int, timeout: float) -> list[Any]:
    """Resolve DNS in a daemon thread so a broken resolver cannot hang forever."""
    result: dict[str, Any] = {}

    def worker() -> None:
        try:
            result["infos"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except BaseException as exc:  # re-raised in the caller thread
            result["error"] = exc

    thread = threading.Thread(
        target=worker,
        name="mailmover-dns",
        daemon=True,
    )
    thread.start()
    deadline = time.monotonic() + timeout
    while thread.is_alive() and time.monotonic() < deadline:
        thread.join(0.05)
    if thread.is_alive():
        raise TimeoutError(f"DNS-резолвінг {host} не завершився за {timeout:g} с")
    if "error" in result:
        raise result["error"]
    return list(result.get("infos") or [])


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
    connect_timeout = settings.connect_timeout
    context = build_ssl_context(account)
    client: IMAPClient | None = None

    try:
        # IMAPClient застосовує timeout до sock, але resolver DNS може висіти
        # довше. Резолвимо адресу окремо з власним коротким таймаутом.
        try:
            infos = _resolve_with_timeout(host, port, connect_timeout)
        except socket.gaierror as exc:
            raise OSError(f"Не вдалося резолвити {host}: {exc}") from exc
        if not infos:
            raise OSError(f"Не вдалося резолвити {host}:порт {port}")

        if mode == "ssl":
            client = IMAPClient(
                host,
                port,
                ssl=True,
                ssl_context=context,
                timeout=connect_timeout,
            )
        elif mode == "starttls":
            client = IMAPClient(host, port, ssl=False, timeout=connect_timeout)
            client.starttls(ssl_context=context)
        elif mode == "none":
            client = IMAPClient(host, port, ssl=False, timeout=connect_timeout)
        else:
            raise ValueError(f"Невідомий режим TLS: {mode}")

        # Keep INTERNALDATE timezone-aware so APPEND reproduces the exact
        # instant on the target server.
        client.normalise_times = False
        client.login(str(account["username"]), password)
        # Для подальших FETCH/SEARCH вже працює повний imap_timeout.
        if hasattr(client, "_sock") and client._sock is not None:
            client._sock.settimeout(timeout)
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
