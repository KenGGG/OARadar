import threading
import sqlite3
from sqlalchemy.orm import Session
from oa_knowledge.db.engine import create_db_engine, begin_immediate


def test_writer_acquisition_retries_until_other_transaction_finishes(tmp_path):
    path = tmp_path / 'synthetic.db'
    engine = create_db_engine(path)
    holder = sqlite3.connect(path, check_same_thread=False)
    holder.execute('PRAGMA journal_mode=WAL')
    holder.execute('BEGIN IMMEDIATE')
    released = threading.Timer(0.2, holder.rollback)
    released.start()
    try:
        with Session(engine) as db:
            db.connection().exec_driver_sql('PRAGMA busy_timeout=20')
            begin_immediate(db, timeout=2)
            db.connection().exec_driver_sql('CREATE TABLE synthetic (id TEXT)')
            db.commit()
    finally:
        released.join(); holder.close(); engine.dispose()



def test_resource_release_waits_for_concurrent_writer(tmp_path):
    from oa_knowledge.resources import ResourceCoordinator
    from oa_knowledge.db.migrate import upgrade_database
    path = tmp_path / 'synthetic.db'
    upgrade_database(path)
    engine = create_db_engine(path)
    coordinator = ResourceCoordinator(engine)
    lease = coordinator.acquire('oa_browser', 'synthetic-worker', ttl_seconds=60, uses_local_gpu=False)
    holder = sqlite3.connect(path, check_same_thread=False)
    holder.execute('BEGIN IMMEDIATE')
    # Force contention past SQLite's normal five-second wait.
    release = threading.Timer(5.3, holder.rollback)
    release.start()
    try:
        assert coordinator.release(lease, 'synthetic-worker')
    finally:
        release.join(); holder.close(); engine.dispose()
