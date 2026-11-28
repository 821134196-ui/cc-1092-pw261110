"""Account-quota aware shared-block (deduplicated / reflink-style) store.

Two synthetic accounts own files.  A file has a *logical* size and is made of
contiguous extents; each extent references a physical block.  A block is owned
by exactly one account, may be referenced by several, and is charged in full
to its owner.  The two quota dimensions are tracked separately:

* logical quota  -- sum of file sizes the account can see
* physical quota -- bytes of owned space actually occupied by the account

Clones are allowed to start out sharing the source's blocks (no initial copy).
Sharing can be broken lazily: a shared write may *defer* its private copy,
recording a pending entry until it is materialised.  Ownership of real space
can migrate between accounts -- when the last reference from a block's owner
disappears, the block (and its charge) is handed over to another sharer, which
can fail on that account's physical quota.

Every mutating operation is transactional: a failed operation leaves no
half-applied reference, no leaked block, and no partially charged bytes.  A
failpoint can abort an operation at any step to exercise this.
"""

from .model import (
    BLOCK_SIZE,
    CLONE_COPY,
    CLONE_SHARE,
    OWNER_LEAST_USED,
    OWNER_LEXICOGRAPHIC,
    InvariantError,
    Pending,
    QuotaExceeded,
    StoreError,
    block_id_of,
)
from .store import Store

__all__ = [
    "BLOCK_SIZE",
    "CLONE_COPY",
    "CLONE_SHARE",
    "OWNER_LEAST_USED",
    "OWNER_LEXICOGRAPHIC",
    "InvariantError",
    "Pending",
    "QuotaExceeded",
    "StoreError",
    "block_id_of",
    "Store",
]
