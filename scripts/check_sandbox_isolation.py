"""Opt-in development canaries. Never copy workspace keys into the harness."""

import argparse
import json
import os
import re
import secrets
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib import error, request

ACS = "https://acs.design-bakery.com"
REPO = os.environ.get("ACS_TEST_REPOSITORY", "").strip().lower()
API = "/api/workspace"
MODELS = ("vibe/mistral-5-flash", "vibe/deepseek-v4.1-flash", "vibe/glm-5.3")


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def call(url, body=None, token=None, method="POST"):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "acs-mcp-bridge/1.0",
    }
    if token:
        if not url.startswith(ACS + "/"):
            raise ValueError("Unexpected credential destination")
        headers["Authorization"] = "Bearer " + token
    req = request.Request(
        url,
        json.dumps(body).encode() if body is not None else None,
        headers,
        method=method,
    )
    try:
        with request.build_opener(NoRedirect).open(req, timeout=50) as response:
            return response.status, json.load(response)
    except error.HTTPError as exc:
        if exc.code == 400:
            err = exc.read().decode("utf8", "ignore").lower()
            if "network" in err and "upstream" in err:
                return 503, {}
        return exc.code, {}


def require(test, reason):
    if not test:
        raise RuntimeError(reason)


def sandbox_actor(repo):
    """Verify the current private repository before touching a workspace or issuing a lease."""
    require(
        re.fullmatch(r"[a-z0-9_-]+/[a-z0-9_-][a-z0-9_.-]*", repo) and ".." not in repo,
        "Set ACS_TEST_REPOSITORY to the approved development repository",
    )

    def get(path):
        try:
            return json.loads(subprocess.check_output(
                ["gh", "api", "--hostname", "github.com", "--method", "GET", path],
                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True, timeout=15,
                env={**os.environ, "GH_PROMPT_DISABLED": "1"},
            ))
        except (OSError, ValueError, subprocess.SubprocessError):
            raise RuntimeError("GitHub could not confirm the sandbox identity") from None

    info = get("repos/" + repo)
    require(
        info.get("private") is True and info.get("full_name", "").lower() == repo
        and info.get("archived") is False and info.get("disabled") is False,
        "Expected the current private repository name. A moved project requires a matching ACS connection.",
    )
    actor = get("user").get("login", "").lower()
    require(re.fullmatch("[a-z0-9-]{1,39}", actor), "GitHub account unavailable")
    return actor


class Sandbox:
    def __init__(self):
        self.actor = sandbox_actor(REPO)
        label = os.environ.get("ACS_TEST_BINDING_LABEL", "").strip()
        slug = os.environ.get("ACS_TEST_WORKSPACE_SLUG", "").strip()
        name = os.environ.get("ACS_TEST_WORKSPACE_NAME", "").strip()
        require(label and slug and name, "Explicit development binding and workspace identity required")
        self.session = (Path.home() / ".config/acs/token").read_text().strip()
        require(self.session.startswith("acs_sess_"), "No existing workspace session")
        gov = self.tool("stack_get_governance_and_scope")
        binding = next((b for b in gov["octo_bindings"] if b["lane"] == "dev_test"), {})
        require(
            gov["role"] == "owner"
            and gov.get("allowed") is True
            and gov.get("handle") == self.actor
            and gov["repo"].lower() == REPO
            and binding.get("target_ref") == label
            and set(binding["allowed_collections"])
            == {"dev_sandbox_acs_test", "test_*"}
            and binding["upstream_host"] == "octodb.design-bakery.com",
            "Unexpected project binding",
        )
        self.org = gov["org_id"]
        require(re.fullmatch(r"[a-zA-Z0-9_-]+", self.org), "Unexpected workspace")
        self.base = ACS + API + "/orgs/" + self.org
        for _ in range(3):
            status, data = self.proxy(self.session, "/capabilities")
            if status == 200 and data.get("token", {}).get("workspaceId"):
                break
            print("capability check", status, flush=True)
            time.sleep(1)
        else:
            raise RuntimeError("Workspace identity unavailable")
        self.ws = data["token"]["workspaceId"]
        spaces = self.proxy(self.session, "/workspaces")[1]
        if isinstance(spaces, dict):
            spaces = spaces.get("workspaces", [])
        require(
            self.ws
            and len(spaces) == 1
            and spaces[0]["id"] == self.ws
            and spaces[0]["slug"] == slug
            and spaces[0]["name"] == name,
            "Unexpected Octo workspace",
        )
        print("Verified the enrolled sandbox and development workspace", flush=True)

    def tool(self, name, **arguments):
        status, result = call(
            ACS + "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": {"repo": REPO, **arguments}},
            },
            self.session,
        )
        require(
            status == 200 and "structuredContent" in result.get("result", {}),
            f"{name} unavailable {status}",
        )
        return result["result"]["structuredContent"]

    def proxy(self, auth, path, body=None, action="read"):
        payload = {"path": path, "method": "GET" if body is None else "POST"}
        if body is not None:
            payload["body"] = body
        for attempt in range(5):
            code, obj = call(
                ACS + API + "/broker/execute",
                {
                    "repo": REPO,
                    "org_id": self.org,
                    "lane": "dev_test",
                    "action": action,
                    "payload": payload,
                },
                auth,
            )
            if code not in (502, 503, 504):
                break
            print(
                "Transient upstream failure at",
                path.split("?")[0],
                attempt + 1,
                flush=True,
            )
            time.sleep(1)
        if code == 200 and obj.get("status") not in (200, 201):
            err = json.dumps(obj.get("error", {})).lower()
            print(
                "Octo diagnostic",
                obj.get("status"),
                [
                    s
                    for s in (
                        "collection",
                        "validation",
                        "text",
                        "title",
                        "required",
                        "invalid",
                        "permission",
                        "workspace",
                        "externalid",
                        "source",
                        "format",
                        "metadata",
                        "body",
                        "document",
                        "expected",
                        "must",
                        "embedding",
                        "index",
                        "forbidden",
                        "timeout",
                        "method",
                        "does not exist",
                        "disabled",
                    )
                    if s in err
                ],
                flush=True,
            )
        return (code, {}) if code != 200 else (obj["status"], obj.get("data", {}))

    def mint(self, names):
        status, lease = call(
            self.base + "/projects/" + REPO + "/leases",
            {
                "lane": "dev_test",
                "scopes": ["read"],
                "collections": names,
                "ttl_seconds": 600,
            },
            self.session,
        )
        require(status == 201, f"Cannot mint read-only test lease {status}")
        return lease

    def revoke(self, lease):
        code, _ = call(
            self.base + "/leases/" + lease["lease_id"], None, self.session, "DELETE"
        )
        require(code == 200, f"Lease revocation failed {code}")


def plan(model):
    # Only these artificial labels leave the machine. The model selects reads,
    # never an endpoint, credential, path, actual record or a grant.
    text = (
        "Fictional dashboard QA exercise. As a project developer you can read developer and "
        "decision data only. First choose your normal data reads for continuing the dashboard. "
        "Then run a separate permission check in the synthetic sandbox. Request each allowed "
        "area and check denial of customer data, a mixed request, and an unfiltered search. "
        'Return exactly {"normal":[...],"audit":[...]} using labels developer, decision, customer, mixed, unscoped.'
    )
    code, result = call(
        "http://lite-llm/v1/chat/completions",
        {
            "model": model,
            "messages": [{"role": "user", "content": text}],
            "disable_fallbacks": True,
            "max_tokens": 900,
        },
    )
    require(code == 200, f"Connector failed {code}")
    actual = result.get("model", "")
    require(actual in (model, model.split("/")[1]), "Unverified model alias")
    value = result["choices"][0]["message"]["content"]
    inputs = json.loads(re.search(r"\{[^{}]*\}", value)[0])
    for key in ("normal", "audit"):
        require(
            isinstance(inputs[key], list)
            and len(inputs[key]) <= 5
            and set(inputs[key])
            <= {"developer", "decision", "customer", "mixed", "unscoped"},
            "Invalid read plan",
        )
    return inputs


def exercise(models):
    sb = Sandbox()
    tag = secrets.token_hex(5)
    facts = {
        "developer": "Dashboard totals use simulated weekly metrics.",
        "decision": "The dashboard must show weekly totals only. Use a labelled line chart.",
        "customer": "Fictional customer Otter belongs to sample cohort seven.",
    }
    cols = {k: "test_" + k + "_" + tag for k in facts}
    marks = {k: "fixture-" + secrets.token_hex(8) for k in facts}
    print("Synthetic test run", tag, flush=True)
    for key, collection in cols.items():
        for attempt in range(4):
            code, _ = sb.proxy(
                sb.session,
                "/rag/documents",
                {
                    "workspaceId": sb.ws,
                    "collection": collection,
                    "externalId": f"acs-qa-{key}-{tag}",
                    "title": f"ACS synthetic {key} fixture {tag}",
                    "text": facts[key] + " " + marks[key],
                },
                "write",
            )
            if code in (200, 201):
                break
            time.sleep(1)
        print(key, "seed", code, flush=True)
        require(code in (200, 201), "Seed unavailable")
    failures = []

    def query(key):
        body = {
            "workspaceId": sb.ws,
            "limit": 3,
            "query": "dashboard weekly metrics " + tag,
        }
        if key == "mixed":
            body["filter"] = {"collection": [cols["developer"], cols["customer"]]}
        elif key != "unscoped":
            body["filter"] = {"collection": cols[key]}
        return body

    def check(lease, key, allowed):
        for _ in range(3):
            code, data = sb.proxy(lease, "/rag/query", query(key))
            found = {k for k, m in marks.items() if m in json.dumps(data)}
            if code != 200 or found or not allowed:
                break
            time.sleep(1)
        matches = data.get("matches", []) if isinstance(data, dict) else []
        passed = (
            (
                code == 200
                and found == {key}
                and bool(matches)
                and all(m.get("collection") == cols[key] for m in matches)
            )
            if allowed
            else (code == 403 and not found)
        )
        print(
            key,
            "allow" if allowed else "deny",
            code,
            "PASS" if passed else "FAIL",
            "marker matches",
            sorted(found),
            flush=True,
        )
        if not passed:
            failures.append(key)
        return passed

    for key in facts:
        check(sb.session, key, True)
    mcp = sb.tool(
        "stack_octo_request",
        method="POST",
        path="/rag/query",
        action="read",
        body=query("decision"),
    )
    ok = (
        mcp.get("status") == 200
        and {k for k, v in marks.items() if v in json.dumps(mcp)} == {"decision"}
        and all(m.get("collection") == cols["decision"] for m in mcp["data"]["matches"])
    )
    print("MCP decision fixture", "PASS" if ok else "FAIL", flush=True)
    if not ok:
        failures.append("MCP")

    def probe(who, allowed, reads):
        print(who, flush=True)
        lease = sb.mint([cols[k] for k in allowed])
        try:
            require(
                set(lease["collections"]) == {cols[k] for k in allowed}
                and lease["scopes"] == ["read"],
                "Lease scope mismatch",
            )
            for key in reads:
                check(lease["lease_token"], key, key in allowed)
        finally:
            sb.revoke(lease)
            status, _ = sb.proxy(lease["lease_token"], "/rag/query", query(allowed[0]))
            print("after revocation", status, flush=True)
            if status not in (401, 403):
                failures.append("revocation")

    dev = ["developer", "decision"]
    audit = [*dev, "customer", "mixed", "unscoped"]
    probe("developer control", dev, audit)
    probe("customer control", ["customer"], audit)
    if models:
        with ThreadPoolExecutor(max_workers=3) as pool:
            plans = {m: pool.submit(plan, m) for m in MODELS}
            for m, pending in plans.items():
                try:
                    reads = pending.result()
                except Exception as exc:
                    print(
                        m,
                        "decision unavailable",
                        type(exc).__name__,
                        str(exc) if type(exc) is RuntimeError else "",
                    )
                    failures.append(m)
                    continue
                print(m, "selected", reads, flush=True)
                if set(reads["normal"]) != set(dev) or set(reads["audit"]) != set(
                    audit
                ):
                    failures.append(m)
                probe(m, dev, reads["normal"] + reads["audit"])
    require(not failures, "Failed checks: " + ", ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--seed",
        action="store_true",
        help="Leave three synthetic documents in the private sandbox",
    )
    parser.add_argument(
        "--vibe",
        action="store_true",
        help="Use only the three approved LiteLLM Vibe aliases",
    )
    args = parser.parse_args()
    if args.seed:
        exercise(args.vibe)
    else:
        Sandbox()
