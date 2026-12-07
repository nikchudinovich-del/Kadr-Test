"""Persistent local projects and public video import."""
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from media import NO_WINDOW, inspect, tool

SITES = ("youtube.com", "youtu.be", "twitch.tv", "tiktok.com", "vimeo.com")


def save_project(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_suffix(".tmp")
    staged.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    staged.replace(path)


def read_project(path):
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("version") != 1:
        raise ValueError("Эта версия проекта не поддерживается.")
    if not isinstance(value.get("source"), str) or not value["source"]:
        raise ValueError("В проекте отсутствует путь к исходному видео.")
    return value


def check_url(value):
    if not isinstance(value, str):
        raise ValueError("Сначала проверьте ссылку.")
    try:
        parsed = urlsplit(value.strip())
        host = parsed.hostname or ""
        supported = any(host == site or host.endswith("." + site) for site in SITES)
        if parsed.scheme == "https" and supported and not parsed.username and not parsed.password and not parsed.port:
            if host in ("vimeo.com", "www.vimeo.com") and re.fullmatch(r"/[0-9]+/?", parsed.path) and not parsed.query:
                return "https://player.vimeo.com/video/" + parsed.path.strip("/")
            return parsed.geturl()
    except ValueError:
        pass
    raise ValueError("Введите HTTPS-ссылку на видео YouTube, Twitch, TikTok или Vimeo.")


def invoke(arguments, timeout):
    js = tool("deno")
    command = [tool("yt-dlp"), "--ignore-config", "--no-playlist", "--no-warnings",
               "--no-progress", "--socket-timeout", "12", "--retries", "1",
               "--extractor-retries", "1", "--js-runtimes", f"deno:{js}",
               "--ffmpeg-location", str(Path(tool("ffmpeg")).parent)]
    try:
        result = subprocess.run(command + arguments, capture_output=True, encoding="utf-8",
                                errors="replace", creationflags=NO_WINDOW, timeout=timeout,
                                env={**os.environ, "YTDLP_NO_PLUGINS": "1"})
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Площадка слишком долго отвечает. Попробуйте снова.") from exc
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()
        suffix = f"\n\n{detail[-1][:330]}" if detail else ""
        raise ValueError("Площадка не дала загрузить видео. Проверьте доступ к нему в браузере." + suffix)
    return result.stdout


def qualities(url):
    data = json.loads(invoke(["--dump-single-json", "--skip-download", "--", url], 75))
    if data.get("is_live") or data.get("live_status") == "is_upcoming":
        raise ValueError("Выберите запись или клип. Прямой эфир нужно сначала завершить.")
    heights = {
        fmt["height"] for fmt in data.get("formats", [])
        if isinstance(fmt.get("height"), int) and fmt["height"] > 0
        and fmt.get("vcodec") != "none" and not fmt.get("has_drm")
    }
    if not heights:
        raise ValueError("Для этой записи площадка не сообщила доступное качество.")
    return [f"{height}p" for height in sorted(heights, reverse=True)]


def download(url, quality, directory, sample=False):
    if not re.fullmatch(r"[1-9]\d{1,4}p", quality):
        raise ValueError("Выберите качество из списка.")
    directory.mkdir(parents=True, exist_ok=True)
    height = int(quality[:-1])
    with TemporaryDirectory(dir=directory) as staging:
        section = ["--download-sections", "*0-30"] if sample else []
        invoke(["--restrict-filenames", *section,
                "-f", f"bv[height={height}]+ba/b[height={height}]",
                "--merge-output-format", "mp4", "--remux-video", "mp4",
                "-o", str(Path(staging) / "%(id)s.%(ext)s"), "--", url], 1800)
        files = list(Path(staging).glob("*.mp4"))
        if len(files) != 1:
            raise ValueError("Площадка не вернула один готовый файл MP4.")
        inspect(files[0])
        result = directory / files[0].name
        number = 2
        while True:
            try:
                files[0].rename(result)
                break
            except FileExistsError:
                result = directory / f"{files[0].stem} ({number}).mp4"
                number += 1
    return inspect(result)
