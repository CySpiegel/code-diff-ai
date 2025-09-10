#!/usr/bin/env python3
"""
code_diff_ai.py — Compare two source files and generate an AI-assisted review.

Features
- Unified diff (string-level)
- Lightweight semantic diff (Python AST; generic symbol heuristics for others)
- Structured prompt to an LLM (OpenAI-compatible or Ollama)
- Outputs a Markdown report to stdout or --out path

Backends supported
1) OpenAI / OpenAI-compatible (incl. vLLM servers): use --provider openai --api-key $KEY --endpoint https://api.openai.com/v1
2) Ollama local server: use --provider ollama --endpoint http://localhost:11434

Examples
  python code_diff_ai.py a.py b.py --provider openai --model gpt-4o-mini --out report.md
  python code_diff_ai.py a.py b.py --provider ollama --model llama3.1:8b --out report.md
  python code_diff_ai.py a.js b.js --provider openai --endpoint http://localhost:8000/v1 \
      --model my-vllm-model --api-key sk-xxx --out report.md

Note
- If both files are very large, this tool summarizes structure and sends only the diff + key regions.
- For non-Python languages, semantic analysis is heuristic-only unless you extend the extractors.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    import requests  # type: ignore
except Exception as e:
    print("[fatal] requests library is required. Try: pip install requests", file=sys.stderr)
    raise

# --------------------------- Utilities ---------------------------

@dataclass
class FileInfo:
    path: Path
    text: str
    language: str


def detect_language(path: Path) -> str:
    ext = path.suffix.lower()
    return {
        ".py": "python",
        ".js": "javascript",
        ".ts": "typescript",
        ".java": "java",
        ".cpp": "cpp",
        ".cc": "cpp",
        ".cxx": "cpp",
        ".c": "c",
        ".go": "go",
        ".rs": "rust",
        ".rb": "ruby",
        ".php": "php",
        ".cs": "csharp",
        ".kt": "kotlin",
        ".m": "objective-c",
        ".mm": "objective-c++",
    }.get(ext, "unknown")


def read_file(path_str: str) -> FileInfo:
    p = Path(path_str)
    if not p.exists():
        raise FileNotFoundError(f"File not found: {p}")
    text = p.read_text(encoding="utf-8", errors="replace")
    return FileInfo(path=p, text=text, language=detect_language(p))


# --------------------------- Diffing ---------------------------

def unified_diff(a: FileInfo, b: FileInfo, context: int = 3) -> str:
    a_lines = a.text.splitlines(keepends=False)
    b_lines = b.text.splitlines(keepends=False)
    diff = difflib.unified_diff(
        a_lines, b_lines,
        fromfile=str(a.path), tofile=str(b.path), n=context
    )
    return "\n".join(diff)


# --------------------------- Semantic summaries ---------------------------

@dataclass
class Symbol:
    kind: str  # function|class|method|var
    name: str
    signature: Optional[str]
    line: int


def summarize_python(text: str) -> List[Symbol]:
    symbols: List[Symbol] = []
    try:
        import ast
        class Visitor(ast.NodeVisitor):
            def __init__(self):
                self.stack: List[str] = []

            def _sig(self, node: ast.AST) -> str:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    args = []
                    for a in node.args.args:
                        args.append(a.arg)
                    if node.args.vararg:
                        args.append("*" + node.args.vararg.arg)
                    for a in node.args.kwonlyargs:
                        args.append(a.arg + "=")
                    if node.args.kwarg:
                        args.append("**" + node.args.kwarg.arg)
                    return f"({', '.join(args)})"
                return ""

            def visit_FunctionDef(self, node: ast.FunctionDef):
                kind = "method" if self.stack and self.stack[-1] == "class" else "function"
                symbols.append(Symbol(kind, node.name, self._sig(node), getattr(node, 'lineno', 0)))
                self.generic_visit(node)

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
                kind = "method" if self.stack and self.stack[-1] == "class" else "function"
                symbols.append(Symbol(kind, node.name, self._sig(node), getattr(node, 'lineno', 0)))
                self.generic_visit(node)

            def visit_ClassDef(self, node: 'ast.ClassDef'):
                self.stack.append("class")
                symbols.append(Symbol("class", node.name, None, getattr(node, 'lineno', 0)))
                self.generic_visit(node)
                self.stack.pop()

        tree = ast.parse(text)
        Visitor().visit(tree)
    except Exception:
        # Fallback: regex for def/class
        for i, line in enumerate(text.splitlines(), start=1):
            m = re.match(r"\s*def\s+([a-zA-Z_][\w]*)\s*\(([^)]*)\)", line)
            if m:
                symbols.append(Symbol("function", m.group(1), f"({m.group(2)})", i))
            m2 = re.match(r"\s*class\s+([a-zA-Z_][\w]*)\s*[:(]", line)
            if m2:
                symbols.append(Symbol("class", m2.group(1), None, i))
    return symbols


def summarize_generic(text: str) -> List[Symbol]:
    symbols: List[Symbol] = []
    for i, line in enumerate(text.splitlines(), start=1):
        # JS/TS/Go/C-like quick heuristics
        m = re.search(r"\bfunction\s+([A-Za-z_][\w]*)\s*\(([^)]*)\)", line)
        if m:
            symbols.append(Symbol("function", m.group(1), f"({m.group(2)})", i))
        m2 = re.search(r"\b(class|struct)\s+([A-Za-z_][\w]*)\b", line)
        if m2:
            symbols.append(Symbol("class", m2.group(2), None, i))
    return symbols


def symbol_table(file: FileInfo) -> List[Symbol]:
    if file.language == "python":
        return summarize_python(file.text)
    else:
        return summarize_generic(file.text)


def semantic_diff(symbols_a: List[Symbol], symbols_b: List[Symbol]) -> Dict[str, List[str]]:
    """Very light semantic diff: added/removed/changed signatures by name."""
    byname_a: Dict[str, Symbol] = {s.name: s for s in symbols_a if s.kind in {"function", "class", "method"}}
    byname_b: Dict[str, Symbol] = {s.name: s for s in symbols_b if s.kind in {"function", "class", "method"}}

    added = []
    removed = []
    changed = []

    for name in byname_b.keys() - byname_a.keys():
        s = byname_b[name]
        added.append(f"{s.kind} {name}{s.signature or ''} @line {s.line}")

    for name in byname_a.keys() - byname_b.keys():
        s = byname_a[name]
        removed.append(f"{s.kind} {name}{s.signature or ''} @line {s.line}")

    for name in byname_a.keys() & byname_b.keys():
        sa = byname_a[name]
        sb = byname_b[name]
        if (sa.signature or "") != (sb.signature or ""):
            changed.append(f"{sa.kind} {name}: {sa.signature} -> {sb.signature}")

    return {"added": added, "removed": removed, "changed": changed}


# --------------------------- Prompting ---------------------------

def build_prompt(a: FileInfo, b: FileInfo, diff_text: str, sem: Dict[str, List[str]]) -> str:
    sem_json = json.dumps(sem, indent=2)
    template = f"""
You are reviewing a change between two files. Analyze ONLY the provided context.

Goals:
1) Behavior changes: inputs/outputs, edge cases, state, exceptions
2) Correctness & bugs: off-by-one, null checks, race conditions, error handling
3) Security: injections, deserialization, authZ/authN, path traversal, secrets
4) Performance: allocations, N^2 loops, I/O, DB queries, concurrency
5) API/Contract: breaking changes, deprecations, serialization formats
6) Readability/Maintainability: naming, cohesion, duplication, dead code, comments
7) Tests: which tests to add/update (name test cases & assertions)

Output format:
- Summary (2–3 bullets)
- Behavior changes
- Risks & severity (High/Med/Low) with rationale
- Concrete fixes/patches (code snippets)
- Test plan (table: case | inputs | expected | notes)

Context:
- File A: {a.path.name} (language: {a.language})
- File B: {b.path.name} (language: {b.language})
- Semantic diff (coarse):
{sem_json}

Unified diff:
```diff
{diff_text}
```
"""
    return template


# --------------------------- LLM Clients ---------------------------

class LLMClient:
    def complete(self, system: str, user: str) -> str:
        raise NotImplementedError


class OpenAICompatClient(LLMClient):
    def __init__(self, endpoint: str, api_key: str, model: str, timeout: int = 120):
        self.endpoint = endpoint.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.session = requests.Session()
        self.timeout = timeout

    def complete(self, system: str, user: str) -> str:
        url = f"{self.endpoint}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.2,
        }
        resp = self.session.post(url, headers=headers, json=payload, timeout=self.timeout)
        if resp.status_code >= 300:
            raise RuntimeError(f"OpenAI-compatible error {resp.status_code}: {resp.text[:500]}")
        data = resp.json()
        try:
            return data["choices"][0]["message"]["content"]
        except Exception:
            return json.dumps(data, indent=2)


class OllamaClient(LLMClient):
    def __init__(self, endpoint: str, model: str, timeout: int = 120):
        self.endpoint = endpoint.rstrip("/")
        self.model = model
        self.session = requests.Session()
        self.timeout = timeout

    def complete(self, system: str, user: str) -> str:
        # Use /api/chat for better formatting
        url = f"{self.endpoint}/api/chat"
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "options": {"temperature": 0.2},
            "stream": False,
        }
        resp = self.session.post(url, json=payload, timeout=self.timeout)
        if resp.status_code >= 300:
            raise RuntimeError(f"Ollama error {resp.status_code}: {resp.text[:500]}")
        data = resp.json()
        try:
            return data.get("message", {}).get("content", "")
        except Exception:
            return json.dumps(data, indent=2)


# --------------------------- Orchestration ---------------------------

SYSTEM_PROMPT = (
    "You are a senior software engineer and security reviewer. "
    "Be precise, cite line numbers, and propose minimal patches. "
    "Prefer bullet lists and tables."
)


def build_report(a: FileInfo, b: FileInfo, client: LLMClient, max_diff_chars: int = 200_000) -> str:
    diff_text = unified_diff(a, b)
    if not diff_text:
        diff_text = "(No textual changes detected by unified diff.)"

    # Summaries
    symbols_a = symbol_table(a)
    symbols_b = symbol_table(b)
    sem = semantic_diff(symbols_a, symbols_b)

    # If diff is huge, trim but keep head/tail
    if len(diff_text) > max_diff_chars:
        head = diff_text[: max_diff_chars // 2]
        tail = diff_text[-max_diff_chars // 2 :]
        diff_text = head + "\n... [diff truncated] ...\n" + tail

    prompt = build_prompt(a, b, diff_text, sem)
    completion = client.complete(SYSTEM_PROMPT, prompt)

    header = f"# AI Code Review: {a.path.name} → {b.path.name}\n\n"
    meta = (
        f"**Languages:** {a.language} → {b.language}  "+
        f"**Provider:** {client.__class__.__name__}\n\n"
        "---\n\n"
    )
    return header + meta + completion.strip() + "\n"


# --------------------------- CLI ---------------------------

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="AI-assisted diff and review between two code files.")
    ap.add_argument("file_a", help="Path to original/older file")
    ap.add_argument("file_b", help="Path to new/changed file")

    ap.add_argument("--provider", choices=["openai", "openai_compat", "ollama"], default="openai_compat",
                    help="LLM provider: 'openai' is just an alias of openai_compat with default endpoint")
    ap.add_argument("--endpoint", default=None, help="API endpoint base URL")
    ap.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY", ""), help="API key (for openai/openai_compat)")
    ap.add_argument("--model", required=True, help="Model name (e.g., gpt-4o-mini, llama3.1:8b, etc.)")
    ap.add_argument("--timeout", type=int, default=180, help="HTTP timeout seconds")
    ap.add_argument("--out", default=None, help="Write Markdown report to this file")

    args = ap.parse_args(argv)

    a = read_file(args.file_a)
    b = read_file(args.file_b)

    provider = args.provider
    endpoint = args.endpoint

    if provider == "openai":
        provider = "openai_compat"
        if not endpoint:
            endpoint = "https://api.openai.com/v1"
    if provider == "openai_compat" and not endpoint:
        endpoint = "https://api.openai.com/v1"  # sensible default

    if provider == "openai_compat":
        if not args.api_key:
            print("[error] --api-key is required for openai/openai_compat (or set OPENAI_API_KEY)", file=sys.stderr)
            return 2
        client = OpenAICompatClient(endpoint=endpoint, api_key=args.api_key, model=args.model, timeout=args.timeout)
    elif provider == "ollama":
        if not endpoint:
            endpoint = "http://localhost:11434"
        client = OllamaClient(endpoint=endpoint, model=args.model, timeout=args.timeout)
    else:
        print(f"[error] unsupported provider: {provider}", file=sys.stderr)
        return 2

    report = build_report(a, b, client)

    if args.out:
        Path(args.out).write_text(report, encoding="utf-8")
        print(f"[ok] Wrote report to {args.out}")
    else:
        print(report)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
