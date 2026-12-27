# Make project guidance portable

Related migration work is tracked in [#21](https://github.com/Pukujan/agent-stack-train/issues/21).
This pilot has its own acceptance test. Open a dashboard in two clean checkouts with no ACS
account, give each the same review request, and recover the same public guidance.
Review one catalog update, reproduce it on the other checkout, then roll back offline.

The implementation, example project and tests live in `agent_modules/`. The root
`README.md` and `AGENTS.md` point to the setup guide. The `train` job in `.github/workflows/ci.yml` runs the
offline suite and mutation checks. The existing installer, release record, services and
adopter settings keep their current behavior.

Separate work remains for hosted distribution, optional multi-person coordination, changing
workflow callers and transferring or renaming repositories. A passing pilot closes none of those.

## Agent onboarding

A new project can select public GitHub writing, visual review, issue and handoff guides.
An agent must be able to preview setup without writing, apply once, repeat safely, and
verify which guide reached the app. Keep private release data outside this branch.
The public pilot is for branch review. Production configuration and releases stay unchanged.
