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

Create a key in the [Groq console](https://console.groq.com/keys). Set `GROQ_API_KEY` in the server environment or the ignored `.env` beside `manage.py`. Restart Django after changing settings. Never commit the key or put it in JavaScript.

The optional model settings below show the defaults. Check [Groq models](https://console.groq.com/docs/models) and [vision support](https://console.groq.com/docs/vision) before overriding them.

```dotenv
GROQ_API_KEY=
GROQ_CHAT_MODEL=openai/gpt-oss-20b
GROQ_VISION_MODEL=qwen/qwen3.8-27b
```

Open `/bot/` after signing in. Local mode supports appointment and reminder tools without an API key. Groq enabled means the key is present. General chat sends the current prompt and up to 12 recent conversational messages to Groq. The server handles doctor lists, bookings and reminders through Django ORM queries. Starting over clears chat history, the selected doctor, pending offers and unconfirmed prescription reminders. Saved records remain in the database.

Prescription scanning sends images to Groq. PDF uploads require Poppler's `pdftoppm` on the server and support up to three pages. Review each reminder before confirming. If the scan is incomplete or the provider is unavailable, enter verified details manually. Use synthetic data for testing.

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
