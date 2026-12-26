# Command Center writing context

“Write a short post about the station update” routes an ACS task to draft guidance. A signed-in teammate can also receive a story title, summary, source links and site guidance when the server has an approved story for that project. ACS never asks Command Center to generate, save or publish a draft. Publishing permissions stay unchanged.

## Approving one story for a project

The server reads `ACS_EDITORIAL_PROJECTS` as a JSON object. Each key is the exact lowercase ACS organization ID, a colon, and the lowercase GitHub repository name including its owner. This fictional example enables one story for two roles.

```json
{
  "lab:studio/sample": {
    "site": "nyc-map-agent",
    "slug": "station-update",
    "roles": ["owner", "collaborator"],
    "source_hosts": ["transit.example.org"],
    "vault_item": "editorial_fixture"
  }
}
```

The mapping is off by default. It belongs in server configuration. A project's working tree, task text and tool arguments cannot select the story or credential. Approval covers the **current contents** of the selected moment and its site brief for every listed role with live project access. Changing the slug changes the selected story. A mapping applies to writing requests across that project, so a writer still needs to check that the story fits the request.

* `site` must be `design-bakery`, `nyc-map-agent`, `octo` or `owlswift`. The returned moment must have exactly that project ID and the configured slug.
* `roles` lists approved effective project roles. An owner or admin needs an explicit entry too.
* `source_hosts` lists exact, approved public hostnames in lowercase. ACS returns up to three plain HTTPS links present on the moment and in the pack's verified URL list. It excludes credentials, query strings, fragments and wildcard hosts. ACS does not open the links or independently verify claims.
* `vault_item` is a label for a preconfigured Command Center bearer credential. The server account needs the Octo Vault helper at `~/.local/bin/octo-vault` and permission to proxy the story-pack request. No secret belongs in this mapping.

## What crosses the boundary

Writing intent is matched locally. The only Command Center request is `POST https://content.design-bakery.com/api/editorial/story-pack` through Octo Vault. The body contains the approved slug, a one-site list, `storyMode` set to `spotlight` and `ragTopK` set to 1. It excludes the prompt, issue contents, caller identity and repository data. Command Center may perform retrieval and record its own trace for that slug.

The upstream pack may include other projects' drafts, people, passages and graph data. ACS excludes those fields. It only returns short excerpts from the matching moment and the site's reader, angle and voice guidance. Treat excerpts as reference material and check facts against the links before using them. Missing approved sources leave the facts empty.

The startup response reports `source_status.editorial` for writing tasks. `ok` means a matching story and approved sources were found. `empty` means no usable story or sources. `unconfigured`, `denied` and `unavailable` reflect an absent mapping, scope or validation failure, and configuration or proxy errors respectively. Local draft guidance remains available when retrieval fails.

Run `python -m unittest scripts.test_editorial` from the stack root for the in-memory fixture tests. They use a simulated vault response.
