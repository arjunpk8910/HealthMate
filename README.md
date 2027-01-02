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

Set `GEMINI_API_KEY` from [Google AI Studio](https://aistudio.google.com/apikey) for prescription scans. General chat uses a separate `GROQ_API_KEY` from the [Groq console](https://console.groq.com/keys). Keep all keys in the server environment or the ignored `.env` beside `manage.py`. Restart Django after changing settings. Never expose keys to browsers or commit them.

For automatic failover, enable the [Cloud Vision API](https://cloud.google.com/vision/docs/ocr) in the Google Cloud project and set `GOOGLE_VISION_API_KEY` in the same server environment. Restrict the key to Cloud Vision. Restart Django after setting it. No Vision key is required for Gemini-only scanning.

Run `python manage.py check` to detect accidentally concatenated provider keys. This checks configuration locally. For live failures, check the provider name, status and reason code in the server log. For a Gemini 401, verify the complete AI Studio key is on its own line. For a Cloud Vision 403, check that the key's project has billing and the Vision API enabled and its key restrictions allow the service and the server's outbound IP.

HealthMate tries Gemini first. On service errors, unreadable text, empty results or malformed JSON, it sends the prepared pages to Cloud Vision once for document OCR if configured. A local parser reads common English medicine headings, strengths, daily frequencies, explicit times, durations and ISO start dates. No OCR text goes to general chat. A missing page or an unrecognized schedule returns to manual review. No reminders are saved until confirmation.

The optional model overrides default to the following values.

```dotenv
GEMINI_VISION_MODEL=gemini-3.5-flash-lite
GROQ_CHAT_MODEL=openai/gpt-oss-20b
```

The upload picker and drag-and-drop composer send one multipart `prescription_file` to `POST /bot/parse-prescription/`. The response includes a JSON schedule and an editable preview. Text chat rejects files. The Confirm button submits the current preview ID to `/bot/sync-calendar/` to activate reminders and sync a connected calendar.

Open `/bot/` after signing in. Local mode supports appointment and reminder tools without an API key. Groq enabled means the key is present. General chat sends the current prompt and up to 12 recent conversational messages to Groq. The server handles doctor lists, bookings and reminders through Django ORM queries. Starting over or signing out clears chat history and pending previews from the session and removes the chat’s prescription images and PDFs from media storage. Confirmed reminders, appointments and uploads from other sessions are preserved.

Drop one PNG, JPEG, WEBP or PDF up to 10 MB into the chat or use the paperclip. Sending the message submits the attachment. Django sends the image to [Gemini](https://ai.google.dev/gemini-api/docs/image-understanding) with a [JSON schema](https://ai.google.dev/gemini-api/docs/structured-output). The chat receives the normalized schedule and editable preview in the JSON response. PDFs require Poppler's pdftoppm on the server and support up to three pages.

Django normalizes each daily medicine before presenting a schedule. Each course requires a name, dosage, one to four distinct 24-hour `HH:MM` times matching `frequency_per_day`, an ISO start date and a duration of 1–90 days. As-needed medicines are excluded from recurring reminders. Explicit dayparts can supply timing information. Without explicit clocks, the app proposes a preset matching the daily frequency. TID defaults to 08:00, 13:00 and 20:00. Unresolved frequencies or conflicting clocks produce a review suggestion of 08:00 and 20:00 starting today in Asia/Kolkata. Valid durations are retained. A missing or invalid duration defaults to seven days.

Every scan, manual entry and edit requires explicit confirmation of the current preview. Legacy automatic confirmation preferences are ignored. Check the suggested times and frequency against the original directions, especially if the scanned daily count differs. A successful scan shows only the review card, including when some times are suggested. Choose **Edit Details** for individual reminders or **Enter manually** for a prefilled form. **Back to review** discards unsubmitted manual changes. The manual form opens automatically only when no reviewable schedule was extracted. Typed chat replies cannot confirm reminders. Editing invalidates the previous confirmation button. Cancel discards the pending preview.

Django validates the entire schedule again before saving. A connected Google Calendar receives one recurring event per time slot with an RFC 3339 start and end, a daily RRULE limited to the course length, and a popup at the event start. Use the saved prescription card to sync after connecting or to retry a failed sync. Reconnecting alone does not submit prescription events.

If only some clock times are present, choose Edit Details, enter verified times and confirm. Unclear, conflicting or unsupported schedules require correction before saving. If the scan fails, enter verified details manually on the dashboard. Use synthetic data for testing.

Run the test suite from this directory using `DJANGO_DB_ENGINE=sqlite python manage.py test healthmeate`. Provider tests use mocked responses and require no live key.

### Google Calendar setup

Enable the [Google Calendar API](https://console.cloud.google.com/apis/library/calendar-json.googleapis.com) in the project that owns the web OAuth client. Register the exact redirect URLs in its authorized redirect URIs. For local development, open HealthMate at `http://localhost:8000` and set these values in the ignored `.env` file.

```dotenv
GOOGLE_CLIENT_ID=<web client ID>
GOOGLE_CLIENT_SECRET=<web client secret>
GOOGLE_OAUTH_REDIRECT_URI=http://localhost:8000/auth/google/callback/
GOOGLE_REDIRECT_URI=http://localhost:8000/auth/google/callback/
```

Both flows can share the registered callback. The Calendar connection also supports a separate registered `/reminders/google/callback/` URL via `GOOGLE_REDIRECT_URI`. Restart Django after changing the environment. Connect from the browser that started authorization so the signed state matches the session.

HealthMate requests [calendar.events](https://developers.google.com/workspace/calendar/api/v3/reference/events/insert) with offline access. Refresh tokens belong to individual profiles and must never be put in shared environment variables. If the API is disabled, enable it in the OAuth client project and retry from the saved prescription card. For revoked access, reconnect and grant permission to edit events before retrying. A retry skips events already marked synced.

On the dashboard, **Manual Sync** sends pending, active, untaken doses for the signed-in account, including future courses. It skips expired courses and reminders already linked to Calendar. Confirmed prescriptions retain their schedule timezone. Doses with no saved timezone use the browser timezone or Django's current timezone when unavailable. The POST endpoint `/api/medicine-schedule/sync-calendar` requires a session and CSRF token. It returns `success`, `synced`, `skipped`, `failed` and `errors`. During sync, the button disables itself (`Syncing...`, `aria-busy="true"`) to prevent double-clicks, then displays a toast with synced/skipped counts or an actionable inline error with a reconnect link on `401`. After a partial failure, retry to send the remaining doses.

HealthMate prevents duplicate Google Calendar events across repeated syncs and updates by:
- Skipping reminders already marked synced or carrying a stored `google_event_id` during batch Manual Sync.
- Attaching a deterministic [stable Google Calendar event ID](https://developers.google.com/workspace/calendar/api/guides/create-events) (`uuid5` of user, record ID, and creation timestamp) plus `extendedProperties.private.healthmateReminderId` to recover inserts when a prior response was lost (`409` → `events.get`).
- Patching existing Calendar events in place when a saved reminder is updated (`add_medicine` / `toggle_medicine`), and recreating the event with a new stored ID if Google returns `404`/`410` (deleted remotely).

### Profile, Settings & Navigation

- **Shared sidebar (`healthmeate/templates/healthmeate/sidebar.html`)**: Included by `base.html` across all authenticated and guest views (Dashboard, Dr Booking, AI Health Bot, Workout Plans, Reports, and Admin Panel for staff). Uses unified `--shell-gap` spacing in `base-style.css`, marks the active route with `.active` and `aria-current="page"`, and collapses into an accessible mobile drawer (`visibility: hidden` when closed, backdrop/close button/`Escape` to dismiss) on viewports `<= 900px`. **Settings** lives strictly in the top-right profile dropdown menu (`#profilePanel`).
- **Settings page (`/settings/`)**: Focused on Passport / Profile Photo upload and Connected Accounts / Google Calendar Sync preferences. The header shortcut link is labeled **More Settings** (replacing the earlier "View Medical Summary" label) and links directly to `/profile/`, alongside direct tab links for Personal Info, Medical Info, Emergency Contact, and Security & Password.
- **Profile Settings page (`/profile/`)**: Hosts all sensitive personal, medical, emergency contact, appointment history, and password controls across five isolated tabs: **Personal Info**, **Medical Info**, **Emergency Contact**, **My Appointments**, and **Security**. Only the active tab panel is visible (inactive panels carry `hidden` and `aria-hidden="true"`), preserving unsaved form inputs across switches. Supports full WAI-ARIA keyboard navigation (`role="tablist"`, `role="tab"`, `aria-selected`, `role="tabpanel"`, roving `tabindex`, `ArrowLeft`/`ArrowRight`, `Home`/`End`) and URL hash deep-linking (`#personal`, `#medical`, `#emergency`, `#appointments`, `#security`).
- **Scoped controls**: Password modifications and personal/medical/emergency data inputs live strictly inside `/profile/` rather than top-level dashboard or overview views.

### Project structure

```text
code/
├── config/                 # Django settings, URLs, WSGI/ASGI
├── healthmeate/
│   ├── models.py           # UserProfile, MedicineSchedule, Appointment, HealthReport, WorkoutRoutine
│   ├── views.py            # Page views, prescription workflow, manual_medicine_sync, profile/settings
│   ├── urls.py             # App routes
│   ├── guest.py            # Anonymous 1-hour guest preview views
│   ├── services/           # gemini_api, cloud_vision, groq_api, google_calendar, health_bot, pdf_service
│   ├── static/css/         # theme.css, base-style.css, dashboard-style.css, booking/workout/bot/guest CSS
│   ├── static/js/          # app.js, theme.js, medicine-sync.js, chat.js
│   ├── templates/healthmeate/
│   │   ├── base.html       # Unified layout shell
│   │   ├── sidebar.html    # Shared reusable sidebar component
│   │   ├── dashboard.html  # Overview, Today's Medicine Schedule + Manual Sync, vitals, recent reports
│   │   ├── profile.html    # 5-tab Profile, Medical, Emergency, Appointments & Security page
│   │   └── settings.html   # Passport photo, Google OAuth/Calendar sync, More Settings link
│   └── test_*.py, tests.py # Automated test suites
├── manage.py
└── requirements.txt
```

### Troubleshooting

- **MySQL connection refused during tests**: Run local checks and tests with `DJANGO_DB_ENGINE=sqlite python manage.py test healthmeate` when MySQL is not running on `127.0.0.1:3306`.
- **Google Calendar sync returns 401 or disabled API error**: Confirm `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and redirect URIs match the Google Cloud OAuth client, ensure the Google Calendar API is enabled, then reconnect from `/settings/` with event-editing permission.
- **Pending migrations**: After pulling updates, run `python manage.py migrate` before starting the server.
- **Stale CSS/JS after updates**: Hard-refresh the browser (`Ctrl+Shift+R`) or bump the `?v=` query parameter on the linked stylesheet/script in the template.

### Guest access and private uploads

Use **Continue as Guest** on the login page to start an anonymous, one-hour preview.
Only the guest flag and expiry are required in the Django session. Doctor filters
and sample checklist changes stay in the page. Logout deletes the session.
Run `python manage.py clearsessions` periodically to purge expired sessions
that visitors abandoned without logging out.

Forward `/media/` requests to Django in production. Serving the upload directory
directly from a web server or public bucket bypasses the access checks for
prescriptions and profile photos. Keep static assets under `/static/` separate.
