# Iptic Memex

Iptic Memex is a command-line LLM workbench. It supports CLI chat, completion, agent, TUI, and Web modes, plus a flexible tool system, RAG, and optional hooks for sidecar analysis.

Completion, CLI/Web/TUI chat, bounded agents, internal helpers, and workspace workers
share the event-based core runtime. See
[the runtime notes](docs/core-runtime.md) for the current boundary and deferred services.
The experimental research engine is contained in `workspace/`, with a runtime
adapter that uses the same providers and tools as other headless runs. The
`workspace research --brief FILE` experiment adds goal/question state and optional
focused investigations under one shared budget.

The name is a reference to the Memex, a device described by Vannevar Bush in his 1945 essay "As We May Think". See: https://en.wikipedia.org/wiki/Memex

![Iptic Memex demo](https://i.imgur.com/XLJ4AuY.gif)

---

## Highlights

- Multiple interaction modes: chat, completion, agent, TUI, and Web.
- Load and summarize local files (pdf/docx/xlsx/pptx/msg/audio/images) and web content.
- Built-in tools (file, cmd, websearch, webfetch, ragsearch, memory, persona_review).
- Retrieval-Augmented Generation (RAG) with local indexes.
- Broad provider support (OpenAI, Anthropic, Gemini, OpenRouter, and more).
- Optional hooks for pre/post turn analysis and memory.
- Session persistence with autosave, resume, and checkpoints.

---

## Quickstart

Requirements: Python 3.11.5+ and [uv](https://docs.astral.sh/uv/getting-started/installation/).
uv manages the project’s isolated `.venv` and locked dependencies.

```bash
git clone https://github.com/acasto/iptic-memex.git
cd iptic-memex
uv sync --locked
```

Set API keys in `config.ini` (or `~/.config/iptic-memex/config.ini`) or via env vars like `OPENAI_API_KEY`.

Run chat mode:

```bash
uv run --locked python main.py chat
```

Add `--private` after `chat` to start a chat without saving local history or usage.

One-shot (completion) example:

```bash
echo "What is PI?" | uv run --locked python main.py -f -
```

Prefer pip? See [Getting started](docs/getting-started.md) for the venv/pip fallback,
platform requirements, wrapper commands, and dependency updates.
The `LlamaCpp` provider uses the installed Python bindings; `LlamaCppServer` uses
your separately installed `llama-server` at its configured path.

---

## Docs

Start here for the rest of the platform details:

- [Docs index](docs/README.md)
- [Getting started](docs/getting-started.md)
- [Modes](docs/modes.md)
- [CLI reference](docs/cli.md)
- [Tools](docs/tools.md)
- [Prompts](docs/prompts.md)
- [Templates](docs/templates.md)
- [Hooks](docs/hooks.md)
- [Runners](docs/runners.md)
- [Sessions and scripted conversations](docs/sessions.md)
- [Memory](docs/memory.md)
- [RAG](docs/rag.md)
- [MCP](docs/mcp.md)
- [Skills](docs/skills.md)
- [Sandbox and base-dir](docs/sandbox.md)
- [Agents](docs/agents.md)
- [Experimental workspace mode](docs/workspace.md)
- [Providers](docs/providers.md)
- [Logging](docs/logging.md)
- [Web and TUI notes](docs/web.md)
