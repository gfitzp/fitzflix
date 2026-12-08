"""Test the system health checks.

This covers the alert state machine of the probe task: the entry alert
after 2 consecutive failures, the debounce, the daily reminder, and the
recovery notice. It also covers the disk free-space floor and the
worker-liveness summarizer.
"""

import os

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import app.operations.maintenance as maintenance


@pytest.fixture
def health_env(app, monkeypatch):
    """Build a controlled environment for health_probe runs.

    This fixture fakes the scheduler and observer heartbeats. Nothing real
    runs against Redis DB 9. It clears the worker roster. It captures each
    email instead of sending it. It makes the HTTP probes fail on demand.
    """

    app.redis.set("rq:cron_scheduler:test", "1", ex=600)
    # 2 observer heartbeats. observer_health expects 1 for each import worker.
    app.redis.set("fitzflix:observer:test-1", "1", ex=600)
    app.redis.set("fitzflix:observer:test-2", "1", ex=600)
    monkeypatch.setattr(maintenance, "EXPECTED_WORKERS", {})

    # A new backup file. Thus, the backup-staleness check starts healthy.

    import os

    backup = os.path.join(app.config["DB_BACKUP_DIR"], "health-baseline.sql.gz")
    with open(backup, "wb") as f:
        f.write(b"baseline")

    sent = []
    monkeypatch.setattr(
        maintenance,
        "task_send_email",
        lambda subject, sender, recipients, text_body, html_body: sent.append(
            {"subject": subject, "body": text_body}
        ),
    )

    failing = set()

    def fake_probe_http(url, **kwargs):
        for service, marker in (
            ("TMDB", "tmdb"),
            ("Sonarr", "sonarr"),
            ("Radarr", "radarr"),
        ):
            if service in failing and marker in url.lower():
                raise ConnectionError(f"simulated {service} outage")

    monkeypatch.setattr(maintenance, "_probe_http", fake_probe_http)

    # All of the configured URLs are 127.0.0.1:1. Make them different.
    # Then fake_probe_http can fail 1 service at a time.

    monkeypatch.setitem(app.config, "TMDB_API_URL", "http://tmdb.test")
    monkeypatch.setitem(app.config, "TMDB_API_KEY", "tmdb-test-key")
    monkeypatch.setitem(app.config, "SONARR_URL", "http://sonarr.test")
    monkeypatch.setitem(app.config, "RADARR_URL", "http://radarr.test")
    monkeypatch.setitem(app.config, "MAIL_SERVER", "smtp.test")
    monkeypatch.setitem(app.config, "ADMIN_EMAIL", "alerts@example.test")
    monkeypatch.setitem(app.config, "SERVER_EMAIL", "noreply@example.test")

    def run():
        before = len(sent)
        with app.app_context():
            maintenance.health_probe()
        return sent[before:]

    return SimpleNamespace(run=run, failing=failing, sent=sent, redis=app.redis)


def test_alert_lifecycle(health_env):
    # Healthy: the probe records the results and sends no email.
    assert health_env.run() == []
    probes = {p["service"]: p for p in maintenance.probe_health(health_env.redis)}
    assert set(probes) == {"TMDB", "Sonarr", "Radarr"}
    assert all(p["ok"] for p in probes.values())

    # The probe holds back 1 failure. 2 consecutive failures send an alert.
    health_env.failing.add("TMDB")
    assert health_env.run() == []
    emails = health_env.run()
    assert len(emails) == 1
    assert "TMDB has failed 2 consecutive probes" in emails[0]["body"]

    # While the alert is active, the probe is silent.
    assert health_env.run() == []

    # After the daily reminder key expires, the probe sends the alert again.
    health_env.redis.delete("fitzflix:health:alerted:probe:TMDB")
    reminders = health_env.run()
    assert len(reminders) == 1
    assert "consecutive probes" in reminders[0]["body"]

    # Recovery: the probe sends 1 notice, then clears all of the state.
    health_env.failing.clear()
    recoveries = health_env.run()
    assert len(recoveries) == 1
    assert "Recovered:" in recoveries[0]["body"]
    assert "all clear" in recoveries[0]["subject"]
    assert not health_env.redis.hgetall("fitzflix:health:issues")
    assert not health_env.redis.exists("fitzflix:health:alerted:probe:TMDB")

    # A healthy run after the recovery is silent again.
    assert health_env.run() == []


def test_a_raising_collector_is_a_problem_and_the_run_completes(
    app, health_env, monkeypatch
):
    """The nightly prune removed a dump between the glob and the stat (#391).

    The run records the failed collector as a problem and goes on. The
    collectors after it and the probe alerts still work."""

    real_backup_health = maintenance.backup_health

    def vanished(config):
        raise FileNotFoundError("fitzflix_db-2026-10-01.sql.gz")

    monkeypatch.setattr(maintenance, "backup_health", vanished)
    health_env.failing.add("TMDB")
    (first,) = health_env.run()
    assert "The health check could not read 'backup'" in first["body"]
    issues = health_env.redis.hgetall("fitzflix:health:issues")
    assert b"collector:backup" in issues
    assert b"observers" not in issues and b"scheduler" not in issues

    (second,) = health_env.run()
    assert "TMDB has failed 2 consecutive probes" in second["body"]

    monkeypatch.setattr(maintenance, "backup_health", real_backup_health)
    health_env.failing.clear()
    (recovery,) = health_env.run()
    assert "Recovered:" in recovery["body"]
    assert not health_env.redis.hgetall("fitzflix:health:issues")


def test_disk_floor_alerts_and_recovers(app, health_env, monkeypatch):
    monkeypatch.setitem(app.config, "DISK_ALERT_FREE_GB", 10**6)
    emails = health_env.run()
    with app.app_context():
        disks = maintenance.disk_health(app.config)
    assert disks and not any(d["ok"] for d in disks)
    assert len(emails) == 1
    assert all(f"Volume {d['mount']}" in emails[0]["body"] for d in disks)

    monkeypatch.setitem(app.config, "DISK_ALERT_FREE_GB", 0)
    recoveries = health_env.run()
    assert len(recoveries) == 1
    assert "Recovered:" in recoveries[0]["body"]


def test_health_probe_reports_a_flagged_repeat_once(app, health_env, caplog):
    """Test that the health email announces a flagged repeat and its end.

    The health probe runs every 10 minutes. The email goes out once. It
    goes out again only as the daily reminder, and 1 time on recovery.
    The log WARNING follows the email. A run that sends no email logs
    the problem no more. Thus, a problem that ended does not read as a
    live failure every 10 minutes."""

    import json

    from app.operations.log_digest import DIGEST_KEY

    digest = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "flagged": [
            {"key": "abc123", "count": 96, "example": "Plex watchlist: couldn't add"}
        ],
    }
    health_env.redis.set(DIGEST_KEY, json.dumps(digest))
    with caplog.at_level("INFO"):
        emails = health_env.run()
    assert len(emails) == 1
    assert "A log entry repeated 96 times in 24 hours" in emails[0]["body"]
    assert caplog.text.count("Health: A log entry repeated") == 1

    caplog.clear()
    with caplog.at_level("INFO"):
        assert health_env.run() == []
    assert "A log entry repeated" not in caplog.text

    # A stale digest means that the nightly task is broken. That is its
    # own problem. The repeat it flagged does not read as recovered.
    digest["generated_at"] = (datetime.now() - timedelta(days=3)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    health_env.redis.set(DIGEST_KEY, json.dumps(digest))
    emails = health_env.run()
    assert len(emails) == 1
    assert "The log digest has not run since" in emails[0]["body"]
    assert "Recovered:" not in emails[0]["body"]

    # A fresh digest without the repeat reports its recovery.
    digest["generated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    digest["flagged"] = []
    health_env.redis.set(DIGEST_KEY, json.dumps(digest))
    recoveries = health_env.run()
    assert len(recoveries) == 1
    assert "Recovered:" in recoveries[0]["body"]


def test_missing_scheduler_and_observer_are_reported(health_env):
    health_env.redis.delete("rq:cron_scheduler:test")
    health_env.redis.delete("fitzflix:observer:test-1")
    health_env.redis.delete("fitzflix:observer:test-2")
    emails = health_env.run()
    assert len(emails) == 1
    assert "0 of 2 import-directory watchers are alive" in emails[0]["body"]
    assert "scheduler is not running" in emails[0]["body"]


def test_observer_health_expects_one_watcher_per_import_worker(app):
    """Report the observer as unhealthy if fewer than 2 processes run.

    The observer covers only the import workers. That program has 2
    processes. Fewer than 2 is unhealthy. This includes the state with 1
    watcher. The old any-heartbeat check called that state healthy."""

    import os

    # The test app runs its own observer. Its keeper rewrites this key
    # every 60 seconds. Delete the key directly before the counting
    # asserts. Then a tick during the test cannot increase the count.

    own_heartbeat = f"fitzflix:observer:{os.getpid()}"

    app.redis.delete(own_heartbeat)
    health = maintenance.observer_health(app.redis)
    assert health["expected"] == 2
    assert health["ok"] is False

    app.redis.set("fitzflix:observer:one", "1", ex=600)
    app.redis.delete(own_heartbeat)
    assert maintenance.observer_health(app.redis)["ok"] is False

    app.redis.set("fitzflix:observer:two", "1", ex=600)
    assert maintenance.observer_health(app.redis)["ok"] is True


def _worker(state, queues, heartbeat_age_seconds=0, job=None):
    return SimpleNamespace(
        get_state=lambda: state,
        last_heartbeat=datetime.utcnow() - timedelta(seconds=heartbeat_age_seconds),
        queue_names=lambda: queues,
        get_current_job=lambda: job,
    )


def test_worker_health_counts_and_staleness(app, monkeypatch):
    busy_job = SimpleNamespace(
        origin="fitzflix-import", description="'Jaws (1975) - [DVD].mkv'", id="jaws"
    )
    workers = [
        _worker("idle", ["fitzflix-import", "fitzflix-file-operation"]),
        _worker("busy", ["fitzflix-import", "fitzflix-file-operation"], job=busy_job),
        # A stale idle worker is a leftover registration. It does not count.
        _worker("idle", ["fitzflix-sql"], heartbeat_age_seconds=900),
        # A busy worker is never stale. The age of the heartbeat is not important.
        _worker("busy", ["fitzflix-transcode"], heartbeat_age_seconds=900),
    ]
    monkeypatch.setattr(maintenance, "_live_workers", lambda connection: workers)
    monkeypatch.setattr(
        maintenance,
        "EXPECTED_WORKERS",
        {"fitzflix-import": 2, "fitzflix-sql": 1, "fitzflix-transcode": 1},
    )

    entries = {e["queue"]: e for e in maintenance.worker_health(app.redis)}

    assert entries["fitzflix-import"]["live"] == 2
    assert entries["fitzflix-import"]["ok"]
    # The busy job shows only under its origin queue.
    assert entries["fitzflix-import"]["busy"] == ["'Jaws (1975) - [DVD].mkv'"]
    assert entries["fitzflix-file-operation"]["busy"] == []
    assert entries["fitzflix-sql"]["live"] == 0
    assert not entries["fitzflix-sql"]["ok"]
    assert entries["fitzflix-transcode"]["live"] == 1
    assert entries["fitzflix-transcode"]["ok"]


def test_expected_workers_derived_from_program_roster():
    assert maintenance.EXPECTED_WORKERS == {
        "fitzflix-handoff": 5,
        "fitzflix-user-request": 2,
        "fitzflix-import": 5,
        "fitzflix-file-operation": 5,
        "fitzflix-transcode": 1,
        "fitzflix-sql": 1,
        "fitzflix-maintenance": 1,
    }


def _fake_worker_key(redis, name, queues, pid=None):
    """Write a worker hash in the same shape that the rq heartbeat and birth write."""

    from rq.utils import utcformat

    key = f"rq:worker:{name}"
    mapping = {
        "queues": queues,
        "state": "idle",
        "last_heartbeat": utcformat(datetime.utcnow()),
    }
    if pid is not None:
        mapping["pid"] = pid
    redis.hset(key, mapping=mapping)
    redis.expire(key, 120)
    return key


def test_worker_health_sees_workers_missing_from_registry_set(app):
    """Test the incident case: a live worker that is gone from rq:workers."""

    _fake_worker_key(app.redis, "unlisted", "fitzflix-sql")
    assert not app.redis.sismember("rq:workers", "rq:worker:unlisted")

    entries = {e["queue"]: e for e in maintenance.worker_health(app.redis)}
    assert entries["fitzflix-sql"]["live"] == 1
    assert entries["fitzflix-sql"]["ok"]


def test_repair_worker_registry_relists_intact_workers(app):
    key = _fake_worker_key(app.redis, "unlisted", "fitzflix-sql")

    actions = maintenance.repair_worker_registry(app.redis)
    assert actions == [f"re-listed {key} in the worker registry"]
    assert app.redis.sismember("rq:workers", key)

    # Idempotent: after the worker is listed again, there is nothing more to do.
    assert maintenance.repair_worker_registry(app.redis) == []

    # A bare hash has no queues field. Its identity is lost. Fitzflix
    # cannot list it again.
    app.redis.hset("rq:worker:bare", "last_heartbeat", "2026-01-01T00:00:00.000000Z")
    assert maintenance.repair_worker_registry(app.redis) == []
    assert not app.redis.sismember("rq:workers", "rq:worker:bare")

    # The hash of a worker that shut down cleanly can remain. Fitzflix
    # does not list it again.
    dying = _fake_worker_key(app.redis, "dying", "fitzflix-sql")
    app.redis.hset(dying, "death", "2026-01-01T00:00:00.000000Z")
    assert maintenance.repair_worker_registry(app.redis) == []
    assert not app.redis.sismember("rq:workers", dying)


def test_worker_health_ignores_dying_workers(app):
    """Do not count a stopped worker as live.

    The key of a stopped worker remains for a short time with a death
    stamp. If Fitzflix counts it as live, a dead process looks healthy
    for 1 minute."""

    key = _fake_worker_key(app.redis, "dying", "fitzflix-sql")
    app.redis.hset(key, "death", "2026-01-01T00:00:00.000000Z")

    entries = {e["queue"]: e for e in maintenance.worker_health(app.redis)}
    assert entries["fitzflix-sql"]["live"] == 0


def test_supervisor_status_parsing(app, monkeypatch):
    canned = (
        "fitzflix:fitzflix-sql_00              RUNNING   pid 44324, uptime 16:35:46\n"
        "fitzflix:fitzflix-web_00              STOPPED   Aug 03 08:00 AM\n"
        "fitzflix:fitzflix-import_00           FATAL     Exited too quickly\n"
    )
    monkeypatch.setattr(
        maintenance.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout=canned, returncode=0),
    )
    assert maintenance._supervisor_status(app.config) == {
        "fitzflix:fitzflix-sql_00": ("RUNNING", 44324),
        "fitzflix:fitzflix-web_00": ("STOPPED", None),
        "fitzflix:fitzflix-import_00": ("FATAL", None),
    }


@pytest.fixture
def heal_env(app, monkeypatch):
    """Run heal_worker_processes with a fake supervisor and capture the commands."""

    env = SimpleNamespace(status={}, calls=[])
    monkeypatch.setattr(maintenance, "_supervisor_status", lambda config: env.status)

    def fake_run(config, command, process_name):
        env.calls.append((command, process_name))
        return True, "ok"

    monkeypatch.setattr(maintenance, "_run_supervisorctl", fake_run)

    def heal():
        env.calls.clear()
        with app.app_context():
            return maintenance.heal_worker_processes(app.redis, app.config)

    env.heal = heal
    return env


def test_heal_starts_dead_processes_once_per_cooldown(app, heal_env):
    heal_env.status = {"fitzflix:fitzflix-sql_00": ("STOPPED", None)}

    actions = heal_env.heal()
    assert heal_env.calls == [("start", "fitzflix:fitzflix-sql_00")]
    assert actions == ["started fitzflix:fitzflix-sql_00 (was STOPPED)"]

    # In the cooldown window, there is no second attempt.
    assert heal_env.heal() == []
    assert heal_env.calls == []


def test_heal_restarts_amnesiac_worker_when_idle(app, heal_env):
    # A registered worker of a different program. Thus, its pid is known.
    _fake_worker_key(app.redis, "request", "fitzflix-user-request", pid=1000)
    heal_env.status = {
        "fitzflix:fitzflix-user-request_00": ("RUNNING", 1000),
        "fitzflix:fitzflix-sql_00": ("RUNNING", 2000),  # the pid is not registered
    }

    actions = heal_env.heal()
    assert heal_env.calls == [("restart", "fitzflix:fitzflix-sql_00")]
    assert actions == [
        "restarted fitzflix:fitzflix-sql_00 (running, but not registered "
        "as an rq worker)"
    ]


def test_heal_defers_amnesiac_restart_while_queue_busy(app, heal_env):
    heal_env.status = {"fitzflix:fitzflix-sql_00": ("RUNNING", 2000)}
    app.redis.lpush("rq:queue:fitzflix-sql", "some-queued-job")

    assert heal_env.heal() == []
    assert heal_env.calls == []

    # When the queue is empty, the deferred restart occurs.
    app.redis.delete("rq:queue:fitzflix-sql")
    actions = heal_env.heal()
    assert heal_env.calls == [("restart", "fitzflix:fitzflix-sql_00")]
    assert len(actions) == 1


def test_heal_never_touches_non_worker_running_processes(app, heal_env):
    # web and rqscheduler have no rq registration. Do not touch RUNNING.
    heal_env.status = {
        "fitzflix:fitzflix-web_00": ("RUNNING", 3000),
        "fitzflix:fitzflix-rqscheduler_00": ("RUNNING", 3001),
    }
    assert heal_env.heal() == []
    assert heal_env.calls == []


def test_human_size():
    assert maintenance._human_size(512) == "512.0 B"
    assert maintenance._human_size(2048) == "2.0 KB"
    assert maintenance._human_size(3 * 1024**3) == "3.0 GB"
    assert maintenance._human_size(int(1.5 * 1024**4)) == "1.5 TB"


def test_backup_health_reads_newest_backup(app, tmp_path, monkeypatch):
    monkeypatch.setitem(app.config, "DB_BACKUP_DIR", str(tmp_path))
    assert maintenance.backup_health(app.config) == {"ok": False, "last": None}

    (tmp_path / "fitzflix-2026-01-01.sql.gz").write_bytes(b"old")
    fresh = tmp_path / "fitzflix-fresh.sql.gz"
    fresh.write_bytes(b"fresh")

    health = maintenance.backup_health(app.config)
    assert health["ok"]
    assert health["last"] is not None


def test_create_work_directory_makes_missing_directories(app, tmp_path, monkeypatch):
    """A fresh media disk gets its work directories back at startup."""

    import os

    from app import create_work_directory

    for name in ("import", "rejects", "staging", "transcoded"):
        monkeypatch.setitem(app.config, "TEST_WORK_DIR", str(tmp_path / name))
        assert create_work_directory(app, "TEST_WORK_DIR") is True
        assert os.path.isdir(tmp_path / name)


def test_create_work_directory_refuses_an_unmounted_volume(app, monkeypatch, caplog):
    """No directory is created at a mountpoint that has no volume (#227)."""

    import os

    from app import create_work_directory

    monkeypatch.setitem(
        app.config, "TEST_WORK_DIR", "/Volumes/fitzflix-test-absent/rejects"
    )
    monkeypatch.setattr(os.path, "ismount", lambda path: False)
    made = []
    monkeypatch.setattr(os, "makedirs", lambda *a, **k: made.append(a))
    with caplog.at_level("WARNING"):
        assert create_work_directory(app, "TEST_WORK_DIR") is False
    assert made == []
    assert "is not mounted" in caplog.text


def test_create_work_directory_asks_the_one_mount_rule(
    app, monkeypatch, caplog, tmp_path
):
    """makedirs_on_mounted_volume decides for each work directory (#630)."""

    import errno

    import app as app_module

    def refuse(path):
        raise OSError(errno.ENODEV, "volume '/Volumes/x' is not mounted", path)

    monkeypatch.setattr(app_module, "makedirs_on_mounted_volume", refuse)
    monkeypatch.setitem(app.config, "TEST_WORK_DIR", str(tmp_path / "import"))
    with caplog.at_level("WARNING"):
        assert app_module.create_work_directory(app, "TEST_WORK_DIR") is False
    assert not (tmp_path / "import").exists()
    assert "TEST_WORK_DIR" in caplog.text and "is not mounted" in caplog.text


def test_the_roster_matches_the_supervisor_configuration():
    """Keep PROGRAM_QUEUES the same as the commands in fitzflix_supervisor.ini.

    Each of the 5 pipeline workers takes from the handoff queue first.
    Thus, the library copy of a file that is in the pipeline never
    waits behind a new import (Glenn, 2026-10-14)."""

    import configparser
    import pathlib

    ini = configparser.ConfigParser(interpolation=None)
    ini.read(pathlib.Path(__file__).resolve().parent.parent / "fitzflix_supervisor.ini")
    roster = {}
    for section in ini.sections():
        command = ini[section].get("command", "")
        if "supervisor.py" in command:
            program = section.split(":", 1)[1]
            roster[program] = command.split("supervisor.py", 1)[1].split()
    assert roster == maintenance.PROGRAM_QUEUES

    pipeline = ("fitzflix-import", "fitzflix-transcode", "fitzflix-file-operation")
    for program in pipeline:
        assert roster[program][0] == "fitzflix-handoff"
    workers = sum(maintenance.PROGRAM_COUNTS.get(program, 1) for program in pipeline)
    assert maintenance.EXPECTED_WORKERS["fitzflix-handoff"] == workers == 5


def test_health_probe_alerts_on_a_held_plex_trash(health_env):
    """A Plex library that keeps its trash is a health issue (#280).

    The alert goes out once. The recovery notice goes out when the
    refresh empties the trash and removes the entry."""

    health_env.redis.hset(
        maintenance.PLEX_TRASH_HELD_KEY,
        "Movies",
        "Plex library 'Movies' keeps its trash. It holds 3356 items",
    )
    emails = health_env.run()
    assert len(emails) == 1
    assert "Plex library 'Movies' keeps its trash" in emails[0]["body"]
    assert health_env.run() == []

    health_env.redis.hdel(maintenance.PLEX_TRASH_HELD_KEY, "Movies")
    recoveries = health_env.run()
    assert len(recoveries) == 1
    assert "Recovered:" in recoveries[0]["body"]


def test_health_probe_alerts_on_old_criterion_releases(health_env):
    """A stored copy older than 15 days means the weekly fetch fails (#283)."""

    import time

    from app.criterion.criterion_catalog import CRITERION_FETCHED_KEY

    health_env.redis.set(CRITERION_FETCHED_KEY, int(time.time()) - 20 * 86400)
    emails = health_env.run()
    assert len(emails) == 1
    assert "The stored Criterion releases are 20 days old" in emails[0]["body"]

    health_env.redis.set(CRITERION_FETCHED_KEY, int(time.time()))
    recoveries = health_env.run()
    assert len(recoveries) == 1
    assert "Recovered:" in recoveries[0]["body"]


def test_an_import_worker_starts_without_the_import_directory(app, caplog):
    """A missing SSD must not stop the import workers from serving queues."""

    from app import create_app
    from tests.conftest import TestConfig

    # Startup never creates a directory on a volume that is not mounted.

    class MissingImportDir(TestConfig):
        IMPORT_DIR = "/Volumes/fitzflix-test-not-mounted/import"

    second = create_app(MissingImportDir, watch_import_dir=True)
    assert second is not app
    assert "Import directory observer did not start" in caplog.text


def test_health_probe_reports_each_collector_in_order(
    app, health_env, monkeypatch, tmp_path
):
    """Pin the conditions, the messages and their order for each collector.

    Each collector has a problem. The email lists the problems in the
    order of the collectors, then the self-heal actions."""

    import json
    import time

    from app.criterion.criterion_catalog import CRITERION_FETCHED_KEY
    from app.operations.log_digest import DIGEST_KEY

    monkeypatch.setitem(app.config, "DB_BACKUP_DIR", str(tmp_path))
    monkeypatch.setitem(app.config, "DISK_ALERT_FREE_GB", 10**6)
    monkeypatch.setattr(maintenance, "EXPECTED_WORKERS", {"fitzflix-import": 1})
    monkeypatch.setattr(maintenance, "_live_workers", lambda connection: [])
    monkeypatch.setattr(maintenance, "repair_worker_registry", lambda redis: ["A"])
    monkeypatch.setattr(
        maintenance, "heal_worker_processes", lambda redis, config: ["B"]
    )
    monkeypatch.setattr(maintenance, "missing_volumes", lambda config: ["/Volumes/X"])
    monkeypatch.setattr(
        maintenance, "heal_mounts", lambda mounts, redis, config: [f"C {mounts}"]
    )
    health_env.redis.delete("rq:cron_scheduler:test")
    health_env.redis.delete("fitzflix:observer:test-1")
    health_env.redis.set(CRITERION_FETCHED_KEY, int(time.time()) - 20 * 86400)
    health_env.redis.hset(maintenance.PLEX_TRASH_HELD_KEY, "Movies", "Trash held")
    digest = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "flagged": [{"key": "abc123", "count": 96, "example": "Repeat"}],
    }
    health_env.redis.set(DIGEST_KEY, json.dumps(digest))
    health_env.failing.add("TMDB")

    emails = health_env.run()
    with app.app_context():
        disks = [
            f"Volume {d['mount']} has only {d['free']} free ({d['percent']}% used), "
            "below the 1000000 GB alert threshold"
            for d in maintenance.disk_health(app.config)
        ]
    problems = disks + [
        "No database backups exist yet",
        "Queue fitzflix-import has 0 of 1 expected workers",
        "Volume /Volumes/X is not mounted or not responding",
        "Only 1 of 2 import-directory watchers are alive",
        "The rq scheduler is not running",
        "The stored Criterion releases are 20 days old. The weekly Wikidata "
        "fetch is failing",
        "Trash held",
        "A log entry repeated 96 times in 24 hours: Repeat",
    ]
    healing = ["A", "B", "C ['/Volumes/X']"]
    assert [email["body"].split("\n") for email in emails] == [
        ["Problems:"]
        + [f"  - {p}" for p in problems]
        + ["", "Self-healing:"]
        + [f"  - {h}" for h in healing]
    ]
    assert emails[0]["subject"] == f"Fitzflix health: {len(problems)} problem(s)"

    emails = health_env.run()
    assert len(emails) == 1
    assert emails[0]["body"].split("\n")[:2] == [
        "Problems:",
        "  - TMDB has failed 2 consecutive probes: ConnectionError: simulated "
        "TMDB outage",
    ]
    issues = {
        k.decode(): v.decode()
        for k, v in health_env.redis.hgetall("fitzflix:health:issues").items()
    }
    assert set(issues) == {
        "probe:TMDB",
        *(f"disk:{d['mount']}" for d in maintenance.disk_health(app.config)),
        "backup",
        "workers:fitzflix-import",
        "mount:/Volumes/X",
        "observer",
        "scheduler",
        "criterion-releases",
        "plex-trash:Movies",
        "log:abc123",
    }


def test_health_probe_reports_a_stale_backup_and_probes_s3(
    app, health_env, monkeypatch, tmp_path
):
    """Pin the stale backup message and the S3 probe row."""

    import os

    from datetime import timezone

    probed = []

    class FakeS3:
        def head_bucket(self, Bucket):
            probed.append(Bucket)

    monkeypatch.setattr(
        "app.archive.aws_clients.aws_s3_client", lambda with_retries: FakeS3()
    )
    monkeypatch.setitem(app.config, "AWS_BUCKET", "bucket-test")
    monkeypatch.setitem(app.config, "AWS_ACCESS_KEY", "key-test")
    monkeypatch.setitem(app.config, "AWS_SECRET_KEY", "secret-test")
    monkeypatch.setitem(app.config, "DB_BACKUP_DIR", str(tmp_path))
    old = tmp_path / "old.sql.gz"
    old.write_bytes(b"old")
    stamp = time_of(2026, 1, 2, 3, 4)
    os.utime(old, (stamp, stamp))

    emails = health_env.run()
    assert probed == ["bucket-test"]
    probes = {p["service"] for p in maintenance.probe_health(health_env.redis)}
    assert probes == {"TMDB", "Sonarr", "Radarr", "AWS S3"}
    when = datetime.fromtimestamp(stamp, tz=timezone.utc)
    assert emails[0]["body"].split("\n") == [
        "Problems:",
        f"  - The newest database backup is from "
        f"{when.strftime('%Y-%m-%d %H:%M %Z')}, more than "
        f"{maintenance.BACKUP_STALE_HOURS} hours ago",
    ]


def test_health_probe_probes_plex_with_the_token_as_a_header(
    app, health_env, monkeypatch
):
    """A Plex outage gives 1 alert and 1 recovery mail (#660).

    The probe sends the token as a header, never in the URL."""

    calls = []
    down = []

    def fake_probe_http(url, **kwargs):
        calls.append((url, kwargs))
        if down and "plex" in url:
            raise ConnectionError("simulated Plex outage")

    monkeypatch.setattr(maintenance, "_probe_http", fake_probe_http)
    monkeypatch.setitem(app.config, "PLEX_URL", "http://plex.test:32400")
    monkeypatch.setitem(app.config, "PLEX_TOKEN", "plex-test-token")

    assert health_env.run() == []
    probes = {p["service"] for p in maintenance.probe_health(health_env.redis)}
    assert probes == {"TMDB", "Sonarr", "Radarr", "Plex"}
    (plex,) = [(url, kwargs) for url, kwargs in calls if "plex" in url]
    assert plex == (
        "http://plex.test:32400/library/sections",
        {"headers": {"X-Plex-Token": "plex-test-token"}},
    )

    down.append(True)
    assert health_env.run() == []
    (alert,) = health_env.run()
    assert "Plex has failed 2 consecutive probes" in alert["body"]
    assert health_env.run() == []

    down.clear()
    (recovery,) = health_env.run()
    assert "Recovered:" in recovery["body"]


def time_of(*parts):
    """Return the POSIX time of a UTC date and time."""

    from datetime import timezone

    return datetime(*parts, tzinfo=timezone.utc).timestamp()


def test_a_failed_probe_keeps_the_api_key_out_of_redis_and_the_mail(
    app, health_env, monkeypatch
):
    """requests puts the full URL, query included, into its fault (#529)."""

    key = "tmdb-test-key"

    def leaky_probe_http(url, **kwargs):
        if "tmdb" in url.lower():
            raise ConnectionError(
                "HTTPConnectionPool(host='tmdb.test'): Max retries exceeded "
                f"with url: /3/configuration?api_key={key}"
            )

    monkeypatch.setattr(maintenance, "_probe_http", leaky_probe_http)
    health_env.run()
    (mail,) = health_env.run()
    assert "TMDB has failed 2 consecutive probes" in mail["body"]
    assert key not in mail["body"]
    probes = health_env.redis.hgetall("fitzflix:health:probes")
    assert key.encode() not in probes[b"TMDB"]
    assert b"api_key=[redacted]" in probes[b"TMDB"]
    issues = health_env.redis.hgetall("fitzflix:health:issues")
    assert all(key.encode() not in message for message in issues.values())


def test_a_killed_worker_of_this_host_is_not_live(app):
    """A SIGKILL leaves the hash with no death field (#530)."""

    import socket
    import subprocess

    process = subprocess.Popen(["true"])
    process.wait()
    hostname = socket.gethostname()
    killed = _fake_worker_key(app.redis, "killed", "fitzflix-sql", pid=process.pid)
    app.redis.hset(killed, "hostname", hostname)
    entries = {e["queue"]: e for e in maintenance.worker_health(app.redis)}
    assert entries["fitzflix-sql"]["live"] == 0

    # A worker of this host whose process runs still counts. So does a
    # worker of a different host, whose process Fitzflix cannot see.
    alive = _fake_worker_key(app.redis, "alive", "fitzflix-sql", pid=os.getpid())
    app.redis.hset(alive, "hostname", hostname)
    remote = _fake_worker_key(app.redis, "remote", "fitzflix-sql", pid=process.pid)
    app.redis.hset(remote, "hostname", "another-host")
    entries = {e["queue"]: e for e in maintenance.worker_health(app.redis)}
    assert entries["fitzflix-sql"]["live"] == 2
    for key in (killed, alive, remote):
        app.redis.delete(key)


def test_the_reminder_holds_without_mail(app, health_env, monkeypatch, caplog):
    """An open problem logs once, also with no mail configured (#531).

    The reminder keys were set only in the mail branch. Thus, an install
    with no MAIL_SERVER logged each problem every 10 minutes."""

    monkeypatch.setitem(app.config, "MAIL_SERVER", None)
    health_env.failing.add("TMDB")
    health_env.run()
    with caplog.at_level("WARNING"):
        health_env.run()
    assert "consecutive probes" in caplog.text
    caplog.clear()
    with caplog.at_level("WARNING"):
        health_env.run()
    assert "consecutive probes" not in caplog.text
    assert health_env.redis.exists("fitzflix:health:alerted:probe:TMDB")


def test_a_manual_layout_expects_no_import_watchers(app, health_env, monkeypatch):
    """Plain rq workers run no observer. That is not a problem (#531)."""

    health_env.redis.delete("fitzflix:observer:test-1", "fitzflix:observer:test-2")
    monkeypatch.setattr(maintenance, "_supervisor_status", lambda config: None)
    health_env.run()
    assert b"observer" not in health_env.redis.hgetall("fitzflix:health:issues")

    monkeypatch.setattr(
        maintenance,
        "_supervisor_status",
        lambda config: {"fitzflix:fitzflix-import_00": ("RUNNING", 1)},
    )
    health_env.run()
    assert b"observer" in health_env.redis.hgetall("fitzflix:health:issues")


def test_the_error_mail_starts_tls_without_credentials(app, monkeypatch):
    """MAIL_USE_TLS with no username still starts TLS, as Flask-Mail does (#531)."""

    import logging
    import smtplib

    from app.operations.logging_setup import ErrorMailHandler

    calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            calls.append(("connect", host, port))

        def ehlo(self):
            calls.append(("ehlo",))

        def starttls(self, *args):
            calls.append(("starttls",))

        def login(self, username, password):
            calls.append(("login", username))

        def send_message(self, message):
            calls.append(("send", message["Subject"]))

        def quit(self):
            calls.append(("quit",))

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    handler = ErrorMailHandler(
        mailhost=("smtp.test", 587),
        fromaddr="noreply@example.test",
        toaddrs="alerts@example.test",
        subject="Fitzflix Failure",
        secure=(),
    )
    handler.emit(logging.LogRecord("app", logging.ERROR, "x", 1, "boom", None, None))
    names = [call[0] for call in calls]
    assert "starttls" in names
    assert "login" not in names
    assert ("send", "Fitzflix Failure") in calls


def test_a_supervisor_timeout_keeps_the_expected_watchers(
    app, health_env, monkeypatch, caplog
):
    """A supervisorctl fault is no manual layout (follow-up #531).

    None from the status made the expected count 0. Then a blind import
    pipeline hid behind a supervisor hiccup."""

    monkeypatch.setattr(
        maintenance,
        "_supervisor_status",
        lambda config: {"fitzflix:fitzflix-import_00": ("RUNNING", 1)},
    )
    health_env.run()
    health_env.redis.delete("fitzflix:observer:test-1", "fitzflix:observer:test-2")
    monkeypatch.setattr(maintenance, "_supervisor_status", lambda config: None)
    with caplog.at_level("WARNING"):
        health_env.run()
    assert b"observer" in health_env.redis.hgetall("fitzflix:health:issues")
    assert "supervisor status is not available" in caplog.text


def test_a_supervisor_timeout_keeps_the_worker_roster(app, monkeypatch):
    """expected_workers dropped to 1 per queue on a supervisorctl fault (#571).

    Then the same fault hid 1 dead process of a 2-process program."""

    answered = {"fitzflix:fitzflix-sql_00": ("RUNNING", 1)}
    monkeypatch.setattr(maintenance, "_supervisor_status", lambda config: answered)
    with app.app_context():
        app.redis.delete(maintenance.EXPECTED_WORKERS_KEY)
        assert (
            maintenance.expected_workers(app.config, app.redis)
            == maintenance.EXPECTED_WORKERS
        )
        monkeypatch.setattr(maintenance, "_supervisor_status", lambda config: None)
        assert (
            maintenance.expected_workers(app.config, app.redis)
            == maintenance.EXPECTED_WORKERS
        )


def test_the_system_health_reads_the_supervisor_status_once(app, monkeypatch):
    """The System page and its 5 second poll ran supervisorctl two times (#571)."""

    calls = []
    monkeypatch.setattr(
        maintenance, "_supervisor_status", lambda config: calls.append(1) or None
    )
    with app.app_context():
        maintenance.system_health(app)
    assert calls == [1]


def test_the_health_run_mails_an_unreadable_share_and_does_not_remount_it(
    app, monkeypatch, health_env
):
    """The whole run of health_probe: 1 mail, 1 stored condition, no heal action."""

    import subprocess as subprocess_module

    monkeypatch.setitem(app.config, "MOVIE_LIBRARY", "/Volumes/GhostShare/Movies")
    monkeypatch.setitem(app.config, "MOUNT_URLS", {"GhostShare": "nfs://nas.test/G"})
    state = {"alive": False}
    monkeypatch.setattr(
        maintenance,
        "volume_alive",
        lambda mount, timeout=10: state["alive"] or "GhostShare" not in mount,
    )
    monkeypatch.setattr(maintenance, "volume_mounted", lambda mount, timeout=10: True)
    ran = []
    real_run = subprocess_module.run

    def recorded(command, **kwargs):
        ran.append(command)
        if command[0] in ("diskutil", "osascript"):
            return subprocess_module.CompletedProcess(command, 0, stdout="", stderr="")
        return real_run(command, **kwargs)

    monkeypatch.setattr(maintenance.subprocess, "run", recorded)
    message = (
        "Volume /Volumes/GhostShare is mounted, but its folders do not open. "
        "A macOS privacy prompt on the screen of the server can cause this. "
        "Fitzflix does not remount the volume"
    )

    (mail,) = health_env.run()
    stored = {
        key.decode(): value.decode()
        for key, value in app.redis.hgetall(maintenance.ISSUES_KEY).items()
    }
    assert stored["unreadable:/Volumes/GhostShare"] == message
    assert "mount:/Volumes/GhostShare" not in stored
    assert f"  - {message}" in mail["body"].split("\n")
    assert "GhostShare" not in mail["body"].partition("Self-healing:")[2]

    # The run in the middle is silent. Then the prompt is answered, and
    # the next run reports the recovery.
    assert health_env.run() == []
    state["alive"] = True
    (mail,) = health_env.run()
    assert message in mail["body"].partition("Recovered:")[2]
    assert not [command for command in ran if command[0] in ("diskutil", "osascript")]
