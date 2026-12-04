#!/usr/bin/env python3
"""One-time migration of the MonkeyArt catalog and Supabase images to R2.

Run before removing Supabase environment variables:
  python migrate_supabase_to_r2.py

Required variables: SUPABASE_URL, SUPABASE_SECRET_KEY, R2_ENDPOINT,
R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET, R2_PUBLIC_BASE_URL.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlparse
from urllib.request import Request, urlopen

import boto3
from botocore.config import Config

from image_processing import optimize_image

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SECRET_KEY = os.environ.get("SUPABASE_SECRET_KEY", "")
SUPABASE_BUCKET = os.environ.get("SUPABASE_STORAGE_BUCKET", "artworks")
R2_ENDPOINT = os.environ.get("R2_ENDPOINT", "").rstrip("/")
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "")
R2_BUCKET = os.environ.get("R2_BUCKET", "artwork")
R2_PUBLIC_BASE_URL = os.environ.get("R2_PUBLIC_BASE_URL", "").rstrip("/")
CATALOG_KEY = "catalog/site_catalog.json"


def fail(message: str) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(1)


def supabase_get(path: str) -> bytes:
    headers = {"apikey": SUPABASE_SECRET_KEY}
    if SUPABASE_SECRET_KEY.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {SUPABASE_SECRET_KEY}"
    req = Request(f"{SUPABASE_URL}/{path.lstrip('/')}", headers=headers)
    try:
        with urlopen(req, timeout=60) as response:
            return response.read()
    except (HTTPError, URLError) as exc:
        fail(f"Errore leggendo Supabase: {exc}")


def main() -> None:
    if not all((SUPABASE_URL, SUPABASE_SECRET_KEY, R2_ENDPOINT, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_PUBLIC_BASE_URL)):
        fail("Mancano variabili Supabase o R2 richieste; controlla la documentazione nel README.")
    client = boto3.client(
        "s3",
        endpoint_url=R2_ENDPOINT,
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        region_name="auto",
        config=Config(signature_version="s3v4", retries={"max_attempts": 3}),
    )
    catalog_path = "rest/v1/site_catalog?id=eq.main&select=items"
    rows = json.loads(supabase_get(catalog_path) or b"[]")
    if not rows:
        fail("Nessun catalogo trovato nella tabella site_catalog di Supabase. Non è stato scritto nulla su R2.")
    items = rows[0].get("items")
    if not isinstance(items, list):
        fail("La colonna items del catalogo Supabase non è una lista valida.")

    supa_host = urlparse(SUPABASE_URL).netloc
    storage_prefix = f"/storage/v1/object/public/{SUPABASE_BUCKET}/"
    migrated = 0
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            fail(f"Elemento catalogo non valido alla posizione {index + 1}.")
        src = str(item.get("src") or "")
        parsed = urlparse(src)
        if parsed.scheme != "https" or parsed.netloc != supa_host or not parsed.path.startswith(storage_prefix):
            # Keep static/local images and images already hosted elsewhere.
            continue
        filename = Path(unquote(parsed.path)).name
        if not filename:
            fail(f"URL immagine non valido alla posizione {index + 1}.")
        image_url = f"{SUPABASE_URL}{parsed.path}"
        try:
            with urlopen(Request(image_url, headers={"apikey": SUPABASE_SECRET_KEY}), timeout=60) as response:
                raw = response.read(12 * 1024 * 1024 + 1)
        except (HTTPError, URLError) as exc:
            fail(f"Impossibile scaricare l'immagine {index + 1} da Supabase: {exc}")
        if len(raw) > 12 * 1024 * 1024:
            fail(f"L'immagine {index + 1} supera il limite di 12 MB; migrazione interrotta.")
        try:
            optimized, extension, content_type = optimize_image(filename, raw)
        except ValueError as exc:
            fail(f"Immagine {index + 1} non valida: {exc}")
        key = f"artworks/{uuid.uuid4().hex}{extension}"
        client.put_object(
            Bucket=R2_BUCKET,
            Key=key,
            Body=optimized,
            ContentType=content_type,
            CacheControl="public, max-age=31536000, immutable",
        )
        item["src"] = f"{R2_PUBLIC_BASE_URL}/{quote(key, safe='/')}"
        migrated += 1
        print(f"Migrata immagine {index + 1}/{len(items)}")

    # Publish catalog only after all referenced Supabase objects were copied.
    client.put_object(
        Bucket=R2_BUCKET,
        Key=CATALOG_KEY,
        Body=json.dumps({"items": items}, ensure_ascii=False, indent=2).encode("utf-8"),
        ContentType="application/json; charset=utf-8",
        CacheControl="no-cache, no-store, must-revalidate",
    )
    print(f"Migrazione completata: {len(items)} opere nel catalogo, {migrated} immagini trasferite.")
    print(f"Catalogo scritto in R2: {CATALOG_KEY}")
    print("Verifica il sito e il pannello admin prima di rimuovere i Secrets Supabase.")


if __name__ == "__main__":
    main()
