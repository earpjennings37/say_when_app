from fastapi.testclient import TestClient

from app.main import app, load_chores

client = TestClient(app)


def test_healthz():
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_chores_file_has_ten_valid_chores():
    data = load_chores()
    chores = data["chores"]
    assert data["season"] == "fall"
    assert len(chores) == 10
    assert len({c["id"] for c in chores}) == 10, "chore ids must be unique"
    for c in chores:
        assert c["expect"], f"{c['id']} needs at least one expected label"
        assert 0 < c["min_confidence"] <= 100


def test_get_one_chore():
    r = client.get("/chores/rake-leaves")
    assert r.status_code == 200
    assert "Rake" in r.json()["expect"]


def test_unknown_chore_is_404():
    assert client.get("/chores/shovel-snow").status_code == 404


def test_metrics_counts_requests():
    client.get("/healthz")
    body = client.get("/metrics").text
    assert 'cleanup_http_requests_total{endpoint="healthz"}' in body

# ---------- /admin/status (Fall #3) ----------

def test_admin_not_configured_is_503(monkeypatch, tmp_path):
    monkeypatch.setenv("ADMIN_TOKEN_FILE", str(tmp_path / "missing"))
    assert client.get("/admin/status").status_code == 503


def test_admin_wrong_or_missing_token_is_401(monkeypatch, tmp_path):
    token_file = tmp_path / "admin_token"
    token_file.write_text("s3cret\n")
    monkeypatch.setenv("ADMIN_TOKEN_FILE", str(token_file))
    assert client.get("/admin/status").status_code == 401
    assert client.get("/admin/status", headers={"X-Admin-Token": "nope"}).status_code == 401


def test_admin_right_token_is_200(monkeypatch, tmp_path):
    token_file = tmp_path / "admin_token"
    token_file.write_text("s3cret\n")
    monkeypatch.setenv("ADMIN_TOKEN_FILE", str(token_file))
    r = client.get("/admin/status", headers={"X-Admin-Token": "s3cret"})
    assert r.status_code == 200
    assert r.json()["admin"] is True
    assert "s3cret" not in r.text  # never echo the secret


def test_admin_token_rotation_needs_no_restart(monkeypatch, tmp_path):
    token_file = tmp_path / "admin_token"
    monkeypatch.setenv("ADMIN_TOKEN_FILE", str(token_file))
    token_file.write_text("one")
    assert client.get("/admin/status", headers={"X-Admin-Token": "one"}).status_code == 200
    token_file.write_text("two")  # simulate the kubelet refreshing the Secret
    assert client.get("/admin/status", headers={"X-Admin-Token": "one"}).status_code == 401
    assert client.get("/admin/status", headers={"X-Admin-Token": "two"}).status_code == 200

# ---------- Signed chore links (Fall #4) ----------
import time

from app.main import sign_link


def _secrets(monkeypatch, tmp_path, token="adm1n", key="k3y"):
    (tmp_path / "admin_token").write_text(token)
    (tmp_path / "link_signing_key").write_text(key)
    monkeypatch.setenv("ADMIN_TOKEN_FILE", str(tmp_path / "admin_token"))
    monkeypatch.setenv("LINK_KEY_FILE", str(tmp_path / "link_signing_key"))


def test_link_not_configured_is_503(monkeypatch, tmp_path):
    monkeypatch.setenv("LINK_KEY_FILE", str(tmp_path / "missing"))
    assert client.get("/c/rake-leaves?exp=9999999999&sig=x").status_code == 503


def test_minting_requires_admin(monkeypatch, tmp_path):
    _secrets(monkeypatch, tmp_path)
    r = client.post("/admin/links", json={"chore_id": "rake-leaves"})
    assert r.status_code == 401


def test_minted_link_opens_the_chore(monkeypatch, tmp_path):
    _secrets(monkeypatch, tmp_path)
    r = client.post("/admin/links", json={"chore_id": "rake-leaves"},
                    headers={"X-Admin-Token": "adm1n"})
    assert r.status_code == 200
    path = r.json()["url"].split("cleanup.im-your-huckleberry.com", 1)[1]
    opened = client.get(path)
    assert opened.status_code == 200
    assert opened.json()["chore"]["id"] == "rake-leaves"


def test_tampered_link_is_403(monkeypatch, tmp_path):
    _secrets(monkeypatch, tmp_path)
    exp = int(time.time()) + 600
    sig = sign_link("rake-leaves", exp, "k3y")
    assert client.get(f"/c/last-mow?exp={exp}&sig={sig}").status_code == 403       # other chore
    assert client.get(f"/c/rake-leaves?exp={exp + 99999}&sig={sig}").status_code == 403  # longer expiry


def test_expired_link_is_410(monkeypatch, tmp_path):
    _secrets(monkeypatch, tmp_path)
    exp = int(time.time()) - 60
    sig = sign_link("rake-leaves", exp, "k3y")
    assert client.get(f"/c/rake-leaves?exp={exp}&sig={sig}").status_code == 410


def test_minting_unknown_chore_is_404(monkeypatch, tmp_path):
    _secrets(monkeypatch, tmp_path)
    r = client.post("/admin/links", json={"chore_id": "shovel-snow"},
                    headers={"X-Admin-Token": "adm1n"})
    assert r.status_code == 404


# ---------- Photo uploads (Fall #5) ----------
import base64
import json

import pytest

from app.main import MAX_PHOTO_BYTES, s3_client


@pytest.fixture
def fake_aws(monkeypatch):
    """Fake keys are enough: signing a presigned POST never calls AWS."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("PHOTO_BUCKET", "say-when-test-photos")
    s3_client.cache_clear()
    yield
    s3_client.cache_clear()


def _signed(chore_id="rake-leaves", key="k3y"):
    exp = int(time.time()) + 600
    return f"exp={exp}&sig={sign_link(chore_id, exp, key)}"


def test_upload_page_needs_a_valid_link(monkeypatch, tmp_path):
    _secrets(monkeypatch, tmp_path)
    assert client.get("/c/rake-leaves/upload?exp=9999999999&sig=nope").status_code == 403
    r = client.get(f"/c/rake-leaves/upload?{_signed()}")
    assert r.status_code == 200
    assert "Rake leaves" in r.text
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["cache-control"] == "no-store"


def test_upload_url_not_configured_is_503(monkeypatch, tmp_path):
    _secrets(monkeypatch, tmp_path)
    monkeypatch.delenv("PHOTO_BUCKET", raising=False)
    r = client.post(f"/c/rake-leaves/upload-url?{_signed()}", json={"content_type": "image/jpeg"})
    assert r.status_code == 503


def test_upload_url_needs_a_valid_link(monkeypatch, tmp_path, fake_aws):
    _secrets(monkeypatch, tmp_path)
    r = client.post(f"/c/last-mow/upload-url?{_signed('rake-leaves')}",
                    json={"content_type": "image/jpeg"})
    assert r.status_code == 403  # signature was for another chore


def test_upload_url_rejects_non_images(monkeypatch, tmp_path, fake_aws):
    _secrets(monkeypatch, tmp_path)
    r = client.post(f"/c/rake-leaves/upload-url?{_signed()}", json={"content_type": "text/html"})
    assert r.status_code == 415


def test_upload_url_is_locked_down(monkeypatch, tmp_path, fake_aws):
    _secrets(monkeypatch, tmp_path)
    r = client.post(f"/c/rake-leaves/upload-url?{_signed()}", json={"content_type": "image/jpeg"})
    assert r.status_code == 200
    body = r.json()
    assert "say-when-test-photos" in body["url"]
    assert body["key"].startswith("photos/rake-leaves/") and body["key"].endswith(".jpg")
    assert body["fields"]["key"] == body["key"]

    # Decode the signed policy S3 will enforce and check every rule is in it.
    policy = json.loads(base64.b64decode(body["fields"]["policy"]))
    conditions = policy["conditions"]
    assert {"key": body["key"]} in conditions              # exact key, not a prefix
    assert {"Content-Type": "image/jpeg"} in conditions    # images only
    assert ["content-length-range", 1, MAX_PHOTO_BYTES] in conditions  # 10 MB max