# bottlecrm-mcp

MCP server that exposes **BottleCRM** (Django-CRM) REST API as tools for agents:
OpenMausBot, Claude, Cursor, and any MCP client.

Agents call tools → this server calls BottleCRM with your Personal Access Token.

## Features (Release 1)

| Tool | CRM API |
|------|---------|
| `crm_health` | Connectivity check |
| `crm_list_leads` / `crm_get_lead` | `GET /api/leads/` |
| `crm_update_lead` | `PATCH /api/leads/{id}/` |
| `crm_list_opportunities` / `crm_get_opportunity` | `GET /api/opportunities/` |
| `crm_list_tasks` / `crm_create_task` / `crm_update_task` | `/api/tasks/` |
| `crm_list_accounts` / `crm_get_account` | `/api/accounts/` |

No delete tools in R1 (hard delete on CRM side).

## Requirements

- Python 3.11+
- BottleCRM instance (self-hosted or hosted) with a **Personal Access Token** (`bcrm_pat_…`)
- [uv](https://github.com/astral-sh/uv) recommended (or pip)

## Setup

```bash
git clone https://github.com/win95/bottlecrm-mcp.git
cd bottlecrm-mcp
cp .env.example .env
# edit .env: BOTTLECRM_URL + BOTTLECRM_TOKEN

uv sync
# or: pip install -e .
```

Test API access:

```bash
curl -sS -H "Authorization: Bearer $BOTTLECRM_TOKEN" \
  "$BOTTLECRM_URL/api/leads/?limit=2"
```

## Run (stdio MCP)

```bash
export BOTTLECRM_URL=https://your-crm.example.com
export BOTTLECRM_TOKEN=bcrm_pat_…
uv run python server.py
```

## OpenMausBot

Add to `~/.openmausbot/config.json` (then restart OpenMausBot):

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

Or use **Plugins → MCP servers → Add server** and paste the same block.

1. Enable the `bottlecrm` server after test.
2. On each bot: **Tools → MCP servers** → allow `bottlecrm`.
3. Ask: *"List open opportunities"* or *"Create task [MKT] Follow-up Acme"*.

See [docs/OPENMAUSBOT.md](docs/OPENMAUSBOT.md).

## Auth (BottleCRM)

```http
Authorization: Bearer bcrm_pat_…
```

- Create token: CRM **Settings → API Tokens**
- Schema: `{BOTTLECRM_URL}/schema/`
- Docs: https://bottlecrm.io/docs/integrations/ai-agents

Use a **non-admin** sales/marketing user token when possible.

## Security

- Never commit `.env` or real tokens.
- Revoke the PAT in CRM to cut agent access immediately.
- Prefer read + create task; avoid bulk stage changes without human approval.

## Related

- CRM fork with Lark / agent bridges: https://github.com/win95/Django-CRM
- OpenMausBot: https://github.com/milind-soni/OpenMausBot

## License

MIT
