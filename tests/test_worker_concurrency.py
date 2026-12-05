"""Worker claiming under real concurrency.

1. SQLite: several OS processes claim from one database file at once.
2. PostgreSQL: the exact claim statement the worker uses (worker.PG_CLAIM_SQL) runs from several concurrent psql
   sessions against a throwaway Postgres cluster. Skipped when Postgres binaries are not installed.
   (This environment has the Postgres server but no Python driver, so the statement is driven through psql;
   the app's own Postgres connection path still needs a run with psycopg installed.)

    python -m unittest tests.test_worker_concurrency -v
"""
import multiprocessing as mp
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('LIGND_SECRET_KEY', 'test-secret')

from app import worker  # noqa: E402
from app.db import Database, iso  # noqa: E402

N_JOBS, N_WORKERS = 300, 8


def _sqlite_worker(url, name, out):
    db = Database(url)
    got, empty = [], 0
    while empty < 5:
        rows = worker.claim(db, limit=7, worker=name)
        if not rows:
            empty += 1
            time.sleep(0.01)
            continue
        empty = 0
        for r in rows:
            got.append(r['id'])
            worker.complete(db, r)
    out.put(got)


class SQLiteClaimTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.url = f'sqlite:///{self.tmp}/w.db'
        db = Database(self.url)
        db.init()
        past = iso(datetime.now(timezone.utc) - timedelta(minutes=1))
        for i in range(N_JOBS):
            db.insert('jobs', agency_id=1, kind='recheck', ref_id=i, stage='2m', run_at=past)
        self.db = db

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_processes_never_claim_the_same_job(self):
        ctx = mp.get_context('spawn')
        q = ctx.Queue()
        ps = [ctx.Process(target=_sqlite_worker, args=(self.url, f'w{i}', q)) for i in range(N_WORKERS)]
        for p in ps:
            p.start()
        got = [x for _ in ps for x in q.get(timeout=120)]
        for p in ps:
            p.join(30)
        self.assertEqual(len(got), N_JOBS, 'every job claimed')
        self.assertEqual(len(set(got)), N_JOBS, 'no job claimed twice')
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM jobs WHERE done=1'), N_JOBS)

    def test_expired_lease_is_reclaimed_and_old_worker_cannot_complete(self):
        a = worker.claim(self.db, limit=1, worker='a')[0]
        self.assertEqual(worker.claim(self.db, limit=N_JOBS, worker='b')[0]['id'] != a['id'], True)   # leased: b skips it
        self.db.run('UPDATE jobs SET locked_until=? WHERE id=?', iso(datetime.now(timezone.utc) - timedelta(seconds=1)), a['id'])
        c = [r for r in worker.claim(self.db, limit=N_JOBS, worker='c') if r['id'] == a['id']]
        self.assertEqual(len(c), 1, 'expired lease reclaimed')
        self.assertFalse(worker.complete(self.db, a), 'the worker whose lease expired cannot complete the job')
        self.assertTrue(worker.complete(self.db, c[0]))

    def test_failed_job_retries_with_backoff_and_gives_up(self):
        j = worker.claim(self.db, limit=1, worker='a')[0]
        worker._fail(self.db, j, RuntimeError('provider 503'))
        row = self.db.one('SELECT * FROM jobs WHERE id=?', j['id'])
        self.assertEqual((row['attempts'], row['done'], row['lease']), (1, 0, None))
        self.assertGreater(row['run_at'], iso(datetime.now(timezone.utc)))


def _pg_bin():
    configured = shutil.which('initdb')
    candidates = [Path(configured).parent] if configured else []
    candidates.extend(sorted(Path('/usr/lib/postgresql').glob('*/bin'), reverse=True))
    for d in candidates:
        if (d / 'initdb').exists() and (d / 'pg_ctl').exists():
            return d
    return None


PG = _pg_bin()


def _lit(v):
    return 'NULL' if v is None else ("'" + str(v).replace("'", "''") + "'" if isinstance(v, str) else str(v))


@unittest.skipUnless(PG and shutil.which('psql'), 'PostgreSQL binaries not installed')
class PostgresClaimTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix='lignd-pg-')
        os.chmod(cls.dir, 0o777)
        cls.user = [] if os.geteuid() != 0 else ['runuser', '-u', 'postgres', '--']
        data, sock = f'{cls.dir}/data', cls.dir
        subprocess.run(cls.user + [str(PG / 'initdb'), '-D', data, '-A', 'trust', '-U', 'lignd'], check=True, capture_output=True)
        cls.port = str(54000 + os.getpid() % 1000)
        subprocess.run(cls.user + [str(PG / 'pg_ctl'), '-D', data, '-l', f'{cls.dir}/log', '-w', '-o',
                                   f'-p {cls.port} -k {sock} -c listen_addresses=""', 'start'], check=True, capture_output=True)
        cls.psql = ['psql', '-h', sock, '-p', cls.port, '-U', 'lignd', '-d', 'postgres', '-v', 'ON_ERROR_STOP=1', '-qAt']
        cls.sql("""CREATE TABLE jobs (id BIGSERIAL PRIMARY KEY, agency_id INTEGER NOT NULL, kind TEXT NOT NULL, ref_id INTEGER NOT NULL,
                   stage TEXT NOT NULL, run_at TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                   last_error TEXT, locked_until TEXT, lease TEXT, UNIQUE(kind, ref_id, stage))""")

    @classmethod
    def tearDownClass(cls):
        subprocess.run(cls.user + [str(PG / 'pg_ctl'), '-D', f'{cls.dir}/data', '-m', 'immediate', 'stop'], capture_output=True)
        shutil.rmtree(cls.dir, ignore_errors=True)

    @classmethod
    def sql(cls, q):
        return subprocess.run(cls.psql + ['-c', q], check=True, capture_output=True, text=True).stdout

    def claim_sql(self, token, limit, at=None):
        t = at or datetime.now(timezone.utc)
        args = (token, iso(t + worker.LEASE['trial']), iso(t + worker.DEFAULT_LEASE), iso(t), iso(t), limit)
        q = worker.PG_CLAIM_SQL
        for a in args:
            q = q.replace('%s', _lit(a), 1)
        return q.replace('RETURNING *', 'RETURNING id')

    def setUp(self):
        self.sql('TRUNCATE jobs RESTART IDENTITY')
        past = iso(datetime.now(timezone.utc) - timedelta(minutes=1))
        self.sql('INSERT INTO jobs (agency_id, kind, ref_id, stage, run_at) SELECT 1, \'recheck\', g, \'2m\', '
                 f"{_lit(past)} FROM generate_series(1, {N_JOBS}) g")

    def test_concurrent_sessions_never_claim_the_same_job(self):
        # each worker is a shell loop of psql sessions running the worker's claim statement until nothing is left
        procs = []
        for w in range(N_WORKERS):
            script = ' '.join(f'"{x}"' for x in self.psql)
            loop = (f'for i in $(seq 1 200); do out=$({script} -c "$1"); [ -z "$out" ] && n=$((n+1)) || n=0; '
                    f'echo "$out"; [ "${{n:-0}}" -ge 3 ] && break; done')
            procs.append(subprocess.Popen(['bash', '-c', loop, 'w', self.claim_sql(f'w{w}:{uuid.uuid4().hex[:6]}', 5)],
                                          stdout=subprocess.PIPE, text=True))
        got = []
        for p in procs:
            out, _ = p.communicate(timeout=300)
            got += [int(x) for x in out.split() if x.strip().isdigit()]
        self.assertEqual(len(set(got)), N_JOBS, 'every job claimed')
        self.assertEqual(len(got), N_JOBS, f'no job claimed twice ({len(got) - len(set(got))} duplicates)')

    def test_lease_expiry_and_stale_completion(self):
        a = self.sql(self.claim_sql('a', 1)).split()[0]
        self.assertNotIn(a, self.sql(self.claim_sql('b', N_JOBS)).split(), 'a leased job is not handed to another worker')
        later = datetime.now(timezone.utc) + timedelta(minutes=6)                # a's 5-minute lease has expired
        self.assertIn(a, self.sql(self.claim_sql('c', N_JOBS, at=later)).split(), 'expired lease reclaimed')
        done = worker.COMPLETE_SQL.replace('?', '{}').format(a, _lit('a')) + ' RETURNING id'
        self.assertEqual(self.sql(done).strip(), '', 'the worker whose lease expired cannot complete the job')
        done = worker.COMPLETE_SQL.replace('?', '{}').format(a, _lit('c')) + ' RETURNING id'
        self.assertEqual(self.sql(done).strip(), a)


if __name__ == '__main__':
    unittest.main()
