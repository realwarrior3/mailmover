from __future__ import annotations

import json

import pytest

from app.folders import (
    folder_parts,
    is_selectable,
    join_folder,
    normalize_delimiter,
    special_use,
    target_folder_parts,
)
from app.mime import (
    extract_text_preview,
    flags_for_append,
    normalize_flags,
    parse_message,
)
from app.storage import Storage, StorageError, filename_for_subject, safe_component
from app.utils import (
    format_dt,
    human_size,
    is_valid_timezone,
    parse_iso,
    set_display_timezone,
    truncate,
)

from .conftest import INTERNAL_DATE, raw_message


def test_safe_component_is_filesystem_safe_and_injective():
    values = [
        "INBOX",
        "A/B",
        "A\\B",
        "..",
        ".",
        "",
        "100%",
        "trailing.",
        "trailing ",
        'bad<>:"|?*',
        "control\x01",
        "café",
        "CON",
        "nul.txt",
        "COM1",
    ]
    mapped = [safe_component(value) for value in values]
    assert len(mapped) == len(set(mapped))
    for value in mapped:
        assert "/" not in value
        assert "\\" not in value
        assert not value.endswith(".")
        assert not value.endswith(" ")
        assert value not in {".", ".."}


def test_safe_component_unicode_normalisation_does_not_collide():
    composed = "caf\u00e9"
    decomposed = "cafe\u0301"
    assert composed != decomposed
    assert safe_component(composed) != safe_component(decomposed)


def test_storage_roundtrip_and_path_safety(tmp_path):
    storage = Storage(tmp_path / "data")
    metadata = {"subject": "Привіт", "flags": ["\\Seen"]}
    rel = storage.write_message(1, ["Archive", "2024"], "abc123", b"raw-data", metadata)
    assert rel.endswith("abc123.eml")
    assert storage.read_message(rel) == b"raw-data"

    sidecar = json.loads(storage.sidecar_path(rel).read_text(encoding="utf-8"))
    assert sidecar["subject"] == "Привіт"
    assert sidecar["eml_file"] == "abc123.eml"

    storage.update_message_sidecar(rel, flags=["\\Seen", "\\Flagged"], remote_deleted=True)
    sidecar = json.loads(storage.sidecar_path(rel).read_text(encoding="utf-8"))
    assert sidecar["remote_deleted"] is True
    assert sidecar["flags"] == ["\\Seen", "\\Flagged"]

    storage.delete_message(rel)
    assert not storage.sidecar_path(rel).exists()
    with pytest.raises(StorageError):
        storage.read_message(rel)

    with pytest.raises(StorageError):
        storage.read_message("../../outside.eml")


def test_storage_folder_metadata_and_delete_account(tmp_path):
    storage = Storage(tmp_path / "data")
    storage.ensure_account(7, "Test", "test@example.com")
    storage.write_folder_metadata(7, ["INBOX"], {"remote_name": "INBOX"})
    folder_file = (
        tmp_path / "data" / "accounts" / "7" / "mail" / "INBOX" / ".mailmover-folder.json"
    )
    assert folder_file.is_file()
    storage.delete_account(7)
    assert not (tmp_path / "data" / "accounts" / "7").exists()


def test_parse_message_and_preview():
    raw = raw_message(subject="Тема", body="Тіло листа")
    parsed = parse_message(raw, INTERNAL_DATE)
    assert parsed.subject == "Тема"
    assert parsed.from_addr == "sender@example.com"
    assert parsed.to_addr == "test@example.com"
    assert parsed.message_id == "<test-1@example.com>"
    assert parsed.internal_date == "2024-10-01T12:30:00+00:00"
    assert parsed.date_utc == "2024-10-01T10:00:00+00:00"
    assert parsed.size == len(raw)
    assert extract_text_preview(raw).strip() == "Тіло листа"


def test_html_preview_is_converted_to_text():
    raw = (
        "From: a@example.com\r\n"
        "To: b@example.com\r\n"
        "Subject: HTML\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/html; charset=\"utf-8\"\r\n"
        "\r\n"
        "<html><body><p>Hello <b>world</b></p><script>alert(1)</script></body></html>\r\n"
    ).encode("utf-8")
    text = extract_text_preview(raw)
    assert "Hello" in text
    assert "world" in text
    assert "alert(1)" not in text
    assert "<" not in text


def test_flags_normalisation_and_append_filtering():
    flags = [b"\\Seen", "\\Recent", "\\Deleted", "Custom", "custom", ""]
    assert normalize_flags(flags) == ["\\Seen", "\\Deleted", "Custom"]
    assert flags_for_append(flags) == ["\\Seen", "Custom"]
    assert flags_for_append(flags, include_deleted=True) == ["\\Seen", "\\Deleted", "Custom"]


def test_folder_helpers():
    assert folder_parts("INBOX", "/") == ["INBOX"]
    assert folder_parts("Archive/2024", "/") == ["Archive", "2024"]
    assert folder_parts("Single", None) == ["Single"]
    assert normalize_delimiter(b"/") == "/"
    assert normalize_delimiter(b"") is None
    assert is_selectable([b"\\HasNoChildren"]) is True
    assert is_selectable([b"\\Noselect"]) is False
    assert special_use([b"\\Sent"]) == "sent"
    assert join_folder(["Archive", "2024"], "/") == "Archive/2024"
    assert target_folder_parts(["INBOX", "Sub"], "", "/") == ["INBOX", "Sub"]
    assert target_folder_parts(["INBOX", "Sub"], "Imported", "/") == [
        "Imported",
        "INBOX",
        "Sub",
    ]


def test_misc_helpers():
    assert human_size(0) == "0 B"
    assert human_size(2048) == "2.0 KB"
    assert truncate("abcdef", 4) == "abc…"
    assert parse_iso("2024-10-01T12:30:00+00:00") is not None
    assert parse_iso("not-a-date") is None
    assert filename_for_subject('bad<>:"/name').endswith(".eml")
    assert "/" not in filename_for_subject('bad<>:"/name')


def test_display_timezone_validation_and_formatting():
    assert is_valid_timezone("system") is True
    assert is_valid_timezone("UTC") is True
    assert is_valid_timezone("Not/AZone") is False

    set_display_timezone("UTC")
    assert format_dt("2024-01-01T12:00:00+00:00") == "01.01.2024 12:00"
    assert format_dt(None) == "—"
    set_display_timezone("system")
