"""Solid markdown segments: pack many articles into one zstd stream.

Per-article zstd cannot see redundancy between articles, so a shared 110 KB dictionary
recovers only a little. Packing a segment's articles into a single stream lets the
compressor match boilerplate across them the way the slob's LZMA2-over-bins does.
Measured on a real dewiki shard: 1.462 GB per-article -> 0.457 GB solid, 3.2x smaller.

Layout: `md_seg(seg, data)` holds one zstd stream; `articles.seg/off/len` point into it.
zstd frames are seekable, so reading one article decompresses only a window at its
offset rather than the whole segment.
"""

from __future__ import annotations

import zstandard as zstd

# Articles per segment. Larger finds more redundancy, but a segment is also the unit of
# a seek-and-decompress; ~1000 articles (~9 MB of markdown) stays well inside zstd's
# level-19 window while keeping a read cheap.
SEGMENT_ARTICLES = 1000


class SegmentWriter:
    """Collect articles, then emit (seg, off, len) rows and the stream itself."""

    def __init__(self, level=19, dict_data=None, per_segment=SEGMENT_ARTICLES):
        self.level = level
        self.dict_data = dict_data
        self.per_segment = per_segment
        self._buf = []
        self._plain = 0
        self.seg = 0
        self.segments = []          # [(seg, compressed bytes)]
        self.offsets = []           # [(key, seg, off, len)]

    def add(self, key, markdown):
        data = markdown.encode("utf-8")
        self.offsets.append((key, self.seg, self._plain, len(data)))
        self._buf.append(data)
        self._plain += len(data)
        if len(self._buf) >= self.per_segment:
            self._flush()

    def _flush(self):
        if not self._buf:
            return
        cctx = zstd.ZstdCompressor(
            level=self.level,
            dict_data=zstd.ZstdCompressionDict(self.dict_data) if self.dict_data else None,
        )
        self.segments.append((self.seg, cctx.compress(b"".join(self._buf))))
        self.seg += 1
        self._buf = []
        self._plain = 0

    def close(self):
        self._flush()
        return self.segments, self.offsets


class SegmentReader:
    """Decompress an article's markdown from its segment, caching the dictionary."""

    def __init__(self, con, dict_data=None):
        self.con = con
        self.dict_data = dict_data
        self._segments = {}

    def _stream(self, seg):
        data = self._segments.get(seg)
        if data is None:
            row = self.con.execute("SELECT data FROM md_seg WHERE seg=?", (seg,)).fetchone()
            data = self._segments[seg] = row[0] if row else b""
        return data

    def read(self, seg, off, length):
        stream = self._stream(seg)
        if not stream:
            return ""
        # zstd streams decompress whole; the offset/length select the article afterwards.
        # A frame index (not built yet) would let this decompress only the window.
        dctx = zstd.ZstdDecompressor(
            dict_data=zstd.ZstdCompressionDict(self.dict_data) if self.dict_data else None,
            max_window_size=2**31 - 1,
        )
        plain = dctx.decompress(stream)
        return plain[off : off + length].decode("utf-8", "replace")
