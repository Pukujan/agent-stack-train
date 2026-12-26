"""GitHub delivery adapter for verified harness results on a dedicated review branch.

Trusted harness code supplies a staging allowlist, local check, body renderer and
a scoped memory writer. A result alone must never choose paths, commands or an
upstream. No methods for review approval, publishing or merging are provided.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from copy import copy
from pathlib import Path
from typing import Callable

from ._paths import ensure_continuity_importable, repo_root
from .bridge import project
from .key_broker import scrub_secret_variants
from .mcp_tools import stack_prepare_pr
from .progression import DEFAULT_TOTAL_SLICES, receipt_key, verified_source
from .workspace_store import normalize_repo

_CHECKPOINT = "checkpoints/CURRENT.md"


def _step(p: dict, kind: str) -> str:
    return receipt_key([p.get("project_scope", ""), p["repo"], p["parent_issue"], p["slice_number"], kind])


def review_scope(org: str, source: str) -> str:
    """A new verified revision may update a draft without reusing its earlier operation IDs."""
    return receipt_key(["review", org, source])


def _public(value):
    if scrub_secret_variants(value) != value:
        raise ValueError("Keep credentials out of delivery evidence")
    return value


def _review_credit(p: dict) -> str | None:
    """Only the enrolled review hook supplies a byline for Git history."""
    if not p.get("review_org"):
        return None
    review = p.get("review")
    role = review.get("role") if isinstance(review, dict) else None
    text = p.get("attribution")
    match = re.fullmatch(
        r"([A-Za-z0-9_-]{1,39}) using (Codex|Claude Code|Gemini CLI|Vibe|DeepSeek Harness|Antigravity), "
        r"model ([A-Za-z0-9]{1,24}(?:[._:/-][A-Za-z0-9]{1,24}){0,10}) \(self-reported\)\.",
        text if isinstance(text, str) else "",
    )
    if (
        not match
        or p.get("project_scope") != review_scope(p["review_org"], p["head_sha"])
        or match[1] != p["worker"]
        or role not in ("owner", "admin", "collaborator")
        or len(match[3]) > 96
        or re.search(r"(?:^|[._:/-])(?:sk[-_]|xox[abpr]-|AKIA|ASIA|AIza|eyJ)", match[3])
    ):
        raise ValueError("Expected the claiming account, enrolled app and a short model identifier")
    return _public(f"Prepared by {match[1]} ({role}) using {match[2]}, model {match[3]} (self-reported).")


def _fingerprint(item: dict) -> str:
    return hashlib.sha256(json.dumps([item.get("title"), item.get("body")]).encode()).hexdigest()


def _number(value) -> int:
    if type(value) is not int or value <= 0:
        raise RuntimeError("Missing GitHub receipt identifier")
    return value


def _checkpoint(p: dict, product: str, marker: str) -> str:
    return _public(
        f"# Current work\n\n## Active\n\n{p['summary']}\n\n"
        f"Parent #{p['parent_issue']}, task #{p['issue_number']}. {p['task_path']}\n\n"
        f"## Verified\n\n{p['checks'][0]['evidence']} Source commit {product}.\n\n"
        f"## Next atomic action\n\n{p['next']}\n\n{marker}\n"
    )


def checked(root: Path, *args: str, body: str | None = None) -> str:
    proc = subprocess.run(
        args, input=body, cwd=root, capture_output=True, text=True, timeout=60
    )
    if proc.returncode:
        raise RuntimeError(
            f"{args[0]} {args[1]} failed. Reconcile remote state before retrying."
        )
    return proc.stdout.strip()


class GitHubDelivery:
    def __init__(
        self,
        root: Path,
        repo: str,
        branch: str,
        files: list[str],
        *,
        check: list[str],
        render: Callable,
        save_decision: Callable,
        report_child: Callable | None = None,
        handoff: dict | None = None,
    ):
        self.root, self.repo, self.branch = root.resolve(), normalize_repo(repo), branch
        if (
            not files
            or not re.fullmatch(r"[a-zA-Z0-9]+/[a-zA-Z0-9_-]+", branch)
            or not check
            or not self.root.joinpath(".git").exists()
        ):
            raise ValueError(
                "A dedicated worktree, review branch and local checks are required"
            )
        self.files = sorted(set(files))
        for name in self.files:
            file = self.root / name
            if (
                not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_./-]*", name)
                or name == _CHECKPOINT
                or any(part.startswith(".") for part in name.split("/"))
                or file.resolve() != file
                or not file.is_file()
            ):
                raise ValueError(
                    "The delivery allowlist must name individual visible worktree files"
                )
        self.check, self.render, self.save_decision = check, render, save_decision
        self.report_child = report_child
        # The trusted hook supplies this from the accepted claim outside the agent result.
        self.handoff = dict(handoff) if handoff else None
        self.receipt = self.root / self.git(
            "rev-parse", "--git-path", "acs-checks.json"
        )
        self.target = project(root)
        self.verify_project()
        meta = self.api("")
        if (
            meta["full_name"].lower() != self.repo
            or not meta["private"]
            or meta["archived"]
        ):
            raise ValueError("Only an active private project is supported")
        self.base = meta["default_branch"]
        if self.branch == self.base:
            raise ValueError("Never write the default branch")

    def with_ownership(self, require_owner: Callable[[], None]) -> GitHubDelivery:
        """Keep this invocation's ownership check out of other runner contexts."""
        adapter = copy(self)
        adapter._guard = require_owner
        return adapter

    def _guard(self):
        raise PermissionError("A live claim is required for delivery")

    def git(self, *args: str) -> str:
        return checked(self.root, "git", *args)

    def api(self, suffix: str, data: dict | None = None) -> dict | list:
        path = f"repos/{self.repo}{suffix}"
        if data is None:
            return json.loads(checked(self.root, "gh", "api", path))
        self._guard()
        return json.loads(
            checked(self.root, "gh", "api", path, "--input", "-", body=json.dumps(data))
        )

    def verify_project(self):
        if (
            not self.target
            or self.target[0] != self.repo
            or project(self.root) != self.target
            or self.git("branch", "--show-current") != self.branch
            or self.git("remote", "get-url", "--push", "--all", "origin")
            != self.git("remote", "get-url", "origin")
        ):
            raise ValueError("Worktree or upstream changed")

    def digest(self):
        digests = {}
        for name in self.files:
            path = self.root / name
            if path.resolve() != path or not path.is_file():
                raise ValueError("A verified path changed")
            digests[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        return digests

    def _trailers(self, p: dict, key: str) -> str:
        # No credentials, commands or decision text in the recovery record.
        # The other machine supplies its own independently verified input.
        data = json.dumps([self.branch, verified_source(p)], sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(data.encode()).hexdigest()
        return f"ACS-Receipt: {key}\nACS-Source: {p['head_sha']}\nACS-Verified: {digest}"

    def _recover_commits(self, p: dict, head: str) -> tuple[str, str] | None:
        """Recognize our exact product/checkpoint chain, never a matching substring."""
        message = self.git("log", "-1", "--format=%B", head)
        commit_key = _step(p, "commit")
        checkpoint_key = _step(p, "checkpoint")
        last = next((k for k in (commit_key, checkpoint_key) if f"ACS-Receipt: {k}" in message.splitlines()), None)
        if not last:
            return None
        source = re.search(r"^ACS-Source: ([a-f0-9]{40}(?:[a-f0-9]{24})?)$", message, re.M)
        if not source or p["head_sha"] not in (source[1], head):
            raise RuntimeError("The review branch does not match the expected source")
        original = {**p, "head_sha": source[1]}

        def verify(sha, key, paths):
            parents = self.git("log", "-1", "--format=%P", sha).split()
            msg = self.git("log", "-1", "--format=%B", sha)
            if len(parents) != 1 or not msg.endswith("\n\n" + self._trailers(original, key)):
                raise RuntimeError("The Git receipt does not match the verified slice")
            changed = self.git("diff", "--no-renames", "--name-only", parents[0], sha, "--")
            if not changed or set(changed.splitlines()) - set(paths):
                raise RuntimeError("Unexpected files in the recovered commit")
            return parents[0]

        product = head
        if last == checkpoint_key:
            product = verify(head, checkpoint_key, [_CHECKPOINT])
            expected = _checkpoint(original, product, f"<!-- {checkpoint_key} -->")
            if self.git("show", f"{head}:{_CHECKPOINT}") != expected.strip():
                raise RuntimeError("The checkpoint does not match the verified handoff")
        if product == source[1] or verify(product, commit_key, self.files) != source[1]:
            raise RuntimeError("The product commit has a different source")
        paths = self.files + ([_CHECKPOINT] if last == checkpoint_key else [])
        if self.git("status", "--porcelain", "--", *paths):
            raise RuntimeError("The verified worktree differs from its Git receipt")
        return source[1], product

    def recover(self, result: dict) -> dict:
        """Resolve a retry from a fresh clone of the pushed review branch."""
        self.verify_project()
        if self.target != (result["repo"], result["issue_number"]) or self.digest() != result["verified_files"]:
            raise ValueError("Issue or verified files changed")
        _public(result)
        actor = checked(self.root, "gh", "api", "user", "--jq", ".login")
        if actor.lower() != result["worker"].lower():
            raise PermissionError("GitHub and the claiming actor differ")
        head = self.git("rev-parse", "HEAD")
        prior = self._recover_commits(result, head)
        if not prior and head != result["head_sha"]:
            raise RuntimeError("Another commit changed the expected base")
        source = prior[0] if prior else head
        result = {**result, "head_sha": source}
        _review_credit(result)
        # A stale checkout must not recreate commits that may already be
        # present on the pushed branch. Resume from that branch's actual tip.
        remote = self.git("ls-remote", "--heads", "origin", "refs/heads/" + self.branch).split()
        if remote and remote[0] not in (source, head):
            raise RuntimeError("Remote changed. Review the new head.")
        return result

    def can_resume(self, result: dict) -> bool:
        """A clean checkout is resumable only at an exact, verified receipt."""
        result = {"total_slices": DEFAULT_TOTAL_SLICES, **result}
        return self.recover(result)["head_sha"] != self.git("rev-parse", "HEAD")

    def _commit(
        self, p: dict, key: str, paths: list[str], subject: str, parent: str
    ) -> dict:
        head = self.git("rev-parse", "HEAD")
        marker = self._trailers(p, key)
        if head != parent:
            if (
                not self.git("log", "-1", "--format=%B").endswith("\n\n" + marker)
                or self.git("rev-parse", "HEAD^") != parent
            ):
                raise RuntimeError("Another commit changed the expected base")
        else:
            # Leave Git authorship and the recovery suffix intact. A different
            # app may finish delivery later without rewriting either commit.
            credit = _review_credit(p)
            paragraphs = ["-m", _public(subject)]
            if credit:
                paragraphs.extend(["-m", credit])
            if set(self.git("diff", "--cached", "--name-only").splitlines()) - set(
                paths
            ):
                raise RuntimeError("Unrelated staged changes")
            self._guard()
            self.git("add", "--", *paths)
            if not self.git("diff", "--cached", "--name-only"):
                raise RuntimeError("No matching changes or delivery receipt")
            self._guard()
            self.git("commit", *paragraphs, "-m", marker, "--", *paths)
            head = self.git("rev-parse", "HEAD")
        return {"sha": head}

    def _comments(self, number: int):
        path = f"/issues/{_number(number)}/comments"
        page = 1
        while True:
            comments = self.api(path + f"?per_page=100&page={page}")
            if not isinstance(comments, list):
                raise RuntimeError("Could not confirm previous GitHub receipts")
            yield from comments
            if len(comments) < 100:
                break
            page += 1

    def _comment(self, number: int, text: str, marker: str, *, existing=None) -> dict:
        body = _public(text + "\n\n" + marker)
        rows = self._comments(number) if existing is None else existing
        matches = [item for item in rows if marker in (item.get("body") or "")]
        if len(matches) > 1:
            raise RuntimeError("Multiple comments claim the same delivery receipt")
        comment = matches[0] if matches else self.api(f"/issues/{_number(number)}/comments", {"body": body})
        if comment["user"]["login"].lower() != self.actor.lower() or comment["body"] != body:
            raise RuntimeError("A GitHub receipt was changed by another writer")
        # Never relay links or text supplied by a remote comment to another sink.
        ident = _number(comment["id"])
        return {"url": f"https://github.com/{self.repo}/issues/{number}#issuecomment-{ident}", "id": ident}

    def _prior_review(self, p: dict) -> dict | None:
        """A prior receipt on this issue binds draft edits to an exact previous body."""
        handoff = self.handoff
        if handoff and (handoff["org_id"] != p.get("review_org") or handoff["repo"] != self.repo
                        or handoff["issue_number"] != p["issue_number"] or handoff["draft_head"] != p["head_sha"]
                        or handoff["parent_issue"] != p["parent_issue"] or handoff["revision"] >= p["revision"]):
            raise RuntimeError("The released handoff does not match this task")
        prior = p
        if p.get("review_org"):
            origin = re.search(r"^ACS-Source: ([a-f0-9]{40})$",
                               self.git("log", "-1", "--format=%B", p["head_sha"]), re.M)
            if not origin:
                return None
            prior = {**p, "project_scope": review_scope(p["review_org"], origin[1])}
        matches = []
        writer = handoff["writer"] if handoff else self.actor
        for row in self._comments(p["issue_number"]):
            if row["user"]["login"].lower() != writer.lower():
                continue
            match = re.search(
                r"\n<!-- ACS-Draft: (\d+) ([0-9a-f]{40,64}) (\d+) ([0-9a-f]{64}) -->"
                r"\n\n<!-- (acs-[0-9a-f]{64}) -->\Z", row["body"],
            )
            if match and match[2] == p["head_sha"] and match[5] == _step(
                {**prior, "slice_number": int(match[1])}, "issue_receipt"
            ):
                if handoff and (row["id"] != handoff["comment_id"] or int(match[3]) != handoff["pr_number"]
                                or match[4] != handoff["fingerprint"]):
                    raise RuntimeError("The prior issue comment differs from the released receipt")
                matches.append({"number": int(match[3]), "fingerprint": match[4]})
        if len(matches) > 1 or handoff and not matches:
            raise RuntimeError("Expected exactly one matching issue handoff")
        return matches[0] if matches else None

    def _reviews(self):
        owner = self.repo.split("/")[0]
        prs = self.api(f"/pulls?state=all&head={owner}:{self.branch}&per_page=100")
        if not isinstance(prs, list) or len(prs) > 1 or (not prs and self.handoff):
            raise RuntimeError("Expected a single review for the branch")
        return prs

    def _confirm_draft(self, draft, head, number, fingerprint):
        opener = self.handoff["opened_by"] if self.handoff else self.actor
        source = draft.get("head") or {}
        if (draft.get("number") != number or _fingerprint(draft) != fingerprint
                or draft.get("state") != "open" or draft.get("draft") is not True
                or draft.get("merged_at") or draft.get("merged")
                or source.get("sha") != head or source.get("ref") != self.branch
                or source.get("repo", {}).get("full_name", "").lower() != self.repo
                or draft.get("user", {}).get("login", "").lower() != opener.lower()
                or draft.get("base", {}).get("ref") != self.base):
            raise RuntimeError("Branch already has a different review")
        if self.handoff:
            if number != self.handoff["pr_number"]:
                raise RuntimeError("The released review number changed")
            page = 1
            while True:
                reviews = self.api(f"/pulls/{_number(number)}/reviews?per_page=100&page={page}")
                if not isinstance(reviews, list) or any(item.get("state") == "APPROVED" for item in reviews):
                    raise RuntimeError("Cannot change an approved or unconfirmed review")
                if len(reviews) < 100:
                    break
                page += 1

    def __call__(self, kind: str, p: dict, key: str) -> dict:
        self.verify_project()
        if (
            self.target != (p["repo"], p["issue_number"])
            or self.digest() != p["verified_files"]
        ):
            raise ValueError("Issue or verified files changed")
        self.actor = checked(self.root, "gh", "api", "user", "--jq", ".login")
        if self.actor.lower() != p["worker"].lower():
            raise PermissionError("GitHub and the claiming actor differ")
        r = p["receipts"]
        marker = f"<!-- {key} -->"
        if kind == "commit":
            head = self.git("rev-parse", "HEAD")
            if head != p["head_sha"]:
                prior = self._recover_commits(p, head)
                if prior:
                    return {"sha": prior[1]}
            if p.get("review_org"):
                self._check_draft(p)
            checked(self.root, *self.check)
            self.verify_project()
            if self.digest() != p["verified_files"]:
                raise ValueError("The check modified verified files")
            return self._commit(p, key, self.files, p["subject"], p["head_sha"])
        if kind == "checkpoint":
            checkpoint = _CHECKPOINT
            target = self.root / checkpoint
            if target.resolve() != target or target.is_symlink():
                raise ValueError("Checkpoint must stay in this worktree")
            if self.git("rev-parse", "HEAD") == r["commit"]["sha"]:
                text = _checkpoint(p, r["commit"]["sha"], marker)
                if self.git("status", "--porcelain", "--", checkpoint):
                    if not target.is_file() or target.read_text(encoding="utf-8") != text:
                        raise ValueError("A local checkpoint is pending")
                else:
                    self._guard()
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(text, encoding="utf-8")
            return self._commit(
                p,
                key,
                [checkpoint],
                f"Reviewers can resume the work on another machine (Refs #{p['issue_number']})",
                r["commit"]["sha"],
            )
        head = r["checkpoint"]["sha"]
        if self.git("rev-parse", "HEAD") != head:
            raise ValueError("Local head changed")
        if kind == "push":
            ref = "refs/heads/" + self.branch
            remote = self.git("ls-remote", "--heads", "origin", ref).split()
            if not remote or remote[0] != head:
                if remote and remote[0] != p["head_sha"]:
                    raise RuntimeError("Remote changed. Review the new head.")
                if p.get("review_org"):
                    self._check_draft(p)
                self._guard()
                self.git("push", "origin", f"{head}:{ref}")
            if self.git("ls-remote", "--heads", "origin", ref).split()[0] != head:
                raise RuntimeError("Unconfirmed remote branch")
            return {"sha": head}
        remote = self.git("ls-remote", "--heads", "origin", "refs/heads/" + self.branch).split()
        if not remote or remote[0] != head:
            raise RuntimeError("Remote changed. Review the new head.")
        if kind == "pr_card":
            ensure_continuity_importable(repo_root())
            from continuity.verification_receipt import SCHEMA, load, redact, render, run_check

            self._guard()
            status, entry = run_check(
                self.receipt, p["checks"][0]["name"], self.check, cwd=self.root
            )
            self.verify_project()
            if (
                status
                or load(self.receipt)["commit"] != head
                or self.digest() != p["verified_files"]
            ):
                raise RuntimeError("Checks did not pass for this revision")
            # Publish only the current check. An old receipt file may contain
            # unrelated checks, private machine paths or other untrusted text.
            command = " ".join(Path(arg).name if Path(arg).is_absolute() else arg for arg in self.check)
            entry["command"] = redact(command, self.root)
            evidence = {"schema": SCHEMA, "commit": head, "checks": [entry]}
            prs = self._reviews()
            opener = self.actor
            association = None
            rendered = p
            if self.handoff:
                from continuity.pr_card import ASSOCIATION_ROLES
                opener = self.handoff["opened_by"]
                association = prs[0].get("author_association")
                if association not in ASSOCIATION_ROLES:
                    raise RuntimeError("Unknown GitHub author role")
                rendered = {**p, "review": {**p["review"], "role": ASSOCIATION_ROLES[association]}}
            body = (
                self.render(rendered, head, opener)
                + "\n\n"
                + render(evidence)
            )
            digest = _fingerprint({"title": p["summary"], "body": body})
            body = _public(f"{body}\n\n<!-- ACS-Card: {digest} -->\n\n{marker}")
            review = stack_prepare_pr(
                {
                    "branch": self.branch,
                    "body": body,
                    "author": opener,
                    **({"association": association} if association else {}),
                    "changed_files": self.files,
                    "private_repo": True,
                }
            )
            if not review["ok"]:
                raise ValueError(review["errors"])
            pr = next((item for item in prs if marker in (item["body"] or "")), None)
            previous = self._prior_review(p) if self.handoff else p.get("prior_review")
            if pr is None and prs:
                # Update only an unchanged draft we created on the immediately
                # preceding verified head. A manual edit belongs to its author.
                prior = prs[0]
                previous = previous or self._prior_review(p)
                if not previous:
                    raise RuntimeError("Branch already has a different review")
                self._confirm_draft(prior, head, previous["number"], previous["fingerprint"])
                self._guard()
                pr = json.loads(
                    checked(
                        self.root,
                        "gh",
                        "api",
                        f"repos/{self.repo}/pulls/{_number(prior['number'])}",
                        "--method",
                        "PATCH",
                        "--input",
                        "-",
                        body=json.dumps({"body": body, "title": p["summary"]}),
                    )
                )
            elif pr is None:
                if previous:
                    raise RuntimeError("The earlier review went missing")
                pr = self.api(
                    "/pulls",
                    {
                        "head": self.branch,
                        "base": self.base,
                        "draft": True,
                        "title": p["summary"],
                        "body": body,
                    },
                )
            if (
                pr["head"]["sha"] != head
                or not pr["draft"]
                or pr["state"] != "open"
                or pr.get("user", {}).get("login", "").lower() != opener.lower()
                or pr.get("base", {}).get("ref") != self.base
                or pr["head"].get("ref") != self.branch
                or pr["head"].get("repo", {}).get("full_name", "").lower() != self.repo
                or pr.get("title") != p["summary"]
            ):
                raise RuntimeError("Expected an open draft on this exact commit")
            original, separator, suffix = pr["body"].rpartition("\n\n<!-- ACS-Card: ")
            recorded = _fingerprint({"title": pr["title"], "body": original})
            if not separator or suffix != f"{recorded} -->\n\n{marker}":
                raise RuntimeError("The draft changed after delivery")
            number = _number(pr["number"])
            if self.handoff:
                self._confirm_draft(pr, head, number, _fingerprint(pr))
            return {
                "url": f"https://github.com/{self.repo}/pull/{number}",
                "number": number,
                "warnings": review["warnings"],
                "fingerprint": _fingerprint(pr),
            }
        if p.get("review_org"):
            # The journal may have cached an old review before a restart.
            prs = self._reviews()
            if not prs:
                raise RuntimeError("The draft disappeared")
            self._confirm_draft(prs[0], head, r["pr_card"]["number"], r["pr_card"]["fingerprint"])
        url = r["pr_card"]["url"]
        link = f"[{head}](https://github.com/{self.repo}/commit/{head})"
        if kind == "issue_receipt":
            return self._comment(
                p["issue_number"],
                f"{p['summary']}\n\n{p['checks'][0]['evidence']} "
                f"[The draft]({url}) and [handoff](https://github.com/{self.repo}/blob/{head}/checkpoints/CURRENT.md) "
                f"cover {link}. The draft identifies the writer. Owner approval is pending.\n"
                f"<!-- ACS-Draft: {p['slice_number']} {head} {r['pr_card']['number']} {r['pr_card']['fingerprint']} -->",
                marker,
            )
        if kind == "decision":
            self._guard()
            return self.save_decision(p, key)
        if kind == "parent_progress":
            shared = None
            if self.report_child is not None:
                self._guard()
                shared = _number(self.report_child(p))
                if shared > p["total_slices"]:
                    raise ValueError("More reported children than the confirmed GitHub plan")
            comments = list(self._comments(p["parent_issue"]))
            parts = {p["slice_number"]}
            prior_count = None
            for row in comments:
                if row["user"]["login"].lower() != self.actor.lower():
                    continue
                match = re.search(
                    r"\n<!-- ACS-Part: ([1-9]\d{0,15}) ([1-9]\d{0,15}) -->"
                    r"\n\n<!-- (acs-[0-9a-f]{64}) -->\Z", row["body"],
                )
                if not match:
                    continue
                part, reported = int(match[1]), int(match[2])
                if (max(part, reported) > p["total_slices"]
                        or match[3] != _step({**p, "slice_number": part}, "parent_progress")):
                    continue
                parts.add(part)
                if part == p["slice_number"]:
                    prior_count = reported
            count = shared if shared is not None else max(p["completed_slices"], len(parts))
            # A sibling may have landed since the first write. Confirm the
            # historical receipt verbatim, but return the latest known count.
            reported = prior_count or count
            receipt = self._comment(
                p["parent_issue"],
                f"At this handoff, the team had reported {reported} of "
                f"{p['total_slices']} parts for review. [Task update]({r['issue_receipt']['url']}) · "
                f"[Draft]({url}) · {link}. Approval and merge are pending.\n"
                f"<!-- ACS-Part: {p['slice_number']} {reported} -->",
                marker, existing=comments,
            )
            return {**receipt, "completed_slices": count}
        raise ValueError("Unknown journal action")

    def _check_draft(self, p):
        """Check both the released issue receipt and the current draft before advancing it."""
        prs = self._reviews()
        if not prs:
            return
        prior = self._prior_review(p)
        if not prior:
            raise RuntimeError("Branch already has a different review")
        self._confirm_draft(prs[0], p["head_sha"], prior["number"], prior["fingerprint"])
