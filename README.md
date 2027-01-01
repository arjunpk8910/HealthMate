# HealthMate

## Passwords

New passwords must contain at least 8 characters, including an uppercase letter,
a lowercase letter, a decimal digit and a punctuation mark or symbol. Spaces
do not count as special characters. Django also checks for common passwords and
similarity to account details.

To create or update the local development admin with `python manage.py ensure_admin`,
set `DJANGO_SUPERUSER_PASSWORD` in the command's environment. The command validates
the password before saving and never prints it.

## Health bot

Set `GEMINI_API_KEY` from [Google AI Studio](https://aistudio.google.com/apikey) for prescription scans. General chat uses a separate `GROQ_API_KEY` from the [Groq console](https://console.groq.com/keys). Keep both in the server environment or the ignored `.env` beside `manage.py`. Restart Django after changing settings. Never expose keys to browsers or commit them.

The optional model overrides default to the following values.

```dotenv
GEMINI_VISION_MODEL=gemini-3.5-flash-lite
GROQ_CHAT_MODEL=openai/gpt-oss-20b
```

The upload picker and drag-and-drop composer send one multipart `prescription_file` to `POST /bot/parse-prescription/`. The response includes a JSON schedule and an editable preview. Text chat rejects files. Only Confirm submits the current preview ID to `/bot/sync-calendar/` to activate reminders and sync a connected calendar.

Open `/bot/` after signing in. Local mode supports appointment and reminder tools without an API key. Groq enabled means the key is present. General chat sends the current prompt and up to 12 recent conversational messages to Groq. The server handles doctor lists, bookings and reminders through Django ORM queries. Starting over clears chat history, the selected doctor, pending offers and unconfirmed prescription reminders. Saved records remain in the database.

Drop one PNG, JPEG, WEBP or PDF up to 10 MB into the chat or use the paperclip. Sending the message submits the attachment. Django sends the image to [Gemini](https://ai.google.dev/gemini-api/docs/image-understanding) with a [JSON schema](https://ai.google.dev/gemini-api/docs/structured-output). The chat receives the normalized schedule and editable preview in the JSON response. PDFs require Poppler's pdftoppm on the server and support up to three pages.

The vision service extracts medication names, doses and daily frequencies into a session preview. If a start date or duration is missing, enter verified values in Edit Details before confirming. Each saved course requires a start date and duration of 1–90 days. Review or edit it, then click **Confirm** on the latest preview to save and activate it. Typed replies cannot confirm reminders. Editing invalidates the previous confirmation button. Cancel discards the preview without creating reminders or calendar events. Printed clock times take priority. When clocks are absent, default alerts use 8 AM for OD or morning, 8 PM for night, both for BD or morning/night, and 8 AM, 2 PM and 8 PM for TID in the app time zone. These times are labeled as app defaults. Connected Google Calendars receive recurring popup alarms. Check the dates, dose and times against the original before relying on reminders.

If only some clock times are present, choose Edit Details, enter verified times and confirm. Unclear, conflicting or unsupported schedules require correction before saving. If the scan fails, enter verified details manually on the dashboard. Use synthetic data for testing.

Run the test suite from this directory using `DJANGO_DB_ENGINE=sqlite python manage.py test healthmeate`. Provider tests use mocked responses and require no live key.

### Guest access and private uploads

Use **Continue as Guest** on the login page to start an anonymous, one-hour preview.
Only the guest flag and expiry are required in the Django session. Doctor filters
and sample checklist changes stay in the page. Logout deletes the session.
Run `python manage.py clearsessions` periodically to purge expired sessions
that visitors abandoned without logging out.

Forward `/media/` requests to Django in production. Serving the upload directory
directly from a web server or public bucket bypasses the access checks for
prescriptions and profile photos. Keep static assets under `/static/` separate.
