"""Where session recordings (rrweb chunks) live.

Production: the private R2 bucket (R2_BUCKET_NAME), under replays/. Never Neon:
a busy hour of recording is megabytes, and Neon's storage quota already took
prod down once (2026-09-28).

REPLAY_STORAGE_DIR=/some/dir stores them on local disk instead (local runs and
tests), so trying the feature never writes to the real bucket.
"""

import os
from pathlib import Path

PREFIX = "replays"


def _local_dir() -> Path | None:
    raw = os.getenv("REPLAY_STORAGE_DIR", "").strip()
    return Path(raw) if raw else None


def chunk_key(storage_prefix: str, seq: int) -> str:
    return f"{storage_prefix}/{seq:06d}.json.gz"


def put(key: str, data: bytes) -> None:
    local = _local_dir()
    if local:
        path = local / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return
    from config import r2_bucket_name
    from services.r2_storage import get_r2_client

    get_r2_client().put_object(
        Bucket=r2_bucket_name, Key=key, Body=data, ContentType="application/gzip"
    )


def get(key: str) -> bytes | None:
    local = _local_dir()
    if local:
        path = local / key
        return path.read_bytes() if path.is_file() else None
    from botocore.exceptions import ClientError

    from config import r2_bucket_name
    from services.r2_storage import get_r2_client

    try:
        obj = get_r2_client().get_object(Bucket=r2_bucket_name, Key=key)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise
    return obj["Body"].read()


def list_seqs(storage_prefix: str) -> list[int]:
    """Chunk numbers stored for one session, sorted."""
    names: list[str] = []
    local = _local_dir()
    if local:
        folder = local / storage_prefix
        if folder.is_dir():
            names = [p.name for p in folder.iterdir()]
    else:
        from config import r2_bucket_name
        from services.r2_storage import get_r2_client

        paginator = get_r2_client().get_paginator("list_objects_v2")
        for page in paginator.paginate(
            Bucket=r2_bucket_name, Prefix=storage_prefix + "/"
        ):
            names += [o["Key"].rsplit("/", 1)[-1] for o in page.get("Contents", [])]
    seqs = []
    for name in names:
        stem = name.split(".", 1)[0]
        if stem.isdigit():
            seqs.append(int(stem))
    return sorted(set(seqs))


def list_days() -> list[str]:
    """The replays/<YYYY-MM-DD> folders that exist."""
    local = _local_dir()
    if local:
        folder = local / PREFIX
        return (
            sorted(p.name for p in folder.iterdir() if p.is_dir())
            if folder.is_dir()
            else []
        )
    from config import r2_bucket_name
    from services.r2_storage import get_r2_client

    days = []
    paginator = get_r2_client().get_paginator("list_objects_v2")
    for page in paginator.paginate(
        Bucket=r2_bucket_name, Prefix=PREFIX + "/", Delimiter="/"
    ):
        for cp in page.get("CommonPrefixes", []):
            days.append(cp["Prefix"].rstrip("/").rsplit("/", 1)[-1])
    return sorted(days)


def delete_day(day: str) -> int:
    """Delete every chunk of one replays/<day>/ folder. Returns objects deleted."""
    prefix = f"{PREFIX}/{day}/"
    local = _local_dir()
    if local:
        import shutil

        folder = local / PREFIX / day
        if not folder.is_dir():
            return 0
        count = sum(1 for p in folder.rglob("*") if p.is_file())
        shutil.rmtree(folder)
        return count
    from config import r2_bucket_name
    from services.r2_storage import get_r2_client

    client = get_r2_client()
    deleted = 0
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=r2_bucket_name, Prefix=prefix):
        keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
        for i in range(0, len(keys), 1000):
            batch = keys[i : i + 1000]
            client.delete_objects(
                Bucket=r2_bucket_name, Delete={"Objects": batch, "Quiet": True}
            )
            deleted += len(batch)
    return deleted
