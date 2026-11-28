"""Property-style randomized tests: invariants must hold after every op."""

import random

from dedup_quota import (
    BLOCK_SIZE as B,
    CLONE_COPY,
    CLONE_SHARE,
    OWNER_LEAST_USED,
    OWNER_LEXICOGRAPHIC,
    Pending,
    QuotaExceeded,
    Store,
    StoreError,
)


def _block_of(store: Store, path: str, index: int) -> int:
    entry = store.file(path).entries[index]
    return entry.source if isinstance(entry, Pending) else entry


def _random_store(rng: random.Random) -> tuple[Store, list[str]]:
    policy = rng.choice([OWNER_LEXICOGRAPHIC, OWNER_LEAST_USED])
    store = Store(owner_policy=policy)
    names = ["alice", "bob", "carol"][: rng.choice([2, 3])]
    for name in names:
        logical = rng.choice([4, 6, 8, 12, 16]) * B
        physical = rng.choice([2, 4, 6, 8, 12]) * B
        store.add_account(name, logical, physical)
    return store, names


def _random_op(rng, store, names, files):
    op = rng.choice(["create", "clone", "write", "truncate", "remove",
                     "handover", "flush"])
    if op == "create" or not files:
        path = f"/f{len(files)}"
        account = rng.choice(names)
        store.create(path, account, rng.randint(0, 5))
        files[path] = account
        return
    if op == "clone":
        src = rng.choice(list(files))
        dst = f"/f{len(files)}"
        account = rng.choice(names)
        store.clone(src, dst, rng.choice([CLONE_SHARE, CLONE_COPY]),
                    account=account)
        files[dst] = account
    elif op == "write":
        path = rng.choice(list(files))
        size = store.file(path).size_blocks
        if size:
            store.write(path, rng.randrange(size), lazy=rng.random() < 0.6)
    elif op == "truncate":
        store.truncate(rng.choice(list(files)), rng.randint(0, 6))
    elif op == "remove":
        path = rng.choice(list(files))
        store.remove(path)
        del files[path]
    elif op == "handover":
        path = rng.choice(list(files))
        size = store.file(path).size_blocks
        if size:
            index = rng.randrange(size)
            blk = store.block(_block_of(store, path, index))
            sharers = [a for a in blk.refs if a != blk.owner]
            if sharers:
                store.handover(path, index, rng.choice(sharers))
    elif op == "flush":
        store.flush(rng.choice(list(files)))


def _run(seed: int, steps: int = 150) -> Store:
    rng = random.Random(seed)
    store, names = _random_store(rng)
    files: dict[str, str] = {}
    for _ in range(steps):
        try:
            _random_op(rng, store, names, files)
        except (StoreError, QuotaExceeded):
            pass
        store.check()
    return store


def test_random_interleavings_keep_invariants():
    for seed in range(120):
        _run(seed)


def test_random_interleavings_never_over_quota():
    for seed in range(120, 200):
        store = _run(seed)
        for name in store.accounts():
            acc = store.account(name)
            assert 0 <= acc.logical_used <= acc.logical_quota
            assert 0 <= acc.physical_used <= acc.physical_quota


def test_every_live_block_has_a_referencing_file():
    for seed in range(200, 240):
        store = _run(seed)
        referenced = set()
        for path in store.files():
            for i in range(store.file(path).size_blocks):
                referenced.add(_block_of(store, path, i))
        assert set(store.live_blocks()) <= referenced
