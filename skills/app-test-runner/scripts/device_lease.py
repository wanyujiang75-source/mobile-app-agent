#!/usr/bin/env python3
"""Cross-process exclusive leases for devices, test accounts, and WDA builds.

Uses OS-level advisory file locks (`fcntl.flock`) stored in a user-private directory
outside the git repository and plugin cache (`~/.config/mobile-app-agent/locks` by
default, or `$MOBILE_APP_AGENT_LOCK_DIR`).

All multi-resource acquisitions sort resource keys lexicographically before locking
so concurrent multi-device runs cannot deadlock, and roll back every acquired lock
if any resource is already leased by another live process.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from uuid import uuid4


LOCK_KEY_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


class DeviceLeaseError(RuntimeError):
    """Raised when a device, test account, or WDA build resource is already leased."""


def default_lock_dir() -> Path:
    override = os.environ.get("MOBILE_APP_AGENT_LOCK_DIR", "").strip()
    root = Path(override).expanduser() if override else (Path.home() / ".config" / "mobile-app-agent" / "locks")
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def device_resource_key(platform: str, serial: str) -> str:
    return f"device:{platform.strip().lower()}:{serial.strip()}"


def account_resource_key(environment: str, account_id: str) -> str:
    return f"account:{environment.strip().lower()}:{account_id.strip()}"


def wda_build_resource_key(cache_key: str) -> str:
    return f"wda-build:{cache_key.strip()}"


def _lock_path(resource: str, lock_dir: Path | None = None) -> Path:
    base = lock_dir or default_lock_dir()
    base.mkdir(parents=True, exist_ok=True)
    safe = LOCK_KEY_SAFE_RE.sub("_", resource).strip("_") or "resource"
    # Append a short deterministic hash suffix so distinct keys never collide after sanitization.
    import hashlib
    digest = hashlib.sha256(resource.encode("utf-8")).hexdigest()[:12]
    return base / f"{safe[:80]}-{digest}.lock"


def _read_owner_unlocked(path: Path) -> dict | None:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
        if not raw:
            return None
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError):
        return None


def is_resource_locked(resource: str, *, lock_dir: Path | None = None) -> tuple[bool, dict | None]:
    """Non-blocking probe checking whether another process holds `resource`."""
    path = _lock_path(resource, lock_dir=lock_dir)
    if not path.exists():
        return False, None
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True, _read_owner_unlocked(path)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False, None
    finally:
        os.close(fd)


@dataclass
class _HeldLock:
    resource: str
    path: Path
    fd: int


class LeaseGroup:
    """Context manager holding a sorted set of cross-process exclusive leases."""

    def __init__(
        self,
        resources: Iterable[str],
        *,
        command: str,
        owner_id: str = "",
        timeout_s: float = 0.0,
        lock_dir: Path | None = None,
    ):
        normalized = sorted({str(r).strip() for r in resources if str(r).strip()})
        self.resources = normalized
        self.command = command
        self.owner_id = owner_id or f"lease-{uuid4().hex[:16]}"
        self.timeout_s = max(0.0, float(timeout_s))
        self.lock_dir = lock_dir or default_lock_dir()
        self._held: list[_HeldLock] = []

    def acquire(self) -> "LeaseGroup":
        if self._held:
            return self
        deadline = time.monotonic() + self.timeout_s
        try:
            for resource in self.resources:
                path = _lock_path(resource, lock_dir=self.lock_dir)
                fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
                locked = False
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            owner = _read_owner_unlocked(path)
                            os.close(fd)
                            detail = ""
                            if owner:
                                detail = (
                                    f" (held by pid={owner.get('pid')} "
                                    f"cmd={owner.get('command')} owner={owner.get('owner_id')})"
                                )
                            raise DeviceLeaseError(
                                f"resource '{resource}' is already leased by another active task{detail}"
                            )
                        time.sleep(0.05)
                if locked:
                    # Register immediately before metadata writes so any I/O failure still unlocks & closes fd.
                    self._held.append(_HeldLock(resource=resource, path=path, fd=fd))
                    payload = json.dumps(
                        {
                            "resource": resource,
                            "owner_id": self.owner_id,
                            "pid": os.getpid(),
                            "command": self.command,
                            "acquired_at": int(time.time()),
                        },
                        ensure_ascii=False,
                    )
                    os.ftruncate(fd, 0)
                    os.lseek(fd, 0, os.SEEK_SET)
                    os.write(fd, (payload + "\n").encode("utf-8"))
                    os.fsync(fd)
        except Exception:
            self.release()
            raise
        return self

    def release(self) -> None:
        while self._held:
            held = self._held.pop()
            try:
                try:
                    os.ftruncate(held.fd, 0)
                except OSError:
                    pass
                fcntl.flock(held.fd, fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                try:
                    os.close(held.fd)
                except OSError:
                    pass

    def __enter__(self) -> "LeaseGroup":
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def acquire_leases(
    resources: Iterable[str],
    *,
    command: str,
    owner_id: str = "",
    timeout_s: float = 0.0,
    lock_dir: Path | None = None,
) -> LeaseGroup:
    return LeaseGroup(
        resources,
        command=command,
        owner_id=owner_id,
        timeout_s=timeout_s,
        lock_dir=lock_dir,
    )
