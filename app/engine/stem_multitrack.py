"""Receipt-bound Auto Split exports. No submission or credentials in this module."""
from contextlib import contextmanager, nullcontext
import functools
import hashlib
import json
import math
import os
import platform_compat as compat
from platform_compat import fcntl
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import wave
import zipfile

from stem_separation import StemError, UUID_RE, MAX_TRACK_BYTES
from stem_workspace import Artifact, StemWorkspace, diagnostic, trace_export

LABELS = {"Vocals": "主唱", "Backing_Vocals": "和声", "Drums": "鼓",
          "Bass": "贝斯", "Guitar": "吉他", "Keyboard": "键盘", "Percussion": "打击乐",
          "Strings": "弦乐", "Synth": "合成器", "FX": "其他声音", "Brass": "铜管", "Woodwinds": "木管"}


def validate_tracks(clips, expected_ids, source_id):
    if (not isinstance(expected_ids, list) or len(expected_ids) not in {12, 24}
            or any(not isinstance(s, str) or not UUID_RE.fullmatch(s) for s in expected_ids)
            or len(set(expected_ids)) != len(expected_ids) or not isinstance(clips, list)
            or len(clips) > len(expected_ids) or not UUID_RE.fullmatch(str(source_id))
            or any(not isinstance(c, dict) or not isinstance(c.get("id"), str) for c in clips)):
        raise StemError("INVALID_RESULT")
    by_id = {c["id"]: c for c in clips}
    if len(by_id) != len(clips) or not set(by_id).issubset(expected_ids):
        raise StemError("INVALID_RESULT")
    if not set(expected_ids[:12]).issubset(by_id):
        raise StemError("NOT_READY")
    banks = []
    # The official UI groups Auto Split receipts into banks of 12. Do not sort
    # the feed: its order is not stable. Only consume the first receipt bank;
    # an unused alternate bank must not block verified results. Never regroup
    # by category to silently mix banks if the receipt is interleaved.
    for offset in (0,):
        tracks = []
        for sid in expected_ids[offset:offset + 12]:
            clip = by_id[sid]
            meta = clip.get("metadata")
            if not isinstance(meta, dict):
                raise StemError("INVALID_RESULT")
            group, duration = meta.get("stem_type_group_name"), meta.get("duration")
            if (meta.get("task") != "gen_stem" or meta.get("stem_task") != "twelve"
                    or meta.get("stem_from_id") != source_id or not isinstance(group, str) or group not in LABELS
                    or isinstance(duration, bool) or not isinstance(duration, (int, float))
                    or not math.isfinite(duration) or not 0 < duration <= 720):
                raise StemError("INVALID_RESULT")
            if clip.get("status") != "complete":
                raise StemError("NOT_READY")
            tracks.append({"id": sid, "group": group, "label": LABELS[group], "duration": float(duration),
                           "silent": meta.get("is_loudness_under_threshold") is True})
        if len({t["group"] for t in tracks}) != 12 or max(t["duration"] for t in tracks) - min(t["duration"] for t in tracks) > 1:
            raise StemError("INVALID_RESULT")
        banks.append(tracks)
    return banks[0]


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def decode_check(path, duration, ffmpeg):
    try:
        result = subprocess.run([str(ffmpeg), "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe",
                                 "-i", str(path), "-progress", "pipe:1", "-f", "null", "-"], capture_output=True, timeout=120,
                                **compat.no_window_kwargs())
    except subprocess.TimeoutExpired:
        error = StemError("INVALID_AUDIO")
        # A run that hung until its timeout is no brief hold: the Windows
        # local-restore retry must not wait for it again (read only there).
        error.transient = False
        raise error from None
    times = re.findall(rb"out_time_us=(\d+)", result.stdout)
    if result.returncode or not times or abs(int(times[-1]) / 1_000_000 - duration) > 1:
        raise StemError("INVALID_AUDIO")


def _discard(path, stage=None):
    """Remove our own temporary file; on Windows a scanner hold must not mask the real error.

    With a stage, a Windows leftover is logged like staging cleanup: WinError and
    approximate size only, never a path.
    """
    try:
        compat.retry_sharing(functools.partial(path.unlink, missing_ok=True))
    except OSError as error:
        if not compat.IS_WINDOWS:
            raise
        if stage is not None:
            try:
                size = os.lstat(path).st_size
            except OSError:
                size = 0
            winerror = getattr(error, "winerror", None)
            diagnostic("[stem-cleanup] stage=%s winerror=%s leftoverKB=%d" % (
                stage, winerror if isinstance(winerror, int) else "-", (size + 1023) // 1024))


def _settle_temporary(path, stage):
    """Windows: retry a staging directory whose cleanup was ignored, then log what is left.

    The line carries the WinError and an approximate size only, never a path.
    """
    if not compat.IS_WINDOWS or not os.path.lexists(path):
        return
    errors = []
    shutil.rmtree(path, onexc=lambda _function, _name, error: errors.append(error))
    if not os.path.lexists(path):
        return
    size = 0
    for parent, _folders, files in os.walk(path):
        for name in files:
            try:
                size += os.lstat(os.path.join(parent, name)).st_size
            except OSError:
                pass
    winerror = next((e.winerror for e in errors if isinstance(getattr(e, "winerror", None), int)), None)
    diagnostic("[stem-cleanup] stage=%s winerror=%s leftoverKB=%d" % (
        stage, "-" if winerror is None else winerror, (size + 1023) // 1024))


@contextmanager
def _staging(prefix, directory, stage):
    """Staging cleanup runs after the atomic publish. On Windows a cleanup error
    (AV/indexer briefly holding a just-closed file) never fails a completed export."""
    temporary = tempfile.TemporaryDirectory(prefix=prefix, dir=directory, **compat.temp_dir_kwargs())
    try:
        with temporary as name:
            yield name
    finally:
        _settle_temporary(temporary.name, stage)


def encode_pcm_mp3(pcm, output):
    """Encode trusted local PCM with the same bundled LAME path as downloads."""
    try:
        import lameenc
        encoder = lameenc.Encoder()
        encoder.set_bit_rate(192)
        encoder.set_in_sample_rate(48000)
        encoder.set_channels(2)
        encoder.set_quality(2)
        if hasattr(encoder, "silence"):
            encoder.silence()
        deadline, written = time.monotonic() + 120, 0
        with wave.open(str(pcm), "rb") as source, Path(output).open("xb") as target:
            if (source.getsampwidth(), source.getframerate(), source.getnchannels()) != (2, 48000, 2):
                raise StemError("INVALID_AUDIO")
            if source.getnframes() / 48000 > 720:
                raise StemError("INVALID_AUDIO")
            while data := source.readframes(16384):
                if time.monotonic() > deadline:
                    raise StemError("INVALID_AUDIO")
                encoded = encoder.encode(data)
                written += len(encoded)
                if written > MAX_TRACK_BYTES:
                    raise StemError("INVALID_AUDIO")
                target.write(encoded)
            encoded = encoder.flush()
            if written + len(encoded) > MAX_TRACK_BYTES:
                raise StemError("INVALID_AUDIO")
            target.write(encoded)
    except StemError:
        raise
    except Exception:
        raise StemError("INVALID_AUDIO") from None


class MultiStemWorkspace(StemWorkspace):
    bundle_kind = "all"
    prepared_limit = 4
    prepared_ttl = 30 * 60

    def __init__(self, tracks, destination, *, ffmpeg, fetch, local_only=False, accompaniment=False, on_track=None):
        # Reserve space for the track UUID, manifest and temporary filenames.
        self.root = compat.windows_io_path(Path(destination), reserve=64)
        self.local_only = local_only
        if not local_only:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.root.is_symlink() or not self.root.is_dir():
            raise StemError("SAVE_FAILED")
        self.duration = tracks[0]["duration"]
        self.tracks, self.artifacts = [], {}
        self._bundle_lock = threading.RLock()
        self._prepared_exports = {}
        # Created before any verification (_track, _restore_prepared) so two
        # first verifications can never race to create separate dictionaries.
        self._verified_files = {}
        self._prepared_restored = False
        self._source_tracks, self.ffmpeg = tracks, ffmpeg
        # Binding includes both the task directory and its immutable receipt.
        # Copied/misplaced lease metadata must not authorize deletion elsewhere.
        self._lease_owner = hashlib.sha256(json.dumps([compat.display_path(self.root.resolve()),
            [(t["id"], t["duration"]) for t in tracks]], separators=(",", ":")).encode()).hexdigest()
        for index, track in enumerate(tracks):
            key = track.get("key", "track-%02d" % index)
            cached = self._track(track, ffmpeg, fetch)
            self.tracks.append({"key": key, "label": track["label"], "duration": track["duration"], "silent": track["silent"]})
            for fmt, path in cached.items():
                self.artifacts[key + "-" + fmt] = Artifact(path, self._artifact_name(index, track, fmt),
                    "audio/mpeg" if fmt == "mp3" else "audio/wav", digest(path))
            if on_track is not None:
                # 只报告已处理到第几条，供界面显示取回进度；缓存命中的音轨也计数。
                # 回调出错绝不能影响取回本身。
                try:
                    on_track(index + 1, len(tracks))
                except Exception:
                    pass
        self._accompaniment_key = None
        if accompaniment:
            if len(tracks) != 12 or {t["label"] for t in tracks} != set(LABELS.values()):
                raise StemError("INVALID_RESULT")
            # Preserve the original receipt and FX cache. FX is a mix source,
            # never relabelled as if it were a complete instrumental track.
            self._mix_sources = [self.artifacts[row["key"] + "-mp3"] for row in self.tracks
                                 if row["label"] != "主唱"]
            index = next(i for i, row in enumerate(self.tracks) if row["label"] == "其他声音")
            row = self.tracks[index]
            self._accompaniment_key = row["key"]
            self._accompaniment_index = index
            self.artifacts.pop(row["key"] + "-mp3")
            self.tracks[index] = {**row, "label": "伴奏", "silent": all(
                t["silent"] for t in tracks if t["label"] != "主唱"),
                "derived": True, "description": "由乐器、效果及和声轨本机合成，去主唱、保留和声；首次播放或下载需在本机合成，稍等几秒。AI 分轨仍可能有串音。"}
        if not local_only:
            self._restore_prepared()
            self._prepared_restored = True

    def _artifact_name(self, index, track, fmt):
        return "%02d-%s.%s" % (index + 1, track["label"], fmt)

    def _space(self, size):
        if shutil.disk_usage(self.root).free < size + 16 * 1024 ** 2:
            raise StemError("SAVE_FAILED")

    def _sweep_stale_temporaries(self):
        """Windows, best effort, once per workspace (local_only restores included):
        remove .prepare-*/.mix-* staging left behind by an ignored cleanup error.

        Only exact prefixes and real directories (never .prepared-exports), and
        only when nothing inside changed for 10 minutes, so another instance's
        in-flight staging is never touched.
        """
        if not compat.IS_WINDOWS or getattr(self, "_temporaries_swept", False):
            return
        self._temporaries_swept = True
        cutoff = time.time() - 10 * 60
        for parent, prefix in ((self.root, ".prepare-"), (self.root / "accompaniment-v1", ".mix-")):
            try:
                entries = list(os.scandir(parent))
            except OSError:
                continue
            for entry in entries:
                try:
                    if (not entry.name.startswith(prefix) or entry.is_symlink()
                            or getattr(entry, "is_junction", lambda: False)() or not entry.is_dir(follow_symlinks=False)):
                        continue
                    newest = entry.stat(follow_symlinks=False).st_mtime
                    for child in os.scandir(entry.path):
                        newest = max(newest, child.stat(follow_symlinks=False).st_mtime)
                    if newest < cutoff:
                        shutil.rmtree(entry.path, ignore_errors=True)
                except OSError:
                    continue

    def _track(self, track, ffmpeg, fetch, fmt="mp3"):
        directory = self.root / track["id"]
        if not self.local_only:
            directory.mkdir(exist_ok=True, mode=0o700)
        if directory.is_symlink() or not directory.is_dir():
            raise StemError("SAVE_FAILED")
        paths = {fmt: directory / ("audio." + fmt)}
        manifest = directory / "verified.json"
        record = {}
        transient = False
        try:
            record = json.loads(manifest.read_text()) if not manifest.is_symlink() and manifest.stat().st_size < 4096 else {}
            if not isinstance(record, dict):
                record = {}
            if record.get("duration") == track["duration"] and all(
                    p.is_file() and not p.is_symlink() and digest(p) == record.get(fmt) for fmt, p in paths.items()):
                for path in paths.values():
                    decode_check(path, track["duration"], ffmpeg)
                return paths
        except (OSError, ValueError, StemError) as error:
            # A held file or an ffmpeg run on already-matching bytes that did not
            # finish can pass on its own; a missing or changed cache, or an ffmpeg
            # run that hung until its timeout, cannot.
            transient = ((isinstance(error, StemError) and getattr(error, "transient", True) is True)
                or (isinstance(error, OSError) and not isinstance(error, (FileNotFoundError, NotADirectoryError))))
        if self.local_only and fmt == "mp3":
            # A completed local result never authorizes a network fallback or
            # rewriting a damaged cache. The user can explicitly query later.
            error = StemError("INVALID_AUDIO")
            error.transient = transient  # read only by the Windows local-restore retry
            raise error
        trace_export("ensure", "convert")
        # Windows: reclaim stale staging first; it may be what leaves too little room.
        self._sweep_stale_temporaries()
        self._space(MAX_TRACK_BYTES * 2 if fmt == "mp3" else int(track["duration"] * 192000) + 4096)
        # Stage beside the track directories so its UUID does not push temporary
        # filenames past the Windows path limit. Final files stay on the same volume.
        with _staging(".prepare-", self.root if compat.IS_WINDOWS else directory, "prepare") as td:
            temp = Path(td)
            if fmt == "mp3":
                result = fetch(track["id"])
                if isinstance(result, bytes):
                    audio, source_container = result, "mp3"
                elif isinstance(result, dict):
                    audio, source_container = result.get("audio"), result.get("container")
                else:
                    audio, source_container = None, None
                if (not isinstance(audio, bytes) or not 0 < len(audio) <= MAX_TRACK_BYTES
                        or source_container not in {"mp3", "m4a"}):
                    raise StemError("INVALID_AUDIO")
                source = temp / ("source." + source_container)
                source.write_bytes(audio)
                del audio
            else:
                source_container = "mp3"
                source = directory / "audio.mp3"
                if source.is_symlink() or digest(source) != record.get("mp3"):
                    raise StemError("INVALID_AUDIO")
            hashes = {**(record if fmt == "wav" else {}), "duration": track["duration"]}
            for fmt, path in paths.items():
                output = temp / ("audio." + fmt)
                demuxer = "mov" if source_container == "m4a" else "mp3"
                args = [str(ffmpeg), "-nostdin", "-v", "error", "-xerror",
                        "-protocol_whitelist", "file,pipe", "-format_whitelist", demuxer,
                        "-f", demuxer, "-i", str(source), "-map", "0:a:0", "-vn", "-sn", "-dn",
                        "-map_metadata", "-1"]
                if fmt == "mp3" and source_container == "m4a":
                    pcm = temp / "decoded.wav"
                    try:
                        result = subprocess.run(args + ["-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2",
                                                "-f", "wav", str(pcm)], capture_output=True, timeout=120,
                                                **compat.no_window_kwargs())
                    except subprocess.TimeoutExpired:
                        raise StemError("INVALID_AUDIO") from None
                    if result.returncode or not pcm.is_file() or pcm.stat().st_size > 250 * 1024 ** 2:
                        raise StemError("INVALID_AUDIO")
                    encode_pcm_mp3(pcm, output)
                    failed = False
                else:
                    args += (["-c:a", "copy", "-write_xing", "1"] if fmt == "mp3"
                             else ["-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2"])
                    try:
                        result = subprocess.run(args + [str(output)], capture_output=True, timeout=120,
                                                **compat.no_window_kwargs())
                    except subprocess.TimeoutExpired:
                        raise StemError("INVALID_AUDIO") from None
                    failed = bool(result.returncode)
                if failed or not output.is_file() or output.stat().st_size > 250 * 1024 ** 2:
                    raise StemError("INVALID_AUDIO")
                decode_check(output, track["duration"], ffmpeg)
                hashes[fmt] = digest(output)
            if fmt == "wav" and (source.is_symlink() or digest(source) != record.get("mp3")):
                raise StemError("INVALID_AUDIO")
            trace_export("ensure", "publish")
            for fmt, path in paths.items():
                compat.retry_sharing(functools.partial(os.replace, temp / ("audio." + fmt), path))
            receipt = temp / "verified.json"
            receipt.write_text(json.dumps(hashes))
            with receipt.open("r+b" if compat.IS_WINDOWS else "rb") as stream:
                os.fsync(stream.fileno())
            compat.retry_sharing(functools.partial(os.replace, receipt, manifest))
        return paths

    def snapshot(self):
        return {**super().snapshot(), "mode": "auto_split", "tracks": self.tracks,
                "message": "多轨分离完成，%d 条音轨已取回并完整解码校验。可逐轨试听、选择下载或全部下载；不会重新分离。" % len(self.tracks)}

    def _prepare_accompaniment(self):
        """Lazy local derivative, using already verified media and no network."""
        import numpy as np
        folder = self.root / "accompaniment-v1"
        if folder.is_symlink():
            raise StemError("SAVE_FAILED")
        folder.mkdir(exist_ok=True, mode=0o700)
        manifest = folder / "verified.json"
        expected = {"algorithm": "instrumental-keep-backing-v1", "duration": self.duration,
                    "sources": [item.sha256 for item in self._mix_sources]}
        paths = {fmt: folder / ("audio." + fmt) for fmt in ("mp3", "wav")}
        # Validate every source even when reusing a derivative cache.
        if not all(self._verify_artifact(item) for item in self._mix_sources):
            raise StemError("INVALID_AUDIO")
        try:
            record = json.loads(manifest.read_text()) if not manifest.is_symlink() and manifest.stat().st_size < 4096 else {}
            valid = (all(record.get(k) == v for k, v in expected.items()) and all(
                not p.is_symlink() and p.is_file() and digest(p) == record.get(fmt) for fmt, p in paths.items()))
        except (OSError, ValueError, AttributeError):
            valid = False
        if not valid:
            frames = int(math.ceil(max(t["duration"] for t in self._source_tracks) * 48000))
            trace_export("ensure", "mix")
            self._sweep_stale_temporaries()
            self._space(frames * 16 + MAX_TRACK_BYTES)
            with _staging(".mix-", folder, "mix") as td:
                temp = Path(td)
                total = np.memmap(temp / "sum.pcm", dtype="<f4", mode="w+", shape=(frames, 2))
                try:
                    total[:] = 0
                    for number, item in enumerate(self._mix_sources):
                        # Windows: a fresh name per source, so a scanner still holding
                        # the previous (delete-pending) file cannot block the next one.
                        pcm = temp / ("source-%02d.wav" % number if compat.IS_WINDOWS else "source.wav")
                        try:
                            result = subprocess.run([str(self.ffmpeg), "-nostdin", "-v", "error", "-xerror", "-y",
                                "-protocol_whitelist", "file,pipe", "-format_whitelist", "mp3", "-f", "mp3",
                                "-i", str(item.path), "-map", "0:a:0", "-vn", "-sn", "-dn", "-map_metadata", "-1",
                                "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", str(pcm)],
                                capture_output=True, timeout=120, **compat.no_window_kwargs())
                        except subprocess.TimeoutExpired:
                            raise StemError("INVALID_AUDIO") from None
                        if result.returncode or not pcm.is_file() or pcm.stat().st_size > (frames + 48000) * 4 + 4096:
                            raise StemError("INVALID_AUDIO")
                        with wave.open(str(pcm), "rb") as source:
                            if ((source.getsampwidth(), source.getframerate(), source.getnchannels()) != (2, 48000, 2)
                                    or abs(source.getnframes() - frames) > 48000):
                                raise StemError("INVALID_AUDIO")
                            offset = 0
                            while offset < frames:
                                data = source.readframes(min(65536, frames - offset))
                                if not data:
                                    break
                                block = np.frombuffer(data, dtype="<i2").reshape(-1, 2)
                                total[offset:offset + len(block)] += block
                                offset += len(block)
                        compat.retry_sharing(pcm.unlink)
                    if not all(self._verify_artifact(item) for item in self._mix_sources):
                        raise StemError("INVALID_AUDIO")
                    peak = max(float(np.max(np.abs(total[i:i + 65536]))) for i in range(0, frames, 65536))
                    gain = min(1.0, 30000.0 / peak) if peak else 1.0
                    with wave.open(str(temp / "audio.wav"), "wb") as target:
                        target.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
                        for i in range(0, frames, 65536):
                            target.writeframes(np.rint(total[i:i + 65536] * gain).astype("<i2").tobytes())
                finally:
                    total._mmap.close()
                encode_pcm_mp3(temp / "audio.wav", temp / "audio.mp3")
                for fmt in paths:
                    decode_check(temp / ("audio." + fmt), self.duration, self.ffmpeg)
                record = {**expected, **{fmt: digest(temp / ("audio." + fmt)) for fmt in paths}}
                trace_export("ensure", "publish")
                for fmt, path in paths.items():
                    self._replace_derivative(temp / ("audio." + fmt), path, record[fmt])
                receipt = temp / "verified.json"
                receipt.write_text(json.dumps(record))
                with receipt.open("r+b" if compat.IS_WINDOWS else "rb") as stream:
                    os.fsync(stream.fileno())
                compat.retry_sharing(functools.partial(os.replace, receipt, manifest))
        for fmt, path in paths.items():
            self.artifacts[self._accompaniment_key + "-" + fmt] = Artifact(path,
                "%02d-伴奏-乐器合成.%s" % (self._accompaniment_index + 1, fmt),
                "audio/mpeg" if fmt == "mp3" else "audio/wav", record[fmt])

    @staticmethod
    def _replace_derivative(source, target, sha256):
        try:
            compat.retry_sharing(functools.partial(os.replace, source, target))
        except PermissionError:
            # Windows: a playing preview keeps the published accompaniment MP3 open
            # without DELETE sharing. Identical verified bytes need no replacement.
            if not compat.IS_WINDOWS:
                raise
            try:
                same = not target.is_symlink() and target.is_file() and digest(target) == sha256
            except OSError:
                same = False
            if not same:
                raise

    def _all_bundle(self, fmt):
        # Reuse the same verified full bundle after restart. Selection ZIPs are
        # ephemeral; repeated result queries must not accumulate large WAV ZIPs.
        path = self.root / (self.bundle_kind + "-" + fmt + ".zip")
        manifest = self.root / (self.bundle_kind + "-" + fmt + ".json")
        hashes = [self.artifacts[t["key"] + "-" + fmt].sha256 for t in self.tracks]
        name = self._bundle_name(fmt)
        try:
            record = json.loads(manifest.read_text()) if not manifest.is_symlink() and manifest.stat().st_size < 4096 else {}
            if not isinstance(record, dict):
                record = {}
            if not path.is_symlink() and record.get("tracks") == hashes and digest(path) == record.get("sha256"):
                return Artifact(path, name, "application/zip", record["sha256"])
        except (OSError, ValueError):
            pass
        # Windows: build the temporary ZIP in staging, so a copy a scanner still
        # holds after a failed publish is logged and swept like other staging.
        with (_staging(".prepare-", self.root, "bundle") if compat.IS_WINDOWS else nullcontext()) as staging:
            item = self._bundle(list(range(len(self.tracks))), fmt,
                                directory=None if staging is None else Path(staging))
            try:
                trace_export("bundle", "publish")
                compat.retry_sharing(functools.partial(os.replace, item.path, path))
                with tempfile.NamedTemporaryFile(mode="w", dir=self.root, delete=False) as stream:
                    temporary = Path(stream.name)
                    json.dump({"tracks": hashes, "sha256": item.sha256}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    compat.retry_sharing(functools.partial(os.replace, temporary, manifest))
                finally:
                    _discard(temporary)
                return Artifact(path, name, "application/zip", item.sha256)
            finally:
                _discard(item.path)

    def _indices(self, value):
        if not isinstance(value, str) or not re.fullmatch(r"\d{1,2}(,\d{1,2}){0,11}", value):
            raise ValueError("请选择有效音轨")
        indices = [int(i) for i in value.split(",")]
        if len(set(indices)) != len(indices) or any(i >= len(self.tracks) for i in indices):
            raise ValueError("请选择本次任务中的音轨")
        return sorted(indices)

    def can_save(self, kind, fmt):
        if fmt not in {"mp3", "wav"}:
            return False
        if kind.startswith("selection:"):
            try:
                self._indices(kind.removeprefix("selection:"))
                return True
            except ValueError:
                return False
        return (kind == self.bundle_kind or kind + "-" + fmt in self.artifacts
                or kind in {t["key"] for t in self.tracks})

    def _ensure(self, kind, fmt):
        if not self.can_save(kind, fmt) or kind.startswith("selection:"):
            raise ValueError("请选择有效的音轨和格式。")
        key = kind + "-" + fmt
        trace_export("ensure")
        if kind == self._accompaniment_key:
            with self._bundle_lock:
                if key not in self.artifacts or not self._verify_artifact(self.artifacts[key]):
                    self._prepare_accompaniment()
                    if compat.IS_WINDOWS and not self._verify_artifact(self.artifacts[key]):
                        raise StemError("INVALID_AUDIO")
            return
        # Completed immutable files remain playable while another request is
        # converting WAVs or constructing a bundle under the generation lock.
        if key in self.artifacts and self._verify_artifact(self.artifacts[key]):
            return
        # Original MP3s are durable results, never regenerated or re-fetched by
        # an export action. Only local derivatives can be safely rebuilt here.
        if fmt == "mp3" and kind in {track["key"] for track in self.tracks}:
            raise StemError("INVALID_AUDIO")
        if kind.startswith("selection-"):
            raise StemError("INVALID_AUDIO")
        with self._bundle_lock:
            if key in self.artifacts and self._verify_artifact(self.artifacts[key]):
                return
            previous = self.artifacts.pop(key, None)
            if previous is not None:
                getattr(self, "_verified_files", {}).pop((previous.path, previous.sha256), None)
            if kind == self.bundle_kind:
                for track in self.tracks:
                    self._ensure(track["key"], fmt)
                self.artifacts[key] = self._all_bundle(fmt)
            else:
                index = next(i for i, row in enumerate(self.tracks) if row["key"] == kind)
                track = self._source_tracks[index]
                self._ensure(kind, "mp3")
                path = self._track(track, self.ffmpeg, None, fmt)[fmt]
                self.artifacts[key] = Artifact(path, self._artifact_name(index, track, fmt),
                    "audio/mpeg" if fmt == "mp3" else "audio/wav", digest(path))
            if not self._verify_artifact(self.artifacts[key]):
                raise StemError("INVALID_AUDIO")

    def _bundle_name(self, fmt, count=None):
        return "分轨-%d条-%s.zip" % (len(self.tracks) if count is None else count, fmt.upper())

    @staticmethod
    def _file_identity(info):
        return {"device": info.st_dev, "inode": info.st_ino, "size": info.st_size, "mtimeNs": info.st_mtime_ns}

    def _lease_path(self, key):
        return self.root / ".prepared-exports" / (key + ".json")

    def _persist_prepared(self, key, record, *, sharing_seconds=3.0):
        directory = self.root / ".prepared-exports"
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or not directory.is_dir():
            raise StemError("SAVE_FAILED")
        item = record["artifact"]
        payload = {"schema": 1, "owner": self._lease_owner, "key": key,
            "file": item.path.name, "name": item.name, "sha256": item.sha256,
            "expiresAt": record["expiresAt"], "identity": record["identity"],
            "released": record["released"], "state": record["state"]}
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(payload, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            # Windows: a scanner may briefly hold the just-closed lease file.
            compat.retry_sharing(functools.partial(os.replace, temporary, self._lease_path(key)),
                                 seconds=sharing_seconds)
            compat.fsync_directory(directory)
        finally:
            if temporary is not None:
                _discard(temporary)

    def _restore_prepared(self):
        directory = self.root / ".prepared-exports"
        if directory.is_symlink() or not directory.is_dir():
            return
        for lease in directory.glob("selection-*.json"):
            try:
                if lease.is_symlink() or not lease.is_file() or lease.stat().st_size > 8192:
                    continue
                try:
                    value = json.loads(lease.read_text(encoding="utf-8"))
                except UnicodeDecodeError:
                    if not compat.IS_WINDOWS:
                        raise
                    # Prior Windows builds wrote these Chinese filenames with the system code page.
                    value = json.loads(lease.read_text(encoding="gb18030"))
                key = value.get("key")
                identity, expires = value.get("identity"), value.get("expiresAt")
                if (value.get("schema") != 1 or value.get("owner") != self._lease_owner
                        or not isinstance(key, str) or not re.fullmatch(r"selection-[0-9a-f]{16}-(?:mp3|wav)", key)
                        or lease.name != key + ".json"
                        or not isinstance(value.get("file"), str) or not re.fullmatch(r"bundle-[0-9a-f]{16}\.zip", value["file"])
                        or value.get("state") not in {"building", "ready"}
                        or not isinstance(value.get("released"), bool)
                        or not isinstance(expires, (int, float)) or isinstance(expires, bool) or not math.isfinite(expires)
                        or not isinstance(identity, dict) or set(identity) != {"device", "inode", "size", "mtimeNs"}
                        or any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in identity.values())
                        or not isinstance(value.get("name"), str) or Path(value["name"]).name != value["name"]
                        or not isinstance(value.get("sha256"), str)
                        or (value["state"] == "ready" and not re.fullmatch(r"[0-9a-f]{64}", value["sha256"]))):
                    continue
                item = Artifact(self.root / value["file"], value["name"], "application/zip", value["sha256"])
                record = {"artifact": item, "expiresAt": expires,
                    "expires": time.monotonic() + min(self.prepared_ttl, max(0, expires - time.time())),
                    "readers": 0, "released": value["released"], "identity": identity, "state": value["state"]}
                self._prepared_exports[key] = record
                if (record["state"] == "ready" and self._prepared_file_matches(record)
                        and self._verify_artifact(item)):
                    self.artifacts[key] = item
            except (OSError, ValueError, TypeError, AttributeError):
                continue  # Unrecognized metadata is not authority to remove a file.
        self._prune_prepared()

    def _prepared_file_matches(self, record, info=None):
        try:
            info = info or record["artifact"].path.lstat()
            expected = record["identity"]
            if not stat.S_ISREG(info.st_mode):
                return False
            current = self._file_identity(info)
            return (current == expected if record["state"] == "ready" else
                    (current["device"], current["inode"]) == (expected["device"], expected["inode"]))
        except OSError:
            return False

    def prepared_export_valid(self, key):
        # Advisory status must never queue behind slow conversion / hashing.
        # Actual readers still take the lease lock and verify the full digest.
        record = self._prepared_exports.get(key)
        if record is None:
            return not str(key).startswith("selection-") and super().prepared_export_valid(key)
        live, record = record, dict(record)
        if not (record["state"] == "ready" and not record["released"]
                and record["expires"] > time.monotonic() and record["expiresAt"] > time.time()):
            return False
        if self._prepared_file_matches(record):
            return super().prepared_export_valid(key)
        return self._accept_lease_metadata_drift(key, live, record)

    def _accept_lease_metadata_drift(self, key, live, record):
        """Windows: a scanner/backup tag moved only the mtime of a ready ZIP.

        Same device, inode and size, and the full sha256 still matches (the base
        check re-hashes on drift); the lease then records the new identity.
        """
        if not compat.IS_WINDOWS:
            return False
        try:
            info = record["artifact"].path.lstat()
        except OSError:
            return False
        current, expected = self._file_identity(info), record["identity"]
        if not stat.S_ISREG(info.st_mode) or any(current[k] != expected[k] for k in ("device", "inode", "size")):
            return False
        if not super().prepared_export_valid(key):
            return False
        if live.get("identity") == expected:
            live["identity"] = current
            if self._bundle_lock.acquire(blocking=False):
                try:
                    # Status polling: a single attempt, never a sharing-retry wait.
                    self._persist_prepared(key, live, sharing_seconds=0)
                except (OSError, StemError):
                    pass  # The in-memory lease stays valid; restart re-checks it.
                finally:
                    self._bundle_lock.release()
        return True

    def _prune_prepared(self, *, reserve=False):
        """Only unlink exact registered files; a reader's flock survives reopen."""
        if (self.root / ".prepared-exports").is_symlink():
            return
        now = time.monotonic()
        for key, record in list(self._prepared_exports.items()):
            expired = record["expires"] <= now or record["expiresAt"] <= time.time()
            excessive = reserve and len(self._prepared_exports) >= self.prepared_limit
            if record["readers"] or not (expired or excessive or record["released"]):
                continue
            descriptor = None
            try:
                path = record["artifact"].path
                if self._prepared_file_matches(record):
                    descriptor = compat.os_open_for_cleanup(path)
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if self._prepared_file_matches(record, os.fstat(descriptor)) and self._prepared_file_matches(record):
                        path.unlink(missing_ok=True)
                # Missing/replaced files only retire metadata, never the replacement.
                self._lease_path(key).unlink(missing_ok=True)
            except OSError:
                # A cleanup failure must not turn a completed stream into a
                # failed response or permit unbounded untracked export files.
                record["released"] = True
                continue
            finally:
                if descriptor is not None:
                    os.close(descriptor)
            self._prepared_exports.pop(key)
            previous = self.artifacts.pop(key, None)
            if previous is not None:
                getattr(self, "_verified_files", {}).pop((previous.path, previous.sha256), None)

    def prepare_export(self, kind, fmt):
        if not isinstance(kind, str) or not self.can_save(kind, fmt):
            raise ValueError("请选择有效的音轨和格式。")
        if not kind.startswith("selection:"):
            self._ensure(kind, fmt)
            return kind + "-" + fmt
        with self._bundle_lock:
            if compat.IS_WINDOWS and not self._prepared_restored:
                # Local-only startup stays read-only. An explicit export can
                # restore and prune its own registered cache under the lock.
                self._restore_prepared()
                self._prepared_restored = True
            self._prune_prepared(reserve=True)
            if len(self._prepared_exports) >= self.prepared_limit:
                raise ValueError("已有下载仍在使用，或临时文件暂时无法清理。请等待下载结束后重试，不要重新分离。")
            key = "selection-" + secrets.token_hex(8) + "-" + fmt
            item = self._bundle(self._indices(kind.removeprefix("selection:")), fmt, prepared_key=key)
            self.artifacts[key] = item
            return key

    def release_prepared(self, key):
        with self._bundle_lock:
            record = self._prepared_exports.get(key)
            if record is not None:
                record["released"] = True
                try:
                    self._persist_prepared(key, record)
                except (OSError, StemError):
                    # Disk-full after a completed download must not turn that
                    # success into an error. The older lease still expires;
                    # failed cleanup stays counted against the same limit.
                    pass
                self._prune_prepared()

    @contextmanager
    def _prepared_reader(self, key):
        descriptor = None
        with self._bundle_lock:
            record = self._prepared_exports.get(key)
            if record is not None:
                if not self.prepared_export_valid(key):
                    self._prune_prepared()
                    raise ValueError("下载准备已过期，请重新点击下载；不会再次分离。")
                try:
                    descriptor = compat.os_open(record["artifact"].path, os.O_RDONLY | compat.O_NOFOLLOW)
                    fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    if not self._prepared_file_matches(record, os.fstat(descriptor)):
                        raise OSError("prepared export changed")
                except OSError:
                    if descriptor is not None:
                        os.close(descriptor)
                    raise ValueError("下载准备已失效，请重新点击下载；不会再次分离。") from None
                record["readers"] += 1
        try:
            yield
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if record is not None:
                with self._bundle_lock:
                    record["readers"] -= 1
                    self._prune_prepared()

    def serve(self, handler, key, *, attachment, before_body=None):
        kind, _, fmt = key.rpartition("-")
        if not self.can_save(kind, fmt):
            handler.send_error(404)
            return
        with self._prepared_reader(key):
            self._ensure(kind, fmt)
            return super().serve(handler, key, attachment=attachment, before_body=before_body)

    def _bundle(self, indices, fmt, *, prepared_key=None, directory=None):
        for index in indices:
            self._ensure(self.tracks[index]["key"], fmt)
        trace_export("bundle", "zip")
        self._sweep_stale_temporaries()
        self._space(sum(self.artifacts[self.tracks[i]["key"] + "-" + fmt].path.stat().st_size for i in indices))
        path = (directory or self.root) / ("bundle-" + secrets.token_hex(8) + ".zip")
        try:
            with path.open("xb") as output:
                fcntl.flock(output.fileno(), fcntl.LOCK_EX)
                if prepared_key is not None:
                    record = {"artifact": Artifact(path, self._bundle_name(fmt, len(indices)), "application/zip", ""),
                        "expires": time.monotonic() + self.prepared_ttl, "expiresAt": time.time() + self.prepared_ttl,
                        "readers": 0, "released": False, "state": "building", "identity": self._file_identity(os.fstat(output.fileno()))}
                    self._persist_prepared(prepared_key, record)
                    self._prepared_exports[prepared_key] = record
                with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
                    for index in indices:
                        item = self.artifacts[self.tracks[index]["key"] + "-" + fmt]
                        zf.write(item.path, item.name)
                output.flush()
                os.fsync(output.fileno())
                if compat.IS_WINDOWS:
                    # Publish/check final metadata only after the Windows writer closes.
                    output.close()
                with zipfile.ZipFile(path) as zf:
                    if zf.testzip() is not None:
                        raise StemError("SAVE_FAILED")
                    for index in indices:
                        source = self.artifacts[self.tracks[index]["key"] + "-" + fmt]
                        with zf.open(source.name) as stream:
                            if hashlib.file_digest(stream, "sha256").hexdigest() != source.sha256:
                                raise StemError("INVALID_AUDIO")
                item = Artifact(path, self._bundle_name(fmt, len(indices)), "application/zip", digest(path))
                if not self._verify_artifact(item):
                    raise StemError("INVALID_AUDIO")
                if prepared_key is not None:
                    record.update(artifact=item, state="ready", identity=self._file_identity(path.stat()))
                    self._persist_prepared(prepared_key, record)
            return item
        except Exception:
            # A full-bundle ZIP left in Windows staging is logged by the staging cleanup.
            _discard(path, None if prepared_key is None else "selection")
            if prepared_key is not None:
                self._prepared_exports.pop(prepared_key, None)
                if not (self.root / ".prepared-exports").is_symlink():
                    _discard(self._lease_path(prepared_key))
            raise

    @contextmanager
    def _selection(self, value, fmt):
        if fmt not in {"mp3", "wav"}:
            raise ValueError("无效格式")
        key = self.prepare_export("selection:" + value, fmt)
        try:
            with self._prepared_reader(key):
                yield key
        finally:
            self.release_prepared(key)

    def save(self, kind, fmt, directory):
        if kind.startswith("selection:"):
            with self._selection(kind.removeprefix("selection:"), fmt) as key:
                return super().save(key.rsplit("-", 1)[0], fmt, directory)
        with self._prepared_reader(kind + "-" + fmt):
            self._ensure(kind, fmt)
            return super().save(kind, fmt, directory)

    def serve_selection(self, handler, value, fmt):
        with self._selection(value, fmt) as key:
            self.serve(handler, key, attachment=True)


class PairStemWorkspace(MultiStemWorkspace):
    """Receipt-backed two-track results share the verified lazy cache policy."""
    bundle_kind = "pair"

    def __init__(self, pair, destination, *, ffmpeg, fetch, local_only=False, on_track=None):
        if not isinstance(pair, dict) or set(pair) != {"extract", "remove"}:
            raise StemError("INVALID_RESULT")
        tracks = []
        for role, label in (("remove", "伴奏-去主唱"), ("extract", "人声-主唱")):
            record = pair[role]
            if not isinstance(record, dict):
                raise StemError("INVALID_RESULT")
            sid, duration = record.get("id"), record.get("duration")
            if (not isinstance(sid, str) or not UUID_RE.fullmatch(sid)
                    or isinstance(duration, bool) or not isinstance(duration, (int, float))
                    or not math.isfinite(duration) or not 0 < duration <= 720):
                raise StemError("INVALID_RESULT")
            tracks.append({"key": role, "id": sid, "label": label, "duration": float(duration), "silent": False})
        if tracks[0]["id"] == tracks[1]["id"] or abs(tracks[0]["duration"] - tracks[1]["duration"]) > 1:
            raise StemError("INVALID_RESULT")
        super().__init__(tracks, destination, ffmpeg=ffmpeg, fetch=fetch, local_only=local_only, on_track=on_track)

    def _artifact_name(self, index, track, fmt):
        return track["label"] + "." + fmt

    def _bundle_name(self, fmt, count=None):
        return "人声与伴奏-" + fmt.upper() + ".zip"

    def snapshot(self):
        return {**StemWorkspace.snapshot(self), "mode": "lead_vocal"}
