#!/usr/bin/env bash
# Publish the pictures a pull request's capture run produced (#134).
#
# Runs in the trusted half of the picture flow (pr-visuals-publish.yml), never
# in the run that executed the pull request's code. It downloads that run's
# `pr-visuals` artifact, keeps only real pictures (continuity pr-assets stage),
# commits them to pr-assets/<number> under the head commit's folder, and posts
# one comment that links them by commit-pinned addresses. It then refreshes the
# review comment so the issue's plain steps show how each one went.
#
# Needs: GH_TOKEN (contents, issues and pull requests write; actions read),
# REPO, RUN_ID, HEAD_SHA, STACK (the stack checkout), STORAGE.
# Warnings only: anything that cannot be done is reported and the step passes.
set -euo pipefail

export PYTHONPATH="$STACK/pcm/src"
work="$RUNNER_TEMP/pr-visuals"
mkdir -p "$work/capture"

if [ "${STORAGE:-branch}" != "branch" ]; then
  echo "::warning title=Pictures not published::The '$STORAGE' store is not built yet; only 'branch' is. See issue #134."
  exit 0
fi

if ! gh run download "$RUN_ID" -R "$REPO" -n pr-visuals -D "$work/capture"; then
  echo "The capture run left no pictures; nothing to publish."
  exit 0
fi

pr=$(python -c 'import os; from continuity.pr_review import find_pr_for_sha as f; print(f(os.environ["REPO"], os.environ["HEAD_SHA"]) or "")')
if [ -z "$pr" ]; then
  echo "No open pull request has commit $HEAD_SHA; nothing to publish."
  exit 0
fi

branch="pr-assets/$pr"
folder="${HEAD_SHA:0:12}"
assets="$work/assets"
git init -q "$assets"
git -C "$assets" remote add origin "https://x-access-token:${GH_TOKEN}@github.com/${REPO}.git"
if git -C "$assets" fetch -q --depth 1 origin "refs/heads/$branch" 2>/dev/null; then
  git -C "$assets" checkout -q -b "$branch" FETCH_HEAD
else
  git -C "$assets" checkout -q --orphan "$branch"
fi

python -m continuity pr-assets stage --capture "$work/capture" --dest "$assets/$folder" --out "$work/stage.json"
if [ -n "$(git -C "$assets" status --porcelain)" ]; then
  git -C "$assets" add -A
  git -C "$assets" -c user.name="github-actions[bot]" \
    -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
    commit -q -m "Pictures for pull request #$pr at commit $folder"
  git -C "$assets" push -q origin "HEAD:refs/heads/$branch"
fi
asset_commit=$(git -C "$assets" rev-parse HEAD 2>/dev/null || echo "")
if [ -z "$asset_commit" ]; then
  echo "No pictures passed the checks; nothing to link."
  asset_commit="none"
fi

python -m continuity pr-assets comment --stage "$work/stage.json" --repo "$REPO" \
  --asset-commit "$asset_commit" --folder "$folder" --head-sha "$HEAD_SHA" \
  --steps-out "$work/steps.json" > "$work/comment.md"
python -m continuity pr-assets post --repo "$REPO" --pr "$pr" --comment-file "$work/comment.md"
if [ -f "$work/steps.json" ]; then
  python -m continuity pr-review --repo "$REPO" --pr "$pr" --post --steps-verdict "$work/steps.json" > /dev/null
fi
