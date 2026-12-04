"""Login protection: attempt limits, two-step login (authenticator app codes), recovery codes
and "remember this device". Standard library only, apart from the optional QR code."""
import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

from flask import current_app, request
from itsdangerous import BadSignature, URLSafeTimedSerializer

from .db import get_setting, set_setting

# ---------------------------------------------------------------- attempt limits
MAX_FAILS = 5                 # wrong passwords or codes from one address...
WINDOW = 15 * 60              # ...within 15 minutes
LOCK = 15 * 60                # lock that address for 15 minutes after the last failure


def client_ip():
    """The visitor's address. Behind a reverse proxy (Tailscale Funnel, Cloudflare) set
    TRUST_PROXY=true so the address the proxy reports is used instead of the proxy's own."""
    if current_app.config.get("TRUST_PROXY"):
        cf = request.headers.get("CF-Connecting-IP")
        if cf:
            return cf.strip()
        fwd = request.headers.get("X-Forwarded-For", "")
        if fwd:
            # Use the entry the proxy itself added (the last one). Earlier entries can be
            # typed in by the visitor to dodge the attempt limit.
            return fwd.split(",")[-1].strip()
    return request.remote_addr or "unknown"


def locked_for(conn, ip=None):
    """Seconds until this address may try again (0 = not locked)."""
    ip = ip or client_ip()
    now = time.time()
    rows = conn.execute("SELECT ts FROM login_attempts WHERE ip = ? AND ok = 0 AND ts > ? ORDER BY ts",
                        (ip, now - WINDOW)).fetchall()
    if len(rows) < MAX_FAILS:
        return 0
    return max(0, int(rows[-1]["ts"] + LOCK - now))


def record_attempt(conn, ok, ip=None):
    ip = ip or client_ip()
    now = time.time()
    if ok:   # a successful login clears that address's failures
        conn.execute("DELETE FROM login_attempts WHERE ip = ?", (ip,))
    else:
        conn.execute("INSERT INTO login_attempts(ip, ts, ok) VALUES (?, ?, 0)", (ip, now))
    conn.execute("DELETE FROM login_attempts WHERE ts < ?", (now - 7 * 86400,))
    conn.commit()


def wait_text(seconds):
    m = (seconds + 59) // 60
    return f"{m} minute{'s' if m != 1 else ''}"


# ---------------------------------------------------------------- TOTP (RFC 6238)
def new_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _hotp(secret, counter):
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def totp_now(secret, at=None):
    return _hotp(secret, int((at or time.time()) // 30))


def totp_check(secret, code, last_counter=None, at=None):
    """Return the matching time step (allowing one step of clock drift) or None.
    A step at or before last_counter is refused so a code can't be used twice."""
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(code) != 6:
        return None
    now = int((at or time.time()) // 30)
    for step in (now, now - 1, now + 1):
        if last_counter is not None and step <= last_counter:
            continue
        if hmac.compare_digest(_hotp(secret, step), code):
            return step
    return None


def otpauth_uri(secret, account):
    label = quote(f"Saverr:{account}")
    return f"otpauth://totp/{label}?secret={secret}&issuer=Saverr&digits=6&period=30"


def qr_svg(uri):
    """Inline SVG QR code, or None if the segno package isn't installed."""
    try:
        import segno
    except ImportError:
        return None
    return segno.make(uri, error="m").svg_inline(scale=5, border=2, dark="#1d2623", light="#ffffff")


def spaced(secret):
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))


# ---------------------------------------------------------------- per-account 2FA settings
# role is "admin" or "guest"; keys: twofa_<role>_secret, _last, _recovery, _version
def twofa_secret(conn, role):
    return get_setting(conn, f"twofa_{role}_secret") or ""


def twofa_enabled(conn, role):
    return bool(twofa_secret(conn, role))


def twofa_version(conn, role):
    return get_setting(conn, f"twofa_{role}_version") or "0"


def enable_twofa(conn, role, secret):
    codes = [f"{secrets.token_hex(2)}-{secrets.token_hex(2)}" for _ in range(8)]
    set_setting(conn, f"twofa_{role}_secret", secret)
    set_setting(conn, f"twofa_{role}_last", "")
    set_setting(conn, f"twofa_{role}_recovery",
                ",".join(hashlib.sha256(c.encode()).hexdigest() for c in codes))
    set_setting(conn, f"twofa_{role}_version", int(twofa_version(conn, role)) + 1)
    return codes


def disable_twofa(conn, role):
    for k in ("secret", "last", "recovery"):
        set_setting(conn, f"twofa_{role}_{k}", "")
    set_setting(conn, f"twofa_{role}_version", int(twofa_version(conn, role)) + 1)


def recovery_left(conn, role):
    v = get_setting(conn, f"twofa_{role}_recovery") or ""
    return len([x for x in v.split(",") if x])


def verify_second_factor(conn, role, code):
    """Accept an authenticator code or an unused recovery code. Returns 'totp', 'recovery' or None."""
    secret = twofa_secret(conn, role)
    if not secret:
        return None
    last = get_setting(conn, f"twofa_{role}_last")
    step = totp_check(secret, code, int(last) if last else None)
    if step is not None:
        set_setting(conn, f"twofa_{role}_last", step)
        return "totp"
    norm = (code or "").strip().lower().replace(" ", "")
    if len(norm) == 9 and norm[4] == "-":
        h = hashlib.sha256(norm.encode()).hexdigest()
        stored = [x for x in (get_setting(conn, f"twofa_{role}_recovery") or "").split(",") if x]
        for s in stored:
            if hmac.compare_digest(s, h):
                stored.remove(s)
                set_setting(conn, f"twofa_{role}_recovery", ",".join(stored))
                return "recovery"
    return None


# ---------------------------------------------------------------- remember this device (30 days)
TRUST_COOKIE = "saverr_trusted"
TRUST_DAYS = 30


def _serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="saverr-trusted-device")


def trust_token(conn, role):
    return _serializer().dumps({"r": role, "v": twofa_version(conn, role)})


def device_trusted(conn, role):
    raw = request.cookies.get(f"{TRUST_COOKIE}_{role}")
    if not raw:
        return False
    try:
        data = _serializer().loads(raw, max_age=TRUST_DAYS * 86400)
    except BadSignature:
        return False
    return data.get("r") == role and data.get("v") == twofa_version(conn, role)
