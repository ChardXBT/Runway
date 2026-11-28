from __future__ import annotations

import os
import threading
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet

import runway.platforms.tokens as token_module
from runway.platforms.base import TokenSet
from runway.platforms.tokens import TokenStore, TokenStoreError


def _token() -> TokenSet:
    return TokenSet(
        access_token="access-abc",
        refresh_token="refresh-def",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        scopes=["scope.one", "scope.two"],
        extra={"channel_id": "UC123"},
    )


def test_roundtrip_restores_token_and_creates_key_file(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "secrets")
    ref = store.new_token_ref()
    store.store(ref, _token())

    assert store.key_path.is_file()
    assert store.store_path.is_file()
    loaded = store.load(ref)
    assert loaded is not None
    assert loaded.access_token == "access-abc"
    assert loaded.refresh_token == "refresh-def"
    assert loaded.scopes == ["scope.one", "scope.two"]
    assert loaded.extra["channel_id"] == "UC123"
    # The stored blob is encrypted, not plaintext JSON.
    assert b"access-abc" not in store.store_path.read_bytes()


def test_tampered_blob_raises_clear_error(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "secrets")
    ref = store.new_token_ref()
    store.store(ref, _token())
    blob = bytearray(store.store_path.read_bytes())
    blob[len(blob) // 2] ^= 0xFF
    tampered = bytes(blob)
    store.store_path.write_bytes(tampered)
    key_before = store.key_path.read_bytes()

    with pytest.raises(TokenStoreError):
        store.load(ref)

    # Reads are non-mutating: only an explicit recovery or a token mutation may
    # quarantine the still-potentially-recoverable ciphertext and key material.
    assert store.store_path.read_bytes() == tampered
    assert store.key_path.read_bytes() == key_before
    assert not (tmp_path / "secrets" / "quarantine").exists()


def test_missing_key_with_existing_blob_raises_clear_error(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "secrets")
    ref = store.new_token_ref()
    store.store(ref, _token())
    store.key_path.unlink()

    with pytest.raises(TokenStoreError, match="key file is missing"):
        store.load(ref)


def test_blob_written_with_other_key_raises(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(parents=True)
    secrets_dir.joinpath("platform-tokens.json").write_bytes(
        Fernet(Fernet.generate_key()).encrypt(b'{"ref": {"access_token": "x"}}')
    )
    store = TokenStore(secrets_dir)
    store.key_path.write_bytes(Fernet.generate_key() + b"\n")

    with pytest.raises(TokenStoreError):
        store.load("ref")


def test_malformed_entry_traceback_does_not_expose_token_material(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "secrets")
    ref = store.new_token_ref()
    store.store(ref, _token())
    fernet = Fernet(store._load_key())
    payload = store._read_store(fernet)
    payload[ref] = {"refresh_token": "secret-refresh-material"}
    store._write_store(fernet, payload)

    with pytest.raises(TokenStoreError) as excinfo:
        store.load(ref)

    rendered = "".join(traceback.format_exception(excinfo.value))
    assert "secret-refresh-material" not in rendered
    assert "malformed" in str(excinfo.value)


def test_empty_access_token_is_rejected_without_writing(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "secrets")
    ref = store.new_token_ref()

    with pytest.raises(TokenStoreError, match="empty"):
        store.store(ref, TokenSet(access_token="   "))

    assert store.load(ref) is None


def test_delete_removes_entry(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "secrets")
    ref = store.new_token_ref()
    store.store(ref, _token())
    store.delete(ref)
    assert store.load(ref) is None
    store.delete(ref)  # deleting a missing ref is a no-op


def test_lock_is_reentrant_for_composed_token_operations(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "secrets")
    ref = store.new_token_ref()

    with store.locked():
        store.store(ref, _token())
        loaded = store.load(ref)

    assert loaded is not None
    assert loaded.access_token == "access-abc"


def test_load_missing_ref_returns_none(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "secrets")
    assert store.load("does-not-exist") is None


def test_load_missing_ref_does_not_create_key_or_store(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)

    assert store.load("does-not-exist") is None

    assert not store.key_path.exists()
    assert not store.store_path.exists()


def test_load_empty_blob_with_missing_key_does_not_create_replacement_key(
    tmp_path: Path,
) -> None:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(parents=True)
    (secrets_dir / "platform-tokens.json").write_bytes(b"")
    store = TokenStore(secrets_dir)

    with pytest.raises(TokenStoreError):
        store.load("ref")

    assert not store.key_path.exists()
    assert store.store_path.read_bytes() == b""
    assert _quarantine_dirs(secrets_dir) == []


def _quarantine_dirs(secrets_dir: Path) -> list[Path]:
    root = secrets_dir / "quarantine"
    if not root.is_dir():
        return []
    return sorted(
        path
        for path in root.iterdir()
        if path.is_dir() and path.name != ".token-store-recovery-pending"
    )


def _tamper_store_blob(store: TokenStore) -> bytes:
    blob = bytearray(store.store_path.read_bytes())
    blob[len(blob) // 2] ^= 0xFF
    tampered = bytes(blob)
    store.store_path.write_bytes(tampered)
    return tampered


def test_store_quarantines_tampered_blob_and_writes_healthy_replacement(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    original_ref = store.new_token_ref()
    store.store(original_ref, _token())
    original_key = store.key_path.read_bytes()
    tampered_blob = _tamper_store_blob(store)

    replacement_ref = store.new_token_ref()
    store.store(replacement_ref, TokenSet(access_token="replacement-access"))

    quarantined = _quarantine_dirs(secrets_dir)
    assert len(quarantined) == 1
    assert (quarantined[0] / "platform-tokens.json").read_bytes() == tampered_blob
    assert (quarantined[0] / "token.key").read_bytes() == original_key
    if os.name == "posix":
        assert (secrets_dir / "quarantine").stat().st_mode & 0o777 == 0o700
        assert quarantined[0].stat().st_mode & 0o777 == 0o700
        assert (quarantined[0] / "platform-tokens.json").stat().st_mode & 0o777 == 0o600
        assert (quarantined[0] / "token.key").stat().st_mode & 0o777 == 0o600
        assert (quarantined[0] / "recovery.json").stat().st_mode & 0o777 == 0o600
    manifest = (quarantined[0] / "recovery.json").read_text(encoding="utf-8")
    assert "unreadable" in manifest
    assert "replacement-access" not in manifest
    assert "access-abc" not in manifest
    assert original_key.decode("ascii").strip() not in manifest

    replacement = store.load(replacement_ref)
    assert replacement is not None
    assert replacement.access_token == "replacement-access"
    assert store.load(original_ref) is None
    assert store.key_path.read_bytes() != original_key
    assert b"replacement-access" not in store.store_path.read_bytes()
    assert b"access-abc" not in (quarantined[0] / "platform-tokens.json").read_bytes()
    # Recovery is idempotent once the replacement store is healthy.
    assert store.quarantine_unreadable() is None
    assert len(_quarantine_dirs(secrets_dir)) == 1


def test_store_quarantines_blob_when_key_is_missing(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    original_blob = store.store_path.read_bytes()
    store.key_path.unlink()

    replacement_ref = store.new_token_ref()
    store.store(replacement_ref, TokenSet(access_token="replacement-after-key-loss"))

    quarantined = _quarantine_dirs(secrets_dir)
    assert len(quarantined) == 1
    assert (quarantined[0] / "platform-tokens.json").read_bytes() == original_blob
    assert not (quarantined[0] / "token.key").exists()
    replacement = store.load(replacement_ref)
    assert replacement is not None
    assert replacement.access_token == "replacement-after-key-loss"


def test_store_quarantines_blob_and_empty_key_file(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    original_blob = store.store_path.read_bytes()
    store.key_path.write_bytes(b"")

    replacement_ref = store.new_token_ref()
    store.store(replacement_ref, TokenSet(access_token="replacement-after-empty-key"))

    quarantined = _quarantine_dirs(secrets_dir)
    assert len(quarantined) == 1
    assert (quarantined[0] / "platform-tokens.json").read_bytes() == original_blob
    assert (quarantined[0] / "token.key").read_bytes() == b""
    replacement = store.load(replacement_ref)
    assert replacement is not None
    assert replacement.access_token == "replacement-after-empty-key"


def test_store_quarantines_blob_and_wrong_key_together(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    original_blob = store.store_path.read_bytes()
    wrong_key = Fernet.generate_key() + b"\n"
    store.key_path.write_bytes(wrong_key)

    replacement_ref = store.new_token_ref()
    store.store(replacement_ref, TokenSet(access_token="replacement-after-wrong-key"))

    quarantined = _quarantine_dirs(secrets_dir)
    assert len(quarantined) == 1
    assert (quarantined[0] / "platform-tokens.json").read_bytes() == original_blob
    assert (quarantined[0] / "token.key").read_bytes() == wrong_key
    replacement = store.load(replacement_ref)
    assert replacement is not None
    assert replacement.access_token == "replacement-after-wrong-key"


def test_store_quarantines_blob_and_malformed_key_together(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    original_ref = store.new_token_ref()
    store.store(original_ref, _token())
    original_blob = store.store_path.read_bytes()
    malformed_key = b"not-a-valid-fernet-key\n"
    store.key_path.write_bytes(malformed_key)

    with pytest.raises(TokenStoreError) as excinfo:
        store.load(original_ref)
    rendered = "".join(traceback.format_exception(excinfo.value))
    assert malformed_key.decode("ascii").strip() not in rendered

    replacement_ref = store.new_token_ref()
    store.store(replacement_ref, TokenSet(access_token="replacement-after-malformed-key"))

    quarantined = _quarantine_dirs(secrets_dir)
    assert len(quarantined) == 1
    assert (quarantined[0] / "platform-tokens.json").read_bytes() == original_blob
    assert (quarantined[0] / "token.key").read_bytes() == malformed_key
    assert malformed_key.decode("ascii").strip() not in (
        quarantined[0] / "recovery.json"
    ).read_text(encoding="utf-8")
    replacement = store.load(replacement_ref)
    assert replacement is not None
    assert replacement.access_token == "replacement-after-malformed-key"


def test_store_recovers_from_malformed_key_when_ciphertext_is_already_gone(
    tmp_path: Path,
) -> None:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(parents=True)
    malformed_key = b"not-a-valid-fernet-key\n"
    (secrets_dir / "token.key").write_bytes(malformed_key)
    store = TokenStore(secrets_dir)

    replacement_ref = store.new_token_ref()
    store.store(replacement_ref, TokenSet(access_token="replacement-after-key-cleanup"))

    quarantined = _quarantine_dirs(secrets_dir)
    assert len(quarantined) == 1
    assert not (quarantined[0] / "platform-tokens.json").exists()
    assert (quarantined[0] / "token.key").read_bytes() == malformed_key
    replacement = store.load(replacement_ref)
    assert replacement is not None
    assert replacement.access_token == "replacement-after-key-cleanup"


def test_explicit_quarantine_reports_recovery_before_replacement_write(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    original_key = store.key_path.read_bytes()
    tampered_blob = _tamper_store_blob(store)

    recovery = store.quarantine_unreadable()

    assert recovery is not None
    assert recovery.store_preserved is True
    assert recovery.key_preserved is True
    assert "unreadable" in recovery.reason
    assert recovery.quarantine_dir == _quarantine_dirs(secrets_dir)[0]
    assert (recovery.quarantine_dir / "platform-tokens.json").read_bytes() == tampered_blob
    assert (recovery.quarantine_dir / "token.key").read_bytes() == original_key
    assert not store.store_path.exists()
    assert not store.key_path.exists()

    replacement_ref = store.new_token_ref()
    store.store(replacement_ref, TokenSet(access_token="replacement-after-explicit-recovery"))
    assert store.load(replacement_ref) is not None


def test_repeated_store_recovery_attempts_do_not_repeat_quarantine(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    _tamper_store_blob(store)

    first_ref = store.new_token_ref()
    second_ref = store.new_token_ref()
    store.store(first_ref, TokenSet(access_token="replacement-one"))
    store.store(second_ref, TokenSet(access_token="replacement-two"))

    assert len(_quarantine_dirs(secrets_dir)) == 1
    assert store.load(first_ref) is not None
    assert store.load(second_ref) is not None


def test_repeated_disasters_create_distinct_quarantines(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())

    first_tampered = _tamper_store_blob(store)
    first_ref = store.new_token_ref()
    store.store(first_ref, TokenSet(access_token="replacement-one"))
    second_tampered = _tamper_store_blob(store)
    second_ref = store.new_token_ref()
    store.store(second_ref, TokenSet(access_token="replacement-two"))

    quarantined = _quarantine_dirs(secrets_dir)
    assert len(quarantined) == 2
    preserved = {(path / "platform-tokens.json").read_bytes() for path in quarantined}
    assert preserved == {first_tampered, second_tampered}
    assert all((path / "token.key").is_file() for path in quarantined)
    loaded = store.load(second_ref)
    assert loaded is not None
    assert loaded.access_token == "replacement-two"


def test_concurrent_store_access_recovers_once_and_preserves_all_replacements(
    tmp_path: Path,
) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    _tamper_store_blob(store)
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []
    refs = [store.new_token_ref() for _ in range(4)]

    def write(index: int) -> None:
        try:
            barrier.wait(timeout=5)
            store.store(refs[index], TokenSet(access_token=f"replacement-{index}"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert len(_quarantine_dirs(secrets_dir)) == 1
    for index, ref in enumerate(refs):
        loaded = store.load(ref)
        assert loaded is not None
        assert loaded.access_token == f"replacement-{index}"


@pytest.mark.parametrize("failed_filename", ["platform-tokens.json", "token.key"])
def test_partial_quarantine_copy_failure_keeps_active_material_in_place(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_filename: str,
) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    original_key = store.key_path.read_bytes()
    tampered_blob = _tamper_store_blob(store)
    original_replace = os.replace

    def fail_copy_finalize(
        source: str | os.PathLike[str], destination: str | os.PathLike[str]
    ) -> None:
        destination_path = Path(destination)
        if (
            destination_path.parent.name == ".token-store-recovery-pending"
            and destination_path.name == failed_filename
        ):
            raise OSError(f"simulated {failed_filename} copy failure")
        return original_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_copy_finalize)

    with pytest.raises(OSError, match="copy failure"):
        store.quarantine_unreadable()

    assert store.store_path.read_bytes() == tampered_blob
    assert store.key_path.read_bytes() == original_key
    assert _quarantine_dirs(secrets_dir) == []

    monkeypatch.undo()
    recovery = store.quarantine_unreadable()
    assert recovery is not None
    assert len(_quarantine_dirs(secrets_dir)) == 1


def test_quarantine_manifest_failure_keeps_active_material_in_place(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    original_key = store.key_path.read_bytes()
    tampered_blob = _tamper_store_blob(store)
    original_replace = os.replace

    def fail_manifest_move(
        source: str | os.PathLike[str], destination: str | os.PathLike[str]
    ) -> None:
        if Path(destination).name == "recovery.json":
            raise OSError("simulated manifest move failure")
        return original_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_manifest_move)

    with pytest.raises(OSError, match="simulated manifest move failure"):
        store.quarantine_unreadable()

    assert store.store_path.read_bytes() == tampered_blob
    assert store.key_path.read_bytes() == original_key
    assert _quarantine_dirs(secrets_dir) == []

    monkeypatch.undo()
    recovery = store.quarantine_unreadable()
    assert recovery is not None
    assert len(_quarantine_dirs(secrets_dir)) == 1


def test_prune_with_malformed_key_raises_token_store_error_without_quarantine(
    tmp_path: Path,
) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    original_blob = store.store_path.read_bytes()
    malformed_key = b"not-a-valid-fernet-key\n"
    store.key_path.write_bytes(malformed_key)

    with pytest.raises(TokenStoreError, match="malformed"):
        store.prune_except(set())

    assert store.store_path.read_bytes() == original_blob
    assert store.key_path.read_bytes() == malformed_key
    assert _quarantine_dirs(secrets_dir) == []


def test_explicit_quarantine_leaves_a_healthy_store_untouched(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    ref = store.new_token_ref()
    store.store(ref, _token())
    active_blob = store.store_path.read_bytes()
    active_key = store.key_path.read_bytes()

    assert store.quarantine_unreadable() is None

    assert store.store_path.read_bytes() == active_blob
    assert store.key_path.read_bytes() == active_key
    assert _quarantine_dirs(secrets_dir) == []
    assert store.load(ref) is not None


def test_empty_store_blob_is_treated_as_unreadable_and_quarantined(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    original_key = store.key_path.read_bytes()
    store.store_path.write_bytes(b"")

    replacement_ref = store.new_token_ref()
    store.store(replacement_ref, TokenSet(access_token="replacement-after-empty-blob"))

    quarantined = _quarantine_dirs(secrets_dir)
    assert len(quarantined) == 1
    assert (quarantined[0] / "platform-tokens.json").read_bytes() == b""
    assert (quarantined[0] / "token.key").read_bytes() == original_key
    assert store.load(replacement_ref) is not None


@pytest.mark.parametrize("retry_with_store_write", [False, True])
@pytest.mark.parametrize(
    "crash_point",
    [
        "copy_store",
        "copy_key",
        "write_manifest",
        "finalize_quarantine",
        "unlink_key",
        "unlink_store",
    ],
)
def test_crash_after_each_ordered_quarantine_operation_retries_without_duplicate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    crash_point: str,
    retry_with_store_write: bool,
) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    original_key = store.key_path.read_bytes()
    tampered_blob = _tamper_store_blob(store)
    original_replace = os.replace
    original_unlink = os.unlink
    pending_name = ".token-store-recovery-pending"

    def replace_then_maybe_crash(
        source: str | os.PathLike[str], destination: str | os.PathLike[str]
    ) -> None:
        result = original_replace(source, destination)
        source_path = Path(source)
        destination_path = Path(destination)
        in_pending = destination_path.parent.name == pending_name
        should_crash = (
            (
                crash_point == "copy_store"
                and in_pending
                and destination_path.name == store.store_path.name
            )
            or (
                crash_point == "copy_key"
                and in_pending
                and destination_path.name == store.key_path.name
            )
            or (
                crash_point == "write_manifest"
                and in_pending
                and destination_path.name == "recovery.json"
            )
            or (crash_point == "finalize_quarantine" and source_path.name == pending_name)
        )
        if should_crash:
            raise RuntimeError(f"simulated crash after {crash_point}")
        return result

    def unlink_then_maybe_crash(path: str | os.PathLike[str]) -> None:
        result = original_unlink(path)
        unlinked = Path(path)
        should_crash = (crash_point == "unlink_key" and unlinked == store.key_path) or (
            crash_point == "unlink_store" and unlinked == store.store_path
        )
        if should_crash:
            raise RuntimeError(f"simulated crash after {crash_point}")
        return result

    monkeypatch.setattr(os, "replace", replace_then_maybe_crash)
    monkeypatch.setattr(os, "unlink", unlink_then_maybe_crash)

    with pytest.raises(RuntimeError, match="simulated crash"):
        store.quarantine_unreadable()

    if crash_point in {"copy_store", "copy_key", "write_manifest", "finalize_quarantine"}:
        assert store.store_path.read_bytes() == tampered_blob
        assert store.key_path.read_bytes() == original_key
    elif crash_point == "unlink_key":
        assert not store.key_path.exists()
        assert store.store_path.read_bytes() == tampered_blob
    else:
        assert not store.key_path.exists()
        assert not store.store_path.exists()

    if crash_point in {"finalize_quarantine", "unlink_key", "unlink_store"}:
        completed = _quarantine_dirs(secrets_dir)
        assert len(completed) == 1
        assert (completed[0] / "platform-tokens.json").read_bytes() == tampered_blob
        assert (completed[0] / "token.key").read_bytes() == original_key
        assert (completed[0] / "recovery.json").is_file()

    monkeypatch.undo()
    restarted = TokenStore(secrets_dir)
    if retry_with_store_write:
        replacement_ref = restarted.new_token_ref()
        restarted.store(replacement_ref, TokenSet(access_token="replacement-after-crash"))
        replacement = restarted.load(replacement_ref)
        assert replacement is not None
        assert replacement.access_token == "replacement-after-crash"
        restarted.quarantine_unreadable()
    else:
        for _ in range(2):
            restarted.quarantine_unreadable()

    quarantined = _quarantine_dirs(secrets_dir)
    assert len(quarantined) == 1
    assert (quarantined[0] / "platform-tokens.json").read_bytes() == tampered_blob
    assert (quarantined[0] / "token.key").read_bytes() == original_key
    assert (quarantined[0] / "recovery.json").is_file()
    assert not (secrets_dir / "quarantine" / pending_name).exists()
    if retry_with_store_write:
        assert store.store_path.is_file()
        assert store.key_path.is_file()
    else:
        assert not store.store_path.exists()
        assert not store.key_path.exists()


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="requires procfs fd targets")
def test_quarantine_manifest_is_fsynced_before_active_material_is_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    _tamper_store_blob(store)
    original_fsync = os.fsync
    original_unlink = os.unlink
    manifest_fsynced = False

    def track_fsync(fd: int) -> None:
        nonlocal manifest_fsynced
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            target = ""
        if target.endswith("/.recovery.json.tmp"):
            manifest_fsynced = True
        original_fsync(fd)

    def check_unlink(path: str | os.PathLike[str]) -> None:
        if Path(path) in {store.key_path, store.store_path}:
            assert manifest_fsynced
        original_unlink(path)

    monkeypatch.setattr(os, "fsync", track_fsync)
    monkeypatch.setattr(os, "unlink", check_unlink)

    recovery = store.quarantine_unreadable()

    assert recovery is not None
    assert manifest_fsynced


def test_interrupted_quarantine_copy_write_keeps_active_material_and_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    original_key = store.key_path.read_bytes()
    tampered_blob = _tamper_store_blob(store)

    def partial_copy(source: Any, target: Any, length: int = 0) -> None:
        target.write(source.read(17))
        raise OSError("simulated copy write failure")

    monkeypatch.setattr("runway.platforms.tokens.shutil.copyfileobj", partial_copy)

    with pytest.raises(OSError, match="copy write failure"):
        store.quarantine_unreadable()

    assert store.store_path.read_bytes() == tampered_blob
    assert store.key_path.read_bytes() == original_key
    assert _quarantine_dirs(secrets_dir) == []

    monkeypatch.undo()
    recovery = store.quarantine_unreadable()
    assert recovery is not None
    assert (recovery.quarantine_dir / "platform-tokens.json").read_bytes() == tampered_blob
    assert (recovery.quarantine_dir / "token.key").read_bytes() == original_key
    assert len(_quarantine_dirs(secrets_dir)) == 1


def test_quarantine_preserves_large_binary_ciphertext_byte_for_byte(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(parents=True)
    key = Fernet.generate_key() + b"\n"
    secrets_dir.joinpath("token.key").write_bytes(key)
    large_blob = bytes(range(256)) * 4097 + b"\x00\xff\xf0\x9f\x9a\x80\n"
    secrets_dir.joinpath("platform-tokens.json").write_bytes(large_blob)
    store = TokenStore(secrets_dir)

    recovery = store.quarantine_unreadable()

    assert recovery is not None
    assert (recovery.quarantine_dir / "platform-tokens.json").read_bytes() == large_blob
    assert (recovery.quarantine_dir / "token.key").read_bytes() == key
    assert not store.store_path.exists()
    assert not store.key_path.exists()


def test_silent_copy_mismatch_aborts_before_active_material_is_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    original_key = store.key_path.read_bytes()
    tampered_blob = _tamper_store_blob(store)

    def silently_truncated_copy(source: Any, target: Any, length: int = 0) -> None:
        target.write(source.read(17))

    monkeypatch.setattr("runway.platforms.tokens.shutil.copyfileobj", silently_truncated_copy)

    with pytest.raises(OSError, match="does not match"):
        store.quarantine_unreadable()

    assert store.store_path.read_bytes() == tampered_blob
    assert store.key_path.read_bytes() == original_key
    assert _quarantine_dirs(secrets_dir) == []


def test_pending_copy_uses_binary_flag_when_the_platform_provides_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from runway.platforms.tokens import _copy_file_atomically

    fake_binary_flag = 1 << 20
    monkeypatch.setattr(os, "O_BINARY", fake_binary_flag, raising=False)
    source = tmp_path / "source.bin"
    destination = tmp_path / "destination.bin"
    payload = b"first\nsecond\x00\xff"
    source.write_bytes(payload)
    captured_flags: list[int] = []
    original_open = os.open

    def capture_temp_open(path: str | os.PathLike[str], flags: int, mode: int = 0o777) -> int:
        if str(path).endswith(".tmp"):
            captured_flags.append(flags)
            flags &= ~fake_binary_flag
        return original_open(path, flags, mode)

    monkeypatch.setattr(os, "open", capture_temp_open)

    _copy_file_atomically(source, destination)

    assert captured_flags
    assert captured_flags[0] & fake_binary_flag
    assert destination.read_bytes() == payload


def test_quarantine_finalize_failure_keeps_active_material_and_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    original_key = store.key_path.read_bytes()
    tampered_blob = _tamper_store_blob(store)
    original_replace = os.replace
    pending_name = ".token-store-recovery-pending"

    def fail_finalize_before_rename(
        source: str | os.PathLike[str], destination: str | os.PathLike[str]
    ) -> None:
        if Path(source).name == pending_name:
            raise OSError("simulated finalize failure before rename")
        return original_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_finalize_before_rename)

    with pytest.raises(OSError, match="finalize failure"):
        store.quarantine_unreadable()

    assert store.store_path.read_bytes() == tampered_blob
    assert store.key_path.read_bytes() == original_key
    assert _quarantine_dirs(secrets_dir) == []
    pending = secrets_dir / "quarantine" / pending_name
    assert (pending / "platform-tokens.json").read_bytes() == tampered_blob
    assert (pending / "token.key").read_bytes() == original_key
    assert (pending / "recovery.json").is_file()

    monkeypatch.undo()
    recovery = store.quarantine_unreadable()

    assert recovery is not None
    assert len(_quarantine_dirs(secrets_dir)) == 1
    assert not pending.exists()


def test_repeated_disasters_survive_timestamp_and_random_suffix_collision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    first_ref = store.new_token_ref()
    second_ref = store.new_token_ref()
    third_ref = store.new_token_ref()
    store.store(first_ref, _token())

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime(2026, 1, 2, 3, 4, 5, tzinfo=tz)

    suffixes = iter(["deadbeef", "deadbeef", "cafebabe"])
    monkeypatch.setattr(token_module, "datetime", FrozenDateTime)
    monkeypatch.setattr(token_module.secrets, "token_hex", lambda _length: next(suffixes))

    first_tampered = _tamper_store_blob(store)
    store.store(second_ref, TokenSet(access_token="replacement-one"))
    second_tampered = _tamper_store_blob(store)
    store.store(third_ref, TokenSet(access_token="replacement-two"))

    quarantined = _quarantine_dirs(secrets_dir)
    assert len(quarantined) == 2
    assert {path.name.rsplit("-", 1)[-1] for path in quarantined} == {"deadbeef", "cafebabe"}
    preserved = {(path / "platform-tokens.json").read_bytes() for path in quarantined}
    assert preserved == {first_tampered, second_tampered}
    loaded = store.load(third_ref)
    assert loaded is not None
    assert loaded.access_token == "replacement-two"


def test_complete_byte_copy_exists_before_first_active_unlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets_dir = tmp_path / "secrets"
    store = TokenStore(secrets_dir)
    store.store(store.new_token_ref(), _token())
    original_key = store.key_path.read_bytes()
    tampered_blob = _tamper_store_blob(store)
    original_unlink = os.unlink
    checked_before_unlink = False

    def check_before_unlink(path: str | os.PathLike[str]) -> None:
        nonlocal checked_before_unlink
        if Path(path) in {store.key_path, store.store_path} and not checked_before_unlink:
            quarantined = _quarantine_dirs(secrets_dir)
            assert len(quarantined) == 1
            assert (quarantined[0] / "platform-tokens.json").read_bytes() == tampered_blob
            assert (quarantined[0] / "token.key").read_bytes() == original_key
            assert (quarantined[0] / "recovery.json").is_file()
            checked_before_unlink = True
        original_unlink(path)

    monkeypatch.setattr(os, "unlink", check_before_unlink)

    recovery = store.quarantine_unreadable()

    assert recovery is not None
    assert checked_before_unlink


def test_incomplete_stale_quarantine_is_not_reused_for_cleanup(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    quarantine_root = secrets_dir / "quarantine"
    stale = quarantine_root / "token-store-20260102T030405Z-stale00"
    stale.mkdir(parents=True)
    ciphertext = b"not-a-valid-fernet-blob"
    store = TokenStore(secrets_dir)
    store.store_path.write_bytes(ciphertext)
    (stale / "platform-tokens.json").write_bytes(ciphertext)
    (stale / "recovery.json").write_text(
        """
{
  "version": 1,
  "created_at": "2026-01-02T03:04:05Z",
  "reason": "unreadable encrypted token store",
  "store_preserved": true,
  "key_preserved": true,
  "note": "test fixture"
}
""".lstrip(),
        encoding="utf-8",
    )

    recovery = store.quarantine_unreadable()

    assert recovery is not None
    assert recovery.quarantine_dir != stale
    quarantined = _quarantine_dirs(secrets_dir)
    assert len(quarantined) == 2
    assert recovery.key_preserved is False
    assert recovery.store_preserved is True
    assert (recovery.quarantine_dir / "platform-tokens.json").read_bytes() == ciphertext
    assert not (recovery.quarantine_dir / "token.key").exists()
    assert (stale / "platform-tokens.json").read_bytes() == ciphertext
