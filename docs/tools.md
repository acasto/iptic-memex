# Tools

## Built-in tools

- File system (FILE): read/write/append/rename/delete/summarize
- Shell commands (CMD): local or Docker
- [Web search (WEBSEARCH) and page retrieval (WEBFETCH)](#web-search-and-page-retrieval)
- Math calculator (MATH)
- Memory (MEMORY)
- RAG (ragsearch)
- Persona review (PERSONA_REVIEW)
- Saved model consultations (MEMEX)

## Consulting another model

Call `memex` with a `message` and an optional configured `model`. The first
call creates a programmatic conversation. Include the facts the consultant
needs in the message. For the next turn, use its `session_id` and a new
`message`. The saved model and transcript carry forward. Each result from a
run includes `status`, `last_text`, and the conversation ID, including when
the run needs input or the provider reports a failure.

The tool runs inside Memex and shares the CLI session store and writer locks.
You can use `memex session read ID` to inspect a consultation or
`memex session send ID "follow-up"` to continue it from a shell. The tool
can also continue an existing saved chat by its exact ID once its writer exits.
Consultations inherit the caller's execution limits. Private chats disable
the tool. See [session origins and retention](sessions.md#origins-and-history).

The default tool list includes `memex`. If your configuration overrides
`active_tools`, add `memex` there to expose it. Custom pseudo-tool prompt
chains can include `tool_memex` for the block syntax and follow-up example.

## CMD tool: local vs Docker

Memex has two implementations of the `cmd` tool:

- **Local CMD** (`assistant_cmd_tool`): runs on the host. The working directory is `[TOOLS].base_directory`.
- **Docker CMD** (`assistant_docker_tool`): runs inside a container with the base directory mounted at its absolute path.
  For compatibility, the base directory is also mounted at `/workspace` as an alias.

Select the implementation in `config.ini`:

```ini
[TOOLS]
cmd_tool = assistant_cmd_tool        # local (default)
;cmd_tool = assistant_docker_tool    # Docker
docker_env = ephemeral
```

If you need a true sandbox, use the Docker CMD tool. The local CMD tool is not sandboxed and cannot enforce agent
write policies; in agent mode it emits a warning when used with `--agent-writes deny` or `--agent-writes dry-run`.

In agent mode, Docker CMD follows the effective write policy:

- `deny` and `dry-run`: workspace/root mounts are read-only, and host-backed `/tmp` bind mounts are replaced with tmpfs.
- `allow`: writable roots remain writable.

## File tool base_directory guard

The file tool is restricted to `[TOOLS].base_directory` plus optional allowlisted extra roots:

- `[TOOLS].extra_ro_roots` (read-only)
- `[TOOLS].extra_rw_roots` (read-write; supersedes read-only for exact matches)

Relative paths resolve against the base directory; absolute paths must live inside an allowed root. This is a path
guard, not a container sandbox.

## Dynamic registry

Tools are discovered dynamically from action files and exposed to providers for official tool calling.

Discovery: any action ending with `_tool_action.py` that defines:
- `tool_name()` -> canonical lowercase name
- `tool_spec(session)` -> `{args, description, required, schema:{properties}, auto_submit}`
- Optional `tool_aliases()`

Gating via config:
- `[TOOLS].active_tools = cmd,file,websearch,webfetch,ragsearch`
- `[TOOLS].inactive_tools = math`
- Non-interactive defaults: `[AGENT].active_tools` and `[AGENT].blocked_tools`
- CLI `--tools` overrides defaults

Overrides:
- Per tool: `[TOOLS].<tool>_tool = action_name`
- Shell: `[TOOLS].cmd_tool = assistant_cmd_tool | assistant_docker_tool`
- Web search: `[TOOLS].websearch_tool = assistant_websearch_tool`
- Page retrieval: `[TOOLS].webfetch_tool = assistant_webfetch_tool`

Pseudo-tools:
- Blocks like `%%CMD%% ... %%END%%` are case-insensitive

## Web search and page retrieval

Enable `[Perplexity] active = True` in your user config and set `PERPLEXITY_API_KEY`
or `[Perplexity] api_key`. Both tools use that provider's base URL and credentials,
independently of the chat model. If you maintain a custom tool list, add `websearch`
and `webfetch` individually. Each call sends the supplied query or URL to Perplexity
and may incur charges. Only use public links, without private query parameters.

| Tool and mode | Use | Perplexity request |
| --- | --- | --- |
| `websearch` · `basic` (default) | Quick answer with numbered sources | [Agent API](https://docs.perplexity.ai/docs/agent-api/effort), fast effort |
| `websearch` · `advanced` | Delegated multi-step research | Agent API, low effort |
| `websearch` · `results` | Inspect up to five ranked URLs, dates and short snippets locally | [Search API](https://docs.perplexity.ai/docs/search/quickstart), fast search |
| `webfetch` | Read a known public URL as Markdown | [Context API](https://docs.perplexity.ai/docs/context/quickstart) |

Use `/set search results` to change the session default or set `[TOOLS] search_model`
in config. A tool call's explicit mode overrides that default for one call.
Legacy `sonar` selects basic. Pro, reasoning and deep-research aliases now select
advanced. No Sonar chat completion is sent. The delegated modes consume one
helper call under the existing sonar or sonar-reasoning-pro model allowance.
`search_prompt` prefixes delegated questions. `sonar_citations = False` disables
the appended source list. Ranked results and page retrieval use no model helper.

For example, call `websearch` with `{"mode":"results","query":"example domains","domains":"iana.org"}`,
then `webfetch` with `{"url":"https://www.iana.org/help/example-domains","max_chars":2000}`.
Search accepts comma-separated `domains` and a `recency` of hour, day, week, month
or year. Output is capped at 16,000 characters plus a truncation notice.
Fetch returns 8,000 page characters by default, up to 16,000. Pass the indicated
zero-based `offset` with the same URL for the next section. Each page request
fetches again, so content can change. The service can return a cached copy.
The download limit is 4 MB per response.

Web content is untrusted. Check claims against the linked pages. Native results
participate in [context compaction](core-runtime.md#manual-compaction).
Use `/compact read ID` for archived output without another network request.
The interactive URL loader remains separate.

## Minimal user tool example

```python
from base_classes import InteractionAction

class AssistantMytoolToolAction(InteractionAction):
    @classmethod
    def tool_name(cls):
        return 'mytool'
    @classmethod
    def tool_spec(cls, session):
        return {
            'args': ['foo'],
            'description': 'Do something with foo',
            'required': ['foo'],
            'schema': {'properties': {'foo': {'type': 'string'}, 'content': {'type': 'string'}}},
            'auto_submit': True,
        }
    def __init__(self, session):
        self.session = session
    def run(self, args, content=''):
        self.session.add_context('assistant', {'name': 'mytool', 'content': 'ok'})
```

Place it under your user actions dir (see `DEFAULT.user_actions` in `config.ini`). Optionally set
`[TOOLS].mytool_tool = assistant_mytool_tool` and list `mytool` in `[TOOLS].active_tools`.

## Persona review quickstart

Enable by listing `persona_review` in `[TOOLS].active_tools` in `config.ini`.

Example (pseudo-tools):
```
%%PERSONA_REVIEW%% personas="personas.md" goal="Reduce activation friction" panel=true files="Brand_Guide.md,Audience.md,Product.md"
Evaluate feature: invite teammates by email (see Product.md -> Onboarding)
%%END%%
```
