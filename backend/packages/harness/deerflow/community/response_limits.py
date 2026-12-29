"""Bounded text responses shared by synchronous and asynchronous web readers."""

import re
import zlib

import httpx

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
RESPONSE_CHUNK_BYTES = 64 * 1024
ACCEPT_ENCODING = "gzip, deflate"


class ResponseTooLarge(ValueError):
    """The reader must reject this response without starting another download."""


def truncate_response_text(text: str, max_chars: int) -> tuple[str, bool]:
    """Keep the output cap without turning a cut URL into a new source URL."""
    if len(text) <= max_chars:
        return text, False
    prefix = text[:max_chars]
    return re.sub(r"(?:<|\]\()?https?://[^\s<>]*\Z", "", prefix), True


class _ResponseBody:
    def __init__(self, response, *, require_text):
        self.response = response
        self.body = bytearray()
        self.raw_bytes = 0
        self.prefix = bytearray()
        size = response.headers.get("content-length", "")
        try:
            declared = int(size)
        except ValueError:
            declared = 0
        if declared > MAX_RESPONSE_BYTES:
            raise ResponseTooLarge(f"Declared web response exceeds {MAX_RESPONSE_BYTES} bytes")
        media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if require_text and media_type and not (media_type.startswith("text/") or media_type in {"application/json", "application/xhtml+xml"}):
            raise ValueError("Reader requires text or HTML; binary documents need a document reader")
        self.encoding = response.headers.get("content-encoding", "identity").strip().lower()
        if self.encoding not in {"", "identity", "gzip", "deflate"}:
            raise httpx.DecodingError("Unsupported web response content encoding")
        self.decoder = zlib.decompressobj(zlib.MAX_WBITS | 16) if self.encoding == "gzip" else None

    def append(self, data):
        self.raw_bytes += len(data)
        if self.raw_bytes > MAX_RESPONSE_BYTES:
            raise ResponseTooLarge(f"Transferred web response exceeds {MAX_RESPONSE_BYTES} bytes")
        if self.encoding == "deflate" and self.decoder is None:
            self.prefix.extend(data)
            if len(self.prefix) < 2:
                return
            # HTTP deflate may contain a zlib wrapper or a raw deflate stream.
            wrapped = self.prefix[0] & 15 == 8 and int.from_bytes(self.prefix[:2], "big") % 31 == 0
            self.decoder = zlib.decompressobj(zlib.MAX_WBITS if wrapped else -zlib.MAX_WBITS)
            data = bytes(self.prefix)
            self.prefix.clear()
        remaining = MAX_RESPONSE_BYTES - len(self.body)
        if self.decoder is not None:
            try:
                data = self.decoder.decompress(data, remaining + 1)
            except zlib.error as exc:
                raise httpx.DecodingError(str(exc)) from exc
            if self.decoder.unconsumed_tail:
                raise ResponseTooLarge(f"Decoded web response exceeds {MAX_RESPONSE_BYTES} bytes")
            if self.decoder.unused_data:
                raise httpx.DecodingError("Unexpected trailing compressed web response data")
        if len(data) > remaining:
            raise ResponseTooLarge(f"Decoded web response exceeds {MAX_RESPONSE_BYTES} bytes")
        self.body.extend(data)

    def text(self):
        if self.raw_bytes and self.encoding in {"gzip", "deflate"} and (self.decoder is None or not self.decoder.eof):
            raise httpx.DecodingError("Incomplete compressed web response")
        return self.body.decode(self.response.encoding or "utf-8", errors="replace")


def read_response_text(response, *, require_text=True):
    body = _ResponseBody(response, require_text=require_text)
    for chunk in response.iter_raw(chunk_size=RESPONSE_CHUNK_BYTES):
        body.append(chunk)
    return body.text()


async def aread_response_text(response, *, require_text=True):
    body = _ResponseBody(response, require_text=require_text)
    async for chunk in response.aiter_raw(chunk_size=RESPONSE_CHUNK_BYTES):
        body.append(chunk)
    return body.text()
