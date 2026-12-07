"""Downloads mit echter Größengrenze."""
import aiohttp

CHUNK_BYTES = 64 * 1024


async def read_limited(resp: aiohttp.ClientResponse, max_bytes: int) -> bytes | None:
    """Antwort stückweise lesen — None, sobald sie größer als max_bytes wird.

    Nicht resp.read(): Ohne Content-Length (oder mit falscher Angabe) läge sonst erst die ganze Antwort
    im Speicher, bevor die Größe geprüft werden kann. Nicht resp.content.read(n): Das liefert nur, was
    gerade im Puffer liegt (bei großen Bildern ein abgeschnittenes)."""
    if (resp.content_length or 0) > max_bytes:
        return None
    data = bytearray()
    async for chunk in resp.content.iter_chunked(CHUNK_BYTES):
        data += chunk
        if len(data) > max_bytes:
            return None
    return bytes(data)
