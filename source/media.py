"""Local video inspection and rendering for Кадр."""
from bisect import bisect_left
import hashlib
import json
from tempfile import TemporaryDirectory
import math
import shutil
import subprocess
from time import monotonic
import sys
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ExportCancelled(Exception):
    pass


@dataclass(frozen=True)
class Video:
    path: Path
    seconds: float
    width: int
    height: int
    fps: Fraction
    video_index: int
    audio_index: int | None
    decoder: str | None = None
    codec: str | None = None
    prepared: Path | None = None
    excluded_range: tuple[float, float] | None = None

    @property
    def original_seconds(self):
        if self.excluded_range is None:
            return self.seconds
        start, end = self.excluded_range
        return self.seconds + (end - start)

    def with_excluded_range(self, cut):
        total = self.original_seconds
        if cut is None:
            return replace(self, seconds=total, excluded_range=None) if self.excluded_range else self
        start, end = cut
        if total < end <= total + .0005:
            end = total
        if not (0 <= start < end <= total):
            raise ValueError("Укажите начало и конец вырезаемого участка в пределах исходника.")
        remaining = round(total - (end - start), 9)
        if remaining < min(total, 1 / float(self.fps)) - 1e-8:
            raise ValueError("В проекте должен остаться хотя бы один кадр исходника.")
        return replace(self, seconds=remaining, excluded_range=(start, end))

    def file_position(self, position):
        if self.excluded_range and position >= self.excluded_range[0]:
            start, end = self.excluded_range
            return position + (end - start)
        return position

    def file_spans(self, start, duration):
        if self.excluded_range is None:
            return ((start, duration),)
        cut, _ = self.excluded_range
        end = min(self.seconds, start + duration)
        boundary = min(end, cut)
        spans = []
        if boundary - start > 1e-8:
            spans.append((start, boundary - start))
        after = max(start, cut)
        if end - after > 1e-8:
            spans.append((self.file_position(after), end - after))
        return spans


@dataclass(frozen=True)
class AdOverlay:
    position: float
    resolution: str = "Авто"
    rate: str = "Как в видео"


@dataclass(frozen=True)
class RunningAd:
    media: Video
    start: float
    source_start: float
    duration: float
    gain: int = 100
    resolution: str = "Авто"
    rate: str = "Как в видео"

    def from_time(self, offset):
        passed = max(0, offset - self.start)
        if passed >= self.duration:
            return None
        return replace(self, start=max(0, self.start - offset), source_start=self.source_start + passed,
                       duration=self.duration - passed)


@dataclass(frozen=True)
class Banner:
    media: Video
    start: float
    duration: float
    height: int
    top: bool
    reserve: bool
    opacity: int
    phase: float = 0.0
    bounds: tuple[float, float] | None = None
    box: tuple[int, int, int, int] | None = None
    repeat: bool = False

    @property
    def is_still(self):
        return (self.media.seconds <= 1 / float(self.media.fps)
                or self.media.codec in {"png", "mjpeg", "webp"})

    def frame_range(self, fps):
        start, end = self.bounds or (0, self.media.seconds)
        stop = max(1, first_frame(end, fps))
        return min(stop-1, first_frame(start, fps)), stop

    def animation_index(self, frames_since_start, fps):
        first, stop = self.frame_range(fps)
        index = max(0, math.floor(self.phase * fps + 1e-7)) + frames_since_start
        length = stop - first
        return index % length if self.repeat else min(index, length-1)

    def asset_position(self, output_frame, fps):
        start = first_frame(self.start, fps)
        if not start <= output_frame < first_frame(self.start + self.duration, fps):
            return None
        first, _ = self.frame_range(fps)
        index = 0 if self.is_still else self.animation_index(output_frame-start, fps)
        left, right = self.bounds or (0, self.media.seconds)
        return max(left, min(right, float((first + index) / fps)))


def first_frame(seconds, fps):
    """First frame on the output grid which is at or after the given time."""
    return max(0, math.ceil(seconds * fps - 1e-7))


@dataclass(frozen=True)
class Picture:
    rotation: int = 0
    mirrored: bool = False
    brightness: int = 0
    contrast: int = 100

    @classmethod
    def from_settings(cls, saved):
        if not isinstance(saved, dict):
            return cls()
        try:
            rotation = int(saved.get("rotation", 0))
            brightness = int(saved.get("brightness", 0))
            contrast = int(saved.get("contrast", 100))
        except (TypeError, ValueError, OverflowError):
            return cls()
        return cls(rotation if rotation in (0, 90, 180, 270) else 0,
                   saved.get("mirrored") is True, max(-40, min(40, brightness)),
                   max(50, min(150, contrast)))

    def filters(self):
        filters = {0: [], 90: ["transpose=clock"], 180: ["hflip", "vflip"],
                   270: ["transpose=cclock"]}[self.rotation]
        if self.mirrored:
            filters.append("hflip")
        if self.brightness or self.contrast != 100:
            filters.append(f"eq=brightness={self.brightness / 100:g}:contrast={self.contrast / 100:g}")
        return filters


BANNER_EXTENSIONS = (".gif", ".apng", ".png", ".webp", ".jpg", ".jpeg", ".webm", ".mp4", ".mov")


@dataclass(frozen=True)
class LowerVideo:
    media: Video
    start: float
    end: float
    gain: int = 100
    picture: Picture = Picture()
    fill: bool = True
    rate: str = "Как в видео"

    def at(self, elapsed):
        position = self.start + elapsed
        frame = 1 / float(self.media.fps)
        last = max(self.start, (math.ceil(self.end / frame - 1e-8) - 1) * frame)
        return replace(self, start=min(position, last), gain=self.gain if position < self.end else 0)


def lower_clip_start(start, index, paused_ads, ad_duration):
    return start + bisect_left(paused_ads, index) * ad_duration


def tool(name):
    root = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
    bundled = root / "engine" / (name + ".exe")
    executable = str(bundled) if bundled.is_file() else shutil.which(name)
    if not executable:
        raise ValueError(f"Не найден компонент {name}. Проверьте папку engine.")
    return executable


def inspect(path):
    if path.suffix.lower() != ".mp4":
        raise ValueError("Выберите файл в формате MP4.")
    return inspect_media(path)


def inspect_banner(path, cache):
    if path.suffix.lower() not in BANNER_EXTENSIONS:
        raise ValueError("Выберите GIF, APNG, PNG, WebP, JPEG, WebM, MP4 или MOV.")
    media = inspect_media(path, allow_still=True)
    if media.codec not in {"webp_anim", "apng"}:
        return media

    # These image demuxers do not all support timestamp-safe input looping.
    # Keep one seekable, alpha-preserving cycle for preview and export.
    cache.mkdir(parents=True, exist_ok=True)
    stat = path.stat()
    key = hashlib.sha256(f"{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}|banner-v1".encode()).hexdigest()
    prepared = cache / (key + ".mkv")
    if not prepared.is_file():
        with TemporaryDirectory(dir=cache) as directory:
            draft = Path(directory) / "cycle.mkv"
            try:
                result = subprocess.run(
                    [tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-nostdin",
                     *input_media(media), "-map", f"0:{media.video_index}", "-an", "-vf", "fps=60",
                     "-c:v", "ffv1", "-pix_fmt", "bgra", str(draft)],
                    capture_output=True, timeout=90, creationflags=NO_WINDOW,
                )
            except subprocess.TimeoutExpired as exc:
                raise ValueError("Баннер слишком долго подготавливается. Попробуйте GIF или WebM.") from exc
            if result.returncode:
                raise ValueError("Не удалось прочитать анимированный баннер. Попробуйте GIF или WebM.")
            try:
                draft.replace(prepared)
            except OSError:
                if not prepared.is_file():
                    raise
    cycle = inspect_media(prepared)
    return replace(cycle, path=path, prepared=prepared)


def inspect_media(path, allow_still=False):
    result = subprocess.run(
        [tool("ffprobe"), "-v", "error", "-show_streams", "-show_format",
         "-of", "json", str(path)],
        capture_output=True, check=True, timeout=20, creationflags=NO_WINDOW,
    )
    data = json.loads(result.stdout)
    streams = data.get("streams", [])
    video = next((item for item in streams if item["codec_type"] == "video"
                  and not item.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise ValueError("В файле нет видеодорожки.")
    raw_duration = video.get("duration", "N/A")
    if raw_duration in ("N/A", "0", None):
        raw_duration = data.get("format", {}).get("duration", 0)
    try:
        seconds = float(raw_duration)
    except (ValueError, TypeError):
        seconds = 0
    if not math.isfinite(seconds) or seconds <= 0:
        if not allow_still:
            raise ValueError("Не удалось определить длительность видео.")
        seconds = 1
    width, height = video["width"], video["height"]
    rotation = next((item.get("rotation", 0) for item in video.get("side_data_list", [])
                     if "rotation" in item), video.get("tags", {}).get("rotate", 0))
    if round(float(rotation)) % 180 == 90:
        width, height = height, width
    try:
        fps = Fraction(video.get("avg_frame_rate", "30"))
    except (ZeroDivisionError, ValueError):
        fps = Fraction(30)
    if not 1 <= fps <= 120:
        fps = Fraction(30)
    audio = next((item["index"] for item in streams if item["codec_type"] == "audio"), None)
    tags = {key.lower(): value for key, value in video.get("tags", {}).items()}
    codec = video.get("codec_name")
    decoder = {"vp9": "libvpx-vp9", "vp8": "libvpx"}.get(codec) if tags.get("alpha_mode") == "1" else None
    return Video(path, seconds, width, height, fps, video["index"], audio, decoder, codec)


def input_media(media):
    decoder = ["-c:v", media.decoder] if media.decoder else []
    return [*decoder, "-i", str(media.prepared or media.path)]


def clip_count(video, length):
    return math.ceil(round(video.seconds, 6) / length)


def clip_bounds(video, length, index):
    start = index * length
    return start, min(video.seconds, start + length)


def timestamp(seconds):
    millis = round(seconds * 1000)
    whole, ms = divmod(millis, 1000)
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    clock = f"{hours:02}:{minutes:02}:{secs:02}" if hours else f"{minutes:02}:{secs:02}"
    return f"{clock}.{ms:03}".rstrip("0") if ms else clock


def argument_time(seconds):
    return f"{seconds:.6f}"


def pause_frame(video, position, end):
    return max(0, min(position, end - 1 / float(video.fps)))


def clip_parts(video, length, index, ad, insertion, bounds=None, gains=(100, 100), ad_bounds=None):
    start, end = bounds or clip_bounds(video, length, index)
    duration = end - start
    parts = [(video, start, duration, gains[0])]
    if ad and insertion and insertion[0] == index:
        offset = insertion[1]
        parts = ([(video, start, offset, gains[0])] if offset else [])
        ad_start, ad_end = ad_bounds or (0, ad.seconds)
        parts.append((ad, ad_start, ad_end - ad_start, gains[1]))
        if offset < duration:
            parts.append((video, start + offset, duration - offset, gains[0]))
    return parts


def ad_render_plan(video, ad, offset, bounds, ad_bounds, gain, options=None):
    options = dict(options or {})
    pause = options.pop("pause_source", True)
    start, end = bounds
    if pause:
        return AdOverlay(pause_frame(video, start + offset, end), **options)
    ad_start, ad_end = ad_bounds or (0, ad.seconds)
    return RunningAd(ad, offset, ad_start, min(ad_end - ad_start, end - start - offset), gain, **options)


EXPORT_FORMATS = ("Как в исходнике", "9:16 · вписать", "9:16 · заполнить", "1:1 · вписать",
                  "1:1 · заполнить", "16:9 · вписать", "16:9 · заполнить")
EXPORT_CANVASES = {"9:16": (1080, 1920), "1:1": (1080, 1080), "16:9": (1920, 1080)}
EXPORT_SIZES = {"Авто": None, "480p": 480, "720p": 720, "1080p": 1080, "1440p": 1440, "2160p": 2160}
EXPORT_RATES = {"Как в видео": None, "24 FPS": 24, "30 FPS": 30, "60 FPS": 60}
EXPORT_QUALITIES = {"Стандартное": (19, "fast"), "Высокое": (16, "medium"),
                    "Компактное": (25, "fast")}
EXPORT_CONTAINERS = ("MP4", "MOV", "MKV", "WebM")


def export(video, length, ad, insertion, output_dir, cancelled, notify, overrides=None,
           gains=(100, 100), selected=None, layout=EXPORT_FORMATS[0], quality="Стандартное",
           excluded=frozenset(), ad_bounds=None, resolution="Авто", rate="Как в видео", banner=None,
           container="MP4", picture=Picture(), on_saved=None, ad_options=None, ad_placements=None, lower=None):
    candidates = range(clip_count(video, length)) if selected is None else (selected,)
    indexes = [index for index in candidates if index not in excluded]
    total = len(indexes)
    if not total:
        raise ValueError("Включите хотя бы один фрагмент для экспорта.")
    paused_ads, ad_duration = (), 0
    if lower and ad and not banner and (ad_options or {}).get("pause_source", True):
        ad_start, ad_end = ad_bounds or (0, ad.seconds)
        ad_duration = ad_end - ad_start
        placements = ad_placements if ad_placements is not None else (dict([insertion]) if insertion else {})
        paused_ads = sorted(placements.keys() - excluded)
    output_dir.mkdir()
    files = []
    for completed, index in enumerate(indexes):
        if cancelled.is_set():
            raise ExportCancelled
        if ad_placements is None:
            placement = insertion if insertion and insertion[0] == index else None
        else:
            placement = (index, ad_placements[index]) if index in ad_placements else None
        active_banner = banner if banner and placement else None
        if active_banner and ad_placements is not None:
            active_banner = replace(active_banner, start=placement[1])
        bounds = (overrides or {}).get(index) or clip_bounds(video, length, index)
        overlay = None
        if ad and not banner and placement:
            overlay = ad_render_plan(video, ad, placement[1], bounds, ad_bounds, gains[1], ad_options)
        separate_ad = ad if not banner and not isinstance(overlay, RunningAd) else None
        parts = clip_parts(video, length, index, separate_ad, placement, bounds, gains, ad_bounds)
        lower_segment = lower.at(lower_clip_start(bounds[0], index, paused_ads, ad_duration)) if lower else None
        notify(completed, total)
        filename = output_dir / f"Ролик_{index + 1:03}.{container.lower()}"
        temporary = output_dir / f".{filename.stem}.partial{filename.suffix}"
        try:
            render(parts, video, temporary, cancelled, layout, quality,
                   lambda fraction: notify(completed + fraction, total),
                   resolution=resolution, rate=rate, banner=active_banner, picture=picture, ad_overlay=overlay, lower=lower_segment)
            if cancelled.is_set():
                raise ExportCancelled
            temporary.replace(filename)
            files.append((index, filename))
            if on_saved is not None:
                on_saved(index, filename)
        finally:
            temporary.unlink(missing_ok=True)
    notify(total, total)
    return files


def output_size(video, layout, resolution="Авто", picture=Picture()):
    source_size = (video.height, video.width) if picture.rotation % 180 else (video.width, video.height)
    width, height = EXPORT_CANVASES.get(layout.split(" · ")[0], source_size)
    short = EXPORT_SIZES[resolution]
    if short is not None:
        ratio = min(short / min(width, height), 7680 / max(width, height))
        width, height = round(width * ratio), round(height * ratio)
    return max(2, (width + 1) // 2 * 2), max(2, (height + 1) // 2 * 2)


def upper_half_height(height):
    return max(2, height // 4 * 2)


def compose(parts, video, layout, size=None, fps=None, banner=None, audio=True, picture=Picture(), ad_overlay=None, lower=None):
    parts = [(media, file_start, take, gain) for media, start, duration, gain in parts
             for file_start, take in media.file_spans(start, duration)]
    args = [tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error",
            "-xerror", "-filter_complex_threads", "2"]
    graph = []
    outputs = []
    width, height = output_size(video, layout, picture=picture)
    if size is not None:
        width, height = size
    lower_height = 0
    if lower:
        full_height = max(4, height)
        height = upper_half_height(full_height)
        lower_height = full_height - height
    fps = fps or video.fps
    fill = layout.endswith(" · заполнить")
    scale_mode = "increase" if fill else "decrease"
    frame_filter = (f"crop={width}:{height}" if fill else
                    f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2")
    scale = (f"scale={width}:{height}:force_original_aspect_ratio={scale_mode}:"
             "force_divisible_by=2:reset_sar=1")
    source_framing = ",".join([*picture.filters(), scale, frame_filter])
    extra_inputs = []
    for index, (media, start, duration, gain) in enumerate(parts):
        time = argument_time(duration)
        args += ["-ss", argument_time(start), *input_media(media)]
        if isinstance(ad_overlay, AdOverlay) and media is not video:
            background = len(parts)
            extra_inputs = ["-ss", argument_time(video.file_position(ad_overlay.position)), *input_media(video)]
            ad_filters = ad_framing(media, ad_overlay, width, height)
            graph.extend((
                f"[{background}:{video.video_index}]trim=end_frame=1,setpts=PTS-STARTPTS,"
                f"{source_framing},format=yuv420p,tpad=stop_mode=clone:stop_duration={time},"
                f"fps={fps},trim=duration={time}[frozen]",
                f"[{index}:{media.video_index}]{ad_filters},format=yuva420p,fps={fps},"
                f"tpad=stop_mode=clone:stop_duration={time},trim=duration={time},setpts=PTS-STARTPTS[insert]",
                f"[frozen][insert]overlay=(main_w-overlay_w)/2:(main_h-overlay_h)/2:shortest=1[v{index}]",
            ))
        else:
            framing = source_framing if media is video else f"{scale},{frame_filter}"
            graph.append(
                f"[{index}:{media.video_index}]{framing},setsar=1,format=yuv420p,fps={fps},"
                f"tpad=stop_mode=clone:stop_duration={time},"
                f"trim=duration={time},setpts=PTS-STARTPTS[v{index}]"
            )
        if not audio and len(parts) == 1:
            continue
        if media.audio_index is None:
            graph.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={time}[a{index}]")
        else:
            graph.append(
                f"[{index}:{media.audio_index}]aresample=48000:async=1:first_pts=0,"
                f"aformat=channel_layouts=stereo,volume={gain / 100:g},apad,atrim=duration={time},"
                f"asetpts=PTS-STARTPTS[a{index}]"
            )
        outputs.append(f"[v{index}][a{index}]")
    if len(parts) > 1:
        graph.append("".join(outputs) + f"concat=n={len(parts)}:v=1:a=1[v][a]")
        video_label, audio_label = "[v]", "[a]"
    else:
        video_label, audio_label = "[v0]", "[a0]"
    args += extra_inputs
    if isinstance(ad_overlay, RunningAd) and ad_overlay.duration > 1e-6:
        args += ["-ss", argument_time(ad_overlay.source_start), *input_media(ad_overlay.media)]
        video_label, audio_label = apply_running_ad(
            graph, video_label, audio_label, len(parts), ad_overlay, width, height, fps, audio)
    if banner:
        take = min(banner.duration, sum(part[2] for part in parts) - banner.start)
        if take > 0:
            input_index = len(parts) + bool(extra_inputs)
            source_args, video_label = apply_banner(graph, video_label, input_index, banner, width, height,
                                                   take, fps)
            args += source_args
    if lower:
        input_index = len(parts) + bool(extra_inputs)
        if isinstance(ad_overlay, RunningAd) and ad_overlay.duration > 1e-6:
            input_index += 1
        if banner and take > 0:
            input_index += 1
        duration = argument_time(sum(part[2] for part in parts))
        lower_take = argument_time(min(lower.end - lower.start, float(duration)))
        args += ["-ss", argument_time(lower.start), *input_media(lower.media)]
        mode = "increase" if lower.fill else "decrease"
        framing = (f"crop={width}:{lower_height}" if lower.fill else
                   f"pad={width}:{lower_height}:(ow-iw)/2:(oh-ih)/2")
        rate = EXPORT_RATES[lower.rate]
        filters = [
            f"trim=duration={lower_take}", "setpts=PTS-STARTPTS", *lower.picture.filters(),
            f"scale={width}:{lower_height}:force_original_aspect_ratio={mode}:force_divisible_by=2:reset_sar=1",
            framing, "format=yuv420p", f"tpad=stop_mode=clone:stop_duration={duration}",
        ]
        if rate:
            filters.append(f"fps={rate}")
        filters.extend((f"fps={fps}", f"trim=duration={duration}"))
        graph.append(f"[{input_index}:{lower.media.video_index}]" + ",".join(filters) + "[lower]")
        graph.append(f"{video_label}[lower]vstack=inputs=2:shortest=1[stacked]")
        video_label = "[stacked]"
        if audio and lower.gain and lower.media.audio_index is not None:
            graph.append(f"[{input_index}:{lower.media.audio_index}]aresample=48000:async=1:first_pts=0,"
                         f"aformat=channel_layouts=stereo,atrim=duration={lower_take},"
                         f"asetpts=PTS-STARTPTS,volume={lower.gain / 100:g},apad[loweraudio]")
            graph.append(f"{audio_label}[loweraudio]amix=inputs=2:duration=first:normalize=0,"
                         "alimiter=limit=0.95:level=0:latency=1[mixed]")
            audio_label = "[mixed]"
    if not audio and len(parts) > 1:
        graph.append(audio_label + "anullsink")
    result = args + ["-filter_complex", ";".join(graph), "-map", video_label]
    return result + ["-map", audio_label] if audio else result


def ad_framing(media, plan, width, height):
    inside_w, inside_h = max(2, int(width * .9) // 2 * 2), max(2, int(height * .9) // 2 * 2)
    filters = []
    if rate := EXPORT_RATES[plan.rate]:
        filters.append(f"fps={rate}")
    if plan.resolution != "Авто":
        ad_w, ad_h = output_size(media, EXPORT_FORMATS[0], plan.resolution)
        filters.append(f"scale={ad_w}:{ad_h}:reset_sar=1")
    filters.append(f"scale={inside_w}:{inside_h}:force_original_aspect_ratio=decrease:"
                   "force_divisible_by=2:reset_sar=1")
    return ",".join(filters)


def apply_running_ad(graph, video, audio_label, index, plan, width, height, fps, audio):
    media, take = plan.media, argument_time(plan.duration)
    start = first_frame(plan.start, fps)
    end = first_frame(plan.start + plan.duration, fps)
    graph.extend((
        f"[{index}:{media.video_index}]{ad_framing(media, plan, width, height)},format=yuva420p,fps={fps},"
        f"tpad=stop_mode=clone:stop_duration={take},trim=duration={take},"
        f"settb=1/({fps}),setpts=PTS-STARTPTS+{start}[running_ad]",
        f"{video}[running_ad]overlay=(main_w-overlay_w)/2:(main_h-overlay_h)/2:"
        f"eof_action=pass:repeatlast=0:enable='gte(t,{start}/({fps})-0.000001)*"
        f"lt(t,{end}/({fps})-0.000001)'[with_ad]",
    ))
    if audio and media.audio_index is not None:
        delay = round(plan.start * 48000)
        graph.extend((
            f"[{index}:{media.audio_index}]aresample=48000:async=1:first_pts=0,"
            f"aformat=channel_layouts=stereo,volume={plan.gain / 100:g},apad,atrim=duration={take},"
            f"asetpts=PTS-STARTPTS,adelay={delay}S:all=1[running_sound]",
            f"{audio_label}[running_sound]amix=inputs=2:duration=first:normalize=0,"
            "alimiter=limit=0.95:level=0:latency=1[with_sound]",
        ))
        audio_label = "[with_sound]"
    return "[with_ad]", audio_label


def apply_banner(graph, video_label, input_index, banner, width, height, take, fps):
    band = min(max(2, height-2), max(2, int(height * banner.height / 200) * 2))
    y = 0 if banner.top else height - band
    show_frame = first_frame(banner.start, fps)
    end_frame = first_frame(banner.start + take, fps)
    activation = f"enable='gte(n,{show_frame})*lt(n,{end_frame})'"
    scale = f"{width}:{band}:force_original_aspect_ratio=decrease:reset_sar=1"
    position = f"x=(main_w-overlay_w)/2:y={y}+({band}-overlay_h)/2"
    if banner.box:
        x, y, wide, tall = banner.box
        left, top = int(width*x/200)*2, int(height*y/200)*2
        right, bottom = int(width*(x+wide)/200)*2, int(height*(y+tall)/200)*2
        scale = f"{max(2, right-left)}:{max(2, bottom-top)}:reset_sar=1"
        position = f"x={min(left,width-2)}:y={min(top,height-2)}"
    if not banner.box and banner.reserve and height >= 4:
        available = height - band
        region_y = band if banner.top else 0
        graph.extend((
            f"{video_label}split[full_frame][video_in_band]",
            f"[video_in_band]scale={width}:{available}:force_original_aspect_ratio=decrease:"
            f"force_divisible_by=2:reset_sar=1,"
            f"pad={width}:{height}:(ow-iw)/2:{region_y}+({available}-ih)/2[reserved_frame]",
            f"[full_frame][reserved_frame]overlay={activation}[banner_base]",
        ))
        video_label = "[banner_base]"
    source = f"[{input_index}:{banner.media.video_index}]"
    inputs = input_media(banner.media)
    select_cycle, loop = "", ""
    if not banner.is_still:
        first, stop = banner.frame_range(fps)
        phase = banner.animation_index(0, fps)
        frames = max(1, end_frame - show_frame)
        wrap = banner.repeat and phase + frames > stop-first
        if wrap:
            loop = (f"loop=loop=-1:size={stop-first}:start=0,"
                    f"trim=start_frame={phase}:end_frame={phase+frames},")
        else:
            first += phase
            stop = min(stop, first + frames)
        seek = 0
        if banner.media.prepared or banner.media.path.suffix.lower() in {".mp4", ".webm", ".mov"}:
            seek = max(0, first - math.ceil(2 * fps))
        inputs = ["-ss", argument_time(seek / fps), "-t", argument_time((stop-seek+2) / fps), *inputs]
        select_cycle = (f"fps={fps}:start_time=0,tpad=stop_mode=clone:stop=2,"
                        f"trim=start_frame={first-seek}:end_frame={stop-seek},setpts=PTS-STARTPTS,")
    graph.append(
        f"{source}{select_cycle}format=rgba,scale={scale},"
        f"format=rgba,colorchannelmixer=aa={banner.opacity / 100:g},format=yuva420p,{loop}"
        f"settb=1/({fps}),setpts=PTS-STARTPTS+{show_frame}[banner_asset]"
    )
    graph.append(f"{video_label}[banner_asset]overlay={position}:repeatlast=1:{activation}[banner_result]")
    return inputs, "[banner_result]"


def render(parts, video, destination, cancelled, layout=EXPORT_FORMATS[0],
           quality="Стандартное", progress=None, resolution="Авто", rate="Как в видео", banner=None,
           picture=Picture(), ad_overlay=None, lower=None):
    args = compose(parts, video, layout, output_size(video, layout, resolution, picture),
                   EXPORT_RATES[rate], banner, picture=picture, ad_overlay=ad_overlay, lower=lower)
    crf, preset = EXPORT_QUALITIES[quality]
    duration_total = sum(part[2] for part in parts)
    if progress:
        args += ["-progress", "pipe:2", "-nostats"]
    if destination.suffix.lower() == ".webm":
        args += ["-c:v", "libvpx-vp9", "-crf", str(crf + 10), "-b:v", "0",
                 "-cpu-used", "4", "-row-mt", "1", "-c:a", "libopus", "-b:a", "128k"]
    else:
        args += ["-c:v", "libx264", "-preset", preset, "-crf", str(crf),
                 "-c:a", "aac", "-b:a", "192k"]
        if destination.suffix.lower() == ".mp4":
            args += ["-movflags", "+faststart+negative_cts_offsets", "-use_editlist", "0"]
        elif destination.suffix.lower() == ".mov":
            args += ["-movflags", "+faststart"]
    args += ["-t", argument_time(duration_total), str(destination)]
    with TemporaryDirectory() as folder:
        log_path = Path(folder) / "ffmpeg.log"
        with log_path.open("wb") as log, subprocess.Popen(
            args, stdout=subprocess.DEVNULL, stderr=log, creationflags=NO_WINDOW
        ) as process:
            monitor_render(process, log_path, cancelled, progress, duration_total)


def monitor_render(process, log_path, cancelled, progress, duration_total):
    ahead = 0
    while True:
        try:
            process.wait(timeout=.25)
            break
        except subprocess.TimeoutExpired:
            if cancelled.is_set():
                process.kill()
                process.wait()
                raise ExportCancelled
            if progress:
                with log_path.open("rb") as stream:
                    end = stream.seek(0, 2)
                    if end > ahead:
                        stream.seek(ahead)
                        lines = stream.read(end - ahead).splitlines()
                        ahead = end
                        for line in reversed(lines):
                            if line.startswith(b"out_time_us=") and line[12:].isdigit():
                                progress(min(.999, int(line[12:]) / 1e6 / duration_total))
                                break
    if process.returncode:
        detail = log_path.read_text(encoding="utf-8", errors="replace").strip()
        raise ValueError(f"Ошибка обработки видео.\n\n{detail[-1000:]}")


def still(video, position, width, height, cancelled, tile=False):
    if cancelled.is_set():
        return b""
    position = max(0, min(position, video.seconds - 1 / float(video.fps)))
    mode = "increase" if tile else "decrease"
    scaling = f"scale={width}:{height}:force_original_aspect_ratio={mode}:reset_sar=1"
    if tile:
        scaling += f",crop={width}:{height}"
    args = [tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error",
            "-ss", argument_time(video.file_position(position)), *input_media(video),
            "-map", f"0:{video.video_index}", "-frames:v", "1", "-an",
            "-vf", scaling,
            "-threads", "1", "-c:v", "png", "-f", "image2pipe", "-"]
    return capture_png(args, cancelled)


def preview_still(media, position, width, height, video, layout, banner, picture, cancelled, ad_overlay=None, lower=None):
    position = max(0, min(position, media.seconds - 1 / float(media.fps)))
    take = 2 / float(video.fps)
    args = compose([(media, position, take, 100)], video, layout, (width, height),
                   banner=banner, audio=False, picture=picture, ad_overlay=ad_overlay, lower=lower)
    args += ["-frames:v", "1", "-an", "-threads", "1", "-c:v", "png", "-f", "image2pipe", "-"]
    return capture_png(args, cancelled)


def banner_still(video, position, banner, width, height, layout, cancelled):
    width, height = max(4, width // 2 * 2), max(4, height // 2 * 2)
    return preview_still(video, position, width, height, video, layout, banner, Picture(), cancelled)


def capture_png(args, cancelled):
    if cancelled.is_set():
        return b""
    deadline = monotonic() + 12
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=NO_WINDOW) as process:
        while True:
            try:
                data, _ = process.communicate(timeout=.05)
                return data if process.returncode == 0 else b""
            except subprocess.TimeoutExpired:
                if cancelled.is_set() or monotonic() >= deadline:
                    process.kill()
                    process.communicate()
                    return b""
