How to use

Install deps:

```
pip install requests
```

Run with your preferred backend:

OpenAI / OpenAI-compatible (incl. vLLM servers)

```
export OPENAI_API_KEY=sk-...
python code_diff_ai.py path/to/old.py path/to/new.py \
  --provider openai_compat \
  --endpoint https://api.openai.com/v1 \
  --model gpt-4o-mini \
  --out review.md
```

Ollama (local)
```
python code_diff_ai.py path/to/old.py path/to/new.py \
  --provider ollama \
  --endpoint http://localhost:11434 \
  --model llama3.1:8b \
  --out review.md
```

What it does

Builds a unified diff and a lightweight semantic diff (Python gets real AST; others use heuristics).

Crafts a structured prompt (behavior changes, risks, patches, test plan).

Calls your chosen LLM and outputs a clean Markdown report.
