"""Select historical timelapse frames and schedule regular archive renders."""
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from itertools import chain
import logging
from pathlib import PurePosixPath
import re
from textwrap import wrap

from PIL import Image, ImageDraw, ImageFont

from goes_dashboard.service import parse_filename

UTC = timezone.utc
MAX_HOURS = 30 * 24
FORECAST = "new-england-forecast"
RADAR = "new-england-radar"
US_RADAR = "us-radar"
US_MAP = "us-weather-map"
JAPAN = "japan-infrared"
AFRICA = "africa-infrared"
TITLES = {FORECAST: "New England forecast", RADAR: "New England radar", US_RADAR: "U.S. radar",
          US_MAP: "U.S. surface pressure chart",
          JAPAN: "Japan and western North Pacific infrared", AFRICA: "East Africa and western Indian Ocean infrared"}
GOES_PREFIX = "IMAGES/GOES-19/"
ARCHIVE_PREFIXES = ("ARCHIVE/WARM/", "ARCHIVE/SEASONAL/")
GOES_SEQUENCES = tuple(f"{GOES_PREFIX}{scene}/abi_rgb_ABI_False_Color_map.png"
                       for scene in ("Full Disk", "Mesoscale 1", "Mesoscale 2"))
FORECAST_OFFICES = (
    ("A_FPUS51KBOX", "ZFPBOXMA", (("MAZ015", "Boston, MA"), ("CTZ002", "Hartford, CT"), ("RIZ002", "Providence, RI"))),
    ("A_FPUS51KGYX", "ZFPGYXME", (("NHZ008", "Concord, NH"), ("MEZ024", "Portland, ME"))),
    ("A_FPUS51KBTV", "ZFPBTVVT", (("VTZ005", "Burlington, VT"),)),
)
EMWIN_GRAPHICS = {RADAR: ("Z_QATA00KWBC", "RADNTHES"), US_RADAR: ("Z_QATA00KWBC", "RADREFUS"),
                  JAPAN: ("Z_EIPQ00KWBC", "GMS008JA"),
                  AFRICA: ("Z_EIIO00KWBC", "INDCIRUS")}
SCHEDULED_SEQUENCES = (RADAR, US_RADAR, US_MAP, JAPAN, AFRICA, *GOES_SEQUENCES)
logger = logging.getLogger(__name__)


def archive_product(doc_id):
    return parse_filename(PurePosixPath(doc_id.removesuffix(".zst")))


def emwin_keys(catalog, prefix, product_code, category, start, end):
    directories = ["EMWIN/", *(f"{root}EMWIN/{category}/" for root in ARCHIVE_PREFIXES)]
    for directory in directories:
        first = f"raw:{directory}{prefix}"
        for doc_id in catalog.document_ids(first, first + "\uffff"):
            try:
                product = archive_product(doc_id)
            except ValueError:
                continue
            if product and product.awips_id.upper() == product_code and start <= product.receipt_time < end:
                yield product.receipt_time, doc_id


def image_keys(catalog, sequence, start, end):
    if sequence in EMWIN_GRAPHICS:
        yield from emwin_keys(catalog, *EMWIN_GRAPHICS[sequence], "graphics", start, end)
    elif sequence == US_MAP:
        prefix = "raw:IMAGES/NWS/"
        for doc_id in catalog.document_ids(prefix + start.strftime("%Y%m%d%H%M%S"),
                                           prefix + end.strftime("%Y%m%d%H%M%S")):
            filename = doc_id.removeprefix(prefix)
            if re.fullmatch(r"\d{14}-usa_latest\.lrit\.gif", filename, re.IGNORECASE):
                try:
                    yield datetime.strptime(filename[:14], "%Y%m%d%H%M%S").replace(tzinfo=UTC), doc_id
                except ValueError:
                    continue
    else:
        sequences = (sequence,)
        if sequence.startswith(GOES_PREFIX):
            sequences += tuple(root + sequence for root in ARCHIVE_PREFIXES)
        for path in sequences:
            for _, stamp, doc_id in catalog.imagery_keys(path, int(start.timestamp() * 1000),
                                                         int(end.timestamp() * 1000)):
                yield datetime.fromtimestamp(stamp / 1000, UTC), doc_id


def sample_keys(entries, limit):
    """Choose the closest existing observation to evenly spaced times."""
    by_time = {}
    for stamp, key in entries:
        current = by_time.get(stamp)
        if current is None or (key.startswith("raw:ARCHIVE/"), key) < (current.startswith("raw:ARCHIVE/"), current):
            by_time[stamp] = key
    times = sorted(by_time)
    if len(times) <= limit:
        return [(stamp, by_time[stamp]) for stamp in times]
    interval = (times[-1] - times[0]) / (limit - 1)
    selected = {}
    for index in range(limit):
        target = times[0] + interval * index
        pos = min(bisect_right(times, target), len(times) - 1)
        stamp = min(times[pos - 1:pos + 1], key=lambda time: abs(time - target))
        selected[stamp] = by_time[stamp]
    return list(selected.items())


def forecast_keys(catalog, start, end, limit):
    offices = [sorted(emwin_keys(catalog, prefix, code, "text", start - timedelta(hours=24), end))
               for prefix, code, _ in FORECAST_OFFICES]
    timestamps = set(stamp for stamp, _ in chain.from_iterable(offices) if stamp >= start)
    office_times = [[stamp for stamp, _ in observations] for observations in offices]
    for stamp, _ in sample_keys(((stamp, "") for stamp in timestamps), limit):
        keys = []
        for observations, times in zip(offices, office_times):
            index = bisect_right(times, stamp) - 1
            if index >= 0 and stamp - times[index] <= timedelta(hours=24):
                keys.append(observations[index][1])
        yield stamp, tuple(keys)


def archive_frames(catalog, sequence, start, end, limit, source_bucket):
    if sequence == FORECAST:
        choices = list(forecast_keys(catalog, start, end, limit))
    else:
        choices = [(stamp, (key,)) for stamp, key in sample_keys(image_keys(catalog, sequence, start, end), limit)]
    keys = list(dict.fromkeys(chain.from_iterable(keys for _, keys in choices)))
    documents = catalog.get_documents(keys)
    frames = []
    for stamp, keys in choices:
        available = tuple(doc for key in keys if (doc := documents.get(key)) and doc.get("type") == "raw_product"
                          and doc.get("retention", {}).get("status") not in {"pending_delete", "deleted"}
                          and doc.get("ingest", {}).get("status") != "orphaned"
                          and doc.get("object_store", {}).get("bucket") == source_bucket
                          and key == f"raw:{doc['object_store'].get('key')}")
        if available:
            frames.append((stamp, available))
    return frames


def zone_forecasts(bulletin):
    forecasts = {}
    for block in bulletin.split("$$"):
        header = re.search(r"(?m)^([A-Z]{2}Z\d{3}[\dA-Z>\s-]*?)\d{6}-", block)
        if header is None:
            continue
        periods = re.findall(r"(?ms)^\.([A-Z][A-Z ]*?)\.{3}(.*?)(?=^\.[A-Z][A-Z ]*\.{3}|\Z)", block)
        if not periods:
            continue
        lines = [(title, " ".join(body.split())) for title, body in periods[:2]]
        prefix = ""
        for region, first, last in re.findall(r"([A-Z]{2}Z)?(\d{3})(?:>(\d{3}))?", header[1]):
            prefix = region or prefix
            for number in range(int(first), int(last or first) + 1):
                forecasts[f"{prefix}{number:03d}"] = lines
    return forecasts


def forecast_renderer(read_bulletin):
    @lru_cache(maxsize=32)
    def forecasts(doc_id):
        return zone_forecasts(read_bulletin(doc_id))

    title_font = ImageFont.load_default(size=32)
    detail_font = ImageFont.load_default(size=18)

    def render(stamp, keys):
        reports = {}
        for key in keys:
            issued = archive_product(key).receipt_time
            reports.update({zone: (issued, lines) for zone, lines in forecasts(key).items()})
        image = Image.new("RGB", (960, 960), "#e4edf5")
        draw = ImageDraw.Draw(image)
        draw.text((30, 24), "New England · NWS zone forecasts", fill="#18324c", font=title_font)
        draw.text((30, 71), stamp.strftime("Archive snapshot · %Y-%m-%d %H:%M UTC"), fill="#18324c", font=detail_font)
        for index, (zone, city) in enumerate(chain.from_iterable(zones for _, _, zones in FORECAST_OFFICES)):
            x, y = 30 + 460 * (index % 2), 115 + 276 * (index // 2)
            draw.rounded_rectangle((x, y, x + 440, y + 256), 12, fill="white")
            draw.text((x + 16, y + 12), city, fill="#18324c", font=title_font)
            if zone not in reports:
                draw.text((x + 16, y + 64), "No recent forecast in the archive", fill="#18324c", font=detail_font)
                continue
            issued, periods = reports[zone]
            draw.text((x + 16, y + 53), issued.strftime("Bulletin received %b %d %H:%M UTC"), fill="#18324c", font=detail_font)
            for period_index, (title, body) in enumerate(periods):
                top = y + 82 + period_index * 82
                draw.text((x + 16, top), title, fill="#18324c", font=detail_font)
                lines = wrap(body, width=47, max_lines=3, placeholder="…")
                draw.multiline_text((x + 16, top + 23), "\n".join(lines), fill="#18324c", font=detail_font, spacing=2)
        return image

    return render


def schedule_archive_timelapses(operations, queue, make_job, now):
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = day - timedelta(days=day.weekday())
    current_hour = now.replace(minute=0, second=0, microsecond=0)
    for cadence, slot, hours in (("daily", day, 168), ("weekly", week, 720)):
        receipt = f"timelapse-schedule:{cadence}:{slot.date().isoformat()}"
        state = operations.get_document(receipt)
        if state is None:
            operations.create_document(receipt, {"_id": receipt, "type": "timelapse_schedule",
                                                 "end": current_hour.isoformat()})
            state = operations.get_document(receipt)
        queued = state.get("sequences")
        if queued is None:
            # Earlier receipts predate the two radar sequences.
            queued = (US_MAP, JAPAN, AFRICA, *GOES_SEQUENCES) if state.get("queued") else ()
        missing = [sequence for sequence in SCHEDULED_SEQUENCES if sequence not in queued]
        if not missing:
            continue
        end = state["end"]
        for sequence in missing:
            queue.publish("timelapse-jobs", make_job("derive-timelapse", {
                "sequence": sequence, "end": end, "hours": hours, "max_frames": 96,
                "fps": 10, "format": "mp4", "automatic": True,
            }))
        operations.update_document(receipt, lambda current: {**current, "queued": True, "sequences": list(SCHEDULED_SEQUENCES)})
        logger.info("Queued %s %s archive timelapses ending at %s", len(missing), cadence, end)
