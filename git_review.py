#!/usr/bin/env python3
"""
git_review.py — AI-powered code review for Git diffs.

Designed to run in GitHub Actions and GitLab CI pipelines.
Compares changes from pushes or merge/pull requests, sends the diff
to an LLM, and posts the review as a comment on the PR/MR.

Usage (standalone):
  python git_review.py --provider openai --model gpt-4o-mini --mode github_pr
  python git_review.py --provider ollama --model llama3.1:8b --mode git_diff --base main --head feature

Environment variables used:
  OPENAI_API_KEY     - API key for OpenAI-compatible providers
  GITHUB_TOKEN       - GitHub token for posting PR comments
  GITLAB_TOKEN       - GitLab token for posting MR notes
  GITHUB_EVENT_PATH  - (set by GitHub Actions) path to event JSON
  CI_MERGE_REQUEST_IID      - (set by GitLab CI) merge request IID
  CI_PROJECT_ID             - (set by GitLab CI) project ID
  CI_API_V4_URL             - (set by GitLab CI) API base URL
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

try:
    import requests
except ImportError:
    print("[fatal] requests library is required. Try: pip install requests", file=sys.stderr)
    sys.exit(1)

# Import shared components from the existing module
from code_diff_ai import (
    LLMClient,
    OllamaClient,
    OpenAICompatClient,
    SYSTEM_PROMPT,
)

# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------

def run_git(*args: str) -> str:
    """Run a git command and return stdout."""
    result = subprocess.run(
        ["git"] + list(args),
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def get_diff(base: str, head: str, name_only: bool = False) -> str:
    """Get unified diff between two refs."""
    if name_only:
        return run_git("diff", "--name-only", base, head)
    return run_git("diff", base, head)


def get_changed_files(base: str, head: str) -> List[str]:
    """List files changed between two refs."""
    output = get_diff(base, head, name_only=True)
    return [f for f in output.strip().splitlines() if f]


# ---------------------------------------------------------------------------
# Prompt for multi-file git diff review
# ---------------------------------------------------------------------------

GIT_REVIEW_SYSTEM = (
    "You are a senior software engineer performing a code review on a pull/merge request. "
    "Be precise, cite file paths and line numbers, and propose minimal patches. "
    "Use markdown formatting with bullet lists and tables. "
    "Focus on actionable feedback — skip trivial style nits unless they affect readability."
)

def build_git_review_prompt(diff_text: str, changed_files: List[str], context: str = "") -> str:
    files_list = "\n".join(f"- {f}" for f in changed_files)
    return f"""
You are reviewing a code change in a pull/merge request.

Analyze the diff below and provide a structured review.

**Changed files ({len(changed_files)}):**
{files_list}

{f"**Additional context:** {context}" if context else ""}

**Review criteria:**
1) **Behavior changes**: inputs/outputs, edge cases, state, exceptions
2) **Correctness & bugs**: off-by-one, null checks, race conditions, error handling
3) **Security**: injections, deserialization, authZ/authN, path traversal, secrets leaked
4) **Performance**: allocations, N^2 loops, I/O, DB queries, concurrency issues
5) **API/Contract**: breaking changes, deprecations, serialization formats
6) **Readability/Maintainability**: naming, cohesion, duplication, dead code
7) **Tests**: which tests to add/update (name test cases & assertions)

**Output format:**
- **Summary** (2-3 bullets on what this change does)
- **Risks & Issues** (table: severity | file | description | suggestion)
- **Suggested Improvements** (concrete code patches where applicable)
- **Test Plan** (table: case | inputs | expected | notes)
- If the change looks good overall, say so — don't invent problems.

**Diff:**
```diff
{diff_text}
```
"""


# ---------------------------------------------------------------------------
# CI platform integrations
# ---------------------------------------------------------------------------

class GitHubClient:
    """Post review comments on GitHub PRs."""

    def __init__(self, token: str):
        self.token = token
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        })

    def get_pr_info(self) -> dict:
        """Extract PR info from GitHub Actions event payload."""
        event_path = os.environ.get("GITHUB_EVENT_PATH", "")
        if not event_path or not Path(event_path).exists():
            raise RuntimeError("GITHUB_EVENT_PATH not set or file missing")
        with open(event_path) as f:
            event = json.load(f)

        pr = event.get("pull_request")
        if pr:
            return {
                "number": pr["number"],
                "base_sha": pr["base"]["sha"],
                "head_sha": pr["head"]["sha"],
                "repo": event["repository"]["full_name"],
            }

        # Push event — no PR number, return commit range
        return {
            "number": None,
            "base_sha": event.get("before", "HEAD~1"),
            "head_sha": event.get("after", "HEAD"),
            "repo": event["repository"]["full_name"],
        }

    def post_pr_comment(self, repo: str, pr_number: int, body: str) -> None:
        """Post a comment on a GitHub PR."""
        url = f"https://api.github.com/repos/{repo}/issues/{pr_number}/comments"
        resp = self.session.post(url, json={"body": body}, timeout=30)
        if resp.status_code >= 300:
            raise RuntimeError(f"GitHub API error {resp.status_code}: {resp.text[:500]}")
        print(f"[ok] Posted review comment on PR #{pr_number}")

    def post_commit_comment(self, repo: str, sha: str, body: str) -> None:
        """Post a comment on a specific commit (for push events without a PR)."""
        url = f"https://api.github.com/repos/{repo}/commits/{sha}/comments"
        resp = self.session.post(url, json={"body": body}, timeout=30)
        if resp.status_code >= 300:
            raise RuntimeError(f"GitHub API error {resp.status_code}: {resp.text[:500]}")
        print(f"[ok] Posted review comment on commit {sha[:8]}")


class GitLabClient:
    """Post review notes on GitLab MRs."""

    def __init__(self, token: str):
        self.token = token
        self.api_url = os.environ.get("CI_API_V4_URL", "https://gitlab.com/api/v4")
        self.session = requests.Session()
        self.session.headers.update({
            "PRIVATE-TOKEN": token,
        })

    def get_mr_info(self) -> dict:
        """Extract MR info from GitLab CI environment variables."""
        project_id = os.environ.get("CI_PROJECT_ID")
        mr_iid = os.environ.get("CI_MERGE_REQUEST_IID")
        base_sha = os.environ.get("CI_MERGE_REQUEST_DIFF_BASE_SHA", "HEAD~1")
        head_sha = os.environ.get("CI_COMMIT_SHA", "HEAD")

        if not project_id:
            raise RuntimeError("CI_PROJECT_ID not set")

        return {
            "project_id": project_id,
            "mr_iid": mr_iid,
            "base_sha": base_sha,
            "head_sha": head_sha,
        }

    def post_mr_note(self, project_id: str, mr_iid: str, body: str) -> None:
        """Post a note/comment on a GitLab MR."""
        url = f"{self.api_url}/projects/{project_id}/merge_requests/{mr_iid}/notes"
        resp = self.session.post(url, json={"body": body}, timeout=30)
        if resp.status_code >= 300:
            raise RuntimeError(f"GitLab API error {resp.status_code}: {resp.text[:500]}")
        print(f"[ok] Posted review note on MR !{mr_iid}")

    def post_commit_comment(self, project_id: str, sha: str, body: str) -> None:
        """Post a comment on a specific commit (for push events without an MR)."""
        url = f"{self.api_url}/projects/{project_id}/repository/commits/{sha}/comments"
        resp = self.session.post(url, json={"note": body}, timeout=30)
        if resp.status_code >= 300:
            raise RuntimeError(f"GitLab API error {resp.status_code}: {resp.text[:500]}")
        print(f"[ok] Posted review comment on commit {sha[:8]}")


# ---------------------------------------------------------------------------
# Review logic
# ---------------------------------------------------------------------------

MAX_DIFF_CHARS = 200_000

def truncate_diff(diff_text: str, max_chars: int = MAX_DIFF_CHARS) -> str:
    if len(diff_text) <= max_chars:
        return diff_text
    half = max_chars // 2
    return diff_text[:half] + "\n\n... [diff truncated — too large for single review] ...\n\n" + diff_text[-half:]


def format_review(review_text: str, base: str, head: str) -> str:
    """Wrap review output in a nice markdown comment."""
    header = "## AI Code Review\n\n"
    meta = f"> Comparing `{base[:10]}` → `{head[:10]}`\n\n"
    footer = "\n\n---\n*Generated by [code-diff-ai](https://github.com/CySpiegel/code-diff-ai)*"
    return header + meta + review_text.strip() + footer


def run_review(
    client: LLMClient,
    base: str,
    head: str,
    context: str = "",
) -> str:
    """Run the AI review on a git diff range and return the formatted review."""
    diff_text = get_diff(base, head)
    if not diff_text.strip():
        return "No changes detected between the specified refs."

    changed_files = get_changed_files(base, head)
    diff_text = truncate_diff(diff_text)
    prompt = build_git_review_prompt(diff_text, changed_files, context)
    review = client.complete(GIT_REVIEW_SYSTEM, prompt)
    return format_review(review, base, head)


# ---------------------------------------------------------------------------
# Mode handlers
# ---------------------------------------------------------------------------

def mode_github_pr(client: LLMClient) -> int:
    """Review a GitHub pull request (triggered by GitHub Actions)."""
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("[error] GITHUB_TOKEN is required for github_pr mode", file=sys.stderr)
        return 2

    gh = GitHubClient(token)
    info = gh.get_pr_info()

    # Fetch full history so diff works
    try:
        run_git("fetch", "origin", info["base_sha"], "--depth=1")
    except RuntimeError:
        pass  # May already be fetched

    review = run_review(client, info["base_sha"], info["head_sha"])

    if info["number"]:
        gh.post_pr_comment(info["repo"], info["number"], review)
    else:
        gh.post_commit_comment(info["repo"], info["head_sha"], review)

    print(review)
    return 0


def mode_gitlab_mr(client: LLMClient) -> int:
    """Review a GitLab merge request (triggered by GitLab CI)."""
    token = os.environ.get("GITLAB_TOKEN", "")
    if not token:
        print("[error] GITLAB_TOKEN is required for gitlab_mr mode", file=sys.stderr)
        return 2

    gl = GitLabClient(token)
    info = gl.get_mr_info()

    # Fetch base ref
    try:
        run_git("fetch", "origin", info["base_sha"], "--depth=1")
    except RuntimeError:
        pass

    review = run_review(client, info["base_sha"], info["head_sha"])

    if info["mr_iid"]:
        gl.post_mr_note(info["project_id"], info["mr_iid"], review)
    else:
        gl.post_commit_comment(info["project_id"], info["head_sha"], review)

    print(review)
    return 0


def mode_git_diff(client: LLMClient, base: str, head: str) -> int:
    """Review an arbitrary git diff range (standalone usage)."""
    review = run_review(client, base, head)
    print(review)
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_llm_client(args: argparse.Namespace) -> LLMClient:
    provider = args.provider
    endpoint = args.endpoint

    if provider in ("openai", "openai_compat"):
        provider = "openai_compat"
        if not endpoint:
            endpoint = "https://api.openai.com/v1"
        api_key = args.api_key or os.environ.get("OPENAI_API_KEY", "")
        if not api_key:
            print("[error] --api-key or OPENAI_API_KEY required for openai provider", file=sys.stderr)
            sys.exit(2)
        return OpenAICompatClient(endpoint=endpoint, api_key=api_key, model=args.model, timeout=args.timeout)

    elif provider == "ollama":
        if not endpoint:
            endpoint = "http://localhost:11434"
        return OllamaClient(endpoint=endpoint, model=args.model, timeout=args.timeout)

    else:
        print(f"[error] unsupported provider: {provider}", file=sys.stderr)
        sys.exit(2)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="AI-powered code review for Git diffs — GitHub Actions & GitLab CI ready."
    )
    ap.add_argument("--mode", required=True,
                    choices=["github_pr", "gitlab_mr", "git_diff"],
                    help="Review mode: github_pr (GitHub Actions), gitlab_mr (GitLab CI), git_diff (standalone)")

    # LLM settings
    ap.add_argument("--provider", choices=["openai", "openai_compat", "ollama"], default="openai_compat")
    ap.add_argument("--endpoint", default=None, help="API endpoint base URL")
    ap.add_argument("--api-key", default="", help="API key (or set OPENAI_API_KEY)")
    ap.add_argument("--model", required=True, help="Model name")
    ap.add_argument("--timeout", type=int, default=180, help="HTTP timeout seconds")

    # git_diff mode options
    ap.add_argument("--base", default="HEAD~1", help="Base ref for git_diff mode")
    ap.add_argument("--head", default="HEAD", help="Head ref for git_diff mode")

    args = ap.parse_args(argv)
    client = build_llm_client(args)

    if args.mode == "github_pr":
        return mode_github_pr(client)
    elif args.mode == "gitlab_mr":
        return mode_gitlab_mr(client)
    elif args.mode == "git_diff":
        return mode_git_diff(client, args.base, args.head)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
