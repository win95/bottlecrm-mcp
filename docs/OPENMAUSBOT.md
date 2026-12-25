# OpenMausBot + bottlecrm-mcp

## 1. Install this repo

```bash
git clone https://github.com/win95/bottlecrm-mcp.git
cd bottlecrm-mcp
uv sync
```

Set real values (do not commit them):

```bash
export BOTTLECRM_URL=https://your-crm.example.com
export BOTTLECRM_TOKEN=bcrm_pat_…
```

## 2. Register MCP

`~/.openmausbot/config.json`:

```json
{
  "mcpServers": {
    "bottlecrm": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "/absolute/path/to/bottlecrm-mcp",
        "python",
        "server.py"
      ],
      "env": {
        "BOTTLECRM_URL": "https://your-crm.example.com",
        "BOTTLECRM_TOKEN": "bcrm_pat_…"
      }
    }
  }
}
```

Restart OpenMausBot. Enable server after test. Per-bot: allow MCP `bottlecrm` only on Coach / Researcher / CRM bots.

## 3. Suggested bot instructions

```text
You operate BottleCRM via MCP tools (bottlecrm).
Always use tools for live data; never invent lead/deal ids.
Prefer crm_list_* then crm_get_* before updates.
Create follow-up tasks with title prefix [MKT] or [COACH].
Do not delete records. Do not change deal stage unless the user confirms.
After work, summarize ids and next steps.
```

## 4. Smoke tests in chat

- "Run crm_health"
- "List 5 open opportunities"
- "List tasks"
- "Create task titled [COACH] Test MCP due tomorrow"

## 5. Team roles

| Bot | Tools focus |
|-----|-------------|
| Sales Coach | list leads/opps/tasks, create_task |
| Researcher | get lead/account/opp, update_task description |
| Content | get account/opp only + create_task brief |

## Troubleshooting

| Issue | Fix |
|-------|-----|
| No tools | Enable MCP server; bot has bottlecrm allowed; restart |
| 401 | Token + `Authorization: Bearer` |
| 400 on create_task | Align body with `{URL}/schema/` |
| Empty lists | Token user role / RLS cannot see rows |
