"""Say When cleanup app.

Serves the chore list and its photo rules, health and Prometheus metrics,
signed chore links (Fall #4) and direct-to-S3 photo uploads (Fall #5).
Photo checking arrives in Fall #6.
"""

import hashlib
import hmac
import html
import os
import time
import uuid
from functools import lru_cache
from pathlib import Path

import boto3
import yaml
from botocore.config import Config
from fastapi import FastAPI, Header, HTTPException, Response
from fastapi.responses import HTMLResponse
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
        "upload_page": f"{PUBLIC_BASE_URL}/c/{req.chore_id}/upload?exp={exp}&sig={sig}",
        "expires_at": exp,
    }


def verify_link(chore_id: str, exp: int, sig: str) -> dict:
    """Check a signed link and return its chore. Signature first, then expiry.
    Every /c/ endpoint goes through here, so they all fail the same way."""
    key = read_link_key()
    if key is None:
        raise HTTPException(status_code=503, detail="Links are not configured")
    if not hmac.compare_digest(sig, sign_link(chore_id, exp, key)):
        raise HTTPException(status_code=403, detail="Invalid link")
    if exp < int(time.time()):
        raise HTTPException(status_code=410, detail="This link has expired")
    for chore in load_chores()["chores"]:
        if chore["id"] == chore_id:
            return chore
    raise HTTPException(status_code=404, detail=f"No chore called '{chore_id}'")


@app.get("/c/{chore_id}")
def open_link(chore_id: str, exp: int, sig: str) -> dict:
    """What a phone opens from the email."""
    REQUESTS.labels(endpoint="link").inc()
    chore = verify_link(chore_id, exp, sig)
    return {"chore": chore, "expires_at": exp}


# ---------- Photo uploads (Fall #5) ----------
#
# The app never touches the photo. It signs a presigned POST (5 minutes,
# one exact key, images only, 10 MB max) and the phone uploads straight
# to S3. The bucket's ObjectCreated event then lands in SQS for Fall #6.
#
# Credentials: the Pod Identity association (say_when_infra app-photos.tf)
# lets boto3 fetch short-lived keys from the agent. Those keys can only
# s3:PutObject under photos/, so a signed POST can't do anything else.
#
# Sources:
# https://boto3.amazonaws.com/v1/documentation/api/latest/guide/s3-presigned-urls.html
# https://docs.aws.amazon.com/AmazonS3/latest/API/sigv4-HTTPPOSTConstructPolicy.html

PHOTO_PREFIX = "photos/"
MAX_PHOTO_BYTES = 10 * 1024 * 1024
UPLOAD_URL_TTL_SECONDS = 300
ALLOWED_PHOTO_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/heic": "heic",
    "image/webp": "webp",
}


@lru_cache(maxsize=1)
def s3_client():
    """One client per process. boto3 refreshes Pod Identity credentials on
    its own. Signing is local math: no network call to S3."""
    return boto3.client(
        "s3",
        region_name=os.environ.get("AWS_REGION", "us-east-1"),
        config=Config(signature_version="s3v4"),
    )


class UploadRequest(BaseModel):
    content_type: str


@app.post("/c/{chore_id}/upload-url")
def create_upload_url(chore_id: str, exp: int, sig: str, req: UploadRequest) -> dict:
    """Hand the phone a one-time, 5-minute permission slip for one photo."""
    REQUESTS.labels(endpoint="upload_url").inc()
    verify_link(chore_id, exp, sig)
    bucket = os.environ.get("PHOTO_BUCKET")
    if not bucket:
        raise HTTPException(status_code=503, detail="Uploads are not configured")
    ext = ALLOWED_PHOTO_TYPES.get(req.content_type)
    if ext is None:
        raise HTTPException(status_code=415, detail="Only JPEG, PNG, HEIC or WebP photos")

    # The server picks the key, so the phone can't choose where it writes.
    key = f"{PHOTO_PREFIX}{chore_id}/{uuid.uuid4()}.{ext}"
    post = s3_client().generate_presigned_post(
        Bucket=bucket,
        Key=key,
        Fields={"Content-Type": req.content_type},
        Conditions=[
            {"Content-Type": req.content_type},
            ["content-length-range", 1, MAX_PHOTO_BYTES],
        ],
        ExpiresIn=UPLOAD_URL_TTL_SECONDS,
    )
    return {
        "url": post["url"],
        "fields": post["fields"],
        "key": key,
        "expires_in": UPLOAD_URL_TTL_SECONDS,
    }


# The page is plain HTML + a few lines of JS. No framework, no CDN.
# Placeholders are replaced with str.replace, so CSS/JS braces are safe.
UPLOAD_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Say When: upload a photo</title>
<style>
  body { font-family: system-ui, sans-serif; max-width: 28rem; margin: 2rem auto; padding: 0 1rem; }
  button { font-size: 1.1rem; padding: .6rem 1.2rem; }
  #status { margin-top: 1rem; font-weight: bold; }
</style>
</head>
<body>
<h1>{{CHORE_NAME}}</h1>
<p>Snap a photo of the finished chore.</p>
<p><input id="photo" type="file" accept="image/*" capture="environment"></p>
<p><button id="send">Upload</button></p>
<p id="status"></p>
<script>
const MAX_BYTES = {{MAX_BYTES}};
const statusEl = document.getElementById("status");

document.getElementById("send").addEventListener("click", async () => {
  const file = document.getElementById("photo").files[0];
  if (!file) { statusEl.textContent = "Pick a photo first."; return; }
  if (file.size > MAX_BYTES) { statusEl.textContent = "That photo is over 10 MB."; return; }

  // 1. Ask the app for a permission slip (same signed link, /upload -> /upload-url).
  statusEl.textContent = "Getting an upload slot...";
  const slot = await fetch(location.pathname + "-url" + location.search, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content_type: file.type }),
  });
  if (!slot.ok) { statusEl.textContent = "Can't upload (" + slot.status + ")."; return; }
  const { url, fields } = await slot.json();

  // 2. Send the photo straight to S3. The file field must come last.
  const form = new FormData();
  for (const [name, value] of Object.entries(fields)) form.append(name, value);
  form.append("file", file);
  statusEl.textContent = "Uploading...";
  const sent = await fetch(url, { method: "POST", body: form });
  statusEl.textContent = sent.ok ? "Done! Photo received." : "Upload failed (" + sent.status + ").";
});
</script>
</body>
</html>
"""

UPLOAD_PAGE_HEADERS = {
    # The link's signature is in the URL: don't cache it or leak it.
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    # Only this app and S3 may be contacted from the page.
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "connect-src 'self' https://*.amazonaws.com; form-action 'none'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
}


@app.get("/c/{chore_id}/upload", response_class=HTMLResponse)
def upload_page(chore_id: str, exp: int, sig: str) -> HTMLResponse:
    """The page a phone opens to send its photo."""
    REQUESTS.labels(endpoint="upload_page").inc()
    chore = verify_link(chore_id, exp, sig)
    page = (
        UPLOAD_PAGE
        .replace("{{CHORE_NAME}}", html.escape(chore["name"]))
        .replace("{{MAX_BYTES}}", str(MAX_PHOTO_BYTES))
    )
    return HTMLResponse(page, headers=UPLOAD_PAGE_HEADERS)