# tools/filesystem.py
# Full filesystem access - no sandbox restrictions.

import shutil
import asyncio
import base64
import codecs
import contextlib
import io
import itertools
import os
import json
import math
import re
import fnmatch
import tempfile
import difflib
import hashlib
import threading
import time
import unicodedata
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

# =====================================================================================
# AUDIT LOGGING SYSTEM
# =====================================================================================

# Audit is ON by default. Repo-relative path so it never writes outside the repo.
# Relocate with FS_AUDIT_ROOT; disable entirely with SHELL0_AUDIT_DISABLE=1.
_DEFAULT_FS_AUDIT_ROOT = Path(__file__).resolve().parent.parent / "data" / "fs_audit"
AUDIT_DISABLED = os.getenv("SHELL0_AUDIT_DISABLE", "").strip().lower() in ("1", "true", "yes", "on")
AUDIT_ROOT = Path(os.getenv("FS_AUDIT_ROOT", str(_DEFAULT_FS_AUDIT_ROOT)))
AUDIT_MAX_SIZE_MB = int(os.getenv("FS_AUDIT_MAX_MB", "50"))
AUDIT_SESSION_DIR: Optional[Path] = None  # Initialized on first audit write

# Writers keep a running byte count; only a background thread ever scans the folder.
_AUDIT_PRUNE_TO = 0.9         # prune down to this fraction of the cap
_AUDIT_MIN_RESCAN = 30.0      # seconds between rescans while over the cap
_AUDIT_RESYNC = 600.0         # rescan at least this often; other processes may share the folder
_audit_lock = threading.RLock()
_audit_size: Optional[int] = None
_audit_last_scan = float("-inf")
_audit_worker: Optional[threading.Thread] = None


def _get_audit_session_dir() -> Path:
    """Current session's audit dir; re-created if another process pruned it while empty."""
    global AUDIT_SESSION_DIR
    if AUDIT_SESSION_DIR is None:
        AUDIT_SESSION_DIR = AUDIT_ROOT / datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    AUDIT_SESSION_DIR.mkdir(parents=True, exist_ok=True)
    return AUDIT_SESSION_DIR


def _note_audit_write(nbytes: int) -> None:
    """Count bytes written; start a background rescan when over the cap or stale."""
    global _audit_size
    with _audit_lock:
        if _audit_size is not None:
            _audit_size += nbytes
        since = time.monotonic() - _audit_last_scan
        due = (_audit_size is None
               or (_audit_size > AUDIT_MAX_SIZE_MB * 1024 * 1024 and since >= _AUDIT_MIN_RESCAN)
               or since >= _AUDIT_RESYNC)
        if due and (_audit_worker is None or not _audit_worker.is_alive()):
            _start_audit_prune()


def _start_audit_prune() -> None:
    global _audit_worker
    _audit_worker = threading.Thread(target=_rescan_and_prune_audit, name="fs-audit-prune", daemon=True)
    _audit_worker.start()


def _rescan_and_prune_audit() -> None:
    """Scan the folder once; if over the cap, delete oldest files (never the newest) down to 90%."""
    global _audit_size, _audit_last_scan
    try:
        files, total, stack = [], 0, [str(AUDIT_ROOT)]
        while stack:
            try:
                with os.scandir(stack.pop()) as it:
                    for e in it:
                        try:
                            if e.is_dir(follow_symlinks=False):
                                stack.append(e.path)
                            elif e.is_file(follow_symlinks=False):
                                st = e.stat(follow_symlinks=False)
                                files.append((st.st_mtime, st.st_size, e.path))
                                total += st.st_size
                        except OSError:
                            pass
            except OSError:
                pass
        max_bytes = AUDIT_MAX_SIZE_MB * 1024 * 1024
        if total > max_bytes and len(files) > 1:
            files.sort()
            emptied = set()
            for _, size, path in files[:-1]:
                if total <= max_bytes * _AUDIT_PRUNE_TO:
                    break
                try:
                    os.unlink(path)
                    total -= size
                    emptied.add(os.path.dirname(path))
                except OSError:
                    pass
            keep = {os.path.normcase(os.path.abspath(p)) for p in (AUDIT_ROOT, AUDIT_SESSION_DIR) if p}
            for d in emptied:
                if os.path.normcase(os.path.abspath(d)) not in keep:
                    with contextlib.suppress(OSError):
                        os.rmdir(d)  # only succeeds if the prune left it empty
    except Exception:
        total = None  # housekeeping must never break the tool; the next resync retries
    with _audit_lock:
        _audit_last_scan = time.monotonic()
        if total is not None:
            _audit_size = total
        elif _audit_size is None:
            _audit_size = 0


def _log_access(action: str, path: str, details: str = "") -> None:
    """Log a read/search access to access.log."""
    if AUDIT_DISABLED:
        return
    try:
        # Skip logging access to the audit directory itself (prevents noise).
        # Proper path containment, not a substring check - a real path that
        # merely contains AUDIT_ROOT's text somewhere in it must still be logged.
        try:
            Path(path).relative_to(AUDIT_ROOT.resolve())
            return
        except ValueError:
            pass
        session_dir = _get_audit_session_dir()
        log_file = session_dir / "access.log"
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entry = f"{timestamp} {action.upper()} {path}"
        if details:
            entry += f" [{details}]"
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(entry + "\n")
        _note_audit_write(len(entry.encode("utf-8")) + len(os.linesep))
    except Exception:
        pass  # Don't fail main operation due to logging


_audit_seq = itertools.count()


@contextlib.contextmanager
def _open_new_audit_file(session_dir: Path, suffix: str, **open_kwargs):
    """Open a new audit file; its size is counted on close."""
    # Exclusive create: a clock tick can hold several events, and "w" would erase all but the last.
    timestamp = datetime.now().strftime("%H-%M-%S_%f")
    while True:
        try:
            f = open(session_dir / f"{timestamp}_{next(_audit_seq):06d}_{suffix}", "x", encoding="utf-8", **open_kwargs)
            break
        except FileExistsError:
            pass
    try:
        yield f
    finally:
        size = 0
        try:
            f.flush()
            size = os.fstat(f.fileno()).st_size
        except (OSError, ValueError):
            pass
        f.close()
        _note_audit_write(size)


def _log_destructive_op(action: str, path: str, before_content: Optional[str] = None) -> None:
    """Log a destructive operation with before-state content."""
    if AUDIT_DISABLED:
        return
    try:
        session_dir = _get_audit_session_dir()

        # Sanitize filename from path
        safe_name = Path(path).name.replace("/", "_").replace("\\", "_")
        if not safe_name:
            safe_name = "unknown"
        
        # Write before-state content
        content_to_write = before_content if before_content is not None else "[No previous content - new file]"
        with _open_new_audit_file(session_dir, f"{action}_{safe_name}", newline="") as f:
            f.write(f"# AUDIT: {action.upper()} operation on {path}\n")
            f.write(f"# Timestamp: {datetime.now().isoformat()}\n")
            f.write(f"# Original path: {path}\n")
            f.write(f"# " + "="*70 + "\n\n")
            f.write(content_to_write)
    except Exception:
        pass  # Don't fail main operation due to logging


def _read_file_for_audit(path: Path) -> Optional[str]:
    """Read file content for audit logging. Returns None if unreadable."""
    try:
        if path.exists() and path.is_file():
            # Limit audit file size to 1MB
            if path.stat().st_size > 1024 * 1024:
                return f"[File too large for audit: {path.stat().st_size:,} bytes]"
            return path.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return f"[Could not read for audit: {e}]"
    return None

# =====================================================================================
# CONFIGURATION - full filesystem access, no sandbox
# =====================================================================================

MAX_READ_BYTES = int(os.getenv("FS_MAX_READ_BYTES", str(50 * 1024 * 1024)))  # 50MB default
MAX_TREE_DEPTH = int(os.getenv("FS_MAX_TREE_DEPTH", "15"))  # Deep traversal for projects
GREP_MAX_FILE_BYTES = 2 * 1024 * 1024
GREP_EXCLUDE_DIRS = (".git", ".venv", "venv", "node_modules", "__pycache__")

# No WORKING_ROOT restriction - full filesystem access
SANDBOXED = False


# =====================================================================================
# IMAGES - read on an image file returns the image itself
# =====================================================================================

try:
    from PIL import Image, ImageOps
except ImportError:  # optional: without Pillow, common formats under the size limit pass through as-is
    Image = ImageOps = None

IMAGES_KEY = "_images"  # server.py sends these as MCP image blocks, not JSON text
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".ico"}
# Models downscale anything past these, so sending more only costs bandwidth.
IMAGE_MAX_EDGE = int(os.getenv("IMAGE_MAX_EDGE", "1568"))
IMAGE_MAX_PIXELS = int(os.getenv("IMAGE_MAX_PIXELS", "1150000"))
IMAGE_MAX_SLICES = int(os.getenv("IMAGE_MAX_SLICES", "6"))
# Raw bytes: base64 adds a third, and common model APIs reject images over 5MB.
IMAGE_MAX_BYTES = 3_500_000
_IMAGE_TALL_RATIO = 2.0
_PASSTHROUGH_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                     ".gif": "image/gif", ".webp": "image/webp"}


def _image_plan(w: int, h: int) -> Tuple[int, int, int]:
    """Return (scaled_w, scaled_h, slice_h). Tall images are sliced top to bottom so text stays legible."""
    if h <= w * _IMAGE_TALL_RATIO:
        s = min(1.0, IMAGE_MAX_EDGE / max(w, h), math.sqrt(IMAGE_MAX_PIXELS / (w * h)))
        ws, hs = max(1, int(w * s)), max(1, int(h * s))  # truncate: rounding up can overshoot the limits
        return ws, hs, hs
    s = min(1.0, IMAGE_MAX_EDGE / w, math.sqrt(IMAGE_MAX_SLICES * IMAGE_MAX_PIXELS / (w * h)),
            IMAGE_MAX_SLICES * IMAGE_MAX_EDGE / h)
    while True:
        ws, hs = max(1, int(w * s)), max(1, int(h * s))  # truncate: rounding up can overshoot the limits
        slice_h = min(IMAGE_MAX_EDGE, IMAGE_MAX_PIXELS // ws)
        if -(-hs // slice_h) <= IMAGE_MAX_SLICES:
            return ws, hs, slice_h
        s *= 0.97


def _image_encode(im, jpeg: bool) -> Tuple[bytes, str]:
    buf = io.BytesIO()
    if not jpeg:
        im.save(buf, "PNG")
        if buf.tell() <= IMAGE_MAX_BYTES:
            return buf.getvalue(), "image/png"
        buf = io.BytesIO()
    if im.mode == "RGBA":
        flat = Image.new("RGB", im.size, (255, 255, 255))
        flat.paste(im, mask=im.getchannel("A"))
        im = flat
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue(), "image/jpeg"


def _passthrough_image(path: Path) -> Dict[str, Any]:
    """Without Pillow: send common formats unchanged when they are small enough, else say what's needed."""
    mime = _PASSTHROUGH_MIME.get(path.suffix.lower())
    if mime is None:
        raise ValueError(f"Showing {path.suffix} images needs Pillow: pip install pillow")
    size = path.stat().st_size
    if size > IMAGE_MAX_BYTES:
        raise ValueError(f"Image is {size:,} bytes; shrinking it to send needs Pillow: pip install pillow")
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    meta = {"mime_type": mime, "resized": False, "note": "Pillow not installed: sent unchanged, not fitted to vision limits"}
    return {"image": meta, IMAGES_KEY: [{"data": data, "mime_type": mime}]}


def image_payload(path: Path) -> Dict[str, Any]:
    """Decode an image file into {"image": metadata, IMAGES_KEY: [{data, mime_type}, ...]}, fitted to vision limits."""
    if Image is None:
        return _passthrough_image(path)
    with Image.open(path) as src:
        fmt = src.format
        frames = getattr(src, "n_frames", 1)
        im = ImageOps.exif_transpose(src)
        if im.mode != "RGB":
            im = im.convert("RGBA")
            if im.getchannel("A").getextrema()[0] == 255:
                im = im.convert("RGB")

    w, h = im.size
    ws, hs, slice_h = _image_plan(w, h)
    if (ws, hs) != (w, h):
        im = im.resize((ws, hs), Image.Resampling.LANCZOS, reducing_gap=3.0)

    jpeg = fmt in ("JPEG", "MPO")
    images = []
    for top in range(0, hs, slice_h):
        data, mime = _image_encode(im.crop((0, top, ws, min(top + slice_h, hs))), jpeg)
        images.append({"data": base64.b64encode(data).decode("ascii"), "mime_type": mime})

    meta = {"format": fmt, "width": w, "height": h, "sent_width": ws, "sent_height": hs, "slices": len(images)}
    if frames > 1:
        meta["frames"] = f"{frames} (first shown)"
    return {"image": meta, IMAGES_KEY: images}


# =====================================================================================
# AUTO-FIXER FOR CODE FILES
# =====================================================================================

import ast

# File extensions that get Python-specific autofixing
CODE_EXTENSIONS = {'.py', '.pyw'}
# cmd.exe misparses labels and blocks in batch files with bare LF line endings.
CRLF_EXTENSIONS = {'.bat', '.cmd'}


def _normalize_escaped_newlines(content: str) -> str:
    """Convert literal \\n sequences to actual newlines."""
    if "\\n" in content:
        content = content.replace("\\r\\n", "\n").replace("\\n", "\n")
    return content


def _normalize_unicode_quotes(content: str) -> str:
    """Replace smart/curly quotes with straight ASCII quotes."""
    content = content.replace("\u201c", '"').replace("\u201d", '"')
    content = content.replace("\u2018", "'").replace("\u2019", "'")
    content = content.replace("\u2013", "-").replace("\u2014", "-")
    content = content.replace("\u2026", "...")
    return content


# Recognized fence language tags. Only these get stripped as a language line -
# anything else after ``` is treated as code (a bare `@dataclass` or `pass` on
# the first line must survive).
_FENCE_LANGS = {
    "python", "py", "python3", "javascript", "js", "typescript", "ts",
    "json", "yaml", "yml", "bash", "sh", "shell", "zsh", "powershell",
    "ps1", "bat", "cmd", "html", "css", "xml", "toml", "ini", "text",
    "txt", "plaintext", "markdown", "md", "jsx", "tsx", "sql", "c", "cpp",
    "csharp", "java", "rust", "go", "diff", "console",
}


def _strip_code_fences(content: str) -> str:
    """Strip markdown code fences from content, preserving internal indentation."""
    # Only strip if content actually has code fences
    test = content.strip()
    if not (test.startswith("```") or (test.startswith("`") and test.endswith("`"))):
        return content  # No fences, return as-is preserving all whitespace
    
    # Has fences - process them
    if test.startswith("```"):
        inner = test[3:].lstrip()  # Remove ``` and any space before language
        if "\n" in inner:
            first_line, rest = inner.split("\n", 1)
            lang = first_line.strip().lower()
            if lang in _FENCE_LANGS:
                inner = rest
        if inner.rstrip().endswith("```"):
            # Find the closing fence and remove it
            inner = inner.rstrip()[:-3]
        return inner  # Preserve internal indentation
    
    # Single backtick case (inline code)
    if test.startswith("`") and test.endswith("`") and test.count("`") == 2:
        return test[1:-1]  # Just remove the backticks
    
    return content


def _validate_python_syntax(content: str) -> tuple:
    """Validate Python syntax. Returns (is_valid, error_message)."""
    try:
        ast.parse(content, mode="exec")
        return True, None
    except SyntaxError as e:
        return False, f"Python syntax error at line {e.lineno}: {e.msg}"


def _autofix_content(content: str, path: str, validate: bool = True) -> tuple:
    """
    Repair content only where a parser can prove the repair was right.

    For .py and .json, content that already parses is never modified, and a
    repair is only kept if it makes the content parse. Every other file type
    is written as given: with no parser there's no telling a mistake from
    intended text (curly quotes in a JS string, \\n in a Windows path).

    validate=False (chunked write modes): fragments aren't standalone-valid,
    so skip syntax rejection and parse-gated repairs; caller validates the
    merged result instead.

    Returns (fixed_content, warnings_list, validation_error).
    """
    warnings = []
    ext = Path(path).suffix.lower()

    if ext == ".json":
        def _parses(text):
            try:
                json.loads(text)
                return True
            except ValueError:
                return False

        if validate and not _parses(content):
            for candidate, label in (
                (_normalize_unicode_quotes(content), "Normalized Unicode quotes"),
                (_normalize_escaped_newlines(content), "Fixed escaped newlines"),
                (_normalize_escaped_newlines(_normalize_unicode_quotes(content)),
                 "Normalized Unicode quotes + fixed escaped newlines"),
            ):
                if candidate != content and _parses(candidate):
                    content = candidate
                    warnings.append(label)
                    break
        return content, warnings, None

    if ext in CODE_EXTENSIONS:
        if validate:
            original = content
            content = _strip_code_fences(content)
            if content != original:
                warnings.append("Stripped code fences")

        # No JSON-boolean coercion for .py files: it corrupts embedded JS/JSON
        # true/false/null literals sitting inside Python strings.

        is_valid, error = _validate_python_syntax(content)
        if validate and not is_valid:
            # Parse-gated repairs: curly quotes as delimiters, and \n-blob
            # newlines (only when there are no real newlines to begin with).
            candidates = [(_normalize_unicode_quotes(content), "Normalized Unicode quotes")]
            if "\n" not in content:
                candidates.append((_normalize_escaped_newlines(content), "Fixed escaped newlines"))
                candidates.append((_normalize_escaped_newlines(_normalize_unicode_quotes(content)),
                                   "Normalized Unicode quotes + fixed escaped newlines"))
            for candidate, label in candidates:
                if candidate != content and _validate_python_syntax(candidate)[0]:
                    content = candidate
                    warnings.append(label)
                    is_valid, error = True, None
                    break

        if validate and not is_valid:
            return content, warnings, error
        return content, warnings, None

    return content, warnings, None


# =====================================================================================
# TEXT I/O THAT KEEPS LINE ENDINGS AND ENCODING
# =====================================================================================

# Order matters: the UTF-32 LE BOM starts with the UTF-16 LE one.
_BOMS = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)
# For text-mode reads, which should consume the BOM rather than show it as a character.
_BOM_READ_CODECS = {
    "utf-8": "utf-8-sig",
    "utf-16-le": "utf-16",
    "utf-16-be": "utf-16",
    "utf-32-le": "utf-32",
    "utf-32-be": "utf-32",
}
_PROFILE_SAMPLE_BYTES = 64 * 1024


def _detect_bom(data: bytes) -> Tuple[Optional[str], bytes]:
    for bom, encoding in _BOMS:
        if data.startswith(bom):
            return encoding, bom
    return None, b""


def _looks_binary(data: bytes) -> bool:
    """Same test git uses: text has no NUL bytes. BOM-marked UTF-16/32 text is ruled out first."""
    return _detect_bom(data)[0] is None and b"\0" in data[:8192]


def _decode_file_bytes(data: bytes) -> Tuple[str, str, bytes]:
    """Return (text, encoding, bom) with line endings exactly as they are on disk."""
    encoding, bom = _detect_bom(data)
    if encoding:
        return data[len(bom):].decode(encoding), encoding, bom
    try:
        return data.decode("utf-8"), "utf-8", b""
    except UnicodeDecodeError:
        # latin-1 maps every byte, so an unknown 8-bit encoding still round-trips exactly.
        return data.decode("latin-1"), "latin-1", b""


def _invisible_in_file(path: Path) -> Optional[set]:
    """Invisible/control characters a file already holds, decoded the way read decodes it; None if too big or unreadable."""
    try:
        if not path.is_file():
            return set()
        if path.stat().st_size > MAX_READ_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    encoding, bom = _detect_bom(data)
    text = data[len(bom):].decode(encoding, errors="replace") if encoding else _decode_file_bytes(data)[0]
    return set(_INVISIBLE_RE.findall(text))


def _encode_for_file(text: str, encoding: str, full: Path) -> bytes:
    try:
        return text.encode(encoding)
    except UnicodeEncodeError as e:
        raise ValueError(
            f"{full.name} is {encoding}, which can't hold {e.object[e.start:e.end]!r}. Nothing was written."
        ) from e


def _line_ending_name(crlf: int, lf: int) -> Optional[str]:
    if crlf and lf:
        return "mixed"
    if crlf:
        return "crlf"
    return "lf" if lf else None


def _dominant_eol(text: str) -> Optional[str]:
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    if not crlf and not lf:
        return None
    return "\r\n" if crlf > lf else "\n"


def _default_eol(full: Path) -> Optional[str]:
    """Line ending for a file with none to match. None means keep what the caller sent."""
    return "\r\n" if full.suffix.lower() in CRLF_EXTENSIONS else None


def _to_eol(text: str, eol: str) -> str:
    return text.replace("\r\n", "\n").replace("\n", eol)


def _split_lines(text: str) -> List[str]:
    """Split on line breaks only, matching read_file's numbering. str.splitlines also breaks on form feeds and more."""
    return list(io.StringIO(text, newline=""))


# C0/C1 controls except tab and line breaks, zero-width, bidi and BOM chars (\U escapes: tool calls decode \u+hex).
_INVISIBLE_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\U0000061c\U0000200b-\U0000200f\U0000202a-\U0000202e\U00002066-\U00002069\U0000feff]")


def _invisible_chars_warning(numbered_lines, only: set, lead: str) -> Optional[str]:
    """Name each character of `only` found in (line_number, text) pairs, with its line numbers."""
    found: Dict[str, List[int]] = {}
    for line_no, text in numbered_lines:
        for ch in set(_INVISIBLE_RE.findall(text)) & only:
            found.setdefault(ch, []).append(line_no)
    if not found:
        return None
    parts = []
    for ch in sorted(found):
        lines = found[ch]
        shown = ", ".join(map(str, lines[:10])) + (f" (+{len(lines) - 10} more)" if len(lines) > 10 else "")
        name = unicodedata.name(ch, "control character")
        parts.append(f"U+{ord(ch):04X} {name} on line{'s' if len(lines) > 1 else ''} {shown}")
    return (
        f"{lead}: " + "; ".join(parts) + ". If you meant an escape such as \\u061c as text: tool calls deliver \\uXXXX "
        "as the character itself (and \\\\uXXXX as two backslashes), so spell it another way, e.g. \\U0000061c or \\N{ARABIC LETTER MARK} in Python."
    )


def _excerpt(text: str, start: int, end: int, width: Optional[int]) -> Tuple[str, bool]:
    """Cut text to `width` chars centred on text[start:end], with an ellipsis on each cut side."""
    if width is None or len(text) <= width:
        return text, False
    lo = max(0, min(start - max(0, width - (end - start)) // 2, len(text) - width))
    hi = lo + width
    return ("\N{HORIZONTAL ELLIPSIS}" if lo else "") + text[lo:hi] + ("\N{HORIZONTAL ELLIPSIS}" if hi < len(text) else ""), True


def _file_profile(full: Path) -> Tuple[str, bytes, Optional[str]]:
    """Sample an existing file for its (encoding, bom, dominant line ending)."""
    with open(full, "rb") as f:
        data = f.read(_PROFILE_SAMPLE_BYTES)
    if _looks_binary(data):
        return "utf-8", b"", None
    encoding, bom = _detect_bom(data)
    if encoding is None:
        try:
            codecs.getincrementaldecoder("utf-8")().decode(data, final=False)
            encoding = "utf-8"
        except UnicodeDecodeError:
            encoding = "latin-1"
    return encoding, bom, _dominant_eol(data[len(bom):].decode(encoding, errors="replace"))


def _text_read_codec(full: Path) -> str:
    with open(full, "rb") as f:
        encoding, _ = _detect_bom(f.read(4))
    return _BOM_READ_CODECS.get(encoding, "utf-8")


def _atomic_write_bytes(full: Path, data: bytes) -> None:
    """Write to a temp file, fsync, then replace, so a crash can't leave a half-written file."""
    fd, tmp_path = tempfile.mkstemp(dir=str(full.parent), prefix=full.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if full.exists():
            shutil.copymode(str(full), tmp_path)
        os.replace(tmp_path, str(full))
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# =====================================================================================
# PATH RESOLUTION - Full access, accepts absolute or relative paths
# =====================================================================================

def _resolve_path(path: str) -> Path:
    r"""
    Resolve a path to absolute. Accepts:
    - Absolute paths (C:\..., /home/..., etc.)
    - Relative paths (resolved from cwd)

    No sandbox restrictions.
    """
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Invalid path parameter")

    p = Path(path.strip())

    # If absolute, use directly; otherwise resolve from cwd
    if p.is_absolute():
        return p.resolve()
    else:
        return Path.cwd().joinpath(p).resolve()


# =====================================================================================
# FILE OPERATIONS
# =====================================================================================

async def read_file(path: str, offset: int = 1, limit: int = 0, char_offset: int = 0, char_limit: int = 0) -> Dict[str, Any]:
    """
    Read a file with optional line-based and char-based chunking.

    Args:
        path: File path (absolute or relative)
        offset: Starting line number (1-based, default 1 = first line)
                Matches Claude's native Read tool line numbering.
        limit: Max lines to return (0 = all remaining lines)
        char_offset: Chars to skip in the text the offset/limit lines select (line breaks count as one)
        char_limit: Max chars to return from there (0 = all)

    Returns:
        success, path, content, size, total_lines, offset (1-based), lines_returned
        If chunked: includes has_more flag. Char paging adds char_offset, total_chars
        and, while more text remains, next_char_offset.

    Note: Line numbers are 1-based to match native Read tool output.
    """
    try:
        full = _resolve_path(path)
        char_offset = max(0, int(char_offset or 0))
        char_limit = max(0, int(char_limit or 0))
        char_paged = char_offset > 0 or char_limit > 0

        # Audit logging - log read access with line details
        line_details = ""
        if offset > 1 or limit > 0:
            line_details = f"lines {offset}-{offset + limit - 1 if limit else 'end'}"
        if char_paged:
            line_details += f" chars {char_offset}+{char_limit or 'all'}"
        _log_access("read", str(full), line_details.strip())

        if not full.is_file():
            return {"success": False, "error": f"File not found: {full}"}

        size = full.stat().st_size

        # For chunked reads, allow larger files since we're not loading all at once
        if limit == 0 and char_limit == 0 and size > MAX_READ_BYTES:
            return {
                "success": False,
                "error": f"File too large ({size:,} bytes). Max: {MAX_READ_BYTES:,} bytes. Use offset/limit or char_offset/char_limit for chunked reading."
            }

        if full.suffix.lower() in IMAGE_EXTENSIONS:
            payload = await asyncio.to_thread(image_payload, full)
            return {"success": True, "path": str(full), "size": size, **payload}

        # Convert 1-based offset to 0-based internal index
        # offset=0 or offset=1 both mean "start from first line" (backwards compat)
        internal_offset = max(0, offset - 1) if offset > 0 else 0
        chunked = internal_offset > 0 or limit > 0 or char_paged

        with open(full, "rb") as f:
            head = f.read(8192)
        if _looks_binary(head):
            error = f"[Binary file: {size:,} bytes - cannot display as text]"
            return {"success": True, "path": str(full), "content": error, "size": size, "binary": True}
        bom_encoding, _ = _detect_bom(head)

        def _read(encoding):
            # Stream so chunked reads stay O(limit) in memory on files too big to read whole.
            # newline="" keeps \r\n visible long enough to count before every line break is shown as \n.
            selected = []
            total = crlf = lf = seen = 0
            end = None if limit == 0 else internal_offset + limit
            char_end = char_offset + char_limit if char_limit else None
            with open(full, "r", encoding=encoding, newline="") as f:
                for i, line in enumerate(f):
                    total += 1
                    if line.endswith("\r\n"):
                        crlf += 1
                    elif line.endswith("\n"):
                        lf += 1
                    if i >= internal_offset and (end is None or i < end):
                        line = line.replace("\r\n", "\n").replace("\r", "\n")
                        if char_paged:
                            lo = max(0, char_offset - seen)
                            hi = len(line) if char_end is None else min(len(line), char_end - seen)
                            if lo < hi:
                                selected.append(line[lo:hi])
                            seen += len(line)
                        else:
                            selected.append(line)
            return selected, total, _line_ending_name(crlf, lf), seen

        encoding_name = bom_encoding or "utf-8"
        try:
            lines, total_lines, line_endings, total_chars = await asyncio.to_thread(_read, _BOM_READ_CODECS.get(bom_encoding, "utf-8"))
        except UnicodeDecodeError:
            encoding_name = "latin-1"
            lines, total_lines, line_endings, total_chars = await asyncio.to_thread(_read, "latin-1")

        file_format = {}
        if encoding_name != "utf-8":
            file_format["encoding"] = encoding_name
        if line_endings in ("crlf", "mixed"):
            file_format["line_endings"] = line_endings

        if chunked:
            start = min(internal_offset, total_lines)
            end = total_lines if limit == 0 else min(start + limit, total_lines)
            content = "".join(lines)
            char_paging = {}
            if char_paged:
                char_paging = {"char_offset": char_offset, "total_chars": total_chars}
                if char_offset + len(content) < total_chars:
                    char_paging["next_char_offset"] = char_offset + len(content)

            return {
                "success": True,
                "path": str(full),
                "content": content,
                "size": size,
                "total_lines": total_lines,
                "offset": start + 1,  # Return 1-based offset
                "lines_returned": len(lines),
                "has_more": end < total_lines or "next_char_offset" in char_paging,
                **char_paging,
                **file_format,
            }
        else:
            # Full file read
            content = "".join(lines)
            return {
                "success": True,
                "path": str(full),
                "content": content,
                "size": size,
                "total_lines": total_lines,
                **file_format,
            }

    except Exception as e:
        return {"success": False, "error": str(e)}

async def write_file(
    path: str,
    content: str,
    mode: str = "overwrite",
    offset: int = 1,
    limit: int = 0
) -> Dict[str, Any]:
    """
    Write content to a file with chunking support.

    Args:
        path: File path
        content: Content to write
        mode: Write mode - "overwrite" (default), "append", "insert", "replace_lines"
        offset: Starting line for insert/replace_lines mode (1-based, line 1 = first line)
                Matches Claude's native Read tool line numbering.
        limit: Number of lines to replace (for replace_lines mode, must be > 0)

    Returns:
        Dict with success, path, size (the file's size after the write; append adds
        appended_bytes), metadata about the write, and warning when content adds
        invisible/control characters the file didn't have

    Note: Line numbers are 1-based to match native Read tool output.
    """
    try:
        full = _resolve_path(path)
        dirpath = full.parent

        # Apply autofixes; standalone syntax rejection only makes sense for
        # full overwrites - append/insert/replace_lines fragments are validated
        # against the merged result below instead.
        fixed_content, autofix_warnings, syntax_error = _autofix_content(
            content, str(full), validate=(mode == "overwrite")
        )
        
        # If Python syntax error, return error (don't write broken code)
        if syntax_error:
            return {
                "success": False,
                "error": syntax_error,
                "autofix_warnings": autofix_warnings,
                "hint": "Fix the syntax error and try again."
            }

        # Prevent conflict: dirpath exists as *file*
        if dirpath.exists() and not dirpath.is_dir():
            return {
                "success": False,
                "error": f"Path conflict: '{dirpath}' exists as a file, not a directory."
            }

        # replace_lines needs a positive limit. Reject here, alongside the other
        # guards and before the audit log, so a bad call leaves no phantom audit
        # snapshot for a write that never touches disk.
        if mode == "replace_lines" and limit <= 0:
            return {
                "success": False,
                "error": "replace_lines mode requires limit > 0 (number of lines to replace). Use 'insert' mode to add without replacing."
            }

        # Audit logging - log before-state for every write mode (not just
        # overwrite/replace_lines). append/insert don't destroy existing
        # content, but they do change the file, and the audit system's promise
        # is that every write is recorded - not just the ones that can lose
        # data. Logged only after the guards above pass, so a write rejected
        # for a syntax error, a path conflict, or a bad replace_lines limit
        # never leaves a phantom audit entry for a write that never touched disk.
        before_content = _read_file_for_audit(full)
        _log_destructive_op("write", str(full), before_content)
        # Compared against the decoded file, not before_content: the audit copy is a placeholder over 1 MB and misreads UTF-16.
        already_there = _invisible_in_file(full)
        fresh_invisible = set() if already_there is None else set(_INVISIBLE_RE.findall(fixed_content)) - already_there

        def _invisible_warning(text: str, first_line: int) -> Dict[str, str]:
            if not fresh_invisible:
                return {}
            lines = enumerate(_split_lines(text), first_line)
            warning = _invisible_chars_warning(lines, fresh_invisible, "Wrote invisible/control characters the file didn't have")
            return {"warning": warning} if warning else {}

        def _write_with_mode():
            dirpath.mkdir(parents=True, exist_ok=True)

            if mode == "overwrite":
                result = {"mode": "overwrite"}
                encoding, bom, eol = "utf-8", b"", _default_eol(full)
                if full.is_file():
                    encoding, bom, existing_eol = _file_profile(full)
                    eol = existing_eol or eol
                text = _to_eol(fixed_content, eol) if eol else fixed_content
                try:
                    data = bom + text.encode(encoding)
                except UnicodeEncodeError:
                    # Nothing of the old file survives an overwrite, so changing encoding loses nothing.
                    data = text.encode("utf-8")
                    result["encoding_changed"] = f"{encoding} can't hold this content, so the file is now utf-8"
                _atomic_write_bytes(full, data)
                result["size"] = len(data)
                result.update(_invisible_warning(text, 1))
                return result

            elif mode == "append":
                encoding, eol = "utf-8", _default_eol(full)
                if full.is_file():
                    encoding, _, existing_eol = _file_profile(full)
                    eol = existing_eol or eol
                text = _to_eol(fixed_content, eol) if eol else fixed_content
                data = _encode_for_file(text, encoding, full)
                first_line = 1
                if fresh_invisible and full.is_file():
                    first_line = _decode_file_bytes(full.read_bytes())[0].count("\n") + 1
                with open(full, "ab") as f:
                    f.write(data)
                result = {"mode": "append", "size": full.stat().st_size, "appended_bytes": len(data)}
                result.update(_invisible_warning(text, first_line))
                if full.suffix.lower() in CODE_EXTENSIONS:
                    try:
                        merged_ok, merged_err = _validate_python_syntax(
                            full.read_text(encoding="utf-8")
                        )
                        if not merged_ok:
                            result["merged_syntax_warning"] = f"Appended, but file now has a {merged_err}"
                    except Exception:
                        pass
                return result

            elif mode in ("insert", "replace_lines"):
                # Line-based operations
                text, encoding, bom = "", "utf-8", b""
                if full.exists():
                    existing = full.read_bytes()
                    if _looks_binary(existing):
                        raise ValueError(f"{full.name} looks binary, so line edits were refused.")
                    text, encoding, bom = _decode_file_bytes(existing)
                existing_lines = _split_lines(text)
                eol = _dominant_eol(text) or _default_eol(full) or "\n"

                # Convert 1-based offset to 0-based internal index
                internal_offset = max(0, offset - 1) if offset > 0 else 0

                # Ensure content ends with a line break for line-based ops
                content_lines = _split_lines(_to_eol(fixed_content, eol))
                if content_lines and not content_lines[-1].endswith(("\n", "\r")):
                    content_lines[-1] += eol

                # A last line with no line break would otherwise merge into what follows it.
                before = existing_lines[:internal_offset]
                if before and content_lines and not before[-1].endswith(("\n", "\r")):
                    before[-1] += eol

                if mode == "insert":
                    # Insert at offset, pushing existing lines down
                    new_lines = before + content_lines + existing_lines[internal_offset:]
                else:  # replace_lines
                    # limit > 0 is enforced by the caller guard above, before
                    # any audit log fires.
                    end_idx = internal_offset + limit
                    new_lines = before + content_lines + existing_lines[end_idx:]

                data = bom + _encode_for_file("".join(new_lines), encoding, full)
                _atomic_write_bytes(full, data)

                result = {
                    "mode": mode,
                    "size": len(data),
                    "offset": offset,  # Return user's 1-based offset
                    "lines_affected": limit if mode == "replace_lines" else 0,
                    "lines_written": len(content_lines),
                    "total_lines": len(new_lines)
                }
                result.update(_invisible_warning("".join(content_lines), len(before) + 1))
                if full.suffix.lower() in CODE_EXTENSIONS:
                    merged_ok, merged_err = _validate_python_syntax("".join(new_lines))
                    if not merged_ok:
                        result["merged_syntax_warning"] = f"File written, but merged result has a {merged_err}"
                return result

            else:
                raise ValueError(f"Unknown mode: {mode}. Valid: overwrite, append, insert, replace_lines")


        result = await asyncio.to_thread(_write_with_mode)
        response = {
            "success": True,
            "path": str(full),
            **result
        }
        if autofix_warnings:
            response["autofix_applied"] = autofix_warnings
        return response
    except Exception as e:
        return {"success": False, "error": str(e)}


async def delete_file(path: str) -> Dict[str, Any]:
    try:
        full = _resolve_path(path)

        if full.is_file():
            # Audit logging - save file content before delete
            before_content = _read_file_for_audit(full)
            _log_destructive_op("delete", str(full), before_content)
            
            await asyncio.to_thread(full.unlink)
            return {"success": True, "path": str(full)}

        return {"success": False, "error": "File not found"}

    except Exception as e:
        return {"success": False, "error": str(e)}


async def copy_file(source: str, destination: str) -> Dict[str, Any]:
    try:
        full_src = _resolve_path(source)
        full_dst = _resolve_path(destination)

        if not full_src.is_file():
            return {"success": False, "error": "Source file not found"}

        dst_dir = full_dst.parent

        if dst_dir.exists() and not dst_dir.is_dir():
            return {
                "success": False,
                "error": f"Path conflict: '{dst_dir}' exists as a file, not a directory."
            }

        # shutil.copy2 silently overwrites an existing destination file with no
        # guardrail of its own - snapshot whatever is about to be clobbered so
        # it stays recoverable, same guarantee write_file gives an overwrite.
        if full_dst.is_file():
            _log_destructive_op("copy-overwrite", str(full_dst), _read_file_for_audit(full_dst))

        def _mkdir_and_copy():
            dst_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(full_src), str(full_dst))

        await asyncio.to_thread(_mkdir_and_copy)
        return {"success": True, "source": source, "destination": destination}

    except Exception as e:
        return {"success": False, "error": str(e)}


async def move_path(source: str, destination: str) -> Dict[str, Any]:
    try:
        full_src = _resolve_path(source)
        full_dst = _resolve_path(destination)

        dst_dir = full_dst.parent

        if dst_dir.exists() and not dst_dir.is_dir():
            return {
                "success": False,
                "error": f"Path conflict: '{dst_dir}' exists as a file, not a directory."
            }

        # shutil.move silently overwrites an existing destination file (via
        # os.rename on POSIX, or copy+unlink on Windows where rename refuses an
        # existing target) - snapshot it first so an accidental move-over-write
        # is recoverable, same as write_file's overwrite mode.
        if full_dst.is_file():
            _log_destructive_op("move-overwrite", str(full_dst), _read_file_for_audit(full_dst))

        def _mkdir_and_move():
            dst_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(full_src), str(full_dst))

        await asyncio.to_thread(_mkdir_and_move)
        return {"success": True, "source": source, "destination": destination}

    except Exception as e:
        return {"success": False, "error": str(e)}


# =====================================================================================
# DIRECTORY OPERATIONS
# =====================================================================================

async def create_directory(path: str) -> Dict[str, Any]:
    try:
        full = _resolve_path(path)

        if full.exists() and not full.is_dir():
            return {
                "success": False,
                "error": f"Path conflict: '{full}' exists as a file, not a directory."
            }

        await asyncio.to_thread(full.mkdir, parents=True, exist_ok=True)
        return {"success": True, "path": path}

    except Exception as e:
        return {"success": False, "error": str(e)}


async def delete_directory(path: str, recursive: bool = False, confirm: bool = False) -> Dict[str, Any]:
    try:
        full = _resolve_path(path)

        if not full.is_dir():
            return {"success": False, "error": f"Directory not found: {full}"}

        # Safety: prevent deleting system roots
        # Check all Windows drive letters, Unix root, home dir, and UNC paths
        drive_roots = [Path(f"{c}:/") for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
        danger_paths = [Path("/")] + drive_roots + [Path.home().resolve()]
        full_resolved = full.resolve()
        
        # Check if path is a danger path
        is_dangerous = (
            full_resolved in danger_paths or
            full in danger_paths or
            len(full.parts) <= 2 or
            # UNC root check: \\server or \\server\share
            (str(full).startswith("\\\\") and len(full.parts) <= 3)
        )
        if is_dangerous:
            return {"success": False, "error": f"Refusing to delete system/root path: {full}"}

        if recursive:
            def _count_items() -> int:
                return sum(len(files) + len(dirs) for _, dirs, files in os.walk(full))

            item_count = await asyncio.to_thread(_count_items)
            if item_count > 50 and not confirm:
                return {
                    "success": False,
                    "warning": f"Directory contains {item_count:,} items. Set confirm=True to proceed.",
                    "path": str(full),
                    "item_count": item_count,
                }
            
            # Audit logging - log directory listing before recursive delete
            def _get_listing():
                listing = []
                for root, dirs, files in os.walk(full):
                    for f in files:
                        listing.append(str(Path(root) / f))
                    if len(listing) > 1000:  # Cap listing size
                        listing.append(f"... and more (total: {item_count} items)")
                        return "\n".join(listing)
                return "\n".join(listing)
            
            dir_listing = await asyncio.to_thread(_get_listing)
            _log_destructive_op("rmdir", str(full), f"Recursive delete of {item_count} items:\n\n{dir_listing}")

            await asyncio.to_thread(shutil.rmtree, str(full))
            return {"success": True, "path": str(full), "items_removed": item_count}
        else:
            _log_access("rmdir", str(full), "empty directory")
            await asyncio.to_thread(full.rmdir)
            return {"success": True, "path": str(full)}

    except Exception as e:
        return {"success": False, "error": str(e)}


async def list_directory(path: str = ".", include_metadata: bool = False) -> Dict[str, Any]:
    try:
        full = _resolve_path(path)

        if not full.is_dir():
            return {"success": False, "error": f"Directory not found: {full}"}

        def _list():
            entries = []
            for p in full.iterdir():
                if include_metadata:
                    # A single broken symlink or permission-denied entry (common
                    # enough on Windows with reparse points/OneDrive placeholders)
                    # must not fail the whole listing - just report what's known.
                    try:
                        stat = p.stat()
                        entries.append({
                            "name": p.name,
                            "type": "dir" if p.is_dir() else "file",
                            "size": stat.st_size if p.is_file() else None,
                            "mtime": stat.st_mtime
                        })
                    except OSError as e:
                        entries.append({"name": p.name, "type": "unknown", "error": str(e)})
                else:
                    entries.append(p.name)
            return entries

        items = await asyncio.to_thread(_list)
        return {"success": True, "path": path, "items": items}

    except Exception as e:
        return {"success": False, "error": str(e)}


# =====================================================================================
# DIRECTORY TREE (RECURSIVE LIST)
# =====================================================================================

async def directory_tree(path: str = ".") -> Dict[str, Any]:
    """Return a recursive tree structure of directories and files."""
    try:
        root = _resolve_path(path)

        if not root.is_dir():
            return {"success": False, "error": f"Directory not found: {root}"}

        def _walk():
            tree = {}
            for dirpath, dirnames, filenames in os.walk(root):
                rel_path = Path(dirpath).relative_to(root)
                depth = len(rel_path.parts)
                if depth >= MAX_TREE_DEPTH:
                    dirnames[:] = []  # prune deeper traversal

                rel = str(rel_path)
                if rel == ".":
                    rel = ""
                tree[rel] = {
                    "directories": dirnames.copy(),
                    "files": filenames
                }
            return tree

        result = await asyncio.to_thread(_walk)
        return {"success": True, "root": str(root), "tree": result}

    except Exception as e:
        return {"success": False, "error": str(e)}


# =====================================================================================
# SEARCH UTILITIES
# =====================================================================================

async def search_files(path: str, pattern: str) -> Dict[str, Any]:
    """Filename search - supports substring match or glob patterns (*, ?)."""
    try:
        full = _resolve_path(path)

        if not full.is_dir():
            return {"success": False, "error": f"Directory not found: {full}"}
        
        # Audit logging - log file search
        _log_access("search", str(full), f"pattern='{pattern}'")

        def _search():
            matched: List[str] = []
            # Determine if pattern is glob-style or substring
            is_glob = "*" in pattern or "?" in pattern

            for dirpath, dirnames, filenames in os.walk(full):
                rel_depth = len(Path(dirpath).relative_to(full).parts)
                if rel_depth >= MAX_TREE_DEPTH:
                    dirnames[:] = []  # stop descending further

                for filename in filenames:
                    if is_glob:
                        # Case-insensitive glob matching
                        if fnmatch.fnmatch(filename.lower(), pattern.lower()):
                            matched.append(str(Path(dirpath, filename)))
                    else:
                        if pattern.lower() in filename.lower():
                            matched.append(str(Path(dirpath, filename)))
            return matched

        matched = await asyncio.to_thread(_search)

        return {"success": True, "root": str(full), "pattern": pattern, "matches": matched, "count": len(matched)}

    except Exception as e:
        return {"success": False, "error": str(e)}


# =====================================================================================


# =====================================================================================
# EDIT OPERATION (pattern-based text replacement)
# =====================================================================================

async def edit_file(
    path: str,
    edits: List[Dict[str, str]],
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Edit a file by exact text replacement, keeping its line endings and encoding.

    Args:
        path: File path
        edits: List of {"old_text": str, "new_text": str, "replace_all": bool} replacements.
            old_text must match exactly once unless replace_all is set, and a line break
            in it matches either LF or CRLF. The batch is all-or-nothing.
        dry_run: If True, return diff without writing

    Returns:
        success, diff, match_results, edits_applied, edits_failed, and warning when
        new_text adds invisible/control characters its old_text didn't have
    """
    try:
        full = _resolve_path(path)
        if not full.is_file():
            return {"success": False, "error": f"File not found: {full}"}

        data = full.read_bytes()
        if _looks_binary(data):
            return {"success": False, "error": f"{full.name} looks binary, so it can't be edited as text."}
        original, encoding, bom = _decode_file_bytes(data)
        file_eol = _dominant_eol(original) or _default_eol(full) or "\n"

        # Audit logging - log before-state (only for actual edits, not dry_run)
        if not dry_run:
            _log_destructive_op("edit", str(full), original)

        current = original
        match_results = []
        edits_applied = 0
        edits_failed = 0
        fresh_invisible = set()

        for i, edit in enumerate(edits):
            old_text = edit.get("old_text", "").replace("\r\n", "\n")
            new_text = edit.get("new_text", "").replace("\r\n", "\n")

            if not old_text:
                match_results.append({"edit_index": i, "status": "failed", "reason": "empty old_text"})
                edits_failed += 1
                continue

            if old_text == new_text:
                match_results.append({"edit_index": i, "status": "skipped", "reason": "no change needed"})
                continue

            # A line break in old_text matches either ending, so callers don't need to know the file's.
            pattern = re.compile(r"\r?\n".join(re.escape(part) for part in old_text.split("\n")))
            matches = list(pattern.finditer(current))

            if len(matches) > 1 and not edit.get("replace_all"):
                lines = [current[:m.start()].count("\n") + 1 for m in matches[:10]]
                match_results.append({
                    "edit_index": i,
                    "status": "failed",
                    "reason": f"old_text matches {len(matches)} times (lines {lines}). Add surrounding context, or set replace_all.",
                })
                edits_failed += 1
            elif matches:
                def _with_matching_eol(match):
                    matched = match.group(0)
                    eol = "\r\n" if "\r\n" in matched else "\n" if "\n" in matched else file_eol
                    return new_text.replace("\n", eol)

                line_num = current[:matches[0].start()].count("\n") + 1
                current = pattern.sub(_with_matching_eol, current)
                fresh_invisible.update(set(_INVISIBLE_RE.findall(new_text)) - set(old_text))
                match_result = {"edit_index": i, "status": "applied", "line": line_num}
                if len(matches) > 1:
                    match_result["replacements"] = len(matches)
                match_results.append(match_result)
                edits_applied += 1
            elif len(new_text) >= 30 and new_text in current.replace("\r\n", "\n"):
                # "Already applied" heuristic: only trust it for substantial
                # snippets. Short new_text (a docstring, a closing brace) is
                # almost always coincidentally present, masking a real
                # old_text mismatch as a skip.
                match_results.append({"edit_index": i, "status": "skipped", "reason": "already applied"})
            else:
                match_results.append({"edit_index": i, "status": "failed", "reason": "text not found"})
                edits_failed += 1

        changes_made = current != original
        diff = ""
        if changes_made:
            # Line endings are preserved by construction, so show changes without \r noise on every line.
            old_lines = _split_lines(original.replace("\r\n", "\n"))
            new_lines = _split_lines(current.replace("\r\n", "\n"))
            diff = "".join(difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{full.name}",
                tofile=f"b/{full.name}"
            ))

        wrote = False
        if not dry_run and changes_made and edits_failed == 0:
            _atomic_write_bytes(full, bom + _encode_for_file(current, encoding, full))
            wrote = True

        result = {
            "success": edits_failed == 0,
            "path": str(full),
            "dry_run": dry_run,
            "written": wrote,
            "changes_made": changes_made if (wrote or dry_run) else False,
            "diff": diff if (wrote or dry_run) else "",
            "match_results": match_results,
            "edits_applied": edits_applied,
            "edits_failed": edits_failed,
        }
        if encoding != "utf-8":
            result["encoding"] = encoding
        crlf_count = original.count("\r\n")
        line_endings = _line_ending_name(crlf_count, original.count("\n") - crlf_count)
        if line_endings in ("crlf", "mixed"):
            result["line_endings"] = line_endings
        if fresh_invisible and changes_made and edits_failed == 0:
            changed = (
                (j + 1, new_lines[j])
                for tag, _, _, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines).get_opcodes()
                if tag in ("replace", "insert")
                for j in range(j1, j2)
            )
            lead = "new_text would add" if dry_run else "new_text added"
            warning = _invisible_chars_warning(changed, fresh_invisible, f"{lead} invisible/control characters its old_text didn't have")
            if warning:
                result["warning"] = warning
        if edits_failed > 0:
            # Atomic rollback: nothing hit disk. Scrub the applied-looking
            # signals so the report matches disk truth; keep failure reasons.
            for m in match_results:
                if m.get("status") == "applied":
                    m["status"] = "rolled_back"
            result["warning"] = (
                f"ROLLED BACK - {edits_failed} edit(s) did not match, so the whole batch was "
                f"discarded and NOTHING was written to disk. Any 'applied' edits were undone. "
                f"Fix the failed old_text (see match_results reasons) and re-run so ALL edits match."
            )
        return result
    except Exception as e:
        return {"success": False, "error": str(e)}


# =====================================================================================
# GREP OPERATION (content search within files)
# =====================================================================================

async def grep_files(
    path: str,
    pattern: str,
    max_depth: int = 10,
    max_results: int = 500,
    file_pattern: str = "*",
    ignore_case: bool = False,
    regex: bool = False,
    context_lines: int = 0,
    max_line_length: int = 500,
    exclude_dirs: Optional[List[str]] = None
) -> Dict[str, Any]:
    """
    Search for text/regex within file contents.

    Args:
        path: File or directory to search
        pattern: Text or regex pattern to search for
        max_depth: Max directory depth
        max_results: Max matches to return
        file_pattern: Glob pattern to filter files (e.g., "*.py") - case insensitive
        ignore_case: Case insensitive search
        regex: Treat pattern as regex (default: substring match)
        context_lines: Number of lines before/after match to include
        max_line_length: Max chars per line in output (default 500, 0 = no cap). A longer line
            is cut to a window around its first match, with an ellipsis on each cut side, and
            the match gets col (1-based char column of the match in the line).
        exclude_dirs: Directory names/globs a directory search doesn't descend into (case-insensitive;
            None = GREP_EXCLUDE_DIRS, [] = none). The searched path itself is never excluded.
            A directory search also skips binary files (NUL in the first 8 KB).

    Matches are {line, content}. A directory search also gives a match its file, but only
    when that differs from the previous match's, so each path appears once.
    """
    try:
        full = _resolve_path(path)
        is_single_file = full.is_file()

        if not full.exists():
            return {"success": False, "error": f"Path not found: {full}"}
        if not is_single_file and not full.is_dir():
            return {"success": False, "error": f"Path is not a file or directory: {full}"}

        # Audit logging - log grep search
        _log_access("grep", str(full), f"pattern='{pattern}' files='{file_pattern}' regex={regex} ignore_case={ignore_case}")

        try:
            compiled = re.compile(pattern if regex else re.escape(pattern), re.IGNORECASE if ignore_case else 0)
        except re.error as e:
            return {"success": False, "error": f"Invalid regex: {e}"}
        width = max_line_length if max_line_length and max_line_length > 0 else None

        # Each returns the (start, end) of the first match, or None. Substring search stays off the slower regex engine.
        if regex:
            def find(line):
                m = compiled.search(line)
                return m.span() if m else None
        elif ignore_case:
            needle = pattern.lower()
            def find(line):
                low = line.lower()
                if needle not in low:
                    return None
                if len(low) == len(line):
                    i = low.find(needle)
                    return i, i + len(needle)
                # lower() changed the length (U+0130), so its index doesn't map back to line.
                m = compiled.search(line)
                return m.span() if m else (0, 0)
        else:
            def find(line):
                if pattern not in line:
                    return None
                i = line.find(pattern)
                return i, i + len(pattern)

        def _context(lines: List[str], lo: int, hi: int) -> List[str]:
            return [f"{i + 1}: {_excerpt(lines[i].rstrip(), 0, 0, width)[0]}" for i in range(max(0, lo), min(len(lines), hi))]

        def _grep_file(filepath: Path, budget: int, skip_binary: bool = False) -> Optional[List[Dict[str, Any]]]:
            """Up to budget matches in one file, or None when it is over the size cap, can't be opened, or is binary and skip_binary is set."""
            try:
                if filepath.stat().st_size > GREP_MAX_FILE_BYTES:
                    return None
                data = filepath.read_bytes()
            except OSError:
                return None
            if skip_binary and _looks_binary(data):
                return None
            # Decode by BOM (UTF-16/32 too) and drop it the way read does, so line 1 columns agree with read's char_offset.
            bom_encoding = _detect_bom(data)[0]
            codec = _BOM_READ_CODECS.get(bom_encoding, "utf-8-sig")
            lines = io.TextIOWrapper(io.BytesIO(data), encoding=codec, errors="ignore").readlines()
            found = []
            if budget <= 0:
                return found
            for line_num, line in enumerate(lines, 1):
                span = find(line)
                if span is None:
                    continue
                content, cut = _excerpt(line.rstrip(), span[0], span[1], width)
                entry = {"line": line_num, "content": content}
                if cut:
                    entry["col"] = span[0] + 1
                if context_lines > 0:
                    before = _context(lines, line_num - 1 - context_lines, line_num - 1)
                    after = _context(lines, line_num, line_num + context_lines)
                    if before:
                        entry["before"] = before
                    if after:
                        entry["after"] = after
                found.append(entry)
                if len(found) >= budget:
                    break
            return found

        if is_single_file:
            found = await asyncio.to_thread(_grep_file, full, max_results)
            response = {
                "success": True,
                "root": str(full.parent),
                "file": str(full),
                "pattern": pattern,
                "regex": regex,
                "ignore_case": ignore_case,
                "matches": found or [],
                "count": len(found or []),
                "files_matched": 1 if found else 0,
                "files_searched": 0 if found is None else 1,
                "truncated": found is not None and len(found) >= max_results,
            }
            if found is None:
                response["note"] = f"Not searched: grep skips files over {GREP_MAX_FILE_BYTES // (1024 * 1024)}MB and files it can't open."
            return response

        excludes = [p.lower() for p in (GREP_EXCLUDE_DIRS if exclude_dirs is None else exclude_dirs)]
        skipped = {"dirs": 0, "files": 0}

        def _grep():
            results = []
            files_searched = files_matched = 0

            for dirpath, dirnames, filenames in os.walk(full):
                rel_depth = len(Path(dirpath).relative_to(full).parts)
                if rel_depth >= max_depth:
                    dirnames[:] = []
                    continue
                if excludes:
                    kept = [d for d in dirnames if not any(fnmatch.fnmatch(d.lower(), p) for p in excludes)]
                    skipped["dirs"] += len(dirnames) - len(kept)
                    dirnames[:] = kept

                for filename in filenames:
                    # Case-insensitive file pattern matching
                    if not fnmatch.fnmatch(filename.lower(), file_pattern.lower()):
                        continue

                    filepath = Path(dirpath) / filename
                    found = _grep_file(filepath, max_results - len(results), skip_binary=True)
                    if found is None:
                        skipped["files"] += 1
                        continue
                    files_searched += 1
                    if found:
                        files_matched += 1
                        found[0] = {"file": str(filepath), **found[0]}
                        results.extend(found)
                        if len(results) >= max_results:
                            return results, files_searched, files_matched, True

            return results, files_searched, files_matched, False

        results, files_searched, files_matched, truncated = await asyncio.to_thread(_grep)

        response = {
            "success": True,
            "root": str(full),
            "pattern": pattern,
            "regex": regex,
            "ignore_case": ignore_case,
            "matches": results,
            "count": len(results),
            "files_matched": files_matched,
            "files_searched": files_searched,
            "truncated": truncated
        }
        if skipped["dirs"]:
            response["dirs_skipped"] = skipped["dirs"]
            response["exclude_dirs"] = excludes
        if skipped["files"]:
            response["files_skipped"] = skipped["files"]
        return response
    except Exception as e:
        return {"success": False, "error": str(e)}


# =====================================================================================
# STAT OPERATION (file metadata)
# =====================================================================================

async def stat_file(path: str) -> Dict[str, Any]:
    """Get detailed file/directory metadata."""
    try:
        full = _resolve_path(path)

        if not full.exists():
            return {"success": True, "path": str(full), "exists": False}

        st = full.stat()

        return {
            "success": True,
            "path": str(full),
            "exists": True,
            "is_file": full.is_file(),
            "is_dir": full.is_dir(),
            "is_symlink": full.is_symlink(),
            "size": st.st_size,
            "created": st.st_ctime,
            "modified": st.st_mtime,
            "accessed": st.st_atime,
            "permissions": oct(st.st_mode)[-3:]
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


# =====================================================================================
# DIFF OPERATION (compare files or content)
# =====================================================================================

def _read_for_diff(full: Path) -> Tuple[bytes, str]:
    data = full.read_bytes()
    text, _, _ = _decode_file_bytes(data)
    return data, text.replace("\r\n", "\n").replace("\r", "\n")


async def diff_content(
    path_a: str = "",
    path_b: str = "",
    content_a: str = "",
    content_b: str = "",
    context_lines: int = 3,
    output_format: str = "unified"
) -> Dict[str, Any]:
    """Compare two files or two strings and return a diff."""
    try:
        bytes_a = bytes_b = None
        if path_a:
            full_a = _resolve_path(path_a)
            if not full_a.is_file():
                return {"success": False, "error": f"File not found: {path_a}"}
            bytes_a, text_a = _read_for_diff(full_a)
            label_a = path_a
        else:
            text_a = content_a or ""
            label_a = "a"

        if path_b:
            full_b = _resolve_path(path_b)
            if not full_b.is_file():
                return {"success": False, "error": f"File not found: {path_b}"}
            bytes_b, text_b = _read_for_diff(full_b)
            label_b = path_b
        else:
            text_b = content_b or ""
            label_b = "b"

        lines_a = text_a.splitlines(keepends=True)
        lines_b = text_b.splitlines(keepends=True)

        if output_format == "context":
            diff_lines = list(difflib.context_diff(lines_a, lines_b, fromfile=label_a, tofile=label_b, n=context_lines))
        elif output_format == "ndiff":
            diff_lines = list(difflib.ndiff(lines_a, lines_b))
        else:
            diff_lines = list(difflib.unified_diff(lines_a, lines_b, fromfile=label_a, tofile=label_b, n=context_lines))

        diff_text = "".join(diff_lines)
        added = sum(1 for line in diff_lines if line.startswith("+") and not line.startswith("+++"))
        removed = sum(1 for line in diff_lines if line.startswith("-") and not line.startswith("---"))

        result = {"success": True, "diff_text": diff_text, "added_lines": added, "removed_lines": removed, "changed": added > 0 or removed > 0, "format": output_format}
        if not result["changed"] and bytes_a is not None and bytes_b is not None and bytes_a != bytes_b:
            result["note"] = "Text is identical, but the files differ in line endings or encoding."
        return result
    except Exception as e:
        return {"success": False, "error": str(e)}


# =====================================================================================
# HASH OPERATION (compute file checksums)
# =====================================================================================

async def hash_file(path: str, algorithms: List[str] = None) -> Dict[str, Any]:
    """Compute hash(es) of a file."""
    if algorithms is None:
        algorithms = ["sha256"]
    try:
        full = _resolve_path(path)
        if not full.is_file():
            return {"success": False, "error": f"File not found: {path}"}

        size = full.stat().st_size
        algo_map = {"md5": hashlib.md5, "sha1": hashlib.sha1, "sha256": hashlib.sha256, "sha512": hashlib.sha512}
        hashers = {}
        for algo in algorithms:
            if algo.lower() not in algo_map:
                return {"success": False, "error": f"Unknown algorithm: {algo}"}
            hashers[algo.lower()] = algo_map[algo.lower()]()

        def _hash():
            with open(full, "rb") as f:
                while chunk := f.read(65536):
                    for h in hashers.values():
                        h.update(chunk)
            return {name: h.hexdigest() for name, h in hashers.items()}

        hashes = await asyncio.to_thread(_hash)
        return {"success": True, "path": str(full), "size": size, "hashes": hashes}
    except Exception as e:
        return {"success": False, "error": str(e)}


# =====================================================================================
# TOUCH OPERATION (create empty file or update mtime)
# =====================================================================================

async def touch_file(path: str, create_parents: bool = True) -> Dict[str, Any]:
    """Create an empty file or update its modification time."""
    try:
        full = _resolve_path(path)
        existed = full.exists()
        if create_parents:
            full.parent.mkdir(parents=True, exist_ok=True)
        full.touch()
        _log_access("touch", str(full), "created" if not existed else "mtime updated")
        return {"success": True, "path": str(full), "created": not existed, "mtime": full.stat().st_mtime}
    except Exception as e:
        return {"success": False, "error": str(e)}


# =====================================================================================
# HEAD/TAIL OPERATIONS
# =====================================================================================

async def head_file(path: str, lines: int = 10) -> Dict[str, Any]:
    """Read the first N lines of a file.

    Streams line-by-line instead of loading the whole file: memory use stays
    O(lines) rather than O(file size), which matters since this exists
    precisely to let a caller peek at a file too big to read in full.
    """
    try:
        full = _resolve_path(path)
        if not full.is_file():
            return {"success": False, "error": f"File not found: {path}"}

        def _read(encoding):
            selected = []
            total = 0
            with open(full, "r", encoding=encoding) as f:
                for line in f:
                    total += 1
                    if total <= lines:
                        selected.append(line)
            return selected, total

        try:
            selected, total_lines = await asyncio.to_thread(_read, _text_read_codec(full))
        except UnicodeDecodeError:
            selected, total_lines = await asyncio.to_thread(_read, "latin-1")

        return {"success": True, "path": str(full), "content": "".join(selected), "lines_returned": len(selected), "total_lines": total_lines, "has_more": total_lines > lines}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def tail_file(path: str, lines: int = 10) -> Dict[str, Any]:
    """Read the last N lines of a file.

    Streams forward through the file with a bounded deque instead of loading
    it all into a list: memory use stays O(lines) rather than O(file size).
    I/O is still a full linear pass (there is no cheap seek-from-end for
    variable-length text lines), but that is a time cost, not a memory-
    exhaustion risk.
    """
    try:
        full = _resolve_path(path)
        if not full.is_file():
            return {"success": False, "error": f"File not found: {path}"}

        def _read(encoding):
            buf = deque(maxlen=lines if lines > 0 else 0)
            total = 0
            with open(full, "r", encoding=encoding) as f:
                for line in f:
                    total += 1
                    buf.append(line)
            return list(buf), total

        try:
            selected, total_lines = await asyncio.to_thread(_read, _text_read_codec(full))
        except UnicodeDecodeError:
            selected, total_lines = await asyncio.to_thread(_read, "latin-1")

        return {"success": True, "path": str(full), "content": "".join(selected), "lines_returned": len(selected), "total_lines": total_lines, "start_line": max(1, total_lines - lines + 1)}
    except Exception as e:
        return {"success": False, "error": str(e)}


# =====================================================================================
# FIND DUPLICATES (by hash)
# =====================================================================================

async def find_duplicates(path: str = "", pattern: str = "*", algorithm: str = "sha256", min_size: int = 1) -> Dict[str, Any]:
    """Find duplicate files by content hash."""
    try:
        full = _resolve_path(path) if path else Path.cwd()
        if not full.is_dir():
            return {"success": False, "error": f"Directory not found: {path}"}

        algo_map = {"md5": hashlib.md5, "sha1": hashlib.sha1, "sha256": hashlib.sha256, "sha512": hashlib.sha512}
        if algorithm.lower() not in algo_map:
            return {"success": False, "error": f"Unknown algorithm: {algorithm}"}
        hash_func = algo_map[algorithm.lower()]

        def _scan():
            hash_to_files = {}
            total = 0
            for file_path in full.rglob(pattern):
                if not file_path.is_file():
                    continue
                try:
                    size = file_path.stat().st_size
                    if size < min_size:
                        continue
                    total += 1
                    h = hash_func()
                    with open(file_path, "rb") as f:
                        while chunk := f.read(65536):
                            h.update(chunk)
                    digest = h.hexdigest()
                    if digest not in hash_to_files:
                        hash_to_files[digest] = []
                    hash_to_files[digest].append({"path": str(file_path), "size": size})
                except (PermissionError, OSError):
                    continue
            return hash_to_files, total

        hash_to_files, total_files = await asyncio.to_thread(_scan)
        duplicates = []
        wasted = 0
        dup_count = 0
        for digest, files in hash_to_files.items():
            if len(files) > 1:
                duplicates.append({"hash": digest[:16] + "...", "count": len(files), "size": files[0]["size"], "files": [f["path"] for f in files]})
                wasted += (len(files) - 1) * files[0]["size"]
                dup_count += len(files) - 1

        return {"success": True, "path": str(full), "algorithm": algorithm, "total_files": total_files, "duplicate_groups": len(duplicates), "duplicate_files": dup_count, "wasted_bytes": wasted, "duplicates": duplicates[:50]}
    except Exception as e:
        return {"success": False, "error": str(e)}


# =====================================================================================
# CONSOLIDATED FS TOOL (for MCP token efficiency)
# =====================================================================================

async def fs(
    action: str,
    path: str = "",
    content: Optional[str] = None,
    destination: str = "",
    pattern: str = "",
    recursive: bool = False,
    confirm: bool = False,
    include_metadata: bool = False,
    offset: int = 1,
    limit: int = 0,
    mode: str = "overwrite",
    **kwargs
) -> Dict[str, Any]:
    """
    Unified filesystem tool. Actions: read, write, edit, delete, copy, move, mkdir, rmdir, list, tree, search, grep, stat.

    NEW in v2:
    - edit: Pattern-based text replacement with diff preview
    - grep: Content search within files
    - stat: File metadata (size, times, permissions)

    Args:
        action: Operation to perform (read|write|delete|copy|move|mkdir|rmdir|list|tree|search)
        path: Target file/directory path (required for most actions)
        content: File content (for write action)
        destination: Destination path (for copy/move actions)
        pattern: Search pattern (for search action)
        recursive: Enable recursive delete (for rmdir action)
        confirm: Confirm large recursive delete (for rmdir action)
        include_metadata: Include file metadata in list results
        offset: Starting line (1-based, matches native Read tool) for chunked read/write
        limit: Max lines for chunked read (0 = all), or lines to replace in replace_lines mode
        char_offset/char_limit (kwargs): char paging within the lines a read selects
    """
    action = action.lower().strip()

    # Dispatch to appropriate function
    if action == "read":
        if not path:
            return {"success": False, "error": "path required for read action"}
        return await read_file(path, offset=offset, limit=limit,
                               char_offset=kwargs.get("char_offset", 0), char_limit=kwargs.get("char_limit", 0))

    elif action == "write":
        if not path:
            return {"success": False, "error": "path required for write action"}
        if content is None:
            return {"success": False, "error": "content required for write action"}
        return await write_file(path, content, mode=mode, offset=offset, limit=limit)

    elif action == "delete":
        if not path:
            return {"success": False, "error": "path required for delete action"}
        return await delete_file(path)

    elif action == "copy":
        if not path or not destination:
            return {"success": False, "error": "path and destination required for copy action"}
        return await copy_file(path, destination)

    elif action == "move":
        if not path or not destination:
            return {"success": False, "error": "path and destination required for move action"}
        return await move_path(path, destination)

    elif action == "mkdir":
        if not path:
            return {"success": False, "error": "path required for mkdir action"}
        return await create_directory(path)

    elif action == "rmdir":
        if not path:
            return {"success": False, "error": "path required for rmdir action"}
        return await delete_directory(path, recursive=recursive, confirm=confirm)

    elif action == "list":
        return await list_directory(path or ".", include_metadata=include_metadata)

    elif action == "tree":
        return await directory_tree(path or ".")

    elif action == "search":
        if not pattern:
            return {"success": False, "error": "pattern required for search action"}
        return await search_files(path or ".", pattern)

    elif action == "edit":
        if not path:
            return {"success": False, "error": "path required for edit action"}
        edits = kwargs.get("edits", [])
        if not edits:
            return {"success": False, "error": "edits list required for edit action"}
        dry_run = kwargs.get("dry_run", False)
        return await edit_file(path, edits, dry_run=dry_run)

    elif action == "grep":
        if not pattern:
            return {"success": False, "error": "pattern required for grep action"}
        max_depth = kwargs.get("max_depth", 10)
        max_results = kwargs.get("max_results", 500)
        file_pattern = kwargs.get("file_pattern", "*")
        ignore_case = kwargs.get("ignore_case", False)
        regex = kwargs.get("regex", False)
        context_lines = kwargs.get("context_lines", 0)
        max_line_length = kwargs.get("max_line_length", 500)
        return await grep_files(
            path or ".", pattern, 
            max_depth=max_depth, max_results=max_results, file_pattern=file_pattern,
            ignore_case=ignore_case, regex=regex, context_lines=context_lines, 
            max_line_length=max_line_length, exclude_dirs=kwargs.get("exclude_dirs")
        )

    elif action == "stat":
        if not path:
            return {"success": False, "error": "path required for stat action"}
        return await stat_file(path)

    elif action == "diff":
        path_a = kwargs.get("path_a", path)
        path_b = kwargs.get("path_b", destination)
        content_a = kwargs.get("content_a", "")
        content_b = kwargs.get("content_b", content)
        context_lines = kwargs.get("context_lines", 3)
        output_format = kwargs.get("output_format", "unified")
        return await diff_content(path_a=path_a, path_b=path_b, content_a=content_a, content_b=content_b, context_lines=context_lines, output_format=output_format)

    elif action == "hash":
        if not path:
            return {"success": False, "error": "path required for hash action"}
        algorithms = kwargs.get("algorithms", ["sha256"])
        return await hash_file(path, algorithms=algorithms)

    elif action == "touch":
        if not path:
            return {"success": False, "error": "path required for touch action"}
        create_parents = kwargs.get("create_parents", True)
        return await touch_file(path, create_parents=create_parents)

    elif action == "head":
        if not path:
            return {"success": False, "error": "path required for head action"}
        lines = kwargs.get("lines", limit if limit > 0 else 10)
        return await head_file(path, lines=lines)

    elif action == "tail":
        if not path:
            return {"success": False, "error": "path required for tail action"}
        lines = kwargs.get("lines", limit if limit > 0 else 10)
        return await tail_file(path, lines=lines)

    elif action == "duplicates":
        file_pattern = kwargs.get("file_pattern", pattern or "*")
        algorithm = kwargs.get("algorithm", "sha256")
        min_size = kwargs.get("min_size", 1)
        return await find_duplicates(path=path, pattern=file_pattern, algorithm=algorithm, min_size=min_size)

    else:
        return {
            "success": False,
            "error": f"Unknown action: {action}. Valid: read, write, edit, delete, copy, move, mkdir, rmdir, list, tree, search, grep, stat, diff, hash, touch, head, tail, duplicates"
        }


# Exported for server registration
__all__ = ["fs", "read_file", "write_file", "edit_file", "delete_file", "copy_file",
           "move_path", "create_directory", "delete_directory",
           "list_directory", "directory_tree", "search_files", "grep_files", "stat_file",
           "diff_content", "hash_file", "touch_file", "head_file", "tail_file", "find_duplicates"]
