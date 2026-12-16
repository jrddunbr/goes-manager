# Single Raspberry Pi deployment with Podman

This deployment targets **64-bit Raspberry Pi OS / Debian 12 with Podman 4.3.1**,
an SSD, and Python 3.11+ on the host for the deployment script. Application
packages and containers target Python 3.14; the Pi's OS Python can remain unchanged.
Arch with newer Podman can run the same deployment for testing. Install Podman and **podman-compose 1.6.0** (not Docker Compose). Older distro
providers may lack `--in-pod`, profiles, explicit environment files, or `config`.
The deployment checks these capabilities before scanning the source tree. The script
uses explicit health polling rather than newer Compose `up --wait` features.
Rootless Podman must work for the account that owns the deployment; check
`podman info` before starting. All image names include their registry.

## Compose provider on Debian 12

Podman 4.3.1 can stay installed. If the distribution's `podman-compose` lacks the
required options, install the upstream 1.6.0 single-file provider as the deployment
user. Its Python dependencies, `python3-yaml` and `python3-dotenv`, are normally
installed by the distro's `podman-compose` package.

```bash
mkdir -p ~/.local/bin
curl -fL https://raw.githubusercontent.com/containers/podman-compose/v1.6.0/podman_compose.py \
  -o /tmp/podman-compose-1.6.0
install -m 0755 /tmp/podman-compose-1.6.0 ~/.local/bin/podman-compose
~/.local/bin/podman-compose --version
```

Select this provider explicitly when deploying:

```bash
python3 scripts/deploy_object_platform.py \
  --compose-provider "$HOME/.local/bin/podman-compose" \
  --source /var/satellite/satellite_raw \
  --data-dir /var/satellite/goes-platform
```

The generated boot unit records the provider's absolute path. The upstream 1.x
provider supports Podman 3.4+; replacing the distro provider does not require
upgrading the container engine or the host Python.

## Deployment account and source permissions

Use a dedicated login account such as `goes` for rootless Podman. It should own
`/opt/goes-manager` and the platform storage directory. Keep SatDump and its
existing files under the `satdump` account; add the deployment account to the
`satdump` group if necessary. Log in again after changing group membership.

Source-reading services preserve supplementary groups with
`group_add: ["keep-groups"]`. This requires the `crun` OCI runtime, supported by
Podman 4.3.1. Group membership grants access only where the directory traversal
and file read permissions allow it; the source bind mounts remain read-only.
Use `id` and `podman info` to verify membership, rootless mappings, and runtime.
An existing successful rootless mapping in `podman info` confirms subordinate
UID/GID configuration. `grep '^goes:' /etc/subuid /etc/subgid` can inspect the
entries without requiring ripgrep.

Enable lingering for the deployment account so its user service survives logout:

```bash
sudo loginctl enable-linger goes
```

Before pulling images, check Podman's `graphDriverName` and `graphRoot`. Put
container image storage on the SSD as well as application data. For a fresh
account using `vfs`, consider `overlay` with `fuse-overlayfs` after checking the
SSD filesystem and the existing `~/.config/containers/storage.conf`. Do not reset
or delete an existing container store as part of deployment.

## Storage layout

Example:

```
/mnt/ssd/                         # mounted SSD
  satellite_raw/                 # existing SatDump output, preserved
    EMWIN/
    IMAGES/
    ...
  goes-platform/                 # dedicated new directory
    rustfs/
    rustfs-logs/
    couchdb/
    rabbitmq/
    migration/latest.json
    migration/latest.errors.jsonl
    goes-object-platform.service
```

`--source` can be any existing data-only tree, including an archive containing
multiple product families and subdirectories. Every regular file is imported,
including binary imagery, text, compressed files, and metadata. Symlinks are
excluded; directories are traversed without following links. If several existing
directories need importing, select their common **data-only** parent. The object
key is the relative path under this root; keep the root stable on future runs.

Source and platform directories must be separate and cannot contain one another.
The SSD mount must exist. By default its mount point is the parent of `--data-dir`;
pass `--ssd-mount /mnt/ssd` if the platform directory is nested more deeply. An
unmounted SSD is a hard error, preventing accidental writes to the Pi's SD card.
The source remains mounted read-only. Only dedicated storage subdirectories use
Podman's `:U` ownership adjustment; source ownership is never changed.

Make the source readable by the deployment user. On SELinux hosts, configure
container access to these paths before deployment; the script does not relabel
an existing archive automatically.

## Preflight and deployment

From the repository, first run a read-only preflight:

```bash
python3 scripts/deploy_object_platform.py \
  --source /mnt/ssd/satellite_raw \
  --data-dir /mnt/ssd/goes-platform \
  --plan
```

Preflight first counts files and sums their sizes without reading file contents.
On a large archive this can take several minutes. It prints progress every two
seconds while scanning entries; a single slow filesystem operation can delay an
update. Permission errors stop preflight instead of silently undercounting data.
Ctrl+C cancels the plan without modifying deployment state.

The initial space estimate is source bytes plus 15% and 1 GiB of headroom. Metadata,
container images, and ongoing arrivals need additional space. Original files and
object copies coexist throughout migration. Container image storage follows
Podman's configuration; place its graphroot on the SSD as well if SD card space
is limited.

Deploy and import:

```bash
python3 scripts/deploy_object_platform.py \
  --source /mnt/ssd/satellite_raw \
  --data-dir /mnt/ssd/goes-platform
```

If you've already checked SSD capacity, add `--skip-scan` to skip the preflight
file count and space estimate. The deployment still shows free space and checks
the SSD mount. The importer walks the source tree as it imports files.

The script:

1. Checks paths, mount, available space, and required commands; takes a deployment lock.
2. Creates private `.env.object-platform` credentials once and preserves them on reruns.
3. Pulls images when resolving tags or restoring missing digests. Subsequent
   deployments reuse available pinned images. Builds one application
   image for all services. Podman caches ffmpeg, the pinned Python dependencies,
   and the build backend independently of application source changes.
4. Stops existing platform workers and controllers, starts the three stores,
   waits for health, and bootstraps databases, buckets, queue topology, and count views.
5. Uploads files with three workers by default, reusing connections to RustFS and
   CouchDB. After a successful upload of an unchanged source file, one bulk write
   commits its raw catalog record, source signature, and SHA-256. Historical decoding
   is available through replay. The periodic reconciler checks stored bytes separately.
6. Starts live ingest, decoding, project workers, reconciliation, replay, and observability.
   Starts the object-backed archive and the existing filesystem dashboard.
   Writes a boot service for installation below.

Run this from a persistent terminal such as `tmux` for a large migration. Quiesce
legacy retention jobs during the import so they do not move or remove originals.
SatDump can continue writing. Files changed during import are retried on the
next run. For a clean complete archive report, pause source
writes during the final pass.

A failed import exits nonzero and leaves workers stopped with deletion disabled.
Fix the reported errors and rerun the same command. An unchanged file with a final
checksum and matching source signature in CouchDB is reused without reading its
contents or contacting RustFS. `migration/latest.json` records file and byte counts.
`imported` includes new catalog commits and `reused` records. `skipped_retention`
counts files protected from reimport by an existing deletion decision.
`latest.errors.jsonl` lists per-file errors. A successful run has `complete: true`,
`failed: 0`, and `imported + skipped_retention == files`. The report covers the
files observed in that pass. Source originals are retained.

`--skip-migration` starts live ingest without importing the archive. It still
scans existing source files. Use the default migration for initial deployment.
The lock prevents two deployment scripts for the same data directory from running
at once; run only one platform stack against each source/store pair.

To browse the growing archive while a long backfill runs, use
`--detach-migration`. Run this as `goes` from the application directory:

```bash
python3 scripts/deploy_object_platform.py \
  --compose-provider "$HOME/.local/bin/podman-compose" \
  --source /var/satellite/satellite_raw --data-dir /var/satellite/goes-platform \
  --detach-migration
podman logs -f goes-object-platform_migration_1
```

The script exits after the dashboards are ready and Podman starts the import
container. Live ingest, reconciliation, and the other writers wait for a
completion record in CouchDB and then start automatically. The gate prevents
writers from competing to update the same source object and catalog record.
SatDump can continue collecting files. Historical imports defer decoding and alert
generation. Use a historical decode replay if you want parsed products.
Use `podman logs` to inspect failures and `migration/latest.json` to check progress.
To stop the import, run `podman stop --time 15 goes-object-platform_migration_1`.
The importer stops taking new uploads and attempts to commit the successful
in-flight work before Podman's 15-second grace period expires. A second run reuses
committed records and retries any remaining uploads. An interrupted import leaves
the writer gate closed.

## Large archives

Watcher state is stored in each catalog record's `filesystem` field in CouchDB.
The watcher prefetches at most 250 records at a time, compares filesystem signatures,
and writes checkpoints in checked `_bulk_docs` batches. New files require two
stable observations before publication. Queued work is recorded only after broker
confirmation. Failed or uncommitted checkpoints are safe to retry. Migration writes
the completion checksum and source signature with the same catalog record, so live
startup can recognize unchanged files without rehashing them.

The SatDump deployment excludes the top-level `ARCHIVE` directory from live
watcher scans. Set `OBJECT_PLATFORM_INGEST_EXCLUDE_DIRS` in `.env.object-platform`
to a comma-separated list of top-level directory names, or an empty value to
scan them all. Migration and explicit replay can still walk the archive. The
watcher reuses up to 200,000 unchanged receipts. Rechecks are staggered between
50 and 70 minutes so batches learned together do not expire at once. A changed
filesystem signature triggers a fresh lookup immediately.

Reconciliation visits at most `OBJECT_PLATFORM_RECONCILE_BATCH_SIZE` catalog records
and up to 500 source objects per pass, advancing key cursors in CouchDB's `control`
database. The default interval is 60 seconds, separately from retention. This bounds
work per pass; a complete sweep of millions of objects can still take days. Normal
processing uses the job queues. The reconciler streams each eligible raw object
it visits and compares its size and SHA-256 against the catalog. It logs mismatches
and reports counts and the last failure in the observability snapshot. Corrupt
objects are reported for review. Existing missing-object repair still applies.
Object listing uses a single attempt with a 30-second read timeout. When RustFS
is busy, the reconciler saves completed catalog checks and retries listing from
its existing cursor after five minutes. Repeated listing failures double the
delay up to one hour. Catalog checks continue on the configured interval, and an
explicit reconcile replay can retry the listing immediately.

Import time depends on per-file throughput as well as archive size. Keep the session
running in `tmux` and monitor migration progress and SSD space. If needed, set
`OBJECT_PLATFORM_MIGRATION_WORKERS` in `.env.object-platform` before running the
deployment again. The worker count caps simultaneous uploads. Use a lower count
if previews or downloads need more headroom. Each batch queues at most 100 source
entries, and workers take the next file as soon as they finish. Each active worker
buffers at most 1 MiB for small uploads. Large objects are streamed. The preflight space
estimate is headroom, not a measured guarantee for object-store and database overhead.
Originals remain untouched, and automatic deletion stays disabled by default.

## Access and single-host privileges

On the Pi's cgroup v2 host, the Podman services use CPU weight 79 compared with
the host default of 100. This gives them a smaller share relative to sibling
cgroups during contention. For a systemd-managed `satdump.service`, set `Nice=-3`
and `CPUWeight=120` under `[Service]` in a system drop-in. `Nice` takes effect the
next time SatDump starts.

Open the GOES Platform home at `http://<pi-lan-ip>:18090/` for links to the
dashboards, health snapshot, and metrics. Open the GOES Archive at
`http://<pi-lan-ip>:18090/archive` to browse cataloged raw products
and derivatives. The archive queries CouchDB through `catalog-api` and streams
file previews and downloads from RustFS. The app creates its catalog index on
first use for existing deployments. Building that index can take time on a
large archive. The JSON summary is at `http://<pi-lan-ip>:18090/api/summary`.

The EMWIN station map and imagery dashboard at `http://<pi-lan-ip>:18094/` uses
the CouchDB archive date index to select candidates and filters them by the
receipt timestamp. It reads archived bulletins and radar images from RustFS.
The bulletin dashboard loads the latest hour first while warming its full
lookback. The Images page uses a separate 24-hour window from its first load.
Platform metrics and the latest health snapshot are available
at `http://<pi-lan-ip>:18095/metrics` and `http://<pi-lan-ip>:18095/snapshot`.

For new deployments the dashboards and observability agent listen on all IPv4 interfaces, so the
deployment prints URLs with the host's detected addresses. Existing deployments
keep the saved bind address. Use `--dashboard-bind 127.0.0.1` if nginx is the only
client, or supply a specific LAN address to bind to that interface. Use an
authenticated reverse proxy for public access.

All services share one private bridge network and the same installation credentials
inside this single-host trust boundary. RustFS (`9000`), CouchDB (`5984`), and
RabbitMQ's management UI (`15672`) bind only to localhost; AMQP and worker health
ports are not published. This intentionally simplifies the multi-server design
in [Privilege Boundaries](privilege-boundaries.md). A multi-server deployment
still needs separate identities, network policy, TLS, and secret distribution.
Secrets remain outside images. Infrastructure runs under its image-specific user
inside rootless Podman. CouchDB uses single-node configuration and one shard replica.

The built image contains only package sources and required build inputs, excluding
satellite data, `.env`, virtualenvs, and Git metadata. Runtime package versions are
in `requirements.object-platform.lock`. Keep `.env.object-platform` backed up
securely; losing it can prevent access to existing stores.

## Retention and optional features

Automatic deletion is disabled by default. Migration starts retention clocks at
import time, retaining historical material for a full configured period instead
of immediately expiring old files. Source mtime is recorded separately for ordering.

After reviewing migration results, rerun with `--enable-retention` to enable both
controllers for objects and metadata. Later deploys use the saved setting. To
turn off expiration, use `--disable-retention`. The object controller queries
deadlines indexed in CouchDB, then applies expiry in RustFS with a conditional
delete against the recorded ETag.
Defaults are 180 days for EMWIN text, 90 days for graphics, 400 days for CBOR, and
180 days for other files, followed by a seven-day cushion and a one-day deletion
grace. Metadata remains for seven days after object deletion. Pins and legal holds
are respected. Customize `retention_profile` documents in CouchDB's `control`
database before new uploads; existing object deadlines are retained. Profile
seeding preserves operator edits.

### Remove archived source copies

Disable the legacy `goes-retention.timer` if installed. Its filesystem aging rules
can move or delete SatDump files before they're archived. The `source-cleanup`
tool checks the exact catalog key, the source SHA-256, and a RustFS readback.
Uncataloged, changed, missing, corrupt, and expiring files stay in the source tree.
Run a bounded preview as the platform user from the deployment directory.

For routine cleanup, add `--recorded-checksum` to match the saved filesystem
fingerprint and the current RustFS object's size, ETag, and SHA-256 metadata.
Files without matching records stay on disk. The default mode reads and hashes
both copies and can also detect corruption in the stored bytes.

```bash
compose=("$HOME/.local/bin/podman-compose" --in-pod false --profile tools --profile retention \
  --env-file .env.object-platform -p goes-object-platform -f compose.object-platform.yml)
"${compose[@]}" run --no-deps --rm -T retention-controller python -m object_platform_retention_controller --plan
"${compose[@]}" run --no-deps --rm -T source-cleanup python -m object_platform_common.source_cleanup --prefix EMWIN --limit 100
```

Before applying cleanup, make sure the RustFS-backed dashboards work and pause
SatDump and other writers of the selected source files. Apply requires write
and search permissions for the source directories. Select a file or directory
with `--prefix` and add `--execute`. Set `OBJECT_PLATFORM_CLEANUP_MOUNT=rw`
for that command to make the source bind mount writable.

```bash
OBJECT_PLATFORM_CLEANUP_MOUNT=rw "${compose[@]}" run --no-deps --rm -T source-cleanup \
  python -m object_platform_common.source_cleanup --prefix EMWIN --execute
```

Interrupted cleanup may leave a recoverable file under
`satellite_raw/.goes-source-cleanup/run-*` at its original relative path. The
ingest walker excludes this directory. Source cleanup reads both copies once,
so a broad cleanup can take time on the Pi.

Live ingest decodes EMWIN text, image headers, and SatDump CBOR metadata. It
generates structured packages for recognized weather alert bulletins and RGB
statistics for imagery. New GOES false-color map frames request a six-hour MP4
for their scene and band at the previous hourly boundary. Workers save
derivatives in their project buckets with catalog lineage and a 30-day retention
policy. The archive links each derivative to its source products.

Set `OBJECT_PLATFORM_ALERT_WEBHOOK_URL` in `.env.object-platform` to publish
newly ingested alert packages to an HTTP receiver. Delivery retries use the
same `Idempotency-Key`, and successful deliveries are recorded in CouchDB.
Historical replays and repairs produce archive packages without sending them.

Bulk import decodes EMWIN text inline. Imagery and CBOR metadata can be decoded
after import using replay. Importing an archive does not enqueue derivatives
for the full archive. The synthetic seeder is available in the `development`
profile and writes to a separate test-data directory.

## Start at boot

The deployment writes `/mnt/ssd/goes-platform/goes-object-platform.service`.
Install it under the same user who ran the deployment:

```bash
mkdir -p ~/.config/systemd/user
cp /mnt/ssd/goes-platform/goes-object-platform.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now goes-object-platform.service
sudo loginctl enable-linger "$USER"
```

Configure the SSD mount in the host's `/etc/fstab`. The generated unit checks that
the SSD is mounted before startup. It starts the existing stack without rerunning
migration. Infrastructure and workers restart after process failures; the user
service starts them again after a reboot.

## Operations and rollback

From the repository, use the saved environment:

```bash
podman-compose --in-pod false --env-file .env.object-platform -p goes-object-platform \
  -f compose.object-platform.yml ps
podman-compose --in-pod false --env-file .env.object-platform -p goes-object-platform \
  -f compose.object-platform.yml logs --tail 100
```

Use the replay worker to schedule historical work. `ingest`, `decode`,
`materialize`, `alerts`, and `analysis` accept `--raw-product-id`, `--family`,
`--start`, and `--end`. Dates require a timezone and `--end` is exclusive.
For example, request a six-hour timelapse before 12:00 UTC:

```bash
podman-compose --in-pod false --env-file .env.object-platform -p goes-object-platform \
  -f compose.object-platform.yml exec -T backfill-runner \
  python -m object_platform_backfill_runner timelapse \
  --sequence 'IMAGES/GOES-19/Mesoscale 1/abi_rgb_ABI_False_Color_map.png' \
  --end '2026-06-02T12:00:00Z' --hours 6 --format mp4
```

The sequence is the stored object path without the SatDump timestamp directory
and, for numbered bands, without the timestamp in the filename. Timelapses need
at least two indexed frames. `--hours` accepts 1 through 720, and replay also
supports `webm` and `gif` output. The aliases `us-weather-map`, `japan-infrared`,
`africa-infrared`, and `new-england-radar` select the U.S. HRIT surface chart,
the Japanese western North Pacific and East African infrared EMWIN sequences,
and the NWS Northeast radar mosaic covering New England, respectively.
Use `us-radar` for the NWS national radar mosaic.

The timelapse worker refreshes seven-day clips once per UTC day and 30-day
clips once per UTC week (starting Monday). It queues the latest run in each
cadence when it starts, including three GOES-19 false-color map sectors and
the five products above. The worker samples available frames across the
requested window and records the actual first and last frames with each clip.
Early clips may cover less than the requested window while the archive fills.
Set `OBJECT_PLATFORM_SCHEDULE_TIMELAPSES=false` to disable the scheduled clips.

Stop the generated systemd service, or use the same Compose command with `stop`,
to return to the original filesystem services. Do not delete store directories
or reset credentials. Original source data is retained. Quiesce the stack before
backing up the dedicated SSD data directory, credentials, and deployment files;
file copies of live databases are not a consistent backup.

The application defaults to `docker.io/library/python:3.14-slim`. For an existing
installation whose `.env.object-platform` pins a Python 3.13 image, change
`PYTHON_IMAGE` to `docker.io/library/python:3.14-slim` before redeploying. Saved
pins are preserved until explicitly changed. The rebuilt containers use Python
3.14 without changing the host interpreter.

The deployment pins image digests on first use. Image upgrades are intentional:
back up stores, edit the corresponding image setting in `.env.object-platform`,
then rerun deployment. The script preserves the saved source and store locations
and refuses an accidental path switch.

References: [Podman Compose provider](https://docs.podman.io/en/v4.3/markdown/podman-compose.1.html),
[CouchDB single-node setup](https://docs.couchdb.org/en/stable/setup/single-node.html),
[RustFS volume permissions](https://docs.rustfs.com/en/installation/container/docker),
[RabbitMQ publishing guarantees](https://www.rabbitmq.com/docs/publishers).
