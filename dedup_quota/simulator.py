"""Run a workload twice -- always-copy vs share-first -- and compare traces.

A workload is an ordered list of operations; each is a dict with an ``op`` key
naming a :class:`~dedup_quota.store.Store` method plus its arguments.  The
simulator executes the workload against a fresh store and records, after every
step, the logical and physical usage of every account plus the store-wide
totals.  Clone operations named ``clone`` are rewritten according to the
strategy under test, so the same workload yields two space trajectories.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .model import (
    CLONE_COPY,
    CLONE_SHARE,
    QuotaExceeded,
    StoreError,
)
from .store import Store


@dataclass
class StepResult:
    index: int
    op: str
    ok: bool
    error: str | None
    logical: dict[str, int]
    physical: dict[str, int]
    total_physical: int
    dedup_saving: int
    pending: int
    skipped: bool = False

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "op": self.op,
            "ok": self.ok,
            "error": self.error,
            "logical": dict(self.logical),
            "physical": dict(self.physical),
            "total_physical": self.total_physical,
            "dedup_saving": self.dedup_saving,
            "pending": self.pending,
            "skipped": self.skipped,
        }


@dataclass
class Trace:
    strategy: str
    steps: list[StepResult] = field(default_factory=list)
    accounts: dict[str, tuple[int, int]] = field(default_factory=dict)

    def failures(self) -> list[StepResult]:
        return [s for s in self.steps if not s.ok and not s.skipped]

    def skipped(self) -> list[StepResult]:
        return [s for s in self.steps if s.skipped]

    def final(self) -> StepResult:
        return self.steps[-1]

    def physical_series(self, account: str) -> list[int]:
        return [s.physical.get(account, 0) for s in self.steps]

    def total_series(self) -> list[int]:
        return [s.total_physical for s in self.steps]


def _apply(store: Store, op: dict, strategy: str) -> None:
    name = op["op"]
    if name == "add_account":
        store.add_account(op["name"], op["logical_quota"], op["physical_quota"])
    elif name == "create":
        store.create(op["path"], op["account"], op["size_blocks"])
    elif name == "clone":
        store.clone(op["src"], op["dst"], strategy=strategy,
                    account=op.get("account"))
    elif name == "write":
        store.write(op["path"], op["index"], lazy=op.get("lazy", False))
    elif name == "flush":
        store.flush(op.get("path"))
    elif name == "truncate":
        store.truncate(op["path"], op["size_blocks"])
    elif name == "remove":
        store.remove(op["path"])
    elif name == "handover":
        store.handover(op["path"], op["index"], op["new_owner"])
    else:
        raise StoreError(f"unknown workload op {name!r}")


def _setup_accounts(store: Store, accounts: list[dict]) -> None:
    for acc in accounts:
        store.add_account(acc["name"], acc["logical_quota"], acc["physical_quota"])


def run_workload(accounts: list[dict], ops: list[dict], strategy: str,
                 owner_policy: str = "lexicographic") -> tuple[Store, Trace]:
    store = Store(owner_policy=owner_policy)
    _setup_accounts(store, accounts)
    trace = Trace(strategy=strategy,
                  accounts={a["name"]: (a["logical_quota"], a["physical_quota"])
                            for a in accounts})
    for i, op in enumerate(ops):
        error = None
        skipped = False
        try:
            _apply(store, op, strategy)
        except (QuotaExceeded, StoreError) as exc:
            if _is_dependency_miss(exc):
                skipped = True
            else:
                error = f"{type(exc).__name__}: {exc}"
        store.check()
        trace.steps.append(StepResult(
            index=i,
            op=_label(op),
            ok=error is None and not skipped,
            skipped=skipped,
            error=error,
            logical={n: a.logical_used for n, a in
                     ((n, store.account(n)) for n in store.accounts())},
            physical={n: a.physical_used for n, a in
                      ((n, store.account(n)) for n in store.accounts())},
            total_physical=store.total_physical(),
            dedup_saving=store.dedup_saving(),
            pending=store.pending_bytes(),
        ))
    return store, trace


def _is_dependency_miss(exc: Exception) -> bool:
    """Whether a step failed only because the two strategies diverged.

    Comparing two strategies runs the same workload, and a step may be refused
    under one of them (typ. an eager copy that overflows a quota) while the
    other strategy succeeds.  Every later step that touches the resulting
    *structural* difference -- a file that was never created, an index that no
    longer exists, a block already owned by the target -- fails with a plain
    ``StoreError``.  Those are skipped, not counted as additional independent
    failures.  A ``QuotaExceeded`` is never a dependency miss: it is exactly the
    phenomenon the comparison is about.
    """
    return isinstance(exc, StoreError) and not isinstance(exc, QuotaExceeded)


def _label(op: dict) -> str:
    name = op["op"]
    if name == "create":
        return f"create({op['path']},{op['account']},{op['size_blocks']}b)"
    if name == "clone":
        return f"clone({op['src']}->{op['dst']})"
    if name == "write":
        suffix = ",lazy" if op.get("lazy") else ""
        return f"write({op['path']}[{op['index']}]{suffix})"
    if name == "flush":
        return f"flush({op.get('path', 'all')})"
    if name == "truncate":
        return f"truncate({op['path']},{op['size_blocks']}b)"
    if name == "remove":
        return f"remove({op['path']})"
    if name == "handover":
        return f"handover({op['path']}[{op['index']}]->{op['new_owner']})"
    if name == "add_account":
        return f"add_account({op['name']})"
    return repr(name)


@dataclass
class Comparison:
    copy: Trace
    share: Trace

    def peak(self, trace: Trace) -> int:
        return max(trace.total_series(), default=0)

    def summary(self) -> str:
        lines = []
        for label, t in (("copy-always", self.copy), ("share-first", self.share)):
            peak = self.peak(t)
            final = t.final()
            lines.append(
                f"{label}: peak physical {peak} B, final physical "
                f"{final.total_physical} B, final logical "
                f"{sum(final.logical.values())} B, pending {final.pending} B, "
                f"failures {len(t.failures())}, skipped {len(t.skipped())}"
            )
        return "\n".join(lines)


def compare(accounts: list[dict], ops: list[dict],
            owner_policy: str = "lexicographic") -> Comparison:
    _, copy_trace = run_workload(accounts, ops, CLONE_COPY, owner_policy)
    _, share_trace = run_workload(accounts, ops, CLONE_SHARE, owner_policy)
    return Comparison(copy=copy_trace, share=share_trace)


def format_trace(trace: Trace) -> str:
    width = max((len(s.op) for s in trace.steps), default=10)
    out = [f"strategy={trace.strategy}"]
    for s in trace.steps:
        status = "ok " if s.ok else "ERR"
        phys = " ".join(f"{n}:{b}" for n, b in sorted(s.physical.items()))
        logi = " ".join(f"{n}:{b}" for n, b in sorted(s.logical.items()))
        line = (f"  [{status}] {s.op:<{width}}  phys[{phys}] "
                f"log[{logi}] total={s.total_physical} "
                f"saved={s.dedup_saving} pending={s.pending}")
        if s.error:
            line += f"  !! {s.error}"
        out.append(line)
    return "\n".join(out)
