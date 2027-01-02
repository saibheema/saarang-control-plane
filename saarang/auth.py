"""Enterprise authentication, RBAC and 4-eyes separation-of-duties enforcement."""
import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
import secrets
import time

ROLES = ("viewer", "developer", "approver", "admin")

ROLE_PERMISSIONS = {
    "viewer": frozenset({"read"}),
    "developer": frozenset({"read", "file_job", "operate_job", "linear_write"}),
    "approver": frozenset({"read", "file_job", "operate_job", "linear_write", "approve_job"}),
    "admin": frozenset({
        "read", "file_job", "operate_job", "linear_write", "approve_job",
        "manage_agents", "manage_policy", "manage_settings", "manage_power",
    }),
}

ACTION_PERMISSIONS = {
    "approve": "approve_job",
    "publish": "approve_job",
    "continue_draft": "approve_job",
    "accept_story": "approve_job",
    "release_story": "approve_job",
    "reject": "approve_job",
    "confirm_missing": "approve_job",
    "retire_branch": "approve_job",
    "interrupt": "operate_job",
    "takeover": "operate_job",
    "handback": "operate_job",
    "revise": "operate_job",
    "refresh_pr": "operate_job",
    "refresh_ci": "operate_job",
}


@dataclass(frozen=True)
class Principal:
    subject: str
    role: str
    auth_method: str

    def can(self, permission):
        return permission in ROLE_PERMISSIONS.get(self.role, frozenset())

    def to_dict(self):
        return {
            "subject": self.subject,
            "role": self.role,
            "auth_method": self.auth_method,
            "permissions": sorted(ROLE_PERMISSIONS.get(self.role, frozenset())),
        }


def _b64url_decode(segment):
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def _b64url_encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def issue_hs256_jwt(subject, role, secret, *, ttl_seconds=3600, issuer=None, audience=None):
    """Issue a compact HS256 JWT (used by enterprise auth flows and tests)."""
    if role not in ROLE_PERMISSIONS:
        raise ValueError(f"Unsupported role: {role}")
    now = int(time.time())
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = {"sub": subject, "role": role, "iat": now, "exp": now + int(ttl_seconds)}
    if issuer:
        claims["iss"] = issuer
    if audience:
        claims["aud"] = audience
    payload = _b64url_encode(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = _b64url_encode(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def verify_hs256_jwt(token, secret, *, issuer=None, audience=None):
    parts = token.split(".")
    if len(parts) != 3:
        return None
    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64))
        if header.get("alg") != "HS256":
            return None
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
        if not hmac.compare_digest(_b64url_decode(sig_b64), expected):
            return None
        claims = json.loads(_b64url_decode(payload_b64))
    except (ValueError, KeyError, TypeError):
        return None
    now = time.time()
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or exp <= now:
        return None
    nbf = claims.get("nbf")
    if nbf is not None and (not isinstance(nbf, (int, float)) or nbf > now):
        return None
    if issuer and claims.get("iss") != issuer:
        return None
    if audience:
        aud = claims.get("aud")
        if isinstance(aud, list):
            if audience not in aud:
                return None
        elif aud != audience:
            return None
    sub = claims.get("sub")
    role = claims.get("role")
    if not isinstance(sub, str) or not sub.strip() or role not in ROLE_PERMISSIONS:
        return None
    return Principal(subject=sub.strip(), role=role, auth_method="jwt")


def _extract_cookie(cookie_header, name):
    if not cookie_header:
        return None
    for part in cookie_header.split(";"):
        key, _, val = part.strip().partition("=")
        if key == name and val:
            return val
    return None


def _configured_users():
    raw = os.getenv("SAARANG_USERS_JSON", "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    users = []
    for item in parsed:
        if (isinstance(item, dict) and isinstance(item.get("token"), str) and item["token"]
                and isinstance(item.get("subject"), str) and item["subject"].strip()
                and item.get("role") in ROLE_PERMISSIONS):
            users.append(item)
    return users


def authenticate(headers, server_token):
    """Resolve a verified Principal from headers, or None if unauthorized."""
    proxy_secret = os.getenv("SAARANG_PROXY_SECRET", "").strip()
    if proxy_secret:
        supplied_secret = headers.get("X-Saarang-Proxy-Secret", "")
        forwarded_user = (headers.get("X-Forwarded-User") or "").strip()
        forwarded_role = (headers.get("X-Forwarded-Role") or "viewer").strip().lower()
        if (supplied_secret and secrets.compare_digest(supplied_secret.encode(), proxy_secret.encode())
                and forwarded_user and forwarded_role in ROLE_PERMISSIONS):
            return Principal(subject=forwarded_user, role=forwarded_role, auth_method="proxy_sso")

    auth_header = headers.get("Authorization", "")
    token = None
    if auth_header.startswith("Bearer "):
        token = auth_header[7:]
    else:
        token = _extract_cookie(headers.get("Cookie", ""), "saarang_session")
    if not token:
        return None

    jwt_secret = os.getenv("SAARANG_JWT_SECRET", "").strip()
    if jwt_secret and token.count(".") == 2:
        principal = verify_hs256_jwt(
            token, jwt_secret,
            issuer=os.getenv("SAARANG_JWT_ISSUER") or None,
            audience=os.getenv("SAARANG_JWT_AUDIENCE") or None,
        )
        if principal is not None:
            return principal

    for user in _configured_users():
        if secrets.compare_digest(token.encode(), user["token"].encode()):
            return Principal(subject=user["subject"].strip(), role=user["role"], auth_method="user_token")

    if server_token and secrets.compare_digest(token.encode(), server_token.encode()):
        return Principal(subject="operator", role="admin", auth_method="session_token")
    return None


def require_permission(principal, permission):
    if principal is None or not principal.can(permission):
        raise PermissionError(f"Insufficient role permissions: requires {permission}")


def enforce_four_eyes(principal, filed_by, require_four_eyes):
    """Prevent self-approval when 4-eyes separation of duties is enabled."""
    if not require_four_eyes:
        return
    if principal is None:
        raise PermissionError("Authentication required for approval")
    if not filed_by:
        raise PermissionError("A recorded job author is required for independent approval")
    if principal.subject == filed_by:
        raise PermissionError("Separation of duties: job author cannot approve their own run")


def requires_independent_approval(job, policy):
    from . import adlc_policy

    return policy["require_four_eyes"] or adlc_policy.classify_job(job)["require_four_eyes"]


def enforce_job_approval(principal, filed_by, job, policy):
    enforce_four_eyes(principal, filed_by, requires_independent_approval(job, policy))
