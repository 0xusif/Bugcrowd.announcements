# Gmail → Discord Notifier (GitHub Actions)

Monitors a Gmail inbox every 5 minutes via the **Gmail API (OAuth2)** and instantly posts new emails from a specific sender to a **Discord channel** using a Webhook.

Everything runs serverless inside GitHub Actions — no VPS, no cron tab, no Google Apps Script.

---

## 📂 Repo structure

```
.
├── .github/
│   └── workflows/
│       └── gmail_check.yml      # Cron-triggered Actions workflow
├── .env.example                 # Reference card for every required secret
├── .gitignore
├── check_gmail.py               # Core script (Gmail fetch → Discord POST)
├── processed_ids.json           # Persisted set of already-notified message IDs
└── README.md                    # This file
```

---

## ⚡ How it works (high-level)

```
Every 5 min (cron)
        │
        ▼
  GitHub Actions runner starts
        │
        ▼
  check_gmail.py authenticates with Gmail API using a Google Cloud
  service-account key (OAuth2, read-only scope)
        │
        ▼
  Fetches the latest messages matching  from:<target sender>
        │
        ▼
  Compares message IDs against processed_ids.json  →  skips duplicates
        │
        ▼
  For each NEW message:
    • extracts sender name/email, date (Cairo time), subject, plain-text body
    • POSTs a formatted Discord embed to the webhook
    • adds the message ID to the processed set
        │
        ▼
  Commits the updated processed_ids.json back to the repo
  (state survives across ephemeral runners)
```

---

## 🔧 Setup guide

### 1. Google Cloud — create a service account & enable the Gmail API

These steps give the script permission to read your Gmail inbox.

1. Go to [Google Cloud Console](https://console.cloud.google.com/) and create a new project (or use an existing one).

2. **Enable the Gmail API**
   - Navigation menu → APIs & Services → Library
   - Search for `Gmail API` → Enable it.

3. **Create a service account**
   - APIs & Services → Credentials → Create Credentials → Service account
   - Fill in a name (e.g. `gmail-discord-bot`).
   - Role: leave as default for now (you can restrict later).
   - Click **Create and continue → Done**.

4. **Generate a JSON key**
   - Click on the service account you just created.
   - Go to the **Keys** tab → Add key → Create new key → JSON.
   - Download and **save the JSON file somewhere safe** — you will paste its contents into a GitHub secret in Step 3 below.  Delete the file afterwards.

5. **Grant inbox access (domain-wide delegation)**

   > **Google Workspace (corporate / school account):**
   > - Go to [Google Workspace Admin Console](https://admin.google.com) → Security → API controls → Domain-wide delegation → Add new entry.
   > - Paste the service account's **Client ID** (visible on its info page in Cloud Console).
   > - Under OAuth Scopes enter exactly: `https://www.googleapis.com/auth/gmail.readonly`
   > - Save.
   >
   > **Personal Gmail (@gmail.com):**
   > Personal Gmail does **not** support domain-wide delegation out of the box.  The simplest production-ready workaround is to use the [Gmail OAuth consent flow](https://developers.google.com/identity/protocols/oauth2) to obtain a refresh token for your personal account and store that token as a secret instead of using a service account.  See the *Personal Gmail* section at the bottom of this README for details.

---

### 2. Discord — create a Webhook

1. Open the channel you want notifications in.
2. Click the **⚙️ gear icon** (Edit Channel) → **Integrations** → **Webhooks**.
3. Click **New Webhook** → give it a name → pick the channel → **Copy Link**.
4. Keep the URL handy — you will add it as a GitHub secret next.

---

### 3. GitHub — add secrets to your repo

Go to **Your Repo → Settings → Secrets and variables → Actions** and create each of the following secrets.  The *Value* column is exactly what to paste in.

| Secret name | Value |
|---|---|
| `GOOGLE_SERVICE_ACCOUNT_JSON` | The **entire contents** of the JSON key file you downloaded in Step 1.4.  Do NOT base64-encode it. |
| `GMAIL_USER_EMAIL` | The Gmail address whose inbox you are monitoring (e.g. `you@gmail.com`). |
| `TARGET_SENDER_EMAIL` | The sender you want to be notified about (e.g. `ahmed@gmail.com`). |
| `DISCORD_WEBHOOK_URL` | The webhook URL you copied in Step 2. |

`PROCESSED_IDS_FILE` is optional — it defaults to `processed_ids.json` and you almost certainly do not need to change it.

---

### 4. Enable the workflow

1. Make sure the `gmail_check.yml` workflow file is on your **default branch** (usually `main`).
2. Go to **Actions** in your repo.  If you see a banner saying "Actions are disabled", click **Enable**.
3. Click **Gmail → Discord Notifier → Enable workflow** (if prompted).
4. To test immediately without waiting 5 minutes, click **Run workflow** → pick your branch → **Run workflow**.
5. Watch the job logs — you will see exactly which emails were found, which were skipped, and whether the Discord POST succeeded.

---

## 🔄 How state (deduplication) works

GitHub Actions runners are **ephemeral** — the VM is destroyed after every job.  To remember which emails have already been posted to Discord, the script writes the set of processed Gmail message IDs to `processed_ids.json`.  The workflow then **commits that file back to the repo** using the built-in `GITHUB_TOKEN`.

* The commit uses the `github-actions[bot]` identity, which **does not** re-trigger cron workflows — no infinite loop.
* If you ever need to "reset" and re-notify on all recent emails, simply empty `processed_ids.json` back to `[]` and push.

---

## 🕐 Timezone

Received timestamps are displayed in **Africa/Cairo** (EET / EEST, UTC+2 / UTC+3 with DST).  To change this, edit the `cairo_tz` line in `check_gmail.py`:

```python
cairo_tz = ZoneInfo("Africa/Cairo")   # ← replace with any IANA timezone string
```

---

## 🛠 Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Job fails with `403 Forbidden` | Service account not authorised to read the mailbox | Re-check domain-wide delegation (Step 1.5) and that the Gmail API is enabled. |
| Job fails with `KeyError: 'GOOGLE_SERVICE_ACCOUNT_JSON'` | Secret not set or misspelled | Double-check the secret name in Settings → Secrets. |
| Emails are found but Discord POST returns `401` | Webhook URL is wrong or revoked | Regenerate the webhook in Discord and update the secret. |
| Same email posted to Discord twice | `processed_ids.json` was not committed or was reset | Check the Actions log for the commit step.  Make sure the workflow has write permissions (`permissions: contents: write` — already set via the default `GITHUB_TOKEN`). |
| No emails ever detected | Gmail search returns 0 results | Manually send a test email from `ahmed@gmail.com` to your inbox and re-run the workflow.  Check that `TARGET_SENDER_EMAIL` matches exactly. |

---

## 🔒 Personal Gmail (no Workspace)

If you are using a **personal @gmail.com account**, domain-wide delegation is unavailable.  The recommended approach is:

1. Register your project in the [Google OAuth2 consent screen](https://console.cloud.google.com/apis/credentials/consent).
2. Create an **OAuth 2.0 Client ID** (Application type: Desktop app).
3. Run a one-time local script that opens a browser, lets you grant consent, and captures the **refresh token**.  A minimal example using `google-auth-oauthlib`:

   ```python
   from google_auth_oauthlib.flow import InstalledAppFlow
   import json

   flow = InstalledAppFlow.from_client_secrets_file(
       "client_secret.json",                                  # downloaded from Cloud Console
       scopes=["https://www.googleapis.com/auth/gmail.readonly"]
   )
   creds = flow.run_local_server(port=8080)
   print(json.dumps({"refresh_token": creds.refresh_token}))  # save this
   ```

4. Store the **refresh token** and the **client_secret.json** contents as two new GitHub secrets (`GMAIL_REFRESH_TOKEN` and `GMAIL_CLIENT_SECRET_JSON`).
5. Modify `_build_gmail_service()` in `check_gmail.py` to use `google.oauth2.credentials.Credentials` with the refresh token instead of the service-account flow.  Happy to generate that variant if you need it.

---

## 📝 License

MIT — do whatever you want.
