"""Local delivery journal for verified slices of a parent issue.

One SQLite file is shared by the project's runners. The harness verifies checks
and supplies live ownership and delivery callbacks. A sink must reconcile its
idempotency key *before* writing. It may have succeeded just before a crash.
Completing delivery does not approve, merge or close anything.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from .workspace_store import normalize_repo

DEFAULT_TOTAL_SLICES = 10
_STEPS = ("commit", "checkpoint", "push", "pr_card", "issue_receipt")
_REQUIRED = {
    "repo", "parent_issue", "issue_number", "worker", "slice_number",
    "revision", "head_sha", "summary", "checks",
}


def _dump(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)


def receipt_key(parts: list) -> str:
    """Stable identity of a delivery step across claim revisions and machines."""
    return "acs-" + hashlib.sha256(_dump(parts).encode()).hexdigest()


def verified_source(result: dict) -> dict:
    """The claim is checked live. It is not part of the work being delivered."""
    return {k: v for k, v in result.items()
            if k not in {"revision", "attribution", "subject", "completed_slices", "receipts", "prior_review"}}


def _validate(result: dict) -> dict:
    """Treat the verified harness result as immutable, including its source revision."""
    if not isinstance(result, dict) or not _REQUIRED <= result.keys():
        raise ValueError("A verified slice needs its project, claim, source revision and check evidence")
    if result.keys() & {"subject", "completed_slices", "receipts", "prior_review"}:
        raise ValueError("The journal supplies the subject, counts and receipts")
    result = dict(result, repo=normalize_repo(result["repo"]))
    result.setdefault("total_slices", DEFAULT_TOTAL_SLICES)
    if "project_scope" in result:
        scope = result["project_scope"]
        if not isinstance(scope, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", scope):
            raise ValueError("Use a stable project scope identifier")
    for key in ("parent_issue", "issue_number", "revision", "slice_number", "total_slices"):
        if type(result[key]) is not int or not 1 <= result[key] < 2**53:
            raise ValueError(f"Expected a positive integer for {key}")
    if result["slice_number"] > result["total_slices"] or result["issue_number"] == result["parent_issue"]:
        raise ValueError("Use a child issue and a slice number within this parent's declared total")
    if not isinstance(result["worker"], str) or not re.fullmatch(r"[\w.@:-]{1,128}", result["worker"]):
        raise ValueError("A stable worker identifier is required")
    if not isinstance(result["head_sha"], str) or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", result["head_sha"]):
        raise ValueError("A full Git object ID is required")
    if not isinstance(result["summary"], str) or not result["summary"].strip():
        raise ValueError("Describe what changed")
    if not isinstance(result["checks"], list) or not result["checks"]:
        raise ValueError("At least one verified check is required")
    for check in result["checks"]:
        if (not isinstance(check, dict) or check.get("passed") is not True
                or any(not isinstance(check.get(k), str) or not check[k].strip() for k in ("name", "evidence"))):
            raise ValueError("Every check must have a name, passing result and evidence")
    decision = result.get("decision")
    if decision is not None and (not isinstance(decision, dict) or not decision):
        raise ValueError("A decision must be a nonempty object")
    return json.loads(_dump(result))


@contextmanager
def _lock(path: Path) -> Iterator[None]:
    """An empty SQLite lock file is portable and releases on process death."""
    guard = sqlite3.connect(path, timeout=90)
    try:
        try:
            guard.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            raise BlockingIOError("Another worker is delivering this project update") from None
        yield
    finally:
        guard.close()


class Progression:
    """Each runner opens its own context manager against the same local file."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=20)
        self.db.row_factory = sqlite3.Row
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS progression_slices (
                scope TEXT NOT NULL, repo TEXT NOT NULL, parent INTEGER NOT NULL,
                slice INTEGER NOT NULL, total INTEGER NOT NULL, result TEXT NOT NULL, receipts TEXT NOT NULL DEFAULT '{}',
                pending_kind TEXT, pending_payload TEXT, complete INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (scope, repo, parent, slice)
            )
        """)

    def __enter__(self) -> Progression:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        self.db.close()

    def pending(self) -> list[dict]:
        """Replay each original input via advance, including after a process restart."""
        return [json.loads(row[0]) for row in self.db.execute(
            """SELECT result FROM progression_slices WHERE complete=0
               ORDER BY (pending_kind='parent_progress') DESC, rowid"""
        )]

    def _count(self, scope: str, repo: str, parent: int) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM progression_slices WHERE scope=? AND repo=? AND parent=? AND complete=1",
            (scope, repo, parent),
        ).fetchone()[0]

    @contextmanager
    def _worker(self, result: dict) -> Iterator[Path]:
        # Independent runners may deliver concurrently. Same-issue writers
        # and exact retries serialize, even across separate processes.
        project = _dump([result.get("project_scope", ""), result["repo"], result["parent_issue"]])
        prefix = hashlib.sha256(project.encode()).hexdigest()[:24]
        locks = self.path.with_name(self.path.name + ".locks") / prefix
        locks.mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            for field in ("slice_number", "issue_number", "worker"):
                name = hashlib.sha256(str(result[field]).encode()).hexdigest()[:24]
                stack.enter_context(_lock(locks / f"{field}-{name}"))
            yield locks

    def advance(
        self, result: dict, *, owns: Callable[[dict], bool], emit: Callable[[str, dict, str], dict],
    ) -> dict:
        """Deliver in order. A raised exception leaves the first unconfirmed action pending."""
        result = _validate(result)
        source = _dump(result)
        repo, parent, number = result["repo"], result["parent_issue"], result["slice_number"]
        scope = result.get("project_scope", "")
        total = result["total_slices"]
        key = (scope, repo, parent, number)
        kinds = [*_STEPS]
        if result.get("decision"):
            kinds.append("decision")
        kinds.append("parent_progress")
        title = " ".join(result["summary"].split())[:76].rstrip()
        subject = f"{title} (Refs #{result['issue_number']})"

        def require_owner() -> None:
            if owns(json.loads(source)) is not True:
                raise PermissionError("The runner no longer owns this issue at the verified revision")

        with self._worker(result) as locks:
            require_owner()
            # A new checkout may already contain the pushed checkpoint. Only
            # the trusted adapter may resolve its original verified source.
            if callable(getattr(type(emit), "recover", None)):
                recovered = emit.recover(json.loads(source))
                if recovered != {**result, "head_sha": recovered.get("head_sha")}:
                    raise ValueError("Recovery changed the verified work")
                result = _validate(recovered)
                source = _dump(result)
                require_owner()
            # A verification command or a network lookup can outlive the
            # claim. Recheck just before a write inside a multi-step adapter.
            if callable(getattr(type(emit), "with_ownership", None)):
                emit = emit.with_ownership(require_owner)
            with self.db:
                self.db.execute(
                    """INSERT OR IGNORE INTO progression_slices(scope,repo,parent,slice,total,result)
                       VALUES(?,?,?,?,?,?)""", (*key, total, source),
                )
                if self.db.execute(
                    "SELECT 1 FROM progression_slices WHERE scope=? AND repo=? AND parent=? AND total!=?",
                    (scope, repo, parent, total),
                ).fetchone():
                    raise ValueError("The declared total differs from earlier slices of this parent")
                row = self.db.execute(
                    "SELECT * FROM progression_slices WHERE scope=? AND repo=? AND parent=? AND slice=?", key
                ).fetchone()
                if row["result"] != source:
                    previous = json.loads(row["result"])
                    if (result["revision"] <= previous["revision"]
                            or verified_source(previous) != verified_source(result)):
                        raise ValueError("The slice already has different verified input")
                    # A new live owner of the same verified work must use its
                    # own claim revision for pending calls (including memory).
                    payload = row["pending_payload"]
                    if payload is not None:
                        payload = _dump({**json.loads(payload), "revision": result["revision"]})
                    self.db.execute(
                        """UPDATE progression_slices SET result=?,pending_payload=?
                           WHERE scope=? AND repo=? AND parent=? AND slice=?""",
                        (source, payload, *key),
                    )
                    row = self.db.execute(
                        "SELECT * FROM progression_slices WHERE scope=? AND repo=? AND parent=? AND slice=?", key
                    ).fetchone()
            prior_review = None
            for prior in self.db.execute(
                """SELECT result, receipts FROM progression_slices WHERE scope=? AND repo=? AND parent=?
                   AND complete=1 AND slice!=? ORDER BY rowid DESC""", key,
            ):
                previous = json.loads(prior["receipts"])
                if (json.loads(prior["result"])["issue_number"] == result["issue_number"]
                        and previous["push"].get("sha") == result["head_sha"]):
                    prior_review = previous["pr_card"]
                    break
            receipts = json.loads(row["receipts"])
            pending = row["pending_payload"]
            for kind in kinds:
                if kind in receipts:
                    continue
                final = kind == "parent_progress"
                with ExitStack() as stack:
                    if final:
                        stack.enter_context(_lock(locks / "rollup"))
                        # An unacknowledged update might already be visible. Confirm it
                        # before another slice can publish the same or an older count.
                        earlier = self.db.execute(
                            """SELECT slice FROM progression_slices
                               WHERE scope=? AND repo=? AND parent=? AND pending_kind='parent_progress' AND slice!=?""",
                            key,
                        ).fetchone()
                        if earlier:
                            raise BlockingIOError(f"Resume parent update for slice {earlier['slice']} first")
                    if pending is None:
                        pending = _dump({
                            **result, "subject": subject, "receipts": receipts,
                            "completed_slices": self._count(scope, repo, parent) + int(final),
                            "total_slices": total, "prior_review": prior_review,
                        })
                        with self.db:
                            self.db.execute(
                                """UPDATE progression_slices SET pending_kind=?,pending_payload=?
                                   WHERE scope=? AND repo=? AND parent=? AND slice=?""",
                                (kind, pending, *key),
                            )
                    request_id = receipt_key([*key, kind])
                    require_owner()
                    receipt = emit(kind, json.loads(pending), request_id)
                    if (not isinstance(receipt, dict) or not receipt
                            or receipt.get("ok", True) is not True or receipt.get("error")):
                        raise ValueError(f"Missing confirmation for {kind}")
                    receipts[kind] = json.loads(_dump(receipt))
                    with self.db:
                        self.db.execute(
                            """UPDATE progression_slices SET receipts=?,pending_kind=NULL,pending_payload=NULL,complete=?
                               WHERE scope=? AND repo=? AND parent=? AND slice=?""",
                            (_dump(receipts), int(final), *key),
                        )
                    pending = None
            completed = self._count(scope, repo, parent)
            confirmed = receipts["parent_progress"].get("completed_slices")
            if type(confirmed) is int and completed < confirmed <= total:
                completed = confirmed
            return {"state": "complete", "receipts": receipts,
                    "completed_slices": completed, "total_slices": total}
