"""Decode SatDump product metadata for the archive catalog."""
from __future__ import annotations

from io import BytesIO
import math
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from PIL import Image, UnidentifiedImageError

from goes_dashboard.service import parse_product


class InvalidProduct(ValueError):
    """The stored bytes could not be decoded into a supported product."""


def decoder_for(family: str | None, key: str) -> str | None:
    extension = PurePosixPath(key).suffix.lower()
    if family == "emwin-text" and extension in {".txt", ".text"}:
        return "emwin"
    if family in {"goes-imagery", "emwin-graphic"} and extension in {".png", ".jpg", ".jpeg", ".gif"}:
        return "imagery"
    if family == "metadata" and extension == ".cbor":
        return "satdump-cbor"
    return None


def decode_fields(decoder: str, key: str, data: bytes, airports=None) -> dict:
    if decoder == "emwin":
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            product_path = root / PurePosixPath(key).name
            product_path.write_bytes(data)
            try:
                parsed = parse_product(product_path, airports, root)
            except (ValueError, UnicodeError) as exc:
                raise InvalidProduct("Invalid EMWIN filename or bulletin") from exc
        if parsed is None:
            raise InvalidProduct("EMWIN parser returned no product")
        return {
            "title": parsed.title, "summary": parsed.summary, "product_type": parsed.product_type,
            "awips_id": parsed.awips_id, "station_codes": list(parsed.station_codes),
            "detail_sections": [{"label": label, "value": value} for label, value in parsed.detail_sections],
            "related_reports": [{"code": code, "summary": summary, "plain": plain}
                                for code, summary, plain in parsed.related_reports],
        }
    if decoder == "imagery":
        try:
            with Image.open(BytesIO(data)) as image:
                fields = {"format": image.format, "width": image.width, "height": image.height, "mode": image.mode}
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
            raise InvalidProduct("Invalid or oversized image") from exc
        return {"title": PurePosixPath(key).name, "product_type": "Satellite imagery", "metadata": fields,
                "summary": f"{fields['format']} image, {fields['width']} × {fields['height']} pixels"}
    if decoder == "satdump-cbor":
        return decode_cbor(data)
    raise ValueError(f"Unknown decoder: {decoder}")


def decode_cbor(data: bytes) -> dict:
    import cbor2

    try:
        decoded = cbor2.loads(data, max_depth=32, allow_duplicate_keys=False, strict_hashable_types=True)
    except cbor2.CBORDecodeError as exc:
        raise InvalidProduct("Invalid SatDump CBOR metadata") from exc
    if not isinstance(decoded, dict):
        raise InvalidProduct("Expected a SatDump CBOR map")
    fields = {}
    for name in ("bit_depth", "instrument", "product_source", "product_timestamp", "type", "has_timestamps"):
        value = decoded.get(name)
        if isinstance(value, (str, bool, int)) or (isinstance(value, float) and math.isfinite(value)):
            fields[name] = value
    images = decoded.get("images")
    if isinstance(images, list):
        fields["image_count"] = len(images)
        fields["bands"] = [item["name"] for item in images[:256]
                           if isinstance(item, dict) and isinstance(item.get("name"), str)]
    source = str(fields.get("product_source") or "SatDump")
    instrument = str(fields.get("instrument") or "").upper()
    title = " ".join(part for part in (source, instrument, "metadata") if part)
    bands = fields.get("bands", [])
    return {"title": title, "product_type": "SatDump metadata", "metadata": fields,
            "summary": f"Bands: {', '.join(bands)}" if bands else title}
