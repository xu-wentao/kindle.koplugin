"""Section-at-a-time KFX conversion.

The vendored kfxlib renderer is reused one section at a time. The whole book is
never decoded into one object graph, and kfxlib's files are not modified.
"""

from kfx_stream.convert import StreamError, convert_kfx

__all__ = ["StreamError", "convert_kfx"]
