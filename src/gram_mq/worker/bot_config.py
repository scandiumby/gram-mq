"""BotConfig port and the split-storage adapter (Constitution I; spec 006).

The worker depends on the port, not on the filesystem or the DB. The
adapter reassembles the token on every claim: the registry row carries
the encrypted table half plus the pairing nonce, the bot file the
encrypted file half; both decrypt under the master key with the nonce as
AEAD associated data, then glue and a final format check. `TokenLookup`
tells the runner why a bot cannot send: a missing registry row is
permanent (revoked or unknown — US3 dead-letters immediately), anything
else (no file, NULL halves, missing master key, tamper, generation
mismatch) is retryable — the halves may reappear. The plaintext token
exists only in the adapter's return value, in memory. The caller sees one
undifferentiated NotReady; the operator log names the refusing step.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from gram_mq.token_store import (
    TokenFormatError,
    bot_file_path,
    decrypt_half,
    explain_unreadable_bot_file,
    read_bot_file,
    validate_token_format,
)

logger = logging.getLogger(__name__)

#: Registry surface the adapter needs: (token_half, pair_nonce) | None.
FetchHalf = Callable[[str], Awaitable[tuple[str, str] | None]]

#: Entry names logged for one directory at most — tens of bots in practice.
DIR_LISTING_LIMIT = 20


def describe_dir(directory: Path) -> str:
    """Entry names of a directory, for logs only: an operator without a
    shell sees at once whether the directory this process reads is the one
    the files were put on. Names only, never contents (Constitution III);
    `<empty>` for an empty dir, `unlistable: <Error>` when it cannot be
    read or does not exist."""
    try:
        names = sorted(entry.name for entry in directory.iterdir())
    except OSError as exc:
        return f"unlistable: {type(exc).__name__}"
    shown = ", ".join(names[:DIR_LISTING_LIMIT])
    if len(names) > DIR_LISTING_LIMIT:
        shown += f" … (+{len(names) - DIR_LISTING_LIMIT} more)"
    return shown or "<empty>"


def describe_storage(path: Path) -> str:
    """Where `path` is mounted and how big that filesystem is, for logs
    only: the ancestors of `path` that are mount points, nearest first —
    an operator without a shell tells a mounted disk (`mounts=/data`) from
    the image's own directory (`mounts=none`), and spots a nested volume
    shadowing a folder of the disk (`mounts=/data/bots,/data`)."""
    try:
        mounts = [
            str(ancestor)
            for ancestor in (path, *path.parents)
            if str(ancestor) != "/" and os.path.ismount(ancestor)
        ]
        vfs = os.statvfs(path)
    except OSError as exc:
        return f"unknown: {type(exc).__name__}"
    shown = ",".join(mounts) or "none"
    return f"mounts={shown}, fs_total={vfs.f_blocks * vfs.f_frsize >> 30}GiB"


def describe_location(path: Path) -> str:
    """`path` and everything around it an operator without a shell needs
    when a bot file is not found: the listing of its folder and of the
    parent, and where the folder is mounted."""
    folder, parent = path.parent, path.parent.parent
    return (
        f"path={path}, dir={describe_dir(folder)},"
        f" parent={parent} entries=[{describe_dir(parent)}],"
        f" storage={describe_storage(folder)}"
    )


@dataclass(frozen=True, slots=True)
class Ready:
    token: str


@dataclass(frozen=True, slots=True)
class NotRegistered:
    """No registry row: revoked or never existed — permanent."""


@dataclass(frozen=True, slots=True)
class NotReady:
    """Registered but unreadable: retryable, the halves may reappear."""


TokenLookup = Ready | NotRegistered | NotReady


class BotConfig(Protocol):
    async def token_for(self, bot_slug: str) -> TokenLookup: ...


class SplitFileBotConfig:
    """Encrypted halves in `bots/.env-<slug>` + the bots table (FR-012)."""

    def __init__(
        self,
        *,
        bots_dir: Path,
        fetch_half: FetchHalf,
        master_key: bytes | None,
    ) -> None:
        self._bots_dir = bots_dir
        self._fetch_half = fetch_half
        self._master_key = master_key

    async def token_for(self, bot_slug: str) -> TokenLookup:
        row = await self._fetch_half(bot_slug)
        if row is None:
            return NotRegistered()
        token_half, pair_nonce = row
        key = self._master_key
        if key is None:
            return self._not_ready(
                bot_slug, "no master key (GRAMMQ_TOKEN_MASTER_KEY unset or invalid)"
            )
        if not token_half or not pair_nonce:
            return self._not_ready(bot_slug, "registry row has empty token halves")
        path = bot_file_path(self._bots_dir, bot_slug)
        record = read_bot_file(path)
        if record is None:
            return self._not_ready(
                bot_slug,
                f"file half unavailable ({explain_unreadable_bot_file(path)}),"
                f" {describe_location(path)}",
            )
        if record.pair_nonce != pair_nonce:
            return self._not_ready(
                bot_slug, "pair nonce differs between file and registry row"
            )
        aad = bytes.fromhex(pair_nonce)
        file_plain = decrypt_half(key, aad, record.file_blob)
        if file_plain is None:
            return self._not_ready(
                bot_slug, "file half does not decrypt under the current master key"
            )
        db_plain = decrypt_half(key, aad, token_half)
        if db_plain is None:
            return self._not_ready(
                bot_slug, "table half does not decrypt under the current master key"
            )
        try:
            token_id, secret = validate_token_format(f"{file_plain}{db_plain}")
        except TokenFormatError:
            return self._not_ready(bot_slug, "reassembled token has an invalid format")
        return Ready(f"{token_id}:{secret}")

    def _not_ready(self, bot_slug: str, reason: str) -> NotReady:
        """The caller gets the usual undifferentiated NotReady; the operator
        log learns which step refused — slug and reason only, never a half,
        a blob, or the key (Constitution III)."""
        logger.warning("bot not ready bot=%s: %s", bot_slug, reason)
        return NotReady()
