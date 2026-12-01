#!/usr/bin/env python3
"""MonkeyArt web app: public pages, admin API, and Supabase-backed catalog/media."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import uuid
from functools import wraps
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

from flask import Flask, abort, jsonify, request, send_from_directory, session

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("MONKEYART_DATA_DIR", ROOT / "data")).resolve()
UPLOAD_DIR = Path(os.environ.get("MONKEYART_UPLOAD_DIR", ROOT / "uploads")).resolve()
CATALOG_PATH = DATA_DIR / "catalog.json"

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SECRET_KEY = os.environ.get("SUPABASE_SECRET_KEY", "")
SUPABASE_BUCKET = os.environ.get("SUPABASE_STORAGE_BUCKET", "artworks")
USE_SUPABASE = bool(SUPABASE_URL and SUPABASE_SECRET_KEY)
APP_ENV = os.environ.get("APP_ENV", "development").lower()
ADMIN_PASSWORD = os.environ.get("MONKEYART_ADMIN_PASSWORD", "")
SESSION_SECRET = os.environ.get("FLASK_SECRET_KEY", "")
MAX_UPLOAD_BYTES = 12 * 1024 * 1024
PASSWORD_ITERATIONS = 600_000
SESSION_TTL_SECONDS = 12 * 60 * 60

if bool(SUPABASE_URL) != bool(SUPABASE_SECRET_KEY):
    raise RuntimeError("Imposta sia SUPABASE_URL sia SUPABASE_SECRET_KEY.")
if APP_ENV == "production" and not USE_SUPABASE:
    raise RuntimeError("La produzione richiede la configurazione di Supabase.")
if not ADMIN_PASSWORD and APP_ENV != "production" and __name__ == "__main__":
    from getpass import getpass

    ADMIN_PASSWORD = getpass("Password admin (almeno 14 caratteri): ")
if not ADMIN_PASSWORD or len(ADMIN_PASSWORD) < 14:
    raise RuntimeError("Imposta MONKEYART_ADMIN_PASSWORD con almeno 14 caratteri.")
if APP_ENV == "production" and not SESSION_SECRET:
    raise RuntimeError("In produzione imposta FLASK_SECRET_KEY nei Secrets dell'host.")
if APP_ENV == "production" and not SUPABASE_URL.startswith("https://"):
    raise RuntimeError("SUPABASE_URL deve usare HTTPS in produzione.")

if not USE_SUPABASE:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

if not SESSION_SECRET:
    SESSION_SECRET = secrets.token_hex(32)

_password_salt = secrets.token_bytes(16)
_password_hash = hashlib.pbkdf2_hmac(
    "sha256", ADMIN_PASSWORD.encode("utf-8"), _password_salt, PASSWORD_ITERATIONS
)

app = Flask(__name__)
app.config.update(
    SECRET_KEY=SESSION_SECRET,
    MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES + 128 * 1024,
    PERMANENT_SESSION_LIFETIME=SESSION_TTL_SECONDS,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get(
        "MONKEYART_COOKIE_SECURE", "true" if APP_ENV == "production" else "false"
    ).lower() == "true",
)

ALLOWED_IMAGE_TYPES = {
    ".jpg": ("image/jpeg", lambda data: data.startswith(b"\xff\xd8\xff")),
    ".jpeg": ("image/jpeg", lambda data: data.startswith(b"\xff\xd8\xff")),
    ".png": ("image/png", lambda data: data.startswith(b"\x89PNG\r\n\x1a\n")),
    ".webp": ("image/webp", lambda data: len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"),
    ".gif": ("image/gif", lambda data: data.startswith((b"GIF87a", b"GIF89a"))),
}
PUBLIC_EXTENSIONS = {".html", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".ico"}


class SupabaseError(RuntimeError):
    """A safe-to-display error from the remote catalog or image store."""


def _supabase_request(
    path: str,
    method: str = "GET",
    payload: object | None = None,
    headers: dict[str, str] | None = None,
) -> bytes:
    if not USE_SUPABASE:
        raise SupabaseError("Supabase non è configurato.")
    body = payload if isinstance(payload, bytes) else (
        json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    )
    request_headers = {
        "apikey": SUPABASE_SECRET_KEY,
    }
    if SUPABASE_SECRET_KEY.startswith("eyJ"):
        request_headers["Authorization"] = f"Bearer {SUPABASE_SECRET_KEY}"
    if payload is not None and not isinstance(payload, bytes):
        request_headers["Content-Type"] = "application/json"
    if headers:
        request_headers.update(headers)
    req = Request(
        f"{SUPABASE_URL}/{path.lstrip('/')}",
        data=body,
        headers=request_headers,
        method=method,
    )
    try:
        with urlopen(req, timeout=30) as response:
            return response.read()
    except HTTPError as exc:
        logging.error("Supabase request failed with HTTP %s.", exc.code)
        raise SupabaseError(f"Archivio remoto non disponibile (HTTP {exc.code}).") from exc
    except URLError as exc:
        logging.error("Supabase connection failed: %s", exc.reason)
        raise SupabaseError("Impossibile raggiungere l'archivio remoto.") from exc


def _write_catalog(items: list[dict]) -> None:
    if USE_SUPABASE:
        _supabase_request(
            "rest/v1/site_catalog?on_conflict=id",
            method="POST",
            payload={"id": "main", "items": items},
            headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
        )
        return

    temp_path = CATALOG_PATH.with_suffix(".tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        json.dump({"items": items}, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    temp_path.replace(CATALOG_PATH)


def _read_catalog() -> list[dict]:
    if USE_SUPABASE:
        response = _supabase_request("rest/v1/site_catalog?id=eq.main&select=items")
        rows = json.loads(response or b"[]")
        if rows:
            items = rows[0].get("items", [])
            if not isinstance(items, list):
                raise SupabaseError("Il catalogo remoto ha un formato non valido.")
            return items

        seed = {"items": []}
        if CATALOG_PATH.is_file():
            with CATALOG_PATH.open("r", encoding="utf-8") as handle:
                seed = json.load(handle)
        items = seed.get("items", [])
        if not isinstance(items, list):
            raise SupabaseError("Il catalogo iniziale ha un formato non valido.")
        _write_catalog(items)
        return items

    if not CATALOG_PATH.is_file():
        return []
    with CATALOG_PATH.open("r", encoding="utf-8") as handle:
        catalog = json.load(handle)
    items = catalog.get("items", [])
    if not isinstance(items, list):
        raise SupabaseError("Il catalogo locale ha un formato non valido.")
    return items


def _is_valid_image(filename: str, content: bytes) -> bool:
    extension = Path(filename).suffix.lower()
    image_type = ALLOWED_IMAGE_TYPES.get(extension)
    return bool(content and image_type and image_type[1](content))


def _public_image_url(path: str) -> str:
    return f"{SUPABASE_URL}/storage/v1/object/public/{SUPABASE_BUCKET}/{quote(path, safe='/')}"


def _valid_catalog_image_src(src: str) -> bool:
    parsed = urlparse(src)
    if parsed.scheme or parsed.netloc:
        if not USE_SUPABASE or parsed.netloc != urlparse(SUPABASE_URL).netloc:
            return False
        prefix = f"/storage/v1/object/public/{SUPABASE_BUCKET}/"
        return parsed.path.startswith(prefix)
    return (
        bool(src)
        and not src.startswith("/")
        and Path(src).name == src
        and Path(src).suffix.lower() in PUBLIC_EXTENSIONS - {".html", ".ico"}
    )


def _clean_catalog(items: list) -> list[dict]:
    cleaned = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"La card in posizione {index + 1} non è valida.")
        kind = item.get("type") if item.get("type") in ("collezione", "aceo") else "collezione"
        section = str(item.get("section") or "").strip()
        if kind != "collezione" or section not in ("quadri", "oggetti", "decorazioni"):
            section = "" if kind != "collezione" else "quadri"
        src = str(item.get("src") or "").strip()[:2048]
        if not _valid_catalog_image_src(src):
            raise ValueError(f"Immagine non valida per la card in posizione {index + 1}.")
        cleaned.append(
            {
                "id": str(item.get("id") or uuid.uuid4())[:120],
                "type": kind,
                "section": section,
                "title": str(item.get("title") or "Senza titolo").strip()[:120],
                "price": str(item.get("price") or "").strip()[:60],
                "note": str(item.get("note") or "").strip()[:160],
                "caption": str(item.get("caption") or "").strip()[:400],
                "src": src,
                "available": bool(item.get("available", True)),
                "featured": False,
                "hero": bool(item.get("hero", False)),
                "order": index + 1,
            }
        )
    hero_indexes = [index for index, item in enumerate(cleaned) if item["hero"]]
    if len(hero_indexes) > 1:
        keep = hero_indexes[-1]
        for index, item in enumerate(cleaned):
            item["hero"] = index == keep
    return cleaned


def _admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("admin_authenticated"):
            return jsonify({"error": "non autorizzato"}), 401
        origin = request.headers.get("Origin")
        if origin and urlparse(origin).netloc != request.host:
            return jsonify({"error": "origine non consentita"}), 403
        return view(*args, **kwargs)

    return wrapped


@app.after_request
def add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.errorhandler(413)
def upload_too_large(_error):
    return jsonify({"error": "file troppo grande (massimo 12 MB)"}), 413


@app.get("/")
@app.get("/monkeyart.html")
def public_home():
    return send_from_directory(ROOT, "monkeyart.html")


@app.get("/admin")
@app.get("/pannello")
def admin_page():
    return send_from_directory(ROOT, "admin.html")


@app.get("/api/catalog")
def get_catalog():
    try:
        return jsonify({"items": _read_catalog()})
    except (SupabaseError, OSError, json.JSONDecodeError) as exc:
        app.logger.exception("Unable to read catalog.")
        return jsonify({"error": str(exc)}), 503


@app.get("/api/me")
def get_session():
    return jsonify({"ok": bool(session.get("admin_authenticated"))})


@app.post("/api/login")
def login():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "json non valido"}), 400
    submitted = str(payload.get("password", ""))
    submitted_hash = hashlib.pbkdf2_hmac(
        "sha256", submitted.encode("utf-8"), _password_salt, PASSWORD_ITERATIONS
    )
    if not hmac.compare_digest(submitted_hash, _password_hash):
        time.sleep(0.4)
        return jsonify({"error": "password errata"}), 401
    session.clear()
    session.permanent = True
    session["admin_authenticated"] = True
    return jsonify({"ok": True})


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})


@app.put("/api/catalog")
@_admin_required
def save_catalog():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return jsonify({"error": "manca items"}), 400
    try:
        items = _clean_catalog(payload["items"])
        _write_catalog(items)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except (SupabaseError, OSError) as exc:
        app.logger.exception("Unable to save catalog.")
        return jsonify({"error": str(exc)}), 503
    return jsonify({"ok": True, "items": items})


@app.post("/api/upload")
@_admin_required
def upload_image():
    image = request.files.get("file")
    if image is None or not image.filename:
        return jsonify({"error": "nessun file"}), 400
    extension = Path(image.filename).suffix.lower()
    image_type = ALLOWED_IMAGE_TYPES.get(extension)
    if image_type is None:
        return jsonify({"error": "usa JPG, PNG, WEBP o GIF"}), 400
    content = image.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        return jsonify({"error": "file troppo grande (massimo 12 MB)"}), 413
    if not _is_valid_image(image.filename, content):
        return jsonify({"error": "il file non sembra un'immagine valida"}), 400

    if USE_SUPABASE:
        object_path = f"artworks/{uuid.uuid4().hex}{extension}"
        try:
            _supabase_request(
                f"storage/v1/object/{quote(SUPABASE_BUCKET, safe='')}/{quote(object_path, safe='/')}",
                method="POST",
                payload=content,
                headers={
                    "Content-Type": image_type[0],
                    "x-upsert": "false",
                    "cache-control": "31536000",
                },
            )
        except SupabaseError as exc:
            app.logger.exception("Unable to upload image.")
            return jsonify({"error": str(exc)}), 503
        return jsonify({"src": _public_image_url(object_path)})

    filename = f"{int(time.time())}-{uuid.uuid4().hex[:12]}{extension}"
    try:
        (UPLOAD_DIR / filename).write_bytes(content)
    except OSError as exc:
        app.logger.exception("Unable to save local image.")
        return jsonify({"error": "impossibile salvare l'immagine"}), 500
    return jsonify({"src": f"uploads/{filename}"})


@app.get("/uploads/<path:filename>")
def local_upload(filename):
    if USE_SUPABASE:
        abort(404)
    if Path(filename).suffix.lower() not in ALLOWED_IMAGE_TYPES:
        abort(404)
    return send_from_directory(UPLOAD_DIR, filename)


@app.get("/healthz")
def health_check():
    return jsonify({"ok": True})


@app.get("/<path:filename>")
def static_asset(filename):
    if filename.endswith(".html") and Path(filename).name == "admin.html":
        return send_from_directory(ROOT, "admin.html")
    if Path(filename).suffix.lower() not in PUBLIC_EXTENSIONS:
        abort(404)
    return send_from_directory(ROOT, filename)


if __name__ == "__main__":
    from waitress import serve

    host = os.environ.get("MONKEYART_HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", os.environ.get("MONKEYART_PORT", "8787")))
    serve(app, host=host, port=port)
