"""Simulator store: accounting and transactional operations.

Design notes
------------

Accounting
    Each account tracks ``logical_used`` (sum of file sizes) and
    ``physical_used`` (bytes of blocks it owns).  A block is charged in full to
    its owner no matter how many accounts reference it; other sharers pay
    nothing for it.  This is why "share first" clones are free to create and
    why a deletion can *increase* a third account's physical usage: dropping
    the last reference from the old owner hands the block over to another
    sharer, who must now pay for it (and may not have room).

Ownership handover
    When the current owner's last reference disappears the block is not freed
    if other accounts still reference it.  Instead ownership passes to one of
    the remaining sharers, chosen by ``owner_policy``:
    ``lexicographic`` picks the smallest account name, ``least_used`` picks the
    sharer with the smallest physical usage (ties broken by name).  The new
    owner is charged the block.  If it lacks physical quota the whole operation
    is rejected, so a deletion can fail purely because of the handover.

    A handover is a real transfer, not a re-clone: the block identity and all
    of its references survive.  Each block counts its ``transfers``.

Lazy copies
    A shared write on a "share first" clone may defer the copy: the entry is
    replaced by :class:`~dedup_quota.model.Pending` and nothing is allocated.
    The copy is realised by :meth:`Store.flush` or automatically by a later
    write/truncate that needs concrete bytes.  Until then the old block is
    still referenced and still charged to whoever owns it.

Transactions
    Every mutating op snapshots the whole bookkeeping at entry and restores it
    verbatim on any exception, including a :class:`FailureInjected` raised by a
    failpoint after partial work.  Quota checks are performed against the
    in-flight balances, so a rejected op charges nothing.  This is what makes
    "a failed operation leaves no half reference" hold: the store is either
    fully before or fully after the op, never in between.
"""

from __future__ import annotations

from typing import Callable

from .model import (
    BLOCK_SIZE,
    CLONE_COPY,
    CLONE_SHARE,
    FREE,
    LIVE,
    OWNER_LEAST_USED,
    OWNER_LEXICOGRAPHIC,
    Account,
    Block,
    File,
    InvariantError,
    Pending,
    QuotaExceeded,
    StoreError,
    block_id_of,
)

# A failpoint receives a short label describing where in the operation it is
# being consulted.  It may raise (typically FailureInjected) to abort.
Failpoint = Callable[[str], None]


def _noop_failpoint(_label: str) -> None:
    return None


class Store:
    def __init__(self, owner_policy: str = OWNER_LEXICOGRAPHIC,
                 failpoint: Failpoint | None = None) -> None:
        if owner_policy not in (OWNER_LEXICOGRAPHIC, OWNER_LEAST_USED):
            raise StoreError(f"unknown owner policy {owner_policy!r}")
        self._accounts: dict[str, Account] = {}
        self._blocks: dict[int, Block] = {}
        self._files: dict[str, File] = {}
        self._next_id = 1
        self.owner_policy = owner_policy
        self.failpoint: Failpoint = failpoint or _noop_failpoint
        self.op_count = 0
        self._op_name = ""

    # ------------------------------------------------------------------ setup
    def add_account(self, name: str, logical_quota: int, physical_quota: int) -> Account:
        if name in self._accounts:
            raise StoreError(f"account {name!r} already exists")
        if logical_quota < 0 or physical_quota < 0:
            raise StoreError("quotas must be non-negative")
        acc = Account(name, logical_quota, physical_quota)
        self._accounts[name] = acc
        return acc

    def account(self, name: str) -> Account:
        try:
            return self._accounts[name]
        except KeyError:
            raise StoreError(f"unknown account {name!r}") from None

    def accounts(self) -> list[str]:
        return sorted(self._accounts)

    def file(self, path: str) -> File:
        try:
            return self._files[path]
        except KeyError:
            raise StoreError(f"unknown file {path!r}") from None

    def files(self) -> list[str]:
        return sorted(self._files)

    def block(self, block_id: int) -> Block:
        try:
            return self._blocks[block_id]
        except KeyError:
            raise StoreError(f"unknown block {block_id}") from None

    def live_blocks(self) -> list[int]:
        return sorted(b for b, blk in self._blocks.items() if blk.state == LIVE)

    # -------------------------------------------------------------- queries
    def group_shared_by(self, block_id: int) -> set[str]:
        """Accounts currently referencing ``block_id``."""
        return set(self.block(block_id).refs)

    def pending_files(self) -> list[str]:
        return [p for p, f in sorted(self._files.items()) if f.pending_blocks]

    def total_physical(self) -> int:
        return sum(
            BLOCK_SIZE for b in self._blocks.values() if b.state == LIVE
        )

    def dedup_saving(self) -> int:
        """Bytes not physically duplicated thanks to sharing."""
        return sum(
            (b.rc - 1) * BLOCK_SIZE
            for b in self._blocks.values()
            if b.state == LIVE and b.rc > 1
        )

    def pending_bytes(self) -> int:
        return sum(f.pending_blocks for f in self._files.values()) * BLOCK_SIZE

    def describe(self) -> str:
        lines = ["accounts:"]
        for name in self.accounts():
            a = self._accounts[name]
            lines.append(
                f"  {name}: logical {a.logical_used}/{a.logical_quota} "
                f"physical {a.physical_used}/{a.physical_quota}"
            )
        lines.append("files:")
        for path in self.files():
            f = self._files[path]
            entries = [
                f"pending({e.source})" if isinstance(e, Pending) else str(e)
                for e in f.entries
            ]
            lines.append(f"  {path} [{f.account}] {entries}")
        lines.append("blocks:")
        for bid in self.live_blocks():
            b = self._blocks[bid]
            lines.append(
                f"  #{bid} owner={b.owner} rc={b.rc} "
                f"refs={dict(sorted(b.refs.items()))} transfers={b.transfers}"
            )
        return "\n".join(lines)

    # --------------------------------------------------------------- checks
    def check(self) -> None:
        """Verify every accounting invariant.  Raises InvariantError."""
        phys = {name: 0 for name in self._accounts}
        logi = {name: 0 for name in self._accounts}
        expected: dict[str, dict[int, int]] = {name: {} for name in self._accounts}
        for path, f in self._files.items():
            logi[f.account] += f.size_bytes
            self._check_file_refs(path, f)
            per = expected.setdefault(f.account, {})
            for e in f.entries:
                bid = block_id_of(e)
                per[bid] = per.get(bid, 0) + 1
        for bid, b in self._blocks.items():
            self._check_block(bid, b)
            if b.state == LIVE:
                phys[b.owner] += BLOCK_SIZE
        for account, per in expected.items():
            for bid, n in per.items():
                blk = self._blocks[bid]
                if blk.refs.get(account, 0) != n:
                    raise InvariantError(
                        f"{account}: block {bid} refs {blk.refs.get(account, 0)}"
                        f" != files use {n}")
        for bid, b in self._blocks.items():
            if b.state != LIVE:
                continue
            for account, n in b.refs.items():
                if expected.get(account, {}).get(bid, 0) != n:
                    raise InvariantError(
                        f"block {bid}: refs[{account}]={n} but files use "
                        f"{expected.get(account, {}).get(bid, 0)}")
        for name, a in self._accounts.items():
            if a.logical_used != logi[name]:
                raise InvariantError(
                    f"{name}: logical_used {a.logical_used} != recomputed {logi[name]}")
            if a.physical_used != phys[name]:
                raise InvariantError(
                    f"{name}: physical_used {a.physical_used} != recomputed {phys[name]}")
            if a.logical_used > a.logical_quota:
                raise InvariantError(f"{name}: logical over quota")
            if a.physical_used > a.physical_quota:
                raise InvariantError(f"{name}: physical over quota")

    def _check_file_refs(self, path: str, f: File) -> None:
        for e in f.entries:
            bid = block_id_of(e)
            b = self._blocks.get(bid)
            if b is None or b.state != LIVE:
                raise InvariantError(f"{path}: references dead block {bid}")

    def _check_block(self, bid: int, b: Block) -> None:
        if b.state != LIVE:
            if b.owner is not None or b.rc != 0 or b.refs:
                raise InvariantError(f"free block {bid} still charged")
            return
        if b.rc != sum(b.refs.values()):
            raise InvariantError(
                f"block {bid}: rc {b.rc} != sum(refs) {sum(b.refs.values())}")
        if b.rc <= 0:
            raise InvariantError(f"live block {bid} has no references")
        if b.owner is None:
            raise InvariantError(f"live block {bid} has no owner")
        if b.refs.get(b.owner, 0) <= 0:
            raise InvariantError(f"block {bid}: owner {b.owner} holds no reference")
        if b.transfers < 0:
            raise InvariantError(f"block {bid}: negative transfer count")

    # ------------------------------------------------------------ primitives
    def _alloc_block(self, owner: str) -> Block:
        bid = self._next_id
        self._next_id += 1
        blk = Block(bid, owner, LIVE, 0, {})
        self._blocks[bid] = blk
        return blk

    def _charge_physical(self, account: str, delta: int) -> None:
        a = self.account(account)
        new = a.physical_used + delta
        if new < 0:
            raise InvariantError(f"{account}: physical balance would go negative")
        if new > a.physical_quota:
            raise QuotaExceeded(account, "physical", new, a.physical_quota)
        a.physical_used = new

    def _charge_logical(self, account: str, delta: int) -> None:
        a = self.account(account)
        new = a.logical_used + delta
        if new < 0:
            raise InvariantError(f"{account}: logical balance would go negative")
        if new > a.logical_quota:
            raise QuotaExceeded(account, "logical", new, a.logical_quota)
        a.logical_used = new

    @staticmethod
    def _ref_add(blk: Block, account: str, n: int = 1) -> None:
        blk.refs[account] = blk.refs.get(account, 0) + n
        blk.rc += n

    @staticmethod
    def _ref_remove(blk: Block, account: str, n: int = 1) -> None:
        have = blk.refs.get(account, 0)
        if have < n:
            raise InvariantError(
                f"block {blk.id}: dropping {n} refs of {account} (has {have})")
        blk.refs[account] = have - n
        blk.rc -= n
        if blk.refs[account] == 0:
            del blk.refs[account]

    def _choose_heir(self, blk: Block, exclude: str) -> str:
        candidates = [a for a in blk.refs if a != exclude and blk.refs[a] > 0]
        if not candidates:
            raise InvariantError(f"block {blk.id}: live but no heir")
        if self.owner_policy == OWNER_LEXICOGRAPHIC:
            return min(candidates)
        return min(candidates, key=lambda a: (self._accounts[a].physical_used, a))

    def _release(self, blk: Block, account: str, n: int = 1) -> None:
        """Drop ``n`` references of ``account`` from ``blk``.

        Frees the block if that was the last reference.  If the account was the
        owner and no longer references the block at all while other sharers
        remain, ownership migrates to an heir who is charged for the block (may
        raise QuotaExceeded; the caller's snapshot handling undoes everything).
        A still-referencing owner keeps ownership -- losing one of several
        references is not an ownership change.
        """
        self._ref_remove(blk, account, n)
        if blk.rc == 0:
            self._free(blk)
            return
        if blk.owner == account and blk.refs.get(account, 0) == 0:
            heir = self._choose_heir(blk, exclude=account)
            self._charge_physical(heir, BLOCK_SIZE)
            self._charge_physical(account, -BLOCK_SIZE)
            blk.owner = heir
            blk.transfers += 1

    def _free(self, blk: Block) -> None:
        if blk.owner is not None:
            self._charge_physical(blk.owner, -BLOCK_SIZE)
        blk.owner = None
        blk.state = FREE
        blk.refs.clear()
        blk.rc = 0
        # Drop the record outright: a freed block is neither live nor charged,
        # and keeping it around would slowly leak the simulator's bookkeeping.
        self._blocks.pop(blk.id, None)

    # ------------------------------------------------------------ snapshots
    def _snapshot_store(self) -> dict:
        return {
            "accounts": {n: a.copy() for n, a in self._accounts.items()},
            "blocks": {b: blk.copy() for b, blk in self._blocks.items()},
            "files": {p: f.copy() for p, f in self._files.items()},
            "next_id": self._next_id,
        }

    def _restore_store(self, snap: dict) -> None:
        self._accounts = {n: a.copy() for n, a in snap["accounts"].items()}
        self._blocks = {b: blk.copy() for b, blk in snap["blocks"].items()}
        self._files = {p: f.copy() for p, f in snap["files"].items()}
        self._next_id = snap["next_id"]

    # ---------------------------------------------------------------- ops
    def create(self, path: str, account: str, size_blocks: int) -> None:
        """Create a file of ``size_blocks`` fresh private blocks."""
        if path in self._files:
            raise StoreError(f"file {path!r} already exists")
        if size_blocks < 0:
            raise StoreError("size must be non-negative")
        self.account(account)
        snapshot = self._snapshot_store()
        try:
            self._charge_logical(account, size_blocks * BLOCK_SIZE)
            entries: list[int] = []
            for i in range(size_blocks):
                self.failpoint(f"create:{i}")
                blk = self._alloc_block(account)
                self._charge_physical(account, BLOCK_SIZE)
                self._ref_add(blk, account)
                entries.append(blk.id)
            self._files[path] = File(path, account, entries)
            self.failpoint("create:done")
        except BaseException:
            self._restore_store(snapshot)
            raise

    def clone(self, src: str, dst: str, strategy: str = CLONE_SHARE,
              account: str | None = None) -> None:
        """Clone ``src`` to ``dst``.

        ``CLONE_COPY`` makes the destination own a fresh block per extent.
        ``CLONE_SHARE`` only adds references to the source's blocks; it
        allocates no physical space.  The logical size is charged either way.
        """
        if strategy not in (CLONE_COPY, CLONE_SHARE):
            raise StoreError(f"unknown clone strategy {strategy!r}")
        if dst in self._files:
            raise StoreError(f"file {dst!r} already exists")
        source = self.file(src)
        target = account or source.account
        self.account(target)
        snapshot = self._snapshot_store()
        try:
            self._charge_logical(target, source.size_bytes)
            entries: list[int] = []
            for i, e in enumerate(source.entries):
                self.failpoint(f"clone:{i}")
                if strategy == CLONE_COPY:
                    blk = self._alloc_block(target)
                    self._charge_physical(target, BLOCK_SIZE)
                    self._ref_add(blk, target)
                else:
                    blk = self._blocks[block_id_of(e)]
                    self._ref_add(blk, target)
                entries.append(blk.id)
            self._files[dst] = File(dst, target, entries)
            self.failpoint("clone:done")
        except BaseException:
            self._restore_store(snapshot)
            raise

    def write(self, path: str, index: int, lazy: bool = False) -> None:
        """Copy-on-write one extent of ``path``.

        An extent backed by a block this file is the *only* referencer of is
        written in place (no allocation).  Any *shared* block -- even one the
        file's account owns -- must be broken first: the writer takes a private
        copy and gives up its reference.  If the writer was the owner and it
        held the block's only other reference, that release hands ownership
        (and the physical charge) to a remaining sharer, which can fail on that
        account's quota.  With ``lazy=True`` the copy is deferred (a
        :class:`Pending` entry) and nothing is charged until materialised.
        """
        f = self.file(path)
        if not 0 <= index < len(f.entries):
            raise StoreError(f"{path}: extent index {index} out of range")
        account = f.account
        snapshot = self._snapshot_store()
        try:
            self.failpoint("write:begin")
            entry = f.entries[index]
            if isinstance(entry, Pending):
                self._materialise(f, index, account)
                self.failpoint("write:materialised")
            else:
                blk = self._blocks[entry]
                if blk.rc == 1:
                    # sole reference: in-place write, nothing to copy
                    self.failpoint("write:private")
                elif lazy:
                    f.entries[index] = Pending(entry)
                    self.failpoint("write:pending")
                else:
                    self._copy_in(f, index, blk, account)
                    self.failpoint("write:copied")
            self.failpoint("write:done")
        except BaseException:
            self._restore_store(snapshot)
            raise

    def _copy_in(self, f: File, index: int, blk: Block, account: str) -> None:
        self._charge_physical(account, BLOCK_SIZE)
        new = self._alloc_block(account)
        self._ref_add(new, account)
        f.entries[index] = new.id
        self._release(blk, account, 1)

    def _materialise(self, f: File, index: int, account: str) -> None:
        entry = f.entries[index]
        assert isinstance(entry, Pending)
        blk = self._blocks[entry.source]
        if blk.rc == 1:
            # the pending source's only reference is right here and its owner
            # must be us: nothing to copy, just drop the flag
            f.entries[index] = blk.id
            return
        self._copy_in(f, index, blk, account)

    def flush(self, path: str | None = None) -> None:
        """Realise every pending copy in ``path`` (or in all files).

        The whole flush is one transaction: if any copy is refused (typ. the
        account's physical quota), every copy already made during the call is
        rolled back and every pending entry stays pending.
        """
        paths = [path] if path is not None else \
            [p for p in self.files() if self._files[p].pending_blocks]
        snapshot = self._snapshot_store()
        try:
            self.failpoint("flush:begin")
            for p in paths:
                f = self.file(p)
                for i in range(len(f.entries)):
                    if isinstance(f.entries[i], Pending):
                        self.failpoint(f"flush:{p}:{i}")
                        self.write(p, i)
            self.failpoint("flush:done")
        except BaseException:
            self._restore_store(snapshot)
            raise

    def truncate(self, path: str, new_blocks: int) -> None:
        """Grow or shrink ``path`` to ``new_blocks`` extents.

        Growth appends private blocks.  Shrinking releases tail references; a
        released block whose owner leaves can transfer to another sharer, whose
        physical quota may reject the whole truncate.
        """
        f = self.file(path)
        if new_blocks < 0:
            raise StoreError("size must be non-negative")
        account = f.account
        snapshot = self._snapshot_store()
        try:
            delta = new_blocks - len(f.entries)
            if delta > 0:
                self._charge_logical(account, delta * BLOCK_SIZE)
                for i in range(delta):
                    self.failpoint(f"truncate-grow:{i}")
                    blk = self._alloc_block(account)
                    self._charge_physical(account, BLOCK_SIZE)
                    self._ref_add(blk, account)
                    f.entries.append(blk.id)
            elif delta < 0:
                self._charge_logical(account, delta * BLOCK_SIZE)
                for i in range(-delta):
                    self.failpoint(f"truncate-shrink:{i}")
                    entry = f.entries.pop()
                    blk = self._blocks[block_id_of(entry)]
                    self._release(blk, account, 1)
            self.failpoint("truncate:done")
        except BaseException:
            self._restore_store(snapshot)
            raise

    def remove(self, path: str) -> None:
        """Delete ``path``, releasing all its references.

        Deleting can transfer ownership of shared blocks to other accounts, and
        that transfer can fail on the heir's physical quota; the delete is then
        rolled back whole.
        """
        f = self.file(path)
        snapshot = self._snapshot_store()
        try:
            self._charge_logical(f.account, -f.size_bytes)
            for i in range(len(f.entries) - 1, -1, -1):
                self.failpoint(f"remove:{i}")
                entry = f.entries.pop()
                blk = self._blocks[block_id_of(entry)]
                self._release(blk, f.account, 1)
            del self._files[path]
            self.failpoint("remove:done")
        except BaseException:
            self._restore_store(snapshot)
            raise

    def handover(self, path: str, index: int, new_owner: str) -> None:
        """Explicitly transfer ownership of the block at ``path[index]`` to
        ``new_owner``, who must already reference it.

        This moves the physical charge while every reference stays put -- how a
        scenario deliberately reshuffles which account pays for shared space.
        """
        self.account(new_owner)
        f = self.file(path)
        if not 0 <= index < len(f.entries):
            raise StoreError(f"{path}: extent index {index} out of range")
        blk = self._blocks[block_id_of(f.entries[index])]
        if blk.owner == new_owner:
            raise StoreError(f"{path}: block {blk.id} already owned by {new_owner}")
        if blk.refs.get(new_owner, 0) <= 0:
            raise StoreError(
                f"{path}: {new_owner} does not reference block {blk.id}")
        snapshot = self._snapshot_store()
        try:
            self.failpoint("handover:begin")
            old = blk.owner
            self._charge_physical(new_owner, BLOCK_SIZE)
            self._charge_physical(old, -BLOCK_SIZE)
            blk.owner = new_owner
            blk.transfers += 1
            self.failpoint("handover:done")
        except BaseException:
            self._restore_store(snapshot)
            raise

    def run(self, op: str, *args, **kwargs):
        """Run one named operation, counting it for scenario traces."""
        if op.startswith("_"):
            raise StoreError(f"unknown operation {op!r}")
        fn = getattr(self, op, None)
        if fn is None or not callable(fn):
            raise StoreError(f"unknown operation {op!r}")
        self.op_count += 1
        self._op_name = op
        return fn(*args, **kwargs)
