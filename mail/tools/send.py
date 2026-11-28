#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Send one draft from drafts/ over SMTP, only after the user approved it.

  uv run tools/send.py show drafts/<file>.md
      checks the draft and prints exactly what would be sent, with its
      approval code; sends nothing
  uv run tools/send.py send drafts/<file>.md --approved CODE
      sends it, but only if CODE is still the draft's approval code

The approval code is a hash of everything that goes out (account, sender,
recipients, subject, threading headers, body), so a draft changed after the
user approved it has another code and is refused: show it and ask again. A
sent draft gets a `- Sent:` line and is never sent again.

A draft is the Markdown the assistant writes in drafts/:

  # Draft: <what it is about>

  - To: Name <a@example.com>, b@example.com
  - Cc: …                      (optional; also Bcc)
  - Account: personal          (an account name in config.toml; text after it
                                in parentheses is ignored)
  - Subject: Re: …
  - In-Reply-To: <message-id>  (optional; taken from "Replies to" if missing)
  - Replies to: mail:<id>      (optional: the kept mail it answers)

  ---

  <plain-text body>

It logs in with the account's own app password (the same secret as reading:
Gmail, QQ, 163 and others accept it for SMTP too). The SMTP server is guessed
from the IMAP one, or set per account with smtp_host and smtp_port (465:
TLS, 587: STARTTLS); from_name sets the name shown to recipients. Gmail and
Outlook keep a copy in Sent; other providers may not.
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import smtplib
import ssl
import sys
from datetime import datetime
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid
from pathlib import Path

_spec = importlib.util.spec_from_file_location("fetch", Path(__file__).with_name("fetch.py"))
fetch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fetch)

HERE = fetch.HERE
DRAFTS = HERE / "drafts"
CODE_LEN = 10

SMTP_HOSTS = {
    "imap.gmail.com": ("smtp.gmail.com", 465),
    "outlook.office365.com": ("smtp.office365.com", 587),
    "imap.qq.com": ("smtp.qq.com", 465),
    "imap.163.com": ("smtp.163.com", 465),
    "imap.126.com": ("smtp.126.com", 465),
    "imap.mail.me.com": ("smtp.mail.me.com", 587),
    "imap.mail.yahoo.com": ("smtp.mail.yahoo.com", 465),
    "imap.fastmail.com": ("smtp.fastmail.com", 465),
}
FIELD = re.compile(r"^- ([A-Za-z-]+( [a-z]+)?):\s*(.*)$")
ADDRESS = re.compile(r"[^@\s<>,;\"]+@[^@\s<>,;\"]+\.[^@\s<>,;\"]+")


def smtp_server(acct: dict) -> tuple[str, int]:
    if acct.get("smtp_host"):
        return acct["smtp_host"], int(acct.get("smtp_port", 465))
    if acct["host"] in SMTP_HOSTS:
        host, port = SMTP_HOSTS[acct["host"]]
    elif acct["host"].startswith("imap."):
        host, port = "smtp." + acct["host"][5:], 465
    else:
        raise SystemExit(f"cannot tell the SMTP server for {acct['host']}: set smtp_host in config.toml")
    return host, int(acct.get("smtp_port", port))


def parse_draft(path: Path) -> tuple[dict, str]:
    """The draft's fields (lower-case keys) and its body."""
    text = path.read_text(encoding="utf-8")
    head, sep, body = text.partition("\n---\n")
    if not sep:
        raise SystemExit(f"{path}: no '---' line between the fields and the body")
    fields: dict[str, str] = {}
    for line in head.splitlines():
        m = FIELD.match(line.strip())
        if m:
            fields[m.group(1).lower()] = m.group(3).strip()
    return fields, body.strip("\n").rstrip() + "\n"


def recipients(value: str, field: str) -> list[str]:
    """Each address of a To/Cc/Bcc field, as Name <address> or address."""
    out = []
    for name, addr in getaddresses([value]):
        if not ADDRESS.fullmatch(addr):
            raise SystemExit(f"{field}: {addr or value!r} is not a mail address")
        out.append(formataddr((name, addr)) if name else addr)
    return out


def build(path: Path, cfg: dict | None = None, raw: Path | None = None) -> tuple[EmailMessage, dict, str]:
    """The message a draft would send, its account and its approval code."""
    fields, body = parse_draft(path)
    if "sent" in fields:
        raise SystemExit(f"{path.name} was already sent ({fields['sent']}); write a new draft to send again")
    cfg = cfg or fetch.load_config()
    accounts = {a["name"]: a for a in cfg["accounts"]}
    name = fields.get("account", "").split(" (")[0].strip()
    if not name and len(accounts) == 1:
        name = next(iter(accounts))
    if name not in accounts:
        raise SystemExit(f"Account: {name or '(none)'} is not in config.toml ({', '.join(accounts)})")
    acct = accounts[name]
    to = recipients(fields.get("to", ""), "To") if fields.get("to") else []
    cc = recipients(fields["cc"], "Cc") if fields.get("cc") else []
    bcc = recipients(fields["bcc"], "Bcc") if fields.get("bcc") else []
    if not to:
        raise SystemExit("To: no recipient")
    subject = fields.get("subject", "")
    if not subject:
        raise SystemExit("Subject: empty")
    if not body.strip():
        raise SystemExit("the body is empty")
    in_reply_to = fields.get("in-reply-to", "")
    replies = fields.get("replies to", "")
    if replies and not in_reply_to:
        _, kept = fetch.kept_mail(replies.split()[0], raw)
        in_reply_to = fetch.headers_of(kept).get("message-id", "")
    if in_reply_to and not re.fullmatch(r"<[^<>\s]+>", in_reply_to):
        raise SystemExit(f"In-Reply-To: {in_reply_to!r} is not a Message-ID")

    msg = EmailMessage()
    msg["From"] = formataddr((acct.get("from_name", ""), acct["user"]))
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        # smtplib sends to Bcc and drops the header from what goes out.
        msg["Bcc"] = ", ".join(bcc)
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)

    # Everything the user approves, and nothing that changes per send
    # (Date, Message-ID), so the same draft keeps the same code.
    approved = "\n".join([
        name, msg["From"], msg["To"], msg.get("Cc", ""), msg.get("Bcc", ""),
        subject, in_reply_to, body,
    ])
    code = hashlib.sha256(approved.encode("utf-8")).hexdigest()[:CODE_LEN]
    return msg, acct, code


def draft_path(arg: str) -> Path:
    path = Path(arg)
    if not path.is_absolute():
        path = (Path.cwd() / path) if (Path.cwd() / path).exists() else HERE / path
    path = path.resolve()
    if path.parent != DRAFTS.resolve() or path.suffix != ".md" or not path.is_file():
        raise SystemExit(f"{arg}: not a draft in drafts/")
    return path


def show(path: Path, **kw) -> int:
    msg, acct, code = build(path, **kw)
    host, port = smtp_server(acct)
    print(f"Account: {acct['name']} via {host}:{port}")
    for h in ("From", "To", "Cc", "Bcc", "Subject", "In-Reply-To"):
        if msg.get(h):
            print(f"{h}: {msg[h]}")
    print()
    print(msg.get_content().rstrip("\n"))
    print()
    print(f"approval code: {code}")
    return 0


def mark_sent(path: Path, message_id: str, now: datetime | None = None) -> None:
    """Add a Sent line after the draft's last field, so it is never sent twice."""
    text = path.read_text(encoding="utf-8")
    head, sep, body = text.partition("\n---\n")
    stamp = (now or datetime.now().astimezone()).strftime("%Y-%m-%d %H:%M %z")
    path.write_text(head.rstrip("\n") + f"\n- Sent: {stamp} {message_id}\n" + sep + body, encoding="utf-8")


def send(path: Path, code: str, smtp_factory=None, password: str | None = None, **kw) -> int:
    msg, acct, expected = build(path, **kw)
    if code != expected:
        raise SystemExit(
            f"{path.name}: the approval code is {expected}, not {code}: the draft changed "
            "after it was approved, or the code is wrong. Show it again and ask the user."
        )
    domain = Address(addr_spec=acct["user"]).domain
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=domain)
    host, port = smtp_server(acct)
    password = password if password is not None else fetch.read_secret(acct["secret"])
    context = ssl.create_default_context()
    if smtp_factory is None:
        smtp_factory = (
            (lambda: smtplib.SMTP_SSL(host, port, timeout=60, context=context)) if port == 465
            else (lambda: smtplib.SMTP(host, port, timeout=60))
        )
    with smtp_factory() as smtp:
        if port != 465:
            smtp.starttls(context=context)
        smtp.login(acct["user"], password)
        refused = smtp.send_message(msg)
    mark_sent(path, msg["Message-ID"])
    print(f"sent {path.name} from {acct['user']} ({acct['name']}) {msg['Message-ID']}")
    for addr, (status, reply) in (refused or {}).items():
        print(f"refused {addr}: {status} {reply.decode(errors='replace') if isinstance(reply, bytes) else reply}",
              file=sys.stderr)
    return 1 if refused else 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == "show":
        return show(draft_path(argv[1]))
    if len(argv) == 4 and argv[0] == "send" and argv[2] == "--approved":
        try:
            return send(draft_path(argv[1]), argv[3])
        except (OSError, smtplib.SMTPException) as e:
            print(f"not sent: {e}", file=sys.stderr)
            return 1
    raise SystemExit(__doc__)


if __name__ == "__main__":
    sys.exit(main())
