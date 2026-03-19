#!/bin/bash
set -e

# Determine mode from CI environment
if [ -n "$GITHUB_EVENT_PATH" ]; then
    MODE="github_pr"
elif [ -n "$CI_MERGE_REQUEST_IID" ]; then
    MODE="gitlab_mr"
elif [ -n "$CI_COMMIT_SHA" ]; then
    MODE="gitlab_mr"
else
    echo "[error] Could not detect CI environment (GitHub Actions or GitLab CI)"
    exit 1
fi

# Build CLI args
ARGS="--mode $MODE --model $INPUT_MODEL --provider $INPUT_PROVIDER --timeout ${INPUT_TIMEOUT:-180}"

if [ -n "$INPUT_ENDPOINT" ]; then
    ARGS="$ARGS --endpoint $INPUT_ENDPOINT"
fi

if [ -n "$INPUT_API_KEY" ]; then
    ARGS="$ARGS --api-key $INPUT_API_KEY"
fi

# Mark the workspace as safe for git operations
git config --global --add safe.directory /github/workspace 2>/dev/null || true
git config --global --add safe.directory "$CI_PROJECT_DIR" 2>/dev/null || true

cd "${GITHUB_WORKSPACE:-$CI_PROJECT_DIR:-.}"

exec python /app/git_review.py $ARGS
