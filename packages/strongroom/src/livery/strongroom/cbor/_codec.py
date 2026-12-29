"""The deterministic encoder and the strict decoder.

RFC 8949's core deterministic encoding requirements, over the subset the
spec page names: integers to 64 bits, byte strings, text strings,
arrays, maps with text-string keys, `true`, `false`, `null`, and
floats under the IETF deterministic rules. Every value has one
encoding, and the decoder refuses every other encoding of it, because
a lenient decoder gives one value two byte sequences and so gives one
object two names.

Reach for [livery.strongroom.cbor.encode][] and
[livery.strongroom.cbor.decode][]; a refusal raises
[livery.strongroom.cbor.CodecError][] with the rule in its message.
"""

from __future__ import annotations

import math
import struct
from typing import Any, TypeAlias

Value: TypeAlias = (
    "bool | int | float | bytes | str | list[Any] | dict[str, Any] | None"
)
"""A value the codec encodes: the subset, nested the same way."""


class CodecError(ValueError):
    """A value with no deterministic encoding, or bytes that are not one.

    The message names the rule (quoted by refusal vectors), and `.code`
    gives the closed snake_case error variant shared with Rust.
    """

    def __init__(self, message: str, *, code: str = "invalid_cbor") -> None:
        super().__init__(message)
        self.code: str = code


# One address space's integers: an unsigned argument fits in eight
# bytes, so the range is -2**64 to 2**64 - 1 and nothing past it.
_UNSIGNED_MAX = 2**64 - 1
_NEGATIVE_MIN = -(2**64)

# The one NaN: a half-precision quiet NaN with an empty payload.
_CANONICAL_NAN = b"\xf9\x7e\x00"

# Nesting is bounded so a hostile input cannot exhaust the stack; the
# bound is generous for every format the store and the fabric hash.
MAX_DEPTH = 512
"""Containers may nest this deep and no deeper."""

_MAJOR_UNSIGNED = 0
_MAJOR_NEGATIVE = 1
_MAJOR_BYTES = 2
_MAJOR_TEXT = 3
_MAJOR_ARRAY = 4
_MAJOR_MAP = 5
_MAJOR_TAG = 6
_MAJOR_SIMPLE = 7

# Argument widths by additional information: 24 to 27 carry one, two,
# four or eight bytes; each width is legal only above the previous one.
_WIDTHS = {24: 1, 25: 2, 26: 4, 27: 8}
_FLOORS = {24: 24, 25: 1 << 8, 26: 1 << 16, 27: 1 << 32}


def encode(value: Value) -> bytes:
    """Encode *value* deterministically.

    Encoding uses an explicit stack so containers up to
    [livery.strongroom.cbor.MAX_DEPTH][] deep use constant Python call-stack
    space. Exact Python types are required: subclasses (such as `IntEnum`,
    `StrEnum`, or `OrderedDict`) and mutable buffers (`bytearray`,
    `memoryview`) are refused so two types never share one encoding.

    Args:
        value: an exact `int` within 64 bits, `float`, `bytes`, `str`, `list`,
            `dict` with exact `str` keys, `bool`, or `None`, nested at most
            [livery.strongroom.cbor.MAX_DEPTH][] deep.

    Returns:
        The one encoding of *value*.

    Raises:
        CodecError: when *value* is outside the subset: an integer past
            64 bits, a map key that is not exact text, text that is not valid
            UTF-8, a type or subclass the subset lacks, or nesting past the
            bound.
    """
    out = bytearray()
    stack: list[_EncodeFrame] = []
    current: object = value
    while True:
        # Check singletons before int: bool is an int subclass in Python.
        if current is True:
            out.append(0xF5)
        elif current is False:
            out.append(0xF4)
        elif current is None:
            out.append(0xF6)
        elif isinstance(current, int) and type(current) is int:
            if current >= 0:
                if current > _UNSIGNED_MAX:
                    raise CodecError(
                        f"integer past 64 bits: {current}", code="integer_out_of_range"
                    )
                out += _head(_MAJOR_UNSIGNED, current)
            else:
                if current < _NEGATIVE_MIN:
                    raise CodecError(
                        f"integer past 64 bits: {current}", code="integer_out_of_range"
                    )
                out += _head(_MAJOR_NEGATIVE, -1 - current)
        elif isinstance(current, float) and type(current) is float:
            out += _encode_float(current)
        elif isinstance(current, bytes) and type(current) is bytes:
            out += _head(_MAJOR_BYTES, len(current))
            out += current
        elif isinstance(current, str) and type(current) is str:
            encoded = _utf8(current)
            out += _head(_MAJOR_TEXT, len(encoded))
            out += encoded
        elif isinstance(current, list) and type(current) is list:
            if len(stack) >= MAX_DEPTH:
                raise CodecError(
                    f"nesting deeper than {MAX_DEPTH}", code="max_depth_exceeded"
                )
            out += _head(_MAJOR_ARRAY, len(current))
            if current:
                frame = _EncodeFrame(current)
                frame.index = 1
                stack.append(frame)
                current = current[0]
                continue
        elif isinstance(current, dict) and type(current) is dict:
            if len(stack) >= MAX_DEPTH:
                raise CodecError(
                    f"nesting deeper than {MAX_DEPTH}", code="max_depth_exceeded"
                )
            entries: list[tuple[bytes, Any]] = []
            for key, item in current.items():
                if type(key) is not str:
                    raise CodecError(
                        f"map key is not a text string: {key!r}",
                        code="map_key_not_text",
                    )
                encoded_key = _utf8(key)
                entries.append(
                    (_head(_MAJOR_TEXT, len(encoded_key)) + encoded_key, item)
                )
            # Bytewise over the encoded key, RFC 8949 section 4.2.1; two
            # distinct text keys never encode alike, so no duplicate exists.
            entries.sort(key=lambda entry: entry[0])
            out += _head(_MAJOR_MAP, len(entries))
            if entries:
                keys = [entry[0] for entry in entries]
                values = [entry[1] for entry in entries]
                out += keys[0]
                frame = _EncodeFrame(values, keys)
                frame.index = 1
                stack.append(frame)
                current = values[0]
                continue
        else:
            raise CodecError(
                f"no canonical form for {type(current).__name__}",
                code="unsupported_type",
            )

        while stack:
            frame = stack[-1]
            if frame.index < len(frame.items):
                idx = frame.index
                frame.index = idx + 1
                if frame.keys is not None:
                    out += frame.keys[idx]
                current = frame.items[idx]
                break
            stack.pop()
        else:
            return bytes(out)


class _EncodeFrame:
    """An open container during iterative encoding: its items and sorted map keys."""

    __slots__ = ("index", "items", "keys")

    def __init__(self, items: list[Any], keys: list[bytes] | None = None) -> None:
        self.items = items
        self.keys = keys
        self.index = 0


def _head(major: int, argument: int) -> bytes:
    if argument < 24:
        return bytes(((major << 5) | argument,))
    for info, width in _WIDTHS.items():
        if argument < 1 << (8 * width):
            return bytes(((major << 5) | info,)) + argument.to_bytes(width, "big")
    raise CodecError(
        f"integer past 64 bits: {argument}", code="integer_out_of_range"
    )  # pragma: no cover


def _utf8(text: str) -> bytes:
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise CodecError(
            f"not valid UTF-8: {error.reason}", code="invalid_utf8"
        ) from None


def _encode_float(value: float) -> bytes:
    if math.isnan(value):
        return _CANONICAL_NAN
    # The shortest of half, single and double that holds the value
    # exactly; packing carries the sign, so -0.0 stays -0.0.
    for info, code in ((25, ">e"), (26, ">f")):
        try:
            packed = struct.pack(code, value)
        except OverflowError:
            continue
        if struct.unpack(code, packed)[0] == value:
            return bytes(((_MAJOR_SIMPLE << 5) | info,)) + packed
    return bytes(((_MAJOR_SIMPLE << 5) | 27,)) + struct.pack(">d", value)


def decode(data: bytes | bytearray | memoryview[int]) -> Value:
    """Decode *data*, refusing anything that is not a deterministic encoding.

    Accepts exact `bytes` without copying, and normalizes `bytearray` or
    `memoryview` inputs (such as sliced memory-mapped views) to `bytes` before
    decoding. Byte strings inside the returned value are always plain `bytes`.

    Args:
        data: exactly one encoded item as `bytes`, `bytearray`, or
            `memoryview`.

    Returns:
        The value.

    Raises:
        CodecError: when *data* is not `bytes`, `bytearray`, or `memoryview`,
            or when the bytes are not the deterministic encoding of a value in
            the subset: a non-shortest argument, an indefinite length, a tag,
            a simple value the subset lacks, a float not in its shortest form
            or a NaN other than the canonical one, a map key that is not text,
            keys out of order or repeated, text that is not valid UTF-8,
            nesting past the bound, truncated input, or bytes after the item.
    """
    if type(data) is bytes:
        raw = data
    elif isinstance(data, (bytearray, memoryview)):
        raw = bytes(data)
    else:
        raise CodecError(
            f"cannot decode {type(data).__name__}: expected bytes",
            code="unsupported_type",
        )
    decoder = _Decoder(raw)
    value = decoder.item()
    if decoder.position != len(raw):
        raise CodecError(
            f"trailing bytes after the item at offset {decoder.position}",
            code="trailing_bytes",
        )
    return value


class _Frame:
    """A container being filled: its kind, the items so far, what is owed."""

    __slots__ = ("container", "pending", "previous", "remaining")

    def __init__(self, container: list[Any] | dict[str, Any], count: int) -> None:
        self.container = container
        self.remaining = count
        # A map frame reads its next key before its next value; the
        # encoded key is kept to enforce order and uniqueness.
        self.previous: bytes | None = None
        self.pending = ""


class _Decoder:
    # The decoder keeps its own stack instead of recursing, so the
    # nesting bound is the only limit and a hostile input never reaches
    # the interpreter's.

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.position = 0

    def take(self, count: int) -> bytes:
        end = self.position + count
        if end > len(self.data):
            raise CodecError(
                f"truncated: {count} bytes wanted at offset {self.position},"
                f" {len(self.data) - self.position} left",
                code="truncated",
            )
        chunk = self.data[self.position : end]
        self.position = end
        return chunk

    def argument(self, major: int, info: int) -> int:
        if info < 24:
            return info
        if info in _WIDTHS:
            width = _WIDTHS[info]
            argument = int.from_bytes(self.take(width), "big")
            if argument < _FLOORS[info]:
                raise CodecError(
                    f"not the shortest form: {argument} in {width} bytes at"
                    f" offset {self.position - width - 1}",
                    code="not_shortest_form",
                )
            return argument
        if info == 31 and major in (
            _MAJOR_BYTES,
            _MAJOR_TEXT,
            _MAJOR_ARRAY,
            _MAJOR_MAP,
            _MAJOR_SIMPLE,
        ):
            raise CodecError(
                f"indefinite length at offset {self.position - 1}",
                code="indefinite_length",
            )
        raise CodecError(
            f"reserved additional information {info} at offset {self.position - 1}",
            code="reserved_additional_info",
        )

    def item(self) -> Value:
        stack: list[_Frame] = []
        while True:
            head = self.take(1)[0]
            major, info = head >> 5, head & 0x1F
            value: Value
            if major == _MAJOR_SIMPLE:
                value = self.simple(info)
            else:
                argument = self.argument(major, info)
                if major == _MAJOR_UNSIGNED:
                    value = argument
                elif major == _MAJOR_NEGATIVE:
                    value = -1 - argument
                elif major == _MAJOR_BYTES:
                    value = self.take(argument)
                elif major == _MAJOR_TEXT:
                    value = self.text(argument)
                elif major == _MAJOR_TAG:
                    raise CodecError(
                        f"tag {argument}: tags are refused", code="tag_refused"
                    )
                else:
                    if len(stack) >= MAX_DEPTH:
                        raise CodecError(
                            f"nesting deeper than {MAX_DEPTH}",
                            code="max_depth_exceeded",
                        )
                    if argument:
                        frame = _Frame([] if major == _MAJOR_ARRAY else {}, argument)
                        stack.append(frame)
                        if major == _MAJOR_MAP:
                            self.key(frame)
                        continue
                    value = [] if major == _MAJOR_ARRAY else {}
            # A finished value belongs to the innermost open container;
            # a container that is thereby completed is itself a value.
            while stack:
                frame = stack[-1]
                if isinstance(frame.container, list):
                    frame.container.append(value)
                else:
                    frame.container[frame.pending] = value
                frame.remaining -= 1
                if frame.remaining:
                    if isinstance(frame.container, dict):
                        self.key(frame)
                    break
                value = stack.pop().container
            else:
                return value

    def key(self, frame: _Frame) -> None:
        start = self.position
        head = self.take(1)[0]
        major, info = head >> 5, head & 0x1F
        if major != _MAJOR_TEXT:
            raise CodecError(
                f"map key is not a text string at offset {start}",
                code="map_key_not_text",
            )
        text = self.text(self.argument(major, info))
        encoded = self.data[start : self.position]
        if frame.previous is not None:
            if encoded == frame.previous:
                raise CodecError(
                    f"duplicate map key {text!r}", code="duplicate_map_key"
                )
            if encoded < frame.previous:
                raise CodecError(
                    f"map keys are not sorted: {text!r} follows a later key",
                    code="map_keys_not_sorted",
                )
        frame.previous = encoded
        frame.pending = text

    def text(self, length: int) -> str:
        raw = self.take(length)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise CodecError(
                f"not valid UTF-8: {error.reason}", code="invalid_utf8"
            ) from None

    def simple(self, info: int) -> Value:
        if info == 20:
            return False
        if info == 21:
            return True
        if info == 22:
            return None
        if info in (25, 26, 27):
            return self.floating(info)
        if info == 31:
            raise CodecError(
                f"indefinite length at offset {self.position - 1}",
                code="indefinite_length",
            )
        if info in (28, 29, 30):
            raise CodecError(
                f"reserved additional information {info} at offset {self.position - 1}",
                code="reserved_additional_info",
            )
        if info == 24:
            number = self.take(1)[0]
            raise CodecError(
                f"simple value {number} is refused", code="simple_value_refused"
            )
        raise CodecError(f"simple value {info} is refused", code="simple_value_refused")

    def floating(self, info: int) -> float:
        width = _WIDTHS[info]
        raw = self.take(width)
        value: float = struct.unpack({25: ">e", 26: ">f", 27: ">d"}[info], raw)[0]
        if math.isnan(value):
            if bytes((0xE0 | info,)) + raw != _CANONICAL_NAN:
                raise CodecError(
                    "NaN is not the canonical NaN f97e00", code="non_canonical_nan"
                )
            return value
        if _encode_float(value)[0] != (0xE0 | info):
            raise CodecError(
                f"float is not in its shortest form: {value!r} in {width} bytes",
                code="float_not_shortest",
            )
        return value
