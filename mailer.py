"""SMTP email sending for backup alerts."""
import smtplib
import ssl
from email.message import EmailMessage

DEFAULTS = {
    "enabled": False,
    "smtp_host": "",
    "smtp_port": 587,
    "security": "starttls",  # none | starttls | ssl
    "username": "",
    "password": "",
    "from_addr": "",
    "to_addrs": "",
    "notify_failed": True,
    "notify_warning": True,
    "notify_success": False,
    "notify_cert": True,
}
SECURITY_MODES = ("none", "starttls", "ssl")


def parse_recipients(text):
    parts = [p.strip() for p in str(text or "").replace(";", ",").replace("\n", ",").split(",")]
    return [p for p in parts if p]


def valid_address(a):
    return (
        "@" in a and " " not in a and "\r" not in a and "\n" not in a
        and a.count("@") == 1 and not a.startswith("@") and not a.endswith("@") and len(a) <= 254
    )


def send_email(cfg, subject, body, recipients=None):
    """Send a plain-text email. Raises an exception with a readable message on failure."""
    to = recipients if recipients is not None else parse_recipients(cfg.get("to_addrs"))
    if not cfg.get("smtp_host"):
        raise ValueError("SMTP server is not configured")
    if not to:
        raise ValueError("No recipients configured")
    msg = EmailMessage()
    msg["Subject"] = " ".join(str(subject).split())[:200]  # collapse any newlines
    msg["From"] = cfg["from_addr"]
    msg["To"] = ", ".join(to)
    msg.set_content(body)

    host, port = cfg["smtp_host"], int(cfg["smtp_port"])
    ctx = ssl.create_default_context()
    if cfg["security"] == "ssl":
        server = smtplib.SMTP_SSL(host, port, timeout=20, context=ctx)
    else:
        server = smtplib.SMTP(host, port, timeout=20)
    try:
        server.ehlo()
        if cfg["security"] == "starttls":
            server.starttls(context=ctx)
            server.ehlo()
        if cfg.get("username"):
            server.login(cfg["username"], cfg.get("password", ""))
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:
            pass
