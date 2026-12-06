# Remote Work Buddy

Slack bot (Python + Slack API) that tracks work time, schedules breaks, sends reminders and analyzes productivity.

## Setup
1. https://api.slack.com/apps → **Create New App → From manifest** → paste `manifest.yml`.
2. **Install to Workspace** → copy the *Bot User OAuth Token* (`xoxb-…`).
3. **Basic Information → App-Level Tokens** → create one with `connections:write` (`xapp-…`).
4. Run:
```bash
pip install -r requirements.txt
cp .env.example .env   # paste both tokens
python app.py
```

## Usage
| Command | What it does |
|---|---|
| `/buddy start` / `stop` | Track work time |
| `/buddy status` | Current session |
| `/buddy break 50 10` | Break nudge every 50 min, 10-min breaks |
| `/buddy remind 30m Stretch` | One-off reminder |
| `/buddy report [today\|week]` | Productivity analysis |

Data is stored in `buddy.db` (SQLite). Break reminders arrive as DMs with **Taking a break** / **Snooze** buttons.
