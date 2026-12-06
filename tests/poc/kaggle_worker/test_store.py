from dataclasses import replace
from pathlib import Path
import sys

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from poc.kaggle_worker.protocol import OwnerPolicy, ScheduledTask, TaskState, WorkerProfile
try:
    from poc.kaggle_worker.store import LeaseError, SQLiteSchedulerStore, StoreError
except ModuleNotFoundError:
    LeaseError = SQLiteSchedulerStore = StoreError = None


def sample_worker(**changes):
    data = dict(
        worker_id="worker-a", owner_id="owner-a", provider_id="fake",
        roles=("coder",), model_ids=("model-a",), enabled=True,
        provider_ready=True, status_observed_at=100.0, max_concurrency=1,
    )
    data.update(changes)
    return WorkerProfile(**data)


def sample_owner(**changes):
    data = dict(
        owner_id="owner-a", owner_authorized=True, policy_approved=True,
        max_concurrent_sessions=1, quota_remaining_seconds=900,
        quota_observed_at=100.0,
    )
    data.update(changes)
    return OwnerPolicy(**data)


def sample_task(**changes):
    data = dict(
        task_id="task-a", role="coder", model_id="model-a",
        repo_head="abc123", branch="agent/task-a", payload_json='{"goal":"fix"}',
        estimated_gpu_seconds=60, priority=1, created_at=100.0,
    )
    data.update(changes)
    return ScheduledTask(**data)


def test_scheduler_store_module_exists():
    assert SQLiteSchedulerStore is not None


@pytest.fixture
def store(tmp_path):
    if SQLiteSchedulerStore is None:
        pytest.skip("scheduler store has not been implemented yet")
    instance = SQLiteSchedulerStore(tmp_path / "scheduler.sqlite3")
    yield instance
    instance.close()


def test_owner_worker_and_queued_task_survive_store_restart(tmp_path):
    if SQLiteSchedulerStore is None:
        pytest.skip("scheduler store has not been implemented yet")
    db = tmp_path / "scheduler.sqlite3"
    owner, worker, task = sample_owner(), sample_worker(), sample_task()
    first = SQLiteSchedulerStore(db)
    first.register_owner_policy(owner)
    first.register_worker(worker)
    first.enqueue(task)
    assert first.get_owner_policy("owner-a") == owner
    assert first.get_worker("worker-a") == worker
    assert first.get_task_state("task-a") == TaskState.QUEUED.value
    first.close()

    reopened = SQLiteSchedulerStore(db)
    try:
        assert reopened.get_owner_policy("owner-a") == owner
        assert reopened.get_worker("worker-a") == worker
        assert reopened.get_task_state("task-a") == TaskState.QUEUED.value
    finally:
        reopened.close()


def test_enqueue_is_idempotent_for_identical_task_and_rejects_conflicting_id(store):
    task = sample_task()
    store.enqueue(task)
    store.enqueue(task)
    with pytest.raises(StoreError, match="task-a"):
        store.enqueue(replace(task, branch="agent/other"))
    assert store.get_task_state("task-a") == TaskState.QUEUED.value


def test_worker_id_cannot_be_reassigned_to_a_different_owner(store):
    store.register_owner_policy(sample_owner())
    store.register_worker(sample_worker())
    store.register_owner_policy(sample_owner(owner_id="owner-b"))
    with pytest.raises(StoreError, match="owner"):
        store.register_worker(sample_worker(owner_id="owner-b"))
    assert store.get_worker("worker-a").owner_id == "owner-a"


def test_worker_registration_requires_existing_owner_and_rolls_back(store):
    with pytest.raises(StoreError):
        store.register_worker(sample_worker())
    assert store.get_worker("worker-a") is None


def test_unknown_lease_heartbeat_raises_lease_error(store):
    with pytest.raises(LeaseError, match="lease"):
        store.heartbeat("missing-lease", now=110.0, lease_seconds=30)


def test_temporal_route_reservation_reuses_same_key_and_lease(store):
    store.register_owner_policy(sample_owner())
    store.register_worker(sample_worker())
    store.enqueue(sample_task())

    first = store.reserve_for_task(
        "task-a", "task-a:run-a:activity-4:reserve", now=110.0,
        lease_seconds=120, max_observation_age_seconds=300,
    )
    retry = store.reserve_for_task(
        "task-a", "task-a:run-a:activity-4:reserve", now=111.0,
        lease_seconds=120, max_observation_age_seconds=300,
    )

    assert first is not None
    assert retry == first
    assert first.lease.task_id == "task-a"
    assert first.lease.worker_id == "worker-a"
    assert first.provider_id == "fake"
    assert first.model_id == "model-a"
    assert store.get_task_state("task-a") == TaskState.LEASED.value
    assert store._connection.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 1


def test_temporal_route_reservation_assigns_next_task_to_other_capacity(store):
    store.register_owner_policy(sample_owner())
    store.register_worker(sample_worker())
    store.register_owner_policy(sample_owner(owner_id="owner-b"))
    store.register_worker(sample_worker(
        worker_id="worker-b", owner_id="owner-b", provider_id="another",
        model_ids=("model-b",),
    ))
    store.enqueue(sample_task())
    store.enqueue(sample_task(
        task_id="task-b", model_id="model-b", branch="agent/task-b",
        created_at=101.0,
    ))

    first = store.reserve_for_task(
        "task-a", "key-a", now=110.0, lease_seconds=120,
        max_observation_age_seconds=300,
    )
    second = store.reserve_for_task(
        "task-b", "key-b", now=110.0, lease_seconds=120,
        max_observation_age_seconds=300,
    )

    assert first.lease.worker_id == "worker-a"
    assert second.lease.worker_id == "worker-b"
    assert second.model_id == "model-b"


def test_temporal_route_reservation_fails_closed_for_ineligible_workers(store):
    store.register_owner_policy(sample_owner(policy_approved=False))
    store.register_worker(sample_worker())
    store.enqueue(sample_task())

    decision = store.reserve_for_task(
        "task-a", "key-a", now=110.0, lease_seconds=120,
        max_observation_age_seconds=300,
    )

    assert decision is None
    assert store.get_task_state("task-a") == TaskState.QUEUED.value
    assert store._connection.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_temporal_route_reservation_is_readable_after_store_restart(tmp_path):
    path = tmp_path / "scheduler.sqlite3"
    first = SQLiteSchedulerStore(path)
    first.register_owner_policy(sample_owner())
    first.register_worker(sample_worker())
    first.enqueue(sample_task())
    expected = first.reserve_for_task(
        "task-a", "durable-route-key", now=110.0, lease_seconds=120,
        max_observation_age_seconds=300,
    )
    first.close()

    reopened = SQLiteSchedulerStore(path)
    try:
        recovered = reopened.get_route_reservation("durable-route-key", now=111.0)
        assert recovered == expected
        assert recovered.reserved_gpu_seconds == 60
    finally:
        reopened.close()


def test_temporal_route_key_cannot_be_reused_for_another_task(store):
    store.register_owner_policy(sample_owner())
    store.register_worker(sample_worker())
    store.enqueue(sample_task())
    store.enqueue(sample_task(task_id="task-b", branch="agent/task-b", created_at=101.0))
    store.reserve_for_task(
        "task-a", "unique-route-key", now=110.0, lease_seconds=120,
        max_observation_age_seconds=300,
    )

    with pytest.raises(LeaseError, match="different task"):
        store.reserve_for_task(
            "task-b", "unique-route-key", now=111.0, lease_seconds=120,
            max_observation_age_seconds=300,
        )
    assert store.get_task_state("task-b") == TaskState.QUEUED.value


def _open_store_concurrently(db_path, barrier, queue):
    import traceback

    try:
        barrier.wait(timeout=120)
        instance = SQLiteSchedulerStore(Path(db_path))
        instance.close()
        queue.put("ok")
    except Exception:
        queue.put(traceback.format_exc())


def _open_store_from_many_processes(db, processes=6):
    import multiprocessing
    from queue import Empty
    import time

    try:
        ctx = multiprocessing.get_context("fork")
    except ValueError:
        pytest.skip("fork start method unavailable")
    barrier = ctx.Barrier(processes)
    queue = ctx.Queue()
    children = [
        ctx.Process(target=_open_store_concurrently, args=(str(db), barrier, queue))
        for _ in range(processes)
    ]
    for child in children:
        child.start()
    # Generous deadline: the assertion under test is "no process dies with
    # duplicate column", not speed, and a loaded CI box can take minutes to
    # fork and run six schema inits.
    deadline = time.monotonic() + 300
    results = []
    try:
        while len(results) < processes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                results.append(queue.get(timeout=min(10.0, remaining)))
            except Empty:
                if not any(child.is_alive() for child in children):
                    break
    finally:
        for child in children:
            child.join(timeout=5)
            if child.is_alive():
                child.terminate()
                child.join(timeout=5)
    if len(results) < processes:
        results.append(
            f"only {len(results)}/{processes} processes reported before the deadline")
    return results


def _assert_migration_columns_present(db):
    import sqlite3

    connection = sqlite3.connect(db)
    try:
        columns = {
            table: {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            for table in ("workers", "tasks", "leases")
        }
    finally:
        connection.close()
    assert {"capabilities_json", "loaded_model", "cached_models_json"} <= columns["workers"]
    assert {
        "task_type", "required_capabilities_json", "chat_session_id",
        "environment_id", "main_repo", "last_apply_error",
    } <= columns["tasks"]
    assert {
        "result_json", "error", "retryable", "idempotency_key", "model_id", "route_reason",
    } <= columns["leases"]


def test_concurrent_store_open_on_empty_db_never_races_migration(tmp_path):
    """Web, workflow worker, and gateway can all open the store on the same
    file at machine restart: schema init must not die with
    ``duplicate column name`` when several processes migrate at once."""
    if SQLiteSchedulerStore is None:
        pytest.skip("scheduler store has not been implemented yet")
    for round_no in range(2):
        db = tmp_path / f"race-empty-{round_no}.sqlite3"
        results = _open_store_from_many_processes(db)
        assert results == ["ok"] * len(results), "\n".join(results)
        _assert_migration_columns_present(db)


def test_concurrent_store_open_on_legacy_db_never_races_migration(tmp_path):
    """Same race, but the file already carries the pre-migration schema, so
    every process goes straight for the PRAGMA-read + ALTER path."""
    if SQLiteSchedulerStore is None:
        pytest.skip("scheduler store has not been implemented yet")
    for round_no in range(2):
        db = tmp_path / f"race-legacy-{round_no}.sqlite3"
        _create_legacy_schema(db)
        results = _open_store_from_many_processes(db)
        assert results == ["ok"] * len(results), "\n".join(results)
        _assert_migration_columns_present(db)


def _create_legacy_schema(db):
    """Pre-migration schema (base tables only, none of the ALTER-added
    columns) with one row per table, built with hand-written SQL."""
    import sqlite3

    connection = sqlite3.connect(db)
    try:
        connection.executescript(
            """
            CREATE TABLE owners (
                owner_id TEXT PRIMARY KEY,
                owner_authorized INTEGER NOT NULL CHECK (owner_authorized IN (0, 1)),
                policy_approved INTEGER NOT NULL CHECK (policy_approved IN (0, 1)),
                max_concurrent_sessions INTEGER NOT NULL CHECK (max_concurrent_sessions > 0),
                quota_remaining_seconds INTEGER CHECK (quota_remaining_seconds IS NULL OR quota_remaining_seconds >= 0),
                quota_observed_at REAL NOT NULL
            );
            CREATE TABLE workers (
                worker_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL REFERENCES owners(owner_id),
                provider_id TEXT NOT NULL,
                roles_json TEXT NOT NULL,
                model_ids_json TEXT NOT NULL,
                enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
                provider_ready INTEGER NOT NULL CHECK (provider_ready IN (0, 1)),
                status_observed_at REAL NOT NULL,
                max_concurrency INTEGER NOT NULL CHECK (max_concurrency > 0)
            );
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY,
                role TEXT NOT NULL,
                model_id TEXT,
                repo_head TEXT NOT NULL,
                branch TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                estimated_gpu_seconds INTEGER NOT NULL CHECK (estimated_gpu_seconds > 0),
                priority INTEGER NOT NULL,
                created_at REAL NOT NULL,
                state TEXT NOT NULL DEFAULT 'QUEUED',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT
            );
            CREATE TABLE leases (
                lease_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id),
                worker_id TEXT NOT NULL REFERENCES workers(worker_id),
                owner_id TEXT NOT NULL REFERENCES owners(owner_id),
                expires_at REAL NOT NULL,
                status TEXT NOT NULL,
                reserved_gpu_seconds INTEGER NOT NULL CHECK (reserved_gpu_seconds >= 0),
                actual_gpu_seconds INTEGER,
                created_at REAL NOT NULL
            );
            """
        )
        connection.execute(
            "INSERT INTO owners VALUES ('owner-old', 1, 1, 2, 900, 100.0)")
        connection.execute(
            "INSERT INTO workers VALUES "
            "('worker-old', 'owner-old', 'fake', '[\"coder\"]', '[\"model-a\"]', 1, 1, 100.0, 1)")
        connection.execute(
            "INSERT INTO tasks VALUES "
            "('task-old', 'coder', 'model-a', 'abc123', 'agent/task-old', "
            "'{\"goal\":\"fix\"}', 60, 1, 100.0, 'QUEUED', 0, NULL)")
        connection.execute(
            "INSERT INTO leases VALUES "
            "('lease-old', 'task-old', 'worker-old', 'owner-old', 500.0, 'DONE', 60, 42, 100.0)")
        connection.commit()
    finally:
        connection.close()


def test_store_open_waits_out_a_lock_held_past_busy_timeout(tmp_path):
    """Schema init takes BEGIN IMMEDIATE, so a lock holder starved of CPU
    can outlast the connection's 10s busy_timeout. Opening the store must
    retry the (idempotent) init instead of failing with
    ``database is locked`` — a failed open takes the service down."""
    if SQLiteSchedulerStore is None:
        pytest.skip("scheduler store has not been implemented yet")
    import sqlite3
    import threading
    import time

    db = tmp_path / "locked.sqlite3"
    holder = sqlite3.connect(db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("CREATE TABLE lock_holder (id INTEGER)")
    started = threading.Event()
    outcome = {}

    def open_store():
        started.set()
        try:
            instance = SQLiteSchedulerStore(db)
            instance.close()
            outcome["result"] = "ok"
        except Exception as error:  # noqa: BLE001 - reported via outcome
            outcome["result"] = f"{type(error).__name__}: {error}"

    opener = threading.Thread(target=open_store)
    opener.start()
    assert started.wait(timeout=30)
    # busy_timeout is 10s (set in SQLiteSchedulerStore.__init__); hold the
    # write lock past it so the first BEGIN IMMEDIATE must time out and
    # only the retry can get the store open.
    time.sleep(12)
    holder.execute("COMMIT")
    holder.close()
    opener.join(timeout=60)
    assert not opener.is_alive(), "store open hung after the lock was released"
    assert outcome["result"] == "ok", outcome["result"]
    _assert_migration_columns_present(db)


def test_store_migrates_legacy_schema_preserving_rows_and_reopens(tmp_path):
    """Opening a pre-migration database adds every migration column, keeps
    the legacy rows readable through the store API, and a second open is a
    no-op instead of an error."""
    if SQLiteSchedulerStore is None:
        pytest.skip("scheduler store has not been implemented yet")
    db = tmp_path / "legacy.sqlite3"
    _create_legacy_schema(db)

    migrated = SQLiteSchedulerStore(db)
    try:
        worker = migrated.get_worker("worker-old")
        assert worker is not None
        assert worker.owner_id == "owner-old"
        assert worker.capabilities == ()
        assert worker.loaded_model is None
        assert worker.cached_models == ()
        task = migrated.get_task("task-old")
        assert task["task_type"] == "coding"
        assert task["required_capabilities"] == []
        assert task["chat_session_id"] is None
        assert task["last_apply_error"] is None
        lease = migrated._connection.execute(
            "SELECT status, actual_gpu_seconds, result_json, idempotency_key "
            "FROM leases WHERE lease_id = 'lease-old'").fetchone()
        assert lease["status"] == "DONE"
        assert lease["actual_gpu_seconds"] == 42
        assert lease["result_json"] is None
        assert lease["idempotency_key"] is None
    finally:
        migrated.close()
    _assert_migration_columns_present(db)

    reopened = SQLiteSchedulerStore(db)
    try:
        assert reopened.get_worker("worker-old") is not None
        assert reopened.get_task_state("task-old") == TaskState.QUEUED.value
    finally:
        reopened.close()


def test_store_migrates_older_lease_schema_without_dropping_rows(tmp_path):
    import sqlite3

    db = tmp_path / "older.sqlite3"
    connection = sqlite3.connect(db)
    connection.execute(
        """CREATE TABLE leases (
            lease_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, worker_id TEXT NOT NULL,
            owner_id TEXT NOT NULL, expires_at REAL NOT NULL, status TEXT NOT NULL,
            reserved_gpu_seconds INTEGER NOT NULL, actual_gpu_seconds INTEGER,
            created_at REAL NOT NULL
        )"""
    )
    connection.execute(
        "INSERT INTO leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("lease-old", "task-old", "worker-old", "owner-old", 10, "DONE", 5, 4, 1),
    )
    connection.commit()
    connection.close()

    migrated = SQLiteSchedulerStore(db)
    try:
        columns = {row["name"] for row in migrated._connection.execute("PRAGMA table_info(leases)")}
        row = migrated._connection.execute(
            "SELECT lease_id, actual_gpu_seconds FROM leases WHERE lease_id = ?", ("lease-old",)
        ).fetchone()
        assert {"result_json", "error", "retryable", "idempotency_key", "model_id"} <= columns
        assert row["lease_id"] == "lease-old"
        assert row["actual_gpu_seconds"] == 4
    finally:
        migrated.close()
