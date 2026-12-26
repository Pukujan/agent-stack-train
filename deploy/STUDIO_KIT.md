# Keeping Studio Kit available during a checkout replacement

A directory bind can keep pointing at an old checkout after the host replaces it. The edge stack gives the running ACS service a read-only snapshot volume. Only the short-lived `studio-kit-refresh` job mounts the current checkout. It runs without network access or application credentials, reads only published MCP resources, and validates the UX guide and rules before switching the active snapshot. It keeps the previous generation for readers already using it.

The first migration from a direct bind needs a managed Komodo rollout with both Compose files. An empty or invalid source fails that rollout’s startup check. Once migrated, run the refresh job after each successful Studio Kit checkout update. Use the same Compose project, files and environment as the managed ACS stack so the job sees the service’s volume. These commands describe the owner-managed job in the `deploy` directory.

```sh
docker compose -f compose.yml -f compose.edge.yml run --rm --no-deps studio-kit-refresh --verify
docker compose -f compose.yml -f compose.edge.yml run --rm --no-deps studio-kit-refresh --refresh
docker compose -f compose.yml -f compose.edge.yml run --rm --no-deps studio-kit-refresh --verify
```

Verification returns 0 for a match, 1 for a missing or stale snapshot and 2 when validation or locking fails. Run the refresh on a mismatch, then verify again. A missing source directory fails at the Compose bind step. Each invocation uses a fresh mount and leaves ACS running. The published files stay in the private Docker volume. The service health check confirms readable UX guidance and workspace availability. Only verification compares the snapshot with the latest checkout.
