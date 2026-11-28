"""Workload traces, the two strategies' space trajectories, and the CLI."""

import io
import os
import tempfile

import pytest

from dedup_quota import BLOCK_SIZE as B, CLONE_COPY, CLONE_SHARE
from dedup_quota import scenariofmt
from dedup_quota.cli import DEMO
from dedup_quota.simulator import compare, format_trace, run_workload


ACCOUNTS = [
    {"name": "alice", "logical_quota": 64 * B, "physical_quota": 4 * B},
    {"name": "bob", "logical_quota": 64 * B, "physical_quota": 3 * B},
]

SPACE_OPS = [
    {"op": "create", "path": "/a", "account": "alice", "size_blocks": 3},
    {"op": "clone", "src": "/a", "dst": "/b", "account": "bob"},
    {"op": "write", "path": "/b", "index": 0},
    {"op": "truncate", "path": "/a", "size_blocks": 1},
]


class TestTrajectories:
    def test_share_first_never_uses_more_physical_than_copy(self):
        cmp = compare(ACCOUNTS, SPACE_OPS)
        for copy_t, share_t in zip(cmp.copy.total_series(), cmp.share.total_series()):
            assert share_t <= copy_t
        # at the clone step, copy doubles and share does not
        assert cmp.copy.steps[1].total_physical == 6 * B
        assert cmp.share.steps[1].total_physical == 3 * B

    def test_copy_clone_can_fail_where_share_succeeds(self):
        accounts = [
            {"name": "alice", "logical_quota": 64 * B, "physical_quota": 64 * B},
            {"name": "bob", "logical_quota": 64 * B, "physical_quota": 1 * B},
        ]
        ops = [
            {"op": "create", "path": "/a", "account": "alice", "size_blocks": 4},
            {"op": "clone", "src": "/a", "dst": "/b", "account": "bob"},
        ]
        cmp = compare(accounts, ops)
        assert cmp.copy.steps[1].ok is False
        assert "QuotaExceeded" in cmp.copy.steps[1].error
        assert cmp.share.steps[1].ok is True
        assert cmp.share.final().total_physical == 4 * B

    def test_dependency_skips_do_not_count_as_failures(self):
        accounts = [
            {"name": "alice", "logical_quota": 64 * B, "physical_quota": 64 * B},
            {"name": "bob", "logical_quota": 64 * B, "physical_quota": 1 * B},
        ]
        ops = [
            {"op": "create", "path": "/a", "account": "alice", "size_blocks": 4},
            {"op": "clone", "src": "/a", "dst": "/b", "account": "bob"},
            {"op": "write", "path": "/b", "index": 0},
        ]
        accounts[1]["physical_quota"] = 0
        cmp = compare(accounts, ops)
        # copy strategy: clone refused (quota), write skipped
        assert len(cmp.copy.failures()) == 1
        assert len(cmp.copy.skipped()) == 1
        # share strategy: write itself fails (physical) -- a real failure
        assert len(cmp.share.failures()) == 1
        assert cmp.share.failures()[0].op.startswith("write")

    def test_lazy_copies_show_as_pending_in_trace(self):
        accounts = [
            {"name": "alice", "logical_quota": 64 * B, "physical_quota": 64 * B},
            {"name": "bob", "logical_quota": 64 * B, "physical_quota": 64 * B},
        ]
        ops = [
            {"op": "create", "path": "/a", "account": "alice", "size_blocks": 3},
            {"op": "clone", "src": "/a", "dst": "/b", "account": "bob"},
            {"op": "write", "path": "/b", "index": 1, "lazy": True},
            {"op": "flush", "path": "/b"},
        ]
        _, trace = run_workload(accounts, ops, CLONE_SHARE)
        assert trace.steps[2].pending == B
        assert trace.steps[2].physical["bob"] == 0
        assert trace.steps[3].pending == 0
        assert trace.steps[3].physical["bob"] == B
        assert "pending" in format_trace(trace)

    def test_owner_least_used_picks_lighter_sharer(self):
        accounts = [
            {"name": "alice", "logical_quota": 64 * B, "physical_quota": 64 * B},
            {"name": "bob", "logical_quota": 64 * B, "physical_quota": 64 * B},
            {"name": "carol", "logical_quota": 64 * B, "physical_quota": 64 * B},
        ]
        ops = [
            {"op": "create", "path": "/a", "account": "alice", "size_blocks": 2},
            {"op": "create", "path": "/own", "account": "carol", "size_blocks": 3},
            {"op": "clone", "src": "/a", "dst": "/b", "account": "bob"},
            {"op": "clone", "src": "/a", "dst": "/c", "account": "carol"},
            {"op": "remove", "path": "/a"},
        ]
        store, trace = run_workload(accounts, ops, CLONE_SHARE, owner_policy="lexicographic")
        fresh = run_workload(accounts, ops, CLONE_SHARE, owner_policy="least_used")[0]
        # carol already carries 3 blocks: bob (0) is the lighter heir for /b's
        # blocks, but note carol *also* shares them, so the pool's heir is bob.
        assert fresh.account("bob").physical_used >= 2 * B
        assert fresh.account("carol").physical_used == 3 * B
        assert trace.steps[-1].ok
        fresh.check()


class TestScenarioFormat:
    def test_parse_roundtrip(self):
        parsed = scenariofmt.parse(DEMO)
        assert [a["name"] for a in parsed["accounts"]] == ["alice", "bob"]
        assert parsed["owner_policy"] == "lexicographic"
        assert parsed["ops"][0]["op"] == "create"
        assert any(op["op"] == "handover" for op in parsed["ops"])
        assert any(op.get("lazy") for op in parsed["ops"])

    def test_demo_runs_and_compares(self):
        parsed = scenariofmt.parse(DEMO)
        cmp = compare(parsed["accounts"], parsed["ops"], parsed["owner_policy"])
        assert cmp.copy.steps and cmp.share.steps
        assert "share-first" in cmp.summary()

    def test_comments_and_blank_lines_ignored(self):
        text = "# hi\n\naccount a logical=0 physical=0  # trailing\ncreate /x a blocks=0\n"
        parsed = scenariofmt.parse(text)
        assert parsed["accounts"] == [
            {"name": "a", "logical_quota": 0, "physical_quota": 0}]
        assert parsed["ops"][0]["size_blocks"] == 0

    def test_bad_line_reports_line_number(self):
        with pytest.raises(Exception) as ei:
            scenariofmt.parse("create /x a blocks=oops\n")
        assert "line 1" in str(ei.value)

    def test_json_loader(self):
        import json
        data = {"accounts": ACCOUNTS, "ops": SPACE_OPS, "owner_policy": "lexicographic"}
        fd, path = tempfile.mkstemp(suffix=".json")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(data, fh)
            loaded = scenariofmt.load(path)
            assert loaded["accounts"] == ACCOUNTS
            assert loaded["ops"] == SPACE_OPS
        finally:
            os.unlink(path)


class TestCli:
    def test_demo_runs(self, capsys):
        from dedup_quota.cli import main
        assert main(["--demo"]) == 0
        out = capsys.readouterr().out
        assert "strategy=copy" in out
        assert "strategy=share" in out
        assert "copy-always:" in out and "share-first:" in out

    def test_single_strategy(self, capsys):
        from dedup_quota.cli import main
        assert main(["--demo", "--strategy", CLONE_COPY]) == 0
        out = capsys.readouterr().out
        assert out.count("strategy=") == 1

    def test_file_scenario(self, capsys):
        from dedup_quota.cli import main
        fd, path = tempfile.mkstemp(suffix=".txt")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(DEMO)
            assert main([path]) == 0
        finally:
            os.unlink(path)
