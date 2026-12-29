[← Back to the README](../README.md)

# Running it

- [What you need](#what-you-need)
- [First start](#first-start)
- [Settings](#settings)
- [Going live](#going-live)
- [Putting it on a Raspberry Pi](#putting-it-on-a-raspberry-pi)
- [Working on the code](#working-on-the-code)
- [Keeping it safe](#keeping-it-safe)

## What you need

**To start:** Docker, a [Supabase](https://supabase.com) project and an Anthropic API key.

**To post for real:** access to the Meta and LinkedIn pages. **For emails:** a Gmail address with an app password.

## First start

**1. Get the code and your settings file.**

```bash
git clone https://github.com/konporeba/social-media-real-estate-listing.git
cd social-media-real-estate-listing
cp .env.example .env
```

**2. Prepare Supabase.** In the SQL Editor, run the files from [`supabase/migrations/`](../supabase/migrations) one by one, oldest first. Then create a public storage bucket called `property-images`.

**3. Make a PIN and a session secret.** Pick any six digits in place of `123456`:

```bash
pip install bcrypt
python -c "import bcrypt; print(bcrypt.hashpw(b'123456', bcrypt.gensalt()).decode())"
python -c "import secrets; print(secrets.token_hex(32))"
```

**4. Fill in `.env`.** These are enough for a first run:

```ini
ANTHROPIC_API_KEY=...
SUPABASE_URL=...
SUPABASE_SERVICE_ROLE_KEY=...
SESSION_SECRET=...
ADMIN_PIN_HASH='...'
```

Keep the single quotes around the PIN hash. It contains `$` signs, which Docker Compose would otherwise try to replace.

**5. Change `EMAIL_APPROVAL_SECRET`.** Leave it empty, or use a second long random value. The example file holds a placeholder that is easy to guess.

**6. Start it.**

```bash
docker compose up --build
curl http://localhost:8000/health   # {"status":"ok"}
```

Open <http://localhost:8000>, enter your PIN and press **New Run**.

## Settings

Everything lives in `.env`. The full list, with comments, is in [`.env.example`](../.env.example).

### Everyday

| Setting                                | What it does                                                  |
| -------------------------------------- | ------------------------------------------------------------- |
| `PUBLISH_MODE`                         | `shadow` (nothing is really posted) or `live`                 |
| `DAILY_COST_CAP_USD`                   | Most to spend on AI in a day. Default: `5.00`                 |
| `SCHEDULE_TIMEZONE`                    | Time zone of the weekly rhythm. Default: `Europe/Madrid`      |
| `ANTHROPIC_MODEL`                      | The model that writes the posts                               |
| `ADMIN_PIN_HASH`, `REVIEWER_PIN_HASH`  | The two PINs, as hashes                                       |
| `FRONTEND_URL`                         | Your dashboard's address, used for the links in emails        |

The Wednesday and Thursday times are set in [`scheduler.py`](../backend/scheduler.py). `SCHEDULE_DAY_OF_WEEK` and `SCHEDULE_HOUR` are still in the example file, but nothing reads them.

### Emails

| Setting                                | What it does                                                  |
| -------------------------------------- | ------------------------------------------------------------- |
| `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`  | The account that sends the emails. Empty means no emails      |
| `RECIPIENT_NAME`, `RECIPIENT_EMAIL`    | Who reviews the posts                                         |
| `EMAIL_APPROVAL_SECRET`                | Protects the approve button in emails. Empty hides the button |

### Facebook and Instagram

| Setting                     | What it does                                  |
| --------------------------- | --------------------------------------------- |
| `META_ACCESS_TOKEN`         | A long-lived System User token, used for both |
| `META_FACEBOOK_PAGE_ID`     | The Facebook Page                             |
| `META_INSTAGRAM_ACCOUNT_ID` | The Instagram business account                |

### LinkedIn

| Setting                                         | What it does                                                    |
| ----------------------------------------------- | --------------------------------------------------------------- |
| `LINKEDIN_ORGANIZATION_ID`                      | The company page, as a number                                   |
| `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET`  | From the app's Auth tab                                         |
| `LINKEDIN_REFRESH_TOKEN`                        | With the two above, access renews itself                        |
| `LINKEDIN_REFRESH_TOKEN_EXPIRY`                 | When that ends, so you get a warning email in time              |
| `LINKEDIN_ACCESS_TOKEN`, `LINKEDIN_TOKEN_EXPIRY` | The manual way: a token that lasts 60 days                     |

The LinkedIn app needs the **Community Management API** product, with the scopes `w_organization_social`, `r_organization_social` and `rw_organization_admin`.

## Going live

1. Run it in shadow mode until you are happy with the posts.
2. Check that your logins work. This only reads, it never posts:

   ```bash
   docker compose exec backend python scripts/diagnose_credentials.py
   ```

3. Set `PUBLISH_MODE=live` in `.env`, then run `docker compose up -d` so the change is picked up.

A platform with no credentials is skipped, so you can start with just one.

## Putting it on a Raspberry Pi

One script installs Docker and Cloudflare Tunnel, builds everything and starts it. It was tested on a Raspberry Pi 5 with 64-bit Raspberry Pi OS.

```bash
chmod +x setup-pi.sh && ./setup-pi.sh
```

At the end it prints the steps for giving the dashboard its own web address through [Cloudflare Tunnel](../cloudflare-tunnel.yml). You can skip its last step, about Cloudflare Access: sign-in now works with the PIN.

## Working on the code

| Task                      | Command                                             |
| ------------------------- | --------------------------------------------------- |
| Check the Python code     | `ruff check . && ruff format --check .`             |
| Run the backend tests     | `cd backend && python -m pytest tests`              |
| Start only the dashboard  | `cd frontend && npm install && npm run dev`         |
| Run the dashboard tests   | `cd frontend && npm test`                           |

- The backend tests need `pip install -r backend/requirements.txt`. The database tests are skipped unless `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` are set. Use a test project for those, because they write to it.
- `npm run dev` does not pass sign-in requests on to the backend yet. To use the whole app, open <http://localhost:8000>.

Every push is checked by [CI](../.github/workflows/ci.yml): code style, both Docker builds, and whether the app starts.

## Keeping it safe

- Never commit `.env`.
- The Supabase service key can do everything in your database. It stays on the server and never reaches the browser.
- PINs are stored as hashes, and sign-in allows five tries a minute.
- The container answers only on the machine itself. The tunnel is the only way in from outside.
- The browser that opens web pages runs in its own container, with a memory limit and no port open to the outside.
