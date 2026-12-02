"""Minimal dependency-free SLOB reader (stdlib only: lzma/bz2/zlib).

Format ref: https://github.com/itkach/slob/blob/master/slob.py
Layout: [header][store bins][refs]  header is at offset 0.
"""
import bz2
import io
import lzma
import os
import zlib
from struct import calcsize, unpack
from uuid import UUID

MAGIC = b"!-1SLOB\x1F"
UTF8 = "utf-8"
U_CHAR, U_SHORT, U_INT, U_LONG_LONG = ">B", ">H", ">I", ">Q"


def _decomp(name):
    if name == "":
        return lambda b: b
    if name == "lzma2":
        filters = [{"id": lzma.FILTER_LZMA2}]
        return lambda b: lzma.decompress(b, format=lzma.FORMAT_RAW, filters=filters)
    if name == "zlib":
        return zlib.decompress
    if name == "bz2":
        return bz2.decompress
    raise ValueError("unsupported compression %r" % name)


def _read_byte_string(f, spec):
    return f.read(unpack(spec, f.read(calcsize(spec)))[0])


class Reader:
    def __init__(self, f, encoding):
        self.f = f
        self.encoding = encoding

    def read(self, n):
        return self.f.read(n)

    def int(self):
        return unpack(U_INT, self.f.read(4))[0]

    def long(self):
        return unpack(U_LONG_LONG, self.f.read(8))[0]

    def short(self):
        return unpack(U_SHORT, self.f.read(2))[0]

    def byte(self):
        return unpack(U_CHAR, self.f.read(1))[0]

    def _text(self, spec):
        b = _read_byte_string(self.f, spec)
        if len(b) == 2 ** (8 * calcsize(spec)) - 1:
            t = b.find(b"\0")
            if t > -1:
                b = b[:t]
        return b.decode(self.encoding)

    def tiny_text(self):
        return self._text(U_CHAR)

    def text(self):
        return self._text(U_SHORT)


class Slob:
    """Open one slob file, or a set of split parts (pass the first part's path)."""

    def __init__(self, path):
        self.path = path
        self.parts = self._find_parts(path)
        self.f = open(self.parts[0], "rb", buffering=1 << 20)
        self._read_header()
        self.f.seek(self.store_offset)
        self.store_count = unpack(U_INT, self.f.read(4))[0]
        self.store_data_offset = self.store_offset + 4 + 8 * self.store_count
        self._decompress = _decomp(self.compression)
        self._bin_cache = {}
        self._bin_cache_key = None
        self._refs_pos_offset = None

    @staticmethod
    def _find_parts(path):
        d = os.path.dirname(os.path.abspath(path))
        base = os.path.basename(path)
        if base.endswith(".slob"):
            base = base[: -len(".slob")]
        hits = sorted(
            (os.path.join(d, n) for n in os.listdir(d) if n.startswith(base) and n.endswith(".slob"))
        )
        return hits or [path]

    def _read_header(self):
        f = self.f
        f.seek(0)
        if f.read(len(MAGIC)) != MAGIC:
            raise ValueError("not a slob file: %s" % self.path)
        self.uuid = UUID(bytes=f.read(16))
        r0 = Reader(f, UTF8)
        self.encoding = r0.tiny_text()
        r = Reader(f, self.encoding)
        self.compression = r.tiny_text()
        self.tags = {r.tiny_text(): r.tiny_text() for _ in range(r.byte())}
        self.content_types = tuple(r.text() for _ in range(r.byte()))
        self.blob_count = r.int()
        self.store_offset = r.long()
        self.size = r.long()
        self.refs_offset = f.tell()
        actual = sum(os.path.getsize(x) for x in self.parts)
        if self.size and actual != self.size:
            raise ValueError(
                "incomplete slob %s: header says %d bytes, found %d (still downloading?)"
                % (os.path.basename(self.path), self.size, actual)
            )

    # ---- refs (article index) -------------------------------------------------
    def iter_refs(self):
        """Yield (key, bin_index, item_index, fragment) for every entry."""
        f = self.f
        f.seek(self.refs_offset)
        count = unpack(U_INT, f.read(4))[0]
        pos_size = 8
        data_offset = f.tell() + pos_size * count
        end = self.store_offset
        f.seek(data_offset)
        raw = f.read(end - data_offset)
        buf = io.BufferedReader(io.BytesIO(raw), buffer_size=1 << 20)
        del raw
        r = Reader(buf, self.encoding)
        for _ in range(count):
            key = r.text()
            bin_index = r.int()
            item_index = r.short()
            fragment = r.tiny_text()
            yield key, bin_index, item_index, fragment

    def ref_count(self):
        self.f.seek(self.refs_offset)
        return unpack(U_INT, self.f.read(4))[0]

    def store_bin_pos(self, bin_index):
        self.f.seek(self.store_offset + 4 + 8 * bin_index)
        return unpack(U_LONG_LONG, self.f.read(8))[0]
    # ---- store (content) ------------------------------------------------------
    def bin_index_positions(self, n=8):
        f = self.f
        f.seek(self.refs_offset + 4)
        return [unpack(U_LONG_LONG, f.read(8))[0] for _ in range(n)]

    def get_bin(self, bin_index):
        if self._bin_cache_key == bin_index:
            return self._bin_cache
        f = self.f
        pos = self.store_bin_pos(bin_index)
        f.seek(self.store_data_offset + pos)
        n = unpack(U_INT, f.read(4))[0]
        type_ids = list(f.read(n))
        clen = unpack(U_INT, f.read(4))[0]
        raw = f.read(clen)
        data = self._decompress(raw)
        # bin content = [count x U_INT item offsets][count x (U_INT len + bytes)]
        count = n
        p = count * 4
        items = []
        for _ in range(count):
            ln = unpack(U_INT, data[p : p + 4])[0]
            p += 4
            items.append(data[p : p + ln])
            p += ln
        self._bin_cache = {"types": type_ids, "items": items}
        self._bin_cache_key = bin_index
        return self._bin_cache

    def get(self, bin_index, item_index, decode=True):
        b = self.get_bin(bin_index)
        raw = b["items"][item_index]
        ctype = self.content_types[b["types"][item_index]] if b["types"] else ""
        if decode:
            try:
                return ctype, raw.decode(self.encoding)
            except UnicodeDecodeError:
                return ctype, raw.decode(self.encoding, "replace")
        return ctype, raw

    def close(self):
        self.f.close()
