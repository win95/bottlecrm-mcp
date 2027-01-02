"""The agent team's mailbox (Gmail, or any IMAP/SMTP host), used by event_bridge.py only.

No bot can read the password or send a mail: this fixed code does, and only
 - an email a person approved in the CRM, word for word;
 - the result of an order, to the person on the allow list who gave it;
 - a fixed "we received your mail" to a customer who wrote.

Incoming mail is an order only when its sender is on the allow list AND the
mail server verified that sender. Anything else is a customer's words: kept as data in the
CRM, never put in a prompt.

Settings are read again on every use, so MAIL_MODE=off stops it at once.
    off    nothing is read or sent
    test   as live, but nothing goes to an address outside MAIL_ALLOWED, and mail
           from others stays untouched in the mailbox
    live   customers too
"""

from __future__ import annotations

import html
import imaplib
import logging
import os
import re
import smtplib
import ssl
import unicodedata
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import format_datetime, getaddresses, make_msgid
from zoneinfo import ZoneInfo

log = logging.getLogger("mail")
SETTINGS = os.environ.get("MAIL_SETTINGS", "/run/secrets/agent-mail/gmail.env")
# Without MAIL_HOST: Gmail, and what it calls itself in the verdict that it puts on
# top of each incoming mail. For another host MAIL_VERIFIER names that; without it
# no sender counts as verified. `mail-check` shows the name.
GMAIL = ("imap.gmail.com", "smtp.gmail.com", "mx.google.com")
FETCH_BYTES = 2_000_000  # enough for any text; attachments stay in the mailbox
TIMEOUT = 30


class Refused(Exception):
    """This mail must not go out. Trying again would not change that."""


class Unsure(Exception):
    """The connection broke while handing the mail over: it may have gone out."""


class Later(Exception):
    """Not now, but the same mail may go out later: at `at`, else in an hour."""

    def __init__(self, why: str, at: float | None = None) -> None:
        super().__init__(why)
        self.at = at


@dataclass(frozen=True)
class Config:
    mode: str
    address: str
    password: str
    name: str
    company: str
    allowed: frozenset[str]
    per_day: int
    postal: str = ""  # the sender's postal address, which US law wants in every mail
    imap: str = GMAIL[0]
    smtp: str = GMAIL[1]
    verifier: str = GMAIL[2]
    missing: tuple[str, ...] = ()  # what is not filled in yet, which keeps the mailbox off
    notify: tuple[str, ...] = ()  # told when a customer writes and when something waits for approval

    @property
    def gmail(self) -> bool:
        return self.imap == GMAIL[0]

    @property
    def on(self) -> bool:
        return self.mode in ("test", "live")


NEEDED = ("MAIL_ADDRESS", "MAIL_APP_PASSWORD")
# A customer sees the names and the address, and somebody has to be told of what comes in.
NEEDED_LIVE = (*NEEDED, "MAIL_FROM_NAME", "MAIL_COMPANY", "MAIL_POSTAL_ADDRESS", "MAIL_ALLOWED")
OFF = Config("off", "", "", "", "", frozenset(), 0)


def config(path: str | None = None) -> Config:
    try:
        with open(path or SETTINGS, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return OFF
    values = {}
    for line in lines:
        name, found, value = line.partition("=")
        if found and not name.strip().startswith("#"):
            values[name.strip()] = value.strip().strip("\"'")
    mode = values.get("MAIL_MODE", "off").lower()
    address = values.get("MAIL_ADDRESS", "").lower()
    host = values.get("MAIL_HOST", "").lower()
    imap, smtp, verifier = (host, host, values.get("MAIL_VERIFIER", "").lower()) if host else GMAIL
    password = values.get("MAIL_APP_PASSWORD", "")
    if not host:
        password = password.replace(" ", "")  # Google shows an app password in groups of four
    if mode not in ("test", "live"):
        return OFF
    if missing := tuple(n for n in (NEEDED_LIVE if mode == "live" else NEEDED) if not values.get(n)):
        return replace(OFF, missing=missing)
    allowed = {a.strip().lower() for a in values.get("MAIL_ALLOWED", "").split(",")}
    allowed = frozenset(a for a in allowed if is_address(a) and a != address)
    per_day = values.get("MAIL_MAX_PER_DAY", "")
    told = values.get("MAIL_NOTIFY", "").lower()  # empty: everyone on the allow list; "none": nobody
    notify = {a.strip() for a in told.split(",")} if told else allowed
    return Config(
        mode, address, password, values.get("MAIL_FROM_NAME", ""), values.get("MAIL_COMPANY", ""),
        allowed,
        int(per_day) if per_day.isdigit() else 20, values.get("MAIL_POSTAL_ADDRESS", ""),
        imap, smtp, verifier, notify=tuple(sorted(a for a in notify if is_address(a))),
    )


def is_address(text: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", text or ""))


# --- Reading --------------------------------------------------------------------


@dataclass
class Mail:
    message_id: str
    sender: str
    name: str
    subject: str
    text: str
    references: list[str]
    verified: bool
    automatic: bool
    attachments: list[str]
    bounced: tuple[str, str] | None = None  # who a mail of ours did not reach, and the status code


def parse(raw: bytes, verifier: str = GMAIL[2]) -> Mail:
    msg = message_from_bytes(raw, policy=policy.default)
    senders = getaddresses([str(h) for h in msg.get_all("From", [])])
    name, sender = senders[0] if len(senders) == 1 else ("", "")
    sender = sender.lower() if is_address(sender) else ""
    refs = " ".join(str(msg.get(h, "")) for h in ("In-Reply-To", "References"))
    return Mail(
        message_id=str(msg.get("Message-ID", "")).strip(),
        sender=sender,
        name=" ".join(name.split())[:80],
        subject=" ".join(str(msg.get("Subject", "")).split())[:200],
        text=_text(msg),
        references=re.findall(r"<[^<>\s]+>", refs),
        verified=bool(sender) and _verified(msg, sender, verifier),
        automatic=_automatic(msg, sender),
        attachments=[str(p.get_filename())[:80] for p in msg.iter_attachments() if p.get_filename()][:10]
        if msg.is_multipart() else [],
        bounced=_bounced(msg, verifier),
    )


def _bounced(msg: EmailMessage, verifier: str) -> tuple[str, str] | None:
    """(recipient, status) of a final delivery failure that our own mail server reports.

    Some hosts do not say which mail it was, only to whom. Anybody can write such a
    report, so it counts only when it never came from outside: "none" was checked."""
    verdicts = msg.get_all("Authentication-Results", [])
    if not verdicts or not verifier or "".join(str(verdicts[0]).split()).lower() != f"{verifier};none":
        return None
    for part in msg.walk():
        if part.get_content_type() != "message/delivery-status":
            continue
        for block in part.get_payload():
            to = str(block.get("Final-Recipient", "")).rpartition(";")[2].strip().lower()
            if str(block.get("Action", "")).strip().lower() == "failed" and is_address(to):
                status = re.match(r"\s*(\d\.\d{1,3}\.\d{1,3})", str(block.get("Status", "")))
                return to, status[1] if status else ""
    return None


def _verified(msg: EmailMessage, sender: str, verifier: str) -> bool:
    """Whether our mail server found that the From domain itself vouches for this mail.

    Only the topmost verdict counts: the server adds its own above whatever the mail
    already carried, and a sender can write any header below it.
    """
    verdicts = msg.get_all("Authentication-Results", [])
    if not verdicts:
        return False
    who, _, results = " ".join(str(verdicts[0]).split()).partition(";")
    if not verifier or who.strip().lower() != verifier:
        return False
    domain = sender.rpartition("@")[2]
    # Comments and quoted strings can hold text the sender chose.
    parts = re.sub(r'"[^"]*"|\([^()]*\)', " ", results).lower().split(";")
    if any(re.match(r"\s*dmarc=(?!pass\b)", part) for part in parts):
        return False
    for part in parts:
        # dmarc=pass already means that DKIM or SPF passed for the From domain. Many
        # small domains have no DMARC record, so those two count by themselves too.
        if re.match(r"\s*dmarc=pass\b", part) and re.search(rf"\bheader\.from={re.escape(domain)}(\s|$)", part):
            return True
        if re.match(r"\s*spf=pass\b", part) and re.search(rf"\bsmtp\.mailfrom={re.escape(sender)}(\s|$)", part):
            return True
        if re.match(r"\s*dkim=pass\b", part) and re.search(
            rf"\bheader\.(i=\S*@|d=){re.escape(domain)}(\s|$)", part
        ):
            return True
    return False


def _automatic(msg: EmailMessage, sender: str) -> bool:
    """Newsletters, out-of-office answers, bounces: nobody waits for an answer."""
    return (
        str(msg.get("Auto-Submitted", "no")).split(";")[0].strip().lower() != "no"
        or str(msg.get("Precedence", "")).strip().lower() in ("bulk", "junk", "list", "auto_reply")
        or any(msg.get(h) for h in ("List-Id", "List-Unsubscribe", "X-Autoreply", "X-Failed-Recipients"))
        or str(msg.get("Return-Path", "x")).strip() == "<>"
        or bool(re.match(r"(mailer-daemon|postmaster|notifications?|(no-?reply|do-?not-?reply)([-+._][^@]*)?)@", sender))
        # The subject that RFC 7489 gives to DMARC reports, which carry no other mark.
        or bool(re.search(r"(?i)\breport domain:.*\bsubmitter:", str(msg.get("Subject", ""))))
    )


def _text(msg: EmailMessage) -> str:
    try:
        part = msg.get_body(("plain", "html"))
        body = part.get_content() if part else ""
        if part and part.get_content_type() == "text/html":
            body = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", body)
            body = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d)>", "\n", body)
            body = html.unescape(re.sub(r"(?s)<[^>]*>", " ", body))
    except (LookupError, KeyError, ValueError):  # unknown charset or broken part
        body = ""
    lines = [" ".join(line.split()) for line in str(body).replace("\x00", "").splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# The line above a quoted mail; mail programs wrap it over up to three lines.
_QUOTE = re.compile(
    r"^((On|Vào) .{5,300}(wrote|đã viết):$|-{2,} ?(Original Message|Thư gốc)|_{10,}$)"
)


def new_words(text: str) -> str:
    """The text above the quoted mail; all of it when nothing is left."""
    kept: list[str] = []
    lines = text.splitlines()
    for n, line in enumerate(lines):
        if any(_QUOTE.match(" ".join(lines[n:end])) for end in (n + 1, n + 2, n + 3)):
            break
        if not line.startswith(">"):
            kept.append(line)
    return "\n".join(kept).strip() or text


# Letters that only Vietnamese has, and English words that are not Vietnamese
# words typed without accents ("the", "can", "to", "me" and "in" are).
_VIETNAMESE = re.compile(r"\w*[ăđơưẠ-ỹ]\w*", re.IGNORECASE)
_ENGLISH = frozenset(
    "and are at been could does for from have hello how interested is it know like more our please thank thanks "
    "that this we what when with would yes you your about dear need information product price send".split()
)

# Vietnamese mails often end in English: "Thanks and best regards".
_SIGN_OFF = re.compile(r"^\W*(many thanks|thanks?|best|kind|warm|regards|sincerely|cheers)\b.{0,40}$", re.IGNORECASE | re.MULTILINE)


def language(text: str) -> str | None:
    """"vi", "en", or None when it is not clear."""
    text = _SIGN_OFF.sub("", unicodedata.normalize("NFC", text))
    vietnamese = len(_VIETNAMESE.findall(text))
    english = len(_ENGLISH.intersection(re.findall(r"[a-z]+", text.lower())))
    if english >= 2 and english > vietnamese:
        return "en"
    return "vi" if vietnamese else None


_OPT_OUT = re.compile(
    r"\b(unsubscribe|opt[ -]?out|stop (emailing|contacting|sending|writing)|(do not|don['’]t) (contact|e-?mail|write)"
    r"|(remove|take) (me|us)\b.{0,20}\b(list|off)|remove (me|us|my (e-?mail|address))|not interested|leave (me|us) alone"
    r"|(no longer|(do not|don['’]t)) (want|wish) (to (receive|get|hear)|(any )?(more )?e-?mails?)|no more e-?mails?"
    r"|(đừng|dừng|ngừng|ngưng) (gửi|nhận)( \w+){0,3} (nữa|thêm|email|thư|tin)"
    r"|không (muốn )?(gửi|nhận|liên hệ|liên lạc)(?! được)( \w+){0,3} nữa"
    r"|không muốn (nhận|bị)|đừng (liên hệ|liên lạc)|không liên (hệ|lạc) lại(?! được)"
    r"|(đừng|không) làm phiền|(hủy|huỷ) đăng ký|từ chối nhận)\b",
    re.IGNORECASE,
)


# The whole answer, or its first line, is just the word.
_STOP_WORD = re.compile(r"\W*(please )?(stop|unsubscribe|remove|pass|no,? thanks|no,? thank you|dừng|ngừng)( (lại|please|nhé|giúp( \w+)?))?[ .!]*(\n|$)", re.IGNORECASE)


# Japanese and Malay, for customers abroad. Japanese has no spaces between words,
# so \b does not work there.
_OPT_OUT_ABROAD = re.compile(
    r"(配信|送信|メール|連絡)(を|は|の)?(停止|中止|解除|不要|拒否)|受信拒否|購読解除|お断り|送らないで|送信しないで|連絡しないで"
    r"|\b(jangan|tak payah|tidak perlu|berhenti|hentikan)( lagi)? (meng)?(hantar|hubungi|e-?mel|emel)"
    r"|\b(tidak|tak) (berminat|mahu (terima|menerima))|\A\W*berhenti\W*(\n|\Z)",
    re.IGNORECASE,
)


# "Bên em không quan tâm." ends contact as "not interested" does, but only as a whole
# clause: "không quan tâm giá" is about something else, and "hiện chưa", "để sau" is a
# customer to ask again later, which the bot reading the mail sees to.
_NO_INTEREST = re.compile(
    r"\bkhông( còn)? (quan tâm|có nhu cầu|nhu cầu)( (đến|tới|về|với))?( (dịch vụ|sản phẩm|giải pháp|phần mềm|lời mời|đề nghị))?"
    r"( (này|đó|của [^.,!?;\n]{1,40}))?( (nhé|nha|ạ|đâu|nữa|em|anh|chị|bạn))*\s*([.,!;\n]|\Z)",
    re.IGNORECASE,
)
_NOT_FINAL = re.compile(
    r"\b(hiện|lúc này|bây giờ|thời điểm|giai đoạn|chưa|tạm|sau|khi nào|tháng|quý|năm|tuần|nếu|nhưng|không phải|sao)\b", re.IGNORECASE)


def _not_interested(text: str) -> bool:
    # Cut at the ends of sentences; a line that only wraps is not one.
    parts = re.findall(r"[^.!?]+[.!?]*", unicodedata.normalize("NFC", text))
    return any(_NO_INTEREST.search(p) and not _NOT_FINAL.search(p) and not p.endswith("?") for p in parts)


def opted_out(text: str) -> bool:
    """A clear "do not write to me". The words are ones a customer uses to end
    contact; a wrong match only means that a person sends the next mail."""
    return bool(_OPT_OUT.search(text) or _STOP_WORD.match(text) or _not_interested(text)
                or _OPT_OUT_ABROAD.search(unicodedata.normalize("NFKC", text)))


def unread_after(cfg: Config, validity: str | None, last: int) -> tuple[str, int, list[tuple[int, bytes]]]:
    """(validity, highest uid, new mails). The first look at a mailbox, or at one
    that was rebuilt, returns no mail: what is already there is not ours to handle.
    Reads without marking anything as read."""
    box = imaplib.IMAP4_SSL(cfg.imap, ssl_context=ssl.create_default_context(), timeout=TIMEOUT)
    try:
        box.login(cfg.address, cfg.password)
        box.select("INBOX", readonly=True)
        now = (box.response("UIDVALIDITY")[1][0] or b"").decode()
        uids = sorted(int(u) for u in box.uid("SEARCH", None, "ALL")[1][0].split())
        if validity != now:
            return now, uids[-1] if uids else 0, []
        mails = []
        for uid in [u for u in uids if u > last][:20]:
            answer = box.uid("FETCH", str(uid), f"(BODY.PEEK[]<0.{FETCH_BYTES}>)")[1]
            raw = next((x[1] for x in answer if isinstance(x, tuple)), None)
            if raw:
                mails.append((uid, raw))
        return now, last, mails
    finally:
        try:
            box.logout()
        except (OSError, imaplib.IMAP4.error):
            pass


# --- Office hours ----------------------------------------------------------------

OPEN, CLOSE = (8, 30), (16, 0)  # there, Monday to Friday
_ET, _CT, _MT, _PT = "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles"
# Countries that a mail may go to by itself. With several zones, all must be open.
ZONES: dict[str, tuple[str, ...]] = {
    "VN": ("Asia/Ho_Chi_Minh",), "US": (_ET, _CT, _MT, _PT), "SG": ("Asia/Singapore",), "GB": ("Europe/London",),
    "CA": ("America/Toronto", "America/Winnipeg", "America/Edmonton", "America/Vancouver"),
    "AU": ("Australia/Sydney", "Australia/Brisbane", "Australia/Perth"), "JP": ("Asia/Tokyo",),
    "MY": ("Asia/Kuala_Lumpur",),
}
# States by the zone most of their people live in.
_STATES = {
    _ET: "CT Connecticut|DE Delaware|DC District of Columbia|FL Florida|GA Georgia|IN Indiana|KY Kentucky|ME Maine|"
         "MD Maryland|MA Massachusetts|MI Michigan|NH New Hampshire|NJ New Jersey|NY New York|NC North Carolina|OH Ohio|"
         "PA Pennsylvania|RI Rhode Island|SC South Carolina|VT Vermont|VA Virginia|WV West Virginia",
    _CT: "AL Alabama|AR Arkansas|IL Illinois|IA Iowa|KS Kansas|LA Louisiana|MN Minnesota|MS Mississippi|MO Missouri|"
         "NE Nebraska|ND North Dakota|OK Oklahoma|SD South Dakota|TN Tennessee|TX Texas|WI Wisconsin",
    _MT: "CO Colorado|ID Idaho|MT Montana|NM New Mexico|UT Utah|WY Wyoming",
    _PT: "CA California|NV Nevada|OR Oregon|WA Washington",
    "America/Phoenix": "AZ Arizona", "America/Anchorage": "AK Alaska", "Pacific/Honolulu": "HI Hawaii",
}
_STATE_ZONE = {
    name.casefold(): zone for zone, states in _STATES.items() for state in states.split("|") for name in state.split(" ", 1)
}


def zones(country: str | None, state: str | None) -> tuple[str, ...]:
    """The time zones a customer may be in; () when nobody can tell."""
    country = (country or "").upper()
    if country == "US" and (one := _STATE_ZONE.get((state or "").strip().casefold())):
        return (one,)
    return ZONES.get(country, ())


def next_open(where: tuple[str, ...], now: datetime) -> datetime:
    """`now` when the office is open in all these zones, else the next quarter of
    an hour in which it is."""
    def is_open(t: datetime) -> bool:
        local = [t.astimezone(ZoneInfo(z)) for z in where]
        return all(x.weekday() < 5 and OPEN <= (x.hour, x.minute) < CLOSE for x in local)

    if is_open(now):
        return now
    t = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
    for _ in range(8 * 24 * 4):
        t += timedelta(minutes=15)
        if is_open(t):
            return t
    raise ValueError(f"no common office hours in {where}")


# --- Sending --------------------------------------------------------------------

# "[Tên người gửi]", "{{name}}": a draft nobody finished. [QC] and [AD] are the
# labels the law asks for on advertising.
_BLANK = re.compile(r"\[(?!(?:QC|AD|DEMO)\])[^\]\[\n]{2,60}\](?!\()|\{\{|cần bổ sung|chờ duyệt trước khi gửi"
                    r"|\A\W*(tiêu đề|subject|nội dung|kênh|người nhận)\W*:", re.IGNORECASE)


def check(cfg: Config, to: str, text: str, notice: bool = False) -> None:
    """A notice may go to the mailbox itself, for people who read it there."""
    if not cfg.on:
        raise Refused("hộp thư của hệ thống đang tắt")
    if not is_address(to):
        raise Refused("người nhận không phải một địa chỉ email")
    own = to.lower() == cfg.address
    if own and not notice:
        raise Refused("người nhận là chính hộp thư của hệ thống")
    if cfg.mode == "test" and not own and to.lower() not in cfg.allowed:
        raise Refused("đang ở chế độ thử, chỉ gửi tới địa chỉ trong danh sách cho phép")
    if not text.strip():
        raise Refused("thư không có nội dung")


def _plain(text: str) -> str:
    """The words alone. An address is the same with and without Vietnamese accents, and
    "Số 1 Duy Tân, Hà Nội" is "1 Duy Tan, Hanoi" in an English mail."""
    text = unicodedata.normalize("NFD", text.casefold()).replace("đ", "d")
    words = re.findall(r"\w+", "".join(c for c in text if not unicodedata.combining(c)))
    return " ".join(w for w in words if w != "so").replace("ha noi", "hanoi").replace("viet nam", "vietnam")


def check_first(cfg: Config, subject: str, text: str) -> None:
    """What a first email must carry: US law (CAN-SPAM) covers mail to companies too.
    The way to stop them is checked in server.py, where the bots ask for approval."""
    if re.match(r"(?i)\s*(re|fwd?|tr)\s*:", subject):
        raise Refused("tiêu đề giả làm thư trả lời (Re:/Fwd:) trong khi khách chưa từng viết cho mình")
    if not _plain(cfg.postal):
        raise Refused("chưa khai báo địa chỉ bưu chính của bên gửi (MAIL_POSTAL_ADDRESS trong gmail.env; "
                      "với khách thuê khác: dòng \"Địa chỉ bưu chính\" trong hồ sơ của họ)")
    if f" {_plain(cfg.postal)} " not in f" {_plain(text)} ":
        raise Refused(f"thư chưa ghi địa chỉ bưu chính của bên gửi: {cfg.postal}")


def unfinished(*texts: str) -> str | None:
    """A placeholder still in the text, if any."""
    return next((m.group(0) for t in texts if (m := _BLANK.search(t or ""))), None)


def compose(
    cfg: Config, to: str, subject: str, text: str, message_id: str,
    reply_to: str | None = None, automatic: bool = False, first: bool = False,
) -> EmailMessage:
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = Address(cfg.name or cfg.company, addr_spec=cfg.address)
    msg["To"] = Address(addr_spec=to)
    msg["Subject"] = " ".join(subject.split())[:200]
    msg["Message-ID"] = message_id
    msg["Date"] = format_datetime(datetime.now(timezone.utc))
    if reply_to and re.fullmatch(r"<[^<>\s]+>", reply_to):
        msg["In-Reply-To"] = reply_to
        msg["References"] = reply_to
    if automatic:
        msg["Auto-Submitted"] = "auto-replied"
    if first:  # the "unsubscribe" button of the reader's mail program writes to us
        msg["List-Unsubscribe"] = f"<mailto:{cfg.address}?subject=unsubscribe>"
    msg.set_content(text.strip() + "\n")
    return msg


def new_id(cfg: Config) -> str:
    return make_msgid(domain=cfg.address.rpartition("@")[2])


def transmit(cfg: Config, msg: EmailMessage) -> None:
    """Hand one mail to the mail server. Any other exception than Unsure means it did not go."""
    smtp = smtplib.SMTP_SSL(cfg.smtp, 465, timeout=TIMEOUT, context=ssl.create_default_context())
    try:
        smtp.login(cfg.address, cfg.password)
        code, answer = smtp.mail(cfg.address)
        if code != 250:
            raise RuntimeError(f"mail server refused the sender: {code} {answer[:200]!r}")
        code, answer = smtp.rcpt(str(msg["To"].addresses[0].addr_spec))
        if code not in (250, 251):
            raise Refused(f"máy chủ thư không nhận người nhận này ({code})") if code >= 500 else RuntimeError(f"rcpt {code}")
        try:
            code, answer = smtp.data(msg.as_bytes())
        except smtplib.SMTPDataError:
            raise  # answered before the text went over
        except (OSError, smtplib.SMTPException) as exc:
            raise Unsure(str(exc)) from exc
        if code != 250:
            raise RuntimeError(f"mail server refused the mail: {code} {answer[:200]!r}")
    finally:
        smtp.close()
    if not cfg.gmail:  # Gmail does this itself
        _keep_copy(cfg, msg)


def _keep_copy(cfg: Config, msg: EmailMessage) -> None:
    """Put a sent mail in the Sent folder. It has gone out: nothing here may fail."""
    try:
        with imaplib.IMAP4_SSL(cfg.imap, ssl_context=ssl.create_default_context(), timeout=TIMEOUT) as box:
            box.login(cfg.address, cfg.password)
            if folder := _sent_folder(box):
                box.append(folder, r"(\Seen)", None, msg.as_bytes())
    except Exception as exc:
        log.warning("no copy in the Sent folder: %s", exc)


def _sent_folder(box: imaplib.IMAP4) -> str | None:
    """Its name as the server writes it, quotes included."""
    for line in box.list()[1]:
        found = re.match(rb'\(([^)]*)\) (?:"[^"]*"|NIL) (.+)$', line if isinstance(line, bytes) else b"")
        if found and rb"\sent" in found[1].lower().split():
            return found[2].decode()
    return None


def look_around(cfg: Config) -> tuple[str | None, list[str]]:
    """The Sent folder, and for the latest mails who wrote the topmost verdict."""
    with imaplib.IMAP4_SSL(cfg.imap, ssl_context=ssl.create_default_context(), timeout=TIMEOUT) as box:
        box.login(cfg.address, cfg.password)
        sent = _sent_folder(box)
        box.select("INBOX", readonly=True)
        names = []
        for uid in box.uid("SEARCH", None, "ALL")[1][0].split()[-5:]:
            answer = box.uid("FETCH", uid.decode(), "(BODY.PEEK[HEADER])")[1]
            raw = next((x[1] for x in answer if isinstance(x, tuple)), b"")
            verdicts = message_from_bytes(raw, policy=policy.default).get_all("Authentication-Results", [])
            names.append(str(verdicts[0]).partition(";")[0].strip() if verdicts else "(none)")
        return sent, names


def try_login(cfg: Config) -> None:
    """Raises when the mail server refuses this address and password. Sends nothing."""
    unread_after(cfg, None, 0)
    with smtplib.SMTP_SSL(cfg.smtp, 465, timeout=TIMEOUT, context=ssl.create_default_context()) as smtp:
        smtp.login(cfg.address, cfg.password)

