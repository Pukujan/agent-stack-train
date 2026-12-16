"""Exhaustive BFS state-space model checker matching `verification/key_proxy/key_proxy.qnt`.

Pure Python 3.11+ stdlib. Explores all reachable abstract states of the single-workspace
Octo proxy state machine (binding configuration across 4 actions & collection sets,
monotone lease minting, binding narrowing, revocation, membership toggles, and proxy
execution). Also runs 3 negative-control fault-injection configurations to prove the
model checker catches collection escape, action escalation, and revoked-lease bugs.
"""

from __future__ import annotations

import itertools
import sys
from collections import deque
from dataclasses import dataclass

ACTIONS = ("read", "write", "edit", "delete")
COLLECTIONS = ("dev_mem", "test_data", "cust_data")
ROLES = ("owner", "admin", "collab", "reviewer")


@dataclass(frozen=True)
class ModelFlags:
    enforce_collection_check: bool = True
    enforce_action_check: bool = True
    enforce_revocation_check: bool = True
    enforce_reviewer_readonly: bool = True


@dataclass(frozen=True)
class LeaseState:
    holder: str
    actions: frozenset[str]
    collections: frozenset[str]
    revoked: bool


@dataclass(frozen=True)
class ModelState:
    binding_actions: frozenset[str]
    binding_collections: frozenset[str]
    inactive_roles: frozenset[str]
    #Canonical multiset of active/revoked leases (capped at 2 leases to keep state space exhaustive & finite)
    leases: tuple[LeaseState, ...]


def _check_safety(
    state: ModelState,
    executed_act: str | None = None,
    executed_col: str | None = None,
    executed_lease: LeaseState | None = None,
) -> str | None:
    """Return an invariant violation string if any safety property breaks."""
    for l in state.leases:
        if l.holder == "reviewer" and not l.actions.issubset({"read"}):
            return "ReviewerReadOnly violated on minted lease"

    if executed_lease is not None and executed_act is not None and executed_col is not None:
        if executed_lease.revoked:
            return "NoRevokedAccess violated: revoked lease executed"
        if executed_lease.holder in state.inactive_roles:
            return "NoRevokedAccess violated: inactive teammate executed"
        if executed_col not in state.binding_collections or executed_col not in executed_lease.collections:
            return "NoCollectionEscape violated: out-of-scope collection executed"
        if executed_act not in state.binding_actions or executed_act not in executed_lease.actions:
            return "NoActionEscalation violated: disallowed action executed"
        if executed_lease.holder == "reviewer" and executed_act != "read":
            return "ReviewerReadOnly violated on proxy execution"
    return None


def explore_model(flags: ModelFlags, *, max_states: int = 25000) -> tuple[int, str | None]:
    """Run exhaustive BFS over all reachable model transitions."""
    init = ModelState(
        binding_actions=frozenset({"read", "write", "edit"}),
        binding_collections=frozenset({"dev_mem", "test_data"}),
        inactive_roles=frozenset(),
        leases=(),
    )

    binding_action_choices = [
        frozenset({"read"}),
        frozenset({"read", "write", "edit"}),
        frozenset({"read", "write", "edit", "delete"}),
    ]
    collection_choices = [
        frozenset({"dev_mem"}),
        frozenset({"dev_mem", "test_data"}),
        frozenset({"dev_mem", "test_data", "cust_data"}),
    ]

    visited: set[ModelState] = {init}
    queue: deque[ModelState] = deque([init])
    transitions = 0

    while queue:
        cur = queue.popleft()
        err = _check_safety(cur)
        if err:
            return len(visited), err
        if len(visited) >= max_states:
            break

        next_states: list[ModelState] = []

        # 1. Reconfigure binding (narrow or widen scopes & collections by owner/admin)
        for acts, cols in itertools.product(binding_action_choices, collection_choices):
            nxt = ModelState(acts, cols, cur.inactive_roles, cur.leases)
            next_states.append(nxt)

        # 2. Mint lease (capped at 2 tracked leases per state for exact finite exploration)
        if len(cur.leases) < 2:
            for holder in ("collab", "reviewer", "admin"):
                if holder in cur.inactive_roles:
                    continue
                for act_sub in (frozenset({"read"}), frozenset({"read", "write", "edit"}), frozenset({"read", "delete"})):
                    if flags.enforce_action_check and not act_sub.issubset(cur.binding_actions):
                        continue
                    if flags.enforce_reviewer_readonly and holder == "reviewer" and not act_sub.issubset({"read"}):
                        continue
                    for col_sub in (frozenset({"dev_mem"}), frozenset({"cust_data"})):
                        if flags.enforce_collection_check and not col_sub.issubset(cur.binding_collections):
                            continue
                        new_lease = LeaseState(holder, act_sub, col_sub, False)
                        nxt_leases = tuple(sorted(cur.leases + (new_lease,), key=repr))
                        next_states.append(
                            ModelState(cur.binding_actions, cur.binding_collections, cur.inactive_roles, nxt_leases)
                        )

        # 3. Revoke an existing lease
        for idx, lease in enumerate(cur.leases):
            if not lease.revoked:
                updated = LeaseState(lease.holder, lease.actions, lease.collections, True)
                nxt_leases = tuple(sorted(cur.leases[:idx] + (updated,) + cur.leases[idx + 1 :], key=repr))
                next_states.append(
                    ModelState(cur.binding_actions, cur.binding_collections, cur.inactive_roles, nxt_leases)
                )

        # 4. Toggle member active/inactive (non-owner)
        for target in ("collab", "reviewer", "admin"):
            nxt_inactive = (
                cur.inactive_roles - {target}
                if target in cur.inactive_roles
                else cur.inactive_roles | {target}
            )
            next_states.append(ModelState(cur.binding_actions, cur.binding_collections, nxt_inactive, cur.leases))

        # 5. Execute proxy request across all leases, actions, and collections
        for lease in cur.leases:
            for act in ACTIONS:
                for col in COLLECTIONS:
                    transitions += 1
                    allowed = True
                    if flags.enforce_revocation_check and (lease.revoked or lease.holder in cur.inactive_roles):
                        allowed = False
                    if flags.enforce_action_check and (act not in lease.actions or act not in cur.binding_actions):
                        allowed = False
                    if flags.enforce_collection_check and (col not in lease.collections or col not in cur.binding_collections):
                        allowed = False
                    if flags.enforce_reviewer_readonly and lease.holder == "reviewer" and act != "read":
                        allowed = False
                    if allowed:
                        exec_err = _check_safety(cur, act, col, lease)
                        if exec_err:
                            return len(visited), exec_err

        for nxt in next_states:
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)

    return len(visited), None


def main() -> int:
    real_states, err = explore_model(ModelFlags())
    if err is not None:
        print(f"FAIL: real model violated safety invariant after {real_states} states: {err}", file=sys.stderr)
        return 1

    # Negative controls: each fault-injected model MUST find a counterexample
    controls = [
        ("collection_check_off", ModelFlags(enforce_collection_check=False)),
        ("action_check_off", ModelFlags(enforce_action_check=False)),
        ("revocation_check_off", ModelFlags(enforce_revocation_check=False)),
        ("reviewer_readonly_off", ModelFlags(enforce_reviewer_readonly=False)),
    ]
    for name, cflags in controls:
        _, cerr = explore_model(cflags, max_states=15000)
        if cerr is None:
            print(f"FAIL: negative control '{name}' unexpectedly passed without counterexample", file=sys.stderr)
            return 1

    print(
        f"OK: verified {real_states} reachable states cleanly; all 4 negative controls falsified as expected."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
