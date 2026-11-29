"""图片的一点点处理：压到能发出去的大小、按屏切段、合成 GIF

纯逻辑，用 Pillow 完成，不依赖浏览器。
"""

import io

from PIL import Image

from ._policy import BrowserError

MAX_IMAGE_BYTES = 1024 * 1024

# 超限后依次尝试的 JPEG 质量
_JPEG_QUALITIES = (85, 70, 55)
# 还不够小就按这个比例缩小，宽度最小缩到 480
_SHRINK_RATIO = 0.8
_MIN_WIDTH = 480
# 输出 GIF 的宽度上限：48 帧 640 宽的调色板帧只占十几 MB，沙盒只有 512 MB
GIF_MAX_WIDTH = 640
_MIN_GIF_FRAME_MS = 20


def encode_for_output(img: Image.Image) -> tuple[bytes, str]:
    """把一张图压到尽量不超过 1 MB，返回 (字节, 扩展名)

    先试 PNG；超限就转 JPEG 并依次降低质量；还超就逐步缩小，最小缩到宽 480。
    到了最小宽度仍然超限也照样返回，不抛异常——发不出去比报错更让人摸不着头脑。

    Args:
        img: 要输出的图片

    Returns:
        `(图片字节, "png" 或 "jpg")`
    """
    png_buffer = io.BytesIO()
    img.save(png_buffer, format="PNG")
    png_bytes = png_buffer.getvalue()
    if len(png_bytes) <= MAX_IMAGE_BYTES:
        return png_bytes, "png"

    work = img.convert("RGB")
    while True:
        jpeg_bytes = b""
        for quality in _JPEG_QUALITIES:
            buffer = io.BytesIO()
            work.save(buffer, format="JPEG", quality=quality)
            jpeg_bytes = buffer.getvalue()
            if len(jpeg_bytes) <= MAX_IMAGE_BYTES:
                return jpeg_bytes, "jpg"
        if work.width <= _MIN_WIDTH:
            return jpeg_bytes, "jpg"
        new_width = max(_MIN_WIDTH, round(work.width * _SHRINK_RATIO))
        new_height = max(1, round(work.height * new_width / work.width))
        work = work.resize((new_width, new_height), Image.LANCZOS)


def split_segments(img: Image.Image, segment_height: int, max_segments: int) -> tuple[list[Image.Image], bool]:
    """从上往下按固定高度切段，最多切 max_segments 段

    Args:
        img: 要切的整页截图
        segment_height: 每段的高度（像素）
        max_segments: 段数上限

    Returns:
        `(段列表, 是否截断)`；最后一段可以矮一些；段数不够时截断标志为 True
    """
    if segment_height <= 0 or max_segments <= 0:
        return [], img.height > 0
    needed = (img.height + segment_height - 1) // segment_height
    count = min(needed, max_segments)
    segments = []
    for index in range(count):
        top = index * segment_height
        bottom = min(top + segment_height, img.height)
        segments.append(img.crop((0, top, img.width, bottom)))
    return segments, needed > max_segments


def prepare_gif_frame(frame: Image.Image, max_width: int) -> Image.Image:
    """把一帧截图变成 GIF 用的调色板帧：超宽就等比缩小

    返回的是新图，不引用原图的像素；调用方用完原图就可以丢掉。
    """
    work = frame.convert("RGB") if frame.mode != "RGB" else frame
    if work.width > max_width > 0:
        new_height = max(1, round(work.height * max_width / work.width))
        work = work.resize((max_width, new_height), Image.LANCZOS)
    return work.convert("P", palette=Image.ADAPTIVE)


def _gif_durations(durations_ms: list[int]) -> list[int]:
    """GIF 的帧时长以 10 毫秒为单位：按累计时刻取整，误差不随帧数累积；每帧至少 20 毫秒

    不少浏览器把短于 20 毫秒的帧时长当成 100 毫秒播放，反而更慢。
    """
    result: list[int] = []
    elapsed = 0.0
    shown = 0
    for duration in durations_ms:
        elapsed += max(0.0, float(duration))
        end = max(shown + _MIN_GIF_FRAME_MS, round(elapsed / 10) * 10)
        result.append(end - shown)
        shown = end
    return result


def build_gif(
    frames: list[Image.Image],
    fps: int,
    max_width: int,
    durations_ms: list[int] | None = None,
) -> bytes:
    """把若干帧合成一张 GIF

    Args:
        frames: 按顺序排好的帧（原图，或 `prepare_gif_frame` 处理过的调色板帧）
        fps: 每秒帧数；没给 `durations_ms` 时用它算每帧显示时长
        max_width: 宽度上限，超过就等比缩小
        durations_ms: 每帧真实的显示时长（毫秒），与 `frames` 一一对应

    Returns:
        GIF 的字节内容

    Raises:
        BrowserError: 一帧都没有
    """
    if not frames:
        raise BrowserError("一帧都没截到，无法生成动图")

    prepared: list[Image.Image] = []
    for frame in frames:
        if frame.mode == "P" and frame.width <= max_width:
            prepared.append(frame)
        else:
            prepared.append(prepare_gif_frame(frame, max_width))

    if durations_ms is not None and len(durations_ms) == len(prepared):
        duration: int | list[int] = _gif_durations(durations_ms)
    else:
        duration = max(1, round(1000 / max(float(fps), 1.0)))
    buffer = io.BytesIO()
    prepared[0].save(
        buffer,
        format="GIF",
        save_all=True,
        append_images=prepared[1:],
        duration=duration,
        loop=0,
        optimize=True,
    )
    return buffer.getvalue()
