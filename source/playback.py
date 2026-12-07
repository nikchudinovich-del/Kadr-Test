"""Streaming, in-editor preview using FFmpeg and Windows PCM output."""
import ctypes
from array import array
from dataclasses import replace
import logging
import queue
import struct
import subprocess
import threading
import time

from media import NO_WINDOW, Picture, RunningAd, argument_time, compose, output_size

FPS = 24
RATE = 48000
BLOCK = 4


class WaveFormat(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("format", ctypes.c_uint16), ("channels", ctypes.c_uint16),
                ("samples", ctypes.c_uint32), ("bytes", ctypes.c_uint32),
                ("align", ctypes.c_uint16), ("bits", ctypes.c_uint16), ("extra", ctypes.c_uint16)]


class WaveHeader(ctypes.Structure):
    _fields_ = [("data", ctypes.c_void_p), ("length", ctypes.c_uint32),
                ("recorded", ctypes.c_uint32), ("user", ctypes.c_size_t),
                ("flags", ctypes.c_uint32), ("loops", ctypes.c_uint32),
                ("next", ctypes.c_void_p), ("reserved", ctypes.c_size_t)]


class WaveTime(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_uint32), ("value", ctypes.c_uint32 * 2)]


class WaveOutput:
    def __init__(self):
        self.api = ctypes.windll.winmm
        self.handle = ctypes.c_void_p()
        self.buffers = []
        spec = WaveFormat(1, 2, RATE, RATE * BLOCK, BLOCK, 16, 0)
        self.api.waveOutOpen.argtypes = (ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32,
                                        ctypes.POINTER(WaveFormat), ctypes.c_size_t, ctypes.c_size_t,
                                        ctypes.c_uint32)
        if self.api.waveOutOpen(ctypes.byref(self.handle), 0xffffffff, ctypes.byref(spec), 0, 0, 0):
            raise OSError("No usable Windows audio output")

    def collect(self):
        for buffer, header in self.buffers[:]:
            if header.flags & 1 and self.api.waveOutUnprepareHeader(
                    self.handle, ctypes.byref(header), ctypes.sizeof(header)) == 0:
                self.buffers.remove((buffer, header))

    def submit(self, pcm):
        buffer = ctypes.create_string_buffer(pcm)
        header = WaveHeader(ctypes.addressof(buffer), len(pcm))
        if self.api.waveOutPrepareHeader(self.handle, ctypes.byref(header), ctypes.sizeof(header)):
            raise OSError("Cannot prepare PCM")
        self.buffers.append((buffer, header))
        if self.api.waveOutWrite(self.handle, ctypes.byref(header), ctypes.sizeof(header)):
            raise OSError("Cannot play PCM")

    def seconds(self):
        playback = WaveTime(2)
        if self.api.waveOutGetPosition(self.handle, ctypes.byref(playback), ctypes.sizeof(playback)):
            raise OSError("Cannot read the Windows audio clock")
        divisor = {1: 1000, 2: RATE, 4: RATE * BLOCK}.get(playback.kind)
        if divisor is None:
            raise OSError("Unexpected Windows audio clock")
        return playback.value[0] / divisor

    def close(self):
        self.api.waveOutReset(self.handle)
        self.collect()
        self.api.waveOutClose(self.handle)


def preview_size(video, layout, width, height, resolution="Авто", picture=Picture()):
    iw, ih = output_size(video, layout, resolution, picture)
    scale = min(1, max(4, min(width, 720))/iw, max(4, min(height, 560))/ih)
    return max(4, int(iw*scale)//2*2), max(4, int(ih*scale)//2*2)


def preview_command(parts, video, layout, view, banner=None, resolution="Авто", picture=Picture(), fps=FPS,
                    ad_overlay=None, lower=None):
    args = compose(parts, video, layout, preview_size(video, layout, *view, resolution, picture),
                   fps, banner, picture=picture, ad_overlay=ad_overlay, lower=lower)
    return args + ["-threads:v", "1", "-c:v", "png", "-compression_level", "1",
                   "-c:a", "pcm_s16le", "-ar", str(RATE), "-ac", "2",
                   "-t", argument_time(sum(part[2] for part in parts)), "-flush_packets", "1",
                   "-f", "avi", "pipe:1"]


def parts_from(parts, offset):
    remaining = []
    for media, start, duration, gain in parts:
        skipped = min(duration, offset)
        offset -= skipped
        if duration - skipped > 1e-6:
            remaining.append((media, start + skipped, duration - skipped, gain))
    return remaining


def banner_from(banner, offset):
    if not banner or offset >= banner.start + banner.duration:
        return None
    passed = max(0, offset - banner.start)
    return replace(banner, start=max(0, banner.start - offset), duration=banner.duration - passed,
                   phase=banner.phase + passed)


def scale_pcm(pcm, gain):
    if gain == 100:
        return pcm
    if not gain:
        return bytes(len(pcm))
    samples = array("h")
    samples.frombytes(pcm)
    ratio = gain / 100
    return array("h", (max(-32768, min(32767, round(sample * ratio))) for sample in samples)).tobytes()


def packets(stream):
    """Read video and PCM chunks from the streaming AVI produced by preview_command."""
    header = stream.read(12)
    if len(header) != 12 or not header.startswith(b"RIFF") or header[8:] != b"AVI ":
        raise ValueError("Invalid player stream header")
    media = False
    while True:
        tag = stream.read(8)
        if not tag:
            return
        if len(tag) != 8:
            raise ValueError("Truncated player stream")
        name, size = struct.unpack("<4sI", tag)
        if name in (b"RIFF", b"LIST"):
            kind = stream.read(4)
            if kind in (b"movi", b"rec ", b"AVIX"):
                media = media or kind == b"movi"
                continue
            size -= 4
        if not 0 <= size <= 2**23:
            raise ValueError("Unexpected player chunk size")
        data = stream.read(size + (size & 1))
        if len(data) < size:
            raise ValueError("Truncated player chunk")
        if media and name in (b"00dc", b"00db", b"01wb"):
            yield name, data[:size]


class Playback:
    def __init__(self, parts, video, layout, view, audio_factory=WaveOutput, banner=None,
                 resolution="Авто", picture=Picture(), fps=FPS, offset=0, live_gains=None, ad_overlay=None, lower=None):
        parts = parts_from(parts, offset)
        if not parts:
            raise ValueError("Воспроизведение дошло до конца ролика.")
        if isinstance(ad_overlay, RunningAd):
            ad_overlay = ad_overlay.from_time(offset)
            live_gains = None
        if lower:
            lower = lower.at(offset)
            live_gains = None
        self.live_gains = live_gains
        self.sound_sections = []
        if live_gains is not None:
            elapsed = 0
            for media, _, duration, _ in parts:
                elapsed += duration
                self.sound_sections.append((round(elapsed * RATE) * BLOCK, int(media is not video)))
            parts = [(media, start, duration, 100) for media, start, duration, _ in parts]
        self.banner = banner_from(banner, offset)
        self.args = preview_command(parts, video, layout, view, self.banner, resolution, picture, fps, ad_overlay, lower)
        self.fps = float(fps)
        self.duration = sum(part[2] for part in parts)
        self.audio_factory = audio_factory
        self.frames = queue.Queue(maxsize=max(4, round(self.fps * .6)))
        self.cancelled = threading.Event()
        self.done = threading.Event()
        self.process = None
        self.error = ""
        self.warning = ""
        self.clock = 0.0
        self.held_frame = None
        self.frame_index = None
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def latest_frame(self):
        latest = None
        while True:
            if self.held_frame is None:
                try:
                    self.held_frame = self.frames.get_nowait()
                except queue.Empty:
                    return latest
            index, data = self.held_frame
            if index / self.fps > self.clock + .012 and not self.done.is_set():
                return latest
            self.frame_index = index
            latest, self.held_frame = data, None

    def stop(self):
        self.cancelled.set()
        process = self.process
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass

    def audio_packet(self, data, position):
        gains = self.live_gains
        if gains is None:
            return data
        result = []
        cursor = 0
        for boundary, channel in self.sound_sections:
            end = min(boundary - position, len(data))
            if end <= cursor:
                continue
            result.append(scale_pcm(data[cursor:end], gains[channel]))
            cursor = end
            if cursor == len(data):
                break
        return b"".join(result) + scale_pcm(data[cursor:], gains[self.sound_sections[-1][1]])

    def run(self):
        audio = None
        started = None
        written = 0

        def update_clock():
            if audio is None:
                if started is not None:
                    self.clock = min(self.duration, time.monotonic() - started)
            else:
                self.clock = min(self.duration, audio.seconds())
                audio.collect()

        try:
            with subprocess.Popen(self.args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  creationflags=NO_WINDOW) as process:
                self.process = process
                if self.cancelled.is_set():
                    self.stop()
                    return
                index = 0
                try:
                    try:
                        audio = self.audio_factory()
                    except OSError:
                        self.warning = "Звуковое устройство недоступно. Воспроизведение без звука."
                    for name, data in packets(process.stdout):
                        if self.cancelled.is_set():
                            return
                        if started is None:
                            started = time.monotonic()
                        update_clock()
                        if name == b"01wb":
                            if audio is not None:
                                audio.submit(self.audio_packet(data, written))
                                written += len(data)
                                while written / (RATE * BLOCK) - self.clock > .20 and not self.cancelled.wait(.012):
                                    update_clock()
                        else:
                            item = (index, data)
                            index += 1
                            while not self.cancelled.is_set():
                                try:
                                    self.frames.put(item, timeout=.018)
                                    break
                                except queue.Full:
                                    update_clock()
                    if not self.cancelled.is_set() and (process.wait() or not index):
                        raise ValueError("FFmpeg did not render any video")
                finally:
                    if process.poll() is None:
                        process.kill()
            # Drain the remaining video and audio before notifying Tk of the end.
            while not self.cancelled.is_set():
                update_clock()
                if audio is not None:
                    if not audio.buffers:
                        break
                elif self.clock >= self.duration:
                    break
                self.cancelled.wait(.015)
            if not self.cancelled.is_set():
                self.clock = self.duration
        except Exception:
            if not self.cancelled.is_set():
                self.error = "Не удалось воспроизвести фрагмент."
                logging.exception("Inline playback failed")
        finally:
            self.process = None
            if audio is not None:
                audio.close()
            self.done.set()
