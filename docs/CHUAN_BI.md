# Checklist chuẩn bị — phía MCP + OpenMausBot

Checklist **đầy đủ** (CRM user, webhook, Lark, agent_bridge) nằm trên fork CRM:

**https://github.com/win95/Django-CRM/blob/main/docs/CHUAN_BI.md**

Roster agent mẫu:

**https://github.com/win95/Django-CRM/blob/main/docs/AGENT_ROSTER.md**

---

## Chỉ phần MCP (repo này)

| # | Việc | Xong? |
|---|------|------|
| 1 | Clone repo, `uv sync` | ☐ |
| 2 | Copy `.env.example` → `.env` | ☐ |
| 3 | `BOTTLECRM_URL` = origin API CRM của bạn | ☐ |
| 4 | `BOTTLECRM_TOKEN` = PAT `bcrm_pat_…` (user agent hoặc user bạn) | ☐ |
| 5 | `curl -H "Authorization: Bearer …" "$BOTTLECRM_URL/api/leads/?limit=2"` → 200 | ☐ |
| 6 | Đăng ký MCP trong OpenMausBot — xem [OPENMAUSBOT.md](OPENMAUSBOT.md) | ☐ |
| 7 | Path tuyệt đối tới thư mục clone trong `config.json` | ☐ |
| 8 | Enable MCP `bottlecrm` + gán cho bot Coach/Researcher | ☐ |
| 9 | Chat: list opportunities / create task `[COACH] test` | ☐ |

Không commit file `.env`.
