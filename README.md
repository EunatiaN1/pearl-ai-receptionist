# Pearl — Universal AI Receptionist

One receptionist, many businesses. Pearl answers **phone calls**, **SMS**, **WhatsApp** and **website chat**, and can:
- answer questions
- book, find, move and cancel appointments
- take messages
- escalate to a human, including live call transfer
- send confirmations

She does all of this using only the information in each business's config file.

## How it works
```
Caller ──► Twilio number ──► /voice/incoming ──► Pearl (Gemini + tools) ──► spoken reply
WhatsApp/SMS ──► /messaging/incoming ──┘          │
Website ──► /chat ─────────────────────┘          ├─ SQLite (appointments, messages, escalations — per business)
                                                  └─ Staff alerts (email / SMS / WhatsApp)
```
- **Brain:** Google Gemini (`gemini-4-hydrogen`), using the Pearl master instructions in `pearl/prompt.py`.
- **Phone / SMS / WhatsApp:** Twilio. The number that was dialled decides which business Pearl represents.
- **Businesses:** one YAML file per business in `businesses/`. They're kept fully separate.

## Setup (about 15 minutes)
1. `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`
2. `cp .env.example .env`, then fill in `GEMINI_API_KEY` (and the Twilio details when you're ready for calls).
3. Edit or copy `businesses/bright-smile-dental.yaml` for your business.
4. Test in the terminal: `.venv/bin/python cli.py bright-smile-dental`
5. Start the server: `.venv/bin/uvicorn pearl.app:app --port 8000`, then open http://localhost:8000 for web chat.

## Connecting a real phone number
1. Buy a number in the Twilio Console and put it in the business YAML under `phone_numbers`.
2. Make the server public: deploy it (Render, Railway, Fly.io or Cloud Run), or use `ngrok http 8000` for testing. Set `PUBLIC_BASE_URL`.
3. In Twilio → Phone Numbers → your number:
   - **A call comes in** → Webhook `POST https://YOUR_URL/voice/incoming`
   - **A message comes in** → Webhook `POST https://YOUR_URL/messaging/incoming`
4. For WhatsApp, point the Twilio WhatsApp sender to the same `/messaging/incoming` URL.
5. Call the number. Pearl answers.

## Adding a new business & Owner Dashboard
- Open `http://localhost:8000/admin` and sign in with `PEARL_ADMIN_KEY` to manage bookings, messages, escalations, conversation transcripts, call logs, reminders, and business configs.
- Or copy a YAML file in `businesses/`, give it its own Twilio number/email, and call `POST /admin/reload` (header `x-admin-key`).
- Embed Pearl on any website with `<script src="https://YOUR_URL/widget.js?b=bright-smile-dental"></script>`.
- Inbound email webhooks can post to `POST /email/incoming` (optional header `x-webhook-secret`).
- Trigger due appointment reminders via `POST /admin/<business_id>/reminders/run` or set `PEARL_REMINDERS_ENABLED=1` for automatic background reminders.
- Health check: `GET /health`.

## Built-in guarantees (from the Pearl spec)
- Pearl never claims something is done unless the tool returns `success: true`.
- She doesn't make up business info. Missing fields are listed and she says she doesn't know.
- Every database row is scoped by `business_id`.
- She escalates and notifies staff, and live-transfers the call if `transfer_number` is set.
- Twilio request signatures are verified, and the admin endpoints are protected by a key.
