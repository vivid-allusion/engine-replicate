import importlib
import json
import os
import re
import time
import tomllib
import traceback
import urllib.request
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime
from typing import Any
from pathlib import Path
from urllib.parse import urlparse

from .datatypes import EngineError, InputFile, OutputFile, ProgressEvent
from .input_builder import InputBuilder
from .retry_policy import RetryPolicy

_EMBEDDED_TIMESTAMP_RE = re.compile(r"(?<![0-9])[0-9]{6}_[0-9]{6}(?![0-9])")

# Reference-list slot shapes: even when the endpoint exposes no live schema
# (e.g. minimax/h3), a single URL routed to one of these slots must stay an
# array — providers 422 on a string. Single-image slots (…_image) never match.
_URL_LIST_SLOT_SUFFIXES = ("_urls", "_images", "_videos", "_audios")

_AUDIO_EXTENSIONS = (".wav", ".mp3", ".flac", ".ogg", ".opus", ".m4a", ".aac", ".pcm")
# Audio models that answer with named fields: the sound, and the words or spectrogram beside it.
_SOUND_FIELDS = ("audio_output", "generated_audio", "audio_out", "audio", "wav")
_TRANSCRIPT_FIELDS = ("text_output", "whisper_transcript_orig_audio")

_MASKED = "***MASKED***"
_KEY_LIKE_RE = re.compile(r"\br8_[A-Za-z0-9]{4,}\b")
_SECRET_FIELD_RE = re.compile(
    r'("[^"]*(?:api[_-]?key|token|secret|password|authorization)[^"]*"\s*:\s*)"[^"]*"',
    re.IGNORECASE,
)


def _output_stem(stem: str, ts: str) -> str:
    """Name the output file after its source stem and the generation timestamp.

    When the stem already embeds a ``YYMMDD_HHMMSS`` timestamp, the first
    occurrence is replaced in place with ``ts`` — re-running the same bullet
    keeps one date in the name instead of stacking a second one. Stems
    without an embedded timestamp keep the historical ``{ts}-{stem}``
    prepend.
    """
    replaced, count = _EMBEDDED_TIMESTAMP_RE.subn(ts, stem, count=1)
    return replaced if count else f"{ts}-{stem}"


def _mask_key_like(text: str) -> str:
    """Hide API-key-like values so an error log never leaks credentials."""
    text = _KEY_LIKE_RE.sub(_MASKED, text)
    return _SECRET_FIELD_RE.sub(rf'\g<1>"{_MASKED}"', text)


def _json_block(value: Any) -> str:
    """Pretty, secret-masked JSON for the error log (``null`` for None)."""
    if value is None:
        return "null"
    return _mask_key_like(json.dumps(value, indent=2, ensure_ascii=False, default=str))


def _display(value: Any) -> str:
    return "n/a" if value is None else str(value)


def _error_metadata(log_path: Path | None) -> dict:
    """Metadata attached to a failed result, naming its error log."""
    return {"error_log": str(log_path)} if log_path else {}


def _media_lines(item: InputFile) -> list[str]:
    """Primary URLs, then every reference slot, one URL per line."""
    lines = ["  primary:"]
    if item.reference_urls:
        lines.extend(f"    {url}" for url in item.reference_urls)
    else:
        lines.append("    (none)")
    for slot, urls in item.references.items():
        lines.append(f"  slot {slot}:")
        if urls:
            lines.extend(f"    {url}" for url in urls)
        else:
            lines.append("    (none)")
    return lines


def _write_error_log(
    *,
    dest_dir: Path,
    base: str,
    idx: int,
    item: InputFile,
    current: int,
    total: int,
    profile: dict,
    platform: str,
    prompt: str,
    expected: Path | None,
    stage: str,
    payload: dict | None = None,
    error: BaseException | None = None,
    error_msg: str = "",
    prediction: dict | None = None,
) -> Path | None:
    """Write a verbose ``<base>-<idx>_ERROR.log`` beside the would-be output.

    Called on every per-item failure — provider exception, empty-prompt skip,
    "no output returned", save/download failure — independent of any logging
    flag. Best-effort: when the log itself cannot be written the caller's
    error result still reports the failure, so this never raises.
    """
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        path = dest_dir / f"{base}-{idx}_ERROR.log"

        duration_raw = item.metadata.get("duration")
        duration_key = str(profile.get("duration_param_name", "duration"))
        duration_effective = (
            payload.get(duration_key, duration_raw) if payload is not None else duration_raw
        )
        fps = item.metadata.get("fps", (profile.get("parameters") or {}).get("fps"))

        lines = [
            f"{path.name} — generation failure",
            f"when: {datetime.now().astimezone().isoformat()}",
            f"item: {current} of {total}",
            f"source: {Path(item.path).resolve()}",
            f"dest dir: {dest_dir.resolve()}",
            f"expected: {expected.resolve() if expected is not None else 'n/a'}",
            f"platform: {platform}",
            f"endpoint: {profile.get('endpoint', '')}",
            "profile:",
            _json_block(profile),
            f"duration: raw={_display(duration_raw)} "
            f"effective={_display(duration_effective)} fps={_display(fps)}",
            "media:",
            *_media_lines(item),
            f"prompt: {prompt if prompt else '(empty)'}",
            f"error stage: {stage}",
            *(
                [
                    f"prediction id: {prediction['id']}",
                    f"prediction get: {prediction['get']}",
                    f"prediction web: {prediction['web']}",
                    "note: this prediction exists at Replicate and may still finish.",
                ]
                if prediction
                else []
            ),
            f"error: {error_msg or 'n/a'}",
        ]
        if error is not None:
            lines.append("traceback:")
            lines.append(
                "".join(
                    traceback.format_exception(type(error), error, error.__traceback__)
                ).rstrip()
            )
        else:
            lines.append("traceback: n/a")
        lines += [
            "api payload:",
            _json_block(payload),
            "note: Written automatically on a failed generation — see the "
            "office/MEMORY error-log convention.",
        ]
        path.write_text(_mask_key_like("\n".join(lines)) + "\n", encoding="utf-8")
        return path
    except Exception:
        return None


class Engine(InputBuilder, RetryPolicy):
    PLATFORM: str = "replicate"
    PROVIDER_NAME: str = "Replicate"
    PROVIDER_HOMEPAGE: str = "https://replicate.com"
    API_KEY_ENV_VAR: str = "REPLICATE_API_TOKEN"
    API_KEY_PATTERN: str = r"^r8_"

    def __init__(
        self,
        profile: dict,
        output_dir: str | Path,
        api_key: str | None = None,
        on_progress: Callable[[str], None] | None = None,
    ):
        self._profile = profile
        self._output_dir = Path(output_dir)
        self._api_key = api_key
        self._on_progress = on_progress
        self._prefix = profile.get("prompt_prefix", "")
        self._suffix = profile.get("prompt_suffix", "")
        self._concurrency = profile.get("concurrency", 1)
        self._input_props_cache: dict | None = None
        self._lost: list[dict] = []

    def run(self, inputs: list[InputFile]) -> list[OutputFile]:
        self._validate_preflight()

        import replicate

        self._lost = []
        if self._concurrency > 1:
            from . import runner

            results = runner.run_batch(self, inputs)
            self._emit_lost()
            return results

        client = replicate.Client(api_token=self._resolve_api_key(), timeout=600.0)
        endpoint = self._profile["endpoint"]
        params = dict(self._profile.get("parameters", {}))
        media_type = self._profile.get("media_type", "")
        self._output_dir.mkdir(parents=True, exist_ok=True)

        results: list[OutputFile] = []
        total = len(inputs)
        consecutive_conflicts = 0
        circuit_max = int(self._profile.get("circuit_breaker_max", 3))

        for idx, item in enumerate(inputs):
            stem = item.path.stem
            current = idx + 1
            prefix = f"[{current}/{total}]"
            rel_dir = str(item.metadata.get("relative_dir", "") or "")
            dest_dir = self._output_dir / rel_dir if rel_dir else self._output_dir
            ts = datetime.now().strftime("%y%m%d_%H%M%S")
            ext = self._default_extension(media_type)
            base = _output_stem(stem, ts)
            expected = dest_dir / f"{base}-{idx}{ext}"

            delay = float(self._profile.get("delay_between_requests", 0.0))
            if idx > 0 and delay > 0:
                time.sleep(delay)

            self._emit(f"{prefix} 📡 Calling Replicate API...")
            prompt = f"{self._prefix}{item.prompt}{self._suffix}".strip()
            failure_context = {
                "dest_dir": dest_dir,
                "base": base,
                "idx": idx,
                "item": item,
                "current": current,
                "total": total,
                "profile": self._profile,
                "platform": self.PLATFORM,
                "prompt": prompt,
                "expected": expected,
            }
            if not prompt and not self._may_skip_prompt(item):
                empty_prompt_msg = "Empty prompt after applying prefix/suffix"
                log_path = _write_error_log(
                    **failure_context,
                    stage="empty_prompt",
                    error_msg=empty_prompt_msg,
                )
                output = OutputFile(
                    source_path=item.path,
                    status="error",
                    error_msg=empty_prompt_msg,
                    media_type=media_type,
                    expected_path=expected,
                    metadata=_error_metadata(log_path),
                )
                results.append(output)
                continue

            self._emit(f"{prefix} 📝 Markdown: {item.path.name}")

            replicate_input: dict | None = None
            made: dict = {}
            stage = "build_input"
            try:
                self._check_prompt_length(prompt)
                replicate_input = self._build_replicate_input(
                    params, prompt, item, media_type
                )
                stage = "provider_call"
                raw_output = self._request_with_retry(
                    client, endpoint, replicate_input, prefix, made
                )
                self._emit(f"{prefix} ✅ Response received")
                self._emit(f"{prefix} 📦 Payload: {replicate_input}")

                stage = "save"
                saved = self._save_results(
                    raw_output,
                    media_type,
                    stem,
                    idx,
                    prefix,
                    current,
                    total,
                    rel_dir,
                    replicate_input,
                )
                if not saved:
                    no_output_msg = "No output returned from replicate"
                    log_path = _write_error_log(
                        **failure_context,
                        stage="no_output",
                        payload=replicate_input,
                        prediction=made,
                        error_msg=no_output_msg,
                    )
                    self._note_lost(made)
                    output = OutputFile(
                        source_path=item.path,
                        status="error",
                        error_msg=no_output_msg,
                        media_type=media_type,
                        expected_path=expected,
                        metadata=_error_metadata(log_path),
                    )
                else:
                    consecutive_conflicts = 0
                    for saved_path in saved:
                        results.append(
                            OutputFile(
                                source_path=item.path,
                                path=saved_path,
                                status="ok",
                                media_type=media_type,
                                metadata={"api_payload": replicate_input},
                            )
                        )
                    continue

            except Exception as exc:
                self._emit(
                    f"{prefix} Error: {exc}",
                    level="error",
                    current=current,
                    total=total,
                    api_payload=replicate_input,
                )
                log_path = _write_error_log(
                    **failure_context,
                    stage=stage,
                    payload=replicate_input,
                    error=exc,
                    error_msg=f"{type(exc).__name__}: {exc}",
                    prediction=made,
                )
                self._note_lost(made)
                output = OutputFile(
                    source_path=item.path,
                    status="error",
                    error_msg=str(exc),
                    media_type=media_type,
                    expected_path=expected,
                    metadata=_error_metadata(log_path),
                )
                # A billing/auth failure will reject every remaining item —
                # stop the batch instead of churning through all of them.
                if self._is_fatal(exc):
                    self._emit(
                        f"{prefix} 🛑 Fatal provider error — aborting batch. "
                        f"Check payment, quota, or API key. ({exc})",
                        level="error",
                    )
                    results.append(output)
                    break
                # Transient conflicts exhausted per-item retries. Trip a
                # circuit breaker after N consecutive ones instead of grinding
                # the whole batch since it may fail the same way repeatedly.
                if self._is_rate_limited(exc):
                    consecutive_conflicts += 1
                    if consecutive_conflicts >= circuit_max:
                        self._emit(
                            f"{prefix} 🛑 Circuit breaker tripped after "
                            f"{consecutive_conflicts} consecutive rate-limited "
                            f"failures — aborting batch.",
                            level="error",
                        )
                        results.append(output)
                        break
                else:
                    consecutive_conflicts = 0

            results.append(output)

        self._emit_lost()
        return results

    def _note_lost(self, made: dict):
        if made:
            self._lost.append(made)

    def _emit_lost(self):
        for made in self._lost:
            self._emit(
                f"⚠️ Prediction {made['id']} may still finish at Replicate: {made['web']}",
                level="error",
            )

    def _check_prompt_length(self, prompt: str):
        """Refuse a prompt over the endpoint file's `prompt_max_chars`, before any call."""
        endpoint = self._profile.get("endpoint")
        for path in (Path(__file__).parent / "endpoints").glob("*/*.toml"):
            text = path.read_text(encoding="utf-8")
            # Parsing the whole catalog takes long enough to stagger parallel requests.
            if "prompt_max_chars" not in text:
                continue
            data = tomllib.loads(text)
            limit = data.get("general", {}).get("prompt_max_chars")
            if limit and data.get("endpoint") == endpoint:
                if len(prompt) > limit:
                    raise ValueError(
                        f"Prompt is {len(prompt)} characters; {endpoint} accepts "
                        f"at most {limit} characters"
                    )
                return

    def _validate_preflight(self):
        if not self._profile.get("endpoint"):
            raise EngineError("Missing or empty 'endpoint' in profile")
        if (
            isinstance(self._concurrency, bool)
            or not isinstance(self._concurrency, int)
            or self._concurrency < 1
        ):
            raise EngineError(
                f"Invalid 'concurrency' in profile: {self._concurrency!r} — "
                "must be a whole number >= 1"
            )
        try:
            importlib.import_module("replicate")
        except ImportError:
            raise EngineError("replicate SDK not installed. Run: pip install replicate") from None
        if not self._resolve_api_key():
            raise EngineError(f"{self.API_KEY_ENV_VAR} not set in environment or .env file")

    def _default_extension(self, media_type: str) -> str:
        """Profile-driven extension used for precomputed output names."""
        output_format = (
            str(self._profile.get("parameters", {}).get("output_format", "") or "")
            .strip()
            .lstrip(".")
            .lower()
        )
        if output_format and all(c.isalnum() for c in output_format):
            return f".{output_format}"
        return {"video": ".mp4", "audio": ".wav"}.get(media_type, ".png")

    def _now_string(self) -> str:
        return datetime.now().strftime("%y%m%d_%H%M%S")

    def _save_results(
        self,
        raw_output,
        media_type: str,
        stem: str,
        idx: int,
        prefix: str = "",
        current: int = 0,
        total: int = 0,
        rel_dir: str = "",
        api_payload: dict | None = None,
    ) -> list[Path]:
        if raw_output is None:
            return []
        voice_id = None
        if isinstance(raw_output, dict) and "voice_id" in raw_output:
            # A cloned voice: only the preview is a file; the other fields are names
            voice_id = raw_output["voice_id"]
            raw_output = raw_output.get("preview") or []
        if isinstance(raw_output, dict) and any(
            k in raw_output for k in (*_SOUND_FIELDS, *_TRANSCRIPT_FIELDS)
        ):
            raw_output = [raw_output[k] for k in _SOUND_FIELDS if raw_output.get(k)]
        if isinstance(raw_output, dict):
            # Named fields: keep the pictures, never the .npz data file
            raw_output = [
                v for v in raw_output.values()
                if isinstance(v, str) and not urlparse(v).path.endswith(".npz")
            ]
        if not isinstance(raw_output, list):
            raw_output = [raw_output]

        dest_dir = self._output_dir / rel_dir if rel_dir else self._output_dir
        dest_dir.mkdir(parents=True, exist_ok=True)

        ts = datetime.now().strftime("%y%m%d_%H%M%S")
        named_stem = _output_stem(stem, ts)
        if voice_id:
            # Written before the download, so a failed preview never loses the voice
            with self._atomic_write(dest_dir / f"{named_stem}-{idx}.voice_id.txt") as f:
                f.write(f"{voice_id}\n".encode())
        saved = []
        for i, item in enumerate(raw_output):
            if isinstance(item, str):
                self._emit(f"{prefix} ⬇️  Downloading...")
                ext = self._infer_extension(item, media_type)
                suffix = "" if len(raw_output) == 1 else f"_{i}"
                dest = dest_dir / f"{named_stem}-{idx}{suffix}{ext}"
                with self._atomic_write(dest) as f, urllib.request.urlopen(item) as resp:
                    self._copy_with_percent(resp, f, prefix)
                self._emit(
                    f"{prefix} 💾 Saved: {dest.name}",
                    current=current,
                    total=total,
                    saved_path=dest,
                    api_payload=api_payload,
                )
                saved.append(dest)
            elif hasattr(item, "read"):
                self._emit(f"{prefix} ⬇️  Saving file stream...")
                data = item.read()
                ext = self._sniff_extension(data, media_type)
                suffix = "" if len(raw_output) == 1 else f"_{i}"
                dest = dest_dir / f"{named_stem}-{idx}{suffix}{ext}"
                with self._atomic_write(dest) as f:
                    f.write(data)
                self._emit(
                    f"{prefix} 💾 Saved: {dest.name}",
                    current=current,
                    total=total,
                    saved_path=dest,
                    api_payload=api_payload,
                )
                saved.append(dest)
        return saved

    def _copy_with_percent(self, resp, f, prefix: str):
        headers = getattr(resp, "headers", None)
        size = int(headers.get("Content-Length") or 0) if headers else 0
        done, last = 0, -1
        while True:
            if size and min(100, done * 100 // size) // 10 * 10 > last:
                last = min(100, done * 100 // size) // 10 * 10
                self._emit(f"{prefix} ⬇️  Downloading... {last}%", percent=last)
            chunk = resp.read(8192)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)

    @staticmethod
    @contextmanager
    def _atomic_write(dest: Path):
        """Write to a hidden .part file and move it into place only when complete."""
        tmp = dest.with_name(f".{dest.name}.part")
        try:
            with open(tmp, "wb") as f:
                yield f
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _sniff_extension(self, data: bytes, media_type: str) -> str:
        """Determine the real file extension from the stream's magic bytes.

        Providers often return bytes whose type differs from the requested
        format (e.g. JPEG data for a model run with ``output_format`` set) —
        saving it under a guessed ``.png`` name produces files no viewer
        matches by extension. Falls back to the profile's ``output_format``
        parameter, then to the media-type default.
        """
        for magic, ext in (
            (b"\xff\xd8\xff", ".jpg"),
            (b"\x89PNG\r\n\x1a\n", ".png"),
            (b"GIF87a", ".gif"),
            (b"GIF89a", ".gif"),
        ):
            if data.startswith(magic):
                return ext
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return ".webp"
        if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
            return ".wav"
        if data.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
            return ".mp3"
        if data.startswith(b"fLaC"):
            return ".flac"
        if data.startswith(b"OggS"):
            return ".ogg"
        if data[4:8] == b"ftyp":
            return ".m4a" if data[8:11] == b"M4A" else ".mp4"
        output_format = (
            str(self._profile.get("parameters", {}).get("output_format", "") or "")
            .strip()
            .lstrip(".")
            .lower()
        )
        if output_format and all(c.isalnum() for c in output_format):
            return f".{output_format}"
        return {"video": ".mp4", "audio": ".wav"}.get(media_type, ".png")

    def _infer_extension(self, url: str, media_type: str) -> str:
        if media_type == "video":
            return ".mp4"
        suffix = Path(urlparse(url).path).suffix.lower()
        if suffix in _AUDIO_EXTENSIONS:
            return suffix
        for video_ext in (".mp4", ".mov", ".webm"):
            if video_ext in url.lower():
                return video_ext
        return ".wav" if media_type == "audio" else ".png"

    def _emit(
        self,
        message: str,
        level: str = "info",
        current: int = 0,
        total: int = 0,
        saved_path: Path | None = None,
        api_payload: dict | None = None,
        percent: int | None = None,
    ):
        if self._on_progress:
            self._on_progress(
                ProgressEvent(
                    message=message,
                    level=level,
                    current=current,
                    total=total,
                    saved_path=saved_path,
                    api_payload=api_payload,
                    percent=percent,
                )
            )
