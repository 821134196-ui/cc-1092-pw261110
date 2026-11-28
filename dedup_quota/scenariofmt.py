"""A small line-oriented scenario language plus JSON loading.

Example::

    account alice logical=40960 physical=20480
    account bob   logical=40960 physical=20480
    policy lexicographic

    create  /a alice blocks=3
    clone   /a /b account=bob
    write   /b 1 lazy
    truncate /a blocks=1
    handover /b 0 -> bob
    remove  /a

Blank lines and ``#`` comments are ignored.  Every line maps to one workload
operation as understood by :class:`~dedup_quota.simulator.Store`.  Sizes are
in bytes for quotas and in blocks everywhere else.
"""

from __future__ import annotations

import json
from .model import BLOCK_SIZE, StoreError


def _int(value: str, what: str) -> int:
    try:
        return int(value, 0)
    except ValueError:
        raise StoreError(f"expected integer for {what}, got {value!r}") from None


def _kv(tokens: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for tok in tokens:
        if "=" not in tok:
            raise StoreError(f"expected key=value, got {tok!r}")
        k, v = tok.split("=", 1)
        out[k] = v
    return out


def parse(text: str) -> dict:
    accounts: list[dict] = []
    ops: list[dict] = []
    policy = "lexicographic"
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        verb, args = parts[0], parts[1:]
        try:
            if verb == "account":
                if len(args) < 1:
                    raise StoreError("account needs a name")
                opts = _kv(args[1:])
                accounts.append({
                    "name": args[0],
                    "logical_quota": _int(opts.get("logical", "0"), "logical"),
                    "physical_quota": _int(opts.get("physical", "0"), "physical"),
                })
            elif verb == "policy":
                policy = args[0]
            elif verb == "create":
                opts = _kv(args[2:])
                ops.append({
                    "op": "create", "path": args[0], "account": args[1],
                    "size_blocks": _int(opts.get("blocks", "0"), "blocks"),
                })
            elif verb == "clone":
                opts = _kv(args[2:])
                op = {"op": "clone", "src": args[0], "dst": args[1]}
                if "account" in opts:
                    op["account"] = opts["account"]
                ops.append(op)
            elif verb == "write":
                # write PATH INDEX [lazy] [lazy=...]
                if len(args) < 2:
                    raise StoreError("write needs PATH and INDEX")
                flags, kv_tokens = [], []
                for tok in args[2:]:
                    (kv_tokens if "=" in tok else flags).append(tok)
                opts = _kv(kv_tokens)
                lazy = "lazy" in flags or opts.get("lazy", "false").lower() in ("1", "true", "yes")
                ops.append({
                    "op": "write", "path": args[0],
                    "index": _int(args[1], "index"),
                    "lazy": lazy,
                })
            elif verb == "flush":
                op = {"op": "flush"}
                if args:
                    op["path"] = args[0]
                ops.append(op)
            elif verb == "truncate":
                opts = _kv(args[1:])
                ops.append({
                    "op": "truncate", "path": args[0],
                    "size_blocks": _int(opts.get("blocks", "0"), "blocks"),
                })
            elif verb == "remove":
                ops.append({"op": "remove", "path": args[0]})
            elif verb == "handover":
                # handover PATH INDEX -> OWNER
                if "->" not in args:
                    raise StoreError("handover needs '-> OWNER'")
                arrow = args.index("->")
                ops.append({
                    "op": "handover", "path": args[0],
                    "index": _int(args[1], "index"),
                    "new_owner": args[arrow + 1],
                })
            else:
                raise StoreError(f"unknown verb {verb!r}")
        except (IndexError, StoreError) as exc:
            raise StoreError(f"line {lineno}: {exc}\n  {raw.strip()}") from None
    return {"accounts": accounts, "ops": ops, "owner_policy": policy}


def load(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    if path.endswith(".json"):
        data = json.loads(text)
        data.setdefault("owner_policy", "lexicographic")
        data.setdefault("ops", [])
        data.setdefault("accounts", [])
        return data
    return parse(text)


def render(trace) -> str:
    """Human readable trajectory for a single trace."""
    width = max((len(s.op) for s in trace.steps), default=10)
    names = sorted(trace.accounts)
    header = " ".join(f"{n:>12}" for n in names)
    out = [f"strategy={trace.strategy}", f"  {'op':<{width}} {header}  total  saved  pending  status"]
    for s in trace.steps:
        cells = " ".join(f"{s.physical.get(n, 0):>12}" for n in names)
        if s.skipped:
            status = "skip"
        elif s.ok:
            status = "ok"
        else:
            status = f"FAIL({s.error})"
        out.append(
            f"  {s.op:<{width}} {cells}  {s.total_physical:>5}  "
            f"{s.dedup_saving:>5}  {s.pending:>7}  {status}"
        )
    return "\n".join(out)


def render_comparison(comparison) -> str:
    return "\n\n".join([
        f"physical usage per account (bytes, {BLOCK_SIZE} B/block)",
        render(comparison.copy),
        render(comparison.share),
        comparison.summary(),
    ])
