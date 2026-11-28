"""Core accounting tests: separate logical / physical quotas and free sharing."""

import pytest

from dedup_quota import (
    BLOCK_SIZE as B,
    CLONE_COPY,
    CLONE_SHARE,
    QuotaExceeded,
    Store,
)


def make_store(policy="lexicographic", alice=(10 * B, 10 * B), bob=(10 * B, 10 * B)):
    s = Store(owner_policy=policy)
    s.add_account("alice", *alice)
    s.add_account("bob", *bob)
    return s


class TestLogicalQuota:
    def test_create_charges_logical_and_physical(self):
        s = make_store()
        s.create("/a", "alice", 3)
        a = s.account("alice")
        assert a.logical_used == 3 * B
        assert a.physical_used == 3 * B
        s.check()

    def test_share_clone_charges_logical_but_no_physical(self):
        s = make_store()
        s.create("/a", "alice", 3)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        alice, bob = s.account("alice"), s.account("bob")
        assert bob.logical_used == 3 * B
        assert bob.physical_used == 0
        assert alice.physical_used == 3 * B
        assert s.total_physical() == 3 * B
        assert s.dedup_saving() == 3 * B
        s.check()

    def test_copy_clone_charges_everything(self):
        s = make_store()
        s.create("/a", "alice", 3)
        s.clone("/a", "/b", CLONE_COPY, account="bob")
        assert s.account("bob").logical_used == 3 * B
        assert s.account("bob").physical_used == 3 * B
        assert s.total_physical() == 6 * B
        s.check()

    def test_logical_quota_rejects_clone_even_when_sharing(self):
        s = make_store(bob=(2 * B, 100 * B))
        s.create("/a", "alice", 3)
        with pytest.raises(QuotaExceeded) as ei:
            s.clone("/a", "/b", CLONE_SHARE, account="bob")
        assert ei.value.kind == "logical"
        # nothing half-applied
        assert s.files() == ["/a"]
        assert s.account("bob").logical_used == 0
        assert s.account("bob").physical_used == 0
        assert len(s.live_blocks()) == 3
        s.check()

    def test_grow_truncate_checks_logical(self):
        s = make_store(alice=(3 * B, 100 * B))
        s.create("/a", "alice", 3)
        with pytest.raises(QuotaExceeded):
            s.truncate("/a", 4)
        assert s.file("/a").size_blocks == 3
        s.check()


class TestPhysicalQuota:
    def test_physical_quota_rejects_copy_clone_atomically(self):
        s = make_store(bob=(100 * B, 2 * B))
        s.create("/a", "alice", 3)
        with pytest.raises(QuotaExceeded) as ei:
            s.clone("/a", "/b", CLONE_COPY, account="bob")
        assert ei.value.kind == "physical"
        assert s.files() == ["/a"]
        assert len(s.live_blocks()) == 3  # no orphan blocks from the failed clone
        assert s.account("bob").physical_used == 0
        s.check()

    def test_physical_quota_can_reject_even_when_own_usage_is_zero(self):
        """bob's physical usage is zero -- every extent is shared -- yet a
        write that needs a private block is still refused when his quota is
        exhausted by the deferred copies he already owes."""
        s = make_store(bob=(100 * B, 1 * B))
        s.create("/a", "alice", 4)
        s.clone("/a", "/b", CLONE_SHARE, account="bob")
        s.write("/b", 0)  # bob now owns 1 private block
        assert s.account("bob").physical_used == B
        with pytest.raises(QuotaExceeded) as ei:
            s.write("/b", 1)
        assert ei.value.kind == "physical"
        # the refused write left no pending entry and no extra reference
        assert s.file("/b").pending_blocks == 0
        assert s.account("bob").physical_used == B
        s.check()
