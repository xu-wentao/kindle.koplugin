#!/usr/bin/env python3
"""Self-contained Kindle helper for KFX conversion and per-book DRM access.

The converter uses chapter-scoped decoding with John Howell's kfxlib EPUB
renderer. DRMION books use cached page keys, with device-specific extraction
exposed through ``extract-key``.
"""

import argparse
import base64
import json
import os
import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import zipfile

# ---------------------------------------------------------------------------
# kfxlib setup — ensure bundled plugin modules (pypdf, typing_extensions) are
# importable even when calibre is not installed. The release package ships the
# source tree next to this entry point inside its self-contained CPython runtime.
# ---------------------------------------------------------------------------
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_PLUGIN_MODULES = os.path.join(_THIS_DIR, "kfxlib", "calibre-plugin-modules")
if not os.path.isdir(_PLUGIN_MODULES):
    # Compatibility with older package layouts.
    _PLUGIN_MODULES = os.path.join(_THIS_DIR, "calibre-plugin-modules")
if os.path.isdir(_PLUGIN_MODULES) and _PLUGIN_MODULES not in sys.path:
    sys.path.insert(0, _PLUGIN_MODULES)

from epub_position import PositionTranslationError, translate_native_position, translate_pair
from annotation_position import normalize_annotation_ends
from position_map import write_position_db

from dedrm.drmion import (
    CONT_SIGNATURE,
    DRMION_SIGNATURE,
    decrypt as decrypt_drmion,
    encryption_key_ids,
)

VERSION = 1

# ---------------------------------------------------------------------------
# JSON output helpers (same protocol as the Go binary)
# ---------------------------------------------------------------------------

def write_json(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def exit_json(obj, code=0):
    write_json(obj)
    sys.exit(code)


# ---------------------------------------------------------------------------
# DRMION decryption
# ---------------------------------------------------------------------------


def _decode_page_key(entry):
    key_value = entry.get("page_key_128", "") if isinstance(entry, dict) else entry
    if not isinstance(key_value, str) or not key_value:
        return None
    try:
        return bytes.fromhex(key_value)
    except ValueError:
        try:
            return base64.b64decode(key_value)
        except Exception:
            return None


def _find_page_key(kfx_path, cache_dir):
    """Load the cached page key for *kfx_path* from drm_keys.json."""
    if not cache_dir:
        return None
    keys_file = os.path.join(cache_dir, "drm_keys.json")
    if not os.path.isfile(keys_file):
        return None

    with open(keys_file, "r") as f:
        keys_data = json.load(f)

    books = keys_data.get("books", {})

    # Prefer the stable identifier embedded in DRMION EnvelopeMetadata. This
    # remains valid when Amazon changes or relocates the on-disk filename.
    try:
        with open(kfx_path, "rb") as source_file:
            source_data = source_file.read()
        for key_id in encryption_key_ids(source_data):
            page_key = _decode_page_key(keys_data.get("keys", {}).get(key_id))
            if page_key is not None:
                return page_key
    except MemoryError:
        raise
    except Exception:
        pass

    abs_path = os.path.abspath(kfx_path)

    # Next prefer an exact source path recorded by cache version 2.
    for entry in books.values():
        if isinstance(entry, dict) and entry.get("source_path") == abs_path:
            page_key = _decode_page_key(entry)
            if page_key is not None:
                return page_key

    # Legacy cache fallback: match ASIN/book ID embedded in the filename.
    basename = os.path.basename(kfx_path)
    for book_id, entry in books.items():
        if book_id in basename:
            page_key = _decode_page_key(entry)
            if page_key is not None:
                return page_key

    # Legacy caches may use a source path as the books-table key.
    return _decode_page_key(books.get(abs_path) or books.get(kfx_path))


def _decrypt_drmion(data, page_key):
    """Decrypt a DRMION blob using the shared DeDRM parser."""
    return decrypt_drmion(data, page_key)


# ---------------------------------------------------------------------------
# convert — KFX → EPUB using kfxlib
# ---------------------------------------------------------------------------

def _conversion_input(input_path, cache_dir, workdir):
    with open(input_path, "rb") as source:
        if source.read(8) != DRMION_SIGNATURE:
            return input_path

    page_key = _find_page_key(input_path, cache_dir)
    try:
        # PlainText-only envelopes don't need a voucher or a cached key.
        cont_data = _decrypt_drmion(Path(input_path).read_bytes(), page_key)
    except MemoryError:
        raise
    except Exception as error:
        message = ("DRM-protected book: no cached page key found" if page_key is None
                   else f"DRM decryption failed: {error}")
        exit_json({"version": VERSION, "ok": False, "code": "drm", "message": message})

    convert_path = workdir / "source.kfx-zip"
    with zipfile.ZipFile(convert_path, "w") as archive:
        archive.writestr("main.kfx", cont_data)
        del cont_data
        sidecar_root = os.path.splitext(input_path)[0] + ".sdr"
        for dirpath, _, filenames in os.walk(sidecar_root):
            for name in filenames:
                path = os.path.join(dirpath, name)
                relative = os.path.relpath(path, sidecar_root)
                try:
                    with open(path, "rb") as source:
                        header = source.read(8)
                        if header == DRMION_SIGNATURE:
                            source.seek(0)
                            decrypted = _decrypt_drmion(source.read(), page_key)
                except MemoryError:
                    raise
                except Exception:
                    # Non-book sidecars and unreadable containers aren't inputs.
                    continue
                if header == DRMION_SIGNATURE:
                    if decrypted.startswith(CONT_SIGNATURE):
                        archive.writestr(relative, decrypted)
                    del decrypted
                elif header.startswith(CONT_SIGNATURE):
                    archive.write(path, relative)
    return convert_path


def cmd_convert(args):
    if not args.input:
        print("convert: --input is required", file=sys.stderr)
        sys.exit(2)
    if not args.output:
        print("convert: --output is required", file=sys.stderr)
        sys.exit(2)

    output = Path(args.output)
    cache_dir = getattr(args, "cache_dir", "") or ""
    try:
        from kfx_stream import convert_kfx

        output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="kindle-convert-", dir=output.parent) as directory:
            workdir = Path(directory)
            source = _conversion_input(args.input, cache_dir, workdir)
            staged_epub = workdir / "book.epub"
            staged_db = workdir / "book.positions.sqlite"

            def report_progress(done, total):
                # stderr is the progress channel. stdout stays one JSON result.
                sys.stderr.write(f"PROGRESS {done} {total}\n")
                sys.stderr.flush()

            convert_kfx(source, staged_epub, report_progress)
            write_position_db(staged_epub, staged_db)
            # Only publish after both outputs are valid. Lua writes the cache
            # metadata last, after this command reports success.
            os.replace(staged_epub, output)
            os.replace(staged_db, output.with_suffix(".positions.sqlite"))
        exit_json({"version": VERSION, "ok": True, "output_path": args.output})
    except Exception as error:
        exit_json({
            "version": VERSION,
            "ok": False,
            "code": "error",
            "message": str(error) or repr(error),
        })


# ---------------------------------------------------------------------------
# CLI argument parsing
# ---------------------------------------------------------------------------

def cmd_extract_key(args):
    """Extract the decryption key for a single book."""
    if not args.input:
        print("extract-key: --input is required", file=sys.stderr)
        sys.exit(2)

    input_path = args.input
    cache_dir = getattr(args, "cache_dir", "") or ""
    plugin_dir = getattr(args, "plugin_dir", "") or ""

    if not plugin_dir:
        plugin_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
        if not os.path.isdir(os.path.join(plugin_dir, "lib")):
            parent = os.path.dirname(plugin_dir)
            if os.path.isdir(os.path.join(parent, "lib")):
                plugin_dir = parent

    try:
        from dedrm.drm_init import extract_book_key
        result = extract_book_key(input_path, plugin_dir, cache_dir)
        exit_json({
            "version": VERSION,
            **result,
        })
    except Exception as e:
        exit_json({
            "version": VERSION,
            "ok": False,
            "message": str(e),
        })


def cmd_translate_positions(args):
    try:
        with open(args.request, "r", encoding="utf-8") as request_file:
            requests = json.load(request_file)
        if not isinstance(requests, list) or len(requests) > 1000:
            raise ValueError("invalid position request list")
        translated = []
        for request in requests:
            if not isinstance(request, dict):
                raise ValueError("invalid position request")
            translated.append(translate_pair(
                args.epub,
                request.get("start"),
                request.get("end"),
            ))
        translated = normalize_annotation_ends(args.epub, translated)
        exit_json({
            "version": VERSION,
            "ok": True,
            "positions": translated,
        })
    except (OSError, zipfile.BadZipFile, PositionTranslationError, ValueError, json.JSONDecodeError) as error:
        exit_json({
            "version": VERSION,
            "ok": False,
            "message": str(error),
        }, code=1)


def cmd_translate_native_positions(args):
    """Reverse-translate a bounded annotation range batch into XPointers."""
    try:
        with open(args.request, "r", encoding="utf-8") as request_file:
            requests = json.load(request_file)
        if not isinstance(requests, list) or len(requests) > 1000:
            raise ValueError("invalid native position request list")
        translated = []
        for request in requests:
            if not isinstance(request, dict):
                raise ValueError("invalid native position request")
            start = request.get("start")
            end = request.get("end")
            if not isinstance(start, str) or not isinstance(end, str):
                raise ValueError("native annotation range is incomplete")
            translated.append({
                "start": translate_native_position(args.epub, start),
                "end": translate_native_position(args.epub, end),
            })
        exit_json({
            "version": VERSION,
            "ok": True,
            "positions": translated,
        })
    except (OSError, zipfile.BadZipFile, PositionTranslationError, ValueError,
            json.JSONDecodeError) as error:
        exit_json({
            "version": VERSION,
            "ok": False,
            "message": str(error),
        }, code=1)


def send_epub_to_kindle(epub_path, sender, password, kindle_email,
                         smtp_host, smtp_port):
    """Mail one EPUB to a Send to Kindle address.

    Amazon only accepts mail from an address on the account's approved
    personal-document list, and the subject asks it to convert the book.
    """
    path = Path(epub_path)
    if path.suffix.lower() != ".epub" or not path.is_file():
        raise ValueError("only an existing EPUB file can be sent")
    size = path.stat().st_size
    if size <= 0 or size > 50 * 1024 * 1024:
        raise ValueError("EPUB must be between 1 byte and 50 MB")
    for value, label in ((sender, "sender"), (kindle_email, "Kindle email"),
                         (smtp_host, "SMTP host")):
        if not value or any(char in value for char in "\r\n"):
            raise ValueError(label + " is missing or invalid")
    if not password:
        raise ValueError("SMTP password is missing")
    port = int(smtp_port)
    if port <= 0 or port > 65535:
        raise ValueError("SMTP port is invalid")

    message = EmailMessage()
    message["From"] = sender
    message["To"] = kindle_email
    message["Subject"] = "Convert"
    message.set_content("Sent from KOReader.")
    message.add_attachment(
        path.read_bytes(),
        maintype="application",
        subtype="epub+zip",
        filename=path.name,
    )
    context = ssl.create_default_context()
    with smtplib.SMTP(smtp_host, port, timeout=60) as server:
        server.starttls(context=context)
        server.login(sender, password)
        server.send_message(message)
    return path.name, size


def cmd_send_to_kindle(args):
    try:
        filename, size = send_epub_to_kindle(
            args.input, args.sender, args.password, args.kindle_email,
            args.smtp_host, args.smtp_port)
        exit_json({
            "version": VERSION,
            "ok": True,
            "filename": filename,
            "bytes": size,
        })
    except (OSError, smtplib.SMTPException, ssl.SSLError, ValueError) as error:
        exit_json({
            "version": VERSION,
            "ok": False,
            "code": "send_to_kindle",
            "message": str(error),
        }, code=1)


def main():
    parser = argparse.ArgumentParser(prog="kindle-helper")
    sub = parser.add_subparsers(dest="command")

    # convert
    p_convert = sub.add_parser("convert")
    p_convert.add_argument("--input", required=True)
    p_convert.add_argument("--output", required=True)
    p_convert.add_argument("--cache-dir", default="")

    p_translates = sub.add_parser("translate-positions")
    p_translates.add_argument("--epub", required=True)
    p_translates.add_argument("--request", required=True)

    p_translate_natives = sub.add_parser("translate-native-positions")
    p_translate_natives.add_argument("--epub", required=True)
    p_translate_natives.add_argument("--request", required=True)

    # extract-key
    p_extract = sub.add_parser("extract-key")
    p_extract.add_argument("--input", required=True,
                           help="path to the KFX file")
    p_extract.add_argument("--cache-dir", default="",
                           help="cache directory for drm_keys.json")
    p_extract.add_argument("--plugin-dir", default="",
                           help="plugin directory containing lib/ helpers")

    p_send = sub.add_parser("send-to-kindle")
    p_send.add_argument("--input", required=True)
    p_send.add_argument("--sender", required=True)
    p_send.add_argument("--password", required=True)
    p_send.add_argument("--kindle-email", required=True)
    p_send.add_argument("--smtp-host", required=True)
    p_send.add_argument("--smtp-port", required=True, type=int)

    args = parser.parse_args()

    if args.command is None:
        parser.print_help(sys.stderr)
        sys.exit(2)

    dispatch = {
        "convert": cmd_convert,
        "translate-positions": cmd_translate_positions,
        "translate-native-positions": cmd_translate_native_positions,
        "extract-key": cmd_extract_key,
        "send-to-kindle": cmd_send_to_kindle,
    }

    dispatch[args.command](args)


if __name__ == "__main__":
    main()
