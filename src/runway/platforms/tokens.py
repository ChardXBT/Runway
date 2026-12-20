from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from pydantic import ValidationError

from runway.platforms.base import TokenSet, deserialize_token, serialize_token

_PENDING_QUARANTINE_DIR = ".token-store-recovery-pending"
_COPY_BUFFER_BYTES = 1024 * 1024


def _fsync_directory(path: Path) -> None:
    if sys.platform == "win32":
        return
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _binary_write_flags() -> int:
    return os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)


def _write_bytes_atomically(destination: Path, data: bytes) -> None:
    temp_path = destination.with_name(f".{destination.name}.tmp")
    fd = os.open(temp_path, _binary_write_flags(), 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if sys.platform != "win32":
            os.chmod(temp_path, 0o600)
        os.replace(temp_path, destination)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    _fsync_directory(destination.parent)


def _copy_file_atomically(source: Path, destination: Path) -> None:
    temp_path = destination.with_name(f".{destination.name}.tmp")
    fd = os.open(temp_path, _binary_write_flags(), 0o600)
    try:
        with source.open("rb") as source_handle, os.fdopen(fd, "wb") as target_handle:
            shutil.copyfileobj(source_handle, target_handle, length=_COPY_BUFFER_BYTES)
            target_handle.flush()
            os.fsync(target_handle.fileno())
        if sys.platform != "win32":
            os.chmod(temp_path, 0o600)
        os.replace(temp_path, destination)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    _fsync_directory(destination.parent)
    if not _files_match(source, destination):
        raise OSError(f"copied file {destination.name} does not match source {source.name}")


def _files_match(first: Path, second: Path) -> bool:
    if not first.is_file() or not second.is_file():
        return False
    if first.stat().st_size != second.stat().st_size:
        return False
    with first.open("rb") as first_handle, second.open("rb") as second_handle:
        while True:
            first_chunk = first_handle.read(_COPY_BUFFER_BYTES)
            second_chunk = second_handle.read(_COPY_BUFFER_BYTES)
            if first_chunk != second_chunk:
                return False
            if not first_chunk:
                return True


class TokenStoreError(Exception):
    pass


@dataclass(frozen=True)
class TokenStoreRecovery:
    """Secret-free description of quarantined encrypted token-store material."""

    quarantine_dir: Path
    store_preserved: bool
    key_preserved: bool
    reason: str


class TokenStore:
    """Fernet-encrypted token persistence under ``data/secrets/``.

    The plaintext payload is a JSON object keyed by ``token_ref``. The Fernet key
    lives in ``token.key`` next to the encrypted ``platform-tokens.json`` blob.
    """

    def __init__(self, secrets_dir: Path) -> None:
        self.secrets_dir = secrets_dir
        self.key_path = secrets_dir / "token.key"
        self.store_path = secrets_dir / "platform-tokens.json"
        self.lock_path = secrets_dir / "token.lock"
        self._lock_state = threading.local()

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Serialize token-store operations across threads and processes.

        ``os.replace`` keeps each write atomic for readers, but without this
        lock two processes can read the same blob, mutate different keys, and
        silently overwrite each other's token updates. A sidecar
        ``token.lock`` file is held exclusively for the whole sequence. The
        lock is reentrant for one thread so higher-level token operations can
        compose the public load/store methods without self-deadlocking.
        """
        depth = getattr(self._lock_state, "depth", 0)
        if depth:
            self._lock_state.depth = depth + 1
            try:
                yield
            finally:
                self._lock_state.depth = depth
            return

        self.secrets_dir.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+b") as handle:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                # LK_LOCK gives up after about ten seconds, but a refreshing
                # peer can legitimately hold this lock through a network call.
                while True:
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        time.sleep(0.05)
                self._lock_state.depth = 1
                try:
                    yield
                finally:
                    self._lock_state.depth = 0
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                self._lock_state.depth = 1
                try:
                    yield
                finally:
                    self._lock_state.depth = 0
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _load_key(self) -> bytes:
        if self.key_path.is_file():
            key = self.key_path.read_bytes().strip()
            if key:
                return key
        if self.store_path.is_file():
            raise TokenStoreError(
                "platform token key file is missing while an encrypted token "
                "store exists; restore data/secrets/token.key for recovery or "
                "reconnect accounts so the unreadable store can be quarantined"
            )
        self.secrets_dir.mkdir(parents=True, exist_ok=True)
        key = Fernet.generate_key()
        fd, temp_name = tempfile.mkstemp(dir=self.secrets_dir, prefix="token-", suffix=".key")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(key + b"\n")
            os.replace(temp_name, self.key_path)
        except BaseException:
            Path(temp_name).unlink(missing_ok=True)
            raise
        if sys.platform != "win32":
            os.chmod(self.key_path, 0o600)
        return key

    def _fernet(self) -> Fernet:
        try:
            return Fernet(self._load_key())
        except ValueError:
            raise TokenStoreError("platform token key file is malformed") from None

    def _unreadable_reason(self) -> str | None:
        """Classify unusable encrypted-store material without exposing its contents."""
        key = self.key_path.read_bytes().strip() if self.key_path.is_file() else b""
        if not self.store_path.is_file():
            if key:
                try:
                    Fernet(key)
                except ValueError:
                    return "malformed token key without an encrypted token store"
            return None
        blob = self.store_path.read_bytes().strip()
        if not blob:
            return "unreadable empty encrypted token store"
        if not key:
            return "unreadable encrypted token store with a missing key"
        try:
            fernet = Fernet(key)
        except ValueError:
            return "unreadable encrypted token store with a malformed key"
        try:
            self._read_store(fernet)
        except TokenStoreError:
            return "unreadable encrypted token store"
        return None

    def _matching_completed_quarantine(self, quarantine_root: Path) -> Path | None:
        """Find a complete quarantine whose copies match the remaining active bytes."""
        if not quarantine_root.is_dir():
            return None
        for candidate in sorted(quarantine_root.iterdir()):
            if not candidate.is_dir() or candidate.name == _PENDING_QUARANTINE_DIR:
                continue
            manifest_path = candidate / "recovery.json"
            if not manifest_path.is_file():
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(manifest, dict) or manifest.get("version") != 1:
                continue
            store_preserved = manifest.get("store_preserved")
            key_preserved = manifest.get("key_preserved")
            if not isinstance(store_preserved, bool) or not isinstance(key_preserved, bool):
                continue
            if store_preserved != (candidate / self.store_path.name).is_file():
                continue
            if key_preserved != (candidate / self.key_path.name).is_file():
                continue

            compared_active_file = False
            matches = True
            for active_path, filename in (
                (self.store_path, self.store_path.name),
                (self.key_path, self.key_path.name),
            ):
                if not active_path.exists():
                    continue
                if not _files_match(active_path, candidate / filename):
                    matches = False
                    break
                compared_active_file = True
            if compared_active_file and matches:
                return candidate
        return None

    def _remove_active_after_quarantine(self) -> None:
        """Remove active material only after a complete quarantine is durable.

        The key is removed first: if a crash happens before the ciphertext unlink,
        the remaining ciphertext still has a missing key and the next recovery pass
        can match it to the completed quarantine instead of creating a duplicate.
        """
        if self.key_path.exists():
            os.unlink(self.key_path)
            _fsync_directory(self.secrets_dir)
        if self.store_path.exists():
            os.unlink(self.store_path)
            _fsync_directory(self.secrets_dir)

    def _quarantine_unreadable_locked(self) -> TokenStoreRecovery | None:
        """Copy unreadable encrypted material aside while holding the store lock.

        Recovery must never silently discard potentially decryptable ciphertext or
        key material. A stable pending directory is filled with byte-for-byte copies
        first; every copied file and the secret-free manifest are fsynced before the
        pending directory is atomically renamed into quarantine. Only then are the
        active files unlinked. A crash before the rename leaves active material in
        place, while a crash after it is retried by matching the completed copies
        instead of creating duplicate quarantines.
        """
        reason = self._unreadable_reason()
        if reason is None:
            return None

        self.secrets_dir.mkdir(parents=True, exist_ok=True)
        quarantine_root = self.secrets_dir / "quarantine"
        quarantine_root.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            os.chmod(quarantine_root, 0o700)
        _fsync_directory(self.secrets_dir)

        completed = self._matching_completed_quarantine(quarantine_root)
        if completed is not None:
            self._remove_active_after_quarantine()
            return TokenStoreRecovery(
                quarantine_dir=completed,
                store_preserved=(completed / self.store_path.name).is_file(),
                key_preserved=(completed / self.key_path.name).is_file(),
                reason=reason,
            )

        pending_dir = quarantine_root / _PENDING_QUARANTINE_DIR
        pending_dir.mkdir(mode=0o700, exist_ok=True)
        if sys.platform != "win32":
            os.chmod(pending_dir, 0o700)
        _fsync_directory(quarantine_root)

        store_preserved = self.store_path.exists()
        key_preserved = self.key_path.exists()
        if store_preserved:
            _copy_file_atomically(self.store_path, pending_dir / self.store_path.name)
        if key_preserved:
            _copy_file_atomically(self.key_path, pending_dir / self.key_path.name)

        manifest = {
            "version": 1,
            "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "reason": reason,
            "store_preserved": store_preserved,
            "key_preserved": key_preserved,
            "note": (
                "Encrypted token-store material quarantined for owner recovery; "
                "no plaintext tokens are stored in this manifest."
            ),
        }
        _write_bytes_atomically(
            pending_dir / "recovery.json",
            (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        )

        quarantine_dir: Path | None = None
        for _ in range(100):
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            candidate = quarantine_root / f"token-store-{stamp}-{secrets.token_hex(4)}"
            if not candidate.exists():
                quarantine_dir = candidate
                break
        if quarantine_dir is None:
            raise TokenStoreError("could not allocate a unique token quarantine directory")

        os.replace(pending_dir, quarantine_dir)
        _fsync_directory(quarantine_root)
        self._remove_active_after_quarantine()
        return TokenStoreRecovery(
            quarantine_dir=quarantine_dir,
            store_preserved=store_preserved,
            key_preserved=key_preserved,
            reason=reason,
        )

    def quarantine_unreadable(self) -> TokenStoreRecovery | None:
        """Quarantine a proven-unreadable encrypted store, or return ``None``.

        Read-only token loads never mutate the store. Operators and callers that
        need recovery can invoke this explicitly, while token mutations use it
        internally before writing replacement credentials.
        """
        with self.locked():
            return self._quarantine_unreadable_locked()

    def _read_for_update(self) -> tuple[Fernet, dict[str, Any]]:
        """Read the monolithic payload for a mutation, recovering if impossible."""
        try:
            fernet = self._fernet()
            return fernet, self._read_store(fernet)
        except TokenStoreError:
            recovery = self._quarantine_unreadable_locked()
            if recovery is None:
                raise
        fernet = self._fernet()
        return fernet, self._read_store(fernet)

    def _read_store(self, fernet: Fernet) -> dict[str, Any]:
        if not self.store_path.is_file():
            return {}
        blob = self.store_path.read_bytes().strip()
        if not blob:
            raise TokenStoreError("platform token store is empty or incomplete")
        try:
            plaintext = fernet.decrypt(blob)
        except InvalidToken as exc:
            raise TokenStoreError(
                "platform token store cannot be decrypted: the blob is corrupt "
                "or was written with a different key"
            ) from exc
        try:
            payload = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TokenStoreError("platform token store is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise TokenStoreError("platform token store payload must be an object")
        return payload

    def _write_store(self, fernet: Fernet, payload: dict[str, Any]) -> None:
        self.secrets_dir.mkdir(parents=True, exist_ok=True)
        blob = fernet.encrypt(json.dumps(payload).encode("utf-8"))
        fd, temp_name = tempfile.mkstemp(
            dir=self.secrets_dir, prefix="platform-tokens-", suffix=".json"
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(blob)
            os.replace(temp_name, self.store_path)
        except BaseException:
            Path(temp_name).unlink(missing_ok=True)
            raise

    def store(self, token_ref: str, token: TokenSet) -> None:
        if not token.access_token.strip():
            raise TokenStoreError("access token material is empty")
        with self.locked():
            fernet, payload = self._read_for_update()
            payload[token_ref] = serialize_token(token)
            self._write_store(fernet, payload)

    def load(self, token_ref: str) -> TokenSet | None:
        with self.locked():
            if not self.store_path.is_file():
                return None
            fernet = self._fernet()
            payload = self._read_store(fernet)
            entry = payload.get(token_ref)
            if entry is None:
                return None
            if not isinstance(entry, dict):
                raise TokenStoreError(f"token entry {token_ref!r} is malformed")
            try:
                token = deserialize_token(entry)
            except (TypeError, ValueError, ValidationError):
                # Validation errors can echo the decrypted input object. Keep
                # token material out of logs and persisted exception chains.
                raise TokenStoreError(f"token entry {token_ref!r} is malformed") from None
            if not token.access_token.strip():
                raise TokenStoreError(f"token entry {token_ref!r} is malformed")
            return token

    def delete(self, token_ref: str) -> None:
        with self.locked():
            fernet, payload = self._read_for_update()
            if token_ref in payload:
                del payload[token_ref]
                self._write_store(fernet, payload)

    def prune_except(self, keep_refs: set[str]) -> int:
        """Remove unreferenced token entries and return how many were removed."""
        with self.locked():
            fernet = self._fernet()
            payload = self._read_store(fernet)
            stale_refs = [token_ref for token_ref in payload if token_ref not in keep_refs]
            if not stale_refs:
                return 0
            for token_ref in stale_refs:
                del payload[token_ref]
            self._write_store(fernet, payload)
            return len(stale_refs)

    def new_token_ref(self) -> str:
        return secrets.token_hex(16)


def pkce_verifier() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
