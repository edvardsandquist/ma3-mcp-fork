"""
Turns the pictures that the console writes into PNG and MP4.

MA3 cannot save a picture on its own. It exports the pool object as XML, with the PNG inside in
blocks of base64. A film is many of those, each with the time when it was taken.
"""

import base64
import binascii
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from ma3_mcp.config import get_command_file, get_video_dir
from ma3_mcp.errors import MA3Error

FPS = 30  # of the video. The console delivers fewer pictures, so some are shown for longer
SHEET = 9  # pictures in the overview of a film
OLD_SECONDS = 3600  # pictures that a crashed server left behind

_BLOCK = re.compile(rb'<Block Base64="([^"]*)"')
_PNG = b"\x89PNG\r\n\x1a\n"


def _frames(request_id: str) -> list[Path]:
    return sorted(get_command_file().parent.glob(f"mcp_frame_{request_id}_*.xml"))


def remove(request_id: Optional[str]) -> None:
    """Delete the pictures of a request, and what is left of much older ones."""
    now = time.time()
    for path in get_command_file().parent.glob("mcp_frame_*.xml"):
        try:
            if (request_id and path.name.startswith(f"mcp_frame_{request_id}_")) or now - path.stat().st_mtime > OLD_SECONDS:
                path.unlink()
        except OSError:
            pass  # Somebody has it open. The next call tries again.


def _png(path: Path) -> bytes:
    try:
        data = b"".join(base64.b64decode(block) for block in _BLOCK.findall(path.read_bytes()))
    except (OSError, binascii.Error) as error:
        raise MA3Error(f"The picture from the console cannot be read ({error}).", code="no_picture", ran="yes") from error
    if not data.startswith(_PNG):
        raise MA3Error("The console wrote something that is not a picture.", code="no_picture", ran="yes")
    return data


def _expect(request_id: str, count: int) -> list[Path]:
    """The pictures of a request. On a network drive the last ones can show up a little later."""
    deadline = time.monotonic() + 5
    while len(paths := _frames(request_id)) < count and time.monotonic() < deadline:
        time.sleep(0.05)
    if len(paths) < count or not paths:
        raise MA3Error(f"Only {len(paths)} of {count} pictures arrived in {get_command_file().parent}.", code="no_picture", ran="yes")
    return paths


def still(request_id: str) -> bytes:
    """The only picture of a request, as PNG."""
    return _png(_expect(request_id, 1)[0])


def _ffmpeg(*args: str, folder: str) -> None:
    from imageio_ffmpeg import get_ffmpeg_exe  # brings its own ffmpeg, so nothing has to be installed

    done = subprocess.run([get_ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error", *args], cwd=folder, capture_output=True,
                          stdin=subprocess.DEVNULL)
    if done.returncode:
        raise MA3Error(f"The video could not be made: {done.stderr.decode(errors='replace').strip()[-400:]}", code="no_video", ran="yes")


def film(request_id: str, times: list[float], seconds: float, name: str) -> tuple[Path, bytes, list[float]]:
    """
    Make a video of the pictures of a request.

    times: when each of them was taken, in seconds
    Returns the MP4 file, an overview picture (PNG), and the times of the pictures in it.
    """
    paths = _expect(request_id, len(times))
    target = get_video_dir()
    target.mkdir(parents=True, exist_ok=True)
    video = target / f"{datetime.now():%Y-%m-%d %H.%M.%S} {re.sub(r'[^A-Za-z0-9 .-]+', '_', name)}.mp4"
    with tempfile.TemporaryDirectory(prefix="ma3-mcp-") as folder:
        lines = []
        for i, (path, at) in enumerate(zip(paths, times)):
            Path(folder, f"{i:05d}.png").write_bytes(_png(path))
            until = times[i + 1] if i + 1 < len(times) else seconds
            lines.append(f"file '{i:05d}.png'\nduration {max(until - at, 0.01):.3f}\n")
        # The last picture has to be there twice, otherwise its duration does not count.
        Path(folder, "list.txt").write_text("".join(lines) + f"file '{len(times) - 1:05d}.png'\n")
        _ffmpeg("-f", "concat", "-safe", "0", "-i", "list.txt", "-t", f"{seconds:.3f}",
                "-vf", f"fps={FPS},scale=trunc(iw/2)*2:trunc(ih/2)*2:out_color_matrix=bt709:out_range=tv,format=yuv420p",
                "-c:v", "libx264", "-crf", "18", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
                "-movflags", "+faststart", str(video.resolve()), folder=folder)

        # The overview: from left to right, line by line.
        wanted = min(SHEET, len(times))
        chosen = [round(i * (len(times) - 1) / max(wanted - 1, 1)) for i in range(wanted)]
        for i, n in enumerate(chosen):
            shutil.copy(Path(folder, f"{n:05d}.png"), Path(folder, f"sheet{i}.png"))
        _ffmpeg("-i", "sheet%d.png", "-vf", "scale=640:-2,tile=3x3:padding=4", "-frames:v", "1", "sheet.png", folder=folder)
        sheet = Path(folder, "sheet.png").read_bytes()
    return video, sheet, [round(times[n], 1) for n in chosen]
