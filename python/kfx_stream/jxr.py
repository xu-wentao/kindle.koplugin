"""Decode Kindle JPEG XR resources with jxrlib instead of kfxlib.

The native decoder returns the same 8-bit pixels kfxlib would hand to Pillow.
JPEG and PNG encoding stays in Pillow with kfxlib's parameters, so a supported
image produces the same EPUB bytes. An unsupported image, or a missing
module, uses kfxlib's decoder unchanged.
"""

from contextlib import contextmanager
from importlib.machinery import EXTENSION_SUFFIXES
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import io

from PIL import Image


_DECODER = False


def native_decoder():
    """Return the compiled decoder, or None when this runtime has not built it."""
    global _DECODER
    if _DECODER is False:
        _DECODER = _load()
    return _DECODER


def _load():
    here = Path(__file__).resolve()
    for directory in (here.parent, Path("/opt/kindle-native"), here.parents[2] / "native" / "jxrlib" / "build"):
        for suffix in EXTENSION_SUFFIXES:
            path = directory / f"_jxr{suffix}"
            if path.is_file():
                return _open(path)
    return None


def _open(path):
    spec = spec_from_file_location("_jxr", path)
    if spec is None or spec.loader is None:
        return None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def convert_jxr(data, resource_name, return_mime, fallback):
    decoder = native_decoder()
    if decoder is None:
        return fallback(data, resource_name, return_mime)
    try:
        width, height, mode, _channels, pixels = decoder.decode(data)
    except MemoryError:
        raise
    except (ValueError, OverflowError):
        return fallback(data, resource_name, return_mime)

    from kfxlib.resources import CONVERT_JXR_LOSSLESS, MIMETYPE_OF_EXT, SYMBOL_FORMATS

    image = Image.frombytes(mode, (width, height), pixels)
    image_type, output_format, optimize = ("$284", "PNG", False) if CONVERT_JXR_LOSSLESS or image.mode == "RGBA" else ("$285", "JPEG", True)
    output = io.BytesIO()
    image.save(output, output_format, quality=95, optimize=optimize)
    image.close()
    encoded = output.getvalue()
    return encoded, MIMETYPE_OF_EXT["." + SYMBOL_FORMATS[image_type]] if return_mime else image_type


@contextmanager
def use_native_decoder():
    """Route kfxlib's JPEG XR conversion through jxrlib for one conversion."""
    import kfxlib.resources as resources
    import kfxlib.yj_to_epub_resources as epub_resources

    original = resources.convert_jxr_to_jpeg_or_png

    def converted(data, resource_name, return_mime=False):
        return convert_jxr(data, resource_name, return_mime, original)

    resources.convert_jxr_to_jpeg_or_png = converted
    epub_resources.convert_jxr_to_jpeg_or_png = converted
    try:
        yield
    finally:
        resources.convert_jxr_to_jpeg_or_png = original
        epub_resources.convert_jxr_to_jpeg_or_png = original
