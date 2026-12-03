"""Sends email through an SMTP server: Gmail, Outlook, or a sending service such as Resend or Postmark.

Set these in .env:
    SMTP_HOST=smtp.gmail.com
    SMTP_PORT=587
    SMTP_USERNAME=you@gmail.com
    SMTP_PASSWORD=...           for Gmail, an "app password", not your normal password
    MAIL_FROM=Your Name <you@gmail.com>

SMTP_HOST is required by default. For explicit local-only testing, set MAIL_MODE=console;
messages are printed and reported as printed, never sent.
"""

import logging
import os
import smtplib
import ssl
from email.message import EmailMessage

log = logging.getLogger("mailer")


class DeliveryUncertain(smtplib.SMTPException):
    """The connection failed during sending; the receiver may already have the email."""


def smtp_settings():
    """Validated SMTP settings, or None for the local print-only mode."""
    mode = os.environ.get("MAIL_MODE", "smtp")
    if mode == "console":
        return None
    if mode != "smtp":
        raise smtplib.SMTPException("MAIL_MODE must be smtp or console.")
    host = os.environ.get("SMTP_HOST")
    if not host:
        raise smtplib.SMTPException("Set SMTP_HOST to send email, or MAIL_MODE=console for local testing only.")
    sender = os.environ.get("MAIL_FROM") or os.environ.get("SMTP_USERNAME")
    if not sender or not sender.strip():
        raise smtplib.SMTPException("Set MAIL_FROM or SMTP_USERNAME before sending email.")
    if "\r" in sender or "\n" in sender:
        raise smtplib.SMTPException("MAIL_FROM/SMTP_USERNAME must be a single line.")
    try:
        port = int(os.environ.get("SMTP_PORT", "587"))
    except ValueError as e:
        raise smtplib.SMTPException("SMTP_PORT must be a number from 1 to 65535.") from e
    if not 1 <= port <= 65535:
        raise smtplib.SMTPException("SMTP_PORT must be a number from 1 to 65535.")
    return host, port, sender


def send_email(to, subject, body):
    """Return 'sent' after SMTP acceptance, or 'printed' in explicit console mode.

    Acceptance is not proof of inbox placement. DeliveryUncertain must not be blindly retried.
    Other failures raise smtplib.SMTPException or OSError.
    """
    settings = smtp_settings()
    # Names saved before normalization can still contain newlines. Subjects are display text,
    # but recipient/sender headers must be rejected rather than silently rewritten.
    subject = " ".join(subject.split())
    if settings is None:
        log.info("MAIL_MODE=console: this email was printed instead of sent:\n"
                 "To: %s\nSubject: %s\n\n%s", to, subject, body)
        return "printed"

    host, port, sender = settings
    message = EmailMessage()  # refuses line breaks in headers, so a crafted address can't add its own
    try:
        message["From"] = sender
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)
    except ValueError as e:
        raise smtplib.SMTPException(f"Invalid email headers or content: {e}") from e

    # create_default_context() checks the server's certificate, so nobody in between can read
    # your password by pretending to be the mail server. smtplib alone doesn't check it.
    context = ssl.create_default_context()
    local = host in ("localhost", "127.0.0.1")  # a test mail server on your own machine
    if port == 465:
        # Port 465 is encrypted from the first byte.
        server = smtplib.SMTP_SSL(host, port, timeout=30, context=context)
    else:
        server = smtplib.SMTP(host, port, timeout=30)
    try:
        if port != 465 and not local:
            # Port 587 starts unencrypted and switches to encryption with STARTTLS.
            server.starttls(context=context)
        if os.environ.get("SMTP_USERNAME"):
            server.login(os.environ["SMTP_USERNAME"], os.environ.get("SMTP_PASSWORD", ""))
        try:
            server.send_message(message)
        except smtplib.SMTPServerDisconnected as e:
            raise DeliveryUncertain("SMTP connection lost while sending; check the provider before resending.") from e
        except smtplib.SMTPException:
            # SMTPException inherits OSError, but an explicit 4xx/5xx reply is a
            # definite rejection, not a lost acceptance response.
            raise
        except OSError as e:
            raise DeliveryUncertain("SMTP connection lost while sending; check the provider before resending.") from e
        # A successful DATA response is acceptance. QUIT cannot undo it, and must not
        # turn an accepted message into a retry (and a possible duplicate).
        try:
            server.quit()
        except (smtplib.SMTPException, OSError):
            log.warning("SMTP accepted the message, but closing the session failed")
    finally:
        server.close()
    log.info("Emailed %s: %s", to, subject)
    return "sent"
