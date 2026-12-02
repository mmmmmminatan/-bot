# Minatann Casino API

Shared authentication and score API for Minatann Casino games.

## Render settings
- Runtime: Python
- Build command: `pip install -r casino-api/requirements.txt`
- Start command: `gunicorn --chdir casino-api app:app`
- Branch: `casino-platform`

## Environment variables
Set these in Render's Environment page (never commit secrets):
- `FLASK_SECRET_KEY`: long random secret
- `DISCORD_CLIENT_ID`: Discord application client ID
- `DISCORD_CLIENT_SECRET`: Discord OAuth2 client secret
- `DISCORD_REDIRECT_URI`: `https://<actual-service-host>/auth/callback`
- `DATABASE_URL`: pooled connection string for the existing Mbot Neon project
- `FRONTEND_URL`: frontend URL to return to after login

The OAuth redirect URI must exactly match the URL registered in Discord Developer Portal.

## Endpoints
- `GET /` and `GET /health`: health checks
- `GET /auth/login`: start Discord OAuth2 login
- `GET /auth/callback`: complete login
- `GET /api/me`: current Discord identity
- `GET /api/balance`: read the logged-in user's Mbot score

This first version is read-only for balances. Score changes are intentionally not exposed until game actions have server-side validation and atomic database updates.
