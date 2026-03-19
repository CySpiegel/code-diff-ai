# code-diff-ai

AI-powered code review tool for Git diffs, pull requests, and merge requests. Works as a **GitHub Action**, **GitLab CI pipeline**, or **standalone CLI**.

## Features

- Reviews code changes using LLMs (OpenAI, vLLM, Ollama)
- Posts review comments directly on GitHub PRs and GitLab MRs
- Structured analysis: behavior changes, bugs, security, performance, API contracts
- Multi-language support with Python AST analysis and generic heuristics
- Automatic diff truncation for large changesets

## Quick Start

### GitHub Action

Add this workflow to `.github/workflows/code-review.yml`:

```yaml
name: AI Code Review

on:
  pull_request:
    types: [opened, synchronize, reopened]
  push:
    branches: [main, master]

permissions:
  contents: read
  pull-requests: write

jobs:
  ai-review:
    runs-on: ubuntu-latest
    if: "!contains(github.event.head_commit.message, '[skip-review]')"
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0

      - uses: CySpiegel/code-diff-ai@main
        env:
          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
        with:
          provider: "openai_compat"
          model: "gpt-4o-mini"
          api_key: ${{ secrets.OPENAI_API_KEY }}
```

**Required secrets:**
- `OPENAI_API_KEY` — your OpenAI API key (or compatible provider key)
- `GITHUB_TOKEN` — automatically provided by GitHub Actions

### GitLab CI

Add this to your `.gitlab-ci.yml`:

```yaml
stages:
  - review

ai-code-review:
  stage: review
  image: python:3.12-slim
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
    - if: $CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH
  before_script:
    - apt-get update -qq && apt-get install -y -qq git > /dev/null
    - pip install -q requests
    - git fetch origin --unshallow || true
  script:
    - |
      if [ -n "$CI_MERGE_REQUEST_IID" ]; then
        MODE="gitlab_mr"
      else
        MODE="git_diff"
      fi
      python git_review.py \
        --mode "$MODE" \
        --provider "${AI_PROVIDER:-openai_compat}" \
        --model "${AI_MODEL:-gpt-4o-mini}" \
        --api-key "${OPENAI_API_KEY}" \
        --base "${CI_MERGE_REQUEST_DIFF_BASE_SHA:-HEAD~1}" \
        --head "${CI_COMMIT_SHA:-HEAD}"
  variables:
    GIT_STRATEGY: clone
    GIT_DEPTH: 0
```

**Required CI/CD variables:**
- `OPENAI_API_KEY` — your OpenAI API key
- `GITLAB_TOKEN` — a project or personal access token with `api` scope (for posting MR comments)

### Standalone CLI

```bash
pip install requests

# Review changes between two branches
python git_review.py \
  --mode git_diff \
  --provider openai_compat \
  --model gpt-4o-mini \
  --base main \
  --head feature-branch

# Review last commit
python git_review.py \
  --mode git_diff \
  --provider ollama \
  --model llama3.1:8b \
  --base HEAD~1 \
  --head HEAD

# Compare two individual files (original tool)
python code_diff_ai.py old.py new.py \
  --provider openai \
  --model gpt-4o-mini \
  --out review.md
```

## Configuration

### GitHub Action Inputs

| Input | Required | Default | Description |
|-------|----------|---------|-------------|
| `provider` | No | `openai_compat` | LLM provider: `openai`, `openai_compat`, or `ollama` |
| `model` | Yes | — | Model name (e.g., `gpt-4o-mini`, `gpt-4o`) |
| `endpoint` | No | Auto-detected | API endpoint base URL |
| `api_key` | No | — | API key (prefer using secrets) |
| `timeout` | No | `180` | HTTP timeout in seconds |

### Environment Variables

| Variable | Platform | Description |
|----------|----------|-------------|
| `OPENAI_API_KEY` | Both | API key for OpenAI-compatible providers |
| `GITHUB_TOKEN` | GitHub | Token for posting PR comments (auto-provided) |
| `GITLAB_TOKEN` | GitLab | Token for posting MR notes |
| `AI_PROVIDER` | GitLab | Override LLM provider |
| `AI_MODEL` | GitLab | Override LLM model |

## How It Works

1. **Detects the CI environment** (GitHub Actions or GitLab CI)
2. **Extracts the diff** between the base and head commits
3. **Builds a structured prompt** covering behavior, correctness, security, performance, API contracts, readability, and testing
4. **Sends to the configured LLM** for review
5. **Posts the review** as a comment on the PR/MR (or commit for push events)

## Supported LLM Providers

- **OpenAI** — `gpt-4o-mini`, `gpt-4o`, `gpt-4-turbo`, etc.
- **OpenAI-compatible** — vLLM, Azure OpenAI, any `/v1/chat/completions` endpoint
- **Ollama** — local models like `llama3.1:8b`, `codellama`, `mistral`

## Skip Review

Add `[skip-review]` to your commit message to skip the AI review on that push.
