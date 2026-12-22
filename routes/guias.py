"""
«Guías de video»: the build guides (PDF) of the «Felicidades, construiste»
reels, for the whole team, from the day a guide is written, before its reel
goes out.

- GET /guias   (Google auth, everyone on the team)
  The catalog plus short-lived links to open or download each PDF, the cover
  and a light copy of the reel.
- GET /guias/videos   (Google auth, everyone on the team)
  Every reel, with or without a guide: status, FB/IG/YouTube post times, FB
  views and follows, its guide, the profit audit and notes (what Jared's
  «IMPAG Reels» Google Sheet showed until 2026-12-22), plus a signed cover.
  Its manifest is `guias/videos.json`, written by the same script.

Nothing here writes. The catalog is a JSON manifest in R2
(`guias/manifest.json`, private bucket) that Jared's machine writes with
impag-videos/tools/guias_admin.py every time the videos sheet is updated
(tools/videos_sheet.py), next to the files it points at (`guias/<key>/…`,
content-addressed, never overwritten). The source of truth stays in
impag-videos (videos-registro.json, the episodes' guia/ folders) and in the
storefront's src/lib/planos.ts (which guides are on sale).
"""

import json
import logging
import re
import unicodedata

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException

from auth import verify_google_token
from config import r2_bucket_name
from services.r2_storage import get_r2_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/guias", tags=["guias"])

MANIFEST_KEY = "guias/manifest.json"
VIDEOS_KEY = "guias/videos.json"
# Long enough for a page left open through the day; the admin reloads the list
# when it comes back to a tab older than an hour.
LINK_SECONDS = 12 * 3600
STATUSES = {"a_la_venta", "en_revision"}


def _read_manifest(key: str = MANIFEST_KEY) -> dict | None:
    """The manifest, or None when nothing has been synced yet."""
    try:
        obj = get_r2_client().get_object(Bucket=r2_bucket_name, Key=key)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise
    return json.loads(obj["Body"].read())


def _safe_key(key) -> str | None:
    """Only objects under guias/ are ever signed, whatever the manifest says."""
    if isinstance(key, str) and key.startswith("guias/") and ".." not in key:
        return key
    return None


def _ascii_name(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    plain = re.sub(r"[^A-Za-z0-9 ._-]+", "", plain).strip()
    return plain or "guia"


def _sign(key: str, content_type: str, download_name: str | None = None) -> str:
    params = {"Bucket": r2_bucket_name, "Key": key, "ResponseContentType": content_type}
    if download_name:
        params["ResponseContentDisposition"] = (
            f'attachment; filename="{_ascii_name(download_name)}"'
        )
    else:
        params["ResponseContentDisposition"] = "inline"
    return get_r2_client().generate_presigned_url(
        "get_object", Params=params, ExpiresIn=LINK_SECONDS
    )


def _str(v) -> str | None:
    return v.strip() if isinstance(v, str) and v.strip() else None


def _int(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _guide_view(g: dict) -> dict | None:
    """One manifest entry as the admin shows it; None when it is unusable."""
    key, title = _str(g.get("key")), _str(g.get("title"))
    if not key or not title:
        return None
    files = []
    for f in g.get("files") or []:
        if not isinstance(f, dict):
            continue
        fkey = _safe_key(f.get("key"))
        label = _str(f.get("label")) or "Guía"
        if not fkey:
            continue
        files.append(
            {
                "kind": _str(f.get("kind")) or "guia",
                "label": label,
                "pages": _int(f.get("pages")),
                "bytes": _int(f.get("bytes")),
                "url": _sign(fkey, "application/pdf"),
                "download_url": _sign(
                    fkey, "application/pdf", f"{title} - {label}.pdf"
                ),
            }
        )
    if not files:
        return None
    videos = [
        {
            "title": _str(v.get("title")) or title,
            "folder": _str(v.get("folder")),
            "status": _str(v.get("status")),
            "fb_at": _str(v.get("fb_at")),
            "page_url": _str(v.get("page_url")),
        }
        for v in g.get("videos") or []
        if isinstance(v, dict)
    ]
    cover, video = _safe_key(g.get("cover_key")), _safe_key(g.get("video_key"))
    status = g.get("status") if g.get("status") in STATUSES else "en_revision"
    return {
        "key": key,
        "title": title,
        "subtitle": _str(g.get("subtitle")),
        "bullets": [
            b for b in (g.get("bullets") or []) if isinstance(b, str) and b.strip()
        ],
        "status": status,
        "price": _int(g.get("price")),
        "pages": _int(g.get("pages")),
        "buy_url": _str(g.get("buy_url")) if status == "a_la_venta" else None,
        "page_url": _str(g.get("page_url")),
        "videos": videos,
        "files": files,
        "cover_url": _sign(cover, "image/jpeg") if cover else None,
        "video_url": _sign(video, "video/mp4") if video else None,
        "first_seen": _str(g.get("first_seen")),
        "updated_at": _str(g.get("updated_at")),
    }


@router.get("")
def list_guias(user=Depends(verify_google_token)):
    """Every guide with links that work for LINK_SECONDS."""
    try:
        manifest = _read_manifest()
    except (ClientError, BotoCoreError, ValueError) as e:
        logger.exception("guias manifest read failed")
        raise HTTPException(
            status_code=502,
            detail="No se pudo leer la lista de guías. Intenta de nuevo.",
        ) from e
    if not manifest:
        return {
            "success": True,
            "data": {"synced_at": None, "link_seconds": LINK_SECONDS, "guides": []},
        }
    guides = []
    for g in manifest.get("guides") or []:
        if not isinstance(g, dict):
            continue
        try:
            view = _guide_view(g)
        except (ClientError, BotoCoreError):
            logger.exception("guias: could not sign %s", g.get("key"))
            view = None
        if view:
            guides.append(view)
    return {
        "success": True,
        "data": {
            "synced_at": _str(manifest.get("updated_at")),
            "link_seconds": LINK_SECONDS,
            "guides": guides,
        },
    }


def _video_view(v: dict) -> dict | None:
    """One row of guias/videos.json as the admin shows it; None when it has no title."""
    title = _str(v.get("title"))
    if not title:
        return None
    g = v.get("guide") if isinstance(v.get("guide"), dict) else None
    guide = None
    if g and _str(g.get("title")):
        guide = {
            "title": _str(g.get("title")),
            "price": _int(g.get("price")),
            "buy_url": _str(g.get("buy_url")),
        }
    cover = _safe_key(v.get("cover_key"))
    return {
        "n": _int(v.get("n")),
        "title": title,
        "folder": _str(v.get("folder")),
        "status": _str(v.get("status")),
        "fb_at": _str(v.get("fb_at")),
        "ig_at": _str(v.get("ig_at")),
        "yt_at": _str(v.get("yt_at")),
        "yt_url": _str(v.get("yt_url")),
        "page_url": _str(v.get("page_url")),
        "guide": guide,
        "guide_status": _str(v.get("guide_status")),
        "guide_key": _str(v.get("guide_key")),
        "views": _int(v.get("views")),
        "follows": _int(v.get("follows")),
        "data_at": _str(v.get("data_at")),
        "rentabilidad": _str(v.get("rentabilidad")),
        "notes": _str(v.get("notes")),
        "cover_url": _sign(cover, "image/jpeg") if cover else None,
    }


@router.get("/videos")
def list_videos(user=Depends(verify_google_token)):
    """Every reel in the registry, as impag-videos last synced it."""
    try:
        manifest = _read_manifest(VIDEOS_KEY)
    except (ClientError, BotoCoreError, ValueError) as e:
        logger.exception("guias videos manifest read failed")
        raise HTTPException(
            status_code=502,
            detail="No se pudo leer la lista de videos. Intenta de nuevo.",
        ) from e
    if not manifest:
        return {"success": True, "data": {"synced_at": None, "videos": []}}
    videos = []
    for v in manifest.get("videos") or []:
        if not isinstance(v, dict):
            continue
        try:
            view = _video_view(v)
        except (ClientError, BotoCoreError):
            logger.exception("guias videos: could not sign %s", v.get("folder"))
            view = None
        if view:
            videos.append(view)
    return {
        "success": True,
        "data": {"synced_at": _str(manifest.get("updated_at")), "videos": videos},
    }
