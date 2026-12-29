#!/usr/bin/env python3
"""
Simple SMTP connectivity + send test for daxsnack.

Reads defaults from environment / .env via python-decouple if available.
Prints clear diagnostics for DNS, connect, STARTTLS, AUTH and SEND.

Usage examples:
  python tools/smtp_test.py --tls
  python tools/smtp_test.py --tls
  python tools/smtp_test.py --tls
"""

import os
import ssl
import sys
import argparse
import socket
import traceback
from datetime import datetime
from email.message import EmailMessage

try:
    from decouple import config as _env
except Exception:  # pragma: no cover
    _env = None


def env(name, default=None, cast=None):
    val = None
    if _env:
        try:
            val = _env(name, default=default, cast=cast)
        except Exception:
            val = os.getenv(name, default)
    else:
        val = os.getenv(name, default)
    if cast and val is not None:
        try:
            val = cast(val)
        except Exception:
            pass
    return val


def mask(s, show=3):
    if not s:
        return ""
    s = str(s)
    if len(s) <= show + 2:
        return "*" * len(s)
    return s[:show] + "*" * (len(s) - show - 1) + s[-1]


def main():
    ap = argparse.ArgumentParser(description="Simple SMTP connectivity + send test")
    ap.add_argument("--host", default=env("EMAIL_HOST", ""))
    ap.add_argument("--port", default=env("EMAIL_PORT", 587, cast=int), type=int)
    ap.add_argument("--user", default=env("EMAIL_HOST_USER", None))
    ap.add_argument("--password", default=env("EMAIL_HOST_PASSWORD", None))
    ap.add_argument("--from", dest="mail_from", default=env("DEFAULT_FROM_EMAIL", None))
    ap.add_argument("--to", dest="rcpt_to", default=env("NOTIFY_EMAIL", None))
    ap.add_argument(
        "--tls",
        dest="use_tls",
        action="store_true",
        default=env("EMAIL_USE_TLS", True, cast=bool),
    )
    ap.add_argument(
        "--ssl",
        dest="use_ssl",
        action="store_true",
        default=False,
        help="Use SMTPS (port 465).",
    )
    ap.add_argument(
        "--no-auth", dest="no_auth", action="store_true", help="Skip AUTH step."
    )
    ap.add_argument("--debug", action="store_true", help="Enable SMTP debug output.")
    ap.add_argument("--timeout", type=int, default=20)
    args = ap.parse_args()

    host = args.host
    port = args.port
    user = args.user
    password = args.password
    mail_from = args.mail_from or user
    rcpt_to = args.rcpt_to or user
    use_tls = args.use_tls
    use_ssl = args.use_ssl
    no_auth = args.no_auth

    print("SMTP test config")
    print(f"  Host:     {host}")
    print(f"  Port:     {port}")
    print(f"  TLS:      {use_tls}")
    print(f"  SSL:      {use_ssl}")
    print("")

    if not host or not port:
        print("ERROR: host/port missing")
        return 2
    if not rcpt_to:
        print("ERROR: recipient (--to or NOTIFY_EMAIL) missing")
        return 2

    # DNS + reachability
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        addrs = [f"{ai[4][0]}:{ai[4][1]}" for ai in infos]
        uniq = []
        [uniq.append(x) for x in addrs if x not in uniq]
        print("DNS resolved:", ", ".join(uniq) or "(none)")
    except Exception as e:
        print("ERROR: DNS resolution failed:", e)
        return 3

    try:
        import smtplib

        if use_ssl:
            ctx = ssl.create_default_context()
            server = smtplib.SMTP_SSL(
                host=host, port=port, context=ctx, timeout=args.timeout
            )
        else:
            server = smtplib.SMTP(host=host, port=port, timeout=args.timeout)
        if args.debug:
            print("SMTP transcript suppressed")

        code, msg = server.noop()
        msg_s = (
            msg.decode(errors="ignore")
            if isinstance(msg, (bytes, bytearray))
            else str(msg)
        )
        print(f"Connected: {code} {msg_s}")

        # STARTTLS if requested
        if (not use_ssl) and use_tls:
            code, _ = server.ehlo()
            ctx = ssl.create_default_context()
            code, msg = server.starttls(context=ctx)
            msg_s = (
                msg.decode(errors="ignore")
                if isinstance(msg, (bytes, bytearray))
                else str(msg)
            )
            print(f"STARTTLS: {code} {msg_s}")
            code, _ = server.ehlo()

        # AUTH if requested
        if not no_auth and user and bool(password):
            try:
                server.login(user, password)
                print("AUTH: OK")
            except Exception:
                print("ERROR: AUTH failed:")
                print("SMTP operation failed")
                server.quit()
                return 4
        else:
            print("AUTH: skipped")

        # Compose message
        msg = EmailMessage()
        msg["From"] = mail_from
        msg["To"] = rcpt_to
        msg["Subject"] = f"SMTP test from daxsnack ({datetime.utcnow().isoformat()}Z)"
        msg.set_content(
            "This is a test email from the SMTP connectivity script.\n\nIf you see this, outbound mail works."
        )

        try:
            server.send_message(msg)
            print("SEND: OK")
        except Exception:
            print("ERROR: SEND failed:")
            print("SMTP operation failed")
            server.quit()
            return 5

        try:
            server.quit()
        except Exception:
            pass

        print("\nSUCCESS: SMTP path looks good. Check the recipient inbox/spam.")
        return 0
    except Exception:
        print("ERROR: Connection/session failed:")
        print("SMTP operation failed")
        return 6


if __name__ == "__main__":
    sys.exit(main())
