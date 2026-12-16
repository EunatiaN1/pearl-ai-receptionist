"""Outbound notifications. Each function returns success ONLY if the provider accepted it."""
import os
import smtplib
from email.message import EmailMessage


def _twilio():
    sid, token = os.getenv("TWILIO_ACCOUNT_SID"), os.getenv("TWILIO_AUTH_TOKEN")
    if not (sid and token):
        return None
    from twilio.rest import Client
    return Client(sid, token)


def send_sms(to: str, body: str, from_number: str | None = None) -> dict:
    client, frm = _twilio(), from_number or os.getenv("TWILIO_PHONE_NUMBER")
    if not (client and frm and to):
        return {"success": False, "error": "SMS integration not configured"}
    try:
        m = client.messages.create(to=to, from_=frm, body=body)
        return {"success": True, "provider_id": m.sid}
    except Exception as e:
        return {"success": False, "error": str(e)}


def send_whatsapp(to: str, body: str) -> dict:
    client, frm = _twilio(), os.getenv("TWILIO_WHATSAPP_NUMBER")
    if not (client and frm and to):
        return {"success": False, "error": "WhatsApp integration not configured"}
    try:
        m = client.messages.create(to=f"whatsapp:{to.replace('whatsapp:', '')}",
                                   from_=f"whatsapp:{frm.replace('whatsapp:', '')}", body=body)
        return {"success": True, "provider_id": m.sid}
    except Exception as e:
        return {"success": False, "error": str(e)}


def send_email(to: str, subject: str, body: str, reply_to: str | None = None) -> dict:
    host, user, pw = os.getenv("SMTP_HOST"), os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD")
    if not (host and user and pw and to):
        return {"success": False, "error": "Email integration not configured"}
    try:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = os.getenv("SMTP_FROM", user), to, subject
        if reply_to:
            msg["Reply-To"] = reply_to
        msg.set_content(body)
        with smtplib.SMTP(host, int(os.getenv("SMTP_PORT", "587"))) as s:
            s.starttls()
            s.login(user, pw)
            s.send_message(msg)
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


def notify_staff(business: dict, subject: str, body: str) -> dict:
    """Notify the business using its configured escalation contacts."""
    esc = business.get("escalation", {}) or {}
    from_num = (business.get("phone_numbers") or [None])[0]
    results = {}
    if esc.get("email"):
        results["email"] = send_email(esc["email"], f"[Pearl] {subject}", body)
    if esc.get("sms"):
        results["sms"] = send_sms(esc["sms"], f"[Pearl] {subject}: {body}"[:1500], from_number=from_num)
    if esc.get("whatsapp"):
        results["whatsapp"] = send_whatsapp(esc["whatsapp"], f"*[Pearl] {subject}*\n{body}")
    return {"success": any(r.get("success") for r in results.values()), "channels": results}
