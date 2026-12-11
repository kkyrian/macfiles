from __future__ import annotations

import base64
import binascii
import html
import io
import re
import warnings
from html.parser import HTMLParser
from urllib.parse import unquote_to_bytes

from PIL import Image

from .common import ToolError


def image_kind(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return ".tiff"
    if len(data) > 12 and data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1", b"heif"):
        return ".heic"
    return None


def extract_inline_images(markup, publish):
    """Replace raster img data URIs only. Other attributes and non-image data stay scannable."""
    class Extractor(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.edits = []
            self.line_offsets = [0] + [m.end() for m in re.finditer("\n", markup)]

        def start(self, tag, attrs, closed=False):
            rewritten, changed = [], False
            for name, value in attrs:
                if tag == "img" and name == "src" and value and value.startswith("data:image/"):
                    header, comma, payload = value.partition(",")
                    if comma and header.lower().endswith(";base64"):
                        try:
                            raw = base64.b64decode(b"".join(unquote_to_bytes(payload).split()), validate=True)
                        except (ValueError, binascii.Error):
                            raw = b""
                        extension = validated_raster_kind(raw)
                        if extension:
                            value = publish(raw, extension)
                            changed = True
                rewritten.append((name, value))
            if changed:
                attributes = "".join(" " + key + ("" if value is None else '="' + html.escape(value, quote=True) + '"')
                                     for key, value in rewritten)
                line, column = self.getpos()
                start = self.line_offsets[line - 1] + column
                self.edits.append((start, start + len(self.get_starttag_text()),
                                   "<" + tag + attributes + (" />" if closed else ">")))

        def handle_starttag(self, tag, attrs):
            self.start(tag, attrs)

        def handle_startendtag(self, tag, attrs):
            self.start(tag, attrs, True)

    parser = Extractor()
    try:
        parser.feed(markup)
        parser.close()
    except (AssertionError, ValueError):
        raise ToolError("Unsupported Notes HTML; nothing published") from None
    parts, cursor = [], 0
    for start, end, replacement in parser.edits:
        parts.extend([markup[cursor:start], replacement])
        cursor = end
    parts.append(markup[cursor:])
    return "".join(parts)


def validated_raster_kind(raw):
    formats = {"PNG": ".png", "JPEG": ".jpg", "GIF": ".gif", "TIFF": ".tiff", "WEBP": ".webp", "BMP": ".bmp"}
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with Image.open(io.BytesIO(raw)) as image:
                extension = formats.get(image.format)
                if not extension:
                    return None
                image.verify()
            with Image.open(io.BytesIO(raw)) as image:
                image.load()
            return extension
    except Exception:
        return None
