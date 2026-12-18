"""Optional durable token cache, bound to the deployment's original login."""

import hashlib
import logging
import os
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
    def __init__(self, path: str, email: str, seed: str):
        self.path = Path(path)
        self.email = email
        # A change to the injected token or account invalidates the cached token.
        self.binding = hashlib.sha256(f"{email}\0{seed}".encode()).hexdigest()

    def load(self, fallback: str) -> str:
        try:
            binding, token = self.path.read_text(encoding="ascii").split("\n", 1)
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
        tmp = tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False)
        try:
            with tmp:
                tmp.write(f"{self.binding}\n{token}".encode("ascii"))
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, self.path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
