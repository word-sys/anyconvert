"""PDF object parser and AST definitions.

Parses tokenized streams into strictly typed PDF object models:
- Primitive scalars: PDFBool, PDFNumber, PDFString, PDFHexString, PDFName, PDFNull.
- Containers: PDFArray, PDFDict.
- References and Streams: PDFIndirectRef, PDFStream, PDFIndirectObject.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Union

from anyconvert.common.reader import ByteReader
from anyconvert.exceptions import PDFSyntaxError
from anyconvert.pdf.lexer import PDFLexer, Token, TokenType


# =====================================================================
# PDF AST Object Models
# =====================================================================


@dataclass(frozen=True, slots=True)
class PDFNull:
    """Represents a PDF null object."""

    def __repr__(self) -> str:
        return "PDFNull()"


@dataclass(frozen=True, slots=True)
class PDFName:
    """Represents a PDF Name object (/Name)."""

    name: str

    def __str__(self) -> str:
        return f"/{self.name}"

    def __repr__(self) -> str:
        return f"PDFName({self.name!r})"

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, PDFName):
            return self.name == other.name
        if isinstance(other, str):
            clean = other[1:] if other.startswith("/") else other
            return self.name == clean
        return False

    def __hash__(self) -> int:
        return hash(self.name)


@dataclass(frozen=True, slots=True)
class PDFString:
    """Represents a PDF literal string (...)."""

    value: Union[bytes, memoryview]

    def as_bytes(self) -> bytes:
        """Return the raw byte content of the string."""
        if isinstance(self.value, bytes):
            return self.value
        if isinstance(self.value, memoryview):
            return bytes(self.value)
        return str(self.value).encode("latin-1")

    def as_text(self) -> str:
        """Decode literal string to text handling BOM and PDFDocEncoding / UTF-16."""
        val = self.as_bytes()
        if val.startswith(b"\xfe\xff"):
            return val[2:].decode("utf-16-be", errors="replace")
        elif val.startswith(b"\xff\xfe"):
            return val[2:].decode("utf-16-le", errors="replace")
        elif val.startswith(b"\xef\xbb\xbf"):
            return val[3:].decode("utf-8", errors="replace")
        return val.decode("latin-1", errors="replace")

    def __repr__(self) -> str:
        return f"PDFString({self.value!r})"


@dataclass(frozen=True, slots=True)
class PDFHexString:
    """Represents a PDF hexadecimal string <...>."""

    value: bytes

    def as_bytes(self) -> bytes:
        """Return the decoded byte content of the hexadecimal string."""
        if isinstance(self.value, bytes):
            return self.value
        if isinstance(self.value, memoryview):
            return bytes(self.value)
        return str(self.value).encode("latin-1")

    def as_text(self) -> str:
        """Decode hex string to text handling BOM and encodings."""
        val = self.as_bytes()
        if val.startswith(b"\xfe\xff"):
            return val[2:].decode("utf-16-be", errors="replace")
        elif val.startswith(b"\xff\xfe"):
            return val[2:].decode("utf-16-le", errors="replace")
        elif val.startswith(b"\xef\xbb\xbf"):
            return val[3:].decode("utf-8", errors="replace")
        return val.decode("latin-1", errors="replace")

    def __repr__(self) -> str:
        return f"PDFHexString({self.value!r})"


@dataclass(frozen=True, slots=True)
class PDFIndirectRef:
    """Represents an indirect reference to an object (X Y R)."""

    obj_id: int
    generation: int

    def __repr__(self) -> str:
        return f"PDFIndirectRef({self.obj_id} {self.generation} R)"


class PDFArray(List[Any]):
    """Represents a PDF array [...]."""

    def __repr__(self) -> str:
        return f"PDFArray({super().__repr__()})"


class PDFDict(Dict[str, Any]):
    """Represents a PDF dictionary <<...>>.

    Allows accessing keys with or without leading '/' and with PDFName instances.
    """

    @staticmethod
    def _normalize_key(key: Union[str, PDFName]) -> str:
        if isinstance(key, PDFName):
            return key.name
        if isinstance(key, str):
            return key[1:] if key.startswith("/") else key
        raise TypeError(f"Invalid dictionary key type: {type(key).__name__}")

    def __getitem__(self, key: Union[str, PDFName]) -> Any:
        return super().__getitem__(self._normalize_key(key))

    def __setitem__(self, key: Union[str, PDFName], value: Any) -> None:
        super().__setitem__(self._normalize_key(key), value)

    def __contains__(self, key: object) -> bool:
        if isinstance(key, (str, PDFName)):
            return super().__contains__(self._normalize_key(key))
        return False

    def get(self, key: Union[str, PDFName], default: Any = None) -> Any:
        return super().get(self._normalize_key(key), default)

    def __repr__(self) -> str:
        inner = ", ".join(f"/{k}: {v!r}" for k, v in self.items())
        return f"PDFDict({{{inner}}})"


@dataclass(slots=True)
class PDFStream:
    """Represents a PDF stream object containing a dictionary and raw payload.

    Raw compressed bytes are kept as a zero-copy memoryview slice and only
    decompressed on demand via ``decode()``.

    Attributes:
        dict: The stream dictionary containing metadata (Length, Filter, etc.).
        data: Zero-copy memoryview of the raw compressed stream payload.
    """

    dict: PDFDict
    data: memoryview
    _decoded_cache: Optional[bytes] = field(default=None, init=False, repr=False, compare=False)
    _decode_count: int = field(default=0, init=False, repr=False, compare=False)

    @property
    def raw_length(self) -> int:
        """Length in bytes of the raw (compressed) stream payload."""
        return len(self.data)

    @property
    def is_decoded(self) -> bool:
        """Return True if a decoded payload is currently cached on this stream."""
        return self._decoded_cache is not None

    @property
    def decode_count(self) -> int:
        """Number of times this stream payload has been decompressed."""
        return self._decode_count

    def get_raw_view(self) -> memoryview:
        """Return raw stream content as a zero-copy memoryview."""
        return self.data

    def get_raw_bytes(self) -> bytes:
        """Return stream content as bytes."""
        return bytes(self.data)

    def decode(
        self,
        *,
        resolver: Any = None,
        decrypt_fn: Optional[Callable[[bytes], bytes]] = None,
        cache: bool = False,
        lenient: bool = True,
    ) -> bytes:
        """Lazily decrypt and decompress this stream payload on demand.

        Args:
            resolver: Optional XRefResolver for dereferencing indirect /Filter or /DecodeParms.
            decrypt_fn: Optional callable decrypting raw stream bytes before decompression.
            cache: When True, retain decoded bytes in ``_decoded_cache`` for reuse.

        Returns:
            Decompressed stream bytes.
        """
        if cache and self._decoded_cache is not None:
            return self._decoded_cache

        raw = self.get_raw_bytes()
        if decrypt_fn is not None:
            raw = decrypt_fn(raw)

        filter_val: Any = self.dict.get("Filter")
        parms_val: Any = self.dict.get("DecodeParms")
        if resolver is not None:
            if filter_val is not None:
                filter_val = resolver.dereference(filter_val)
            if parms_val is not None:
                parms_val = resolver.dereference(parms_val)

        from anyconvert.pdf.filters import decode_stream

        decoded = decode_stream(raw, filter_val, parms_val, lenient=lenient)
        self._decode_count += 1
        if cache:
            self._decoded_cache = decoded
        return decoded

    def release_decoded_cache(self) -> None:
        """Release any cached decoded bytes to reclaim memory."""
        self._decoded_cache = None


@dataclass
class PDFIndirectObject:
    """Represents an indirect object definition (X Y obj ... endobj)."""

    obj_id: int
    generation: int
    value: Any


PDFObject = Union[
    bool,
    int,
    float,
    str,
    PDFNull,
    PDFName,
    PDFString,
    PDFHexString,
    PDFArray,
    PDFDict,
    PDFIndirectRef,
    PDFStream,
    PDFIndirectObject,
]


# =====================================================================
# PDF Object Parser
# =====================================================================


MAX_PARSE_DEPTH: int = 128


class PDFParser:
    """Recursive-descent parser for PDF objects."""

    __slots__ = ("_lexer", "_lenient", "_depth")

    def __init__(
        self,
        lexer: PDFLexer | ByteReader | bytes | bytearray | memoryview,
        *,
        lenient: Optional[bool] = None,
    ) -> None:
        """Initialize parser with lexer or byte source."""
        if isinstance(lexer, PDFLexer):
            self._lexer: PDFLexer = lexer
            self._lenient: bool = lexer.lenient if lenient is None else lenient
        else:
            eff_lenient = True if lenient is None else lenient
            self._lexer = PDFLexer(lexer, lenient=eff_lenient)
            self._lenient = eff_lenient
        self._depth: int = 0

    @property
    def lexer(self) -> PDFLexer:
        """Underlying PDFLexer instance."""
        return self._lexer

    def parse_object(self) -> Optional[PDFObject]:
        """Parse and return the next top-level or nested PDF object.

        Returns:
            Optional[PDFObject]: Parsed object, or None if EOF.
        """
        while True:
            tok = self._lexer.peek_token()
            if tok.type == TokenType.EOF:
                return None
            if (
                self._lenient
                and tok.type == TokenType.DELIMITER
                and tok.value in ("]", ">>", ">", ")")
            ):
                self._lexer.next_token()
                continue
            break

        # 1. Null
        if tok.type == TokenType.KEYWORD and tok.value == "null":
            self._lexer.next_token()
            return PDFNull()

        # 2. Boolean
        if tok.type == TokenType.BOOLEAN:
            self._lexer.next_token()
            return bool(tok.value)

        # 3. String literal
        if tok.type == TokenType.STRING:
            self._lexer.next_token()
            return PDFString(value=tok.value)

        # 4. Hex string
        if tok.type == TokenType.HEX_STRING:
            self._lexer.next_token()
            return PDFHexString(value=tok.value)

        # 5. Name
        if tok.type == TokenType.NAME:
            self._lexer.next_token()
            return PDFName(name=tok.value)

        # 6. Array
        if tok.type == TokenType.DELIMITER and tok.value == "[":
            return self._parse_array()

        # 7. Dictionary
        if tok.type == TokenType.DELIMITER and tok.value == "<<":
            return self._parse_dict()

        # 8. Numeric, Indirect Reference, or Indirect Object Definition
        if tok.type == TokenType.NUMBER and isinstance(tok.value, int):
            return self._parse_number_or_indirect()

        # 9. Real number
        if tok.type == TokenType.NUMBER:
            self._lexer.next_token()
            return float(tok.value)

        # 10. Keyword or operator token
        if tok.type == TokenType.KEYWORD:
            self._lexer.next_token()
            return str(tok.value)

        # 11. Tolerate brace tokens
        if tok.type == TokenType.DELIMITER and tok.value in ("{", "}"):
            self._lexer.next_token()
            return str(tok.value)

        raise PDFSyntaxError(
            f"Unexpected token {tok} at offset {tok.offset}",
            offset=tok.offset,
        )

    def _parse_array(self) -> PDFArray:
        """Parse an array enclosed in '[' ... ']'."""
        start_tok = self._lexer.next_token()
        assert start_tok.value == "["
        if self._depth >= MAX_PARSE_DEPTH:
            raise PDFSyntaxError(
                "Maximum PDF object nesting depth exceeded",
                offset=start_tok.offset,
            )

        self._depth += 1
        try:
            arr = PDFArray()
            while True:
                tok = self._lexer.peek_token()
                if tok.type == TokenType.EOF:
                    if self._lenient:
                        break
                    raise PDFSyntaxError(
                        f"Unterminated array starting at offset {start_tok.offset}",
                        offset=start_tok.offset,
                    )
                if tok.type == TokenType.DELIMITER and tok.value == "]":
                    self._lexer.next_token()  # Consume ']'
                    break
                if self._lenient and (
                    (tok.type == TokenType.DELIMITER and tok.value in (">>", ">"))
                    or (
                        tok.type == TokenType.KEYWORD
                        and tok.value in ("endobj", "stream", "endstream")
                    )
                ):
                    break

                obj = self.parse_object()
                if obj is not None:
                    arr.append(obj)

            return arr
        finally:
            self._depth -= 1

    def _parse_dict(self) -> PDFDict:
        """Parse a dictionary enclosed in '<<' ... '>>'."""
        start_tok = self._lexer.next_token()
        assert start_tok.value == "<<"
        if self._depth >= MAX_PARSE_DEPTH:
            raise PDFSyntaxError(
                "Maximum PDF object nesting depth exceeded",
                offset=start_tok.offset,
            )

        self._depth += 1
        try:
            d = PDFDict()
            while True:
                tok = self._lexer.peek_token()
                if tok.type == TokenType.EOF:
                    if self._lenient:
                        break
                    raise PDFSyntaxError(
                        f"Unterminated dictionary starting at offset {start_tok.offset}",
                        offset=start_tok.offset,
                    )
                if tok.type == TokenType.DELIMITER and tok.value == ">>":
                    self._lexer.next_token()  # Consume '>>'
                    break
                if self._lenient:
                    if tok.type == TokenType.DELIMITER and tok.value == ">":
                        self._lexer.next_token()  # Tolerate single '>' closing dict
                        break
                    if (
                        tok.type == TokenType.DELIMITER and tok.value == "]"
                    ) or (
                        tok.type == TokenType.KEYWORD
                        and tok.value in ("endobj", "stream", "endstream")
                    ):
                        break

                # Dictionary keys must be Names
                if tok.type != TokenType.NAME:
                    if self._lenient:
                        self._lexer.next_token()  # Skip malformed non-Name key token
                        continue
                    raise PDFSyntaxError(
                        f"Expected Name token for dictionary key at offset {tok.offset}, got {tok}",
                        offset=tok.offset,
                    )

                key_tok = self._lexer.next_token()
                key = key_tok.value

                if self._lenient:
                    val_tok = self._lexer.peek_token()
                    if (
                        val_tok.type == TokenType.EOF
                        or (
                            val_tok.type == TokenType.DELIMITER
                            and val_tok.value in (">>", ">", "]")
                        )
                        or (
                            val_tok.type == TokenType.KEYWORD
                            and val_tok.value in ("endobj", "stream", "endstream")
                        )
                    ):
                        d[key] = PDFNull()
                        break

                val = self.parse_object()
                if val is None:
                    if self._lenient:
                        d[key] = PDFNull()
                        break
                    raise PDFSyntaxError(
                        f"Missing value for dictionary key /{key} at offset {key_tok.offset}",
                        offset=key_tok.offset,
                    )
                d[key] = val

            return d
        finally:
            self._depth -= 1

    def _parse_number_or_indirect(self) -> PDFObject:
        """Disambiguate between single integer, indirect reference (X Y R), and indirect object (X Y obj)."""
        first_tok = self._lexer.next_token()
        first_val = first_tok.value
        assert isinstance(first_val, int)

        second_tok = self._lexer.peek_token()
        if second_tok.type == TokenType.NUMBER and isinstance(second_tok.value, int):
            # Inspect third token by temporarily consuming second token
            self._lexer.next_token()
            third_tok = self._lexer.peek_token()

            if third_tok.type == TokenType.KEYWORD and third_tok.value == "R":
                self._lexer.next_token()  # Consume 'R'
                return PDFIndirectRef(obj_id=first_val, generation=second_tok.value)

            if third_tok.type == TokenType.KEYWORD and third_tok.value == "obj":
                self._lexer.next_token()  # Consume 'obj'
                return self._parse_indirect_object_body(first_val, second_tok.value)

            # Not an indirect ref or obj: push second token back into lexer peek cache
            # Since lexer peek cache holds 1 token, we create a compound reader position restoration
            # Restore reader to position right after first_tok
            self._lexer.reader.seek(first_tok.offset + len(first_tok.raw_bytes))
            self._lexer._peeked = None
            return first_val

        return first_val

    def _parse_indirect_object_body(self, obj_id: int, generation: int) -> PDFIndirectObject:
        """Parse the payload of an indirect object definition X Y obj ... endobj."""
        inner_obj = self.parse_object()

        # Consume stray trailing closing delimiters before stream/endobj in lenient mode
        if self._lenient:
            while True:
                nxt = self._lexer.peek_token()
                if nxt.type == TokenType.DELIMITER and nxt.value in (">>", ">", "]", ")"):
                    self._lexer.next_token()
                else:
                    break

        # Check if this object is a stream: dict followed by keyword 'stream'
        if isinstance(inner_obj, PDFDict):
            nxt = self._lexer.peek_token()
            if nxt.type == TokenType.KEYWORD and nxt.value == "stream":
                inner_obj = self._parse_stream(inner_obj)

        # Consume optional 'endobj' keyword
        end_tok = self._lexer.peek_token()
        if end_tok.type == TokenType.KEYWORD and end_tok.value == "endobj":
            self._lexer.next_token()

        return PDFIndirectObject(obj_id=obj_id, generation=generation, value=inner_obj)

    def _parse_stream(self, stream_dict: PDFDict) -> PDFStream:
        """Parse stream content following 'stream' keyword up to 'endstream'."""
        stream_tok = self._lexer.next_token()
        assert stream_tok.value == "stream"

        length_val = stream_dict.get("Length")
        hint = length_val if isinstance(length_val, int) else None
        stream_bytes = self._lexer.scan_stream_bounds(length_hint=hint)
        return PDFStream(dict=stream_dict, data=stream_bytes)
