"""Optional durable token cache, bound to the deployment's original login."""

import hashlib
import logging
import os
import stat
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)


def valid_token(token: object) -> bool:
    return (
        isinstance(token, str)
        and bool(token)
        and token.isascii()
        and token.isprintable()
        and " " not in token
    )


class TokenCache:
    _MAGIC = b"monarch-session-v1\n"

    def __init__(self, path: str, email: str, seed: str):
        if os.name != "posix":
            raise RuntimeError("Private Monarch token cache requires POSIX permissions")
        self.path = Path(path)
        self.email = email
        # A change to the injected token or account invalidates the cached token.
        self.binding = hashlib.sha256(f"{email}\0{seed}".encode()).hexdigest()

    @staticmethod
    def _require_private(path: Path, *, directory: bool = False) -> None:
        info = path.lstat()
        expected = stat.S_ISDIR if directory else stat.S_ISREG
        if not expected(info.st_mode) or (
            os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077)
        ):
            raise PermissionError("Unsafe Monarch cache path")

    def _read(self) -> bytes:
        self._require_private(self.path, directory=False)
        with self.path.open("rb") as stream:
            if stream.readline(len(self._MAGIC)) != self._MAGIC:
                raise PermissionError("Not a managed Monarch cache")
            return stream.read()

    def load(self, fallback: str) -> str:
        try:
            self._require_private(self.path.parent, directory=True)
            binding, token = self._read().decode("ascii").split("\n", 1)
            if binding == self.binding and valid_token(token):
                return token
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            log.warning("monarch.cache_unreadable")
        return fallback

    def save(self, token: str) -> None:
        if not valid_token(token):
            raise ValueError("Invalid Monarch token")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._require_private(self.path.parent, directory=True)
        try:
            self._read()
        except FileNotFoundError:
            pass
        tmp = tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False)
        try:
            with tmp:
                tmp.write(self._MAGIC)
                tmp.write(f"{self.binding}\n{token}".encode("ascii"))
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, self.path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
