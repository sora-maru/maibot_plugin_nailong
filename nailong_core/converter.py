import asyncio
import logging
from io import BytesIO


logger = logging.getLogger(__name__)


def detect_image_format(data: bytes) -> str | None:
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"BM"):
        return "bmp"
    return None


class InvalidMediaError(ValueError):
    pass


def verify_image_bytes(data: bytes) -> str:
    fmt = detect_image_format(data)
    if not fmt:
        raise InvalidMediaError("未识别到图片文件头")
    try:
        from PIL import Image

        with Image.open(BytesIO(data)) as image:
            if image.format.lower() != fmt:
                raise InvalidMediaError("图片格式与文件头不一致")
            image.verify()
        with Image.open(BytesIO(data)) as image:
            image.load()
    except Exception as exc:
        raise InvalidMediaError("图片损坏或无法解码") from exc
    return fmt


def is_animated_gif(data: bytes) -> bool:
    if detect_image_format(data) != "gif":
        return False
    from PIL import Image

    with Image.open(BytesIO(data)) as image:
        return image.is_animated


def convert_static_to_single_frame_gif(data: bytes, max_side: int = 1024) -> tuple[bytes, bool]:
    if detect_image_format(data) == "gif":
        return data, False
    from PIL import Image

    with Image.open(BytesIO(data)) as image:
        if getattr(image, "is_animated", False):
            return data, False
        image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        rgba = image.convert("RGBA")
    alpha = rgba.getchannel("A")
    palette = rgba.convert("RGB").quantize(colors=255)
    options = {}
    if alpha.getextrema()[0] < 128:
        mask = alpha.point(lambda opacity: 255 if opacity < 128 else 0)
        palette.paste(255, mask=mask)
        options["transparency"] = 255
    output = BytesIO()
    palette.save(output, format="GIF", optimize=False, **options)
    return output.getvalue(), True


async def maybe_convert_to_gif(data: bytes, max_side: int = 1024) -> tuple[bytes, bool]:
    if detect_image_format(data) == "gif":
        return data, False
    try:
        return await asyncio.to_thread(convert_static_to_single_frame_gif, data, max_side)
    except Exception as exc:
        logger.warning("静态图转换失败，保留原图：%s", type(exc).__name__)
        return data, False
