"""Pearl web server: phone calls, SMS, WhatsApp, email, website chat, widget, and owner admin.

Run:  uvicorn pearl.app:app --port 8000
"""
import asyncio
import contextlib
import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from dotenv import load_dotenv

load_dotenv()

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Request  # noqa: E402
from fastapi.responses import HTMLResponse, Response  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from . import agent, notify, reminders, store, tenants  # noqa: E402

log = logging.getLogger("pearl.app")
BASE_DIR = Path(__file__).resolve().parent
VOICE = os.getenv("PEARL_TTS_VOICE", "Google.en-GB-Neural2-C")  # Twilio-provided neural voice
LANG = os.getenv("PEARL_SPEECH_LANG", "en-GB")


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    task = None
    if os.getenv("PEARL_REMINDERS_ENABLED") == "1":
        interval_min = max(1, int(os.getenv("PEARL_REMINDERS_INTERVAL_MIN", "30")))

        async def _reminder_loop():
            while True:
                try:
                    await asyncio.to_thread(reminders.run_all)
                except Exception:
                    log.exception("Background reminder run failed")
                await asyncio.sleep(interval_min * 60)

        task = asyncio.create_task(_reminder_loop())
    try:
        yield
    finally:
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


app = FastAPI(title="Pearl - Universal AI Receptionist", lifespan=lifespan)


# ---------- security: verify requests really come from Twilio ----------
async def verify_twilio(request: Request):
    token = os.getenv("TWILIO_AUTH_TOKEN")
    if not token or os.getenv("PEARL_SKIP_TWILIO_VALIDATION") == "1":
        return
    from twilio.request_validator import RequestValidator
    form = dict(await request.form())
    url = os.getenv("PUBLIC_BASE_URL", "").rstrip("/") + request.url.path if os.getenv("PUBLIC_BASE_URL") else str(request.url)
    if not RequestValidator(token).validate(url, form, request.headers.get("X-Twilio-Signature", "")):
        raise HTTPException(403, "Invalid Twilio signature")


def _twiml(body: str) -> Response:
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><Response>{body}</Response>', media_type="application/xml")


def _say(text: str) -> str:
    return f'<Say voice="{VOICE}" language="{LANG}">{escape(text)}</Say>'


def _gather(text: str, business_id: str, silent_count: int = 0) -> str:
    next_silent = silent_count + 1
    return (f'<Gather input="speech" action="/voice/respond?b={business_id}" method="POST" '
            f'speechTimeout="auto" language="{LANG}">{_say(text)}</Gather>'
            f'<Redirect method="POST">/voice/respond?b={business_id}&amp;silent={next_silent}</Redirect>')


def _resolve(to_number: str, b: str | None = None):
    biz = tenants.get(b) if b else tenants.by_phone_number(to_number)
    if not biz:
        raise HTTPException(404, "No business is configured for this number")
    return biz


# ---------------- HEALTH ----------------
@app.get("/health")
def health():
    db_ok = store.health_check()
    return {
        "status": "ok" if db_ok else "degraded",
        "database": db_ok,
        "businesses_loaded": len(tenants.TENANTS),
    }


# ---------------- TELEPHONE ----------------
@app.post("/voice/incoming", dependencies=[Depends(verify_twilio)])
async def voice_incoming(To: str = Form(""), From: str = Form(""), CallSid: str = Form(...)):
    biz = _resolve(To)
    store.record_call_start(biz["id"], CallSid, caller=From)
    greeting = biz.get("greeting") or (
        f"Hello, thank you for calling {biz['name']}. This is Pearl, the AI receptionist. How can I help you today?")
    return _twiml(_gather(greeting, biz["id"], silent_count=0))


@app.post("/voice/respond", dependencies=[Depends(verify_twilio)])
async def voice_respond(b: str, silent: int = 0, SpeechResult: str = Form(""),
                        From: str = Form(""), CallSid: str = Form(...)):
    biz = _resolve("", b)
    if silent and not SpeechResult:
        if silent >= 2:
            store.clear_session(biz["id"], f"call:{CallSid}")
            store.update_call(CallSid, status="completed", ended=True)
            return _twiml(_say("I didn't hear a response, so I'll let you go for now. Please call back anytime. Goodbye.") + "<Hangup/>")
        return _twiml(_gather("Are you still there? How can I help?", biz["id"], silent_count=silent))

    out = agent.reply(biz, f"call:{CallSid}", SpeechResult, channel="voice", caller=From)
    if out["transfer_to"]:
        store.update_call(CallSid, status="transferred", transferred_to=out["transfer_to"])
        return _twiml(
            _say(out["text"])
            + f'<Dial action="/voice/transfer-status?b={biz["id"]}" method="POST" timeout="25">'
            + escape(out["transfer_to"])
            + "</Dial>"
        )
    if any(w in SpeechResult.lower() for w in ("goodbye", "bye bye", "that's all")):
        store.clear_session(biz["id"], f"call:{CallSid}")
        store.update_call(CallSid, status="completed", ended=True)
        return _twiml(_say(out["text"]) + "<Hangup/>")
    return _twiml(_gather(out["text"], biz["id"], silent_count=0))


@app.post("/voice/transfer-status", dependencies=[Depends(verify_twilio)])
async def voice_transfer_status(b: str, DialCallStatus: str = Form(""), CallSid: str = Form("")):
    biz = _resolve("", b)
    status = DialCallStatus.lower()
    if status in ("completed", "answered"):
        store.clear_session(biz["id"], f"call:{CallSid}")
        store.update_call(CallSid, status="transferred-completed", ended=True)
        return _twiml("<Hangup/>")
    store.update_call(CallSid, status=f"transfer-{status or 'unanswered'}")
    return _twiml(_gather(
        "I'm sorry, no one was able to pick up right now. Would you like me to take a message so the team can call you back?",
        biz["id"], silent_count=0,
    ))


@app.post("/voice/status", dependencies=[Depends(verify_twilio)])
async def voice_status(CallSid: str = Form(...), CallStatus: str = Form(""), CallDuration: str = Form("0"),
                       To: str = Form(""), b: str | None = None):
    biz = tenants.get(b) if b else tenants.by_phone_number(To)
    dur = int(CallDuration) if CallDuration.isdigit() else 0
    ended = CallStatus.lower() in ("completed", "busy", "no-answer", "failed", "canceled")
    store.update_call(CallSid, status=CallStatus.lower() or "completed", duration_sec=dur, ended=ended)
    if biz and ended:
        store.clear_session(biz["id"], f"call:{CallSid}")
    return {"ok": True}


# ---------------- SMS & WHATSAPP ----------------
@app.post("/messaging/incoming", dependencies=[Depends(verify_twilio)])
async def messaging_incoming(To: str = Form(""), From: str = Form(""), Body: str = Form("")):
    channel = "whatsapp" if From.startswith("whatsapp:") else "sms"
    biz = _resolve(To)
    caller = From.replace("whatsapp:", "")
    if Body.strip().lower() in ("reset", "restart"):
        store.clear_session(biz["id"], f"{channel}:{caller}")
        return _twiml("<Message>Conversation reset. How can I help?</Message>")
    out = agent.reply(biz, f"{channel}:{caller}", Body, channel=channel, caller=caller)
    return _twiml(f"<Message>{escape(out['text'])}</Message>")


# ---------------- INBOUND EMAIL ----------------
@app.post("/email/incoming")
async def email_incoming(request: Request, x_webhook_secret: str = Header("")):
    secret = os.getenv("PEARL_EMAIL_WEBHOOK_SECRET")
    if secret and x_webhook_secret != secret:
        raise HTTPException(403, "Invalid email webhook secret")

    ctype = request.headers.get("content-type", "")
    if "application/json" in ctype:
        payload = await request.json()
    else:
        payload = dict(await request.form())

    to_addr = str(payload.get("to") or payload.get("recipient") or "")
    from_addr = str(payload.get("from") or payload.get("sender") or "")
    subject = str(payload.get("subject") or "").strip()
    body = str(payload.get("text") or payload.get("body") or payload.get("plain") or "").strip()
    bid = payload.get("business_id")

    biz = tenants.get(bid) if bid else tenants.by_email(to_addr)
    if not biz:
        raise HTTPException(404, "No business is configured for this email address")
    if not from_addr or not body:
        raise HTTPException(400, "Both 'from' and 'text'/'body' are required")

    prompt_text = f"Subject: {subject}\n\n{body}" if subject else body
    session_key = f"email:{tenants._normalise_email(from_addr)}"
    out = agent.reply(biz, session_key, prompt_text, channel="email", caller=from_addr)

    reply_subject = subject if subject.lower().startswith("re:") else f"Re: {subject or biz['name']}"
    reply_to = (biz.get("contact") or {}).get("email")
    delivery = notify.send_email(tenants._normalise_email(from_addr), reply_subject, out["text"], reply_to=reply_to)
    return {"business_id": biz["id"], "reply": out["text"], "email_sent": delivery["success"], "delivery": delivery}


# ---------------- WEBSITE CHAT & EMBEDDABLE WIDGET ----------------
class ChatIn(BaseModel):
    business_id: str
    message: str
    session_id: str | None = None


class ChatResetIn(BaseModel):
    business_id: str
    session_id: str


@app.post("/chat")
def chat(body: ChatIn):
    biz = _resolve("", body.business_id)
    sid = body.session_id or uuid.uuid4().hex
    out = agent.reply(biz, f"chat:{sid}", body.message, channel="chat")
    return {"session_id": sid, "reply": out["text"]}


@app.post("/chat/reset")
def chat_reset(body: ChatResetIn):
    biz = _resolve("", body.business_id)
    store.clear_session(biz["id"], f"chat:{body.session_id}")
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def chat_page(b: str | None = None):
    biz_id = b or next(iter(tenants.TENANTS), "")
    biz = tenants.get(biz_id) or {}
    biz_name = biz.get("name") or "Pearl · AI Receptionist"
    biz_industry = biz.get("industry") or "AI Receptionist"
    greeting = (biz.get("greeting")
                or f"Hello! I'm Pearl, the AI receptionist for {biz_name}. How can I help you today?")
    html = (BASE_DIR / "chat.html").read_text()
    return (html
            .replace("{{BUSINESS_ID}}", escape(biz_id))
            .replace("{{BUSINESS_NAME}}", escape(biz_name))
            .replace("{{BUSINESS_INDUSTRY}}", escape(biz_industry))
            .replace("{{GREETING_JSON}}", json.dumps(greeting)))


@app.get("/widget.js")
def widget_script(request: Request, b: str | None = None):
    biz_id = b or next(iter(tenants.TENANTS), "")
    biz = tenants.get(biz_id)
    if not biz:
        raise HTTPException(404, "Business not found")
    base = (os.getenv("PUBLIC_BASE_URL") or str(request.base_url)).rstrip("/")
    js = f"""(function(){{
  if(window.__pearlWidgetLoaded) return; window.__pearlWidgetLoaded=true;
  var base={json.dumps(base)}, bid={json.dumps(biz_id)}, open=false;
  var btn=document.createElement('button');
  btn.textContent='Chat with Pearl';
  btn.setAttribute('aria-label','Open chat with Pearl');
  btn.style.cssText='position:fixed;bottom:20px;right:20px;z-index:999999;background:#1f3a5f;color:#fff;border:none;border-radius:999px;padding:12px 20px;font:600 14px system-ui,sans-serif;box-shadow:0 6px 20px rgba(0,0,0,.22);cursor:pointer';
  var box=document.createElement('div');
  box.style.cssText='position:fixed;bottom:76px;right:20px;z-index:999999;width:380px;max-width:calc(100vw - 32px);height:560px;max-height:calc(100vh - 100px);border-radius:16px;overflow:hidden;box-shadow:0 12px 36px rgba(0,0,0,.25);display:none;background:#fff';
  var iframe=document.createElement('iframe');
  iframe.src=base+'/?b='+encodeURIComponent(bid);
  iframe.style.cssText='width:100%;height:100%;border:0';
  box.appendChild(iframe);
  btn.onclick=function(){{ open=!open; box.style.display=open?'block':'none'; btn.textContent=open?'Close chat':'Chat with Pearl'; }};
  document.body.appendChild(box); document.body.appendChild(btn);
}})();"""
    return Response(js, media_type="application/javascript")


# ---------------- OWNER ADMIN (protected by PEARL_ADMIN_KEY) ----------------
def admin(x_admin_key: str = Header("")):
    if not os.getenv("PEARL_ADMIN_KEY") or x_admin_key != os.getenv("PEARL_ADMIN_KEY"):
        raise HTTPException(401, "Admin key required")


class StatusUpdate(BaseModel):
    status: str


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return (BASE_DIR / "admin.html").read_text()


@app.get("/admin/businesses", dependencies=[Depends(admin)])
def list_businesses():
    return {
        "businesses": [
            {
                "id": bid,
                "name": biz.get("name"),
                "industry": biz.get("industry"),
                "phone_numbers": biz.get("phone_numbers", []),
                "onboarding": tenants.onboarding_report(biz),
                "analytics": store.analytics(bid),
            }
            for bid, biz in tenants.TENANTS.items()
        ]
    }


@app.post("/admin/businesses", dependencies=[Depends(admin)])
def upsert_business(payload: dict[str, Any]):
    try:
        saved = tenants.save_business(payload)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"business_id": saved["id"], "onboarding": tenants.onboarding_report(saved)}


@app.get("/admin/{business_id}/overview", dependencies=[Depends(admin)])
def overview(business_id: str, include_all_appointments: bool = False):
    biz = _resolve("", business_id)
    q = lambda t, extra="": store.query(
        f"SELECT * FROM {t} WHERE business_id=? {extra} ORDER BY created_at DESC LIMIT 100", (business_id,)
    )
    appt_filter = "" if include_all_appointments else "AND status='booked'"
    return {
        "onboarding": tenants.onboarding_report(biz),
        "analytics": store.analytics(business_id),
        "appointments": q("appointments", appt_filter),
        "messages": q("messages"),
        "escalations": q("escalations"),
        "calls": q("calls"),
        "conversations": store.list_conversations(business_id, limit=25),
        "config": {k: v for k, v in biz.items() if not k.startswith("_")},
    }


@app.get("/admin/{business_id}/conversations", dependencies=[Depends(admin)])
def get_conversations(business_id: str, limit: int = 30):
    _resolve("", business_id)
    return {"conversations": store.list_conversations(business_id, limit=limit)}


@app.patch("/admin/{business_id}/appointments/{appointment_id}", dependencies=[Depends(admin)])
def update_appointment_status(business_id: str, appointment_id: str, body: StatusUpdate):
    _resolve("", business_id)
    try:
        ok = store.update_record_status("appointments", business_id, appointment_id, body.status)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not ok:
        raise HTTPException(404, "Appointment not found")
    return {"ok": True, "id": appointment_id.upper(), "status": body.status}


@app.patch("/admin/{business_id}/messages/{message_id}", dependencies=[Depends(admin)])
def update_message_status(business_id: str, message_id: str, body: StatusUpdate):
    _resolve("", business_id)
    try:
        ok = store.update_record_status("messages", business_id, message_id, body.status)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not ok:
        raise HTTPException(404, "Message not found")
    return {"ok": True, "id": message_id.upper(), "status": body.status}


@app.patch("/admin/{business_id}/escalations/{escalation_id}", dependencies=[Depends(admin)])
def update_escalation_status(business_id: str, escalation_id: str, body: StatusUpdate):
    _resolve("", business_id)
    try:
        ok = store.update_record_status("escalations", business_id, escalation_id, body.status)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not ok:
        raise HTTPException(404, "Escalation not found")
    return {"ok": True, "id": escalation_id.upper(), "status": body.status}


@app.post("/admin/{business_id}/reminders/run", dependencies=[Depends(admin)])
def run_reminders(business_id: str, window_hours: float | None = None):
    biz = _resolve("", business_id)
    return reminders.send_due_reminders(biz, window_hours=window_hours)


@app.post("/admin/reload", dependencies=[Depends(admin)])
def reload_config():
    tenants.reload()
    return {"businesses": list(tenants.TENANTS)}
