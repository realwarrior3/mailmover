from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable

from .repository import Repository
from .storage import Storage, StorageError
from .utils import utcnow


@dataclass
class PurgeResult:
    messages: int = 0
    size: int = 0
    failed_files: int = 0

    def merge(self, other: "PurgeResult") -> None:
        self.messages += other.messages
        self.size += other.size
        self.failed_files += other.failed_files

    @property
    def empty(self) -> bool:
        return self.messages == 0 and self.failed_files == 0


def purge_messages(
    repo: Repository,
    storage: Storage,
    account_id: int,
    *,
    folder_id: int | None = None,
    remote_deleted_only: bool = False,
    deleted_before: datetime | None = None,
) -> PurgeResult:
    """Delete local message files and their index rows.

    Rows whose files cannot be removed are kept, so the archive never loses
    the only remaining copy of a message just because of a transient file
    permission error.
    """
    rows = repo.list_messages_for_purge(
        account_id,
        folder_id=folder_id,
        remote_deleted_only=remote_deleted_only,
        deleted_before=(
            deleted_before.isoformat(timespec="seconds") if deleted_before else None
        ),
    )
    if not rows:
        return PurgeResult()

    removed_ids: list[int] = []
    removed_size = 0
    failed = 0
    for row in rows:
        try:
            storage.delete_message(str(row["storage_path"]))
        except (OSError, StorageError):
            failed += 1
            continue
        removed_ids.append(int(row["id"]))
        removed_size += int(row.get("size") or 0)

    if removed_ids:
        repo.delete_messages(removed_ids)
    return PurgeResult(
        messages=len(removed_ids),
        size=removed_size,
        failed_files=failed,
    )


def auto_purge_expired(
    repo: Repository,
    storage: Storage,
    *,
    days: int,
    now: datetime | None = None,
    skip_account_ids: Iterable[int] = (),
) -> PurgeResult:
    if days <= 0:
        return PurgeResult()
    cutoff = (now or utcnow()) - timedelta(days=days)
    skip = {int(value) for value in skip_account_ids}
    total = PurgeResult()
    for account_id in repo.list_account_ids():
        if account_id in skip:
            continue
        total.merge(
            purge_messages(
                repo,
                storage,
                account_id,
                remote_deleted_only=True,
                deleted_before=cutoff,
            )
        )
    return total


def auto_purge_jobs(repo: Repository, *, days: int, now: datetime | None = None) -> int:
    """Delete finished job records older than N days. 0 disables cleanup."""
    if days <= 0:
        return 0
    cutoff = (now or utcnow()) - timedelta(days=days)
    return repo.delete_jobs_older_than(cutoff.isoformat(timespec="seconds"))
