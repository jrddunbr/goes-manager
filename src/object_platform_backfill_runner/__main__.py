import argparse
from datetime import datetime
import sys

from object_platform_common.config import load_config
from object_platform_common.queue import RabbitQueueClient
from object_platform_common.runtime import build_job
from object_platform_common.service_main import main
from object_platform_common.timelapses import MAX_HOURS, TITLES


def timestamp(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise ValueError
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use an ISO-8601 date and time with a time zone") from exc
    return value


def submit(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Submit work to the object-platform replay queue")
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("ingest", "decode", "materialize", "analysis", "alerts"):
        selection = actions.add_parser(action)
        selection.add_argument("--raw-product-id")
        selection.add_argument("--family")
        selection.add_argument("--start", type=timestamp)
        selection.add_argument("--end", type=timestamp)
    actions.add_parser("reconcile")
    timelapse = actions.add_parser("timelapse")
    timelapse.add_argument("--sequence", required=True, help=f"Imagery path or {', '.join(TITLES)}")
    timelapse.add_argument("--end", required=True, type=timestamp)
    timelapse.add_argument("--hours", type=int, choices=range(1, MAX_HOURS + 1), default=6, metavar=f"1–{MAX_HOURS}")
    timelapse.add_argument("--format", choices=("mp4", "webm", "gif"), default="mp4")
    timelapse.add_argument("--max-frames", type=int, choices=range(2, 241), default=120, metavar="2–240")
    timelapse.add_argument("--fps", type=int, choices=range(1, 31), default=10, metavar="1–30")
    args = parser.parse_args(argv)
    payload = {key: value for key, value in vars(args).items() if value is not None}
    if args.action != "timelapse" and payload.get("start") and payload.get("end"):
        if datetime.fromisoformat(payload["start"]) >= datetime.fromisoformat(payload["end"]):
            parser.error("--start must precede --end")
    job = build_job(f"replay-{args.action}", payload)
    queue = RabbitQueueClient(load_config().rabbitmq_url)
    try:
        queue.publish("replay-jobs", job)
    finally:
        queue.close()
    print(f"Queued {job.job_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(submit(sys.argv[1:]) if len(sys.argv) > 1 else main("backfill-runner"))
