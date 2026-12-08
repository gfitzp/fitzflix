"""Run the tasks that maintain the application itself, not the video library."""

import glob
import gzip
import json
import os
import re
import shutil
import tempfile
import subprocess
import threading
import time
import traceback

from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

import requests

from flask import current_app
from rq import Queue, Worker, get_current_job
from rq.registry import StartedJobRegistry
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.local import LocalProxy

from app import db, get_app
from app.operations.access_log import access_log_path
from app.email import task_send_email
from app.archive import s3_layout
from app.queues import QUEUE_NAMES, queue_names
from app.settings import get_setting
from app.media.worker_recovery import _pid_alive
from app.models import HeldImport
from app.archive.cdn import read_partial_sidecar
from app.media.importing.chain import paths_held_by_later_stages
from app.archive import aws_clients
from app.criterion.criterion_catalog import criterion_releases_age_days
from app.criterion.criterion_catalog import CRITERION_STALE_DAYS
from app.operations.log_digest import digest_issues
from app.operations.redaction import SecretRedactor

# This is the app instance of this process. Fitzflix resolves it lazily.
# Thus, an import of this module from a process that already has an
# application does not build a second one.

app = LocalProxy(get_app)

# This is the worker roster from fitzflix_supervisor.ini. It lists the
# queues that each program listens to, and how many processes it runs
# (numprocs, default 1). Update it when the roster changes there. The
# expected per-queue counts and the self-healing restart targets both
# come from it. The queue names come from the roster of app/queues.py.

SUPERVISOR_GROUP = "fitzflix"

PROGRAM_QUEUES = {
    "fitzflix-maintenance": queue_names("maintenance"),
    "fitzflix-sql": queue_names("sql"),
    "fitzflix-user-request": queue_names("request"),
    "fitzflix-import": queue_names("handoff", "import", "file"),
    "fitzflix-transcode": queue_names("handoff", "transcode", "import", "file"),
    "fitzflix-file-operation": queue_names("handoff", "file", "import"),
}

PROGRAM_COUNTS = {
    "fitzflix-import": 2,
    "fitzflix-file-operation": 2,
    "fitzflix-user-request": 2,
}

# Each roster queue gets an entry, in roster order.

EXPECTED_WORKERS = {
    _name: sum(
        PROGRAM_COUNTS.get(_program, 1)
        for _program, _queues in PROGRAM_QUEUES.items()
        if _name in _queues
    )
    for _name in QUEUE_NAMES
}

# This is the default worker_ttl of rq. An idle worker whose heartbeat is
# older than this is a leftover registration, not a live worker.

WORKER_HEARTBEAT_STALE_SECONDS = 420

PROBES_KEY = "fitzflix:health:probes"
FAILCOUNT_KEY = "fitzflix:health:failcount"
ISSUES_KEY = "fitzflix:health:issues"
ALERTED_KEY_PREFIX = "fitzflix:health:alerted:"

# The Plex libraries whose trash the refresh keeps because it holds too
# many items. The field is the library title. The value is the
# health message. The refresh removes the field when it empties the trash.

PLEX_TRASH_HELD_KEY = "fitzflix:plex:trash-held"
OBSERVER_KEY_PREFIX = "fitzflix:observer:"
OBSERVER_HEARTBEAT_SECONDS = 180
SCHEDULER_KEY_PREFIX = "rq:cron_scheduler:"

# While a problem continues, send the alert again daily, not on every
# probe.

ALERT_REMINDER_SECONDS = 86400

BACKUP_STALE_HOURS = 25


def _human_size(size):
    """Format a byte count for display."""

    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(size) < 1024 or unit == "PB":
            break
        size /= 1024.0
    return f"{size:,.1f} {unit}"


def _live_workers(connection):
    """Find the workers from their heartbeat keys, not from the registry set of rq.

        A worker that misses 1 heartbeat deadline, for example under heavy
        load, can be removed from the rq:workers set by the registry cleanup
        of rq. The worker never adds itself again. But it continues to work
        and to refresh its own key. Thus, the per-worker keys with a TTL are
        the true source for liveness.

        A worker that a SIGKILL stopped leaves a hash with no death field.
        Its key lives for the full job timeout, 48 hours on the transcode
        queue. Thus, a worker of this host whose process is gone is not live.
    Then the self-heal starts the stopped process again.
    """

    import socket

    hostname = socket.gethostname()
    workers = []
    for key in connection.scan_iter("rq:worker:*"):
        # The key of a worker that shut down cleanly stays for a short
        # time with a death timestamp. It is not a live worker.

        if connection.hget(key, "death"):
            continue
        try:
            worker = Worker.find_by_key(key.decode(), connection=connection)
        except Exception:
            continue
        if worker is None:
            continue
        if (
            worker.hostname == hostname
            and worker.pid
            and worker.pid != os.getpid()
            and not _pid_alive(worker.pid)
        ):
            continue
        workers.append(worker)
    return workers


# The worker roster of the last supervisor status that answered. A
# timeout of supervisorctl keeps it. The key has no TTL.

EXPECTED_WORKERS_KEY = "fitzflix:health:expected-workers"

# The status argument default of expected_workers and expected_watchers:
# read the supervisor status in the call.

READ_STATUS = object()


def expected_workers(config, connection=None, status=READ_STATUS):
    """Return the expected worker count of each queue.

    Under supervisor, the roster of fitzflix_supervisor.ini applies. A
    manual layout runs as many workers as the admin wants. Then only a
    queue with no worker is a problem. A supervisorctl that timed out is
    not a manual layout. With connection, the roster of the last
    answer then stays, as for the watchers. status is a supervisor
    status that the caller already read."""

    if status is READ_STATUS:
        status = _supervisor_status(config)
    if status:
        if connection is not None:
            try:
                connection.set(EXPECTED_WORKERS_KEY, json.dumps(EXPECTED_WORKERS))
            except Exception:
                pass
        return EXPECTED_WORKERS
    remembered = None
    if connection is not None:
        try:
            remembered = connection.get(EXPECTED_WORKERS_KEY)
        except Exception:
            remembered = None
    if remembered:
        current_app.logger.warning(
            "The supervisor status is not available. The health check expects "
            "the worker roster of the last status"
        )
        return json.loads(remembered)
    return {name: 1 for name in EXPECTED_WORKERS}


def worker_health(connection, expected=None):
    """Summarize the rq worker liveness per queue against the expected roster.

    expected maps each queue to its count. The default is
    EXPECTED_WORKERS."""

    expected = EXPECTED_WORKERS if expected is None else expected
    now = datetime.now(timezone.utc)
    queues = {name: {"queue": name, "live": 0, "busy": []} for name in expected}
    for worker in _live_workers(connection):
        # A busy worker does not refresh its heartbeat while the job
        # runs. Thus, only an idle worker can count as stale. rq 2 returns
        # aware datetimes. Normalize them for older stored values.

        heartbeat = worker.last_heartbeat
        if heartbeat is not None and heartbeat.tzinfo is None:
            heartbeat = heartbeat.replace(tzinfo=timezone.utc)
        if (
            worker.get_state() != "busy"
            and heartbeat
            and (now - heartbeat).total_seconds() > WORKER_HEARTBEAT_STALE_SECONDS
        ):
            continue

        job = None
        if worker.get_state() == "busy":
            try:
                job = worker.get_current_job()
            except Exception:
                pass

        for name in worker.queue_names():
            entry = queues.setdefault(name, {"queue": name, "live": 0, "busy": []})
            entry["live"] += 1

            # Report the running job only under the queue that it came
            # from, not under every queue that its worker listens to.

            if job is not None and job.origin == name:
                entry["busy"].append(job.description or job.id)

    for entry in queues.values():
        entry["expected"] = expected.get(entry["queue"])
        entry["ok"] = entry["expected"] is None or entry["live"] >= entry["expected"]
        entry["queued"] = Queue(entry["queue"], connection=connection).count

    return [queues[name] for name in sorted(queues)]


# This is where the mounted volumes appear. It is a module constant.
# Thus, the tests can build a fake mount tree in a writable location.

VOLUMES_ROOT = "/Volumes"


def mountpoint_ok(path):
    """Return True if a path meets the mountpoint requirement.

    A path under VOLUMES_ROOT must BE a mountpoint. When a share drops,
    macOS leaves the mountpoint behind as a normal directory on the boot
    disk. Thus, every existence check (statvfs, isdir) succeeds
    immediately, because it answered for the boot volume. It calls a
    dead share alive. ismount compares the device of the path with the
    device of its parent. That is the real question, for the cost of 1
    stat.

    A path outside VOLUMES_ROOT was never expected to be a mountpoint.
    It passes unconditionally. The staging directory and the logs are
    on the boot disk.
    """

    return not path.startswith(VOLUMES_ROOT + os.sep) or os.path.ismount(path)


# The probe that runs now for each question and path. A caller that
# comes while a probe runs takes the answer of that probe. A probe that
# is older than its retry time is given up, and the next caller starts a
# new one. The retry time starts at PROBE_RETRY_SECONDS. It doubles at
# each give-up, to PROBE_RETRY_LIMIT_SECONDS at most.

_probes = {}
_probes_lock = threading.Lock()
PROBE_RETRY_SECONDS = 60
PROBE_RETRY_LIMIT_SECONDS = 900


def _answer_in_time(question, path, timeout):
    """Return the answer of a filesystem question, or False after the timeout.

    A dead mount can hang a call instead of failing it. Thus, the
    question runs in a daemon thread. A hang counts as False, and an
    OSError counts as False.

    Invariant: while a call hangs, 1 process starts at most 1 thread in
    each retry time for each question and path. A call that hangs can
    stay for hours. Without the limit, each probe of a held volume
    leaves 1 more thread, and each caller waits for the full timeout.

    A caller that finds a probe in progress takes the answer of that
    probe. If the probe is younger than the timeout, the caller waits
    for its own full timeout. If the probe is older, the answer is False
    immediately.

    The heal of a mount is the exception to the invariant. It calls
    _forget_probes, and the next question that it forgot starts a new
    thread immediately, with the first retry time.

    A probe that is older than its retry time is given up. Thus, a call
    that never returns cannot make the volume read as dead until the
    process restarts. Each give-up doubles the retry time of the next
    probe, because each one leaves a thread that hangs. A probe that
    returns takes its entry out, and the next probe starts with the
    first retry time again.
    """

    key = (question, path)
    with _probes_lock:
        probe = _probes.get(key)
        now = time.monotonic()
        held = probe is not None and probe["thread"].is_alive()
        if not held or now - probe["started"] > probe["retry"]:
            retry = PROBE_RETRY_SECONDS
            if held:
                retry = min(2 * probe["retry"], PROBE_RETRY_LIMIT_SECONDS)
            probe = {"started": now, "retry": retry}

            def run(answer=probe):
                try:
                    answer["ok"] = question(path)
                except OSError:
                    answer["ok"] = False
                finally:
                    # Only a probe that runs stays in the table.

                    with _probes_lock:
                        if _probes.get(key) is answer:
                            del _probes[key]

            probe["thread"] = threading.Thread(target=run, daemon=True)
            _probes[key] = probe
            probe["thread"].start()

    if now - probe["started"] < timeout:
        probe["thread"].join(timeout)
    return probe.get("ok", False)


def _forget_probes(mount, question=None):
    """Give up the probes in progress of a mount and of the paths below it.

    The heal must not unmount a share on an old answer. A probe that
    hangs can be as old as its retry time, and the share can be back. A
    call that hangs on the old mount says nothing about a new mount.
    Thus, the next question after this call starts a new probe.

    With a question, only the probes of that question go. The probes of
    the other questions keep their retry time.
    """

    with _probes_lock:
        for asked, path in list(_probes):
            if question not in (None, asked):
                continue
            if path == mount or path.startswith(mount + os.sep):
                del _probes[(asked, path)]


def _mounted(path):
    """Return True if the filesystem behind the path answers and is the mount.

    A path under VOLUMES_ROOT must BE a mountpoint. statvfs answers for
    the filesystem that is behind the path at that moment. When a share
    drops, statvfs measures the boot volume and succeeds immediately.
    ismount costs 1 stat and answers the real question (mountpoint_ok).
    """

    os.statvfs(path)
    return mountpoint_ok(path)


def _opens(path):
    """Return True when the folder at the path opens. An OSError goes to the caller.

    For the path of a file, the folder that holds the file opens. The
    open is the test. The entries are not read, because the root of a
    share can hold thousands of folders.
    """

    try:
        with os.scandir(path):
            return True
    except NotADirectoryError:
        with os.scandir(os.path.dirname(path)):
            return True


def _readable(path):
    """Return True if the volume behind the path is mounted and the folder opens."""

    return _mounted(path) and _opens(path)


def volume_mounted(path, timeout=10):
    """Return True if the filesystem behind the path is mounted and answers.

    This is the question of the remount. A volume that is mounted and
    answers needs no remount, also when its folders do not open. A
    force-unmount of such a volume breaks the Plex streams on it.
    """

    return _answer_in_time(_mounted, path, timeout)


def volume_alive(path, timeout=10):
    """Return True if the volume behind the path can be read in the timeout.

    Invariant: a volume that this function calls alive can be read. The
    volume must be mounted, it must answer, and the folder at the path
    must open. For the path of a file, that is the folder of the file.

    The stat calls of a mounted share can answer while no folder on it
    opens. For example, macOS holds each open of a file on a network
    volume while a privacy prompt waits on the screen. Then a job that
    asks only the stat calls starts work that cannot read a file.

    Without the mountpoint test, a dropped share reads as alive. The
    Plex refresh would scan an empty tree and empty the trash behind it.
    """

    return _answer_in_time(_readable, path, timeout)


def _monitored_paths(config):
    """Return the configured directories whose volumes the health checks
    watch.
    """

    return (
        config["MEDIA_LOCATION"],
        config["IMPORT_DIR"],
        config["MOVIE_LIBRARY"],
        config["TV_LIBRARY"],
        config["REJECTS_DIR"],
        config["STAGING_DIR"],
        config["HELD_DIR"],
        config["DB_BACKUP_DIR"],
        os.path.dirname(config["LOG_FILE"]),
    )


def missing_volumes(config):
    """Return the mountpoints under /Volumes that must be present but cannot be read."""

    missing = []
    checked = set()
    for path in _monitored_paths(config):
        if not path.startswith(VOLUMES_ROOT + os.sep):
            continue
        mount = "/".join(path.split("/")[:3])
        if mount in checked:
            continue
        checked.add(mount)
        if not volume_alive(mount):
            missing.append(mount)
    return sorted(missing)


def disk_health(config, dead_mounts=None):
    """Report the usage of each distinct volume behind the directories of the app.

    dead_mounts is the answer of missing_volumes, if the caller has it
    already. Each probe of a held volume can take its full timeout."""

    alert_free_bytes = get_setting("DISK_ALERT_FREE_GB", config) * 1024**3
    if dead_mounts is None:
        dead_mounts = missing_volumes(config)
    volumes = {}
    for path in _monitored_paths(config):
        # A dead network mount can hang stat calls. Report it through
        # missing_volumes. Do not risk a hang on a gauge.

        if any(path.startswith(mount) for mount in dead_mounts):
            continue
        if not os.path.isdir(path):
            continue
        device = os.stat(path).st_dev
        if device in volumes:
            continue

        # Walk up to the mountpoint. Then the gauge label is the volume,
        # not the configured directory that found it first.

        mount = path
        while (
            mount != os.path.dirname(mount)
            and os.stat(os.path.dirname(mount)).st_dev == device
        ):
            mount = os.path.dirname(mount)

        usage = shutil.disk_usage(mount)
        percent = round(usage.used / usage.total * 100, 1)
        volumes[device] = {
            "mount": mount,
            "percent": percent,
            "free": _human_size(usage.free),
            "total": _human_size(usage.total),
            "color": (
                "danger" if percent >= 95 else "warning" if percent >= 90 else "success"
            ),
            # The library volumes are almost full by design. Thus, alert
            # on the absolute free space that imports and conversions need,
            # not on the percentage.
            "ok": usage.free >= alert_free_bytes,
        }

    return sorted(volumes.values(), key=lambda volume: volume["mount"])


def backup_health(config):
    """Report when Fitzflix made the newest database backup."""

    backups = glob.glob(os.path.join(config["DB_BACKUP_DIR"], "*.sql.gz"))
    newest = max((os.path.getmtime(path) for path in backups), default=None)
    if newest is None:
        return {"ok": False, "last": None}
    last = datetime.fromtimestamp(newest, tz=timezone.utc)
    age_hours = (datetime.now(timezone.utc) - last).total_seconds() / 3600
    return {"ok": age_hours <= BACKUP_STALE_HOURS, "last": last}


# The watcher count of the last supervisor status that answered. A
# timeout of supervisorctl keeps it.

EXPECTED_WATCHERS_KEY = "fitzflix:health:expected-watchers"


def expected_watchers(connection, config, status=READ_STATUS):
    """Return the number of import-directory watchers that should be alive.

        Under supervisor, it is the numprocs of the import program. A manual
        layout runs plain rq workers with no observer. Then it is 0.
        A supervisorctl that timed out or answered nothing is not a manual
        layout. Then the count of the last answer stays, with a warning.
    Before, a supervisor fault hid a blind pipeline.
        status is a supervisor status that the caller already read."""

    if status is READ_STATUS:
        status = _supervisor_status(config)
    if status is not None:
        count = PROGRAM_COUNTS.get("fitzflix-import", 1)
        try:
            connection.set(EXPECTED_WATCHERS_KEY, count)
        except Exception:
            pass
        return count
    try:
        remembered = connection.get(EXPECTED_WATCHERS_KEY)
    except Exception:
        remembered = None
    if remembered is None:
        return 0
    current_app.logger.warning(
        "The supervisor status is not available. The health check expects "
        "the import-directory watchers of the last status"
    )
    return int(remembered)


def observer_health(connection, expected=None):
    """Count the processes with a live import-directory observer heartbeat.

    Only the import-program workers watch. supervisor.py limits the
    observer to them. Thus, the default expected count is the numprocs
    of that program. The callers give expected_watchers.
    """

    watchers = sum(1 for _ in connection.scan_iter(f"{OBSERVER_KEY_PREFIX}*"))
    if expected is None:
        expected = PROGRAM_COUNTS.get("fitzflix-import", 1)
    return {"ok": watchers >= expected, "watchers": watchers, "expected": expected}


def scheduler_health(connection):
    """Report if the recurring-jobs process is registered and alive.

    The CronScheduler of rq refreshes its hash with a short TTL. Thus, a
    live key means a live scheduler.py process.
    """

    alive = any(True for _ in connection.scan_iter(f"{SCHEDULER_KEY_PREFIX}*"))
    return {"ok": alive}


def keep_cron_registered(cron):
    """Register the cron scheduler again if a stall lost its registration.

    The hash of the scheduler has a TTL of 120 seconds, and the registry
    sweep drops an entry after 120 seconds with no heartbeat. A longer
    stall (a sleep of the Mac) loses both. The heartbeat cannot add them
    back, and the next save writes a hash with only the cron_jobs field.
    Then the System page fails and the health probe reports a dead
    scheduler. scheduler.py calls this on each tick. Return True after a
    repair."""

    from rq.cron import cron_scheduler_registry

    connection = cron.connection
    whole = connection.hexists(cron.key, "hostname")
    listed = (
        connection.zscore(cron_scheduler_registry.get_registry_key(), cron.name)
        is not None
    )
    if whole and listed:
        return False
    cron.register_birth()
    return True


def repair_worker_registry(connection):
    """List again the live workers that the registry sweep of rq dropped.

    This is the intact-but-unlisted state. The hash of the worker still
    has its queues field and a live heartbeat. But a short key expiry
    removed it from the rq:workers set. A worker joins that set only at
    birth. To add it back is a pure repair with no restart.
    """

    actions = []
    for key in connection.scan_iter("rq:worker:*"):
        if (
            connection.hget(key, "queues")
            and not connection.hget(key, "death")
            and not connection.sismember(Worker.redis_workers_keys, key)
        ):
            connection.sadd(Worker.redis_workers_keys, key)
            actions.append(f"re-listed {key.decode()} in the worker registry")
    return actions


def _supervisor_status(config):
    """Return {process_name: (state, pid)} for the supervisor group, or None."""

    try:
        result = subprocess.run(
            [config["SUPERVISORCTL_BIN"], "status", f"{SUPERVISOR_GROUP}:*"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None

    processes = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith(f"{SUPERVISOR_GROUP}:"):
            pid = None
            if parts[1] == "RUNNING" and len(parts) >= 4 and parts[2] == "pid":
                pid = int(parts[3].rstrip(","))
            processes[parts[0]] = (parts[1], pid)
    return processes or None


def _run_supervisorctl(config, command, process_name):
    """Run a supervisorctl command and return (succeeded, output)."""

    try:
        result = subprocess.run(
            [config["SUPERVISORCTL_BIN"], command, process_name],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    output = result.stdout.strip()
    return result.returncode == 0 and "ERROR" not in output, output


HEAL_COOLDOWN_SECONDS = 3600
HEALED_KEY_PREFIX = "fitzflix:health:healed:"


def heal_worker_processes(connection, config):
    """Start the dead worker processes, and restart the ones that lost their identity.

    There are 2 failure states. The process view of supervisor tells
    them apart:
    - Not RUNNING: the process died and supervisor gave up, or someone
      stopped it. Start it again.
    - RUNNING, but its pid is not attached to a registered rq worker:
      the process is alive, but its Redis registration lost its
      identity. A full key expiry deleted the queues field. No
      supervisor-level check can see this. Only a restart, with a new
      birth registration, can repair it. This function restarts the
      process only while its queues are idle. Thus, it kills no job
      that is in progress.

    This function heals each process at most 1 time per cooldown window.
    Thus, a worker that is really sick cannot cause a restart loop.
    """

    actions = []
    status = _supervisor_status(config)
    if not status:
        current_app.logger.warning(
            "Health: supervisorctl is unavailable, cannot heal worker processes"
        )
        return actions

    registered_pids = set()
    for key in connection.scan_iter("rq:worker:*"):
        pid = connection.hget(key, "pid")
        if pid:
            registered_pids.add(int(pid))

    own_job = get_current_job()
    for process_name, (state, pid) in sorted(status.items()):
        program = process_name.split(":", 1)[1].rsplit("_", 1)[0]
        cooldown_key = f"{HEALED_KEY_PREFIX}{process_name}"

        if state in ("STOPPED", "EXITED", "FATAL"):
            if connection.set(cooldown_key, "1", ex=HEAL_COOLDOWN_SECONDS, nx=True):
                ok, output = _run_supervisorctl(config, "start", process_name)
                actions.append(
                    f"started {process_name} (was {state})"
                    if ok
                    else f"failed to start {process_name} (was {state}): {output}"
                )

        elif (
            state == "RUNNING"
            and pid is not None
            and pid not in registered_pids
            and program in PROGRAM_QUEUES
        ):
            busy = False
            for queue_name in PROGRAM_QUEUES[program]:
                started = StartedJobRegistry(
                    queue_name, connection=connection
                ).get_job_ids()
                if own_job:
                    started = [job_id for job_id in started if job_id != own_job.id]
                if started or connection.llen(f"rq:queue:{queue_name}"):
                    busy = True
            if busy:
                current_app.logger.info(
                    f"Health: {process_name} has no registered rq worker and "
                    f"needs a restart; deferring while its queues are busy"
                )
                continue
            if connection.set(cooldown_key, "1", ex=HEAL_COOLDOWN_SECONDS, nx=True):
                ok, output = _run_supervisorctl(config, "restart", process_name)
                actions.append(
                    f"restarted {process_name} (running, but not registered "
                    f"as an rq worker)"
                    if ok
                    else f"failed to restart {process_name}: {output}"
                )

    return actions


def mount_table():
    """Return the (device, path) pairs of the mount table, or None on a failure."""

    try:
        result = subprocess.run(["mount"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None

    table = []
    for line in result.stdout.splitlines():
        # Example line:
        # `//server@host/TV%20Shows on /Volumes/TV Shows-1 (smbfs, ...)`.
        # Use rsplit on the options. Then a path that contains " (" stays
        # intact.
        device, separator, path = line.rsplit(" (", 1)[0].partition(" on ")
        if separator:
            table.append((device, path))
    return table


def share_mounted_elsewhere(share, mount, table=None):
    """Return the other paths where `share` is mounted now.

    When the SMB session dies, it takes every share with it. macOS
    leaves each mount point behind as a normal directory. A share that
    comes back while its stub is still there goes to a path with a
    suffix, for example /Volumes/TV Shows-1. Finder, an app that touches
    the path, or a person can bring it back. The canonical path stays a
    dead directory on the boot disk.

    A remount cannot free that path while the share is still mounted in
    a different location. Thus, the duplicate must go first. Seen
    live on 2026-08-25: TV Shows and Transcoded both ran at -1 paths for
    approximately 25 minutes. The recovery needed the -1 mount unmounted
    before the remount would go where it was asked to.

    This function examines only the network mounts. A local disk that
    appears in the output of `mount` is not ours to unmount. An SMB
    device reads `//user@host/Share`, with the share name URL-encoded.
    An NFS device reads `host:/export/Share`, with the share name
    literal. The session collapse that caused this function
    occurred during an NFS test. The SMB-only match could not see the
    NFS duplicates. table is the output of mount_table, if the caller
    has it already.
    """

    table = mount_table() if table is None else table
    elsewhere = []
    for device, path in table or ():
        if device.startswith("//"):
            name = unquote(device.rsplit("/", 1)[-1])
        elif ":" in device and device.partition(":")[2].startswith("/"):
            name = device.partition(":")[2].rstrip("/").rsplit("/", 1)[-1]
        else:
            continue
        if name == share and path != mount:
            elsewhere.append(path)

    return elsewhere


def heal_mounts(dead_mounts, connection, config):
    """Try to remount the dead network volumes and return the actions taken.

    This function force-unmounts a half-dead mountpoint first. Then it
    remounts the volume through the user session. The `mount volume`
    command of osascript authenticates from the keychain. NFS URLs need
    no credentials. The remount URL of each share comes from
    MOUNT_URLS, keyed by the mount-point name. These are per-share URLs,
    not a server prefix, because the NFS exports are on different volume
    roots. When the map is empty, this function only alerts. It reports
    a dead share that is absent from a configured map. A silent skip
    would hide why the share never heals.
    """

    actions = []
    mount_urls = config.get("MOUNT_URLS") or {}
    if not mount_urls:
        return actions

    for mount in dead_mounts:
        cooldown_key = f"{HEALED_KEY_PREFIX}mount:{mount}"
        if not connection.set(cooldown_key, "1", ex=HEAL_COOLDOWN_SECONDS, nx=True):
            continue

        # AutoMounter brings a dropped share back in approximately 2
        # seconds. The probe can see the drop before that. A force-unmount
        # of the healthy share then breaks the Plex streams and the
        # library copies on it.

        # The share is healthy. It must not hold the cooldown. A real
        # death some minutes later still gets its heal.

        if volume_alive(mount):
            connection.delete(cooldown_key)
            actions.append(f"{mount} came back on its own")
            continue

        # The question that permits the force-unmount must get an answer
        # from now. A probe that hangs since an earlier health check can
        # unmount a share that came back. The probe that opens the
        # folder stays. A share that does not open comes here in each
        # health check, and each new probe of it leaves a thread.

        _forget_probes(mount, _mounted)

        # A share that is mounted and answers gets no remount. A remount
        # does not remove the cause that keeps its folders closed. The
        # force-unmount below would break the Plex streams on a healthy
        # share. The health check reports the share. 1 slow answer must
        # not unmount a share. Thus, a second question gives a failed
        # answer a new probe, and it gives a slow answer more time. A
        # probe that hangs for longer than the 2 timeouts is not a slow
        # answer.

        if volume_mounted(mount) or volume_mounted(mount, timeout=20):
            connection.delete(cooldown_key)
            continue

        share = os.path.basename(mount)
        url = mount_urls.get(share)
        if url is None:
            actions.append(
                f"no MOUNT_URLS entry for {share}, so not attempting to "
                f"remount {mount}"
            )
            continue
        # The mount table tells if the path is a mountpoint. A dead
        # NFS mount answers ENXIO or ETIMEDOUT to lstat, and ismount
        # reads that as "not a mountpoint". ismount is the fallback when
        # the table cannot be read.

        table = mount_table()
        if table is None:
            mounted = os.path.ismount(mount)
        else:
            mounted = any(path == mount for _, path in table)
        if mounted:
            # The volume is still mounted but dead. Unmount it before the
            # remount. The condition is a mountpoint, not isdir.
            # The leftover-directory case now reaches here. There is
            # nothing to unmount then. A force-unmount of a path that is
            # not a mountpoint is a hazard. Do not make it possible.
            try:
                subprocess.run(
                    ["diskutil", "unmount", "force", mount],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass

        for duplicate in share_mounted_elsewhere(share, mount, table):
            # Try a clean unmount first. The duplicate is usually a
            # healthy mount with readers on it. Plex streams from these
            # shares. Thus, force is the last resort, not the first step.
            # But to keep the duplicate is worse than to interrupt it.
            # Every config path stays pointed at an empty directory on the
            # boot disk. A STAGING_DIR that points there fills the boot
            # disk.
            freed = False
            for command in (
                ["diskutil", "unmount", duplicate],
                ["diskutil", "unmount", "force", duplicate],
            ):
                try:
                    outcome = subprocess.run(
                        command, capture_output=True, text=True, timeout=60
                    )
                except (OSError, subprocess.TimeoutExpired):
                    continue
                if outcome.returncode == 0:
                    freed = True
                    actions.append(f"unmounted {duplicate} to free {mount}")
                    break

            if not freed:
                actions.append(
                    f"failed to unmount {duplicate}, which is holding the "
                    f"share {mount} needs"
                )

        try:
            result = subprocess.run(
                ["osascript", "-e", f'mount volume "{url}"'],
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            # The text of the error holds the command and the URL. A URL
            # with userinfo would reach the log and the health mail.
            # Thus, only the type of the error goes.
            actions.append(f"failed to remount {mount}: {type(e).__name__}")
            continue

        # The answer must come from the new mount.

        _forget_probes(mount)
        if result.returncode == 0 and volume_alive(mount):
            actions.append(f"remounted {mount}")
        else:
            reason = (
                result.stderr.strip().replace(url, "the MOUNT_URLS entry")
                or "still dead"
            )

            # Name the location where the share went. Then "still dead"
            # becomes something that a person can act on without a search.

            stranded = share_mounted_elsewhere(share, mount)
            if stranded:
                reason = f"{reason}. The share is mounted at {', '.join(stranded)}"

            actions.append(f"failed to remount {mount}: {reason}")

    return actions


def probe_health(connection):
    """Return the latest external-service probe results that health_probe wrote."""

    results = []
    for service, raw in sorted(connection.hgetall(PROBES_KEY).items()):
        result = json.loads(raw)
        result["service"] = service.decode()
        result["checked"] = datetime.fromisoformat(result["checked"])
        results.append(result)
    return results


def open_health_issues(connection):
    """Return the messages of the open problems that health_probe stored.

    The messages come in the order of their conditions. This has no guard
    for a Redis fault. In a Redis outage, the ping of system_health fails
    before this read. Thus, an empty list means that no problem is open.

    The list is as old as the last run of health_probe that reached its
    end. A run that raises at its mail keeps the list of the run before."""

    return [
        message.decode("utf-8", "replace")
        for condition, message in sorted(connection.hgetall(ISSUES_KEY).items())
    ]


def system_health(flask_app):
    """Collect the metrics that the system health card of the admin page shows.

    Everything here reads Redis or the local filesystem. The
    external-service results come from the Redis hash that the
    health_probe task maintains. Thus, the render of the card never makes
    a network call. The card lists the open problems of health_probe.
    """

    # Lazy import: app.media.missing_files imports missing_volumes from here

    from app.archive.moves import pending_archive_moves
    from app.media.manual_imports import pending_count
    from app.media.missing_files import missing_best_summary

    started = time.perf_counter()
    flask_app.redis.ping()
    redis_ms = round((time.perf_counter() - started) * 1000, 1)

    started = time.perf_counter()
    db.session.execute(text("SELECT 1"))
    db_ms = round((time.perf_counter() - started) * 1000, 1)

    # 1 supervisorctl run for each render. The 5 second poll of
    # /system/metrics renders this too.

    status = _supervisor_status(flask_app.config)

    # 1 probe of the volumes for each render, for the same reason.

    missing_mounts = missing_volumes(flask_app.config)
    return {
        "redis_ms": redis_ms,
        "db_ms": db_ms,
        "workers": worker_health(
            flask_app.redis,
            expected_workers(flask_app.config, flask_app.redis, status=status),
        ),
        "disks": disk_health(flask_app.config, missing_mounts),
        "missing_mounts": missing_mounts,
        "backup": backup_health(flask_app.config),
        "observer": observer_health(
            flask_app.redis,
            expected_watchers(flask_app.redis, flask_app.config, status=status),
        ),
        "scheduler": scheduler_health(flask_app.redis),
        "probes": probe_health(flask_app.redis),
        "open_issues": open_health_issues(flask_app.redis),
        "missing_best": missing_best_summary(flask_app.redis),
        "manual_imports": pending_count(flask_app.redis),
        "held_imports": HeldImport.query.count(),
        "archive_moves": pending_archive_moves(),
    }


def _rotate_log(log_file, retention_days):
    """Archive one log file and delete its archives older than the retention window.

    Return (archive, deleted). The archive is None when the file is
    absent or empty."""

    archived = None
    if os.path.isfile(log_file) and os.path.getsize(log_file) > 0:
        stamp = datetime.now().strftime("%Y-%m-%d")
        archive = f"{log_file}.{stamp}"
        if os.path.exists(archive) or os.path.exists(f"{archive}.gz"):
            # The log was already rotated today. Add a timestamp. Do
            # not overwrite.
            stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
            archive = f"{log_file}.{stamp}"

        os.rename(log_file, archive)
        with open(archive, "rb") as source, gzip.open(f"{archive}.gz", "wb") as target:
            shutil.copyfileobj(source, target)
        os.remove(archive)
        archived = f"{archive}.gz"

    cutoff = datetime.now() - timedelta(days=retention_days)
    deleted = []
    for path in sorted(glob.glob(f"{log_file}.*.gz")):
        if datetime.fromtimestamp(os.path.getmtime(path)) < cutoff:
            os.remove(path)
            deleted.append(os.path.basename(path))
    return archived, deleted


def rotate_logs():
    """Archive the current log files and delete the archives older than the retention window.

    This task renames each log file with a date suffix and compresses it
    with gzip. Every process writes through a WatchedFileHandler. Thus,
    each process opens the new log file on its next write. This task
    deletes the archives older than LOG_RETENTION_DAYS. The files are
    the application log and the access log of the web process.
    """

    with app.app_context():
        log_file = current_app.config["LOG_FILE"]
        retention_days = current_app.config["LOG_RETENTION_DAYS"]

        for path in (log_file, access_log_path(log_file)):
            archived, deleted = _rotate_log(path, retention_days)
            current_app.logger.info(
                f"Rotated {os.path.basename(path)}: "
                f"archived {os.path.basename(archived) if archived else 'nothing'}, "
                f"deleted {len(deleted)} archive(s) older than {retention_days} days"
                f"{' ' + str(deleted) if deleted else ''}"
            )


def _prune_backup_versions(client, bucket, prefix, cutoff, keep):
    """Delete the backup versions older than cutoff, and the bare delete markers.

    This returns the keys that lost a current version. A noncurrent
    version and a delete marker have no other cleanup on this prefix."""

    versions = []
    markers = []
    paginator = client.get_paginator("list_object_versions")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        versions.extend(page.get("Versions", []))
        markers.extend(page.get("DeleteMarkers", []))

    doomed = []
    removed_keys = []
    left = set()
    for version in versions:
        if version["Key"] not in keep and version["LastModified"] < cutoff:
            doomed.append({"Key": version["Key"], "VersionId": version["VersionId"]})
            if version.get("IsLatest"):
                removed_keys.append(version["Key"])
        else:
            left.add(version["Key"])
    for marker in markers:
        if marker["Key"] not in left:
            doomed.append({"Key": marker["Key"], "VersionId": marker["VersionId"]})
    s3_layout.delete_versions(client, bucket, doomed)
    return removed_keys


def backup_database():
    """Dump the database to a compressed backup and delete the old backups.

    The media files are archived at AWS. But the database exists only
    here. It holds the reviews, the Criterion details, and the shopping
    priorities. Thus, it gets a nightly dump with its own retention
    window. This task also copies each dump to the S3 bucket. Thus, a
    machine failure cannot destroy the database and its backups
    together. The task deletes the remote copies on the same retention
    window.
    """

    with app.app_context():
        backup_dir = current_app.config["DB_BACKUP_DIR"]
        retention_days = current_app.config["DB_BACKUP_RETENTION_DAYS"]
        url = make_url(current_app.config["SQLALCHEMY_DATABASE_URI"])

        os.makedirs(backup_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d")
        backup_file = os.path.join(backup_dir, f"{url.database}-{stamp}.sql.gz")
        if os.path.exists(backup_file):
            # The database was already backed up today. Add a timestamp.
            # Do not overwrite.
            stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
            backup_file = os.path.join(backup_dir, f"{url.database}-{stamp}.sql.gz")

        command = [
            current_app.config["MYSQLDUMP_BIN"],
            "--single-transaction",
            f"--user={url.username}",
        ]
        if url.host:
            command.append(f"--host={url.host}")
        if url.port:
            command.append(f"--port={url.port}")
        command.append(url.database)

        # Pass the password through the environment. Then it does not
        # appear in the process list.

        env = dict(os.environ)
        if url.password:
            env["MYSQL_PWD"] = url.password

        # stderr goes to a temporary file, not a pipe. The pipe was
        # read only after stdout ended. Warnings that fill the pipe
        # buffer then stopped mysqldump, and the backup never ended.

        try:
            with gzip.open(
                backup_file, "wb"
            ) as target, tempfile.TemporaryFile() as errors:
                dump = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=errors,
                    env=env,
                )
                shutil.copyfileobj(dump.stdout, target)
                dump.stdout.close()
                returncode = dump.wait()
                errors.seek(0)
                stderr = errors.read().decode("utf-8", "replace")
                if returncode != 0:
                    raise RuntimeError(
                        f"mysqldump exited {dump.returncode}: {stderr[:300]}"
                    )

        except Exception:
            # Do not leave a partial backup that looks like a good one.
            if os.path.exists(backup_file):
                os.remove(backup_file)
            raise

        size_mb = round(os.path.getsize(backup_file) / 1024 / 1024, 1)

        # Copy the backup to the S3 bucket. The backup prefix is outside
        # AWS_UNTOUCHED_PREFIX. Thus, the S3 sync task never touches it
        # when it deletes the unreferenced media keys.

        uploaded_key = None
        env_key = None
        remote_deleted = []
        if current_app.config["AWS_BUCKET"]:
            # Import here, because app.media.videos imports this module.

            backup_prefix = current_app.config["AWS_BACKUP_PREFIX"]
            uploaded_key = f"{backup_prefix}/{os.path.basename(backup_file)}"
            client = aws_clients.aws_s3_client(with_retries=True)
            client.upload_file(
                backup_file, current_app.config["AWS_BUCKET"], uploaded_key
            )
            current_app.logger.info(
                f"Uploaded '{backup_file}' to "
                f"'s3://{os.path.join(current_app.config['AWS_BUCKET'], uploaded_key)}'"
            )

            # Back up the environment file too. It is the one configuration
            # that exists nowhere else. Encrypt it with BACKUP_PASSPHRASE.
            # Keep the passphrase in a password manager. It is the key
            # that recovers everything else.

            env_file = current_app.config["ENV_FILE"]
            if not current_app.config["BACKUP_PASSPHRASE"]:
                current_app.logger.info(
                    "BACKUP_PASSPHRASE is not set, "
                    "so the environment file is not being backed up"
                )
            elif os.path.isfile(env_file):
                encrypted_file = os.path.join(backup_dir, f".dotenv-{stamp}.enc")
                subprocess.run(
                    [
                        "openssl",
                        "enc",
                        "-aes-256-cbc",
                        "-pbkdf2",
                        "-iter",
                        "200000",
                        "-salt",
                        "-in",
                        env_file,
                        "-out",
                        encrypted_file,
                        "-pass",
                        "env:BACKUP_PASSPHRASE",
                    ],
                    check=True,
                    capture_output=True,
                    env={
                        **os.environ,
                        "BACKUP_PASSPHRASE": current_app.config["BACKUP_PASSPHRASE"],
                    },
                )
                env_key = f"{backup_prefix}/dotenv-{stamp}.enc"
                client.upload_file(
                    encrypted_file, current_app.config["AWS_BUCKET"], env_key
                )
                os.remove(encrypted_file)
                current_app.logger.info(
                    f"Uploaded the encrypted environment file as '{env_key}'"
                )

            # Mirror the custom posters to S3. They are user-created
            # artwork that exists only on this machine. The task uploads
            # the new and changed files. It removes the remote copies of
            # the deleted files. The prefix is outside AWS_BACKUP_PREFIX.
            # Thus, the retention cleanup never touches it.

            posters_dir = current_app.config["CUSTOM_ARTWORK_DIR"]
            posters_prefix = current_app.config["AWS_CUSTOM_POSTERS_PREFIX"]
            posters_uploaded = 0
            posters_deleted = 0
            if os.path.isdir(posters_dir):
                remote_posters = {
                    object["Key"]: object["Size"]
                    for object in aws_clients.get_matching_s3_objects(
                        current_app.config["AWS_BUCKET"],
                        prefix=f"{posters_prefix}/",
                    )
                }
                local_keys = set()
                for dirpath, dirnames, filenames in os.walk(posters_dir):
                    dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                    for name in filenames:
                        if name.startswith("."):
                            continue
                        full_path = os.path.join(dirpath, name)
                        key = (
                            f"{posters_prefix}/"
                            f"{os.path.relpath(full_path, posters_dir)}"
                        )
                        local_keys.add(key)
                        if remote_posters.get(key) != os.path.getsize(full_path):
                            client.upload_file(
                                full_path, current_app.config["AWS_BUCKET"], key
                            )
                            posters_uploaded += 1
                for key in remote_posters:
                    if key not in local_keys:
                        s3_layout.delete(client, current_app.config["AWS_BUCKET"], key)
                        posters_deleted += 1
                if posters_uploaded or posters_deleted:
                    current_app.logger.info(
                        f"Custom posters synced to S3: "
                        f"{posters_uploaded} uploaded, {posters_deleted} removed"
                    )

            # Delete the remote backups older than the retention window.
            # The bucket keeps versions. A delete without a version id
            # only adds a delete marker, and the dump stays in S3 Standard.
            # Thus, this deletes each old version. Then it deletes
            # each delete marker that has no version left behind it. That
            # also removes the versions that the earlier runs left.

            remote_deleted.extend(
                _prune_backup_versions(
                    client,
                    current_app.config["AWS_BUCKET"],
                    f"{backup_prefix}/",
                    datetime.now(timezone.utc) - timedelta(days=retention_days),
                    # The env backup of this run stays too, whatever the
                    # clocks say.
                    keep={uploaded_key, env_key, f"{backup_prefix}/"} - {None},
                )
            )

        cutoff = datetime.now() - timedelta(days=retention_days)
        deleted = []
        for path in sorted(glob.glob(os.path.join(backup_dir, "*.sql.gz"))):
            if path != backup_file and (
                datetime.fromtimestamp(os.path.getmtime(path)) < cutoff
            ):
                os.remove(path)
                deleted.append(os.path.basename(path))

        current_app.logger.info(
            f"Backed up the database to {os.path.basename(backup_file)} "
            f"({size_mb} MB)"
            f"{f', uploaded to AWS as {uploaded_key!r}' if uploaded_key else ''}, "
            f"deleted {len(deleted)} local backup(s) and {len(remote_deleted)} "
            f"remote backup(s) older than {retention_days} days"
            f"{' ' + str(deleted + remote_deleted) if deleted or remote_deleted else ''}"
        )
        return True


RESTORE_CHECK_DATABASE = "fitzflix_restore_check"

# The restored row counts of these tables prove that the dump holds the
# real library. A nightly dump can be slightly behind the live growth.
# Thus, the tolerance below.

RESTORE_CHECK_TABLES = ("movie", "file", "tv_series", "user", "user_movie_review")
RESTORE_CHECK_TOLERANCE = 0.9

# The time limits of the mysql program in the drill, in seconds. The
# whole drill of Nov 1 2026 took 35 seconds. A limit stops a wait before
# the time limit of the job, and the job then reports it.

RESTORE_MYSQL_TIMEOUT = 15 * 60
DROP_MYSQL_TIMEOUT = 2 * 60


def _newest_backup_key(objects, database):
    """Return the most recent database dump in a backup-prefix S3 listing."""

    dumps = [
        object
        for object in objects
        if os.path.basename(object["Key"]).startswith(f"{database}-")
        and object["Key"].endswith(".sql.gz")
    ]
    if not dumps:
        return None
    return max(dumps, key=lambda object: object["LastModified"])["Key"]


def restore_drill():
    """Prove that the offsite database backup restores.

    This task downloads the newest dump from S3. It deliberately does
    not use the local copy. The drill verifies what a disaster recovery
    would really use. It loads the dump into a scratch database. It
    compares the restored contents with the live database. The scratch
    database needs a one-time grant:

        GRANT ALL PRIVILEGES ON `fitzflix_restore_check`.* TO '<user>'@'localhost';

    A failure raises. Then the job goes to the failed-tasks page, and
    Fitzflix emails the error.
    """

    with app.app_context():
        if not current_app.config["AWS_BUCKET"]:
            current_app.logger.info("AWS is not configured, skipping the restore drill")
            return True

        # Import here, because app.media.videos imports this module.

        url = make_url(current_app.config["SQLALCHEMY_DATABASE_URI"])
        backup_prefix = current_app.config["AWS_BACKUP_PREFIX"]

        key = _newest_backup_key(
            aws_clients.get_matching_s3_objects(
                current_app.config["AWS_BUCKET"], prefix=f"{backup_prefix}/"
            ),
            url.database,
        )
        if key is None:
            raise RuntimeError(
                f"Restore drill failed: no database dumps found under "
                f"'{backup_prefix}/' in S3"
            )

        download_path = os.path.join(
            current_app.config["DB_BACKUP_DIR"], ".restore-drill.sql.gz"
        )
        os.makedirs(current_app.config["DB_BACKUP_DIR"], exist_ok=True)
        client = aws_clients.aws_s3_client(with_retries=True)
        client.download_file(current_app.config["AWS_BUCKET"], key, download_path)

        mysql_env = dict(os.environ)
        if url.password:
            mysql_env["MYSQL_PWD"] = url.password
        mysql_command = [
            current_app.config["MYSQL_BIN"],
            f"--user={url.username}",
        ]
        if url.host:
            mysql_command.append(f"--host={url.host}")
        if url.port:
            mysql_command.append(f"--port={url.port}")

        def run_mysql(arguments, timeout, **kwargs):
            """Run the mysql program with a time limit. A failure raises."""

            return subprocess.run(
                mysql_command + arguments,
                env=mysql_env,
                check=True,
                capture_output=True,
                timeout=timeout,
                **kwargs,
            )

        try:
            run_mysql(
                [
                    "-e",
                    f"DROP DATABASE IF EXISTS {RESTORE_CHECK_DATABASE}; "
                    f"CREATE DATABASE {RESTORE_CHECK_DATABASE}",
                ],
                DROP_MYSQL_TIMEOUT,
            )
            with gzip.open(download_path, "rb") as f:
                run_mysql(
                    [RESTORE_CHECK_DATABASE], RESTORE_MYSQL_TIMEOUT, input=f.read()
                )

            # The restored schema must be at a migration state.

            version = db.session.execute(
                text(
                    f"SELECT version_num "
                    f"FROM {RESTORE_CHECK_DATABASE}.alembic_version"
                )
            ).scalar()
            if not version:
                raise RuntimeError(
                    "Restore drill failed: the restored database has no "
                    "alembic_version"
                )

            # The restored row counts must be close to the live counts.

            summary = []
            for table in RESTORE_CHECK_TABLES:
                live = db.session.execute(
                    text(f"SELECT COUNT(*) FROM `{table}`")
                ).scalar()
                restored = db.session.execute(
                    text(f"SELECT COUNT(*) " f"FROM {RESTORE_CHECK_DATABASE}.`{table}`")
                ).scalar()
                if restored < int(live * RESTORE_CHECK_TOLERANCE) or (
                    live > 0 and restored == 0
                ):
                    raise RuntimeError(
                        f"Restore drill failed: '{table}' restored "
                        f"{restored} row(s) but the live table has {live}"
                    )
                summary.append(f"{table} {restored}/{live}")

            current_app.logger.info(
                f"Restore drill passed: '{key}' restored at migration "
                f"{version} ({', '.join(summary)})"
            )

        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            stderr = (e.stderr or b"").decode("utf-8", "replace")[:300]
            current_app.logger.error(
                f"Restore drill failed running mysql ({type(e).__name__}): {stderr}"
            )
            raise

        finally:
            # The reads above keep a transaction open. It holds a lock on
            # each scratch table that it read, and the DROP on the other
            # connection waits for these locks. Thus, the drill ends it
            # first.

            try:
                db.session.rollback()
            except SQLAlchemyError as e:
                current_app.logger.warning(
                    f"Restore drill could not end its read transaction: {e}"
                )

            # Only a failure of the DROP stops here. The time limit of
            # the job is not one of these errors. Thus, it ends the job.

            try:
                run_mysql(
                    ["-e", f"DROP DATABASE IF EXISTS {RESTORE_CHECK_DATABASE}"],
                    DROP_MYSQL_TIMEOUT,
                )
            except (subprocess.SubprocessError, OSError) as e:
                current_app.logger.warning(
                    f"Restore drill could not drop the scratch database "
                    f"{RESTORE_CHECK_DATABASE}: {type(e).__name__}"
                )
            try:
                os.remove(download_path)
            except OSError:
                pass

        return True


ORPHAN_MAX_AGE_DAYS = 7

# macOS puts its own dot-prefixed metadata (Finder, AppleDouble) in these
# directories. None of it is a pipeline leftover. Thus, it stays as it is.

ORPHAN_IGNORED_NAMES = {".DS_Store", ".localized"}
ORPHAN_IGNORED_PREFIXES = ("._",)

# A restored copy whose import name stayed taken waits under its staging
# name for the admin. The age of the file does not make it a
# leftover. Thus, the file pass keeps it. An unfinished download under
# the same prefix is a leftover. A CloudFront partial has an
# ETag sidecar until it is complete. An S3 partial has the temporary
# suffix of s3transfer, a dot and 8 hex digits.

ORPHAN_KEPT_PREFIXES = (".restore-",)
ETAG_SIDECAR_SUFFIX = ".etag"
S3TRANSFER_TEMP_SUFFIX = re.compile(r"\.[0-9a-fA-F]{8}$")


# A complete copy of a modified/ or transcoded/ key goes straight into
# the library. Its chain or the next SQS delivery of its message places
# it. Each round of a chain writes the sidecar again. A chain waits for
# a volume for 1 day at most. A copy whose sidecar is older than this
# has no owner any more, and the sweep removes it. A pending
# restore on a File row that is older than this ends too.

DIRECT_RESTORE_COPY_MAX_AGE_DAYS = 14


def _direct_restore_name(name):
    """Return True if a .restore- name is the copy of a modified/ or transcoded/ key."""

    config = current_app.config
    return name.startswith(
        tuple(
            f".restore-{config[prefix].strip('/')}-"
            for prefix in ("AWS_MODIFIED_PREFIX", "AWS_TRANSCODED_PREFIX")
        )
    )


def _ownerless_direct_restore(dirpath, copy):
    """Return True if a complete direct-restore copy is too old to have an owner.

    The age comes from the sidecar, which each round of a chain writes
    again. A copy with no sidecar uses its own modification time."""

    if not _direct_restore_name(copy):
        return False
    path = os.path.join(dirpath, copy)
    for stamped in (path + ETAG_SIDECAR_SUFFIX, path):
        try:
            stamp = os.stat(stamped).st_mtime
        except OSError:
            continue
        return stamp < time.time() - DIRECT_RESTORE_COPY_MAX_AGE_DAYS * 86400
    return False


def _kept_restore_copy(dirpath, name):
    """Return True if a.restore- file is a complete restored copy.

    A complete copy stays for its placement or for the admin. A partial
    download and its ETag sidecar are leftovers like the other hidden
    partial files. A complete copy of a modified/ or transcoded/ key
    whose sidecar is older than DIRECT_RESTORE_COPY_MAX_AGE_DAYS is a
    leftover too."""

    if not name.startswith(ORPHAN_KEPT_PREFIXES):
        return False
    if S3TRANSFER_TEMP_SUFFIX.search(name):
        return False
    if name.endswith(ETAG_SIDECAR_SUFFIX):
        # The sidecar of a complete copy stays with its copy.
        copy = name[: -len(ETAG_SIDECAR_SUFFIX)]
        complete = os.path.exists(os.path.join(dirpath, copy)) and _complete_copy(
            dirpath, copy, read_partial_sidecar
        )
    else:
        copy = name
        complete = not os.path.exists(
            os.path.join(dirpath, name + ETAG_SIDECAR_SUFFIX)
        ) or _complete_copy(dirpath, name, read_partial_sidecar)
    return complete and not _ownerless_direct_restore(dirpath, copy)


def _complete_copy(dirpath, name, read_partial_sidecar):
    """Return True if a copy has the object size that its sidecar records.

    The removal of a sidecar can fail after a complete download. The
    size then shows that the copy is complete."""

    path = os.path.join(dirpath, name)
    _, size = read_partial_sidecar(path)
    try:
        return bool(size) and os.path.getsize(path) == size
    except OSError:
        return False


# These are the contents that a directory can hold and still count as
# removable leftovers (specified by Glenn): the @eaDir metadata trees of
# Synology, macOS metadata, and stray image files. An example is a
# custom poster that stayed after its film moved away. The image cap
# prevents the sweep from deleting something that looks like a
# deliberate picture collection.

SYNOLOGY_METADATA_DIRNAME = "@eaDir"
ORPHAN_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tbn"}
ORPHAN_JUNK_FILE_CAP = 25


def _leftover_junk_scan(path, cutoff):
    """Return (junk_only, file_count) for the contents under `path`.

    junk_only is True if everything under `path` is leftover junk: @eaDir
    trees, macOS metadata, and at most ORPHAN_JUNK_FILE_CAP old image
    files. file_count is the number of non-Synology files that a
    clearance would remove.

    Anything else keeps the folder alive. So does a recent image, for
    example a poster that someone placed a moment ago. So does a recent
    subdirectory. So does an image count above the cap, because that is
    a picture collection, not a leftover. An @eaDir subtree is junk as a
    whole. This function does not check the age of its contents and does
    not count them. Synology rewrites them on its own schedule. That must
    not keep a dead folder alive forever.
    """

    junk_files = 0
    images = 0
    for dirpath, dirnames, filenames in os.walk(path):
        kept = []
        for name in dirnames:
            if name == SYNOLOGY_METADATA_DIRNAME:
                continue
            try:
                if os.stat(os.path.join(dirpath, name)).st_mtime > cutoff:
                    return False, 0
            except OSError:
                return False, 0
            kept.append(name)
        dirnames[:] = kept
        for name in filenames:
            if name in ORPHAN_IGNORED_NAMES or name.startswith(ORPHAN_IGNORED_PREFIXES):
                junk_files += 1
                continue
            extension = os.path.splitext(name)[1].lower()
            if extension in ORPHAN_IMAGE_EXTENSIONS and not name.startswith("."):
                try:
                    if os.stat(os.path.join(dirpath, name)).st_mtime > cutoff:
                        return False, 0
                except OSError:
                    return False, 0
                images += 1
                junk_files += 1
                if images > ORPHAN_JUNK_FILE_CAP:
                    return False, 0
                continue
            return False, 0
    return True, junk_files


def clear_leftover_directory(path):
    """Remove a directory that a delete or a rename emptied of media.

    This function removes the directory only when all its remaining
    contents are leftover junk. Examples are the poster art placed next
    to a film for Plex, OS metadata, and @eaDir trees. Then it climbs
    toward the library root and clears the junk-only parents. This is
    the same way that os.removedirs climbs the empty parents. Unlike the
    directory pass of the weekly sweep, there is no age condition. The
    caller deleted or moved the media of the folder on purpose. Thus, a
    poster-only shell is already known to be a shell. Anything that is
    not junk keeps the folder alive, and everything above it. The
    configured roots themselves never fall. This function refuses a
    path that is outside the roots. It returns the removed directories,
    deepest first.
    """

    config = current_app.config
    roots = {
        os.path.realpath(config[name])
        for name in (
            "LIBRARY_DIR",
            "STAGING_DIR",
            "MOVIE_LIBRARY",
            "TV_LIBRARY",
            "IMPORT_DIR",
            "REJECTS_DIR",
            "HELD_DIR",
        )
        if config.get(name)
    }
    removed = []
    current = os.path.realpath(path)
    while (
        current not in roots
        and any(current.startswith(root + os.sep) for root in roots)
        and os.path.isdir(current)
    ):
        junk_only, junk_files = _leftover_junk_scan(current, float("inf"))
        if not junk_only:
            break
        try:
            if junk_files:
                shutil.rmtree(current)
            else:
                os.rmdir(current)
        except OSError as e:
            current_app.logger.warning(
                f"'{current}' Couldn't clear leftover directory: {e}"
            )
            break
        current_app.logger.info(f"'{current}' Cleared leftover directory")
        removed.append(current)
        current = os.path.dirname(current)
    return removed


def cleanup_orphaned_files():
    """Delete the hidden partial files that failed tasks left behind.

    This task also drops the leftover scratch database of a failed
    restore drill. Every pipeline stage that moves media writes it under
    a dot-prefixed name first. Examples are the localization staging
    file (and its .convert.mkv scratch file) and cross-volume library
    copies. Other examples are AWS downloads into the import directory,
    reject moves and held moves (.partial), and SDR conversion outputs.
    The stage promotes the file to the visible name only on success.
    Thus, a hidden file
    that is 1 week old can only be the residue of a failed task. The
    deletions have an age condition. They are limited to those
    directories. The task sends a summary by email.
    """

    with app.app_context():
        config = current_app.config
        cutoff = time.time() - ORPHAN_MAX_AGE_DAYS * 86400
        removed = []

        # A conversion or a move can wait for more than 7 days. Its hidden
        # input is not residue. If the queues cannot be read, no
        # hidden file is deleted.

        try:
            held = paths_held_by_later_stages()
        except Exception:
            current_app.logger.warning(
                "Could not read the queued pipeline jobs. The orphan sweep "
                "deletes no partial file this time: " + traceback.format_exc()
            )
            held = None

        roots = (
            config["STAGING_DIR"],
            config["MOVIE_LIBRARY"],
            config["TV_LIBRARY"],
            config["IMPORT_DIR"],
            config["REJECTS_DIR"],
            config["HELD_DIR"],
        )
        for root in roots:
            if not os.path.isdir(root):
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                # Never go into hidden directories (Spotlight, trashes).

                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for name in filenames:
                    if not name.startswith("."):
                        continue
                    if name in ORPHAN_IGNORED_NAMES or name.startswith(
                        ORPHAN_IGNORED_PREFIXES
                    ):
                        continue
                    if _kept_restore_copy(dirpath, name):
                        continue
                    path = os.path.join(dirpath, name)
                    try:
                        stats = os.stat(path)
                    except OSError:
                        continue
                    if stats.st_mtime > cutoff:
                        continue
                    if held is None or os.path.abspath(path) in held:
                        continue
                    try:
                        os.remove(path)
                    except OSError as e:
                        current_app.logger.warning(
                            f"'{path}' Couldn't delete orphaned file: {e}"
                        )
                        continue
                    if _direct_restore_name(name):
                        current_app.logger.info(
                            f"'{path}' Deleted a direct-restore file with no "
                            f"owner. Its sidecar is older than "
                            f"{DIRECT_RESTORE_COPY_MAX_AGE_DAYS} days, or it is "
                            f"a partial download"
                        )
                    else:
                        current_app.logger.info(
                            f"'{path}' Deleted orphaned partial file"
                        )
                    removed.append(f"{path} ({_human_size(stats.st_size)})")

        # A restore request with no result after the cap ends here.
        # The forms of its file then work again.

        from app.archive.restores import expire_restore_requests

        try:
            expire_restore_requests(DIRECT_RESTORE_COPY_MAX_AGE_DAYS)
        except Exception:
            db.session.rollback()
            current_app.logger.warning(
                "Could not end the old pending restores: " + traceback.format_exc()
            )

        # This is the empty-directory pass. It removes the import
        # leftovers of Radarr and Sonarr and the folders that a person
        # emptied. A directory falls when all its remaining contents are
        # LEFTOVER JUNK: Synology @eaDir trees, macOS metadata, and some
        # stray image files, such as a custom poster whose film moved
        # away. Nothing real in it can have changed in the same week that
        # the file pass uses. Anything else keeps the folder alive. The
        # roots themselves are never candidates. The pass never enters
        # hidden directories. It records the mtimes before any removal.
        # Thus, an old leftover tree collapses in a single pass.

        removed_dirs = []
        for root in roots:
            if not os.path.isdir(root):
                continue
            candidates = []
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [
                    d
                    for d in dirnames
                    if not d.startswith(".") and d != SYNOLOGY_METADATA_DIRNAME
                ]
                for name in dirnames:
                    path = os.path.join(dirpath, name)
                    try:
                        candidates.append((path, os.stat(path).st_mtime))
                    except OSError:
                        continue
            for path, mtime in sorted(
                candidates, key=lambda entry: -entry[0].count(os.sep)
            ):
                if mtime > cutoff:
                    continue
                junk_only, junk_files = _leftover_junk_scan(path, cutoff)
                if not junk_only:
                    continue
                try:
                    if junk_files:
                        shutil.rmtree(path)
                    else:
                        os.rmdir(path)
                except OSError as e:
                    current_app.logger.warning(
                        f"'{path}' Couldn't delete leftover directory: {e}"
                    )
                    continue
                note = f" (cleared {junk_files} leftover file(s))" if junk_files else ""
                current_app.logger.info(f"'{path}' Deleted leftover directory{note}")
                removed_dirs.append(f"{path}{note}")

        dropped_scratch_db = _drop_leftover_restore_database()

        # An Atmos run that broke left its workspace with a full staged
        # copy. Each worker start sweeps them too.

        from app.media.atmos import sweep_stale_atmos_workspaces

        try:
            atmos_dirs = sweep_stale_atmos_workspaces()
        except Exception:
            current_app.logger.error(traceback.format_exc())
            atmos_dirs = []

        if (
            not removed
            and not removed_dirs
            and not dropped_scratch_db
            and not atmos_dirs
        ):
            current_app.logger.info("Orphan cleanup found nothing to delete")
            return

        # A site without a mail server or an admin address gets no report.
        # The deletes are done. The task must not fail after them.

        if not (config["MAIL_SERVER"] and config["ADMIN_EMAIL"]):
            current_app.logger.info(
                f"Orphan cleanup removed {len(removed)} file(s), "
                f"{len(removed_dirs)} directory(ies) and {len(atmos_dirs)} "
                f"Atmos workspace(s). No mail server is set"
            )
            return

        lines = []
        if removed:
            lines.append(
                f"Deleted {len(removed)} orphaned partial file(s) older than "
                f"{ORPHAN_MAX_AGE_DAYS} days:"
            )
            lines.extend(f"  {entry}" for entry in removed)
        if removed_dirs:
            lines.append(
                f"Removed {len(removed_dirs)} leftover director"
                f"{'y' if len(removed_dirs) == 1 else 'ies'} (empty, or "
                f"holding only @eaDir/macOS metadata/stray images) untouched "
                f"for {ORPHAN_MAX_AGE_DAYS} days:"
            )
            lines.extend(f"  {entry}" for entry in removed_dirs)
        if atmos_dirs:
            lines.append(f"Removed {len(atmos_dirs)} stale Atmos workspace(s):")
            lines.extend(f"  {entry}" for entry in atmos_dirs)
        if dropped_scratch_db:
            lines.append(
                f"Dropped the leftover {RESTORE_CHECK_DATABASE} scratch database "
                f"from a failed restore drill."
            )
        task_send_email(
            "Fitzflix orphaned-file cleanup",
            sender=config["SERVER_EMAIL"],
            recipients=[config["ADMIN_EMAIL"]],
            text_body="\n".join(lines),
            html_body=None,
        )


def _drop_leftover_restore_database():
    """Drop the scratch database of the restore drill if a failed drill left it.

    This runs on the same single-worker maintenance queue as
    restore_drill. Thus, it can never run while a drill is in the middle
    of a restore.
    """

    url = make_url(current_app.config["SQLALCHEMY_DATABASE_URI"])
    if not url.drivername.startswith("mysql"):
        return False

    mysql_env = dict(os.environ)
    if url.password:
        mysql_env["MYSQL_PWD"] = url.password
    mysql_command = [
        current_app.config["MYSQL_BIN"],
        f"--user={url.username}",
    ]
    if url.host:
        mysql_command.append(f"--host={url.host}")
    if url.port:
        mysql_command.append(f"--port={url.port}")

    try:
        leftover = subprocess.run(
            mysql_command
            + ["-N", "-e", f"SHOW DATABASES LIKE '{RESTORE_CHECK_DATABASE}'"],
            env=mysql_env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if not leftover:
            return False
        subprocess.run(
            mysql_command + ["-e", f"DROP DATABASE {RESTORE_CHECK_DATABASE}"],
            env=mysql_env,
            check=True,
            capture_output=True,
        )
    except Exception as e:
        current_app.logger.error(f"Couldn't drop {RESTORE_CHECK_DATABASE}: {e}")
        return False

    current_app.logger.info(
        f"Dropped the leftover {RESTORE_CHECK_DATABASE} scratch database"
    )
    return True


def _probe_http(url, **kwargs):
    """Probe an HTTP endpoint and raise on a failure or an error status."""

    r = requests.get(url, timeout=10, **kwargs)
    r.raise_for_status()


def _probe_s3(config):
    """Ask S3 for the head of the archive bucket, with no retries."""

    aws_clients.aws_s3_client(with_retries=False).head_bucket(
        Bucket=config["AWS_BUCKET"]
    )


# The external services that health_probe checks: (service, configured,
# check). A service runs its check only if configured(config) is true.
# The check raises on a failure.

HEALTH_PROBES = (
    (
        "TMDB",
        lambda config: bool(config["TMDB_API_KEY"]),
        lambda config: _probe_http(
            f"{config['TMDB_API_URL']}/configuration",
            params={"api_key": config["TMDB_API_KEY"]},
        ),
    ),
    (
        "Sonarr",
        lambda config: bool(config["SONARR_URL"] and config["SONARR_API_KEY"]),
        lambda config: _probe_http(
            f"{config['SONARR_URL']}/api/v3/system/status",
            headers={"X-Api-Key": config["SONARR_API_KEY"]},
        ),
    ),
    (
        "Radarr",
        lambda config: bool(config["RADARR_URL"] and config["RADARR_API_KEY"]),
        lambda config: _probe_http(
            f"{config['RADARR_URL']}/api/v3/system/status",
            headers={"X-Api-Key": config["RADARR_API_KEY"]},
        ),
    ),
    # Plex answers /identity with no token. The library list needs the
    # token. Thus, the probe also finds a token that Plex refuses.
    (
        "Plex",
        lambda config: bool(config["PLEX_URL"] and config["PLEX_TOKEN"]),
        lambda config: _probe_http(
            f"{config['PLEX_URL']}/library/sections",
            headers={"X-Plex-Token": config["PLEX_TOKEN"]},
        ),
    ),
    (
        "AWS S3",
        lambda config: bool(
            config["AWS_BUCKET"]
            and config["AWS_ACCESS_KEY"]
            and config["AWS_SECRET_KEY"]
        ),
        lambda config: _probe_s3(config),
    ),
)


def _run_probe(check, config):
    """Run 1 probe check. Return its result for the probes hash."""

    started = time.perf_counter()
    try:
        check(config)
        ok, detail = True, "ok"
    except Exception as e:
        # requests puts the full URL into the message of a fault. The
        # TMDB key is a query parameter of that URL. The detail goes to
        # Redis, the System page and the health email. Thus, the key is
        # removed before the cut, so a partial key cannot stay.

        detail = SecretRedactor(config).redact(f"{type(e).__name__}: {e}")
        ok, detail = False, detail[:200]
    return {
        "ok": ok,
        "detail": detail,
        "latency_ms": round((time.perf_counter() - started) * 1000),
        "checked": datetime.now(timezone.utc).isoformat(),
    }


def _probe_issues(results, redis):
    """Yield (condition, message) for each service that failed 2 probes in a row.

    One flaky request or a service in a restart does not cause an alert.
    A probe that passes clears the failure count of its service."""

    for service, result in results.items():
        if result["ok"]:
            redis.hdel(FAILCOUNT_KEY, service)
            continue
        failures = redis.hincrby(FAILCOUNT_KEY, service, 1)
        if failures >= 2:
            yield f"probe:{service}", (
                f"{service} has failed {failures} consecutive probes: "
                f"{result['detail']}"
            )


def _disk_issues(volumes, config):
    """Yield (condition, message) for each volume below the free-space floor."""

    for volume in volumes:
        if not volume["ok"]:
            yield f"disk:{volume['mount']}", (
                f"Volume {volume['mount']} has only {volume['free']} free "
                f"({volume['percent']}% used), below the "
                f"{get_setting('DISK_ALERT_FREE_GB', config)} GB alert threshold"
            )


def _backup_issues(backup, config):
    """Yield the condition and the message of a missing or old database backup."""

    if backup["ok"]:
        return
    if backup["last"] is None:
        yield "backup", "No database backups exist yet"
    else:
        yield "backup", (
            f"The newest database backup is from "
            f"{backup['last'].strftime('%Y-%m-%d %H:%M %Z')}, more than "
            f"{BACKUP_STALE_HOURS} hours ago"
        )


def _worker_issues(entries, config):
    """Yield (condition, message) for each queue with too few workers."""

    for entry in entries:
        if not entry["ok"]:
            yield f"workers:{entry['queue']}", (
                f"Queue {entry['queue']} has {entry['live']} of "
                f"{entry['expected']} expected workers"
            )


def _mount_issues(dead_mounts, config):
    """Yield (condition, message) for each volume that cannot be read.

    A volume that is mounted but does not open is a different condition
    from a volume that is gone. The message names what a person can do,
    because Fitzflix cannot repair it."""

    for mount in dead_mounts:
        if volume_mounted(mount):
            yield f"unreadable:{mount}", (
                f"Volume {mount} is mounted, but its folders do not open. "
                f"A macOS privacy prompt on the screen of the server can cause "
                f"this. Fitzflix does not remount the volume"
            )
        else:
            yield f"mount:{mount}", f"Volume {mount} is not mounted or not responding"


def _self_heal(config, redis, seen):
    """Repair the workers and the mounts. Return the actions.

    List the registry-swept workers again on every run. Bring back the
    dead worker processes and the ones that lost their identity when a
    queue is short. Remount the dead network volumes."""

    actions = repair_worker_registry(redis)
    if any(not entry["ok"] for entry in seen.get("workers") or []):
        actions += heal_worker_processes(redis, config)
    if seen.get("mounts"):
        actions += heal_mounts(seen["mounts"], redis, config)
    for action in actions:
        current_app.logger.warning(f"Health self-heal: {action}")
    return actions


def _observer_issues(observers, config):
    """Yield the condition and the message of too few import-directory watchers."""

    if not observers["ok"]:
        yield "observer", (
            f"Only {observers['watchers']} of {observers['expected']} "
            f"import-directory watchers are alive"
        )


def _scheduler_issues(scheduler, config):
    """Yield the condition and the message of a stopped rq scheduler."""

    if not scheduler["ok"]:
        yield "scheduler", "The rq scheduler is not running"


def _criterion_age(config, redis, seen):
    """Return the age in days of the stored Criterion releases, or None."""

    return criterion_releases_age_days(redis)


def _criterion_issues(age, config):
    """Yield the condition and the message of old Criterion releases.

    The weekly fetch failed 2 times or more. The page still works
    from the old copy."""

    if age is not None and age > CRITERION_STALE_DAYS:
        yield "criterion-releases", (
            f"The stored Criterion releases are {int(age)} days old. The "
            f"weekly Wikidata fetch is failing"
        )


def _plex_trash_issues(held, config):
    """Yield (condition, message) for each Plex library that keeps its trash."""

    for title, message in held.items():
        yield f"plex-trash:{title.decode()}", message.decode()


def _digest(config, redis, seen):
    """Return the conditions of the repeated warnings of the nightly digest.

    A warning that repeats all day is a problem that sends no email of
    its own. Each flagged signature is 1 condition. Thus, it is
    announced once, reminded daily, and reported as recovered when a
    digest no longer has it."""

    return digest_issues(
        redis,
        {
            condition.decode(): message.decode()
            for condition, message in redis.hgetall(ISSUES_KEY).items()
        },
    )


# The issue collectors of health_probe, in the order of the email:
# (name, read, issues). read(config, redis, seen) returns the health of
# the collector. seen holds the health of the collectors before it.
# issues(health, config) yields (condition, message) for each problem.
# The self-heal collector runs between the mounts and the observers, and
# it gives no problems of its own.

HEALTH_COLLECTORS = (
    ("disks", lambda config, redis, seen: disk_health(config), _disk_issues),
    ("backup", lambda config, redis, seen: backup_health(config), _backup_issues),
    (
        "workers",
        lambda config, redis, seen: worker_health(
            redis, expected_workers(config, redis)
        ),
        _worker_issues,
    ),
    ("mounts", lambda config, redis, seen: missing_volumes(config), _mount_issues),
    ("self-heal", _self_heal, lambda actions, config: ()),
    (
        "observers",
        lambda config, redis, seen: observer_health(
            redis, expected_watchers(redis, config)
        ),
        _observer_issues,
    ),
    (
        "scheduler",
        lambda config, redis, seen: scheduler_health(redis),
        _scheduler_issues,
    ),
    ("criterion", _criterion_age, _criterion_issues),
    (
        "plex-trash",
        lambda config, redis, seen: redis.hgetall(PLEX_TRASH_HELD_KEY),
        _plex_trash_issues,
    ),
    ("digest", _digest, lambda found, config: found.items()),
)


def health_probe():
    """Probe the external services, record the results, and alert on problems.

    The probe results go into a Redis hash that the admin page reads.
    Thus, a page load never makes an external call itself. Fitzflix
    emails a problem when it first appears. An external service must
    fail 2 consecutive probes first. It emails the problem again daily
    while the problem continues, and 1 more time when it recovers.
    """

    with app.app_context():
        config = current_app.config
        redis = current_app.redis
        results = {
            service: _run_probe(check, config)
            for service, configured, check in HEALTH_PROBES
            if configured(config)
        }

        pipe = redis.pipeline()
        pipe.delete(PROBES_KEY)
        if results:
            pipe.hset(
                PROBES_KEY,
                mapping={service: json.dumps(r) for service, r in results.items()},
            )
        pipe.execute()

        # Collect every current problem as condition -> message.

        # A collector that raises is a problem of its own. The
        # run goes on, so the other problems, the recoveries and the
        # mail are still recorded.

        issues = dict(_probe_issues(results, redis))
        seen = {}
        for name, read, collector_issues in HEALTH_COLLECTORS:
            try:
                seen[name] = read(config, redis, seen)
                issues.update(collector_issues(seen[name], config))
            except Exception as e:
                current_app.logger.warning(traceback.format_exc())
                seen[name] = None
                issues[f"collector:{name}"] = (
                    f"The health check could not read '{name}': "
                    f"{type(e).__name__}: {e}"[:300]
                )
        heal_actions = seen.get("self-heal") or []

        # Compare with the problems known from the previous run to find
        # what is new and what recovered. Fitzflix reports a continued
        # problem again when its daily reminder key expires.

        previous = {
            condition.decode(): message.decode()
            for condition, message in redis.hgetall(ISSUES_KEY).items()
        }
        recovered = {c: m for c, m in previous.items() if c not in issues}
        report = {
            condition: message
            for condition, message in issues.items()
            if condition not in previous
            or not redis.exists(f"{ALERTED_KEY_PREFIX}{condition}")
        }

        # The log gets a problem on the runs that email it: when it
        # appears, and once a day while it continues. The runs between
        # them log nothing. Thus, a problem that ended yesterday does not
        # read as a live failure every 10 minutes. The System page lists
        # the open problems.

        for message in report.values():
            current_app.logger.warning(f"Health: {message}")
        for message in recovered.values():
            current_app.logger.info(f"Health recovered: {message}")

        if (report or recovered) and config["MAIL_SERVER"] and config["ADMIN_EMAIL"]:
            lines = []
            if report:
                lines.append("Problems:")
                lines.extend(f"  - {message}" for message in report.values())
            if recovered:
                if lines:
                    lines.append("")
                lines.append("Recovered:")
                lines.extend(f"  - {message}" for message in recovered.values())
            if heal_actions:
                if lines:
                    lines.append("")
                lines.append("Self-healing:")
                lines.extend(f"  - {action}" for action in heal_actions)

            subject = (
                f"Fitzflix health: {len(issues)} problem(s)"
                if issues
                else "Fitzflix health: all clear"
            )
            task_send_email(
                subject,
                sender=config["SERVER_EMAIL"],
                recipients=[config["ADMIN_EMAIL"]],
                text_body="\n".join(lines),
                html_body=None,
            )

        # The reminder keys hold with or without mail. An install
        # with no MAIL_SERVER or ADMIN_EMAIL logged each open problem at
        # WARNING every 10 minutes.

        for condition in report:
            redis.set(
                f"{ALERTED_KEY_PREFIX}{condition}",
                "1",
                ex=ALERT_REMINDER_SECONDS,
            )
        for condition in recovered:
            redis.delete(f"{ALERTED_KEY_PREFIX}{condition}")

        pipe = redis.pipeline()
        pipe.delete(ISSUES_KEY)
        if issues:
            pipe.hset(ISSUES_KEY, mapping=issues)
        pipe.execute()

        return f"{len(results)} service(s) probed, {len(issues)} problem(s)"
