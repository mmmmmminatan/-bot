# MBOT Web

Discord OAuth2 login and read-only balance display for the existing Mbot Neon data.

## Render setup

Create a separate **Web Service** from this repository and set its Root Directory to `web`.

- Build Command: `pip install -r requirements.txt`
- Start Command: `gunicorn app:app`

Add these environment variables to that Web Service:

- `WEB_SESSION_SECRET`: a long random secret (do not reuse the Discord client secret)
- `DISCORD_CLIENT_ID`: Application ID from the Discord Developer Portal
- `DISCORD_CLIENT_SECRET`: OAuth2 client secret
- `DISCORD_REDIRECT_URI`: `https://YOUR-WEB-SERVICE.onrender.com/callback`
- `DATABASE_URL`: the same Neon connection string used by the Mbot service
- `BALANCE_DATA_KEY`: `balances.json` (optional; this is the default)
- `OWNER_DISCORD_ID`: the Discord user ID allowed to view the online-user list
- `COOKIE_SECURE`: `true` (default)

In the Discord Developer Portal, add the exact `DISCORD_REDIRECT_URI` to OAuth2 Redirects. The only requested scope is `identify`.

The web service reads `bot_json_data.payload` for `data_key = 'balances.json'` and the authenticated Discord user ID. It does not create users, grant starting points, or write/change balances.

## Security notes

- Keep all secrets in Render Environment, never in GitHub.
- Use the same Neon database as the bot (the database containing the current `balances.json` record).
- The web endpoint is read-only for balances. Existing bot game commands remain the authority for score changes.
