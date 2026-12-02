"""Say When cleanup app: Fall Cleaning #1 skeleton.

Serves the chore list and its photo rules, plus health and Prometheus
metrics endpoints. Photo checking arrives in Fall #6.
"""

import hashlib
import hmac
import os
import time
from pathlib import Path

import yaml
from fastapi import FastAPI, Header, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest
from pydantic import BaseModel, Field

APP_VERSION = os.environ.get("APP_VERSION", "dev")
CHORES_FILE = Path(os.environ.get("CHORES_FILE", Path(__file__).parent / "chores.yaml"))
# The admin token arrives as a file mounted from a Kubernetes Secret
# (synced from AWS Secrets Manager by External Secrets, Fall #3).
ADMIN_TOKEN_FILE_DEFAULT = "/etc/say-when/secrets/admin_token"

# Key that signs chore links (synced from Secrets Manager, Fall #4).
LINK_KEY_FILE_DEFAULT = "/etc/say-when/secrets/link_signing_key"

# Where emailed links point. Overridable for tests or another domain.
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "https://cleanup.im-your-huckleberry.com")

# A link may live at most 7 days.
MAX_LINK_TTL_MINUTES = 7 * 24 * 60

REQUESTS = Counter(
    "cleanup_http_requests_total",
    "HTTP requests handled, by endpoint.",
    ["endpoint"],
)


def load_chores() -> dict:
    with CHORES_FILE.open() as f:
        data = yaml.safe_load(f)
    return {"season": data["season"], "chores": data["chores"]}


app = FastAPI(title="Say When Cleanup", version=APP_VERSION)


@app.get("/healthz")
def healthz() -> dict:
    REQUESTS.labels(endpoint="healthz").inc()
    return {"status": "ok"}


@app.get("/version")
def version() -> dict:
    REQUESTS.labels(endpoint="version").inc()
    return {"version": APP_VERSION}


@app.get("/chores")
def list_chores() -> dict:
    REQUESTS.labels(endpoint="chores").inc()
    return load_chores()


@app.get("/chores/{chore_id}")
def get_chore(chore_id: str) -> dict:
    REQUESTS.labels(endpoint="chore").inc()
    for chore in load_chores()["chores"]:
        if chore["id"] == chore_id:
            return chore
    raise HTTPException(status_code=404, detail=f"No chore called {chore_id!r}")


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

def read_admin_token() -> str | None:
    """Read the token on every call so a rotated Secret takes effect without
    a restart. None means admin is not configured (fail closed)."""
    path = Path(os.environ.get("ADMIN_TOKEN_FILE", ADMIN_TOKEN_FILE_DEFAULT))
    try:
        token = path.read_text().strip()
    except FileNotFoundError:
        return None
    return token or None


@app.get("/admin/status")
def admin_status(x_admin_token: str | None = Header(default=None)) -> dict:
    """Internal check that the app received its secret. Requires the
    X-Admin-Token header. Not routed through Envoy (see the HTTPRoute)."""
    REQUESTS.labels(endpoint="admin").inc()
    expected = read_admin_token()
    if expected is None:
        raise HTTPException(status_code=503, detail="Admin is not configured")
    if x_admin_token is None or not hmac.compare_digest(
        x_admin_token.encode(), expected.encode()
    ):
        raise HTTPException(status_code=401, detail="Invalid or missing admin token")
    return {
        "status": "ok",
        "admin": True,
        "version": APP_VERSION,
        "chores": len(load_chores()["chores"]),
    }

# ---------- Signed chore links (Fall #4) ----------

def read_link_key() -> str | None:
    """Re-read on every call so a rotated key works without a restart."""
    path = Path(os.environ.get("LINK_KEY_FILE", LINK_KEY_FILE_DEFAULT))
    try:
        key = path.read_text().strip()
    except FileNotFoundError:
        return None
    return key or None


def sign_link(chore_id: str, exp: int, key: str) -> str:
    """HMAC-SHA256 over "<chore_id>.<exp>". Changing either breaks the signature."""
    message = f"{chore_id}.{exp}".encode()
    return hmac.new(key.encode(), message, hashlib.sha256).hexdigest()


def require_admin(x_admin_token: str | None) -> None:
    expected = read_admin_token()
    if expected is None:
        raise HTTPException(status_code=503, detail="Admin is not configured")
    if x_admin_token is None or not hmac.compare_digest(
        x_admin_token.encode(), expected.encode()
    ):
        raise HTTPException(status_code=401, detail="Invalid or missing admin token")


class LinkRequest(BaseModel):
    chore_id: str
    ttl_minutes: int = Field(default=24 * 60, ge=1, le=MAX_LINK_TTL_MINUTES)


@app.post("/admin/links")
def create_link(req: LinkRequest, x_admin_token: str | None = Header(default=None)) -> dict:
    """Mint a signed, expiring link for one chore. Admin only, internal only."""
    REQUESTS.labels(endpoint="admin_links").inc()
    require_admin(x_admin_token)
    key = read_link_key()
    if key is None:
        raise HTTPException(status_code=503, detail="Links are not configured")
    if not any(c["id"] == req.chore_id for c in load_chores()["chores"]):
        raise HTTPException(status_code=404, detail=f"No chore called '{req.chore_id}'")
    exp = int(time.time()) + req.ttl_minutes * 60
    sig = sign_link(req.chore_id, exp, key)
    return {
        "url": f"{PUBLIC_BASE_URL}/c/{req.chore_id}?exp={exp}&sig={sig}",
        "expires_at": exp,
    }


@app.get("/c/{chore_id}")
def open_link(chore_id: str, exp: int, sig: str) -> dict:
    """What a phone opens from the email. Signature first, then expiry."""
    REQUESTS.labels(endpoint="link").inc()
    key = read_link_key()
    if key is None:
        raise HTTPException(status_code=503, detail="Links are not configured")
    if not hmac.compare_digest(sig, sign_link(chore_id, exp, key)):
        raise HTTPException(status_code=403, detail="Invalid link")
    if exp < int(time.time()):
        raise HTTPException(status_code=410, detail="This link has expired")
    for chore in load_chores()["chores"]:
        if chore["id"] == chore_id:
            return {"chore": chore, "expires_at": exp}
    raise HTTPException(status_code=404, detail=f"No chore called '{chore_id}'")