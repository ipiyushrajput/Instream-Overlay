"""Copy the art and proof stills already on this server to S3.

    cd backend && .venv/bin/python -m app.s3_backfill

Run once when S3 is switched on (deploy/install.sh does it). Files already in S3 are
skipped, so it is safe to repeat. Nothing local is deleted.
"""
from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor

from . import config, storage
from .library import TYPES
from .tracking import PROOF_DIR


def files() -> list[tuple]:
    # The built-in images ship with the code and are installed at every start.
    builtin = {t.legacy_filename or f"default_{t.key}.png" for t in TYPES.values()}
    art = [("art", p) for p in sorted(config.UPLOAD_DIR.glob("*"))
           if p.is_file() and p.name not in builtin and not p.name.startswith((".", "tvps-up-"))
           and p.suffix.lower() in storage.CONTENT_TYPES]
    proof = [("proof", p) for p in sorted(PROOF_DIR.glob("*.jpg"))
             if not p.name.endswith(".tmp.jpg")]
    return art + proof


def main() -> int:
    if not storage.enabled():
        print("S3_BUCKET is not set; nothing to copy.")
        return 0

    def send(item) -> tuple:
        kind, path = item
        try:
            return storage.upload_if_missing(kind, path), None
        except storage.StorageError as exc:
            return False, f"{path.name}: {exc}"

    todo = files()
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(send, todo))
    errors = [e for _, e in results if e]
    sent = sum(1 for ok, _ in results if ok)
    print(f"S3 backfill: {sent} copied, {len(todo) - sent - len(errors)} already there, "
          f"{len(errors)} failed.")
    for e in errors[:10]:
        print(f"  {e}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
