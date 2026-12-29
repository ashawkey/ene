"""Fixed-lifetime shares, each member bound to a worker conversation generation."""

import asyncio
import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Collection, Literal

ShareMode = Literal["read", "collab"]
SHARE_TTL = 24 * 60 * 60
MAX_SHARES = 256
MAX_SHARE_MEMBERS = 16


@dataclass(frozen=True)
class ShareMember:
    epoch: str
    revoked: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True, repr=False)
class ShareGrant:
    id: str
    mode: ShareMode
    # Never mutate a published snapshot. A smaller grant keeps the surviving
    # member events, credentials and deadline, but not the old snapshot identity.
    members: dict[str, ShareMember]
    singleton_id: str | None  # at issuance, not after pruning a group
    loop: asyncio.AbstractEventLoop
    expires_at: float
    token_digest: bytes
    # Independent credentials: neither the public id nor a browser cookie is
    # an exchange token. Reopening a link does not grow any per-browser state.
    cookie: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    revoked: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def cookie_name(self) -> str:
        return f"ene_share_{self.id}"

    def accepts_token(self, token: object) -> bool:
        return isinstance(token, str) and token.isascii() and hmac.compare_digest(
            self.token_digest, hashlib.sha256(token.encode("ascii")).digest()
        )

    def accepts_cookie(self, cookie: str | None) -> bool:
        return cookie is not None and cookie.isascii() and hmac.compare_digest(self.cookie, cookie)

    def describe(self) -> dict:
        return {
            "id": self.id, "mode": self.mode, "expires_at": self.expires_at,
            "session_ids": list(self.members),
        }


class ShareLimitError(ValueError):
    pass


class ShareStore:
    def __init__(
        self, registry_lock, current_epoch: Callable[[str], str | None], notify_control: Callable[[], None],
    ):
        # Registry publication and revocation are one critical section. Worker
        # reader/poll threads remove grants synchronously; asyncio wakeups are
        # scheduled onto the socket loop, never used as the authority check.
        self._lock = registry_lock
        self._epoch = current_epoch
        self._notify_control = notify_control
        self._grants: dict[str, ShareGrant] = {}
        # Cached, immutable projections for guest requests. A missing status
        # temporarily hides a member without discarding its issued identity.
        self._visible: dict[str, ShareGrant] = {}

    def _drop_locked(self, grant: ShareGrant, ids: Collection[str]) -> ShareGrant | None:
        updated = None
        if len(ids) == len(grant.members):
            del self._grants[grant.id]
            self._visible.pop(grant.id, None)
            grant.loop.call_soon_threadsafe(grant.revoked.set)
        else:
            updated = replace(grant, members={k: v for k, v in grant.members.items() if k not in ids})
            self._grants[grant.id] = updated
        self._notify_control()
        for sid in ids:
            grant.loop.call_soon_threadsafe(grant.members[sid].revoked.set)
        return updated

    def get(self, share_id: str, session_id: str | None = None) -> ShareGrant | None:
        with self._lock:
            grant = self._grants.get(share_id)
            if grant is None:
                return None
            if grant.expires_at <= time.time():
                return self._drop_locked(grant, grant.members)
            epochs = {sid: self._epoch(sid) for sid in grant.members}
            invalid = [sid for sid, member in grant.members.items()
                       if epochs[sid] != "" and epochs[sid] != member.epoch]
            if invalid:
                grant = self._drop_locked(grant, invalid)
                if grant is None:
                    return None
            active = {sid: m for sid, m in grant.members.items() if epochs[sid] == m.epoch}
            previous = self._visible.get(share_id)
            if previous is None or previous.members.keys() != active.keys():
                if previous is not None:
                    # Wake idle sockets now. A recovered member must get a new
                    # watchdog, not reuse the signalled event from suspension.
                    members = dict(grant.members)
                    for sid in (previous.members.keys() & members.keys()) - active.keys():
                        grant.loop.call_soon_threadsafe(members[sid].revoked.set)
                        members[sid] = ShareMember(members[sid].epoch)
                    self._grants[share_id] = grant = replace(grant, members=members)
                self._visible[share_id] = replace(grant, members=active)
                self._notify_control()
            visible = self._visible[share_id]
            # A suspended grant can authenticate its empty control listing,
            # never a member request. Keep the socket alive for recovery.
            if session_id is not None and session_id not in active:
                return None
            return visible

    def prune(self) -> None:
        with self._lock:
            for share_id in list(self._grants):
                self.get(share_id)

    def create(
        self, session_ids: list[str], mode: ShareMode, expected_epochs: dict[str, str] | None = None,
    ) -> tuple[ShareGrant, str]:
        """Bind the validated selection to registry identities before publishing any credentials."""
        with self._lock:
            self.prune()
            members = {}
            for sid in session_ids:
                epoch = self._epoch(sid)
                if expected_epochs is not None and epoch != expected_epochs[sid]:
                    raise ValueError("Session selection changed. Refresh the session list before sharing.")
                if epoch is None:
                    raise KeyError(sid)
                if not epoch:
                    raise ValueError("Session identity is unavailable. Reattach a current worker before sharing.")
                members[sid] = ShareMember(epoch)
            if len(self._grants) >= MAX_SHARES:
                raise ShareLimitError("Share limit reached. Revoke a share before creating another.")
            token = secrets.token_urlsafe(32)
            grant = ShareGrant(
                id=secrets.token_urlsafe(16), mode=mode, members=members,
                singleton_id=session_ids[0] if len(session_ids) == 1 else None,
                loop=asyncio.get_running_loop(), expires_at=time.time() + SHARE_TTL,
                token_digest=hashlib.sha256(token.encode("ascii")).digest(),
            )
            self._grants[grant.id] = self._visible[grant.id] = grant
            return grant, token

    def list(self, session_id: str | None = None) -> list[dict]:
        with self._lock:
            self.prune()
            return [g.describe() for g in self._grants.values()
                    if session_id is None or g.singleton_id == session_id]

    def revoke(self, share_id: str, session_id: str | None = None) -> bool:
        with self._lock:
            self.get(share_id)  # expire or prune confirmed losses, including suspended grants
            grant = self._grants.get(share_id)
            if grant is None or (session_id is not None and grant.singleton_id != session_id):
                return False
            self._drop_locked(grant, grant.members)
            return True

    def observe(self, session_id: str, epoch: str) -> None:
        """A confirmed worker identity rules out all other issued generations."""
        with self._lock:
            for grant in list(self._grants.values()):
                member = grant.members.get(session_id)
                if member is not None and member.epoch != epoch:
                    self._drop_locked(grant, [session_id])

    def clear(self, session_id: str | None = None) -> None:
        with self._lock:
            for grant in list(self._grants.values()):
                if session_id is None:
                    self._drop_locked(grant, grant.members)
                elif session_id in grant.members:
                    self._drop_locked(grant, [session_id])
