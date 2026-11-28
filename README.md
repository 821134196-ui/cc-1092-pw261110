# dedup-quota

A small, deterministic simulator of **account-quota aware shared blocks**, the
kind of space accounting a reflink / copy-on-write filesystem does when files
belong to different accounts:

* every account tracks a **logical** usage (sum of the file sizes it sees) and
  a **physical** usage (the bytes it actually occupies) against two separate
  quotas;
* a *clone* may **share the source's blocks** instead of copying them;
* a shared write may **defer** its copy (a *pending* entry) and realise it later;
* ownership of a shared block can **migrate** between accounts when the owner's
  last reference disappears, moving the physical charge with it;
* every operation is **transactional**: a rejected or interrupted operation
  leaves no half reference, no orphan block, and no partially charged byte.

The goal is to make the surprising cases visible and testable: a deletion that
*fails* because the only remaining sharer cannot afford to take over the freed
blocks, a lazy copy that overflows a quota when it is finally realised, or a
quota that is reached through a handover rather than through a write.

## Quick start

```bash
python -m dedup_quota.cli --demo        # built-in interleaving, both strategies
python -m dedup_quota.cli examples/hit_quota.txt
python -m dedup_quota.cli examples/starvation.txt
python -m dedup_quota.cli examples/lazy.txt
```

Each scenario runs twice -- once with **always-copy** clones and once with
**share-first** clones -- and prints the physical usage of every account, the
store total, deduplicated space and pending bytes after each step, followed by
a summary comparing the two trajectories.

## Scenario language

```
account alice logical=65536 physical=16384   # quotas in bytes
account bob   logical=49152 physical=12288
policy lexicographic                          # or least_used

create   /a alice blocks=4
clone    /a /b account=bob
write    /b 1 lazy                            # defer the copy-on-write
truncate /a blocks=2
handover /b 0 -> bob                          # move ownership of one extent
flush    /b
remove   /a
```

Sizes are in blocks except the `logical=` / `physical=` quotas, which are in
bytes.  JSON scenarios are also accepted (`{"accounts": [...], "ops": [...]}`).

## Semantics worth knowing

**Two independent quotas.**  A share-first clone charges the destination's
*logical* quota but nothing of its *physical* quota; an always-copy clone
charges both.  A write that breaks sharing charges physical space to the writer.

**In-place writes.**  Writing an extent that has exactly one reference is done
in place -- even if the block is shared, the **owner** overwriting it must first
give up its reference, which can hand the block (and its charge) to a remaining
sharer.  This is why `write` can move space between accounts.

**Lazy copies.**  `write PATH INDEX lazy` records a pending entry: the source
block stays referenced and charged to its current owner, and nothing is
allocated until `flush` (or a later non-lazy write) realises it.  `flush` is
all-or-nothing: if the account cannot afford one of the copies, none are made.

**Ownership handover.**  When the owner stops referencing a block that other
accounts still share, ownership passes to an heir (`lexicographic` = smallest
name, `least_used` = sharer with the least physical usage).  The heir is charged
and the old owner credited.  If the heir is over quota the whole operation --
even a `remove` -- is rejected atomically.  The block identity and references
survive; each block counts its `transfers`.

**Atomicity.**  Every mutating operation snapshots the bookkeeping and restores
it on any exception.  The test suite injects failures at every internal step of
every operation and asserts the store is byte-for-byte where it started.

## Layout

| Path | Role |
| --- | --- |
| `dedup_quota/model.py` | accounts, blocks, files, entries, errors |
| `dedup_quota/store.py` | accounting, operations, handover, transactions |
| `dedup_quota/simulator.py` | workload runner, traces, strategy comparison |
| `dedup_quota/scenariofmt.py` | scenario parser/renderer (text + JSON) |
| `dedup_quota/cli.py` | command line entry point and built-in demo |
| `examples/` | scenarios: quota edge, ownership starvation, lazy copies |
| `tests/` | accounting, sharing, interleavings, invariants, CLI |

## Tests

```bash
python -m pytest -q
```

`tests/test_invariants.py` runs hundreds of randomized operation sequences and
re-checks every accounting invariant after every step; `test_sharing.py`
includes a failpoint sweep over each operation asserting exact rollback.
