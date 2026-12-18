"""Versioned Monarch web session stored in the existing secret and private cache."""

import base64
import json
import re
import time
from dataclasses import dataclass


def cookie_value(value: object) -> bool:
    return isinstance(value, str) and bool(
        re.fullmatch(r"[!#-+\--:<-\[\]-~]{1,8192}", value)
    )


@dataclass(frozen=True, repr=False)
class WebSession:
    session_id: str
    csrf: str
    expires_at: int | None = None

    def __post_init__(self):
        if (
            not cookie_value(self.session_id)
            or not cookie_value(self.csrf)
            or (self.expires_at is not None and type(self.expires_at) is not int)
        ):
            raise ValueError("Invalid Monarch session")

    @property
    def expired(self) -> bool:
        return self.expires_at is not None and self.expires_at <= time.time()

    def headers(self) -> dict[str, str]:
        return {
            "cookie": f"session_id={self.session_id}; csrftoken={self.csrf}",
            "x-csrftoken": self.csrf,
        }

    def encode(self) -> str:
        payload = json.dumps(
            {
                "session_id": self.session_id,
                "csrf": self.csrf,
                "expires_at": self.expires_at,
            },
            separators=(",", ":"),
        )
        return "web-v1." + base64.urlsafe_b64encode(payload.encode()).decode()

    @classmethod
    def decode(cls, raw: str):
        if not raw.startswith("web-v1.") or len(raw) > 32768:
            return None
        try:
            data = json.loads(base64.b64decode(raw[7:], altchars=b"-_", validate=True))
            return cls(data["session_id"], data["csrf"], data["expires_at"])
        except (ValueError, TypeError, KeyError, RecursionError):
            return None
