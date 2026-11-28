"""Cross-account sharing, lazy copies, ownership migration, interleavings."""

import pytest

from dedup_quota import (
    BLOCK_SIZE as B,
    CLONE_SHARE,
    OWNER_LEAST_USED,
    OWNER_LEXICOGRAPHIC,
    Pending,
    QuotaExceeded,
    Store,
    StoreError,
)


def make_store(policy=OWNER_LEXICOGRAPHIC, alice=(64 * B, 64 * B),
               bob=(64 * B, 64 * B), carol=(64 * B, 64 * B)):
    s = Store(owner_policy=policy)
    s.add_account("alice", *alice)
    s.add_account("bob", *bob)
    s.add_account("carol", *carol)
    return s


class TestLazyShare:
    def test_lazy_write_creates_pending_without_charging(self):
        s = make_store()
        s.create("/a", "alice", 3)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        s.write("/b", 1, lazy=True)
        f = s.file("/b")
        assert isinstance(f.entries[1], Pending)
        assert f.pending_blocks == 1
        assert s.account("bob").physical_used == 0
        assert s.pending_bytes() == B
        s.check()

    def test_flush_materialises_pending_copy(self):
        s = make_store()
        s.create("/a", "alice", 3)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        s.write("/b", 1, lazy=True)
        src = s.block(s.file("/b").entries[1].source)
        s.flush("/b")
        f = s.file("/b")
        assert f.pending_blocks == 0
        assert s.account("bob").physical_used == B
        assert src.refs.get("bob") is None  # reference handed back
        assert src.refs.get("alice") == 1
        s.check()

    def test_pending_keeps_source_block_alive(self):
        s = make_store()
        s.create("/a", "alice", 3)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        s.write("/b", 0, lazy=True)
        s.remove("/a")  # only bob's *pending* entry keeps block 0 alive
        # block 0 still live and now owned by bob
        src = s.file("/b").entries[0].source
        blk = s.block(src)
        assert blk.owner == "bob"
        assert blk.refs == {"bob": 1}
        s.check()

    def test_flush_at_quota_edge_fails_without_half_state(self):
        s = make_store(bob=(64 * B, 1 * B))
        s.create("/a", "alice", 4)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        s.write("/b", 0, lazy=True)
        s.write("/b", 1, lazy=True)
        assert s.account("bob").physical_used == 0
        with pytest.raises(QuotaExceeded):
            s.flush("/b")  # second copy overflows bob's single block
        # Roll back whole flush: first copy undone too, pending flags intact.
        assert s.file("/b").pending_blocks == 2
        assert s.account("bob").physical_used == 0
        assert len(s.live_blocks()) == 4
        s.check()

    def test_pending_materialises_when_source_becomes_owned(self):
        s = make_store()
        s.create("/a", "alice", 2)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        s.write("/b", 0, lazy=True)
        src_id = s.file("/b").entries[0].source
        s.handover("/b", 1, "bob")  # unrelated block changes hands
        s.remove("/a")              # bob inherits the pending source
        s.write("/b", 0)            # should not copy: bob already owns it
        assert s.file("/b").entries[0] == src_id
        s.check()


class TestOwnershipMigration:
    def test_owner_death_transfers_to_remaining_sharer(self):
        s = make_store()
        s.create("/a", "alice", 2)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        s.remove("/a")
        for bid in s.live_blocks():
            assert s.block(bid).owner == "bob"
            assert s.block(bid).transfers == 1
        assert s.account("bob").physical_used == 2 * B
        s.check()

    def test_partial_release_keeps_ownership(self):
        """Dropping one of the owner's several references is not a handover."""
        s = make_store()
        s.create("/a", "alice", 3)
        s.clone("/a", "/a2", CLONE_SHARE, account="alice")
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        s.remove("/a2")  # alice still references blocks through /a
        for bid in s.live_blocks():
            assert s.block(bid).owner == "alice"
            assert s.block(bid).transfers == 0
        s.check()

    def test_truncate_releases_tail_and_migrates(self):
        s = make_store()
        s.create("/a", "alice", 4)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        s.truncate("/a", 2)  # alice's refs to blocks 3,4 go away
        owners = sorted(s.block(b).owner for b in s.live_blocks())
        assert owners == ["alice", "alice", "bob", "bob"]
        assert s.account("bob").physical_used == 2 * B
        s.check()

    def test_heir_quota_blocks_the_whole_delete(self):
        s = make_store(bob=(64 * B, 2 * B))
        s.create("/a", "alice", 4)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        with pytest.raises(QuotaExceeded) as ei:
            s.remove("/a")  # bob would inherit 4 blocks, has room for 2
        assert ei.value.kind == "physical"
        assert s.files() == ["/a", "/b"]
        assert s.account("alice").logical_used == 4 * B
        assert s.account("bob").physical_used == 0
        assert all(s.block(b).owner == "alice" for b in s.live_blocks())
        s.check()

    def test_heir_choice_lexicographic(self):
        s = make_store()
        s.create("/a", "alice", 2)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        s.clone("/a", "/c", CLONE_SHARE, account="carol")
        s.remove("/a")
        assert {s.block(b).owner for b in s.live_blocks()} == {"bob"}

    def test_heir_choice_least_used(self):
        s = make_store(policy=OWNER_LEAST_USED)
        s.create("/a", "alice", 2)
        s.create("/carol_own", "carol", 1)  # carol carries more physical
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        s.clone("/a", "/c", CLONE_SHARE, account="carol")
        s.remove("/a")
        assert {s.block(b).owner for b in s.live_blocks() if b in
                {e for e in s.file("/b").entries}} == {"bob"}
        s.check()

    def test_handover_moves_charge_not_references(self):
        s = make_store()
        s.create("/a", "alice", 3)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        before = {b: (s.block(b).rc, dict(s.block(b).refs)) for b in s.live_blocks()}
        s.handover("/b", 1, "bob")
        blk = s.block(s.file("/b").entries[1])
        assert blk.owner == "bob"
        assert (blk.rc, blk.refs) == before[blk.id]
        assert s.account("bob").physical_used == B
        assert s.account("alice").physical_used == 2 * B
        s.check()

    def test_handover_requires_reference(self):
        s = make_store()
        s.create("/a", "alice", 2)
        s.create("/c", "carol", 2)
        with pytest.raises(StoreError):
            s.handover("/c", 0, "bob")  # bob cannot see block 0
        s.check()


class TestOwnerWrite:
    def test_owner_overwrite_of_shared_block_hands_it_to_sharer(self):
        """The owner cannot write a block in place while someone else shares
        it: it takes a private copy, and its departing reference hands the
        original block (and its charge) to the remaining sharer."""
        s = make_store()
        s.create("/a", "alice", 3)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        old = s.file("/a").entries[0]
        s.write("/a", 0)
        assert s.file("/a").entries[0] != old
        blk = s.block(old)
        assert blk.owner == "bob"
        assert blk.transfers == 1
        assert blk.refs == {"bob": 1}
        assert s.account("bob").physical_used == B
        s.check()

    def test_owner_overwrite_fails_when_sharer_cannot_pay(self):
        s = make_store(bob=(64 * B, 0))
        s.create("/a", "alice", 2)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        snapshot_entries = list(s.file("/a").entries)
        with pytest.raises(QuotaExceeded):
            s.write("/a", 0)
        # atomic: alice's write did not happen, ownership did not move
        assert list(s.file("/a").entries) == snapshot_entries
        assert s.account("bob").physical_used == 0
        assert s.account("alice").physical_used == 2 * B
        s.check()

    def test_sole_reference_write_is_in_place(self):
        s = make_store()
        s.create("/a", "alice", 2)
        before = s.file("/a").entries[0]
        s.write("/a", 0)
        assert s.file("/a").entries[0] == before
        assert len(s.live_blocks()) == 2
        s.check()


class TestInterleavings:
    def test_hit_quota_then_interleave(self):
        """Fill bob to the brim, then interleave truncate / clone / handover
        and assert each failure leaves no half reference."""
        s = make_store(bob=(64 * B, 2 * B))
        s.create("/a", "alice", 5)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        s.handover("/b", 0, "bob")           # bob: 1 block
        s.truncate("/a", 4)                  # tail block 4 -> bob: 2 blocks
        assert s.file("/a").size_blocks == 4
        assert s.account("bob").physical_used == 2 * B
        with pytest.raises(QuotaExceeded):
            s.truncate("/a", 3)              # tail block 3 -> bob would own 3
        # failed truncate left /a untouched and no extra reference
        assert s.file("/a").size_blocks == 4
        assert s.account("bob").physical_used == 2 * B
        s.check()
        s.write("/b", 2, lazy=True)          # deferred: still allowed
        assert s.pending_bytes() == B
        with pytest.raises(QuotaExceeded):
            s.flush("/b")                    # needs a 3rd block: refused
        assert s.pending_bytes() == B
        assert s.account("bob").physical_used == 2 * B
        s.check()
        s.remove("/b")                       # bob's own refs go; alice keeps all
        assert s.files() == ["/a"]
        # the block bob owned loses its last reference and is freed with him
        assert s.account("bob").physical_used == 0
        assert sorted(s.block(b).owner for b in s.live_blocks()) == ["alice"] * 4
        s.check()
        s.remove("/a")                       # last refs die; all blocks free
        assert s.account("alice").physical_used == 0
        assert s.live_blocks() == []
        s.check()

    def test_every_step_keeps_invariants_after_failpoint(self):
        """Abort each op at its first failpoint; the store must be exactly as
        before (no half reference) and must still satisfy every invariant."""
        from dedup_quota.model import FailureInjected
        from dedup_quota.simulator import _apply

        accounts = [dict(name="alice", logical_quota=64 * B, physical_quota=64 * B),
                    dict(name="bob", logical_quota=64 * B, physical_quota=64 * B)]
        ops = [
            dict(op="create", path="/a", account="alice", size_blocks=4),
            dict(op="clone", src="/a", dst="/b", account="bob"),
            dict(op="write", path="/b", index=1, lazy=True),
            dict(op="handover", path="/b", index=0, new_owner="bob"),
            dict(op="truncate", path="/a", size_blocks=2),
            dict(op="flush", path="/b"),
            dict(op="remove", path="/a"),
            dict(op="truncate", path="/b", size_blocks=0),
        ]

        def state(store):
            return (
                {n: (a.logical_used, a.physical_used) for n, a in
                 ((n, store.account(n)) for n in store.accounts())},
                {p: list(store.file(p).entries) for p in store.files()},
                {b: (store.block(b).owner, store.block(b).transfers)
                 for b in store.live_blocks()},
                store._next_id,
            )

        for fail_index, target in enumerate(ops):
            prefix = target["op"]
            fired = {"hit": False}

            def fp(label, _p=prefix):
                if label.startswith(_p):
                    fired["hit"] = True
                    raise FailureInjected(label)

            store = Store()
            for a in accounts:
                store.add_account(a["name"], a["logical_quota"], a["physical_quota"])
            for op in ops[:fail_index]:
                _apply(store, op, CLONE_SHARE)
            store.check()
            before = state(store)
            store.failpoint = fp
            try:
                _apply(store, ops[fail_index], CLONE_SHARE)
            except FailureInjected:
                pass
            finally:
                store.failpoint = lambda _l: None
            assert fired["hit"], f"{prefix} never called its failpoint"
            store.check()
            assert state(store) == before

