"""Data model for the account-quota shared-block store.

Everything is expressed in fixed-size blocks.  A *file* is an ordered list of
block entries; an entry is either

* an ``int`` -- a live block id, or
* a :class:`Pending` -- the file still references ``Pending.source`` (so the
  block stays alive and charged to its owner) but a copy-on-write of that
  block has been deferred.  The private copy is allocated later by ``flush``.

A block is owned by exactly one account and may be referenced by several
accounts at once (one reference per file block entry).  The owner pays for the
physical block; sharers pay nothing while the block is shared.  Ownership can
later migrate between accounts -- see ``Store._release`` and
``Store.handover``.
"""

from __future__ import annotations

from dataclasses import dataclass, field

BLOCK_SIZE = 4096

# Block life cycle.
LIVE = "live"
FREE = "free"

# Clone strategies.
CLONE_COPY = "copy"    # always copy: a clone owns private blocks immediately
CLONE_SHARE = "share"  # share first: a clone references the source's blocks

# Who inherits a block when the current owner drops its last reference.
OWNER_LEXICOGRAPHIC = "lexicographic"
OWNER_LEAST_USED = "least_used"


class StoreError(Exception):
    """A rejected operation (bad arguments, unknown path, ...)."""


class QuotaExceeded(StoreError):
    """An account would exceed one of its two quotas."""

    def __init__(self, account: str, kind: str, used: int, quota: int) -> None:
        self.account = account
        self.kind = kind          # "logical" | "physical"
        self.used = used
        self.quota = quota
        super().__init__(
            f"account {account!r}: {kind} quota exceeded "
            f"({used} > {quota} bytes)"
        )


class InvariantError(AssertionError):
    """The store reached a state that violates its accounting invariants."""


class FailureInjected(RuntimeError):
    """Raised by a failpoint to simulate a crash in the middle of an op."""


@dataclass
class Account:
    name: str
    logical_quota: int
    physical_quota: int
    logical_used: int = 0
    physical_used: int = 0

    def copy(self) -> "Account":
        return Account(
            self.name,
            self.logical_quota,
            self.physical_quota,
            self.logical_used,
            self.physical_used,
        )


@dataclass
class Block:
    id: int
    owner: str | None
    state: str
    rc: int
    refs: dict[str, int] = field(default_factory=dict)
    transfers: int = 0  # how often ownership migrated

    def copy(self) -> "Block":
        return Block(self.id, self.owner, self.state, self.rc, dict(self.refs), self.transfers)


@dataclass(frozen=True)
class Pending:
    """A deferred copy-on-write of ``source``.

    While pending, the file keeps its reference to ``source``; no private
    block exists and no extra physical space is charged.  ``flush`` performs
    the actual copy.
    """

    source: int


BlockEntry = int | Pending


@dataclass
class File:
    path: str
    account: str
    entries: list[BlockEntry] = field(default_factory=list)

    @property
    def size_blocks(self) -> int:
        return len(self.entries)

    @property
    def size_bytes(self) -> int:
        return len(self.entries) * BLOCK_SIZE

    @property
    def pending_blocks(self) -> int:
        return sum(1 for e in self.entries if isinstance(e, Pending))

    def copy(self) -> "File":
        return File(self.path, self.account, list(self.entries))


def block_id_of(entry: BlockEntry) -> int:
    """The live block an entry currently keeps alive (pending or not)."""
    return entry.source if isinstance(entry, Pending) else entry


def describe_entry(entry: BlockEntry) -> str:
    if isinstance(entry, Pending):
        return f"pending({entry.source})"
    return str(entry)
