"""Turn image files and pasted pictures into what Claude receives, off the UI thread.

A phone photo is 12+ megapixels; encoding it to PNG on the main loop froze the
window for seconds per image (long enough for the compositor to offer to kill
it). Here decoding, rotation, scaling and encoding run in a worker thread with
GdkPixbuf only, and the UI gets a small preview texture back.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from gi.repository import Gdk, GdkPixbuf, GLib

MAX_SIDE = 1568  # Claude downsamples anything larger, so sending more only costs upload and tokens
PREVIEW_SIDE = 192
JPEG_QUALITY = "88"
MAX_PNG_BYTES = 3_500_000


@dataclass
class PreparedImage:
    data: bytes
    media_type: str
    preview: GdkPixbuf.Pixbuf
    width: int
    height: int


def _fit(pixbuf: GdkPixbuf.Pixbuf, side: int) -> GdkPixbuf.Pixbuf:
    width, height = pixbuf.get_width(), pixbuf.get_height()
    if max(width, height) <= side:
        return pixbuf
    scale = side / max(width, height)
    return pixbuf.scale_simple(max(1, round(width * scale)), max(1, round(height * scale)), GdkPixbuf.InterpType.BILINEAR)


def prepare_pixbuf(pixbuf: GdkPixbuf.Pixbuf, keep_png: bool = False) -> PreparedImage:
    """Scale to MAX_SIDE and encode: JPEG for opaque photos, PNG when there is
    transparency or the source was a PNG (screenshots, where JPEG blurs text)."""
    image = _fit(pixbuf, MAX_SIDE)
    if image.get_has_alpha() or keep_png:
        ok, data = image.save_to_bufferv("png", [], [])
        media_type = "image/png"
    else:
        ok, data = image.save_to_bufferv("jpeg", ["quality"], [JPEG_QUALITY])
        media_type = "image/jpeg"
    if ok and media_type == "image/png" and len(data) > MAX_PNG_BYTES:  # would break the API's 5 MB limit once base64-encoded
        ok, data = image.save_to_bufferv("jpeg", ["quality"], [JPEG_QUALITY])
        media_type = "image/jpeg"
    if not ok:
        raise GLib.Error("Could not encode the image.")
    return PreparedImage(bytes(data), media_type, _fit(image, PREVIEW_SIDE), image.get_width(), image.get_height())


def prepare_file(path: str) -> PreparedImage:
    pixbuf = GdkPixbuf.Pixbuf.new_from_file(path)
    pixbuf = pixbuf.apply_embedded_orientation() or pixbuf  # phone photos are stored sideways plus an EXIF tag
    fmt, _w, _h = GdkPixbuf.Pixbuf.get_file_info(path)
    keep_png = bool(fmt) and fmt.get_name() == "png"
    return prepare_pixbuf(pixbuf, keep_png)


def pixbuf_from_texture(texture: Gdk.Texture) -> GdkPixbuf.Pixbuf:
    """A plain memory copy (fast); the slow scaling and encoding happen in prepare_pixbuf."""
    downloader = Gdk.TextureDownloader.new(texture)
    downloader.set_format(Gdk.MemoryFormat.R8G8B8A8)
    data, stride = downloader.download_bytes()
    return GdkPixbuf.Pixbuf.new_from_bytes(data, GdkPixbuf.Colorspace.RGB, True, 8,
                                           texture.get_width(), texture.get_height(), stride)


def run_async(work, done) -> None:
    """work() in a thread, then done(result, error_message) on the main loop."""
    def thread():
        try:
            result, error = work(), None
        except (GLib.Error, OSError, ValueError) as exc:
            result, error = None, getattr(exc, "message", None) or str(exc)
        GLib.idle_add(lambda: done(result, error) and False)

    threading.Thread(target=thread, daemon=True).start()


def texture(pixbuf: GdkPixbuf.Pixbuf) -> Gdk.Texture:
    ok, data = pixbuf.save_to_bufferv("png", [], [])
    return Gdk.Texture.new_from_bytes(GLib.Bytes.new(bytes(data)))
