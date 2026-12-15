"""Email, two options (settings come from environment secrets):
1. Resend (RESEND_API_KEY): no Google settings needed. Without a verified domain, Resend's test sender
   onboarding@resend.dev can only send to the email address the Resend account was created with.
2. SMTP (e.g. Google Workspace with an app password).
If neither is configured, the email is written to data/outbox/ instead, so nothing is lost."""
import html
import os
import smtplib
import ssl
from datetime import date
from email.message import EmailMessage

import requests

from .store import read_json, write_json, write_text


def _send_resend(key, sender, to, subject, page, text):
    r = requests.post("https://api.resend.com/emails", timeout=60,
                      headers={"Authorization": f"Bearer {key}"},
                      json={"from": sender, "to": to, "subject": subject, "html": page, "text": text})
    if r.status_code >= 300:
        raise RuntimeError(f"Resend error {r.status_code}: {r.text[:200]}")
    return f"Sent with Resend to {len(to)} recipient(s)"


TELEGRAM_LIMIT = 4000  # Telegram allows 4096 characters per message


def send_chat(text, tag):
    """Short plain-text message to the team's Telegram chat (TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID secrets).
    Plain text only (no parse mode), so nothing in the message can be read as markup.
    If Telegram is not set up, the message is saved to data/outbox/ and the email still carries the same facts."""
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if len(text) > TELEGRAM_LIMIT:
        text = text[:TELEGRAM_LIMIT - 40].rsplit("\n", 1)[0] + "\n\n(cut short, full details in the email)"
    if not (token and chat):
        p = write_text(f"outbox/{tag}.txt", text)
        return f"Telegram not configured, saved to {p.relative_to(p.parents[2])}"
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=30,
                          json={"chat_id": chat, "text": text, "disable_web_page_preview": True})
    except requests.RequestException as e:
        return f"Telegram failed: {type(e).__name__}"  # never echo the URL: it contains the bot token
    if r.status_code >= 300:
        return f"Telegram error {r.status_code}"
    return "Sent to Telegram"


def chat_ready():
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))


def send_reminder(subject, text, day, every_days=3):
    """A reminder someone will see: Telegram every day when it is set up, otherwise email every few days.
    Until 15 Dec 2026 reminders only went to Telegram, which was never connected, so nobody received them."""
    if chat_ready():
        return send_chat(text, f"nag-{day}")
    last = read_json("nag.json", {}).get("emailed")
    if last and (date.fromisoformat(day) - date.fromisoformat(last)).days < every_days:
        return f"Reminder not repeated today (last emailed {last})"
    res = send_email(subject, f"<pre style=\"white-space:pre-wrap;font-family:Arial,sans-serif\">{html.escape(text)}</pre>",
                     text, f"nag-{day}")
    if res.startswith("Sent"):
        write_json("nag.json", {"emailed": day})
    return res


def send_email(subject, page, text, tag):
    host, user, pwd = os.environ.get("SMTP_HOST"), os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    to = [a.strip() for a in os.environ.get("REPORT_TO", "").split(",") if a.strip()]
    resend_key = os.environ.get("RESEND_API_KEY")
    if resend_key and to:
        sender = os.environ.get("REPORT_FROM") or "Shambhave SEO Bot <onboarding@resend.dev>"
        return _send_resend(resend_key, sender, to, subject, page, text)
    sender = os.environ.get("REPORT_FROM") or user
    if not (host and user and pwd and to):
        p = write_text(f"outbox/{tag}.html", page)
        return f"SMTP not configured, saved to {p.relative_to(p.parents[2])}"
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, sender, ", ".join(to)
    msg.set_content(text)
    msg.add_alternative(page, subtype="html")
    port = int(os.environ.get("SMTP_PORT", "587"))
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=60) as s:
            s.login(user, pwd)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=60) as s:
            s.starttls(context=ctx)
            s.login(user, pwd)
            s.send_message(msg)
    return f"Sent to {len(to)} recipient(s)"
