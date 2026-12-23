"""Worker adoption must not scan the full admission table in the writer transaction."""
import sqlite3
from contextlib import closing

from persistence.sqlite._holder import StoreHolder


QUERY = """SELECT * FROM session_admissions
    WHERE generation=? AND owner_epoch=? AND status IN (?,?)
      AND (target_session_id=? OR EXISTS (
        SELECT 1 FROM json_each(session_admissions.lineage_json) WHERE value=?
      )) ORDER BY seq"""


def test_worker_admission_lookup_uses_epoch_generation_status_index_on_new_and_upgraded_store(tmp_path):
    path = tmp_path / 'state.db'
    with closing(StoreHolder(path)) as holder:
        with holder._read_ctx() as conn:
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' "
                                "AND name='idx_session_admissions_worker_link'").fetchone()[0] == 1
    raw = sqlite3.connect(path)
    raw.execute('DROP INDEX IF EXISTS idx_session_admissions_worker_link')
    raw.commit()
    raw.close()
    with closing(StoreHolder(path)):
        pass
    with closing(StoreHolder(path)) as holder:
        with holder._read_ctx() as conn:
            plan = ' '.join(str(row[-1]) for row in conn.execute(
                'EXPLAIN QUERY PLAN ' + QUERY,
                (1, 1, 'started', 'unknown', 'session', 'session'),
            ))
        assert 'idx_session_admissions_worker_link' in plan, plan
        assert 'SCAN session_admissions' not in plan, plan
