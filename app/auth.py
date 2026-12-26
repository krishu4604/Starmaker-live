"""OAuth 1.0 HMAC-SHA1 signing, StarMaker login, and atomic session store."""
import base64
import hashlib
import hmac
import json
import os
import random
import tempfile
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests


def clean_unicode(text: Any) -> str:
    """Fix double-escaped unicode or latin-1 mojibake returned by StarMaker JSON payloads."""
    if not isinstance(text, str):
        return str(text) if text is not None else ""
    if any(127 < ord(ch) < 256 for ch in text):
        try:
            fixed = text.encode("latin-1").decode("utf-8")
            if fixed and not any(127 < ord(c) < 256 for c in fixed if not (0x0900 <= ord(c) <= 0x097F or ord(c) > 0xFFF0)):
                return fixed
        except Exception:
            pass
    if "\\u" in repr(text) and "\\ud" in text.lower():
        try:
            import codecs

            decoded = codecs.decode(text, "unicode_escape")
            return decoded.encode("utf-16", "surrogatepass").decode("utf-16")
        except Exception:
            pass
    return text


def sign_oauth_request(
    consumer_key: str,
    consumer_secret: str,
    token_key: str,
    token_secret: str,
    url: str,
    method: str = "POST",
    query: Optional[str] = None,
    timestamp: Optional[int] = None,
    nonce: Optional[str] = None,
) -> str:
    """Build OAuth 1.0 HMAC-SHA1 Authorization header using StarMaker's v17->v16 URL normalization."""
    if "?" in url and not query:
        url, query = url.split("?", 1)
    elif "?" in url:
        url = url.split("?", 1)[0]

    url_clean = (
        url.replace("api.starmakerstudios.com", "starmakerapp-hrd.appspot.com")
        .replace("api.starmakerdesi.com", "starmakerapp-hrd.appspot.com")
        .replace("v17", "v16")
    )

    ts = int(timestamp if timestamp is not None else time.time())
    used_nonce = str(nonce if nonce is not None else f"{ts}{ts}")

    params: Dict[str, str] = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": used_nonce,
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(ts),
        "oauth_token": token_key,
        "oauth_version": "1.0",
    }

    if query:
        for k, v in urllib.parse.parse_qsl(query, keep_blank_values=True):
            params[k] = v

    sorted_params = sorted(params.items(), key=lambda item: (quote(str(item[0]), safe=""), quote(str(item[1]), safe="")))
    param_str = "&".join(f"{quote(str(k), safe='')}={quote(str(v), safe='')}" for k, v in sorted_params)
    sbs = f"{method.upper()}&{quote(url_clean, safe='')}&{quote(param_str, safe='')}"

    key_string = f"{quote(consumer_secret, safe='')}&{quote(token_secret, safe='')}"
    digest = hmac.new(key_string.encode("utf-8"), sbs.encode("utf-8"), digestmod=hashlib.sha1).digest()
    sig_quoted = quote(base64.b64encode(digest).decode().strip(), safe="")

    return (
        f'OAuth oauth_consumer_key="{consumer_key}", '
        f'oauth_nonce="{used_nonce}", '
        f'oauth_signature="{sig_quoted}", '
        f'oauth_signature_method="HMAC-SHA1", '
        f'oauth_timestamp="{ts}", '
        f'oauth_token="{token_key}", '
        f'oauth_version="1.0"'
    )


def login_with_email(email: str, password: str, timeout: int = 15) -> Dict[str, Any]:
    """Authenticate an account via StarMaker web email_login endpoint."""
    clean_email = str(email or "").strip()
    if not clean_email or not password:
        raise ValueError("Email and password are required.")

    fake_ip = f"49.36.{random.randint(0, 255)}.{random.randint(1, 254)}"
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    headers = {
        "host": "api.starmakerdesi.com",
        "origin": "https://www.starmakerdesi.com",
        "referer": "https://www.starmakerdesi.com/",
        "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
        "x-locale": "en",
        "country": "in",
        "x-appengine-country": "in",
        "x-forwarded-for": fake_ip,
        "x-real-ip": fake_ip,
        "true-client-ip": fake_ip,
        "x-client-ip": fake_ip,
    }
    form_payload = urllib.parse.urlencode(
        {
            "x_auth_mode": "email_login",
            "x_auth_email": clean_email,
            "x_auth_password": password,
        }
    )

    resp = session.post(
        "https://api.starmakerdesi.com/web/login",
        data=form_payload,
        headers=headers,
        timeout=timeout,
    )
    try:
        data = resp.json()
    except Exception as exc:
        raise ValueError(f"Unexpected non-JSON login response (HTTP {resp.status_code})") from exc

    u = data.get("user") if isinstance(data.get("user"), dict) else {}
    d = data.get("data") if isinstance(data.get("data"), dict) else {}

    token = str(data.get("oauth_token") or d.get("oauth_token") or data.get("auth_token") or d.get("auth_token") or "")
    secret = str(
        data.get("oauth_token_secret")
        or d.get("oauth_token_secret")
        or data.get("auth_key")
        or d.get("auth_key")
        or ""
    )
    uid_raw = data.get("id") or u.get("id") or d.get("uid") or d.get("id") or data.get("uid") or 0

    if resp.status_code >= 400 or not token or not secret or not uid_raw:
        err_obj = data.get("error") if isinstance(data.get("error"), dict) else {}
        err_msg = (
            err_obj.get("message")
            or data.get("error_msg")
            or data.get("message")
            or data.get("errmsg")
            or f"Login failed (HTTP {resp.status_code})"
        )
        raise ValueError(str(err_msg))

    uid = int(uid_raw)
    device_id = str(data.get("device_id") or d.get("device_id") or hashlib.md5(f"sm_golive_{uid}".encode("utf-8")).hexdigest()[:16])
    user_name = clean_unicode(data.get("user_name") or u.get("user_name") or u.get("stage_name") or d.get("user_name") or f"User {uid}")
    avatar = str(data.get("profile_image") or u.get("profile_image") or d.get("profile_image") or "")
    level = int(u.get("level") or data.get("level") or d.get("level") or 0)

    return {
        "uid": uid,
        "email": clean_email,
        "nickname": user_name,
        "avatar": avatar,
        "level": level,
        "oauth_token": token,
        "oauth_token_secret": secret,
        "device_id": device_id,
        "sid": str(data.get("sid") or u.get("sid") or token),
        "login_time": int(time.time()),
    }


def login_with_tokens(
    uid: int,
    oauth_token: str,
    oauth_token_secret: str,
    nickname: str = "",
    email: str = "",
    device_id: str = "",
) -> Dict[str, Any]:
    """Construct an account session directly from existing OAuth credentials."""
    clean_uid = int(uid)
    clean_tok = str(oauth_token or "").strip()
    clean_sec = str(oauth_token_secret or "").strip()
    if clean_uid <= 0 or not clean_tok or not clean_sec:
        raise ValueError("Numeric UID, oauth_token, and oauth_token_secret are required.")

    dev = str(device_id or "").strip() or hashlib.md5(f"sm_golive_{clean_uid}".encode("utf-8")).hexdigest()[:16]
    return {
        "uid": clean_uid,
        "email": str(email or "").strip(),
        "nickname": clean_unicode(nickname or f"User {clean_uid}"),
        "avatar": "",
        "level": 0,
        "oauth_token": clean_tok,
        "oauth_token_secret": clean_sec,
        "device_id": dev,
        "sid": clean_tok,
        "login_time": int(time.time()),
    }


def sanitize_account(account: Dict[str, Any]) -> Dict[str, Any]:
    """Return safe account fields without leaking OAuth secrets to API consumers."""
    return {
        "uid": str(account["uid"]),
        "email": account.get("email") or "",
        "nickname": account.get("nickname") or f"User {account['uid']}",
        "avatar": account.get("avatar") or "",
        "level": int(account.get("level") or 0),
        "device_id": account.get("device_id") or "",
        "login_time": int(account.get("login_time") or 0),
    }


class SessionStore:
    """Thread-safe JSON persistence for logged-in StarMaker accounts."""

    def __init__(self, file_path: str):
        self.file_path = os.path.abspath(file_path)
        self._lock = threading.RLock()

    def _read_all_unlocked(self) -> Dict[str, Dict[str, Any]]:
        if not os.path.isfile(self.file_path):
            return {}
        try:
            with open(self.file_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _write_all_unlocked(self, data: Dict[str, Dict[str, Any]]) -> None:
        parent = os.path.dirname(self.file_path)
        os.makedirs(parent, exist_ok=True)
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=parent,
                prefix=".sessions-",
                suffix=".tmp",
                delete=False,
            ) as f:
                tmp_path = f.name
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.file_path)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def upsert(self, account: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            all_accounts = self._read_all_unlocked()
            uid_key = str(account["uid"])
            all_accounts[uid_key] = account
            self._write_all_unlocked(all_accounts)
            return account

    def get(self, uid: Any) -> Optional[Dict[str, Any]]:
        with self._lock:
            all_accounts = self._read_all_unlocked()
            return all_accounts.get(str(uid))

    def list_public(self) -> List[Dict[str, Any]]:
        with self._lock:
            all_accounts = self._read_all_unlocked()
            items = [sanitize_account(acc) for acc in all_accounts.values()]
            items.sort(key=lambda item: item["login_time"], reverse=True)
            return items

    def delete(self, uid: Any) -> bool:
        with self._lock:
            all_accounts = self._read_all_unlocked()
            key = str(uid)
            if key not in all_accounts:
                return False
            del all_accounts[key]
            self._write_all_unlocked(all_accounts)
            return True
