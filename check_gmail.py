"""
check_gmail.py
──────────────
Reads new emails from a specific sender via the Gmail API (OAuth2),
extracts key fields, and forwards them to a Discord channel via Webhook.

All configuration is driven by environment variables — see .env.example.
"""

import os
import json
import base64
import logging
from datetime import datetime, timezone

import requests                                          # Discord POST
from google.oauth2 import service_account                # OAuth2 token management
from googleapiclient.discovery import build              # Gmail REST API client
from googleapiclient.errors import HttpError             # API-specific exceptions

# ---------------------------------------------------------------------------
# Logging — visible in the Actions log tab for every run.
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S UTC",
)
logger = logging.getLogger(__name__)


# ===========================================================================
# ⚙️  CONFIGURATION  — everything is pulled from env vars.
# ===========================================================================

# The full JSON key for the Google service account, pasted as a single secret.
GOOGLE_SERVICE_ACCOUNT_JSON: str = os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]

# Discord Webhook URL (channel → Integrations → Webhooks → New Webhook).
DISCORD_WEBHOOK_URL: str = os.environ["DISCORD_WEBHOOK_URL"]

# Only emails FROM this address are processed.
TARGET_SENDER_EMAIL: str = os.environ["TARGET_SENDER_EMAIL"]

# Relative path to the JSON file that stores already-processed message IDs.
# The GitHub Actions workflow commits this file back to the repo after each run.
PROCESSED_IDS_FILE: str = os.environ.get("PROCESSED_IDS_FILE", "processed_ids.json")

# The Gmail account to impersonate.  Must be the same address that was granted
# domain-wide delegation in Google Workspace, OR the owner of the service
# account if you are using a personal Gmail with the "less secure apps"
# workaround.  See README for the full explanation.
GMAIL_USER_EMAIL: str = os.environ.get("GMAIL_USER_EMAIL", TARGET_SENDER_EMAIL)
# ^ If you are monitoring YOUR OWN inbox (the common case) you can leave this
#   unset and it defaults to TARGET_SENDER_EMAIL.  If you are impersonating a
#   different user via domain-wide delegation, set this to that user's address.


# ===========================================================================
# 🔐  GOOGLE OAUTH2  —  build an authorised Gmail API client.
# ===========================================================================

# Gmail API scope — read-only is all we need.
GMAIL_SCOPE = ["https://www.googleapis.com/auth/gmail.readonly"]


def _build_gmail_service():
    """
    Parses the service-account JSON from the environment, creates credentials
    with the correct scope, optionally delegates to GMAIL_USER_EMAIL, and
    returns a fully-authenticated Gmail API resource object.
    """
    # The secret is a JSON string; parse it into a dict.
    sa_info = json.loads(GOOGLE_SERVICE_ACCOUNT_JSON)

    credentials = service_account.Credentials.from_service_account_info(
        sa_info,
        scopes=GMAIL_SCOPE,
    )

    # Domain-wide delegation: impersonate the target mailbox.
    # If you skip this (personal Gmail), you will need to handle auth
    # differently — see the README "Personal Gmail" section.
    credentials = credentials.with_subject(GMAIL_USER_EMAIL)

    # Build the REST client.  `cache_discovery=False` avoids a noisy warning
    # inside GitHub Actions (no writable cache dir).
    service = build("gmail", "v1", credentials=credentials, cache_discovery=False)
    return service


# ===========================================================================
# 💾  PERSISTENCE  —  read / write the set of already-processed message IDs.
# ===========================================================================


def _load_processed_ids() -> set:
    """Reads processed_ids.json from disk; returns an empty set if missing."""
    try:
        with open(PROCESSED_IDS_FILE, "r") as f:
            return set(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()


def _save_processed_ids(ids: set) -> None:
    """Writes the current set of processed IDs back to disk as a JSON array."""
    with open(PROCESSED_IDS_FILE, "w") as f:
        json.dump(list(ids), f, indent=2)


# ===========================================================================
# 📬  GMAIL  —  fetch and decode messages.
# ===========================================================================


def _fetch_new_messages(service) -> list[dict]:
    """
    Calls users.messages.list with a 'from:' query filter.
    Returns the raw list-of-dicts from the API (each dict has at least an 'id').
    """
    try:
        result = (
            service.users()
            .messages()
            .list(
                userId="me",
                q=f"from:{TARGET_SENDER_EMAIL}",
                maxResults=50,  # 50 is plenty for a 5-min polling window.
            )
            .execute(num_retries=3)  # Automatic retry on transient 5xx errors.
        )
        # The API returns {"messages": [...]} or omits the key entirely when
        # there are zero results.
        return result.get("messages", [])

    except HttpError as e:
        logger.error("Gmail API error while listing messages: %s", e)
        return []


def _get_message_detail(service, message_id: str) -> dict | None:
    """
    Fetches the full RFC-822 payload for a single message.
    Returns the parsed dict or None on failure.
    """
    try:
        return (
            service.users()
            .messages()
            .get(userId="me", id=message_id, format="full")
            .execute(num_retries=3)
        )
    except HttpError as e:
        logger.error("Gmail API error fetching message %s: %s", message_id, e)
        return None


def _extract_header(headers: list[dict], name: str) -> str:
    """Helper: pull a single header value from the headers list by name."""
    for h in headers:
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


def _decode_body(message_payload: dict) -> str:
    """
    Recursively walks the MIME payload to find the plain-text part.
    Gmail API base64-encodes each part; we decode to UTF-8.
    Returns the first text/plain part found, or an empty string.
    """
    # Multipart messages nest their parts under a "parts" key.
    if "parts" in message_payload:
        for part in message_payload["parts"]:
            # Recurse into nested multipart structures (e.g. mixed > alternative).
            if "parts" in part:
                result = _decode_body(part)
                if result:
                    return result
            # We only want plain text — skip HTML and attachments.
            if part.get("mimeType") == "text/plain":
                data = part.get("body", {}).get("data", "")
                if data:
                    return base64.urlsafe_b64decode(data).decode("utf-8")
    else:
        # Single-part message (no "parts" key) — body is directly on the payload.
        if message_payload.get("mimeType") == "text/plain":
            data = message_payload.get("body", {}).get("data", "")
            if data:
                return base64.urlsafe_b64decode(data).decode("utf-8")

    return ""


def _parse_message(service, message_id: str) -> dict | None:
    """
    Orchestrates fetching + parsing a single Gmail message.
    Returns a clean dict with the fields we care about, or None on failure.
    """
    raw = _get_message_detail(service, message_id)
    if not raw:
        return None

    payload  = raw.get("payload", {})
    headers  = payload.get("headers", [])

    # --- Extract fields -----------------------------------------------------
    sender_raw   = _extract_header(headers, "From")
    # "From" is typically  "Display Name <email@example.com>"
    # Split into the two parts we need.
    if "<" in sender_raw and ">" in sender_raw:
        sender_name  = sender_raw.split("<")[0].strip().strip('"')
        sender_email = sender_raw.split("<")[1].split(">")[0].strip()
    else:
        sender_name  = ""
        sender_email = sender_raw.strip()

    subject = _extract_header(headers, "Subject") or "(no subject)"

    # internalDate is milliseconds since epoch (UTC).  Convert to a readable
    # Cairo-time string.  We keep it UTC-aware and then shift to +02:00 / +03:00.
    internal_date_ms = int(raw.get("internalDate", 0))
    received_dt      = datetime.fromtimestamp(internal_date_ms / 1000, tz=timezone.utc)

    # Format in Cairo local time (EET = UTC+2, EEST = UTC+3).
    # Python's zoneinfo handles DST automatically.
    try:
        from zoneinfo import ZoneInfo                    # Python 3.9+
        cairo_tz = ZoneInfo("Africa/Cairo")
    except ImportError:                                  # Fallback: fixed +2 offset
        from datetime import timedelta
        cairo_tz = timezone(timedelta(hours=2))

    received_local = received_dt.astimezone(cairo_tz).strftime("%Y-%m-%d %H:%M:%S %Z")

    # Decode the plain-text body.
    body = _decode_body(payload)

    return {
        "sender_name":  sender_name,
        "sender_email": sender_email,
        "date":         received_local,
        "subject":      subject,
        "body":         body,
    }


# ===========================================================================
# 📤  DISCORD  —  post a rich embed to the webhook.
# ===========================================================================

# Discord embed field values are capped at 1 024 characters.
MAX_BODY_LENGTH = 1024


def _send_to_discord(data: dict) -> None:
    """
    Builds a Discord embed and POSTs it to the configured webhook URL.
    Raises on HTTP errors so the caller can log them.
    """
    # Truncate body if necessary — append ellipsis so the reader knows.
    body_display = (
        data["body"][:MAX_BODY_LENGTH - 1] + "…"
        if len(data["body"]) > MAX_BODY_LENGTH
        else data["body"]
    )

    embed = {
        "title":       "📧 New Email Received",
        "description": "A new email has arrived from the monitored sender.",
        "color":       0x5865F2,               # Discord blurple
        "fields": [
            {
                "name":   "👤 Sender",
                "value":  f"**{data['sender_name']}**\n`{data['sender_email']}`",
                "inline": True,
            },
            {
                "name":   "📅 Received",
                "value":  data["date"],
                "inline": True,
            },
            {
                "name":   "📌 Subject",
                "value":  data["subject"],
                "inline": False,
            },
            {
                "name":   "📝 Body",
                "value":  body_display or "*(empty)*",
                "inline": False,
            },
        ],
        "footer": {
            "text": "Gmail → Discord · GitHub Actions"
        },
    }

    payload = {"embeds": [embed]}

    response = requests.post(
        DISCORD_WEBHOOK_URL,
        json=payload,
        timeout=10,                            # Don't hang the runner forever.
    )

    # Discord returns 204 (No Content) on success for embeds.
    if response.status_code not in (200, 204):
        logger.error(
            "Discord webhook returned %d: %s",
            response.status_code,
            response.text,
        )
        response.raise_for_status()            # Bubble up so the job fails visibly.


# ===========================================================================
# 🚀  MAIN  —  entry point.
# ===========================================================================


def main():
    logger.info("--- Gmail check started ---")

    # 1. Authenticate and build the Gmail API client.
    service = _build_gmail_service()
    logger.info("Gmail API client authenticated.")

    # 2. Load the IDs we have already processed (persisted between runs).
    processed_ids = _load_processed_ids()
    logger.info("Loaded %d previously processed message IDs.", len(processed_ids))

    # 3. Fetch the latest messages matching our sender filter.
    messages = _fetch_new_messages(service)
    logger.info("Gmail returned %d message(s) matching the filter.", len(messages))

    # Track whether anything changed so we only write to disk when needed.
    new_count = 0

    # 4. Walk through each message.
    for msg_stub in messages:
        msg_id = msg_stub["id"]

        # --- Deduplication --------------------------------------------------
        if msg_id in processed_ids:
            continue                           # Already notified — skip.

        # 5. Fetch the full message and parse it.
        parsed = _parse_message(service, msg_id)
        if not parsed:
            logger.warning("Could not parse message %s — skipping.", msg_id)
            continue

        logger.info("New email detected (id=%s, subject=%s).", msg_id, parsed["subject"])

        # 6. Send to Discord.
        _send_to_discord(parsed)
        logger.info("Successfully posted to Discord.")

        # 7. Mark as processed.
        processed_ids.add(msg_id)
        new_count += 1

    # 8. Persist updated IDs back to the file (the workflow will commit it).
    _save_processed_ids(processed_ids)
    logger.info(
        "--- Gmail check finished. %d new email(s) forwarded. ---",
        new_count,
    )


if __name__ == "__main__":
    main()
