import re
import sys
import time
import io
import pickle
import logging
import mimetypes
import argparse
import os
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from googleapiclient.errors import HttpError

def setup_logging(log_file: str = "download.log") -> logging.Logger:
    logger = logging.getLogger("gdrive_downloader")
    logger.setLevel(logging.DEBUG)

    fmt = logging.Formatter(
        "[%(asctime)s] [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )

    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)

    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)

    logger.addHandler(fh)
    logger.addHandler(ch)
    return logger


logger = setup_logging()


GSUITE_EXPORT_MAP = {
    "application/vnd.google-apps.document": {
        "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "ext": ".docx",
        "label": "Google Doc → DOCX",
    },
    "application/vnd.google-apps.spreadsheet": {
        "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "ext": ".xlsx",
        "label": "Google Sheet → XLSX",
    },
    "application/vnd.google-apps.presentation": {
        "mime": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "ext": ".pptx",
        "label": "Google Slides → PPTX",
    },
    "application/vnd.google-apps.drawing": {
        "mime": "image/svg+xml",
        "ext": ".svg",
        "label": "Google Drawing → SVG",
    },
    "application/vnd.google-apps.script": {
        "mime": "application/vnd.google-apps.script+json",
        "ext": ".json",
        "label": "Google Apps Script → JSON",
    },
    "application/vnd.google-apps.form": {
        "mime": "application/zip",
        "ext": ".zip",
        "label": "Google Form → ZIP",
    },
}

EXTRA_MIME_EXT = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.ms-word": ".doc",
    "application/x-zip-compressed": ".zip",
    "image/svg+xml": ".svg",
    "text/x-python": ".py",
    "text/x-script.python": ".py",
    "application/x-ipynb+json": ".ipynb",
}


def extract_file_id(url: str) -> str | None:
    match = re.search(r"/d/([a-zA-Z0-9_-]+)", url)
    if match:
        return match.group(1)

    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    if "id" in params:
        return params["id"][0]

    if re.fullmatch(r"[a-zA-Z0-9_-]{25,}", url.strip()):
        return url.strip()

    return None


def guess_extension(mime_type: str, current_name: str) -> str:
    if mime_type in EXTRA_MIME_EXT:
        return EXTRA_MIME_EXT[mime_type]

    ext = mimetypes.guess_extension(mime_type)
    if ext and ext not in (".jpe", ".ksh", ".bat"):
        return ext

    _, existing_ext = os.path.splitext(current_name)
    if existing_ext:
        return existing_ext

    return ""


def safe_filename(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip()


def format_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def resolve_output_path(base_name: str, output_dir: str) -> Path:
    out = Path(output_dir) / base_name
    if not out.exists():
        return out
    stem, suffix = out.stem, out.suffix
    i = 1
    while True:
        candidate = Path(output_dir) / f"{stem} ({i}){suffix}"
        if not candidate.exists():
            return candidate
        i += 1


CHUNK_SIZE = 10 * 1024 * 1024
MAX_RETRIES = 5
STALL_TIMEOUT = 30


def download_file(service, file_id: str, output_dir: str) -> Path:
    logger.info("Fetching metadata for file ID: %s", file_id)
    try:
        metadata = service.files().get(
            fileId=file_id,
            fields="name,size,mimeType",
            supportsAllDrives=True,
        ).execute()
    except HttpError as e:
        logger.error("Failed to fetch metadata: %s", e)
        raise

    original_name = metadata.get("name", "downloaded_file")
    mime_type = metadata.get("mimeType", "application/octet-stream")
    file_size = int(metadata.get("size", 0) or 0)

    logger.debug("Raw metadata → name=%r  mime=%r  size=%d", original_name, mime_type, file_size)

    is_gsuite = mime_type in GSUITE_EXPORT_MAP
    if is_gsuite:
        export_info = GSUITE_EXPORT_MAP[mime_type]
        export_mime = export_info["mime"]
        ext = export_info["ext"]
        logger.info("Google Workspace file detected (%s). Exporting as %s", export_info["label"], ext)
        request = service.files().export_media(fileId=file_id, mimeType=export_mime)
    else:
        ext = guess_extension(mime_type, original_name)
        logger.info("Regular file: MIME=%s  → extension=%s", mime_type, ext)
        request = service.files().get_media(fileId=file_id, supportsAllDrives=True)

    stem = safe_filename(os.path.splitext(original_name)[0])
    final_name = stem + ext
    output_path = resolve_output_path(final_name, output_dir)
    logger.info("Output path: %s", output_path)

    print(f"\n📥  Downloading : {original_name}")
    print(f"🗂   Saving as   : {output_path.name}")
    if file_size:
        print(f"📦  Size        : {format_bytes(file_size)}\n")
    else:
        print("📦  Size        : unknown (streamed)\n")

    Path(output_dir).mkdir(parents=True, exist_ok=True)

    for attempt in range(1, MAX_RETRIES + 1):
        logger.debug("Download attempt %d/%d", attempt, MAX_RETRIES)
        try:
            fh = io.FileIO(str(output_path), "wb")
            downloader = MediaIoBaseDownload(fh, request, chunksize=CHUNK_SIZE)

            done = False
            start_time = time.time()
            last_progress_time = start_time
            last_downloaded = 0.0

            while not done:
                status, done = downloader.next_chunk(num_retries=3)

                if status:
                    progress = status.progress()
                    downloaded = progress * file_size if file_size else 0

                    now = time.time()
                    chunk_elapsed = now - last_progress_time
                    chunk_bytes = downloaded - last_downloaded

                    if chunk_bytes == 0 and chunk_elapsed > STALL_TIMEOUT:
                        logger.warning("Download stalled for %ds, retrying…", int(chunk_elapsed))
                        fh.close()
                        raise TimeoutError("Download stalled")

                    speed = chunk_bytes / chunk_elapsed if chunk_elapsed > 0 else 0
                    remaining = (file_size - downloaded) / speed if (speed > 0 and file_size) else 0

                    last_progress_time = now
                    last_downloaded = downloaded

                    if file_size:
                        bar_len = 30
                        filled = int(bar_len * progress)
                        bar = "█" * filled + "░" * (bar_len - filled)
                        line = (
                            f"\r[{bar}] {progress*100:5.1f}%  "
                            f"{format_bytes(downloaded)}/{format_bytes(file_size)}  "
                            f"⚡ {format_bytes(speed)}/s  "
                            f"⏳ {remaining:.0f}s   "
                        )
                    else:
                        line = (
                            f"\r⬇  {format_bytes(last_downloaded)} downloaded  "
                            f"⚡ {format_bytes(speed)}/s   "
                        )

                    print(line, end="", flush=True)
                    logger.debug(
                        "Progress: %.1f%%  downloaded=%s  speed=%s/s",
                        progress * 100, format_bytes(downloaded), format_bytes(speed)
                    )

            fh.close()
            print()
            break

        except (TimeoutError, HttpError, ConnectionError, OSError) as exc:
            logger.warning("Attempt %d failed: %s", attempt, exc)
            try:
                fh.close()
            except Exception:
                pass
            if attempt == MAX_RETRIES:
                logger.error("All %d attempts failed. Aborting.", MAX_RETRIES)
                raise
            wait = 2 ** attempt
            logger.info("Waiting %ds before retry…", wait)
            time.sleep(wait)

    actual_size = output_path.stat().st_size
    logger.info(
        "✅ Download complete → %s  (%s on disk)",
        output_path, format_bytes(actual_size)
    )
    print(f"\n✅  Download complete!")
    print(f"📁  Saved to : {output_path}  ({format_bytes(actual_size)})\n")
    return output_path


def main():
    parser = argparse.ArgumentParser(
        description="Download a file from Google Drive with auto file-type detection."
    )
    parser.add_argument("url", help="Google Drive file URL or bare file ID")
    parser.add_argument("--output-dir", "-o", default=".", help="Directory to save the downloaded file")
    parser.add_argument("--token", "-t", default="token.pickle", help="Path to the OAuth2 token pickle file")
    args = parser.parse_args()

    file_id = extract_file_id(args.url)
    if not file_id:
        logger.error("Could not extract a file ID from: %s", args.url)
        sys.exit(1)
    logger.info("Resolved file ID: %s", file_id)

    token_path = Path(args.token)
    if not token_path.exists():
        logger.error("Token file not found: %s", token_path)
        sys.exit(1)

    with open(token_path, "rb") as f:
        creds = pickle.load(f)
    logger.info("Loaded credentials from %s", token_path)

    service = build("drive", "v3", credentials=creds)

    try:
        download_file(service, file_id, args.output_dir)
    except Exception as e:
        logger.exception("Fatal error during download: %s", e)
        sys.exit(1)


if __name__ == "__main__":
    main()