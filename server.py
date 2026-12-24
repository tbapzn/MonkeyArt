#!/usr/bin/env python3
"""MonkeyArt: admin API with Cloudflare R2-backed catalog and images."""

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
from urllib.parse import quote, urlparse

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from flask import Flask, abort, jsonify, request, send_from_directory, session

from image_processing import ImageProcessingError, optimize_image

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("MONKEYART_DATA_DIR", ROOT / "data")).resolve()
UPLOAD_DIR = Path(os.environ.get("MONKEYART_UPLOAD_DIR", ROOT / "uploads")).resolve()
CATALOG_PATH = DATA_DIR / "catalog.json"
CATALOG_KEY = "catalog/site_catalog.json"
DEFAULT_ABOUT_TEXT = ""
MAX_ABOUT_LENGTH = 10_000
CATALOG_SECTIONS = {
    "quadri",
    "disegni",
    "tele",
    "mini-tele",
    "altre-opere",
    "pacchetti",
}
MAX_PACKAGE_WORKS = 24
LEGACY_SECTIONS = {
    "oggetti": "altre-opere",
    "decorazioni": "altre-opere",
    "personalizzazioni": "altre-opere",
    "pirografia": "altre-opere",
    "incisioni-vetro": "altre-opere",
}

APP_ENV = os.environ.get("APP_ENV", "development").lower()
ADMIN_PASSWORD = os.environ.get("MONKEYART_ADMIN_PASSWORD", "")
SESSION_SECRET = os.environ.get("FLASK_SECRET_KEY", "")
MAX_UPLOAD_BYTES = 12 * 1024 * 1024
PASSWORD_ITERATIONS = 600_000
SESSION_TTL_SECONDS = 12 * 60 * 60

R2_ENDPOINT = os.environ.get("R2_ENDPOINT", "").rstrip("/")
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "")
R2_BUCKET = os.environ.get("R2_BUCKET", "artwork")
R2_PUBLIC_BASE_URL = os.environ.get("R2_PUBLIC_BASE_URL", "").rstrip("/")
_r2_settings = (R2_ENDPOINT, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_PUBLIC_BASE_URL)
if any(_r2_settings) and not all(_r2_settings):
    raise RuntimeError(
        "Imposta R2_ENDPOINT, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY e R2_PUBLIC_BASE_URL."
    )
USE_R2 = all(_r2_settings)

if APP_ENV == "production" and not USE_R2:
    raise RuntimeError("In produzione configura Cloudflare R2 per catalogo e immagini.")
if not ADMIN_PASSWORD and APP_ENV != "production" and __name__ == "__main__":
    from getpass import getpass

    ADMIN_PASSWORD = getpass("Password admin (almeno 14 caratteri): ")
if not ADMIN_PASSWORD or len(ADMIN_PASSWORD) < 14:
    raise RuntimeError("Imposta MONKEYART_ADMIN_PASSWORD con almeno 14 caratteri.")
if APP_ENV == "production" and not SESSION_SECRET:
    raise RuntimeError("In produzione imposta FLASK_SECRET_KEY nei Secrets dell'host.")
if USE_R2:
    endpoint = urlparse(R2_ENDPOINT)
    public_url = urlparse(R2_PUBLIC_BASE_URL)
    if endpoint.scheme != "https" or not endpoint.hostname or not endpoint.hostname.endswith(".r2.cloudflarestorage.com"):
        raise RuntimeError("R2_ENDPOINT deve essere l'endpoint S3 HTTPS del tuo account Cloudflare.")
    if public_url.scheme != "https" or not public_url.hostname:
        raise RuntimeError("R2_PUBLIC_BASE_URL deve essere un URL pubblico HTTPS (r2.dev o dominio personalizzato).")
else:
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

r2 = None
if USE_R2:
    r2 = boto3.client(
        "s3",
        endpoint_url=R2_ENDPOINT,
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        region_name="auto",
        config=Config(signature_version="s3v4", retries={"max_attempts": 3}),
    )

ALLOWED_IMAGE_TYPES = {
    ".jpg": ("image/jpeg", lambda data: data.startswith(b"\xff\xd8\xff")),
    ".jpeg": ("image/jpeg", lambda data: data.startswith(b"\xff\xd8\xff")),
    ".png": ("image/png", lambda data: data.startswith(b"\x89PNG\r\n\x1a\n")),
    ".webp": ("image/webp", lambda data: len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"),
    ".gif": ("image/gif", lambda data: data.startswith((b"GIF87a", b"GIF89a"))),
}
PUBLIC_EXTENSIONS = {".html", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".ico"}


def _read_catalog_document() -> dict:
    if USE_R2:
        try:
            response = r2.get_object(Bucket=R2_BUCKET, Key=CATALOG_KEY)
        except ClientError as exc:
            error = exc.response.get("Error", {})
            if error.get("Code") in {"NoSuchKey", "404", "NotFound"}:
                return {"items": [], "about": DEFAULT_ABOUT_TEXT, "heroBackground": ""}
            app.logger.exception("Unable to read catalog from R2.")
            raise RuntimeError("Catalogo Cloudflare non disponibile.") from exc
        try:
            catalog = json.loads(response["Body"].read())
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RuntimeError("Il catalogo R2 ha un formato non valido.") from exc
    else:
        if not CATALOG_PATH.is_file():
            return {"items": [], "about": DEFAULT_ABOUT_TEXT, "heroBackground": ""}
        with CATALOG_PATH.open("r", encoding="utf-8") as handle:
            catalog = json.load(handle)
    items = catalog.get("items", []) if isinstance(catalog, dict) else None
    if not isinstance(items, list):
        raise RuntimeError("Il catalogo ha un formato non valido.")
    about = catalog.get("about", DEFAULT_ABOUT_TEXT) if isinstance(catalog, dict) else DEFAULT_ABOUT_TEXT
    if not isinstance(about, str):
        raise RuntimeError("Il testo della biografia ha un formato non valido.")
    hero_background = catalog.get("heroBackground", "") if isinstance(catalog, dict) else ""
    if hero_background != "logo":
        hero_background = ""
    return {"items": items, "about": about[:MAX_ABOUT_LENGTH], "heroBackground": hero_background}


def _read_catalog() -> list[dict]:
    return _read_catalog_document()["items"]


def _write_catalog(items: list[dict], about: str, hero_background: str = "") -> None:
    body = json.dumps(
        {"items": items, "about": about, "heroBackground": "logo" if hero_background == "logo" else ""},
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")
    if USE_R2:
        r2.put_object(
            Bucket=R2_BUCKET,
            Key=CATALOG_KEY,
            Body=body,
            ContentType="application/json; charset=utf-8",
            CacheControl="no-cache, no-store, must-revalidate",
        )
        return
    temp_path = CATALOG_PATH.with_suffix(".tmp")
    with temp_path.open("wb") as handle:
        handle.write(body + b"\n")
    temp_path.replace(CATALOG_PATH)


def _is_valid_image(filename: str, content: bytes) -> bool:
    image_type = ALLOWED_IMAGE_TYPES.get(Path(filename).suffix.lower())
    return bool(content and image_type and image_type[1](content))


def _r2_public_url(key: str) -> str:
    return f"{R2_PUBLIC_BASE_URL}/{quote(key, safe='/')}"


def _valid_catalog_image_src(src: str) -> bool:
    parsed = urlparse(src)
    if parsed.scheme or parsed.netloc:
        # Public image URLs (including existing URLs during migration) must be HTTPS.
        return parsed.scheme == "https" and bool(parsed.netloc) and not parsed.username and not parsed.password
    if not src or src.startswith("/") or "\\" in src:
        return False
    parts = Path(src).parts
    if len(parts) == 1:
        return Path(src).name == src and Path(src).suffix.lower() in PUBLIC_EXTENSIONS - {".html", ".ico"}
    return (
        len(parts) == 2
        and parts[0] == "uploads"
        and parts[1] not in {"", ".", ".."}
        and Path(parts[1]).suffix.lower() in ALLOWED_IMAGE_TYPES
    )


def _clean_catalog(items: list) -> list[dict]:
    cleaned = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"La card in posizione {index + 1} non è valida.")
        kind = item.get("type") if item.get("type") in ("collezione", "aceo", "pacchetto") else "collezione"
        section = str(item.get("section") or "").strip()
        section = LEGACY_SECTIONS.get(section, section)
        if kind == "aceo":
            section = ""
        elif kind == "pacchetto":
            section = "pacchetti"
        elif section not in CATALOG_SECTIONS or section == "pacchetti":
            section = "quadri"
        src = str(item.get("src") or "").strip()[:2048]
        if not _valid_catalog_image_src(src):
            raise ValueError(f"Immagine non valida per la card in posizione {index + 1}.")
        works = []
        if kind == "pacchetto":
            raw_works = item.get("works") if isinstance(item.get("works"), list) else []
            if len(raw_works) > MAX_PACKAGE_WORKS:
                raise ValueError(f"Il pacchetto in posizione {index + 1} ha troppe opere.")
            for work_index, work in enumerate(raw_works):
                if not isinstance(work, dict):
                    raise ValueError(f"Opera non valida nel pacchetto in posizione {index + 1}.")
                work_src = str(work.get("src") or "").strip()[:2048]
                if not _valid_catalog_image_src(work_src):
                    raise ValueError(
                        f"Immagine non valida nell'opera {work_index + 1} del pacchetto in posizione {index + 1}."
                    )
                works.append(
                    {
                        "id": str(work.get("id") or uuid.uuid4())[:120],
                        "title": str(work.get("title") or "Senza titolo").strip()[:120],
                        "note": str(work.get("note") or "").strip()[:160],
                        "src": work_src,
                    }
                )
            if not works:
                raise ValueError(f"Il pacchetto in posizione {index + 1} deve contenere almeno un'opera.")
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
                "works": works,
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


@app.get("/biografia")
@app.get("/chi-sono")
def about_page():
    return send_from_directory(ROOT, "biografia.html")


@app.get("/admin")
@app.get("/pannello")
def admin_page():
    return send_from_directory(ROOT, "admin.html")


@app.get("/api/catalog")
def get_catalog():
    try:
        catalog = _read_catalog_document()
        return jsonify({"items": catalog["items"], "heroBackground": catalog["heroBackground"]})
    except (RuntimeError, OSError, json.JSONDecodeError) as exc:
        app.logger.exception("Unable to read catalog.")
        return jsonify({"error": str(exc)}), 503


@app.get("/api/about")
def get_about():
    try:
        return jsonify({"text": _read_catalog_document()["about"]})
    except (RuntimeError, OSError, json.JSONDecodeError) as exc:
        app.logger.exception("Unable to read the about text.")
        return jsonify({"error": str(exc)}), 503


@app.put("/api/about")
@_admin_required
def save_about():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
        return jsonify({"error": "manca il testo"}), 400
    if len(payload["text"]) > MAX_ABOUT_LENGTH:
        return jsonify({"error": f"il testo non può superare {MAX_ABOUT_LENGTH} caratteri"}), 400
    text = payload["text"].strip()
    try:
        catalog = _read_catalog_document()
        _write_catalog(catalog["items"], text, catalog["heroBackground"])
    except Exception:
        app.logger.exception("Unable to save the about text.")
        return jsonify({"error": "impossibile salvare il testo su Cloudflare"}), 503
    return jsonify({"ok": True, "text": text})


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
        catalog = _read_catalog_document()
        hero_background = payload.get("heroBackground", catalog["heroBackground"])
        if hero_background != "logo":
            hero_background = ""
        if hero_background == "logo":
            for item in items:
                item["hero"] = False
        _write_catalog(items, catalog["about"], hero_background)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        app.logger.exception("Unable to save catalog to R2.")
        return jsonify({"error": "impossibile salvare il catalogo su Cloudflare"}), 503
    return jsonify({"ok": True, "items": items, "heroBackground": hero_background})


@app.post("/api/upload")
@_admin_required
def upload_image():
    image = request.files.get("file")
    if image is None or not image.filename:
        return jsonify({"error": "nessun file"}), 400
    if Path(image.filename).suffix.lower() not in ALLOWED_IMAGE_TYPES:
        return jsonify({"error": "usa JPG, PNG, WEBP o GIF"}), 400
    content = image.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        return jsonify({"error": "file troppo grande (massimo 12 MB)"}), 413
    if not _is_valid_image(image.filename, content):
        return jsonify({"error": "il file non sembra un'immagine valida"}), 400
    try:
        content, extension, content_type = optimize_image(image.filename, content)
    except ImageProcessingError as exc:
        return jsonify({"error": str(exc)}), 400

    key = f"artworks/{uuid.uuid4().hex}{extension}"
    if USE_R2:
        try:
            r2.put_object(
                Bucket=R2_BUCKET,
                Key=key,
                Body=content,
                ContentType=content_type,
                CacheControl="public, max-age=31536000, immutable",
            )
        except Exception:
            app.logger.exception("Unable to upload image to Cloudflare R2.")
            return jsonify({"error": "impossibile caricare l'immagine su Cloudflare"}), 503
        src = _r2_public_url(key)
    else:
        filename = f"{int(time.time())}-{uuid.uuid4().hex[:12]}{extension}"
        try:
            (UPLOAD_DIR / filename).write_bytes(content)
        except OSError:
            app.logger.exception("Unable to save local image.")
            return jsonify({"error": "impossibile salvare l'immagine"}), 500
        src = f"uploads/{filename}"
    return jsonify({"src": src, "format": extension.lstrip("."), "size": len(content)})


@app.get("/uploads/<path:filename>")
def local_upload(filename):
    if USE_R2 or Path(filename).suffix.lower() not in ALLOWED_IMAGE_TYPES:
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

    port = int(os.environ.get("PORT", os.environ.get("MONKEYART_PORT", "8787")))
    print(f"MonkeyArt server listening on 0.0.0.0:{port}", flush=True)
    serve(app, host="0.0.0.0", port=port)
