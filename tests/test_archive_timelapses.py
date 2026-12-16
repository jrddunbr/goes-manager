from datetime import datetime, timedelta, timezone

from object_platform_common import timelapses


def test_gappy_archive_samples_by_time_and_prefers_live_duplicate():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    entries = [(start + timedelta(hours=hour), f"raw:IMAGES/{hour}") for hour in (0, 1, 2, 34, 70, 99)]
    entries.append((start, "raw:ARCHIVE/WARM/0"))
    assert timelapses.sample_keys(reversed(entries), 4) == [entries[i] for i in (0, 3, 4, 5)]


def test_zone_forecast_groups_ranges_and_periods():
    source = "FPUS51 KGYX 192311\n\nNHZ005>008-011-MEZ024-201315-\n\n.TONIGHT...Mostly clear.\n Winds calm.\n.FRIDAY...Sunny.\n.FRIDAY NIGHT...Rain.\n$$"
    expected = [("TONIGHT", "Mostly clear. Winds calm."), ("FRIDAY", "Sunny.")]
    assert timelapses.zone_forecasts(source) == {zone: expected for zone in (
        "NHZ005", "NHZ006", "NHZ007", "NHZ008", "NHZ011", "MEZ024")}


def test_schedule_restarts_do_not_queue_the_same_period_twice():
    docs = {}
    jobs = []

    class Operations:
        def get_document(self, key):
            return docs.get(key)

        def create_document(self, key, doc):
            docs.setdefault(key, doc)

        def update_document(self, key, edit):
            docs[key] = edit(docs[key])

    class Queue:
        def publish(self, topic, job):
            assert topic == "timelapse-jobs"
            jobs.append(job)

    now = datetime(2026, 11, 19, 20, 15, tzinfo=timezone.utc)
    run = lambda when: timelapses.schedule_archive_timelapses(Operations(), Queue(), lambda name, job: job, when)
    run(now)
    assert len(jobs) == 16
    assert {job["hours"] for job in jobs} == {168, 720}
    assert {job["sequence"] for job in jobs} == set(timelapses.SCHEDULED_SEQUENCES)
    assert all(job["end"] == "2026-11-19T20:00:00+00:00" for job in jobs)
    run(now + timedelta(hours=1))
    assert len(jobs) == 16
    run(now + timedelta(days=1))
    assert len(jobs) == 24 and all(job["hours"] == 168 for job in jobs[-8:])
    run(now + timedelta(days=4))
    assert len(jobs) == 40 and {job["hours"] for job in jobs[-16:]} == {168, 720}

    # Backfill both radar products in a slot whose other sequences were queued.
    del docs["timelapse-schedule:daily:2026-11-23"]["sequences"]
    del docs["timelapse-schedule:weekly:2026-11-23"]["sequences"]
    run(now + timedelta(days=4, hours=1))
    assert [job["sequence"] for job in jobs[-4:]] == [timelapses.RADAR, timelapses.US_RADAR] * 2
    assert len(jobs) == 44


def test_radar_series_match_awips_code_with_shared_wmo_header():
    prefix = 'raw:EMWIN/Z_QATA00KWBC192355_C_KWIN_20261119235559_410534-3-'
    regional, national = prefix + 'RADNTHES.GIF', prefix + 'RADREFUS.GIF'

    class Catalog:
        def document_ids(self, first, last):
            return [key for key in (regional, national) if first <= key < last]

    start = datetime(2026, 11, 19, tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    assert [key for _, key in timelapses.image_keys(Catalog(), timelapses.RADAR, start, end)] == [regional]
    assert [key for _, key in timelapses.image_keys(Catalog(), timelapses.US_RADAR, start, end)] == [national]
