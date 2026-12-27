"""Zero-copy PDF lexical analyzer and tokenizer backed by read-only memoryviews.

Tokenizes raw PDF byte streams into typed tokens according to PDF 32000-1 §7.2:
- Whitespace and comment handling via precomputed 256-byte lookup tables.
- Balanced nested parentheses in literal strings with zero-copy fast path.
- Escape sequence and octal sequence decoding in strings.
- Hexadecimal strings decoded directly from memoryviews via binascii.unhexlify.
- Names with #XX escape decoding and bounded intern cache.
- Zero-allocation arithmetic integer/float parsing and keyword lookup table.
- Zero-copy stream boundary scanning via scan_stream_bounds().
"""

from __future__ import annotations

import binascii
import codecs
from dataclasses import dataclass
from enum import Enum, auto
import math
import sys
from typing import Any, Dict, Optional, Tuple, Union

from anyconvert.common.reader import (
    PDF_STOP_TABLE,
    PDF_WS_TABLE,
    ByteReader,
)
from anyconvert.exceptions import PDFSyntaxError


class TokenType(Enum):
    """Enumeration of lexical token types in PDF syntax."""

    BOOLEAN = auto()
    NUMBER = auto()
    STRING = auto()
    HEX_STRING = auto()
    NAME = auto()
    KEYWORD = auto()
    DELIMITER = auto()
    EOF = auto()


# Precomputed lookup table for hexadecimal ASCII bytes (0-9, A-F, a-f)
_HEX_TABLE: bytes = bytes(
    1 if ((0x30 <= b <= 0x39) or (0x41 <= b <= 0x46) or (0x61 <= b <= 0x66)) else 0
    for b in range(256)
)

# Pre-populated keyword and operator map enabling zero-allocation lookups via memoryview
_KEYWORD_MAP: Dict[Union[bytes, memoryview], Tuple[TokenType, Any]] = {
    b"true": (TokenType.BOOLEAN, True),
    b"false": (TokenType.BOOLEAN, False),
    b"null": (TokenType.KEYWORD, "null"),
    b"R": (TokenType.KEYWORD, "R"),
    b"obj": (TokenType.KEYWORD, "obj"),
    b"endobj": (TokenType.KEYWORD, "endobj"),
    b"stream": (TokenType.KEYWORD, "stream"),
    b"endstream": (TokenType.KEYWORD, "endstream"),
    b"xref": (TokenType.KEYWORD, "xref"),
    b"trailer": (TokenType.KEYWORD, "trailer"),
    b"startxref": (TokenType.KEYWORD, "startxref"),
    # Standard PDF content-stream operators
    b"BT": (TokenType.KEYWORD, "BT"),
    b"ET": (TokenType.KEYWORD, "ET"),
    b"Tf": (TokenType.KEYWORD, "Tf"),
    b"Td": (TokenType.KEYWORD, "Td"),
    b"TD": (TokenType.KEYWORD, "TD"),
    b"Tm": (TokenType.KEYWORD, "Tm"),
    b"T*": (TokenType.KEYWORD, "T*"),
    b"Tj": (TokenType.KEYWORD, "Tj"),
    b"TJ": (TokenType.KEYWORD, "TJ"),
    b"'": (TokenType.KEYWORD, "'"),
    b'"': (TokenType.KEYWORD, '"'),
    b"Tc": (TokenType.KEYWORD, "Tc"),
    b"Tw": (TokenType.KEYWORD, "Tw"),
    b"Tz": (TokenType.KEYWORD, "Tz"),
    b"TL": (TokenType.KEYWORD, "TL"),
    b"Tr": (TokenType.KEYWORD, "Tr"),
    b"Ts": (TokenType.KEYWORD, "Ts"),
    b"q": (TokenType.KEYWORD, "q"),
    b"Q": (TokenType.KEYWORD, "Q"),
    b"cm": (TokenType.KEYWORD, "cm"),
    b"m": (TokenType.KEYWORD, "m"),
    b"l": (TokenType.KEYWORD, "l"),
    b"c": (TokenType.KEYWORD, "c"),
    b"v": (TokenType.KEYWORD, "v"),
    b"y": (TokenType.KEYWORD, "y"),
    b"h": (TokenType.KEYWORD, "h"),
    b"re": (TokenType.KEYWORD, "re"),
    b"S": (TokenType.KEYWORD, "S"),
    b"s": (TokenType.KEYWORD, "s"),
    b"f": (TokenType.KEYWORD, "f"),
    b"F": (TokenType.KEYWORD, "F"),
    b"f*": (TokenType.KEYWORD, "f*"),
    b"B": (TokenType.KEYWORD, "B"),
    b"B*": (TokenType.KEYWORD, "B*"),
    b"b": (TokenType.KEYWORD, "b"),
    b"b*": (TokenType.KEYWORD, "b*"),
    b"n": (TokenType.KEYWORD, "n"),
    b"W": (TokenType.KEYWORD, "W"),
    b"W*": (TokenType.KEYWORD, "W*"),
    b"Do": (TokenType.KEYWORD, "Do"),
    b"gs": (TokenType.KEYWORD, "gs"),
    b"rg": (TokenType.KEYWORD, "rg"),
    b"RG": (TokenType.KEYWORD, "RG"),
    b"g": (TokenType.KEYWORD, "g"),
    b"G": (TokenType.KEYWORD, "G"),
    b"k": (TokenType.KEYWORD, "k"),
    b"K": (TokenType.KEYWORD, "K"),
    b"sc": (TokenType.KEYWORD, "sc"),
    b"SC": (TokenType.KEYWORD, "SC"),
    b"scn": (TokenType.KEYWORD, "scn"),
    b"SCN": (TokenType.KEYWORD, "SCN"),
    b"cs": (TokenType.KEYWORD, "cs"),
    b"CS": (TokenType.KEYWORD, "CS"),
    b"w": (TokenType.KEYWORD, "w"),
    b"J": (TokenType.KEYWORD, "J"),
    b"j": (TokenType.KEYWORD, "j"),
    b"M": (TokenType.KEYWORD, "M"),
    b"d": (TokenType.KEYWORD, "d"),
    b"ri": (TokenType.KEYWORD, "ri"),
    b"i": (TokenType.KEYWORD, "i"),
    b"BDC": (TokenType.KEYWORD, "BDC"),
    b"BMC": (TokenType.KEYWORD, "BMC"),
    b"EMC": (TokenType.KEYWORD, "EMC"),
    b"MP": (TokenType.KEYWORD, "MP"),
    b"DP": (TokenType.KEYWORD, "DP"),
    b"sh": (TokenType.KEYWORD, "sh"),
    b"BI": (TokenType.KEYWORD, "BI"),
    b"ID": (TokenType.KEYWORD, "ID"),
    b"EI": (TokenType.KEYWORD, "EI"),
}

# Bounded intern cache for common PDF dictionary keys and font names
_COMMON_NAMES: Tuple[bytes, ...] = (
    b"Type",
    b"Page",
    b"Pages",
    b"Catalog",
    b"Font",
    b"Resources",
    b"Contents",
    b"MediaBox",
    b"CropBox",
    b"BleedBox",
    b"TrimBox",
    b"ArtBox",
    b"Kids",
    b"Parent",
    b"Count",
    b"Length",
    b"Filter",
    b"FlateDecode",
    b"DCTDecode",
    b"JPXDecode",
    b"LZWDecode",
    b"ASCII85Decode",
    b"ASCIIHexDecode",
    b"DecodeParms",
    b"Subtype",
    b"Image",
    b"Form",
    b"Width",
    b"Height",
    b"ColorSpace",
    b"DeviceRGB",
    b"DeviceGray",
    b"DeviceCMYK",
    b"BitsPerComponent",
    b"XObject",
    b"ExtGState",
    b"BaseFont",
    b"Encoding",
    b"ToUnicode",
    b"FontDescriptor",
    b"DescendantFonts",
    b"Widths",
    b"FirstChar",
    b"LastChar",
    b"WinAnsiEncoding",
    b"Identity-H",
    b"Type0",
    b"Type1",
    b"TrueType",
    b"CIDFontType0",
    b"CIDFontType2",
    b"Info",
    b"Root",
    b"Size",
    b"Prev",
    b"Encrypt",
    b"ID",
    b"SMask",
    b"BBox",
    b"Matrix",
    b"ProcSet",
    b"PDF",
    b"Text",
    b"Rotate",
    b"Annots",
    b"F1",
    b"F2",
    b"F3",
    b"F4",
    b"F5",
    b"F6",
    b"F7",
    b"F8",
    b"F9",
)
_NAME_CACHE: Dict[Union[bytes, memoryview], str] = {
    name: sys.intern(name.decode("ascii")) for name in _COMMON_NAMES
}
_NAME_CACHE_LIMIT = 4096
_NAME_CACHE_MAX_LEN = 64

_ENDSTREAM_BYTES = b"endstream"
_ENDOBJ_BYTES = b"endobj"
_STRING_FOLLOW_KEYWORDS: frozenset[bytes] = frozenset(
    {b"Tj", b"TJ", b"'", b'"', b"endobj", b"ET", b"Td", b"TD", b"Tm", b"T*", b"Tf"}
)
_STRING_BOUNDARY_DELIMS: frozenset[int] = frozenset(
    {0x2F, 0x3E, 0x5D, 0x28, 0x3C, 0x5B, 0x25}  # / > ] ( < [ %
)
_UNMATCHED_STOP_DELIMS: frozenset[int] = frozenset(
    {0x28, 0x5B, 0x5D, 0x3C, 0x3E, 0x2F, 0x25, 0x7B, 0x7D}  # ( [ ] < > / % { }
)


def _is_numeric_bytes(tok_view: memoryview) -> bool:
    """Return True if tok_view represents a valid PDF integer, real, or scientific float."""
    tok_len = len(tok_view)
    if tok_len == 0:
        return False
    idx = 0
    first_b = tok_view[0]
    if first_b == 0x2D or first_b == 0x2B:  # '-' or '+'
        idx = 1
    if idx >= tok_len:
        return False
    has_dot = False
    has_digit = False
    for j in range(idx, tok_len):
        ch = tok_view[j]
        if 0x30 <= ch <= 0x39:
            has_digit = True
        elif ch == 0x2E and not has_dot:
            has_dot = True
        else:
            return False
    return has_digit


def _is_boundary_after_string(view: memoryview, pos: int, length: int) -> bool:
    """Return True if pos (after a ')') sits at a plausible end-of-string boundary."""
    ws_tbl = PDF_WS_TABLE
    stop_tbl = PDF_STOP_TABLE
    p = pos
    while p < length and ws_tbl[view[p]]:
        p += 1
    if p >= length:
        return True
    b = view[p]
    if b in _STRING_BOUNDARY_DELIMS:
        return True
    tok_end = p
    while tok_end < length and not stop_tbl[view[tok_end]]:
        tok_end += 1
    return tok_end > p and bytes(view[p:tok_end]) in _STRING_FOLLOW_KEYWORDS


def _has_unmatched_close_paren_on_line(
    view: memoryview, pos: int, length: int
) -> bool:
    """Heuristic detecting an unescaped ')' inside a leniently scanned literal string."""
    stop_tbl = PDF_STOP_TABLE
    p = pos
    while p < length and (view[p] == 0x20 or view[p] == 0x09):
        p += 1
    if p >= length:
        return False
    b = view[p]
    if b == 0x0A or b == 0x0D or b in _UNMATCHED_STOP_DELIMS or b == 0x29:
        return False

    tok_end = p
    while tok_end < length and not stop_tbl[view[tok_end]]:
        tok_end += 1
    if tok_end > p:
        tok_view = view[p:tok_end]
        if tok_view in _KEYWORD_MAP or _is_numeric_bytes(tok_view):
            return False

    # Scan to end of line: True only if ')' appears before any other PDF delimiter
    scan = tok_end
    while scan < length:
        ch = view[scan]
        if ch == 0x0A or ch == 0x0D:
            return False
        if ch == 0x29:  # ')'
            return True
        if ch in _UNMATCHED_STOP_DELIMS:
            return False
        scan += 1
    return False


@dataclass(frozen=True, slots=True)
class Token:
    """Represents a lexical token.

    Attributes:
        type: The category of token.
        value: Decoded Python value (bool, int, float, str, bytes, or read-only memoryview).
        raw_bytes: Zero-copy read-only memoryview (or bytes) slice representing this token.
        offset: Byte offset in the file where this token began.
    """

    type: TokenType
    value: Any
    raw_bytes: Union[memoryview, bytes]
    offset: int

    @property
    def raw_view(self) -> memoryview:
        """Return token raw bytes as a read-only memoryview without copying."""
        if isinstance(self.raw_bytes, memoryview):
            return self.raw_bytes
        return memoryview(self.raw_bytes).toreadonly()

    def __repr__(self) -> str:
        return f"Token(type={self.type.name}, value={self.value!r}, offset={self.offset})"


class PDFLexer:
    """High-performance zero-copy lexical analyzer for PDF streams backed by ByteReader."""

    __slots__ = ("_reader", "_peeked", "_lenient")

    def __init__(
        self,
        reader: ByteReader | bytes | bytearray | memoryview,
        *,
        lenient: bool = False,
    ) -> None:
        """Initialize PDFLexer.

        Args:
            reader: ByteReader instance or raw bytes to tokenize.
            lenient: When True, recover gracefully from malformed strings,
                hex strings, stray delimiters, and missing stream terminators.
        """
        self._reader: ByteReader = (
            reader if isinstance(reader, ByteReader) else ByteReader(reader)
        )
        self._peeked: Optional[Token] = None
        self._lenient: bool = lenient

    @property
    def lenient(self) -> bool:
        """Return True if fault-tolerant lexing mode is enabled."""
        return self._lenient

    @property
    def reader(self) -> ByteReader:
        """Underlying ByteReader instance."""
        return self._reader

    def peek_token(self) -> Token:
        """Return the next token without advancing the lexer cursor."""
        if self._peeked is None:
            self._peeked = self.next_token()
        return self._peeked

    def next_token(self) -> Token:
        """Consume and return the next token from the stream.

        Returns:
            Token: Next token, or EOF token if end of stream is reached.

        Raises:
            PDFSyntaxError: If token syntax is invalid.
        """
        if self._peeked is not None:
            tok = self._peeked
            self._peeked = None
            return tok

        reader = self._reader
        reader.skip_whitespace_and_comments()

        if reader.is_eof:
            end_pos = reader.pos
            return Token(TokenType.EOF, None, reader.view[end_pos:end_pos], end_pos)

        view = reader.view
        offset = reader.pos
        b = view[offset]

        # 1. String literal: (...)
        if b == 0x28:  # '('
            return self._scan_literal_string()

        # 2. Dictionary delimiter << or Hex String <...>
        if b == 0x3C:  # '<'
            if offset + 1 < reader.length and view[offset + 1] == 0x3C:
                reader.seek(offset + 2)
                return Token(TokenType.DELIMITER, "<<", view[offset : offset + 2], offset)
            return self._scan_hex_string()

        # 3. Dictionary close >> (or stray '>' delimiter)
        if b == 0x3E:  # '>'
            if offset + 1 < reader.length and view[offset + 1] == 0x3E:
                reader.seek(offset + 2)
                return Token(TokenType.DELIMITER, ">>", view[offset : offset + 2], offset)
            reader.seek(offset + 1)
            if self._lenient:
                return Token(TokenType.DELIMITER, ">", view[offset : offset + 1], offset)
            raise PDFSyntaxError(f"Unexpected delimiter '>' at offset {offset}", offset=offset)

        # 4. Array, brace, and stray closing paren delimiters
        if b == 0x5B:  # '['
            reader.seek(offset + 1)
            return Token(TokenType.DELIMITER, "[", view[offset : offset + 1], offset)
        if b == 0x5D:  # ']'
            reader.seek(offset + 1)
            return Token(TokenType.DELIMITER, "]", view[offset : offset + 1], offset)
        if b == 0x7B:  # '{'
            reader.seek(offset + 1)
            return Token(TokenType.DELIMITER, "{", view[offset : offset + 1], offset)
        if b == 0x7D:  # '}'
            reader.seek(offset + 1)
            return Token(TokenType.DELIMITER, "}", view[offset : offset + 1], offset)
        if b == 0x29:  # stray ')'
            reader.seek(offset + 1)
            return Token(TokenType.DELIMITER, ")", view[offset : offset + 1], offset)

        # 5. Name: /Name
        if b == 0x2F:  # '/'
            return self._scan_name()

        # 6. Numeric or Keyword / Identifier
        return self._scan_number_or_keyword()

    def scan_stream_bounds(self, length_hint: Optional[int] = None) -> memoryview:
        """Locate stream payload boundaries after 'stream' keyword with zero allocations.

        Returns a read-only memoryview slice pointing directly into the backing buffer.
        """
        self._peeked = None
        reader = self._reader
        view = reader.view
        length = reader.length
        pos = reader.pos

        # PDF 32000-1 §7.3.8.1: keyword 'stream' shall be followed by CRLF or LF
        # Tolerate optional horizontal whitespace between 'stream' and EOL
        while pos < length and (view[pos] == 0x20 or view[pos] == 0x09):
            pos += 1
        if pos < length:
            first_eol = view[pos]
            if first_eol == 0x0D:  # CR
                pos += 1
                if pos < length and view[pos] == 0x0A:  # CRLF
                    pos += 1
            elif first_eol == 0x0A:  # LF
                pos += 1

        start_stream_pos = pos
        endstream_len = len(_ENDSTREAM_BYTES)
        ws_tbl = PDF_WS_TABLE

        # Fast path: validate explicit integer /Length directly on backing memoryview
        if length_hint is not None and length_hint >= 0 and start_stream_pos + length_hint <= length:
            check_pos = start_stream_pos + length_hint
            while check_pos < length and ws_tbl[view[check_pos]]:
                check_pos += 1
            if reader.match_at(check_pos, _ENDSTREAM_BYTES):
                reader.seek(check_pos + endstream_len)
                return view[start_stream_pos : start_stream_pos + length_hint]

        # Fallback: zero-copy search forward for 'endstream'
        reader.seek(start_stream_pos)
        end_idx = reader.find(_ENDSTREAM_BYTES, start=start_stream_pos)
        if end_idx == -1:
            if not self._lenient:
                raise PDFSyntaxError(
                    f"Missing 'endstream' keyword for stream starting at offset {start_stream_pos}",
                    offset=start_stream_pos,
                )
            if (
                length_hint is not None
                and length_hint >= 0
                and start_stream_pos + length_hint <= length
            ):
                stream_end = start_stream_pos + length_hint
                reader.seek(stream_end)
                return view[start_stream_pos:stream_end]
            endobj_idx = reader.find(_ENDOBJ_BYTES, start=start_stream_pos)
            fallback_end = endobj_idx if endobj_idx != -1 else length
            stream_end = fallback_end
            if stream_end > start_stream_pos:
                last_byte = reader.byte_at(stream_end - 1)
                if last_byte == 0x0A:
                    stream_end -= 1
                    if stream_end > start_stream_pos and reader.byte_at(stream_end - 1) == 0x0D:
                        stream_end -= 1
                elif last_byte == 0x0D:
                    stream_end -= 1
            reader.seek(fallback_end)
            return view[start_stream_pos:stream_end]

        # Trim trailing CR/LF immediately preceding 'endstream' without allocating
        stream_end = end_idx
        if stream_end > start_stream_pos:
            last_byte = reader.byte_at(stream_end - 1)
            if last_byte == 0x0A:
                stream_end -= 1
                if stream_end > start_stream_pos and reader.byte_at(stream_end - 1) == 0x0D:
                    stream_end -= 1
            elif last_byte == 0x0D:
                stream_end -= 1

        reader.seek(end_idx + endstream_len)
        return view[start_stream_pos:stream_end]

    def _scan_literal_string(self) -> Token:
        """Scan a literal string enclosed in parentheses: (Text with (nested) parens)."""
        reader = self._reader
        view = reader.view
        length = reader.length
        start_offset = reader.pos
        pos = start_offset + 1  # Skip initial '('
        depth = 1
        out: Optional[bytearray] = None
        first_boundary_close: Optional[Tuple[int, int]] = None

        while pos < length:
            b = view[pos]

            if b == 0x28:  # '('
                depth += 1
                if out is not None:
                    out.append(b)
                pos += 1
            elif b == 0x29:  # ')'
                depth -= 1
                pos += 1
                if depth == 0:
                    if self._lenient and _has_unmatched_close_paren_on_line(
                        view, pos, length
                    ):
                        depth = 1
                        if out is not None:
                            out.append(b)
                        continue
                    reader.seek(pos)
                    raw_view = view[start_offset:pos]
                    if out is None:
                        # Zero-copy fast path: no backslash escapes present
                        return Token(
                            TokenType.STRING,
                            view[start_offset + 1 : pos - 1],
                            raw_view,
                            start_offset,
                        )
                    return Token(TokenType.STRING, bytes(out), raw_view, start_offset)
                if (
                    self._lenient
                    and depth == 1
                    and first_boundary_close is None
                    and _is_boundary_after_string(view, pos, length)
                ):
                    snap_len = len(out) if out is not None else -1
                    first_boundary_close = (pos, snap_len)
                if out is not None:
                    out.append(b)
            elif b == 0x5C:  # '\' escape sequence
                if out is None:
                    out = bytearray(view[start_offset + 1 : pos])
                pos += 1
                if pos >= length:
                    break
                esc = view[pos]
                pos += 1
                if esc == 0x6E:  # \n
                    out.append(0x0A)
                elif esc == 0x72:  # \r
                    out.append(0x0D)
                elif esc == 0x74:  # \t
                    out.append(0x09)
                elif esc == 0x62:  # \b
                    out.append(0x08)
                elif esc == 0x66:  # \f
                    out.append(0x0C)
                elif esc == 0x28:  # \(
                    out.append(0x28)
                elif esc == 0x29:  # \)
                    out.append(0x29)
                elif esc == 0x5C:  # \\
                    out.append(0x5C)
                elif 0x30 <= esc <= 0x37:  # Octal escape \ddd (1 to 3 digits)
                    octal_val = esc - 0x30
                    for _ in range(2):
                        if pos < length:
                            nxt = view[pos]
                            if 0x30 <= nxt <= 0x37:
                                octal_val = (octal_val << 3) | (nxt - 0x30)
                                pos += 1
                            else:
                                break
                    out.append(octal_val & 0xFF)
                elif esc == 0x0A or esc == 0x0D:  # Line continuation
                    if esc == 0x0D and pos < length and view[pos] == 0x0A:
                        pos += 1
                    continue
                else:
                    out.append(esc)
            else:
                if out is not None:
                    out.append(b)
                pos += 1

        if self._lenient:
            if first_boundary_close is not None:
                bc_pos, bc_out_len = first_boundary_close
                reader.seek(bc_pos)
                raw_view = view[start_offset:bc_pos]
                if out is None:
                    return Token(
                        TokenType.STRING,
                        view[start_offset + 1 : bc_pos - 1],
                        raw_view,
                        start_offset,
                    )
                return Token(
                    TokenType.STRING,
                    bytes(out[:bc_out_len]),
                    raw_view,
                    start_offset,
                )
            reader.seek(pos)
            raw_view = view[start_offset:pos]
            if out is None:
                return Token(
                    TokenType.STRING,
                    view[start_offset + 1 : pos],
                    raw_view,
                    start_offset,
                )
            return Token(TokenType.STRING, bytes(out), raw_view, start_offset)

        reader.seek(pos)
        raise PDFSyntaxError(
            f"Unterminated literal string starting at offset {start_offset}",
            offset=start_offset,
        )

    def _scan_hex_string(self) -> Token:
        """Scan a hexadecimal string enclosed in <...>: <48656C6C6F>."""
        reader = self._reader
        view = reader.view
        length = reader.length
        start_offset = reader.pos
        pos = start_offset + 1  # Skip initial '<'
        hex_tbl = _HEX_TABLE
        ws_tbl = PDF_WS_TABLE
        hex_buf: Optional[bytearray] = None

        while pos < length:
            b = view[pos]
            if b == 0x3E:  # '>'
                end_hex = pos
                pos += 1
                reader.seek(pos)
                raw_view = view[start_offset:pos]
                if hex_buf is None:
                    hex_view = view[start_offset + 1 : end_hex]
                    if len(hex_view) % 2 == 0:
                        try:
                            decoded = binascii.unhexlify(hex_view)
                        except (binascii.Error, ValueError) as err:
                            raise PDFSyntaxError(
                                f"Malformed hex string at offset {start_offset}: {err}",
                                offset=start_offset,
                            ) from err
                        return Token(TokenType.HEX_STRING, decoded, raw_view, start_offset)
                    hex_buf = bytearray(hex_view)
                if len(hex_buf) % 2 != 0:
                    hex_buf.append(0x30)  # Pad trailing nibble with '0'
                try:
                    decoded = binascii.unhexlify(hex_buf)
                except (binascii.Error, ValueError) as err:
                    raise PDFSyntaxError(
                        f"Malformed hex string at offset {start_offset}: {err}",
                        offset=start_offset,
                    ) from err
                return Token(TokenType.HEX_STRING, decoded, raw_view, start_offset)
            if ws_tbl[b]:
                if hex_buf is None:
                    hex_buf = bytearray(view[start_offset + 1 : pos])
                pos += 1
                continue
            if hex_tbl[b]:
                if hex_buf is not None:
                    hex_buf.append(b)
                pos += 1
                continue
            if self._lenient:
                if hex_buf is None:
                    hex_buf = bytearray(view[start_offset + 1 : pos])
                pos += 1
                continue
            reader.seek(pos + 1)
            raise PDFSyntaxError(
                f"Invalid character in hex string at offset {pos}: {chr(b)!r}",
                offset=pos,
            )

        if self._lenient:
            reader.seek(pos)
            raw_view = view[start_offset:pos]
            if hex_buf is None:
                hex_buf = bytearray(view[start_offset + 1 : pos])
            if len(hex_buf) % 2 != 0:
                hex_buf.append(0x30)
            decoded = binascii.unhexlify(hex_buf) if hex_buf else b""
            return Token(TokenType.HEX_STRING, decoded, raw_view, start_offset)

        reader.seek(pos)
        raise PDFSyntaxError(
            f"Unterminated hex string starting at offset {start_offset}",
            offset=start_offset,
        )

    def _scan_name(self) -> Token:
        """Scan a PDF Name token: /Name#20With#20Spaces."""
        reader = self._reader
        view = reader.view
        length = reader.length
        start_offset = reader.pos
        pos = start_offset + 1  # Skip initial '/'
        stop_tbl = PDF_STOP_TABLE
        name_buf: Optional[bytearray] = None

        while pos < length:
            b = view[pos]
            if stop_tbl[b]:
                break
            if b == 0x23:  # '#' hex escape per PDF 1.2+
                if name_buf is None:
                    name_buf = bytearray(view[start_offset + 1 : pos])
                if pos + 2 >= length:
                    name_buf.append(b)
                    pos += 1
                    break
                h1 = view[pos + 1]
                h2 = view[pos + 2]
                v1 = _hex_digit_value(h1)
                v2 = _hex_digit_value(h2)
                if v1 >= 0 and v2 >= 0:
                    name_buf.append((v1 << 4) | v2)
                    pos += 3
                else:
                    name_buf.append(b)
                    name_buf.append(h1)
                    name_buf.append(h2)
                    pos += 3
            else:
                if name_buf is not None:
                    name_buf.append(b)
                pos += 1

        reader.seek(pos)
        raw_view = view[start_offset:pos]

        if name_buf is None:
            name_view = view[start_offset + 1 : pos]
            cached = _NAME_CACHE.get(name_view)
            if cached is not None:
                return Token(TokenType.NAME, cached, raw_view, start_offset)
            try:
                name_str = codecs.utf_8_decode(name_view)[0]
            except UnicodeDecodeError:
                name_str = codecs.latin_1_decode(name_view)[0]
            if len(_NAME_CACHE) < _NAME_CACHE_LIMIT and len(name_view) <= _NAME_CACHE_MAX_LEN:
                # Copy key bytes so cache never pins a large backing PDF buffer
                _NAME_CACHE[bytes(name_view)] = sys.intern(name_str)
            return Token(TokenType.NAME, name_str, raw_view, start_offset)

        try:
            name_str = name_buf.decode("utf-8")
        except UnicodeDecodeError:
            name_str = name_buf.decode("latin-1")
        return Token(TokenType.NAME, name_str, raw_view, start_offset)

    def _scan_number_or_keyword(self) -> Token:
        """Scan numeric literal or keyword token directly over memoryview."""
        reader = self._reader
        view = reader.view
        length = reader.length
        start_offset = reader.pos
        pos = start_offset
        stop_tbl = PDF_STOP_TABLE

        while pos < length and not stop_tbl[view[pos]]:
            pos += 1

        reader.seek(pos)
        tok_view = view[start_offset:pos]

        # 1. Precomputed keywords, booleans, null, and operators (zero allocation)
        kw_entry = _KEYWORD_MAP.get(tok_view)
        if kw_entry is not None:
            tok_type, tok_val = kw_entry
            return Token(tok_type, tok_val, tok_view, start_offset)

        # 2. Numeric parsing directly from bytes (zero str/bytes allocation)
        tok_len = pos - start_offset
        if tok_len > 0:
            first_b = tok_view[0]
            idx = 0
            neg = False
            if first_b == 0x2D:  # '-'
                neg = True
                idx = 1
            elif first_b == 0x2B:  # '+'
                idx = 1

            if idx < tok_len:
                has_dot = False
                has_exp = False
                has_digit = False
                has_exp_digit = False
                expect_exp_sign = False
                is_num = True
                int_val = 0
                for j in range(idx, tok_len):
                    ch = tok_view[j]
                    if expect_exp_sign:
                        expect_exp_sign = False
                        if ch == 0x2D or ch == 0x2B:  # '-' or '+'
                            continue
                    if 0x30 <= ch <= 0x39:
                        if has_exp:
                            has_exp_digit = True
                        else:
                            has_digit = True
                            if not has_dot:
                                int_val = int_val * 10 + (ch - 0x30)
                    elif ch == 0x2E and not has_dot and not has_exp:  # '.'
                        has_dot = True
                    elif (ch == 0x65 or ch == 0x45) and not has_exp and has_digit:  # 'e'/'E'
                        has_exp = True
                        expect_exp_sign = True
                    else:
                        is_num = False
                        break

                if is_num and has_digit and (not has_exp or has_exp_digit):
                    if not has_dot and not has_exp:
                        return Token(
                            TokenType.NUMBER,
                            -int_val if neg else int_val,
                            tok_view,
                            start_offset,
                        )
                    try:
                        fval = float(tok_view)
                        if math.isfinite(fval):
                            return Token(
                                TokenType.NUMBER,
                                fval,
                                tok_view,
                                start_offset,
                            )
                    except ValueError:
                        pass

        # 3. Uncached keyword / operator identifier
        text = codecs.latin_1_decode(tok_view)[0]
        return Token(TokenType.KEYWORD, text, tok_view, start_offset)


def _hex_digit_value(b: int) -> int:
    if 0x30 <= b <= 0x39:
        return b - 0x30
    if 0x41 <= b <= 0x46:
        return b - 0x37
    if 0x61 <= b <= 0x66:
        return b - 0x57
    return -1
