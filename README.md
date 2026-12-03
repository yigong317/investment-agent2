# Investment Analyst Agent · v3

My n8n v3 workflow, rebuilt to run free on GitHub Actions.

| n8n step | Here |
|---|---|
| Your Settings | `settings.yaml` |
| Company data, Screen, Agent, Run the Model | `agent.py` |
| Data table "Investment Analyst Runs" | `data/runs.csv` (one row per company per run) |
| Show the Brief + Dashboard | GitHub Pages site, rebuilt every run |
| Manual trigger | Actions tab → Run workflow (manual only, no schedule) |

Only one step is probabilistic: Claude sets growth and the exit multiple for the shortlist. Everything that ranks, calculates, calls or saves is code.

Secrets needed (Settings → Secrets and variables → Actions):
- `ANTHROPIC_API_KEY`: from console.anthropic.com
- `SEC_CONTACT` (optional): an email for the SEC User-Agent; without it, the workshop one from v2 is used

Not investment advice.

## Web app (optional)

`app.py` is a browser version: type your tickers and thesis, click Run, get the brief.
Host it free at share.streamlit.io (New app -> this repo -> main file `app.py`).
In the app's Advanced settings -> Secrets, paste:

    ANTHROPIC_API_KEY = "sk-ant-..."
    APP_PASSWORD = "choose-a-password"

Then in the app's Share settings, restrict viewing to your own email.
