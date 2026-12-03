"""Reuse kfxlib's EPUB pipeline with chapter-scoped fragment decoding."""

from pathlib import Path
from tempfile import TemporaryDirectory
import zipfile

from lxml import etree

from kfxlib import YJ_Book
from kfxlib.epub_output import BookPart, XHTML_NS_URI
from kfxlib.ion import IonAnnotation, IonStruct
from kfxlib.message_logging import log
from kfxlib.yj_container import YJFragment, YJFragmentList
from kfxlib.yj_position_location import BookPosLoc
from kfxlib.yj_structure import SYM_TYPE
from kfxlib.yj_to_epub import KFX_EPUB
from kfxlib.yj_to_epub_navigation import root_element

from kfx_position_adapter import with_position_tags
from kfx_position_map import unique_eid_base_pids
from kfx_stream.index import StreamError, open_index
from kfx_stream.jxr import use_native_decoder


_GLOBAL_TYPES = ("$538", "$585", "$490", "$258", "$157", "$266", "$389", "$390",
                 "$391", "$393", "$394", "$262", "$418", "$267")
_SECTION_TYPES = {"$260", "$259", "$145", "$608", "$756", "$692"}
_ON_DEMAND_TYPES = _SECTION_TYPES | {"$164", "$417"}


def _check_reflow(data):
    if isinstance(data, IonAnnotation):
        _check_reflow(data.value)
    elif isinstance(data, list):
        for item in data:
            _check_reflow(item)
    elif isinstance(data, IonStruct):
        if "$171" in data or any(key.startswith(("yj.dictionary.", "nmdl.")) for key in data):
            raise StreamError("conditional, dictionary and notebook layouts are not supported")
        # Scale-fit ($326) is also used by covers in reflow books.
        if data.get("$159") in ("$272", "$274") or data.get("$156") in ("$324", "$325", "$437", "$438"):
            raise StreamError("fixed-layout or plugin content is not supported")
        for value in data.values():
            _check_reflow(value)


class _SectionFragments:
    def __init__(self, index):
        self.index = index
        self.decoded = {}

    def __getitem__(self, key):
        return self.get(key.ftype, key.fid)

    def get(self, ftype, fid):
        key = (ftype, fid)
        if key not in self.decoded:
            fragment = self.index.get(*key)
            if ftype in {"$260", "$259", "$608"}:
                _check_reflow(fragment.value)
            self.decoded[key] = fragment
        return self.decoded[key]


class _SectionPositions(BookPosLoc):
    def __init__(self, book, name, fragments):
        self.book = book
        self.name = name
        self.fragments = fragments

    def ordered_section_names(self):
        return [self.name]

    def __getattr__(self, key):
        # Use the original book's metadata/format flags in the position walk.
        return getattr(self.book, key)


class _FragmentBucket:
    """The renderer's named, consumable fragment dictionary, backed by offsets."""

    def __init__(self, renderer, ftype, keys):
        self.renderer = renderer
        self.ftype = ftype
        self.keys = dict.fromkeys(keys)
        self.decoded = {}

    def __contains__(self, fid):
        return fid in self.keys

    def __len__(self):
        return len(self.keys)

    def __iter__(self):
        return iter(self.keys)

    def __getitem__(self, fid):
        if fid not in self.keys:
            raise KeyError(fid)
        if fid in self.decoded:
            return self.decoded[fid]
        if self.ftype in _SECTION_TYPES:
            fragment = self.renderer.section.get(self.ftype, fid)
        else:
            fragment = self.renderer.index.get(self.ftype, fid)
        if self.ftype == "$164" and fragment.value.get("$161") == "$565":
            raise StreamError("PDF-backed resources are not supported")
        value = self.renderer.replace_ion_data(fragment.value)
        if self.ftype in _SECTION_TYPES:
            self.decoded[fid] = value
        return value

    def get(self, fid, default=None):
        return self[fid] if fid in self else default

    def pop(self, fid, default=None):
        if fid not in self:
            return default
        value = self[fid]
        self.decoded.pop(fid, None)
        del self.keys[fid]
        return value

    def __repr__(self):
        return f"<{len(self)} indexed fragments>"

    def clear(self):
        self.keys.clear()
        self.decoded.clear()


class _DiskPart(BookPart):
    """Keep BookPart metadata resident, but spool the XHTML tree between passes."""

    def __init__(self, book_part, path):
        self.__dict__.update(vars(book_part))
        self._html = self.__dict__.pop("html")
        self.path = path
        self.flush()

    @property
    def html(self):
        if self._html is None:
            parser = etree.XMLParser(resolve_entities=False, no_network=True)
            self._html = etree.parse(str(self.path), parser).getroot()
            # kfxlib processes unqualified XHTML children under a namespaced
            # root. XML parsing expands the default namespace on those children.
            prefix = "{" + XHTML_NS_URI + "}"
            for node in self._html.iterdescendants(prefix + "*"):
                node.tag = node.tag[len(prefix):]
        return self._html

    def flush(self):
        if self._html is not None:
            etree.ElementTree(self._html).write(str(self.path), encoding="utf-8")
            self._html = None


class _BookParts(list):
    def __iter__(self):
        for part in super().__iter__():
            try:
                yield part
            finally:
                if isinstance(part, _DiskPart):
                    part.flush()


class _DiskResource:
    def __init__(self, path, mimetype, height, width):
        self.path = path
        self.mimetype = mimetype
        self.height = height
        self.width = width

    @property
    def binary_data(self):
        return self.path.read_bytes()


class _Renderer(KFX_EPUB):
    process_position = with_position_tags(KFX_EPUB.process_position, KFX_EPUB.process_content)

    def __init__(self, book, index, output, scratch, progress=None):
        self.index = index
        self.output = output
        self.scratch = scratch
        # kfxlib assigns self.progress during its own init. Keep the UI callback
        # under another name so that assignment cannot replace it.
        self.section_progress = progress
        self.file_number = 0
        self.section = None
        self.seen_eids = set()
        self.next_pid = 0
        self._kindle_position_bases = {}
        super().__init__(book)

    def organize_fragments_by_type(self, fragments):
        data = super().organize_fragments_by_type(fragments)
        self.book_symbols.update(self.index.symbols)
        for ftype in _ON_DEMAND_TYPES:
            if ftype in self.index.types:
                data[ftype] = _FragmentBucket(self, ftype, self.index.types[ftype])
        return data

    def process_reading_order(self):
        if (self.fixed_layout or self.illustrated_layout or self.book_type or self.is_dictionary
                or self.book.has_illustrated_layout_conditional_page_template):
            raise StreamError("this KFX layout is not supported by the reflow converter")
        if self.book_symbol_format != SYM_TYPE.SHORT:
            raise StreamError("unsupported KFX symbol format")
        if len(self.reading_orders) != 1 or not self.reading_orders[0].get("$170"):
            raise StreamError("expected one nonempty KFX reading order")
        names = self.reading_orders[0]["$170"]
        if len(set(names)) != len(names):
            raise StreamError("duplicate sections in KFX reading order")

        self.book_parts = _BookParts(self.book_parts)
        total = len(names)
        for seq, name in enumerate(names, 1):
            self.render_section(name, seq - 1)
            if self.section_progress is not None:
                self.section_progress(seq, total)
        self.seen_eids.clear()

    def is_book_part_filename(self, filename):
        # The renderer calls this for every new chapter; no DOMs are needed.
        return any(part.filename == filename for part in list.__iter__(self.book_parts))

    def spool_section_parts(self, start):
        parts = self.book_parts[start:]
        roots = {part.html: part.filename for part in parts}
        # Resolve anchor -> file/ID while identities are still available.
        # Upstream fixup_anchors_and_hrefs then moves leading IDs and resolves
        # all links, now without anchoring an entire book's DOM in memory.
        for anchor, element in self.anchor_elem.items():
            filename = roots.get(root_element(element))
            if filename is None:
                log.error("Failed to locate element within book parts for anchor %s" % anchor)
                continue
            element_id = element.get("id")
            if not element_id:
                element_id = self.get_anchor_id(str(anchor))
                element.set("id", element_id)
            self.anchor_uri[anchor] = f"{filename}#{element_id}"
        self.anchor_elem.clear()
        for i, part in enumerate(parts, start):
            self.book_parts[i] = _DiskPart(part, self.scratch / f"chapter-{i}")

    def render_section(self, name, seq):
        self.section = _SectionFragments(self.index)
        positions = _SectionPositions(self.book, name, self.section)
        chunks = positions.collect_content_position_info()
        eids = {chunk.eid for chunk in chunks}
        if not self.seen_eids.isdisjoint(eids):
            raise StreamError("a KFX position EID is shared by multiple sections")
        self.seen_eids.update(eids)
        self._kindle_position_bases = {
            eid: self.next_pid + base for eid, base in unique_eid_base_pids(chunks).items()
        }
        self.next_pid += positions.cpi_pid_
        del chunks, eids

        start = len(self.book_parts)
        self.process_section(self.get_fragment(ftype="$260", fid=name), seq)
        self.spool_section_parts(start)
        self.section = None
        self._kindle_position_bases.clear()
        for ftype in _SECTION_TYPES:
            bucket = self.book_data.get(ftype)
            if bucket is not None:
                bucket.decoded.clear()

    def get_fragment(self, ftype=None, fid=None, delete=True):
        if ftype in _ON_DEMAND_TYPES and isinstance(fid, str) and fid not in self.book_data.get(ftype, {}):
            raise StreamError(f"missing or reused KFX fragment: {ftype} {fid}")
        return super().get_fragment(ftype, fid, delete)

    def add_oebps_file(self, filename, binary_data, mimetype, height=None, width=None):
        path = self.scratch / f"output-{self.file_number}"
        self.file_number += 1
        path.write_bytes(binary_data)
        self.oebps_files[filename] = _DiskResource(path, mimetype, height, width)

    def zip_epub(self):
        with zipfile.ZipFile(self.output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
            archive.writestr("META-INF/container.xml", self.container_xml())
            for filename, resource in sorted(self.oebps_files.items()):
                archive.write(resource.path, self.OEBPS_DIR + filename)


def convert_kfx(source, output, progress=None):
    """Convert a reflow KFX into a staged EPUB. Never use whole-book decode.

    ``progress(done, total)`` is called after each reading-order section. It is
    the only place a UI can observe bounded progress; indexing and the final
    EPUB assembly have no useful intermediate count.
    """
    book = YJ_Book(str(source))
    with TemporaryDirectory(prefix="kindle-render-", dir=Path(output).parent) as directory:
        scratch = Path(directory)
        with open_index(book, scratch) as index:
            book.fragments = YJFragmentList(
                fragment for ftype in _GLOBAL_TYPES for fragment in index.iter_type(ftype)
            )
            for capability in index.capabilities:
                book.fragments.append(YJFragment(capability))
            book._cached_is_kfx_v1 = index.version == 1
            if book.is_fixed_layout or book.is_illustrated_layout or book.is_magazine or book.is_print_replica:
                raise StreamError("fixed, illustrated and magazine layouts are not supported")
            renderer = _Renderer(book, index, output, scratch, progress)
            with use_native_decoder():
                renderer.generate_epub()
        book.final_actions(do_symtab_report=False)
