"""Serialize the converted EPUB's exact-position layout at conversion time.

The runtime translators used to re-parse the generated EPUB on every sync to
recover the data-kfx anchors that conversion itself injected. This module
indexes that layout in a SQLite sidecar so Lua can translate a single position
without loading the rest of the book or spawning the helper. The JSON builder
is retained for offline comparisons.

Layout produced per spine document (fragment), in spine order so fragment
indexes match KOReader's DocFragment[i] steps:

  elements: canonical CRE-style path -> { a: anchor index (0 = none),
             s: text chars inside the anchor before this element's text,
             l: [len(element.text), len(child.tail), ...] }
  anchors:  [{ p: path, eid, pid, t: subtree text total,
              nodes: [{ p: owning element path, n: text() index within it,
                        c: offset inside the anchor, v: node length }] }]

Forward translation resolves an XPointer's element steps against ``elements``
and adds the character offset inside the anchor; reverse translation searches
the anchor's ``nodes`` for the covering text node and rebuilds the XPointer.
"""

from contextlib import closing
import json
import posixpath
import sqlite3
import zipfile
from xml.etree import ElementTree


class PositionMapError(ValueError):
    pass


def _local_name(tag):
    return tag.rpartition("}")[2]


def _read_spine(epub):
    container = ElementTree.fromstring(epub.read("META-INF/container.xml"))
    rootfiles = [node for node in container.iter() if _local_name(node.tag) == "rootfile"]
    if not rootfiles:
        raise PositionMapError("EPUB rootfile is missing")
    opf_path = rootfiles[0].get("full-path")
    opf = ElementTree.fromstring(epub.read(opf_path))
    manifest = {
        node.get("id"): node.get("href")
        for node in opf.iter()
        if _local_name(node.tag) == "item" and node.get("id") and node.get("href")
    }
    spine = []
    opf_dir = posixpath.dirname(opf_path)
    for node in opf.iter():
        if _local_name(node.tag) != "itemref":
            continue
        href = manifest.get(node.get("idref"))
        if href:
            spine.append(posixpath.normpath(posixpath.join(opf_dir, href)))
    if not spine:
        raise PositionMapError("EPUB spine is empty")
    return spine


def _children_with_steps(parent):
    counts = {}
    for child in parent:
        name = _local_name(child.tag)
        index = counts.get(name, 0) + 1
        counts[name] = index
        yield child, name if index == 1 else "%s[%d]" % (name, index)


def _walk(element, path, anchor_idx, base, elements, anchors):
    """Walk one subtree; returns its total text length.

    ``base`` is the offset of this element's own text within its anchor
    (0 for the anchor element itself, ignored when ``anchor_idx`` is 0).
    """
    eid_attr = element.get("data-kfx-eid")
    pid_attr = element.get("data-kfx-pid")
    is_anchor = eid_attr is not None and pid_attr is not None
    if is_anchor:
        anchor_idx = len(anchors) + 1
        anchors.append({
            "p": path,
            "eid": int(eid_attr),
            "pid": int(pid_attr),
            "nodes": [],
        })
        base = 0

    anchor = anchors[anchor_idx - 1] if anchor_idx else None

    # XPointer text() indexes count only the text and tails that actually exist.
    node_index = int(element.text is not None)
    total = len(element.text or "")
    node_lengths = [total] if node_index else []
    if elements is not None:
        elements[path] = {"a": anchor_idx, "s": base, "l": node_lengths}
    if anchor is not None and node_index:
        anchor["nodes"].append({"p": path, "n": node_index, "c": base, "v": total})

    for child, step in _children_with_steps(element):
        total += _walk(child, path + "/" + step, anchor_idx, base + total, elements, anchors)
        if child.tail is not None:
            node_index += 1
            length = len(child.tail)
            if elements is not None:
                node_lengths.append(length)
            if anchor is not None:
                anchor["nodes"].append({"p": path, "n": node_index, "c": base + total, "v": length})
            total += length

    if is_anchor:
        anchor["t"] = total
    return total


def iter_position_fragments(epub_path, *, include_elements=False):
    """Yield one spine document's position data at a time."""
    with zipfile.ZipFile(epub_path) as epub:
        for document_path in _read_spine(epub):
            document = ElementTree.fromstring(epub.read(document_path))
            body = next((node for node in document.iter() if _local_name(node.tag) == "body"), None)
            elements = {} if include_elements else None
            anchors = []
            if body is not None:
                for child, step in _children_with_steps(body):
                    _walk(child, step, 0, 0, elements, anchors)
            yield {"path": document_path, "elements": elements, "anchors": anchors}


def build_position_map(epub_path):
    """Return the legacy JSON payload for offline comparison and tooling."""
    fragments = list(iter_position_fragments(epub_path, include_elements=True))
    max_pid = max((
        anchor["pid"] + max(1, anchor["t"])
        for fragment in fragments
        for anchor in fragment["anchors"]
    ), default=0)
    if max_pid <= 0:
        raise PositionMapError("EPUB has no KFX position anchors")
    return {
        "version": 1,
        "max_pid": max_pid,
        "fragments": fragments,
    }


def write_position_map(epub_path, output_path):
    payload = build_position_map(epub_path)
    with open(output_path, "w", encoding="utf-8") as target:
        json.dump(payload, target, separators=(",", ":"))
    return output_path


_POSITION_SCHEMA = """
    CREATE TABLE metadata (version INTEGER NOT NULL, max_pid INTEGER NOT NULL, fragment_count INTEGER NOT NULL);
    CREATE TABLE anchors (
        eid INTEGER PRIMARY KEY CHECK (eid BETWEEN 1 AND 4294967295),
        fragment INTEGER NOT NULL,
        path TEXT NOT NULL,
        pid INTEGER NOT NULL CHECK (pid >= 0),
        text_length INTEGER NOT NULL
    );
    CREATE TABLE nodes (
        fragment INTEGER NOT NULL,
        path TEXT NOT NULL,
        node_index INTEGER NOT NULL,
        eid INTEGER NOT NULL,
        node_order INTEGER NOT NULL,
        start_offset INTEGER NOT NULL,
        text_length INTEGER NOT NULL,
        PRIMARY KEY (fragment, path, node_index)
    ) WITHOUT ROWID;
    CREATE INDEX nodes_by_eid ON nodes (eid, start_offset, node_order);
"""


def write_position_db(epub_path, output_path):
    """Build a text-free, indexed position sidecar from the final EPUB spine."""
    max_pid = fragment_count = 0
    with closing(sqlite3.connect(output_path)) as db, db:
        db.executescript(_POSITION_SCHEMA)
        for fragment_count, fragment in enumerate(iter_position_fragments(epub_path), 1):
            anchors = fragment["anchors"]
            db.executemany(
                "INSERT INTO anchors VALUES (?,?,?,?,?)",
                ((a["eid"], fragment_count, a["p"], a["pid"], a["t"]) for a in anchors),
            )
            db.executemany(
                "INSERT INTO nodes VALUES (?,?,?,?,?,?,?)",
                ((fragment_count, n["p"], n["n"], a["eid"], i, n["c"], n["v"])
                 for a in anchors for i, n in enumerate(a["nodes"])),
            )
            for anchor in anchors:
                max_pid = max(max_pid, anchor["pid"] + max(1, anchor["t"]))
        if max_pid <= 0:
            raise PositionMapError("EPUB has no KFX position anchors")
        db.execute("INSERT INTO metadata VALUES (1, ?, ?)", (max_pid, fragment_count))
    return output_path
