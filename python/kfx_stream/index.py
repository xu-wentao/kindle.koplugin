"""Index CONT entity offsets; let kfxlib decode individual entities."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
import shutil
import struct
import zipfile

from kfxlib.ion import IonSymbol
from kfxlib.ion_binary import IonBinary
from kfxlib.kfx_container import KfxContainer, KfxContainerEntity
from kfxlib.yj_symbol_catalog import SYSTEM_SYMBOL_TABLE


class StreamError(ValueError):
    """An invalid or unsupported input to the bounded converter."""


_HEADER = struct.Struct("<4sHIII")
_ENTRY = struct.Struct("<IIQQ")
_ENTITY_HEADER = struct.Struct("<4sHI")


class ContainerIndex:
    def __init__(self, file, symtab):
        self.file = file
        self.symtab = symtab
        self.size = file.seek(0, 2)
        signature, version, header_len, info_offset, info_len = _HEADER.unpack(self.read(0, _HEADER.size))
        if signature != KfxContainer.SIGNATURE or version not in KfxContainer.ALLOWED_VERSIONS:
            raise StreamError("unsupported KFX container; expected CONT v1 or v2")
        if not _HEADER.size <= header_len <= self.size:
            raise StreamError("invalid KFX container header length")
        self.version = version
        self.header_len = header_len

        parser = IonBinary(symtab)
        info = parser.deserialize_single_value(self.read_header(info_offset, info_len))
        if info.get("$410", 0) != 0 or info.get("$411", 0) != 0:
            raise StreamError("unsupported KFX container compression or encryption")
        if info.get("$416", 0):
            symbols = parser.deserialize_annotated_value(
                self.read_header(info["$415"], info["$416"]), expect_annotation="$ion_symbol_table"
            )
            for imported in symbols.value["imports"]:
                if "max_id" in imported:
                    imported["max_id"] -= len(SYSTEM_SYMBOL_TABLE.symbols)
            symtab.create(symbols.value)
        self.capabilities = None
        if info.get("$595", 0):
            self.capabilities = parser.deserialize_annotated_value(
                self.read_header(info["$594"], info["$595"]), expect_annotation="$593"
            )

        length = info.get("$414", 0)
        if length % _ENTRY.size:
            raise StreamError("invalid KFX entity index size")
        self.table = self.read_header(info["$413"], length) if length else b""

    def read(self, start, length):
        if start < 0 or length < 0 or start + length > self.size:
            raise StreamError("KFX offset outside container")
        self.file.seek(start)
        data = self.file.read(length)
        if len(data) != length:
            raise StreamError("truncated KFX container")
        return data

    def read_header(self, start, length):
        if start < _HEADER.size or start + length > self.header_len:
            raise StreamError("KFX offset outside container header")
        return self.read(start, length)

    def entries(self):
        for id_num, type_num, offset, length in _ENTRY.iter_unpack(self.table):
            if length < _ENTITY_HEADER.size or self.header_len + offset + length > self.size:
                raise StreamError("KFX entity outside container payload")
            ftype = self.symtab.get_symbol(type_num)
            fid = self.symtab.get_symbol(id_num)
            yield ftype, ftype if fid == "$348" else fid, (id_num, type_num, offset, length)
        self.table = b""

    def decode(self, ref):
        id_num, type_num, offset, length = ref
        data = self.read(self.header_len + offset, length)
        signature, version, end = _ENTITY_HEADER.unpack_from(data)
        if signature != KfxContainerEntity.SIGNATURE or version not in KfxContainerEntity.ALLOWED_VERSIONS:
            raise StreamError("invalid or unsupported KFX entity header")
        if not _ENTITY_HEADER.size <= end <= length:
            raise StreamError("invalid KFX entity header length")
        info = IonBinary(self.symtab).deserialize_single_value(data[_ENTITY_HEADER.size:end])
        if info.get("$410", 0) != 0 or info.get("$411", 0) != 0:
            raise StreamError("unsupported KFX entity compression or encryption")
        return KfxContainerEntity(self.symtab, id_num, type_num).deserialize(data)


class FragmentIndex:
    def __init__(self, containers):
        self.capabilities = [c.capabilities for c in containers if c.capabilities is not None]
        self.version = containers[0].version
        self.types = {}
        self.symbols = set()
        for container in containers:
            for ftype, fid, ref in container.entries():
                bucket = self.types.setdefault(ftype, {})
                key = fid
                if key in bucket:
                    # kfxlib distinguishes unnamed font definitions by order.
                    if ftype != "$262":
                        raise StreamError(f"duplicate KFX fragment: {ftype} {fid}")
                    key = len(bucket)
                bucket[key] = (container, ref)
                if isinstance(fid, IonSymbol):
                    self.symbols.add(fid)

    def get(self, ftype, fid):
        container, ref = self.types[ftype][fid]
        return container.decode(ref)

    def iter_type(self, ftype):
        for container, ref in self.types.get(ftype, {}).values():
            yield container.decode(ref)


@contextmanager
def open_index(book, scratch):
    """Index ordinary CONT sources and existing helper-generated KFX archives.

    ZIP members are spooled to disk so random reads don't inflate every
    container into RAM or repeatedly decompress its prefix.
    """
    path = Path(book.datafile.name)
    with ExitStack() as stack:
        main = stack.enter_context(path.open("rb")) if path.is_file() else None
        containers = []
        if main is not None and main.read(4) == b"PK\x03\x04":
            archive = stack.enter_context(zipfile.ZipFile(main))
            for number, member in enumerate(sorted(archive.infolist(), key=lambda info: info.filename)):
                if member.is_dir():
                    continue
                with archive.open(member) as source:
                    signature = source.read(4)
                    if signature != KfxContainer.SIGNATURE:
                        continue
                    member_path = scratch / f"container-{number}"
                    with member_path.open("wb") as target:
                        target.write(signature)
                        shutil.copyfileobj(source, target, 64 * 1024)
                file = stack.enter_context(member_path.open("rb"))
                containers.append(ContainerIndex(file, book.symtab))
        else:
            book.locate_book_datafiles()
            for datafile in book.container_datafiles:
                file = main if Path(datafile.name) == path else stack.enter_context(open(datafile.name, "rb"))
                containers.append(ContainerIndex(file, book.symtab))
        if not containers:
            raise StreamError("no supported CONT containers in KFX input")
        yield FragmentIndex(containers)
