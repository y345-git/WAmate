"""Search-safe local media compression layer for stored WhatsApp images and videos.

Design guarantees:
- NEVER modifies message text, captions, media_filename, media_ocr_cache, or FTS5 index.
- Runs OCR/document extraction BEFORE compression (when called during download) so text search stays sharp.
- Only compresses static raster images and videos above minimum size thresholds.
- Encodes to a temporary file first and keeps the compressed output ONLY if it is strictly smaller
  than the original by at least a safety margin.
- Updates all deduplicated DB rows sharing the same local_path atomically.
- Gracefully skips compression when Pillow or ffmpeg is unavailable.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .config import Config

logger = logging.getLogger(__name__)

try:
    from PIL import Image, ImageOps

    _HAS_PIL = True
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    _HAS_PIL = False

COMPRESSIBLE_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
COMPRESSIBLE_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".3gp"}
_VIDEO_COMPRESS_SEM = threading.Semaphore(1)


def is_pillow_available() -> bool:
    """Return True if Pillow is installed for image compression."""
    return _HAS_PIL


def get_ffmpeg_path() -> str | None:
    """Return path to ffmpeg binary if available in PATH."""
    return shutil.which("ffmpeg")


def is_ffmpeg_available() -> bool:
    """Return True if ffmpeg is installed for video compression."""
    return get_ffmpeg_path() is not None


def _has_alpha_channel(im: Any) -> bool:
    """Return True if a Pillow Image has meaningful alpha/transparency."""
    if im.mode in ("RGBA", "LA", "PA"):
        return True
    if im.mode == "P" and "transparency" in im.info:
        return True
    return False


def _unique_target_path(src: Path, new_ext: str) -> Path:
    """Return a target path with new_ext that won't collide with an unrelated existing file."""
    candidate = src.with_suffix(new_ext)
    if candidate == src or not candidate.exists():
        return candidate
    stem = src.stem
    for i in range(1, 100):
        alt = src.with_name(f"{stem}_c{i}{new_ext}")
        if not alt.exists():
            return alt
    return src.with_name(f"{stem}_{int(time.time())}{new_ext}")


def compress_image_file(
    src_path: str | Path,
    max_dim: int | None = None,
    quality: int | None = None,
    fmt: str | None = None,
    min_kb: int | None = None,
    min_saving_pct: float = 3.0,
) -> dict[str, Any]:
    """Compress a static image file in place (or to .jpg/.webp if smaller).

    Returns a summary dict with keys:
      compressed, skipped, reason, old_path, new_path, old_size, new_size,
      saved_bytes, new_mimetype
    """
    src = Path(src_path)
    result: dict[str, Any] = {
        "compressed": False,
        "skipped": True,
        "reason": "",
        "old_path": str(src),
        "new_path": str(src),
        "old_size": 0,
        "new_size": 0,
        "saved_bytes": 0,
        "new_mimetype": "",
    }

    if not src.is_file():
        result["reason"] = "file_missing"
        return result

    old_size = src.stat().st_size
    result["old_size"] = old_size
    result["new_size"] = old_size

    if not _HAS_PIL:
        result["reason"] = "pillow_not_installed"
        return result

    if src.suffix.lower() not in COMPRESSIBLE_IMAGE_EXTS:
        result["reason"] = "unsupported_ext"
        return result

    eff_max_dim = max(320, int(Config.MEDIA_COMPRESS_IMAGE_MAX_DIM if max_dim is None else max_dim))
    eff_quality = max(30, min(95, int(Config.MEDIA_COMPRESS_IMAGE_QUALITY if quality is None else quality)))
    eff_fmt = (Config.MEDIA_COMPRESS_IMAGE_FORMAT if fmt is None else fmt).strip().lower()
    if eff_fmt in ("jpg", "jpeg"):
        eff_fmt = "jpeg"
    elif eff_fmt != "webp":
        eff_fmt = "jpeg"
    eff_min_bytes = max(0, int(Config.MEDIA_COMPRESS_IMAGE_MIN_KB if min_kb is None else min_kb)) * 1024

    if old_size < eff_min_bytes:
        result["reason"] = "below_min_size"
        return result

    tmp_path: Path | None = None
    try:
        with Image.open(src) as raw_im:
            # Skip animated WebP / multi-frame images
            if getattr(raw_im, "is_animated", False) or getattr(raw_im, "n_frames", 1) > 1:
                result["reason"] = "animated_image"
                return result

            # Respect camera EXIF orientation so portrait photos never rotate
            im = ImageOps.exif_transpose(raw_im)
            has_alpha = _has_alpha_channel(im)

            # Preserve alpha channel cleanly using WebP if present
            if has_alpha:
                save_fmt = "WEBP"
                out_ext = ".webp"
                out_mime = "image/webp"
                if im.mode not in ("RGBA", "LA"):
                    im = im.convert("RGBA")
            elif eff_fmt == "webp":
                save_fmt = "WEBP"
                out_ext = ".webp"
                out_mime = "image/webp"
                if im.mode != "RGB":
                    im = im.convert("RGB")
            else:
                save_fmt = "JPEG"
                out_ext = ".jpg"
                out_mime = "image/jpeg"
                if im.mode != "RGB":
                    im = im.convert("RGB")

            w, h = im.size
            longest = max(w, h)
            if longest > eff_max_dim:
                resample = getattr(Image, "Resampling", Image).LANCZOS
                im.thumbnail((eff_max_dim, eff_max_dim), resample)

            target_path = _unique_target_path(src, out_ext)
            tmp_path = target_path.with_name(f".{target_path.stem}.{threading.get_ident()}.tmp{out_ext}")

            save_kwargs: dict[str, Any] = {"quality": eff_quality}
            if save_fmt == "JPEG":
                save_kwargs["optimize"] = True
                save_kwargs["progressive"] = True
            elif save_fmt == "WEBP":
                save_kwargs["method"] = 4

            im.save(tmp_path, format=save_fmt, **save_kwargs)

        if not tmp_path.is_file():
            result["reason"] = "encode_failed"
            return result

        new_size = tmp_path.stat().st_size
        min_required = int(old_size * (1.0 - (max(0.0, min_saving_pct) / 100.0)))
        if new_size <= 0 or new_size >= min_required:
            tmp_path.unlink(missing_ok=True)
            result["reason"] = "already_optimal"
            return result

        # Replace atomically and clean up old file if extension changed
        tmp_path.replace(target_path)
        tmp_path = None
        if target_path != src and src.exists():
            src.unlink(missing_ok=True)

        result.update(
            {
                "compressed": True,
                "skipped": False,
                "reason": "compressed",
                "new_path": str(target_path),
                "new_size": new_size,
                "saved_bytes": max(0, old_size - new_size),
                "new_mimetype": out_mime,
            }
        )
        return result
    except Exception as exc:
        logger.debug("Image compression skipped for %s: %s", src.name, exc)
        result["reason"] = f"error: {exc}"
        return result
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def compress_video_file(
    src_path: str | Path,
    max_dim: int | None = None,
    crf: int | None = None,
    preset: str | None = None,
    audio_bitrate: str | None = None,
    min_kb: int | None = None,
    min_saving_pct: float = 5.0,
    timeout_sec: int = 300,
) -> dict[str, Any]:
    """Compress a video file using ffmpeg (H.264 + AAC + faststart) only if smaller.

    Scales proportionally without upscaling for both landscape and portrait videos.
    """
    src = Path(src_path)
    result: dict[str, Any] = {
        "compressed": False,
        "skipped": True,
        "reason": "",
        "old_path": str(src),
        "new_path": str(src),
        "old_size": 0,
        "new_size": 0,
        "saved_bytes": 0,
        "new_mimetype": "",
    }

    if not src.is_file():
        result["reason"] = "file_missing"
        return result

    old_size = src.stat().st_size
    result["old_size"] = old_size
    result["new_size"] = old_size

    ffmpeg_bin = get_ffmpeg_path()
    if not ffmpeg_bin:
        result["reason"] = "ffmpeg_not_installed"
        return result

    if src.suffix.lower() not in COMPRESSIBLE_VIDEO_EXTS:
        result["reason"] = "unsupported_ext"
        return result

    eff_max_dim = max(480, int(Config.MEDIA_COMPRESS_VIDEO_MAX_DIM if max_dim is None else max_dim))
    # Ensure max_dim is even for H.264 compatibility
    if eff_max_dim % 2 != 0:
        eff_max_dim -= 1
    eff_crf = max(18, min(40, int(Config.MEDIA_COMPRESS_VIDEO_CRF if crf is None else crf)))
    eff_preset = (Config.MEDIA_COMPRESS_VIDEO_PRESET if preset is None else preset).strip().lower() or "veryfast"
    if eff_preset not in {"ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow"}:
        eff_preset = "veryfast"
    eff_audio = (Config.MEDIA_COMPRESS_VIDEO_AUDIO_BITRATE if audio_bitrate is None else audio_bitrate).strip() or "64k"
    eff_min_bytes = max(0, int(Config.MEDIA_COMPRESS_VIDEO_MIN_KB if min_kb is None else min_kb)) * 1024

    if old_size < eff_min_bytes:
        result["reason"] = "below_min_size"
        return result

    target_path = _unique_target_path(src, ".mp4")
    tmp_path = target_path.with_name(f".{target_path.stem}.{threading.get_ident()}.tmp.mp4")

    # Keeps portrait & landscape bounded to eff_max_dim on long edge, even dimensions, no upscaling
    scale_filter = f"scale='if(gt(iw,ih),min({eff_max_dim},iw),-2)':'if(gt(iw,ih),-2,min({eff_max_dim},ih))'"

    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src),
        "-vf",
        scale_filter,
        "-c:v",
        "libx264",
        "-crf",
        str(eff_crf),
        "-preset",
        eff_preset,
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        eff_audio,
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        "-map_metadata",
        "0",
        "-y",
        str(tmp_path),
    ]

    try:
        with _VIDEO_COMPRESS_SEM:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=timeout_sec,
                check=False,
            )
        if proc.returncode != 0 or not tmp_path.is_file():
            err_msg = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[:200]
            result["reason"] = f"ffmpeg_failed: {err_msg}" if err_msg else "ffmpeg_failed"
            return result

        new_size = tmp_path.stat().st_size
        min_required = int(old_size * (1.0 - (max(0.0, min_saving_pct) / 100.0)))
        if new_size <= 0 or new_size >= min_required:
            tmp_path.unlink(missing_ok=True)
            result["reason"] = "already_optimal"
            return result

        tmp_path.replace(target_path)
        tmp_path = None
        if target_path != src and src.exists():
            src.unlink(missing_ok=True)

        result.update(
            {
                "compressed": True,
                "skipped": False,
                "reason": "compressed",
                "new_path": str(target_path),
                "new_size": new_size,
                "saved_bytes": max(0, old_size - new_size),
                "new_mimetype": "video/mp4",
            }
        )
        return result
    except subprocess.TimeoutExpired:
        logger.warning("Video compression timed out for %s (>%ds).", src.name, timeout_sec)
        result["reason"] = "timeout"
        return result
    except Exception as exc:
        logger.debug("Video compression skipped for %s: %s", src.name, exc)
        result["reason"] = f"error: {exc}"
        return result
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def compress_media_file(
    src_path: str | Path,
    media_type: str = "",
    mimetype: str = "",
) -> dict[str, Any]:
    """Dispatch compression safely based on media_type / mimetype / file extension."""
    src = Path(src_path)
    ext = src.suffix.lower()
    mt = (media_type or "").strip().lower()
    mime = (mimetype or "").strip().lower()

    # Never touch stickers (may be animated WebP), documents, audio, or voice notes
    if mt in ("sticker", "document", "audio", "voice_note", "text", "contact", "location"):
        return {
            "compressed": False,
            "skipped": True,
            "reason": "non_compressible_type",
            "old_path": str(src),
            "new_path": str(src),
            "old_size": src.stat().st_size if src.is_file() else 0,
            "new_size": src.stat().st_size if src.is_file() else 0,
            "saved_bytes": 0,
            "new_mimetype": mimetype,
        }

    is_image = mt == "image" or mime.startswith("image/") or ext in COMPRESSIBLE_IMAGE_EXTS
    is_video = mt == "video" or mime.startswith("video/") or ext in COMPRESSIBLE_VIDEO_EXTS

    if is_image and ext in COMPRESSIBLE_IMAGE_EXTS:
        return compress_image_file(src)
    if is_video and ext in COMPRESSIBLE_VIDEO_EXTS:
        return compress_video_file(src)

    return {
        "compressed": False,
        "skipped": True,
        "reason": "unsupported_type",
        "old_path": str(src),
        "new_path": str(src),
        "old_size": src.stat().st_size if src.is_file() else 0,
        "new_size": src.stat().st_size if src.is_file() else 0,
        "saved_bytes": 0,
        "new_mimetype": mimetype,
    }


def get_compression_capabilities() -> dict[str, Any]:
    """Return installed encoder availability and active compression configuration."""
    return {
        "enabled": bool(Config.ENABLE_MEDIA_COMPRESSION),
        "pillow_available": is_pillow_available(),
        "ffmpeg_available": is_ffmpeg_available(),
        "image_max_dim": Config.MEDIA_COMPRESS_IMAGE_MAX_DIM,
        "image_quality": Config.MEDIA_COMPRESS_IMAGE_QUALITY,
        "image_format": Config.MEDIA_COMPRESS_IMAGE_FORMAT,
        "image_min_kb": Config.MEDIA_COMPRESS_IMAGE_MIN_KB,
        "video_max_dim": Config.MEDIA_COMPRESS_VIDEO_MAX_DIM,
        "video_crf": Config.MEDIA_COMPRESS_VIDEO_CRF,
        "video_preset": Config.MEDIA_COMPRESS_VIDEO_PRESET,
        "video_audio_bitrate": Config.MEDIA_COMPRESS_VIDEO_AUDIO_BITRATE,
        "video_min_kb": Config.MEDIA_COMPRESS_VIDEO_MIN_KB,
    }


class MediaCompressionManager:
    """Runs background retroactive compression over already-downloaded images & videos."""

    def __init__(self, db: Any, downloads_dir: Path | None = None):
        self.db = db
        self.downloads_dir = (downloads_dir or Config.DOWNLOADS_DIR).resolve()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = self._idle_state()

    @staticmethod
    def _idle_state() -> dict[str, Any]:
        return {
            "status": "idle",  # idle | running | stopping | complete | stopped | error
            "scope": "all",
            "total": 0,
            "processed": 0,
            "compressed": 0,
            "skipped": 0,
            "failed": 0,
            "bytes_before": 0,
            "bytes_after": 0,
            "saved_bytes": 0,
            "saved_mb": 0.0,
            "percent": 0,
            "current_file": "",
            "last_error": "",
            "started_at": 0,
            "finished_at": 0,
        }

    def get_status(self) -> dict[str, Any]:
        """Return live compression job progress plus encoder capabilities and DB counts."""
        with self._lock:
            snap = dict(self._state)
        snap["capabilities"] = get_compression_capabilities()
        try:
            snap["pending_counts"] = self.db.get_uncompressed_media_counts()
        except Exception:
            snap["pending_counts"] = {"images": 0, "videos": 0, "total": 0}
        return snap

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, scope: str = "all", limit: int = 50000) -> tuple[bool, str]:
        """Start a background compression job for existing stored media."""
        clean_scope = (scope or "all").strip().lower()
        if clean_scope not in ("all", "images", "videos"):
            clean_scope = "all"

        if self.is_running():
            return False, "A media compression job is already running."

        if clean_scope in ("all", "images") and not is_pillow_available() and clean_scope == "images":
            return False, "Pillow is not installed. Run: pip install Pillow"
        if clean_scope in ("all", "videos") and not is_ffmpeg_available() and clean_scope == "videos":
            return False, "ffmpeg is not installed on the system. Run: sudo apt install -y ffmpeg"
        if clean_scope == "all" and not is_pillow_available() and not is_ffmpeg_available():
            return False, "Neither Pillow nor ffmpeg is installed for media compression."

        candidates = self.db.get_compressible_media_candidates(scope=clean_scope, limit=limit)
        if not candidates:
            with self._lock:
                self._state = self._idle_state()
                self._state["status"] = "complete"
                self._state["scope"] = clean_scope
                self._state["percent"] = 100
                self._state["finished_at"] = int(time.time())
            return True, "All stored media files are already compressed or checked."

        self._stop_event.clear()
        with self._lock:
            self._state = self._idle_state()
            self._state.update(
                {
                    "status": "running",
                    "scope": clean_scope,
                    "total": len(candidates),
                    "started_at": int(time.time()),
                }
            )

        self._thread = threading.Thread(
            target=self._run_job,
            args=(candidates,),
            daemon=True,
            name="MediaCompressorJob",
        )
        self._thread.start()
        return True, f"Started compressing {len(candidates)} stored media file(s)."

    def stop(self) -> tuple[bool, str]:
        """Request graceful stop of the active compression job."""
        if not self.is_running():
            return False, "No media compression job is currently running."
        self._stop_event.set()
        with self._lock:
            self._state["status"] = "stopping"
        return True, "Stopping compression job after current file..."

    def run_sync(self, scope: str = "all", limit: int = 50000, progress_cb: Any = None) -> dict[str, Any]:
        """Run compression synchronously (used by CLI --compress-media)."""
        clean_scope = (scope or "all").strip().lower()
        if clean_scope not in ("all", "images", "videos"):
            clean_scope = "all"
        candidates = self.db.get_compressible_media_candidates(scope=clean_scope, limit=limit)
        self._stop_event.clear()
        with self._lock:
            self._state = self._idle_state()
            self._state.update(
                {
                    "status": "running",
                    "scope": clean_scope,
                    "total": len(candidates),
                    "started_at": int(time.time()),
                }
            )
        self._run_job(candidates, progress_cb=progress_cb)
        return self.get_status()

    def _run_job(self, candidates: list[dict[str, Any]], progress_cb: Any = None) -> None:
        total = len(candidates)
        processed_paths: dict[str, dict[str, Any]] = {}

        try:
            for idx, item in enumerate(candidates, start=1):
                if self._stop_event.is_set():
                    with self._lock:
                        self._state["status"] = "stopped"
                        self._state["current_file"] = ""
                        self._state["finished_at"] = int(time.time())
                    return

                old_path = str(item.get("local_path") or "").strip()
                media_type = str(item.get("media_type") or "").strip()
                mimetype = str(item.get("media_mimetype") or "").strip()
                fname = str(item.get("media_filename") or Path(old_path).name)

                with self._lock:
                    self._state["current_file"] = fname

                # Security check: ensure file resides inside downloads_dir
                try:
                    resolved = Path(old_path).resolve()
                    if not resolved.is_relative_to(self.downloads_dir) or not resolved.is_file():
                        self.db.mark_media_compressed(old_path, flag=2)
                        with self._lock:
                            self._state["processed"] = idx
                            self._state["skipped"] += 1
                            self._state["percent"] = int((idx / max(1, total)) * 100)
                        continue
                except Exception:
                    self.db.mark_media_compressed(old_path, flag=2)
                    with self._lock:
                        self._state["processed"] = idx
                        self._state["skipped"] += 1
                        self._state["percent"] = int((idx / max(1, total)) * 100)
                    continue

                if old_path in processed_paths:
                    with self._lock:
                        self._state["processed"] = idx
                        self._state["skipped"] += 1
                        self._state["percent"] = int((idx / max(1, total)) * 100)
                    continue

                res = compress_media_file(resolved, media_type=media_type, mimetype=mimetype)
                processed_paths[old_path] = res

                old_size = int(res.get("old_size") or 0)
                new_size = int(res.get("new_size") or old_size)
                saved = int(res.get("saved_bytes") or 0)

                if res.get("compressed"):
                    self.db.update_compressed_media_path(
                        old_path=old_path,
                        new_path=res["new_path"],
                        new_mimetype=res.get("new_mimetype") or mimetype,
                        new_size=new_size,
                    )
                    with self._lock:
                        self._state["compressed"] += 1
                        self._state["bytes_before"] += old_size
                        self._state["bytes_after"] += new_size
                        self._state["saved_bytes"] += saved
                        self._state["saved_mb"] = round(self._state["saved_bytes"] / (1024 * 1024), 2)
                else:
                    reason = str(res.get("reason") or "")
                    is_err = reason.startswith(("error:", "ffmpeg_failed:", "timeout"))
                    # Only mark permanently checked (flag=2) when non-transient
                    if not reason.startswith("timeout") and reason not in ("pillow_not_installed", "ffmpeg_not_installed"):
                        self.db.mark_media_compressed(old_path, flag=2)
                    with self._lock:
                        if is_err:
                            self._state["failed"] += 1
                            self._state["last_error"] = f"{fname}: {reason}"
                        else:
                            self._state["skipped"] += 1
                        self._state["bytes_before"] += old_size
                        self._state["bytes_after"] += old_size

                with self._lock:
                    self._state["processed"] = idx
                    self._state["percent"] = int((idx / max(1, total)) * 100)
                    snap = dict(self._state)

                if progress_cb:
                    try:
                        progress_cb(snap, res, fname)
                    except Exception:
                        pass

                # Brief yield to keep Web UI & WhatsApp responsive on low-core VPS
                if res.get("compressed") and media_type == "video":
                    self._stop_event.wait(0.25)

            with self._lock:
                self._state["status"] = "complete"
                self._state["current_file"] = ""
                self._state["percent"] = 100
                self._state["finished_at"] = int(time.time())
        except Exception as exc:
            logger.exception("Media compression job error: %s", exc)
            with self._lock:
                self._state["status"] = "error"
                self._state["current_file"] = ""
                self._state["last_error"] = str(exc)
                self._state["finished_at"] = int(time.time())
