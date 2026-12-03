"""Named credentials and project grants for a private workspace."""
import hashlib
import hmac
from dataclasses import dataclass

from .boardlib import BoardError
from .team import handle


def digest(token):
    return hashlib.sha256(token.encode()).digest()


@dataclass(frozen=True)
class Principal:
    worker: str
    kind: str
    projects: dict

    def permits(self, project, write=False):
        grant = self.projects.get(project, self.projects.get("*"))
        return grant == "write" or (grant == "read" and not write)

    @property
    def workspace_admin(self):
        return self.projects.get("*") == "write" and all(g == "write" for g in self.projects.values())


class Access:
    def __init__(self, entries):
        self.credentials = {}
        if not isinstance(entries, dict) or not entries:
            raise BoardError("Access configuration must map worker handles to credentials")
        for worker, settings in entries.items():
            name = handle(worker)
            if name != worker or not isinstance(settings, dict):
                raise BoardError("Invalid access credential")
            token, kind, grants = settings.get("token"), settings.get("kind"), settings.get("projects")
            if not isinstance(token, str) or len(token) < 32 or not token.isascii() or not all(
                c.isalnum() or c in "-_" for c in token
            ):
                raise BoardError("Access tokens must have at least 32 URL-safe characters")
            if kind not in ("human", "agent") or not isinstance(grants, dict) or any(
                grant not in ("read", "write") for grant in grants.values()
            ):
                raise BoardError("Each credential needs a kind (human or agent) and project grants (read or write)")
            hashed = digest(token)
            if hashed in self.credentials:
                raise BoardError("Each access token must be unique")
            self.credentials[hashed] = Principal(name, kind, grants.copy())

    def authenticate(self, token):
        if not token:
            return None
        offered = digest(token)
        return next((principal for key, principal in self.credentials.items()
                     if hmac.compare_digest(key, offered)), None)
