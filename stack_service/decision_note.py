"""A pending engineering note is never an approved or superseding graph decision."""

from __future__ import annotations

import hashlib
import json

from .coordination import stack_coordinate_task
from .key_broker import scrub_secret_variants
from .project_context import scoped_memory


def save_note(args, access, handle, broker, repo, live, plan, key):
    org = live["org_id"]
    issue = args["issue_number"]
    revision = args.get("expected_revision")
    if type(revision) is not int or revision < 1 or broker is None:
        raise PermissionError(
            "An active project claim and a development binding are required"
        )

    def check_claim():
        state = stack_coordinate_task(
            {"repo": repo, "action": "status", "issue_number": issue}, access=access
        )
        if not (
            state["owned_by_me"]
            and state["revision"] == revision
            and state["org_id"] == org
        ):
            raise PermissionError("The issue is no longer owned at this revision")

    check_claim()
    memory = scoped_memory(
        handle,
        broker,
        repo,
        live,
        "",
        collection=str(args.get("collection") or "").strip(),
        read=False,
        graph=False,
    )
    if not memory.collection:
        raise PermissionError("No development decision collection in scope")
    doc = plan["document"]
    secrets = (
        *broker.all_upstream_secrets(),
        access.get("github_token") or "",
        access.get("_runner_token") or "",
        access.get("octo_key") or "",
    )
    if (
        len(doc["text"]) > 4000
        or scrub_secret_variants(doc, secrets, mask_acs_tokens=True) != doc
    ):
        raise ValueError("Use a short plain decision without credentials")
    meta = {
        **doc["metadata"],
        "repo": repo,
        "status": "pending",
        "issue": issue,
        "author": handle,
    }
    # Stable, content-addressed external IDs allow exact retries without
    # overwriting an accepted decision. No reserved namespace is touched.
    source = json.dumps([org, repo, issue, key, doc], sort_keys=True)
    external = "acs-note-" + hashlib.sha256(source.encode()).hexdigest()
    lease = broker.mint_lease(
        handle,
        org,
        repo,
        lane="dev_test",
        scopes=["read", "write"],
        collections=[memory.collection],
        ttl_seconds=min(60, live["lease_policy"]["ttl_seconds"]),
    )
    try:
        caps = broker.execute_brokered(
            lease["lease_token"],
            org,
            repo,
            lane="dev_test",
            action="read",
            payload={"method": "GET", "path": "/capabilities"},
        )
        data = caps.get("data") or {}
        workspace = (data.get("token") or {}).get("workspaceId")
        if (
            caps.get("status") != 200
            or not workspace
            or data.get("workspaceId", workspace) != workspace
        ):
            raise RuntimeError("Development workspace not confirmed")
        check_claim()
        reply = broker.execute_brokered(
            lease["lease_token"],
            org,
            repo,
            lane="dev_test",
            action="write",
            payload={
                "method": "POST",
                "path": "/rag/documents",
                "body": {
                    **doc,
                    "metadata": meta,
                    "collection": memory.collection,
                    "workspaceId": workspace,
                    "externalId": external,
                },
            },
        )
        if reply.get("status") not in (200, 201):
            raise RuntimeError("Octo did not confirm note storage")
        return {
            "applied": True,
            "status": "pending",
            "external_id": external,
            "issue_number": issue,
            "collection": memory.collection,
            "repo": repo,
            "graph_updated": False,
        }
    finally:
        broker.revoke_lease(handle, org, lease["lease_id"])
