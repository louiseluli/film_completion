"""
Download all required IMDb non-commercial datasets.
Saves to data/raw/ under the project root.

Features:
  - **Cached**: files that already exist on disk are skipped.
    Pass ``--force`` to re-download everything.
  - **Verbose**: logs timestamps, file sizes, and progress for each file.
"""
import gzip
import os
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import IMDB_BASE_URL, IMDB_DATASETS, RAW_DIR


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _filesize(path: str) -> str:
    if not os.path.exists(path):
        return "n/a"
    size = os.path.getsize(path)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _elapsed(start: float) -> str:
    secs = time.time() - start
    if secs < 60:
        return f"{secs:.1f}s"
    mins, secs = divmod(secs, 60)
    return f"{int(mins)}m {secs:.0f}s"


def _is_valid_gzip(path: str) -> bool:
    """Stream-decompress a .gz file to confirm it isn't truncated/corrupt."""
    try:
        with gzip.open(path, "rb") as f:
            while f.read(1024 * 1024):
                pass
        return True
    except (OSError, EOFError, gzip.BadGzipFile):
        return False


def download_datasets(output_dir: str = RAW_DIR, *, force: bool = False) -> None:
    """Download each IMDb TSV dataset if not already present."""
    os.makedirs(output_dir, exist_ok=True)
    overall_t0 = time.time()

    print(f"[{_ts()}] {'=' * 50}")
    print(f"[{_ts()}] Film Completion — Dataset Downloader")
    print(f"[{_ts()}] {'=' * 50}")
    print(f"[{_ts()}]   Output : {output_dir}")
    print(f"[{_ts()}]   Force  : {force}")
    print(f"[{_ts()}]   Files  : {len(IMDB_DATASETS)}")
    print()

    for i, dataset in enumerate(IMDB_DATASETS, 1):
        url = IMDB_BASE_URL + dataset
        output_path = os.path.join(output_dir, dataset)

        if os.path.exists(output_path) and not force:
            print(f"[{_ts()}] ⏭  ({i}/{len(IMDB_DATASETS)}) {dataset}"
                  f" — cached ({_filesize(output_path)})")
            continue

        print(f"[{_ts()}] ▶  ({i}/{len(IMDB_DATASETS)}) Downloading {dataset} …")
        t0 = time.time()
        tmp_path = output_path + ".part"
        try:
            urllib.request.urlretrieve(url, tmp_path)

            if not _is_valid_gzip(tmp_path):
                raise OSError(
                    f"{dataset} failed gzip integrity check "
                    "(truncated or corrupt download)"
                )

            # Only replace the cached file once the new download is verified,
            # so an interrupted/corrupt download never gets treated as "cached".
            os.replace(tmp_path, output_path)
        except BaseException:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

        print(f"[{_ts()}] ✔  {dataset}"
              f" — {_filesize(output_path)} in {_elapsed(t0)}")

    print()
    print(f"[{_ts()}] {'=' * 50}")
    print(f"[{_ts()}] All datasets ready.  Total elapsed: {_elapsed(overall_t0)}")
    print(f"[{_ts()}] {'=' * 50}")


if __name__ == "__main__":
    force = "--force" in sys.argv
    download_datasets(force=force)
