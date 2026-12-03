"""Minimal Plaid API client (standard library only) and access-token encryption.

Saverr only asks Plaid for read-only products (transactions, balances). Plaid access
tokens are encrypted with a key derived from SECRET_KEY before they're stored, so the
database alone is not enough to read your bank data.
"""
import base64
import hashlib
import json
import urllib.error
import urllib.request

from cryptography.fernet import Fernet, InvalidToken

HOSTS = {"sandbox": "https://sandbox.plaid.com", "production": "https://production.plaid.com"}
WATCHED_SUBTYPES = ("checking", "savings")
WEAK_SECRETS = {"", "change-me", "change-me-to-random-text", "replace-with-random-text"}


class PlaidError(Exception):
    def __init__(self, code, message, status=None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status = status

    @property
    def needs_reconnect(self):
        return self.code in {"ITEM_LOGIN_REQUIRED", "PENDING_EXPIRATION", "PENDING_DISCONNECT",
                             "ACCESS_NOT_GRANTED", "NO_ACCOUNTS", "INVALID_UPDATED_USERNAME",
                             "USER_PERMISSION_REVOKED", "ITEM_LOCKED"}


class PlaidClient:
    def __init__(self, client_id, secret, env="production", base_url=None, timeout=30):
        self.client_id = client_id
        self.secret = secret
        self.env = env
        self.base_url = (base_url or HOSTS.get(env, HOSTS["production"])).rstrip("/")
        self.timeout = timeout

    def post(self, path, body):
        payload = dict(body, client_id=self.client_id, secret=self.secret)
        req = urllib.request.Request(self.base_url + path, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json",
                                              "Plaid-Version": "2020-09-14"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read())
            except Exception:
                raise PlaidError("HTTP_ERROR", f"Plaid returned HTTP {e.code}", e.code) from None
            raise PlaidError(err.get("error_code", "UNKNOWN"),
                             err.get("display_message") or err.get("error_message", ""), e.code) from None
        except urllib.error.URLError as e:
            raise PlaidError("NETWORK", f"Couldn't reach Plaid: {e.reason}") from None

    # ---- endpoints used by Saverr
    def link_token(self, access_token=None, days_requested=730):
        body = {"client_name": "Saverr", "language": "en", "country_codes": ["US"],
                "user": {"client_user_id": "saverr-household"}}
        if access_token:                       # update mode: repair an existing connection
            body["access_token"] = access_token
        else:
            body["products"] = ["transactions"]
            body["transactions"] = {"days_requested": days_requested}
            # Only offer checking and savings accounts in Plaid's window.
            body["account_filters"] = {"depository": {"account_subtypes": list(WATCHED_SUBTYPES)}}
        return self.post("/link/token/create", body)["link_token"]

    def exchange(self, public_token):
        r = self.post("/item/public_token/exchange", {"public_token": public_token})
        return r["access_token"], r["item_id"]

    def accounts(self, access_token):
        return self.post("/accounts/get", {"access_token": access_token})

    def sync(self, access_token, cursor=None, count=500):
        body = {"access_token": access_token, "count": count}
        if cursor:
            body["cursor"] = cursor
        return self.post("/transactions/sync", body)

    def remove(self, access_token):
        return self.post("/item/remove", {"access_token": access_token})


def _fernet(secret_key):
    key = base64.urlsafe_b64encode(hashlib.sha256(("saverr-plaid:" + secret_key).encode()).digest())
    return Fernet(key)


def encrypt(secret_key, value):
    return _fernet(secret_key).encrypt(value.encode()).decode()


def decrypt(secret_key, value):
    try:
        return _fernet(secret_key).decrypt(value.encode()).decode()
    except InvalidToken:
        raise PlaidError("KEY_CHANGED", "SECRET_KEY changed since this bank was linked, so its "
                         "saved connection can't be read. Put the old SECRET_KEY back.") from None
