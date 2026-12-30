"""Fail-closed owner authorization, workspace-bound signed grants, invites, and rate limiting for Live Route."""
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from collections import deque
from typing import Any, Dict, List, Optional, Tuple


ROUTE_COOKIE_NAME = "golive_route_grant"
OWNER_KEY_MIN_LEN = 8
KTV_PIN_MIN_LEN = 4
LIVE_PIN_MIN_LEN = 4
MAX_PENDING_REQUESTS = 50
MAX_FAILURES = 5
FAIL_WINDOW_SEC = 600
LOCKOUT_SEC = 300


def workspace_tag(secret_bytes: bytes, workspace_id: str) -> str:
    """Return a short non-reversible public identifier for a browser workspace."""
    return hmac.new(secret_bytes, f"ws-tag:{workspace_id}".encode("utf-8"), hashlib.sha256).hexdigest()[:10]


def owner_key_fingerprint(secret_bytes: bytes, owner_key: str) -> str:
    """Compute a non-reversible fingerprint of the configured owner key."""
    return hmac.new(secret_bytes, f"owner-fp:{owner_key}".encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def sign_route_cookie(
    secret_bytes: bytes,
    grant_id: str,
    workspace_id: str,
    role: str,
    expires_at: int,
) -> str:
    """Sign a workspace-bound Live Route grant cookie."""
    body = f"{grant_id}.{workspace_id}.{role}.{int(expires_at)}"
    sig = hmac.new(secret_bytes, body.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return f"{body}.{sig}"


def verify_route_cookie(
    cookie_val: Optional[str],
    secret_bytes: bytes,
    expected_workspace_id: str,
) -> Optional[Dict[str, Any]]:
    """Verify HMAC signature, workspace binding, and expiry of golive_route_grant cookie."""
    if not cookie_val or cookie_val.count(".") != 4:
        return None
    grant_id, wid, role, exp_str, sig = cookie_val.split(".", 4)
    if not grant_id or wid != expected_workspace_id or role not in ("owner", "user", "ktv_only", "live_only"):
        return None
    try:
        expires_at = int(exp_str)
    except ValueError:
        return None
    body = f"{grant_id}.{wid}.{role}.{expires_at}"
    expected_sig = hmac.new(secret_bytes, body.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    if not secrets.compare_digest(sig, expected_sig):
        return None
    if expires_at > 0 and time.time() >= expires_at:
        return None
    return {
        "grant_id": grant_id,
        "workspace_id": wid,
        "role": role,
        "expires_at": expires_at,
    }


def _hash_code(salt: str, code: str) -> str:
    return hashlib.sha256(f"{salt}:{code}".encode("utf-8")).hexdigest()


def normalize_target_list(raw_targets: Any) -> List[str]:
    """Validate and normalize optional allowed target UID restrictions."""
    if not raw_targets:
        return []
    if isinstance(raw_targets, str):
        parts = [p.strip() for p in raw_targets.replace("\n", ",").split(",")]
    elif isinstance(raw_targets, (list, tuple, set)):
        parts = [str(p).strip() for p in raw_targets]
    else:
        raise ValueError("allowed_targets must be a comma-separated string or list of numeric UIDs.")
    cleaned: List[str] = []
    for part in parts:
        if not part:
            continue
        if not part.isdigit() or int(part) <= 0 or len(part) > 19:
            raise ValueError(f"Invalid target UID in allowlist: '{part}'")
        if part not in cleaned:
            cleaned.append(part)
    return cleaned


class BruteForceLimiter:
    """In-memory sliding-window lockout for failed owner key / access code attempts."""

    def __init__(
        self,
        max_failures: int = MAX_FAILURES,
        window_sec: int = FAIL_WINDOW_SEC,
        lockout_sec: int = LOCKOUT_SEC,
    ) -> None:
        self.max_failures = max_failures
        self.window_sec = window_sec
        self.lockout_sec = lockout_sec
        self._lock = threading.Lock()
        self._failures: Dict[str, deque] = {}
        self._locked_until: Dict[str, float] = {}

    def check(self, keys: List[str]) -> Tuple[bool, int]:
        now = time.time()
        with self._lock:
            worst = 0
            for k in keys:
                until = self._locked_until.get(k, 0.0)
                if until > now:
                    worst = max(worst, int(until - now) + 1)
                elif k in self._locked_until:
                    del self._locked_until[k]
            return worst == 0, worst

    def record_failure(self, keys: List[str]) -> int:
        now = time.time()
        cutoff = now - self.window_sec
        with self._lock:
            lock_for = 0
            for k in keys:
                q = self._failures.setdefault(k, deque())
                while q and q[0] < cutoff:
                    q.popleft()
                q.append(now)
                if len(q) >= self.max_failures:
                    self._locked_until[k] = now + self.lockout_sec
                    lock_for = self.lockout_sec
            return lock_for

    def clear(self, keys: List[str]) -> None:
        with self._lock:
            for k in keys:
                self._failures.pop(k, None)
                self._locked_until.pop(k, None)


class RouteAccessStore:
    """Atomic JSON persistence for workspace grants, hashed invite passes, and approval requests."""

    def __init__(self, file_path: str) -> None:
        self.file_path = os.path.abspath(file_path)
        self._lock = threading.RLock()

    def _empty(self) -> Dict[str, Dict[str, Any]]:
        return {"grants": {}, "invites": {}, "requests": {}}

    def _read_unlocked(self) -> Dict[str, Dict[str, Any]]:
        if not os.path.isfile(self.file_path):
            return self._empty()
        try:
            with open(self.file_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if not isinstance(raw, dict):
                return self._empty()
            out = self._empty()
            for bucket in ("grants", "invites", "requests"):
                if isinstance(raw.get(bucket), dict):
                    out[bucket] = raw[bucket]
            return out
        except Exception:
            return self._empty()

    def _write_unlocked(self, data: Dict[str, Dict[str, Any]]) -> None:
        parent = os.path.dirname(self.file_path)
        os.makedirs(parent, exist_ok=True)
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=parent,
                prefix=".route-acl-",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                json.dump(data, fh, indent=2, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.file_path)
            try:
                os.chmod(self.file_path, 0o600)
            except OSError:
                pass
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def create_grant(
        self,
        workspace_id: str,
        role: str,
        label: str = "",
        ttl_seconds: int = 86400,
        allowed_targets: Optional[List[str]] = None,
        owner_key_fp: str = "",
    ) -> Dict[str, Any]:
        now = int(time.time())
        grant_id = secrets.token_hex(12)
        expires_at = now + int(ttl_seconds) if int(ttl_seconds) > 0 else 0
        record = {
            "grant_id": grant_id,
            "workspace_id": workspace_id,
            "role": role,
            "label": (label or ("Owner" if role == "owner" else "Approved User"))[:80],
            "allowed_targets": list(allowed_targets or []),
            "created_at": now,
            "expires_at": expires_at,
            "revoked": False,
            "owner_key_fp": owner_key_fp,
        }
        with self._lock:
            data = self._read_unlocked()
            # Revoke older active grants for the same workspace to keep one clean active grant per workspace.
            for g in data["grants"].values():
                if g.get("workspace_id") == workspace_id and not g.get("revoked"):
                    g["revoked"] = True
            data["grants"][grant_id] = record
            self._write_unlocked(data)
        return record

    def get_active_grant(
        self,
        grant_id: str,
        workspace_id: str,
        expected_owner_fp: str = "",
        expected_ktv_fp: str = "",
        expected_live_only_fp: str = "",
    ) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            data = self._read_unlocked()
            grant = data["grants"].get(grant_id)
            if not isinstance(grant, dict):
                return None
            if grant.get("workspace_id") != workspace_id or grant.get("revoked"):
                return None
            exp = int(grant.get("expires_at") or 0)
            if exp > 0 and now >= exp:
                return None
            if grant.get("role") == "owner":
                if not expected_owner_fp or not secrets.compare_digest(
                    str(grant.get("owner_key_fp") or ""),
                    expected_owner_fp,
                ):
                    return None
            elif grant.get("role") == "ktv_only":
                if not expected_ktv_fp or not secrets.compare_digest(
                    str(grant.get("owner_key_fp") or ""),
                    expected_ktv_fp,
                ):
                    return None
            elif grant.get("role") == "live_only":
                if not expected_live_only_fp or not secrets.compare_digest(
                    str(grant.get("owner_key_fp") or ""),
                    expected_live_only_fp,
                ):
                    return None
            return dict(grant)

    def revoke_grant(self, grant_id: str) -> Optional[str]:
        with self._lock:
            data = self._read_unlocked()
            grant = data["grants"].get(grant_id)
            if not grant:
                return None
            grant["revoked"] = True
            wid = str(grant.get("workspace_id") or "")
            self._write_unlocked(data)
            return wid

    def revoke_all_non_owner(self, keep_grant_id: str = "") -> List[str]:
        affected_wids: List[str] = []
        with self._lock:
            data = self._read_unlocked()
            for gid, grant in data["grants"].items():
                if gid == keep_grant_id:
                    continue
                if not grant.get("revoked"):
                    grant["revoked"] = True
                    wid = str(grant.get("workspace_id") or "")
                    if wid and wid not in affected_wids:
                        affected_wids.append(wid)
            for inv in data["invites"].values():
                inv["revoked"] = True
            self._write_unlocked(data)
        return affected_wids

    def create_invite(
        self,
        label: str = "",
        ttl_minutes: int = 60,
        max_uses: int = 1,
        allowed_targets: Optional[List[str]] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        now = int(time.time())
        ttl = max(1, min(int(ttl_minutes), 7 * 24 * 60))
        uses_limit = max(1, min(int(max_uses), 20))
        invite_id = secrets.token_hex(8)
        raw_code = f"SMR-{secrets.token_urlsafe(15)}"
        salt = secrets.token_hex(16)
        record = {
            "invite_id": invite_id,
            "code_salt": salt,
            "code_hash": _hash_code(salt, raw_code),
            "label": (label or "Guest Pass")[:80],
            "allowed_targets": list(allowed_targets or []),
            "ttl_minutes": ttl,
            "max_uses": uses_limit,
            "uses": 0,
            "created_at": now,
            "expires_at": now + ttl * 60,
            "revoked": False,
        }
        with self._lock:
            data = self._read_unlocked()
            data["invites"][invite_id] = record
            self._write_unlocked(data)
        return raw_code, self._public_invite(record)

    def redeem_invite(self, raw_code: str, workspace_id: str) -> Optional[Dict[str, Any]]:
        clean = str(raw_code or "").strip()
        if len(clean) < 8 or len(clean) > 128:
            return None
        now = int(time.time())
        with self._lock:
            data = self._read_unlocked()
            matched: Optional[Dict[str, Any]] = None
            for inv in data["invites"].values():
                if inv.get("revoked"):
                    continue
                if int(inv.get("expires_at") or 0) <= now:
                    continue
                if int(inv.get("uses") or 0) >= int(inv.get("max_uses") or 1):
                    continue
                candidate_hash = _hash_code(str(inv.get("code_salt") or ""), clean)
                if secrets.compare_digest(candidate_hash, str(inv.get("code_hash") or "")):
                    matched = inv
                    break
            if not matched:
                return None
            matched["uses"] = int(matched.get("uses") or 0) + 1
            ttl_sec = int(matched.get("ttl_minutes") or 60) * 60
            targets = list(matched.get("allowed_targets") or [])
            label = str(matched.get("label") or "Pass User")
            self._write_unlocked(data)
        return self.create_grant(
            workspace_id=workspace_id,
            role="user",
            label=label,
            ttl_seconds=ttl_sec,
            allowed_targets=targets,
        )

    def revoke_invite(self, invite_id: str) -> bool:
        with self._lock:
            data = self._read_unlocked()
            inv = data["invites"].get(invite_id)
            if not inv:
                return False
            inv["revoked"] = True
            self._write_unlocked(data)
            return True

    def submit_request(self, workspace_id: str, secret_bytes: bytes, note: str = "") -> Dict[str, Any]:
        clean_note = " ".join(str(note or "").split())[:120]
        now = int(time.time())
        with self._lock:
            data = self._read_unlocked()
            pending_count = sum(1 for r in data["requests"].values() if r.get("status") == "pending")
            for req in data["requests"].values():
                if req.get("workspace_id") == workspace_id and req.get("status") == "pending":
                    req["note"] = clean_note or req.get("note", "")
                    req["updated_at"] = now
                    self._write_unlocked(data)
                    return dict(req)
            if pending_count >= MAX_PENDING_REQUESTS:
                raise ValueError("Permission request queue is full. Ask the owner to clear pending requests.")
            req_id = secrets.token_hex(8)
            record = {
                "request_id": req_id,
                "workspace_id": workspace_id,
                "workspace_tag": workspace_tag(secret_bytes, workspace_id),
                "note": clean_note or "Live Route access request",
                "created_at": now,
                "updated_at": now,
                "status": "pending",
                "grant_id": "",
            }
            data["requests"][req_id] = record
            self._write_unlocked(data)
            return dict(record)

    def request_status_for_workspace(self, workspace_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            data = self._read_unlocked()
            matching = [r for r in data["requests"].values() if r.get("workspace_id") == workspace_id]
            if not matching:
                return None
            matching.sort(key=lambda r: int(r.get("updated_at") or r.get("created_at") or 0), reverse=True)
            latest = matching[0]
            return {
                "request_id": latest["request_id"],
                "status": latest["status"],
                "note": latest.get("note", ""),
                "updated_at": latest.get("updated_at", 0),
            }

    def approve_request(
        self,
        request_id: str,
        ttl_minutes: int = 60,
        allowed_targets: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        ttl_sec = max(1, min(int(ttl_minutes), 7 * 24 * 60)) * 60
        with self._lock:
            data = self._read_unlocked()
            req = data["requests"].get(request_id)
            if not req or req.get("status") != "pending":
                return None
            wid = str(req["workspace_id"])
            note = str(req.get("note") or "Approved User")
        grant = self.create_grant(
            workspace_id=wid,
            role="user",
            label=note,
            ttl_seconds=ttl_sec,
            allowed_targets=allowed_targets,
        )
        with self._lock:
            data = self._read_unlocked()
            req = data["requests"].get(request_id)
            if req:
                req["status"] = "approved"
                req["grant_id"] = grant["grant_id"]
                req["updated_at"] = int(time.time())
                self._write_unlocked(data)
        return grant

    def deny_request(self, request_id: str) -> bool:
        with self._lock:
            data = self._read_unlocked()
            req = data["requests"].get(request_id)
            if not req or req.get("status") != "pending":
                return False
            req["status"] = "denied"
            req["updated_at"] = int(time.time())
            self._write_unlocked(data)
            return True

    def find_active_grant_for_workspace(
        self,
        workspace_id: str,
        expected_owner_fp: str = "",
    ) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            data = self._read_unlocked()
            candidates: List[Dict[str, Any]] = []
            for grant in data["grants"].values():
                if grant.get("workspace_id") != workspace_id or grant.get("revoked"):
                    continue
                exp = int(grant.get("expires_at") or 0)
                if exp > 0 and now >= exp:
                    continue
                if grant.get("role") != "user":
                    continue
                candidates.append(dict(grant))
            if not candidates:
                return None
            candidates.sort(key=lambda g: (1 if g.get("role") == "owner" else 0, int(g.get("created_at") or 0)), reverse=True)
            return candidates[0]

    @staticmethod
    def _public_invite(inv: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "invite_id": inv["invite_id"],
            "label": inv.get("label", ""),
            "allowed_targets": list(inv.get("allowed_targets") or []),
            "ttl_minutes": int(inv.get("ttl_minutes") or 60),
            "max_uses": int(inv.get("max_uses") or 1),
            "uses": int(inv.get("uses") or 0),
            "created_at": int(inv.get("created_at") or 0),
            "expires_at": int(inv.get("expires_at") or 0),
            "revoked": bool(inv.get("revoked")),
        }

    def admin_snapshot(self, secret_bytes: bytes) -> Dict[str, Any]:
        now = int(time.time())
        with self._lock:
            data = self._read_unlocked()
            grants = []
            for g in data["grants"].values():
                exp = int(g.get("expires_at") or 0)
                if g.get("revoked") or (exp > 0 and now >= exp):
                    continue
                grants.append(
                    {
                        "grant_id": g["grant_id"],
                        "workspace_tag": workspace_tag(secret_bytes, str(g["workspace_id"])),
                        "role": g.get("role", "user"),
                        "label": g.get("label", ""),
                        "allowed_targets": list(g.get("allowed_targets") or []),
                        "created_at": int(g.get("created_at") or 0),
                        "expires_at": exp,
                    }
                )
            grants.sort(key=lambda x: x["created_at"], reverse=True)

            invites = [
                self._public_invite(i)
                for i in data["invites"].values()
                if not i.get("revoked") and int(i.get("expires_at") or 0) > now and int(i.get("uses") or 0) < int(i.get("max_uses") or 1)
            ]
            invites.sort(key=lambda x: x["created_at"], reverse=True)

            requests = [
                {
                    "request_id": r["request_id"],
                    "workspace_tag": r.get("workspace_tag", ""),
                    "note": r.get("note", ""),
                    "created_at": int(r.get("created_at") or 0),
                    "status": r.get("status", "pending"),
                }
                for r in data["requests"].values()
                if r.get("status") == "pending"
            ]
            requests.sort(key=lambda x: x["created_at"], reverse=True)
            return {"grants": grants, "invites": invites, "requests": requests}
