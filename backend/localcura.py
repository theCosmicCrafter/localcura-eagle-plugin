"""
LocalCura - Local-first image curation using Ollama and Qwen 3.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import unicodedata
import uuid
import json
import logging
import os
import re
import sqlite3
from contextlib import asynccontextmanager
import threading
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from dotenv import load_dotenv
from pydantic import BaseModel
from fastapi import FastAPI, File, Form, UploadFile, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from PIL import Image
import colorsys

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".gif", ".avif", ".heic"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".wmv", ".m4v"}
AUDIO_EXTENSIONS = {".wav", ".mp3", ".flac", ".aac", ".m4a", ".ogg"}
TEXT_EXTENSIONS = {".txt", ".md", ".rtf", ".json", ".csv"}
DOCUMENT_EXTENSIONS = {".pdf", ".docx"}

load_dotenv()

# Configure Logging
log_dir = Path("logs")
log_dir.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler(log_dir / "localcura.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("localcura")

# Try to import cv2 for video processing
try:
    import cv2
    HAVE_CV2 = True
except ImportError:
    HAVE_CV2 = False
    logger.warning("OpenCV not available. Video processing will be disabled.")

# Audio metadata extraction
try:
    from mutagen import File as MutagenFile
    HAVE_MUTAGEN = True
except ImportError:
    HAVE_MUTAGEN = False

# Audio signal analysis and document extraction live in sibling modules.
# Dual imports cover both `uvicorn backend.localcura:app` and direct
# `python backend/localcura.py` execution.
try:
    from backend.audio_dsp import analyze_audio_bytes
except ImportError:
    try:
        from audio_dsp import analyze_audio_bytes
    except ImportError:
        analyze_audio_bytes = None
        logger.warning("soundfile/numpy not available. Audio signal analysis will be disabled.")

try:
    from backend.document_extract import extract_document, is_text_rich
except ImportError:
    try:
        from document_extract import extract_document, is_text_rich
    except ImportError:
        extract_document = None
        is_text_rich = None
        logger.warning("pypdfium2/python-docx not available. Document processing will be disabled.")

try:
    from backend.aesthetic_scorer import get_scorer
except ImportError:
    try:
        from aesthetic_scorer import get_scorer
    except ImportError:
        get_scorer = None
        logger.warning("torch/open-clip not available. CLIP aesthetic scoring will be disabled.")

try:
    from backend import nsfw_classifier
except ImportError:
    try:
        import nsfw_classifier
    except ImportError:
        nsfw_classifier = None

MAX_TEXT_CHARS = 6000
MAX_IMAGE_SIZE = (1024, 1024)  # Max dimensions for processing
MAX_FILE_SIZE_MB = 50  # Max file size in MB
TAG_FIELDS = {
    "subjects",
    "genre",
    "lighting",
    "color_and_tone",
    "time_or_season",
    "mood",
    "instrumentation",
    "structure",
    "production",
    "production_traits",
    "production_quality",
    "cinematography",
    "topics",
    "primary_topics",
    "tone",
    "intent",
    "audience_and_intent",
    "entities",
    "named_entities",
}

# Simple in-memory LRU cache for analysis results, backed by a persistent
# SQLite store so cached analyses survive server restarts.
_analysis_cache: Dict[str, Dict[str, Any]] = {}
_CACHE_MAX_SIZE = 500
_CACHE_DB_PATH = Path(os.getenv("LOCALCURA_CACHE_DB", str(log_dir / "analysis_cache.db")))
_CACHE_DB_MAX_ROWS = int(os.getenv("LOCALCURA_CACHE_DB_ROWS", "5000"))
_cache_db_lock = threading.Lock()
_cache_db_conn: Optional[sqlite3.Connection] = None


def _get_cache_db() -> sqlite3.Connection:
    global _cache_db_conn
    if _cache_db_conn is None:
        _CACHE_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _cache_db_conn = sqlite3.connect(str(_CACHE_DB_PATH), check_same_thread=False)
        _cache_db_conn.execute(
            "CREATE TABLE IF NOT EXISTS analysis_cache ("
            "key TEXT PRIMARY KEY, result TEXT NOT NULL, created_at REAL NOT NULL)"
        )
        _cache_db_conn.commit()
    return _cache_db_conn


def _db_get(key: str) -> Optional[Dict[str, Any]]:
    try:
        with _cache_db_lock:
            row = _get_cache_db().execute(
                "SELECT result FROM analysis_cache WHERE key = ?", (key,)
            ).fetchone()
        if row:
            return json.loads(row[0])
    except Exception as e:
        logger.warning("Cache DB read failed: %s", e)
    return None


def _db_set(key: str, result: Dict[str, Any]) -> None:
    try:
        payload = json.dumps(result, default=str)
        with _cache_db_lock:
            conn = _get_cache_db()
            conn.execute(
                "INSERT OR REPLACE INTO analysis_cache (key, result, created_at) VALUES (?, ?, ?)",
                (key, payload, time.time()),
            )
            # Evict oldest rows beyond the cap
            row_count = conn.execute("SELECT COUNT(*) FROM analysis_cache").fetchone()[0]
            if row_count > _CACHE_DB_MAX_ROWS:
                excess = row_count - _CACHE_DB_MAX_ROWS + (_CACHE_DB_MAX_ROWS // 5)
                conn.execute(
                    "DELETE FROM analysis_cache WHERE key IN ("
                    "SELECT key FROM analysis_cache ORDER BY created_at ASC LIMIT ?)",
                    (excess,),
                )
            conn.commit()
    except Exception as e:
        logger.warning("Cache DB write failed: %s", e)


def _db_clear() -> None:
    try:
        with _cache_db_lock:
            conn = _get_cache_db()
            conn.execute("DELETE FROM analysis_cache")
            conn.commit()
    except Exception as e:
        logger.warning("Cache DB clear failed: %s", e)


def _db_count() -> int:
    try:
        with _cache_db_lock:
            return _get_cache_db().execute("SELECT COUNT(*) FROM analysis_cache").fetchone()[0]
    except Exception:
        return 0


# Bump when the analysis contract changes (new output keys, prompt structure,
# template semantics) so entries written by older versions are re-analyzed
# instead of silently serving stale-format results forever.
CACHE_SCHEMA_VERSION = "4"

# Backend release version. The Eagle plugin compares this against the version
# it expects so a forgotten long-running server from before an update is
# surfaced as stale instead of silently adopted. Bump on every release that
# ships backend changes.
SERVER_VERSION = "1.2.0"

# Random per-launch identity so clients can tell apart "the server I spawned"
# from any other process answering on the same port.
SERVER_INSTANCE_ID = uuid.uuid4().hex
SERVER_STARTED_AT = time.time()


def _cache_key(contents: bytes, options: Optional[Dict[str, Any]] = None) -> str:
    h = hashlib.sha256(contents)
    h.update(CACHE_SCHEMA_VERSION.encode("utf-8"))
    if options:
        h.update(json.dumps(options, sort_keys=True, default=str).encode("utf-8"))
    return h.hexdigest()

def _cache_entry_valid(hit: Dict[str, Any]) -> bool:
    """Reject poisoned cache entries.

    Entries written before error-propagation fixes can contain failures
    (error key) or empty analyses (no description AND no tags) that would
    otherwise be served forever. Treating them as misses re-analyzes the
    file, so existing user caches self-heal on upgrade.
    """
    if not isinstance(hit, dict):
        return False
    if "error" in hit:
        return False
    if not hit.get("description") and not hit.get("tags"):
        return False
    return True


def _get_cached(contents: bytes, options: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    key = _cache_key(contents, options)
    hit = _analysis_cache.get(key)
    if hit is not None and not _cache_entry_valid(hit):
        del _analysis_cache[key]
        hit = None
    if hit is not None:
        return hit
    # Fall through to the persistent store; promote hits back to memory
    hit = _db_get(key)
    if hit is not None and not _cache_entry_valid(hit):
        hit = None
    if hit is not None:
        _analysis_cache[key] = hit
    return hit

def _set_cached(contents: bytes, result: Dict[str, Any], options: Optional[Dict[str, Any]] = None) -> None:
    # Never cache failures — a transient Ollama error must not become a
    # permanent empty answer for this file.
    if "error" in result:
        return
    key = _cache_key(contents, options)
    if len(_analysis_cache) >= _CACHE_MAX_SIZE:
        # Evict oldest entry (simple: clear half)
        keys = list(_analysis_cache.keys())
        for k in keys[:len(keys)//2]:
            del _analysis_cache[k]
    _analysis_cache[key] = result
    _db_set(key, result)

def clear_cache() -> None:
    _analysis_cache.clear()
    _db_clear()
    logger.info("Analysis cache cleared.")

def clear_template_cache() -> None:
    _template_cache.clear()
    logger.info("Template cache cleared.")


# Template cache to avoid disk reads on every request
_template_cache: Dict[str, Dict[str, Any]] = {}

def load_json_template(path: Path) -> Dict[str, Any]:
    """Load template with caching to avoid disk reads."""
    cache_key = str(path)
    
    # Return cached version if available
    if cache_key in _template_cache:
        return _template_cache[cache_key]
    
    if not path.exists():
        logger.warning("Template %s not found; using empty template.", path)
        return {"globalInstructions": "", "rules": []}
    
    template = json.loads(path.read_text(encoding="utf-8"))
    _template_cache[cache_key] = template
    return template


def render_prompt_from_template(
    template: Dict[str, Any],
    rename_template: Optional[Dict[str, Any]] = None,
    filename: Optional[str] = None,
) -> str:
    global_instructions = template.get('globalInstructions', '').strip()
    # The rename template's "<NAME>" placeholder must resolve to the actual
    # original filename — the rename instructions (keep names/usernames from
    # the original) are impossible to follow otherwise.
    if filename:
        global_instructions = global_instructions.replace("<NAME>", filename)
    lines = [
        "You are an AI tagging assistant embedded inside the Eagle app.",
        f"GLOBAL INSTRUCTIONS: {global_instructions}",
        "",
        "ANALYSIS RULES:",
    ]
    for rule in template.get("rules", []):
        name = rule.get("name", "Rule")
        instruction = rule.get("instruction", "")
        lines.append(f"- {instruction}  (category: {name})")
        tags_list = rule.get("tagsList") or []
        if tags_list:
            lines.append(
                f"  Preferred {name.lower()} tags (use these exact terms whenever accurate): "
                + ", ".join(str(t) for t in tags_list)
            )

    if rename_template:
        lines.append("")
        lines.append("RENAMING GUIDELINES:")
        # The rename template's own globalInstructions carry the "<NAME>"
        # placeholder — without merging them here the model never learns the
        # original filename and cannot keep names/usernames as instructed.
        rename_globals = (rename_template.get("globalInstructions") or "").strip()
        if rename_globals:
            if filename:
                rename_globals = rename_globals.replace("<NAME>", filename)
            lines.append(rename_globals)
        for rule in rename_template.get("rules", []):
            if rule.get("type") == "name":
                lines.append(f"- {rule.get('instruction', '')}")

    lines.append("")
    lines.append(
        "Return a single JSON object that includes every required key exactly once."
    )
    lines.append(
        "Use arrays of concise tags when a rule expects multiple values; use short strings for description fields."
    )
    lines.append(
        "IMPORTANT: Tag values must be plain words or short phrases ONLY. "
        "NEVER prefix tag values with category names like 'Subject:', 'Genre:', 'Lighting:', etc. "
        "For example, output 'black collar' NOT 'Subject: black collar', and 'portrait' NOT 'Genre: portrait'."
    )
    lines.append("")
    # The output contract is derived from THIS template's own rule keys. The
    # old hardcoded example showed photography keys (lighting, color_and_tone)
    # even for audio/text/video prompts — inviting the model to emit keys it
    # was never asked for and drop the ones it was.
    example_keys = []
    for rule in template.get("rules", []):
        m = re.search(r"[Kk]ey(?:\s+must be)?\s*'([^']+)'", rule.get("instruction", ""))
        if m:
            example_keys.append(m.group(1))
    if any(r.get("type") == "description" for r in template.get("rules", [])):
        example_keys.insert(0, "description")
    # A merged rename template means the model must also produce the new
    # name — without naming the output key, nothing tells the model what
    # field to write it to and suggested_name never appears in responses.
    if rename_template and any(
        r.get("type") == "name" for r in rename_template.get("rules", [])
    ):
        example_keys.append("suggested_name")
    if example_keys:
        lines.append("")
        parts = [
            f'"{k}": "..."' if k in ("description", "suggested_name") else f'"{k}": ["..."]'
            for k in dict.fromkeys(example_keys)
        ]
        lines.append("OUTPUT FORMAT — a single JSON object with exactly these keys:")
        lines.append("{" + ", ".join(parts) + "}")
    return "\n".join(lines)


def validate_file_size(file_buffer: bytes) -> bool:
    """Check if file size is within limits."""
    size_mb = len(file_buffer) / (1024 * 1024)
    return size_mb <= MAX_FILE_SIZE_MB

def compress_image_if_needed(image: Image.Image) -> Image.Image:
    """Resize image if it exceeds max dimensions while maintaining aspect ratio."""
    if image.width <= MAX_IMAGE_SIZE[0] and image.height <= MAX_IMAGE_SIZE[1]:
        return image
    
    # Calculate scaling factor to fit within max dimensions
    scale_w = MAX_IMAGE_SIZE[0] / image.width
    scale_h = MAX_IMAGE_SIZE[1] / image.height
    scale = min(scale_w, scale_h)
    
    new_size = (int(image.width * scale), int(image.height * scale))
    logger.info("Compressing image from %sx%s to %sx%s", 
                image.width, image.height, new_size[0], new_size[1])
    return image.resize(new_size, Image.LANCZOS)

class MetadataExtractor:
    """Extract ComfyUI/Stable Diffusion metadata from PNG/JPG."""

    @staticmethod
    def extract_comfyui_metadata(image_path: Path) -> Dict[str, Any]:
        metadata = {}
        try:
            with Image.open(image_path) as img:
                if img.format == 'PNG' and hasattr(img, 'info'):
                    for key in ['parameters', 'prompt', 'workflow', 'comfyui']:
                        if key in img.info:
                            try:
                                metadata['prompt'] = json.loads(img.info[key])
                            except:
                                metadata['prompt'] = img.info[key]
                            metadata['ai_generated'] = True
                            metadata['generator'] = 'comfyui'
                            break
                    if 'parameters' in img.info:
                        params = img.info['parameters']
                        if 'Steps:' in params or 'Sampler:' in params:
                            parts = params.split('Negative prompt:')
                            metadata['prompt'] = parts[0].strip()
                            if len(parts) > 1:
                                metadata['negative_prompt'] = parts[1].split('Steps:')[0].strip()
                            metadata['ai_generated'] = True
                            metadata['generator'] = 'stable-diffusion'
                            for param in ['Steps', 'Sampler', 'CFG scale', 'Seed', 'Size']:
                                if f'{param}:' in params:
                                    try:
                                        value = params.split(f'{param}:')[1].split(',')[0].strip()
                                        metadata[param.lower().replace(' ', '_')] = value
                                    except:
                                        pass
                metadata['width'] = img.width
                metadata['height'] = img.height
                metadata['format'] = img.format
        except Exception as e:
            logger.warning("Metadata extraction failed for %s: %s", image_path, e)
        return metadata


class ColorExtractor:
    """Extract dominant color palette using PIL quantize (no sklearn needed)."""

    def __init__(self, n_dominant: int = 5):
        self.n_dominant = n_dominant

    def extract(self, image: Image.Image) -> Dict[str, Any]:
        try:
            small = image.resize((150, 150), Image.LANCZOS).convert('RGB')
            quantized = small.quantize(colors=self.n_dominant, method=2)
            palette = quantized.getpalette()[:self.n_dominant * 3]
            colors = []
            for i in range(self.n_dominant):
                r, g, b = palette[i * 3:i * 3 + 3]
                colors.append({"hex": f"#{r:02x}{g:02x}{b:02x}", "rgb": [r, g, b]})
            # Classify palette
            palette_type = self._classify(colors)
            return {"dominant": colors, "palette_type": palette_type}
        except Exception as e:
            logger.warning("Color extraction failed: %s", e)
            return {}

    @staticmethod
    def _classify(colors: List[Dict]) -> str:
        if not colors:
            return "unknown"
        hues, sats, vals = [], [], []
        for c in colors:
            r, g, b = [x / 255.0 for x in c['rgb']]
            h, s, v = colorsys.rgb_to_hsv(r, g, b)
            hues.append(h)
            sats.append(s)
            vals.append(v)
        avg_sat = sum(sats) / len(sats)
        avg_val = sum(vals) / len(vals)
        if avg_sat < 0.15:
            return "monochrome"
        if avg_val > 0.7 and avg_sat > 0.5:
            return "vibrant"
        if avg_val < 0.4:
            return "dark"
        hue_std = max(hues) - min(hues)
        if hue_std < 0.1:
            return "warm" if 0.0 < sum(hues) / len(hues) < 0.15 or 0.9 < sum(hues) / len(hues) < 1.0 else "cool"
        return "mixed"


class TagVerifier:
    """3-layer tag verification: normalize, filter, quality-score."""

    STOPWORDS = {
        'a', 'an', 'the', 'and', 'or', 'of', 'to', 'in', 'on', 'for', 'from',
        'with', 'by', 'at', 'as', 'is', 'are', 'was', 'were', 'be', 'been',
        'being', 'have', 'has', 'had', 'do', 'does', 'did', 'will', 'would',
        'could', 'should', 'may', 'might', 'must', 'shall', 'can', 'need',
        'dare', 'ought', 'used', 'this', 'that', 'these', 'those', 'i', 'you',
        'he', 'she', 'it', 'we', 'they', 'me', 'him', 'her', 'us', 'them',
        'image', 'photo', 'picture', 'photograph', 'shot', 'scene', 'view',
        'file', 'media', 'asset', 'subject', 'subjects', 'context',
    }

    def __init__(self, max_tags: int = 30, min_len: int = 2, max_len: int = 25):
        self.max_tags = max_tags
        self.min_len = min_len
        self.max_len = max_len

    def verify(self, raw_tags: List[str]) -> Dict[str, Any]:
        # Layer 1: Normalize
        normalized = self._normalize(raw_tags)
        # Layer 2: Filter
        filtered = self._filter(normalized)
        # Layer 3: Quality score
        score, issues = self._score(filtered, normalized)
        return {
            "original": raw_tags,
            "cleaned": filtered,
            "quality_score": score,
            "issues": issues,
        }

    def _normalize(self, tags: List[str]) -> List[str]:
        out = []
        for t in tags:
            s = str(t).strip()
            # Strip any "Word: " prefix first (colon, or spaced hyphen —
            # never a bare hyphen, which belongs to compounds like "close-up")
            s = re.sub(r"^[A-Za-z][A-Za-z\s]*?\s*(?::|\s-\s)\s*", "", s)
            s = s.lower()
            # Fold accented characters to ASCII rather than deleting them
            # ("café" -> "cafe", not "caf")
            s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
            s = re.sub(r'[^a-z0-9\s\-/#]', '', s)
            s = re.sub(r'\s+', ' ', s)
            if s:
                out.append(s)
        return out

    def _filter(self, tags: List[str]) -> List[str]:
        out = []
        seen = set()
        for t in tags:
            if t in self.STOPWORDS:
                continue
            if len(t) < self.min_len or len(t) > self.max_len:
                continue
            if t in seen:
                continue
            seen.add(t)
            out.append(t)
        return out[:self.max_tags]

    def _score(self, final: List[str], original: List[str]) -> Tuple[float, List[str]]:
        issues = []
        score = 1.0
        if len(final) < 3:
            issues.append("too_few_tags")
            score -= 0.2
        if len(final) > self.max_tags:
            issues.append("too_many_tags")
            score -= 0.1
        dedup_ratio = len(final) / max(len(original), 1)
        if dedup_ratio < 0.5:
            issues.append("high_duplication")
            score -= 0.15
        return max(0.0, score), issues


def extract_audio_metadata(filepath: str, contents: bytes) -> Dict[str, Any]:
    """Extract metadata from audio bytes. Falls back to basic heuristics."""
    info: Dict[str, Any] = {"format": Path(filepath).suffix.lower(), "duration": None, "bitrate": None, "sample_rate": None, "channels": None}
    if HAVE_MUTAGEN:
        try:
            import tempfile
            with tempfile.NamedTemporaryFile(suffix=info["format"], delete=False) as tmp:
                tmp.write(contents)
                tmp_path = tmp.name
            try:
                audio = MutagenFile(tmp_path)
                if audio is not None:
                    info["duration"] = getattr(audio.info, "length", None)
                    info["bitrate"] = getattr(audio.info, "bitrate", None)
                    info["sample_rate"] = getattr(audio.info, "sample_rate", None)
                    info["channels"] = getattr(audio.info, "channels", None)
                    # Tags
                    if audio.tags:
                        for key in ["title", "artist", "album", "genre", "date"]:
                            val = audio.tags.get(key) or audio.tags.get(key.upper())
                            if val:
                                info[key] = str(val[0] if isinstance(val, list) else val)
            finally:
                try:
                    os.unlink(tmp_path)
                except:
                    pass
        except Exception as e:
            logger.warning("Mutagen failed for %s: %s", filepath, e)
    # Build description for LLM
    parts = [f"Audio file: {Path(filepath).name}", f"Format: {info['format']}"]
    if info["duration"] is not None:
        parts.append(f"Duration: {info['duration']:.1f}s")
    if info["bitrate"] is not None:
        parts.append(f"Bitrate: {info['bitrate'] // 1000} kbps")
    if info["sample_rate"] is not None:
        parts.append(f"Sample rate: {info['sample_rate']} Hz")
    if info["channels"] is not None:
        parts.append(f"Channels: {info['channels']}")
    for key in ["title", "artist", "album", "genre"]:
        if key in info:
            parts.append(f"{key.capitalize()}: {info[key]}")
    return {"text": "\n".join(parts), "metadata": info}


def determine_media_kind(filename: str, content_type: Optional[str]) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix in IMAGE_EXTENSIONS or (
        content_type and content_type.startswith("image/")
    ):
        return "image"
    if suffix in VIDEO_EXTENSIONS or (
        content_type and content_type.startswith("video/")
    ):
        return "video"
    if suffix in AUDIO_EXTENSIONS or (
        content_type and content_type.startswith("audio/")
    ):
        return "audio"
    if suffix in TEXT_EXTENSIONS or (content_type and content_type.startswith("text/")):
        return "text"
    if suffix in DOCUMENT_EXTENSIONS or content_type in (
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ):
        return "document"
    return "unknown"


def extract_video_frames(video_bytes: bytes, max_frames: int = 5) -> List[Image.Image]:
    """
    Extract representative frames from video bytes.
    
    Args:
        video_bytes: Raw video file bytes
        max_frames: Maximum number of frames to extract (default 5)
    
    Returns:
        List of PIL Images
    """
    if not HAVE_CV2:
        raise RuntimeError("OpenCV not available for video processing")
    
    # Write to temp file (cv2 needs file path)
    import tempfile
    with tempfile.NamedTemporaryFile(suffix='.mp4', delete=False) as tmp:
        tmp.write(video_bytes)
        tmp_path = tmp.name
    
    try:
        cap = cv2.VideoCapture(tmp_path)
        if not cap.isOpened():
            raise RuntimeError("Could not open video file")
        
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        if total_frames <= 0:
            raise RuntimeError("Could not determine video frame count")
        
        # Extract frames evenly distributed throughout video
        frames = []
        indices = [int(total_frames * i / (max_frames + 1)) for i in range(1, max_frames + 1)]
        
        for idx in indices:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ret, frame = cap.read()
            if ret:
                # Convert BGR to RGB
                frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                pil_image = Image.fromarray(frame_rgb)
                frames.append(pil_image)
        
        cap.release()
        return frames
        
    finally:
        # Clean up temp file
        try:
            os.unlink(tmp_path)
        except:
            pass


def truncate_text_payload(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace")
    if len(text) <= MAX_TEXT_CHARS:
        return text
    return text[:MAX_TEXT_CHARS] + "\n\n[Truncated for analysis]"


def normalize_key(key: str) -> str:
    return key.strip().lower().replace(" ", "_")


class Config:
    """Configuration for LocalCura."""

    def __init__(self) -> None:
        base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/api")
        self.ollama_base_url = base_url
        # The instruct variant, not the bare tag: qwen3-vl:8b is the
        # thinking-trained variant which burns 2k-8k+ tokens per request on
        # unsuppressible hidden reasoning (think:false cannot untrain it),
        # intermittently exhausting the output budget and producing empty
        # responses. The instruct variant answers directly — measured 14x
        # fewer output tokens for identical extraction quality.
        self.ollama_model = os.getenv("OLLAMA_MODEL", "qwen3-vl:8b-instruct")
        self.eagle_library_path = os.getenv("EAGLE_LIBRARY_PATH")
        self.photography_template_path = Path(
            os.getenv("PHOTOGRAPHY_TEMPLATE", "templates/photography_template")
        )
        self.audio_template_path = Path(os.getenv("AUDIO_TEMPLATE", "templates/audio_template"))
        self.text_template_path = Path(os.getenv("TEXT_TEMPLATE", "templates/text_template"))
        self.video_template_path = Path(os.getenv("VIDEO_TEMPLATE", "templates/video_template"))
        self.rename_template_path = Path(
            os.getenv("RENAME_TEMPLATE", "templates/rename_template")
        )


class OllamaClient:
    """Thin wrapper around the Ollama chat endpoint."""

    def __init__(self, cfg: Config, check_model_on_init: bool = True):
        self.cfg = cfg
        if check_model_on_init and os.getenv("LOCALCURA_SKIP_MODEL_CHECK", "").lower() not in ("1", "true"):
            # Run model check in background so server startup is not blocked by a model pull
            threading.Thread(target=self._ensure_model_exists, daemon=True).start()

    def _ensure_model_exists(self) -> None:
        """Check if model exists, if not, pull it."""
        try:
            logger.info("Checking if model %s exists...", self.cfg.ollama_model)
            tags_url = f"{self.cfg.ollama_base_url}/tags"
            resp = requests.get(tags_url, timeout=5)

            needs_pull = True
            if resp.status_code == 200:
                models = resp.json().get("models", [])
                for m in models:
                    if m.get("name") == self.cfg.ollama_model:
                        needs_pull = False
                        break

            if needs_pull:
                logger.info("Model %s not found. Pulling...", self.cfg.ollama_model)
                pull_url = f"{self.cfg.ollama_base_url}/pull"
                resp = requests.post(
                    pull_url,
                    json={"name": self.cfg.ollama_model, "stream": False},
                    timeout=1800,
                )
                if resp.status_code == 200:
                    logger.info("Successfully pulled model.")
                else:
                    logger.error("Failed to pull model: %s", resp.text)
            else:
                logger.info("Model found.")

        except Exception as e:
            logger.error("Error ensuring model exists: %s", e)

    def _invoke_chat(
        self, prompt: str, user_payload: Dict[str, Any], model: Optional[str] = None
    ) -> Dict[str, Any]:
        base = self.cfg.ollama_base_url.rstrip("/")
        if not base.endswith("/api"):
            base += "/api"
        url = f"{base}/chat"
        active_model = model or self.cfg.ollama_model

        payload = {
            "model": active_model,
            "stream": False,
            "format": "json",
            # Thinking-capable models (qwen3-vl, qwen3.x) burn their generation
            # budget on hidden reasoning; combined with format=json this can
            # leave zero tokens for actual content — empty responses that fail
            # JSON parsing. Thinking adds nothing for structured extraction.
            "think": os.getenv("OLLAMA_THINK", "false").lower() == "true",
            "messages": [
                {"role": "system", "content": prompt},
                user_payload,
            ],
            "options": {
                "temperature": float(os.getenv("OLLAMA_TEMPERATURE", "0.1")),
                # Multi-frame video analysis sends several images; each consumes
                # vision tokens, and truncated output breaks JSON parsing.
                # Input (prompt + document text + vision tokens) plus worst-case
                # thinking burn can total 10k+ tokens — at 8192 the window
                # itself runs out before content starts, no matter how large
                # num_predict is. 16k covers dense documents with headroom;
                # qwen3-vl's native context is far larger.
                "num_ctx": int(os.getenv("OLLAMA_NUM_CTX", "16384")),
                # Thinking models can burn 1500-2500+ tokens on hidden
                # reasoning before content starts — and the think/disable
                # flag is not honored by all model templates. The budget must
                # cover worst-case reasoning PLUS the JSON payload or content
                # is truncated to nothing. Headroom is free: the cap only
                # binds when generation actually runs long.
                "num_predict": int(os.getenv("OLLAMA_NUM_PREDICT", "8192")),
            },
        }

        # Empty or unparseable output is usually transient (thinking-model
        # budget exhaustion, sampling degeneracy), so retry once with a small
        # temperature bump to break deterministic repetition.
        max_attempts = 2
        last_content = ""
        for attempt in range(max_attempts):
            if attempt > 0:
                payload["options"]["temperature"] = min(
                    1.0, payload["options"]["temperature"] + 0.2
                )
                logger.info("Retrying Ollama request (attempt %d)...", attempt + 1)
            try:
                logger.info(
                    "Sending request to Ollama at %s (model: %s)...",
                    url,
                    active_model,
                )
                # Aligned with Ollama defaults: NUM_PARALLEL=1 means sequential processing
                # 120s timeout allows for slower vision model inference on large images
                response = requests.post(url, json=payload, timeout=300)

                if response.status_code != 200:
                    # Handle specific Ollama error codes for better client retry logic
                    if response.status_code == 503:
                        logger.warning("Ollama queue full (503): %s", response.text)
                        return {
                            "error": "Ollama queue full (503) - retry later",
                            "retryable": True,
                            "status": 503,
                        }
                    elif response.status_code == 504:
                        logger.warning("Ollama timeout (504): %s", response.text)
                        return {
                            "error": "Ollama timeout (504) - retry later",
                            "retryable": True,
                            "status": 504,
                        }
                    else:
                        logger.error("Ollama Error %s: %s", response.status_code, response.text)
                        return {
                            "error": f"Ollama HTTP {response.status_code}",
                            "raw": response.text,
                        }

                result = response.json()
                content = result.get("message", {}).get("content", "") or ""
                # Some model/ollama combinations inline reasoning as
                # <think>...</think> inside content instead of using the
                # separate thinking field — strip it before JSON parsing.
                if "<think>" in content:
                    # Complete blocks first, then any unclosed trailing block
                    # (truncated reasoning — a no-op when none exists).
                    content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL)
                    content = re.sub(r"<think>.*$", "", content, flags=re.DOTALL).strip()
                last_content = content

                try:
                    data = json.loads(content)
                    if not data:
                        raise json.JSONDecodeError("empty JSON object", content, 0)
                    logger.info("Ollama raw response keys: %s", list(data.keys()))
                    return data
                except json.JSONDecodeError:
                    # Upstream ollama parser bug (#20445): the qwen3-vl parser
                    # starts in thinking state regardless of think=false, so a
                    # plain (non-reasoning) answer can be misfiled entirely
                    # into the thinking field with content left empty. Recover
                    # by scanning thinking for a JSON object before retrying.
                    thinking = result.get("message", {}).get("thinking", "") or ""
                    recovered = None
                    if thinking:
                        start = thinking.find("{")
                        end = thinking.rfind("}")
                        if start != -1 and end > start:
                            try:
                                candidate = json.loads(thinking[start:end + 1])
                                if isinstance(candidate, dict) and candidate:
                                    recovered = candidate
                            except json.JSONDecodeError:
                                recovered = None
                    if recovered is not None:
                        logger.info(
                            "Recovered analysis from thinking field (ollama parser misclassification)"
                        )
                        return recovered
                    logger.warning(
                        "Failed to parse JSON from Ollama (attempt %d/%d). Raw: %s",
                        attempt + 1,
                        max_attempts,
                        content[:300],
                    )
                    continue

            except requests.exceptions.Timeout:
                logger.error("Ollama request timed out after 300s")
                return {
                    "error": "Request timeout (300s) - Ollama may be busy",
                    "retryable": True,
                    "status": 504,
                }
            except requests.exceptions.ConnectionError as e:
                logger.error(f"Ollama connection error: {e}")
                return {
                    "error": f"Connection error - Ollama may not be running: {e}",
                    "retryable": False,
                }
            except Exception as e:
                logger.error("Ollama inference failed: %s", e)
                return {"error": str(e)}

        logger.error("Ollama produced no parseable JSON after %d attempts", max_attempts)
        return {
            "error": "Invalid JSON response after retries",
            "raw": last_content[:500],
            "retryable": True,
        }

    def analyze_image(
        self, image: Image.Image, prompt: str, model: Optional[str] = None,
        filename: Optional[str] = None,
    ) -> Dict[str, Any]:
        user_text = "Analyze this image."
        if filename:
            user_text += f" The original filename is '{filename}' (without extension)."
        return self.analyze_images([image], prompt, user_text=user_text, model=model)

    def analyze_images(
        self,
        images: List[Image.Image],
        prompt: str,
        user_text: str = "Analyze these images.",
        model: Optional[str] = None,
    ) -> Dict[str, Any]:
        encoded = []
        for image in images:
            buffered = BytesIO()
            image.save(buffered, format="JPEG")
            encoded.append(base64.b64encode(buffered.getvalue()).decode("utf-8"))
        return self._invoke_chat(
            prompt,
            {"role": "user", "content": user_text, "images": encoded},
            model=model,
        )

    def analyze_text(
        self, text: str, prompt: str, model: Optional[str] = None
    ) -> Dict[str, Any]:
        return self._invoke_chat(
            prompt,
            {
                "role": "user",
                "content": f"Analyze this text and follow the template strictly:\n\n{text}",
            },
            model=model,
        )


class LocalCuraApp:
    """Main application logic."""

    def __init__(self):
        self.cfg = Config()
        self.client = OllamaClient(self.cfg)
        self.photography_template = load_json_template(
            self.cfg.photography_template_path
        )
        self.audio_template = load_json_template(self.cfg.audio_template_path)
        self.text_template = load_json_template(self.cfg.text_template_path)
        self.video_template = load_json_template(self.cfg.video_template_path)
        self.rename_template = load_json_template(self.cfg.rename_template_path)

    def process_file(
        self, filepath: Path, options: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Process a local file."""
        try:
            contents = filepath.read_bytes()
            return self._process_blob(filepath.name, contents, None, options=options)
        except Exception as e:
            logger.error("Error processing file %s: %s", filepath, e)
            return {"error": str(e)}

    def process_upload(
        self, file: UploadFile, options: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Process an uploaded file."""
        try:
            contents = file.file.read()
            return self._process_blob(file.filename, contents, file.content_type, options=options)
        except Exception as e:
            logger.error("Error processing upload: %s", e)
            return {"error": str(e)}

    def _process_blob(
        self,
        filename: str,
        contents: bytes,
        content_type: Optional[str],
        options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        opts = options or {}
        model_override = opts.get("model") or None
        enable_compression = opts.get("enable_compression", True)
        extract_metadata = opts.get(
            "extract_metadata",
            os.getenv("EXTRACT_METADATA", "true").lower() == "true",
        )
        extract_colors = opts.get(
            "extract_colors",
            os.getenv("EXTRACT_COLORS", "true").lower() == "true",
        )
        verify_tags = opts.get("verify_tags", True)
        max_tags = int(opts.get("max_tags") or os.getenv("MAX_TAGS", "30"))
        nsfw_detection = opts.get("nsfw_detection", True)
        aesthetic_scoring = opts.get(
            "aesthetic_scoring",
            os.getenv("AESTHETIC_SCORING", "true").lower() == "true",
        )
        cache_opts = {
            "model": model_override or self.cfg.ollama_model,
            "extract_metadata": extract_metadata,
            "extract_colors": extract_colors,
            "verify_tags": verify_tags,
            "max_tags": max_tags,
            "aesthetic_scoring": aesthetic_scoring,
            # backstop results must never be served from pre-backstop cache entries
            "nsfw_backstop": nsfw_detection,
        }

        media_kind = determine_media_kind(filename or "", content_type)

        # Library vocabulary the frontend learns over time; a soft preference,
        # deliberately excluded from the cache key so vocab drift doesn't
        # invalidate cached analyses.
        preferred_tags = [str(t) for t in (opts.get("preferred_tags") or [])][:50]

        def with_vocabulary(base_prompt: str) -> str:
            if not preferred_tags:
                return base_prompt
            return base_prompt + (
                "\n\nEXISTING LIBRARY VOCABULARY: The user's library already uses "
                "these tags. Prefer these exact terms over synonyms whenever they "
                "accurately apply: " + ", ".join(preferred_tags)
            )

        # Check cache (skip for text since contents may vary by read mode)
        if media_kind != "text":
            cached = _get_cached(contents, cache_opts)
            if cached:
                logger.info("Cache hit for %s", filename)
                # Sanitize cached tags in case they were stored with old prefixes
                result = dict(cached)
                if "tags" in result and isinstance(result["tags"], list):
                    result["tags"] = sanitize_tags(result["tags"])
                return {**result, "cached": True}

        # Validate file size
        if not validate_file_size(contents):
            size_mb = len(contents) / (1024 * 1024)
            logger.warning("File %s too large (%.1f MB > %d MB limit)", 
                          filename, size_mb, MAX_FILE_SIZE_MB)
            return {
                "file": filename,
                "media_kind": media_kind,
                "error": f"File too large ({size_mb:.1f} MB > {MAX_FILE_SIZE_MB} MB limit)",
                "retryable": False,
            }
        
        prompt = with_vocabulary(self._build_prompt(media_kind, filename))

        if media_kind == "image":
            try:
                image = Image.open(BytesIO(contents)).convert("RGB")
                # Compress large images before sending to LLM
                if enable_compression:
                    image = compress_image_if_needed(image)
                
                # Extract ComfyUI metadata if enabled
                metadata = {}
                if extract_metadata:
                    import tempfile
                    with tempfile.NamedTemporaryFile(suffix=Path(filename).suffix, delete=False) as tmp:
                        tmp.write(contents)
                        tmp_path = tmp.name
                    try:
                        metadata = MetadataExtractor.extract_comfyui_metadata(Path(tmp_path))
                    finally:
                        try:
                            os.unlink(tmp_path)
                        except:
                            pass
                
                analysis = self.client.analyze_image(image, prompt, model=model_override, filename=Path(filename).stem)
                result = self._format_result(filename, analysis, media_kind)

                # Measured CLIP aesthetic score overrides the LLM's invented one
                if aesthetic_scoring:
                    self._apply_real_aesthetic(result, [image])

                # Extract color palette
                if extract_colors:
                    cv = ColorExtractor(n_dominant=5)
                    result["color_palette"] = cv.extract(image)
                
                # Apply 3-layer tag verification
                if verify_tags and "tags" in result:
                    verifier = TagVerifier(
                        max_tags=max_tags,
                        min_len=int(os.getenv("MIN_TAG_LENGTH", "2")),
                        max_len=int(os.getenv("MAX_TAG_LENGTH", "25")),
                    )
                    result["verified_tags"] = verifier.verify(result["tags"])
                    result["tags"] = result["verified_tags"]["cleaned"]
                
                result["metadata"] = metadata
                # Final sanitize pass on tags before caching and returning
                if "tags" in result and isinstance(result["tags"], list):
                    result["tags"] = sanitize_tags(result["tags"])[:max_tags]
                if "verified_tags" in result and isinstance(result["verified_tags"], dict):
                    cleaned = result["verified_tags"].get("cleaned", [])
                    result["verified_tags"]["cleaned"] = sanitize_tags(cleaned)[:max_tags]
                if nsfw_detection:
                    self._apply_nsfw_backstop(result, [image])
                _set_cached(contents, result, cache_opts)
                return result
            except Exception as e:
                logger.error("Error processing image %s: %s", filename, e)
                return {
                    "file": filename,
                    "media_kind": media_kind,
                    "error": f"Image processing failed: {str(e)}",
                    "retryable": False,
                }

        if media_kind == "text":
            text_payload = truncate_text_payload(contents)
            analysis = self.client.analyze_text(text_payload, prompt, model=model_override)
            result = self._format_result(filename, analysis, media_kind)
            if "tags" in result and isinstance(result["tags"], list):
                result["tags"] = sanitize_tags(result["tags"])[:max_tags]
            _set_cached(contents, result, cache_opts)
            return result

        if media_kind == "document":
            if extract_document is None:
                return {
                    "file": filename,
                    "media_kind": media_kind,
                    "error": "Document processing requires pypdfium2 and python-docx",
                    "retryable": False,
                }
            try:
                extracted = extract_document(filename, contents)
                if "error" in extracted:
                    return {
                        "file": filename,
                        "media_kind": media_kind,
                        "error": extracted["error"],
                        "retryable": False,
                    }

                if is_text_rich(extracted):
                    # Text-rich document: analyze the extracted text
                    text_payload = extracted["text"][:MAX_TEXT_CHARS]
                    if len(extracted["text"]) > MAX_TEXT_CHARS:
                        text_payload += "\n\n[Truncated for analysis]"
                    doc_prompt = with_vocabulary(self._build_prompt("text", filename))
                    analysis = self.client.analyze_text(text_payload, doc_prompt, model=model_override)
                    result = self._format_result(filename, analysis, media_kind)
                    result["extraction"] = "text"
                elif extracted.get("first_page_image") is not None:
                    # Scanned/visual PDF: analyze a render of the first page
                    doc_prompt = with_vocabulary(self._build_prompt("image", filename))
                    image = compress_image_if_needed(extracted["first_page_image"])
                    analysis = self.client.analyze_image(image, doc_prompt, model=model_override, filename=Path(filename).stem)
                    result = self._format_result(filename, analysis, media_kind)
                    result["extraction"] = "visual"
                else:
                    return {
                        "file": filename,
                        "media_kind": media_kind,
                        "error": "Document has no extractable text or renderable pages",
                        "retryable": False,
                    }

                if extracted.get("pages"):
                    result["pages"] = extracted["pages"]
                if "tags" in result and isinstance(result["tags"], list):
                    result["tags"] = sanitize_tags(result["tags"])[:max_tags]
                _set_cached(contents, result, cache_opts)
                return result
            except Exception as e:
                logger.error("Error processing document %s: %s", filename, e)
                return {
                    "file": filename,
                    "media_kind": media_kind,
                    "error": f"Document processing failed: {str(e)}",
                    "retryable": False,
                }

        if media_kind == "video":
            if not HAVE_CV2:
                return {
                    "file": filename,
                    "media_kind": media_kind,
                    "error": "Video processing requires OpenCV (cv2). Install with: pip install opencv-python-headless",
                    "retryable": False,
                }
            try:
                # Extract frames from video
                frames = extract_video_frames(contents, max_frames=5)
                if not frames:
                    return {
                        "file": filename,
                        "media_kind": media_kind,
                        "error": "Could not extract frames from video",
                        "retryable": False,
                    }
                
                # Analyze all frames in one multi-image call (Ollama accepts
                # multiple images per message) — ~5x faster than per-frame calls.
                frames = [compress_image_if_needed(f) for f in frames]
                user_text = (
                    f"These are {len(frames)} frames sampled in chronological order "
                    "from a single video. Analyze the video as a whole based on all frames."
                )
                analysis = self.client.analyze_images(
                    frames,
                    prompt,
                    user_text=user_text + f" The original filename is '{Path(filename).stem}' (without extension).",
                    model=model_override,
                )

                if "error" in analysis:
                    # Fall back to per-frame analysis for models/endpoints that
                    # reject multi-image messages.
                    logger.info(
                        "Multi-frame analysis failed for %s (%s); falling back to per-frame",
                        filename, analysis.get("error"),
                    )
                    all_analyses = []
                    for i, frame in enumerate(frames):
                        logger.info("Analyzing video frame %d/%d for %s", i+1, len(frames), filename)
                        frame_analysis = self.client.analyze_image(frame, prompt, model=model_override, filename=Path(filename).stem)
                        all_analyses.append(frame_analysis)
                    analysis = self._merge_video_analyses(all_analyses)

                result = self._format_result(filename, analysis, media_kind)
                if aesthetic_scoring:
                    self._apply_real_aesthetic(result, frames)
                if nsfw_detection:
                    self._apply_nsfw_backstop(result, frames)
                if "tags" in result and isinstance(result["tags"], list):
                    result["tags"] = sanitize_tags(result["tags"])[:max_tags]
                _set_cached(contents, result, cache_opts)
                return result

            except Exception as e:
                logger.error("Error processing video %s: %s", filename, e)
                return {
                    "file": filename,
                    "media_kind": media_kind,
                    "error": f"Video processing failed: {str(e)}",
                    "retryable": False,
                }

        if media_kind == "audio":
            try:
                audio_info = extract_audio_metadata(filename, contents)
                text_payload = audio_info["text"]

                # Signal-level analysis: measured tempo/key/loudness/brightness
                # give the LLM real evidence instead of filename numerology.
                signal_result = None
                if analyze_audio_bytes is not None:
                    signal_result = analyze_audio_bytes(contents)
                    if signal_result and "summary" in signal_result:
                        text_payload += (
                            "\n\nMeasured signal-level analysis "
                            "(these are real measurements — trust them over inference):\n"
                            + signal_result["summary"]
                        )

                prompt = with_vocabulary(self._build_prompt(media_kind, filename))
                analysis = self.client.analyze_text(text_payload, prompt, model=model_override)
                result = self._format_result(filename, analysis, media_kind)
                result["audio_metadata"] = audio_info["metadata"]
                if signal_result and "features" in signal_result:
                    result["audio_features"] = signal_result["features"]
                if "tags" in result and isinstance(result["tags"], list):
                    result["tags"] = sanitize_tags(result["tags"])[:max_tags]
                _set_cached(contents, result, cache_opts)
                return result
            except Exception as e:
                logger.error("Error processing audio %s: %s", filename, e)
                return {
                    "file": filename,
                    "media_kind": media_kind,
                    "error": f"Audio processing failed: {str(e)}",
                    "retryable": False,
                }

        result = {
            "file": filename,
            "media_kind": media_kind,
            "error": "Unsupported media type",
            "retryable": False,
        }
        _set_cached(contents, result)
        return result

    def _apply_nsfw_backstop(self, result, frames):
        """Inject the 'nsfw' tag when the dedicated classifier fires confidently,
        even if the VLM missed it. Recall backstop so downstream folder rules
        keyed on the tag stay reliable."""
        if nsfw_classifier is None or "tags" not in result:
            return
        verdict = nsfw_classifier.classify_frames(frames)
        if not verdict:
            return
        result["nsfw"] = verdict
        if verdict["is_nsfw"] and "nsfw" not in result["tags"]:
            result["tags"].append("nsfw")
            logger.info(
                "NSFW backstop fired for %s (score %.3f)",
                result.get("file", "?"), verdict["score"],
            )


    def _apply_real_aesthetic(self, result: Dict[str, Any], images: List[Image.Image]) -> None:
        """Replace the LLM-invented aesthetic score with the measured CLIP one.

        Only applies when the scorer loads successfully; otherwise the
        LLM-reported score stands and the source stays 'llm'.
        """
        if get_scorer is None or not images:
            return
        try:
            scorer = get_scorer()
            scores = scorer.score_batch(images)
            if scores:
                result["aesthetic"] = round(sum(scores) / len(scores), 1)
                result["aesthetic_source"] = "clip"
        except Exception as e:
            logger.warning("Aesthetic scoring skipped: %s", e)

    def _build_prompt(self, media_kind: str, filename: Optional[str] = None) -> str:
        stem = Path(filename).stem if filename else None
        if media_kind == "text":
            return render_prompt_from_template(self.text_template, self.rename_template, filename=stem)
        if media_kind == "audio":
            return render_prompt_from_template(self.audio_template, self.rename_template, filename=stem)
        if media_kind == "video":
            return render_prompt_from_template(self.video_template, self.rename_template, filename=stem)
        return render_prompt_from_template(
            self.photography_template, self.rename_template, filename=stem
        )

    def _merge_video_analyses(self, analyses: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Merge analyses from multiple video frames into a single result."""
        if not analyses:
            return {}
        
        merged = {
            "description": "",
            "subjects": [],
            "genre": [],
            "cinematography": [],
            "production_quality": [],
        }
        
        # Collect all unique values from all frames
        all_subjects = set()
        all_genres = set()
        all_cinematography = set()
        all_production = set()
        descriptions = []
        
        for analysis in analyses:
            norm = self._normalize_analysis(analysis)
            
            # Merge subjects
            subjects = norm.get("subjects", [])
            if isinstance(subjects, str):
                subjects = [s.strip() for s in subjects.split(",") if s.strip()]
            if isinstance(subjects, list):
                all_subjects.update(subjects)
            
            # Merge other fields
            genre = norm.get("genre", [])
            if isinstance(genre, str):
                genre = [genre]
            all_genres.update(genre)
            
            cinematography = norm.get("cinematography", [])
            if isinstance(cinematography, str):
                cinematography = [cinematography]
            all_cinematography.update(cinematography)
            
            production = norm.get("production_quality", [])
            if isinstance(production, str):
                production = [production]
            all_production.update(production)
            
            # Collect descriptions
            if norm.get("description"):
                descriptions.append(norm["description"])
        
        # Build merged result
        merged["subjects"] = sorted(all_subjects)
        merged["genre"] = sorted(all_genres)[:3]  # Top 3 genres
        merged["cinematography"] = sorted(all_cinematography)[:5]  # Top 5 cinematography tags
        merged["production_quality"] = sorted(all_production)[:3]
        
        # Create combined description
        if descriptions:
            # Use first description as base, mention it's from multiple frames
            merged["description"] = descriptions[0]
            if len(descriptions) > 1:
                merged["description"] += f" (Analyzed across {len(descriptions)} representative frames)"
        
        return merged

    def _format_result(
        self, filename: str, analysis: Dict[str, Any], media_kind: str
    ) -> Dict[str, Any]:
        # An analysis-level failure must surface as a top-level error so batch
        # accounting is honest — otherwise the item is silently "processed"
        # with empty tags and the user never knows nothing was written.
        if "error" in analysis:
            err = {
                "file": filename,
                "media_kind": media_kind,
                "error": analysis["error"],
            }
            if analysis.get("retryable"):
                err["retryable"] = True
            if analysis.get("status"):
                err["status"] = analysis["status"]
            return err
        normalized = self._normalize_analysis(analysis)
        tags = self._extract_tags(normalized)

        # Compute aesthetic score (0-10) if available or inferred
        aesthetic = 0.0
        if "aesthetic_score" in normalized:
            try:
                aesthetic = float(normalized["aesthetic_score"])
            except (ValueError, TypeError):
                aesthetic = 0.0
        elif "quality" in normalized:
            # Heuristic: map quality descriptors to score
            quality_map = {"excellent": 9, "high": 7, "good": 6, "average": 5, "low": 3, "poor": 2}
            q = str(normalized["quality"]).lower()
            aesthetic = quality_map.get(q, 5)

        return {
            "file": filename,
            "media_kind": media_kind,
            "tags": tags,
            "analysis": normalized,
            "suggested_name": normalized.get("suggested_name"),
            "description": normalized.get("description") or normalized.get("synopsis"),
            "aesthetic": round(aesthetic, 1),
            "aesthetic_source": "llm",
        }

    @staticmethod
    def _normalize_analysis(data: Dict[str, Any]) -> Dict[str, Any]:
        normalized: Dict[str, Any] = {}
        for key, value in data.items():
            norm_key = normalize_key(key)
            if norm_key == "subjects" and isinstance(value, str):
                value = [s.strip() for s in value.split(",") if s.strip()]
            normalized[norm_key] = value
        return normalized

    @staticmethod
    def _extract_tags(analysis: Dict[str, Any]) -> list[str]:
        collected = []
        for field in TAG_FIELDS:
            value = analysis.get(field)
            if isinstance(value, list):
                collected.extend(value)
            elif isinstance(value, str):
                collected.append(value)

        # Strip common prefix patterns that the LLM may have added
        # e.g., "Subject: black top" -> "black top"
        PREFIX_PATTERNS = [
            r"^Subject:\s*",
            r"^Genre:\s*",
            r"^Lighting:\s*",
            r"^Color/Tone:\s*",
            r"^Time/Season:\s*",
            r"^Similar Artist:\s*",
            r"^Cinematography:\s*",
            r"^Production:\s*",
            r"^Mood:\s*",
            r"^Instrumentation:\s*",
            r"^Structure:\s*",
            r"^Topic:\s*",
            r"^Tone:\s*",
            r"^Intent:\s*",
            r"^Entity:\s*",
            r"^subjects:\s*",
            r"^genre:\s*",
            r"^lighting:\s*",
            r"^color_and_tone:\s*",
            r"^time_or_season:\s*",
        ]

        cleaned = []
        for tag in collected:
            if not isinstance(tag, str):
                continue
            tag = str(tag).strip()
            if not tag:
                continue
            for pattern in PREFIX_PATTERNS:
                tag = re.sub(pattern, "", tag, flags=re.IGNORECASE)
            tag = tag.strip()
            if tag:
                cleaned.append(tag)

        return sorted({t for t in cleaned})


def sanitize_tags(tag_list: list[str]) -> list[str]:
    """Final safety pass: strip any remaining prefix patterns from tags."""
    # Specific known prefixes
    SPECIFIC_PATTERNS = [
        r"^Subject\s*[:\-]\s*",
        r"^Genre\s*[:\-]\s*",
        r"^Lighting\s*[:\-]\s*",
        r"^Color[/\s]*Tone\s*[:\-]\s*",
        r"^Time[/\s]*Season\s*[:\-]\s*",
        r"^Similar\s*Artist\s*[:\-]\s*",
        r"^Cinematography\s*[:\-]\s*",
        r"^Production\s*[:\-]\s*",
        r"^Mood\s*[:\-]\s*",
        r"^Instrumentation\s*[:\-]\s*",
        r"^Structure\s*[:\-]\s*",
        r"^Topic\s*[:\-]\s*",
        r"^Tone\s*[:\-]\s*",
        r"^Intent\s*[:\-]\s*",
        r"^Entity\s*[:\-]\s*",
        r"^subjects\s*[:\-]\s*",
        r"^genre\s*[:\-]\s*",
        r"^lighting\s*[:\-]\s*",
        r"^color_and_tone\s*[:\-]\s*",
        r"^time_or_season\s*[:\-]\s*",
    ]
    # Catch-all: any word chain (incl. slash-chained categories like
    # "Genre/Lighting: x") followed by a colon, or a spaced hyphen
    # ("Genre - rock"). A bare hyphen is NOT a delimiter — hyphenated
    # compounds like "close-up" and "pour-over" are legitimate tags.
    CATCH_ALL = r"^[A-Za-z][A-Za-z\s/]*?\s*(?::|\s-\s)\s*"
    
    out = []
    for tag in tag_list:
        if not isinstance(tag, str):
            continue
        tag = str(tag).strip()
        if not tag:
            continue
        original = tag
        for pattern in SPECIFIC_PATTERNS:
            tag = re.sub(pattern, "", tag, flags=re.IGNORECASE)
        # Catch-all for any remaining "Word: " prefix
        tag = re.sub(CATCH_ALL, "", tag)
        # VLM hedging qualifiers — "(implied)", "(partially visible)" — are
        # noise in a keyword vocabulary; strip them so 'clouds (implied)'
        # dedupes into plain 'clouds'. Before dedupe, so variants collapse.
        tag = re.sub(r"\s*\([^)]*\)", "", tag)
        tag = tag.strip()
        # Uniform case + ASCII folding across all media paths — the verifier
        # only runs on the image path, so without this document/audio tags
        # kept mixed case while image tags were lowercased. Done after prefix
        # stripping so case-fixing cannot interfere with prefix detection,
        # and before dedupe so "AI" and "ai" collapse to one tag.
        tag = unicodedata.normalize("NFKD", tag).encode("ascii", "ignore").decode("ascii")
        tag = tag.lower().strip()
        if tag and tag not in out:
            out.append(tag)
        elif original != tag:
            logger.debug("sanitize_tags stripped prefix from '%s' -> '%s'", original, tag)
    return out


# -------------------------------------------------------------------------
# CLI & Server
# -------------------------------------------------------------------------

app_instance = LocalCuraApp()

# NOTE: the analysis cache intentionally survives restarts (SQLite-backed).
# Use POST /cache/clear to invalidate it explicitly.

# Create FastAPI app — lifespan prewarms the aesthetic scorer in a daemon
# thread so first-time weight downloads never block a user request.



@asynccontextmanager
async def _lifespan(_app: FastAPI):
    if get_scorer is not None and os.getenv("AESTHETIC_SCORING", "true").lower() == "true":
        def _warm() -> None:
            try:
                scorer = get_scorer()
                scorer.available()  # triggers the lazy load (~900 MB first time)
            except Exception as e:
                logger.warning("Aesthetic scorer prewarm failed: %s", e)

        threading.Thread(target=_warm, daemon=True, name="aesthetic-prewarm").start()
    yield


app = FastAPI(title="LocalCura qwen3-vl", lifespan=_lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost",
        "http://127.0.0.1",
        "http://localhost:8005",
        "http://127.0.0.1:8005",
        "file://",
        "null",
    ],
    allow_methods=["POST", "GET", "OPTIONS"],
    allow_headers=["*"],
)

# Simple API key middleware
API_KEY = os.getenv("COSMICTAGGER_API_KEY", "")

@app.middleware("http")
async def api_key_check(request, call_next):
    # Skip health check and OPTIONS
    if request.url.path == "/health" or request.method == "OPTIONS":
        return await call_next(request)
    if API_KEY:
        header_key = request.headers.get("X-API-Key", "")
        if header_key != API_KEY:
            from fastapi.responses import JSONResponse
            return JSONResponse(
                status_code=403,
                content={"error": "Invalid or missing API key", "success": False}
            )
    return await call_next(request)


@app.get("/health")
def health():
    return {
        "status": "ok",
        "model": app_instance.cfg.ollama_model,
        "server_version": SERVER_VERSION,
        "instance_id": SERVER_INSTANCE_ID,
        "pid": os.getpid(),
        "started_at": SERVER_STARTED_AT,
    }


@app.get("/cache/stats")
def cache_stats():
    return {
        "cached_entries": len(_analysis_cache),
        "max_size": _CACHE_MAX_SIZE,
        "persistent_entries": _db_count(),
        "persistent_max_rows": _CACHE_DB_MAX_ROWS,
    }


@app.post("/cache/clear")
def cache_clear():
    clear_cache()
    return {"status": "cleared"}


class SetModelRequest(BaseModel):
    model: str


@app.post("/set_model")
def set_model(req: SetModelRequest):
    """Hot-swap the active Ollama model without restarting the server.

    Ported from unified-eagle-tagger. The Config object is shared by
    reference with the OllamaClient, so one mutation propagates everywhere.
    """
    if not req.model or not req.model.strip():
        raise HTTPException(status_code=400, detail="model name is required")
    new_model = req.model.strip()
    old_model = app_instance.cfg.ollama_model
    if new_model == old_model:
        return {"ok": True, "previous": old_model, "current": new_model, "changed": False}
    # Verify the model exists in Ollama before committing
    base = app_instance.cfg.ollama_base_url.rstrip("/").removesuffix("/api")
    try:
        resp = requests.get(f"{base}/api/tags", timeout=5)
        installed = [m.get("name", "") for m in resp.json().get("models", [])]
        # ollama accepts both 'name' and 'name:latest' spellings
        if new_model not in installed and f"{new_model}:latest" not in installed:
            raise HTTPException(
                status_code=404,
                detail=f"model '{new_model}' is not installed in Ollama",
            )
    except HTTPException:
        raise
    except Exception:
        pass  # ollama unreachable — allow the swap anyway, errors surface at inference
    app_instance.cfg.ollama_model = new_model
    logger.info("Model switched: %s -> %s", old_model, new_model)
    return {"ok": True, "previous": old_model, "current": new_model, "changed": True}


@app.get("/capabilities")
def get_capabilities():
    """Feature availability map so the UI can adapt instead of failing.

    Ported from unified-eagle-tagger's design; reports localcura features.
    """
    return {
        "server_version": SERVER_VERSION,
        "model": app_instance.cfg.ollama_model,
        "features": {
            "images": True,
            "video": True,
            "audio": True,
            "documents": True,
            "similarity_grouping": True,
            "aesthetic_scoring": True,
            "color_palette": True,
            "comfyui_metadata": True,
            "rename": True,
            "batch_by_paths": True,
            "response_cache": True,
            "hot_model_swap": True,
        },
    }


@app.get("/models")
def list_models():
    """List installed Ollama models with vision capability detection."""
    base = app_instance.cfg.ollama_base_url.rstrip("/").removesuffix("/api")
    try:
        resp = requests.get(f"{base}/api/tags", timeout=5)
        resp.raise_for_status()
        raw = resp.json().get("models", [])
        models = []
        seen_digests = set()
        for m in raw:
            name = m.get("name", "")
            digest = m.get("digest", "")
            # same underlying blob tagged multiple times — keep first spelling only
            if digest and digest in seen_digests:
                continue
            if digest:
                seen_digests.add(digest)
            size = m.get("size", 0)
            size_gb = round(size / (1024 ** 3), 2) if size else 0
            # Authoritative: Ollama /api/show reports a capabilities list that
            # includes 'vision' for VLMs of any architecture (ported from
            # unified-eagle-tagger). Name heuristic is only a fallback.
            is_vision = None
            try:
                show = requests.post(f"{base}/api/show", json={"name": name}, timeout=3)
                if show.status_code == 200:
                    caps = [c.lower() for c in (show.json().get("capabilities") or [])]
                    is_vision = "vision" in caps
            except Exception:
                pass
            if is_vision is None:
                is_vision = any(k in name.lower() for k in ['vl', 'vision', 'llava', 'bakllava', 'moondream', 'cogvlm'])
            models.append({
                "name": name,
                "size_gb": size_gb,
                "vision": is_vision,
                "modified": m.get("modified_at", ""),
            })
        models.sort(key=lambda x: x["size_gb"], reverse=True)
        installed_names = [m["name"] for m in models]
        default_model = app_instance.cfg.ollama_model
        if default_model in installed_names:
            recommended = default_model
        elif f"{default_model}:latest" in installed_names:
            recommended = f"{default_model}:latest"
        else:
            recommended = next((m["name"] for m in models if m["vision"]), None)
        return {
            "models": models,
            "recommended": recommended,
            "current": default_model,
        }
    except Exception as e:
        return {"error": str(e), "models": []}


@app.post("/process")
def process(
    file: UploadFile = File(...),
    options: Optional[str] = Form(None),
):
    parsed_opts: Dict[str, Any] = {}
    if options:
        try:
            parsed_opts = json.loads(options)
        except json.JSONDecodeError:
            parsed_opts = {}
    return app_instance.process_upload(file, options=parsed_opts)


@app.post("/process/batch")
def process_batch(files: List[UploadFile] = File(...)):
    """Process multiple files in one request."""
    results = []
    errors = []
    for file in files:
        try:
            result = app_instance.process_upload(file)
            results.append(result)
            if "error" in result:
                errors.append({"file": file.filename, "error": result["error"]})
        except Exception as e:
            logger.error("Batch processing failed for %s: %s", file.filename, e)
            errors.append({"file": file.filename, "error": str(e)})
            results.append({"file": file.filename, "error": str(e)})
    return {
        "total": len(files),
        "processed": sum(1 for r in results if "error" not in r),
        "errors": errors,
        "results": results,
    }


@app.post("/process/batch/paths")
def process_batch_paths(payload: Dict[str, Any]):
    """Process files by their local file paths."""
    paths = payload.get("paths", [])
    options = payload.get("options") if isinstance(payload.get("options"), dict) else {}
    if not paths:
        return {"total": 0, "results": []}

    results = []
    errors = []
    for p in paths:
        try:
            file_path = Path(p)
            if not file_path.exists():
                errors.append({"path": p, "error": "File not found"})
                results.append({"path": p, "error": "File not found"})
                continue
            result = app_instance.process_file(file_path, options=options)
            result["path"] = p
            results.append(result)
            if "error" in result:
                errors.append({"path": p, "error": result["error"]})
        except Exception as e:
            logger.error("Batch path processing failed for %s: %s", p, e)
            errors.append({"path": p, "error": str(e)})
            results.append({"path": p, "error": str(e)})

    return {
        "total": len(paths),
        "processed": sum(1 for r in results if "error" not in r),
        "errors": errors,
        "results": results,
    }


# -------------------------------------------------------------------------
# Visual Similarity Grouping (Perceptual Hashing)
# -------------------------------------------------------------------------

def compute_perceptual_hash(image: Image.Image, hash_size: int = 8) -> int:
    """Compute average hash (aHash) for image similarity comparison."""
    # Resize to hash_size x hash_size and convert to grayscale
    small = image.convert('L').resize((hash_size, hash_size), Image.LANCZOS)
    # tobytes() is stable across Pillow versions — getdata() is deprecated in 13
    pixels = list(small.tobytes())
    avg = sum(pixels) / len(pixels)
    # Create hash: 1 if pixel > average, else 0
    bits = ''.join('1' if p > avg else '0' for p in pixels)
    return int(bits, 2)

def hamming_distance(hash1: int, hash2: int) -> int:
    """Calculate Hamming distance between two hashes."""
    x = hash1 ^ hash2
    distance = 0
    while x:
        distance += x & 1
        x >>= 1
    return distance

@app.post("/similarity/group")
async def group_similar_images(files: List[UploadFile] = File(...), threshold: int = 8):
    """
    Group visually similar images using perceptual hashing.
    
    Args:
        files: List of image files to analyze
        threshold: Max Hamming distance to consider images similar (default 8)
    
    Returns:
        groups: List of groups, each containing similar image indices
        hashes: List of computed hashes for each image
    """
    hashes = []
    results = []
    
    for file in files:
        try:
            contents = await file.read()
            image = Image.open(BytesIO(contents)).convert("RGB")
            img_hash = compute_perceptual_hash(image)
            hashes.append({
                "filename": file.filename,
                "hash": img_hash,
                "hash_hex": f"{img_hash:016x}"
            })
        except Exception as e:
            logger.error("Failed to hash %s: %s", file.filename, e)
            hashes.append({"filename": file.filename, "hash": None, "error": str(e)})
    
    return _build_group_response(hashes, threshold, len(files))


def _group_hashes(hashes: List[Dict[str, Any]], threshold: int) -> List[Dict[str, Any]]:
    """Group hash entries by Hamming distance. Entries with hash=None are skipped."""
    groups = []
    used = set()

    for i, h1 in enumerate(hashes):
        if i in used or h1.get("hash") is None:
            continue

        group = [i]
        used.add(i)

        for j, h2 in enumerate(hashes[i+1:], start=i+1):
            if j in used or h2.get("hash") is None:
                continue

            distance = hamming_distance(h1["hash"], h2["hash"])
            if distance <= threshold:
                group.append(j)
                used.add(j)

        if len(group) > 1:
            groups.append({
                "indices": group,
                "filenames": [hashes[idx]["filename"] for idx in group],
                "representative": group[0]  # First image as representative
            })
    return groups


def _build_group_response(hashes: List[Dict[str, Any]], threshold: int, total: int) -> Dict[str, Any]:
    groups = _group_hashes(hashes, threshold)
    return {
        "groups": groups,
        "hashes": hashes,
        "threshold": threshold,
        "total_processed": total,
        "similar_groups_found": len(groups),
        "potential_savings": sum(len(g["indices"]) - 1 for g in groups)
    }



def _group_embeddings(entries: List[Dict[str, Any]], cosine_threshold: float) -> List[Dict[str, Any]]:
    """Group entries by CLIP-embedding cosine similarity.

    Entries carry unit-normalized embeddings; semantic near-duplicates
    (same scene, different crop/grade/compression) cluster far better
    than pixel-hash comparison. Entries with embedding=None are skipped.
    """
    groups = []
    used = set()

    def _cos(a, b):
        return sum(x * y for x, y in zip(a, b))  # unit-normalized: dot == cosine

    for i, e1 in enumerate(entries):
        if i in used or e1.get("embedding") is None:
            continue
        group = [i]
        used.add(i)
        for j, e2 in enumerate(entries[i + 1:], start=i + 1):
            if j in used or e2.get("embedding") is None:
                continue
            if _cos(e1["embedding"], e2["embedding"]) >= cosine_threshold:
                group.append(j)
                used.add(j)
        if len(group) > 1:
            groups.append({
                "indices": group,
                "filenames": [entries[idx]["filename"] for idx in group],
                "representative": group[0],
            })
    return groups


@app.post("/similarity/group/paths")
async def group_similar_images_by_paths(payload: Dict[str, Any]):
    """
    Group visually similar images by local file paths — no upload overhead.

    Body: {"paths": [...], "threshold": 8}
    Returns the same shape as /similarity/group, with indices into the paths array.
    """
    paths = payload.get("paths", [])
    threshold = int(payload.get("threshold", 8) or 8)
    cosine_threshold = float(payload.get("cosine_threshold", 0.92) or 0.92)

    images = []
    entries = []
    for p in paths:
        filename = Path(p).name
        try:
            image = Image.open(p).convert("RGB")
            images.append(image)
            entries.append({"filename": filename, "image": image})
        except Exception as e:
            logger.error("Failed to load %s: %s", p, e)
            images.append(None)
            entries.append({"filename": filename, "image": None, "error": str(e)})

    # Preferred path: CLIP embeddings (semantic near-duplicates). Only when
    # the scorer is loaded; otherwise fall back to aHash pixel comparison.
    embeddings = None
    if get_scorer is not None:
        try:
            scorer = get_scorer()
            valid = [e["image"] for e in entries if e["image"] is not None]
            if valid:
                emb_list = scorer.embed_batch(valid)
                if emb_list is not None:
                    embeddings = {}
                    it = iter(emb_list)
                    for idx, e in enumerate(entries):
                        if e["image"] is not None:
                            embeddings[idx] = next(it)
        except Exception as e:
            logger.warning("Embedding similarity unavailable, using aHash: %s", e)

    if embeddings:
        for idx, e in enumerate(entries):
            e["embedding"] = embeddings.get(idx)
            e.pop("image", None)
        groups = _group_embeddings(entries, cosine_threshold)
        return {
            "groups": groups,
            "threshold": cosine_threshold,
            "method": "clip-embedding",
            "total_processed": len(paths),
            "similar_groups_found": len(groups),
            "potential_savings": sum(len(g["indices"]) - 1 for g in groups),
        }

    hashes = []
    for e in entries:
        img = e.pop("image", None)
        if img is not None:
            img_hash = compute_perceptual_hash(img)
            hashes.append({
                "filename": e["filename"],
                "hash": img_hash,
                "hash_hex": f"{img_hash:016x}"
            })
        else:
            hashes.append({"filename": e["filename"], "hash": None, "error": e.get("error")})

    return _build_group_response(hashes, threshold, len(paths))


@app.get("/similarity/hash")
def get_image_hash(file_path: str):
    """Get perceptual hash for a single image file path."""
    try:
        image = Image.open(file_path).convert("RGB")
        img_hash = compute_perceptual_hash(image)
        return {
            "filename": Path(file_path).name,
            "hash": img_hash,
            "hash_hex": f"{img_hash:016x}"
        }
    except Exception as e:
        return {"error": str(e), "filename": file_path}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", type=str, help="Path to image file")
    parser.add_argument("--port", type=int, default=8005, help="Port to run server on")
    parser.add_argument(
        "--start-server", action="store_true", help="Start the API server"
    )
    # Note: 'uvicorn' is typically run from CLI as `uvicorn backend.localcura:app`

    args = parser.parse_args()

    if args.start_server:
        import uvicorn

        # Bind localhost only: the plugin and server always run on the same
        # machine, and 0.0.0.0 would expose the API to the LAN.
        uvicorn.run(app, host="127.0.0.1", port=args.port)
    elif args.file:
        result = app_instance.process_file(Path(args.file))
        print(json.dumps(result, indent=2))
    else:
        # Default behavior if run directly without args might be to start server or print help
        print("Use --start-server to run the backend or --file to process an image.")


if __name__ == "__main__":
    main()
