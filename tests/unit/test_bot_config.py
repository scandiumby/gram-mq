"""Unit contract of the split-storage BotConfig adapter (spec 006, FR-012).

tmp bots dir + fake registry lookup: Ready glue, NotRegistered for a
missing row, NotReady for every unreadable-halves condition.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from gram_mq.token_store import (
    bot_file_path,
    check_bots_dir,
    encrypt_half,
    make_pair_nonce,
    split_token,
    validate_token_format,
    write_bot_file,
)
from gram_mq.worker.bot_config import (
    DIR_LISTING_LIMIT,
    NotReady,
    NotRegistered,
    Ready,
    SplitFileBotConfig,
    describe_dir,
    describe_location,
    describe_storage,
)

KEY = os.urandom(32)
OTHER_KEY = os.urandom(32)
TOKEN = "123456789:" + "s" * 32
SLUG = "6789-alpha-beta"


def store_pair(
    bots_dir: Path,
    slug: str,
    token: str = TOKEN,
    key: bytes = KEY,
) -> tuple[str, str]:
    """Write the file half; return (db_blob, nonce_hex) for the fake row."""
    token_id, secret = validate_token_format(token)
    file_plain, db_plain = split_token(token_id, secret)
    nonce = make_pair_nonce()
    write_bot_file(
        bot_file_path(bots_dir, slug),
        name="Test",
        file_blob=encrypt_half(key, nonce, file_plain),
        pair_nonce=nonce.hex(),
    )
    return encrypt_half(key, nonce, db_plain), nonce.hex()


def make_config(
    bots_dir: Path,
    row: tuple[str, str] | None,
    *,
    master_key: bytes | None = KEY,
) -> SplitFileBotConfig:
    async def fetch_half(slug: str) -> tuple[str, str] | None:
        assert slug == SLUG
        return row

    return SplitFileBotConfig(
        bots_dir=bots_dir, fetch_half=fetch_half, master_key=master_key
    )


async def test_ready_glues_the_full_token(tmp_path: Path) -> None:
    check_bots_dir(tmp_path)
    row = store_pair(tmp_path, SLUG)
    config = make_config(tmp_path, row)
    assert await config.token_for(SLUG) == Ready(TOKEN)


async def test_missing_registry_row_is_not_registered(tmp_path: Path) -> None:
    check_bots_dir(tmp_path)
    store_pair(tmp_path, SLUG)  # even with a file present
    assert await make_config(tmp_path, None).token_for(SLUG) == NotRegistered()


async def test_missing_file_is_not_ready(tmp_path: Path) -> None:
    row = store_pair(tmp_path, SLUG)
    bot_file_path(tmp_path, SLUG).unlink()
    assert await make_config(tmp_path, row).token_for(SLUG) == NotReady()


async def test_legacy_row_with_null_halves_is_not_ready(tmp_path: Path) -> None:
    assert await make_config(tmp_path, ("", "")).token_for(SLUG) == NotReady()


async def test_missing_master_key_is_not_ready(tmp_path: Path) -> None:
    check_bots_dir(tmp_path)
    row = store_pair(tmp_path, SLUG)
    assert (
        await make_config(tmp_path, row, master_key=None).token_for(SLUG) == NotReady()
    )


async def test_wrong_master_key_is_not_ready(tmp_path: Path) -> None:
    check_bots_dir(tmp_path)
    row = store_pair(tmp_path, SLUG)
    assert (
        await make_config(tmp_path, row, master_key=OTHER_KEY).token_for(SLUG)
        == NotReady()
    )


async def test_tampered_file_blob_is_not_ready(tmp_path: Path) -> None:
    check_bots_dir(tmp_path)
    row = store_pair(tmp_path, SLUG)
    path = bot_file_path(tmp_path, SLUG)
    text = path.read_text(encoding="utf-8")
    # Flip one hex pair inside the blob line without breaking the format.
    lines = text.splitlines()
    blob = lines[1]
    damaged = blob[:-4] + ("0000" if blob[-4:] != "0000" else "0101")
    lines[1] = damaged
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert await make_config(tmp_path, row).token_for(SLUG) == NotReady()


async def test_generation_mismatch_nonce_is_not_ready(tmp_path: Path) -> None:
    # A new file generation (fresh nonce) glued to the old table row:
    # the pairing nonce differs — decrypt refuses locally (FR-009).
    check_bots_dir(tmp_path)
    old_row = store_pair(tmp_path, SLUG)
    new_row = store_pair(tmp_path, SLUG)  # overwrote the file, new nonce
    assert new_row[1] != old_row[1]
    assert await make_config(tmp_path, old_row).token_for(SLUG) == NotReady()


async def test_swapped_halves_between_bots_are_not_ready(tmp_path: Path) -> None:
    # File half of bot A (TOKEN) + table half of bot B (OTHER): the
    # pairing nonces differ -> decryption refuses the mix-and-match glue.
    check_bots_dir(tmp_path)
    store_pair(tmp_path, SLUG)  # the file keeps TOKEN's half
    other_id, other_secret = validate_token_format("987654321:" + "q" * 32)
    _, other_db_plain = split_token(other_id, other_secret)
    nonce_b = make_pair_nonce()
    row_b = (encrypt_half(KEY, nonce_b, other_db_plain), nonce_b.hex())
    assert await make_config(tmp_path, row_b).token_for(SLUG) == NotReady()


async def test_damaged_file_is_not_ready(tmp_path: Path) -> None:
    check_bots_dir(tmp_path)
    row = store_pair(tmp_path, SLUG)
    bot_file_path(tmp_path, SLUG).write_text("garbage\n", encoding="utf-8")
    assert await make_config(tmp_path, row).token_for(SLUG) == NotReady()


async def test_not_ready_log_names_the_refusing_step(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The caller always sees the same NotReady; each lookup logs one line
    # naming the step that refused.
    check_bots_dir(tmp_path)
    row = store_pair(tmp_path, SLUG)
    path = bot_file_path(tmp_path, SLUG)
    nonce = bytes.fromhex(row[1])
    file_plain, db_plain = split_token(*validate_token_format(TOKEN))
    caplog.set_level(logging.WARNING, logger="gram_mq.worker.bot_config")
    seen: list[str] = []
    prefix = f"bot not ready bot={SLUG}: "

    def restore_file() -> None:
        # The file generation that matches `row` again.
        write_bot_file(
            path,
            name="Test",
            file_blob=encrypt_half(KEY, nonce, file_plain),
            pair_nonce=row[1],
        )

    def refuse() -> str:
        records = [
            record
            for record in caplog.records
            if record.name == "gram_mq.worker.bot_config"
        ]
        assert len(records) == 1
        message = records[0].getMessage()
        seen.append(message)
        caplog.clear()
        assert message.startswith(prefix)
        return message.removeprefix(prefix)

    assert await make_config(tmp_path, ("", "")).token_for(SLUG) == NotReady()
    assert refuse() == "registry row has empty token halves"

    assert (
        await make_config(tmp_path, row, master_key=None).token_for(SLUG) == NotReady()
    )
    assert refuse() == "no master key (GRAMMQ_TOKEN_MASTER_KEY unset or invalid)"

    path.unlink()
    assert await make_config(tmp_path, row).token_for(SLUG) == NotReady()
    missing = refuse()
    # The location part names the path, its empty folder, the parent and
    # the mounts; what the parent itself holds depends on the test run.
    assert missing.startswith(
        f"file half unavailable (file is missing), path={path}, dir=<empty>,"
        f" parent={tmp_path.parent} entries=["
    )
    assert ", storage=mounts=" in missing

    path.write_text("garbage\n", encoding="utf-8")
    assert await make_config(tmp_path, row).token_for(SLUG) == NotReady()
    assert refuse().startswith(
        "file half unavailable (file lacks GRAMMQ_BOT_NAME, GRAMMQ_BOT_FILE_HALF,"
        f" GRAMMQ_BOT_PAIR_NONCE), path={path}, dir={path.name},"
    )

    store_pair(tmp_path, SLUG)  # a new file generation under the old row
    assert await make_config(tmp_path, row).token_for(SLUG) == NotReady()
    assert refuse() == "pair nonce differs between file and registry row"

    restore_file()
    assert (
        await make_config(tmp_path, row, master_key=OTHER_KEY).token_for(SLUG)
        == NotReady()
    )
    assert refuse() == "file half does not decrypt under the current master key"

    foreign_row = (encrypt_half(OTHER_KEY, nonce, db_plain), row[1])
    assert await make_config(tmp_path, foreign_row).token_for(SLUG) == NotReady()
    assert refuse() == "table half does not decrypt under the current master key"

    write_bot_file(
        path,
        name="Test",
        file_blob=encrypt_half(KEY, nonce, "abc:def"),
        pair_nonce=row[1],
    )
    bad_shape_row = (encrypt_half(KEY, nonce, "zzzz"), row[1])
    assert await make_config(tmp_path, bad_shape_row).token_for(SLUG) == NotReady()
    assert refuse() == "reassembled token has an invalid format"

    # Constitution III: neither half of the token reaches the log.
    logged = "\n".join(seen)
    assert TOKEN not in logged
    assert "s" * 4 not in logged


def test_describe_dir_lists_names_only(tmp_path: Path) -> None:
    check_bots_dir(tmp_path)
    assert describe_dir(tmp_path) == "<empty>"
    store_pair(tmp_path, SLUG)
    (tmp_path / "notes.txt").write_text("not a bot\n", encoding="utf-8")
    assert describe_dir(tmp_path) == f".env-{SLUG}, notes.txt"


def test_describe_dir_names_the_unusable_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "nope"
    assert describe_dir(missing) == "unlistable: FileNotFoundError"

    def refuse(self: Path) -> object:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "iterdir", refuse)
    assert describe_dir(tmp_path) == "unlistable: PermissionError"


def test_describe_dir_caps_the_listing(tmp_path: Path) -> None:
    for index in range(DIR_LISTING_LIMIT + 5):
        (tmp_path / f"bot-{index:02d}").write_text("x", encoding="utf-8")
    listing = describe_dir(tmp_path)
    assert listing.endswith(" … (+5 more)")
    assert "bot-19" in listing
    assert "bot-20" not in listing


def test_describe_storage_names_mount_points_nearest_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_ismount = os.path.ismount

    def ismount(path: str | os.PathLike[str]) -> bool:
        # Pretend the test dir itself is a mount point; real answers above.
        return Path(path) == tmp_path or real_ismount(path)

    monkeypatch.setattr(os.path, "ismount", ismount)
    storage = describe_storage(tmp_path)
    assert storage.startswith(f"mounts={tmp_path}")
    assert ", fs_total=" in storage
    assert storage.endswith("GiB")


def test_describe_storage_reports_an_unusable_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(path: str, *args: object) -> object:
        raise OSError("gone")

    monkeypatch.setattr(os, "statvfs", refuse)
    assert describe_storage(tmp_path) == "unknown: OSError"


def test_describe_location_shows_folder_parent_and_storage(tmp_path: Path) -> None:
    folder = tmp_path / "bots"
    folder.mkdir()
    path = folder / ".env-1-a-b"
    location = describe_location(path)
    assert location.startswith(
        f"path={path}, dir=<empty>, parent={tmp_path} entries=[bots], storage=mounts="
    )
