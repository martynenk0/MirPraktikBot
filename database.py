import aiosqlite
from pathlib import Path
from datetime import datetime, timezone, timedelta

def utcnow():
    return datetime.now(timezone.utc).isoformat()

class Database:
    def __init__(self, path: str):
        self.path = path

    async def init(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.path) as db:
            await db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS users(
              user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
              joined_at TEXT NOT NULL, reminders_enabled INTEGER NOT NULL DEFAULT 1,
              marketing_consent INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS entitlements(
              id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
              product_id TEXT NOT NULL, acquired_at TEXT NOT NULL,
              UNIQUE(user_id, product_id)
            );
            CREATE TABLE IF NOT EXISTS feedback(
              id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
              practice_id TEXT NOT NULL, answer TEXT NOT NULL, details TEXT,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS payment_requests(
              id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
              product_id TEXT NOT NULL, amount INTEGER NOT NULL,
              status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL,
              reviewed_at TEXT, reviewed_by INTEGER
            );
            CREATE TABLE IF NOT EXISTS jobs(
              id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
              kind TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '',
              due_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
              created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_jobs_due ON jobs(status, due_at);
            """)
            await db.execute("UPDATE jobs SET status='pending' WHERE status='processing'")
            await db.commit()

    async def execute(self, sql, params=()):
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(sql, params)
            await db.commit()
            return cur.lastrowid

    async def fetchall(self, sql, params=()):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(sql, params)
            return [dict(r) for r in await cur.fetchall()]

    async def fetchone(self, sql, params=()):
        rows = await self.fetchall(sql, params)
        return rows[0] if rows else None

    async def upsert_user(self, user):
        await self.execute("""INSERT INTO users(user_id,username,first_name,joined_at)
          VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name""",
          (user.id, user.username, user.first_name, utcnow()))

    async def grant(self, user_id, product_id):
        await self.execute("INSERT OR IGNORE INTO entitlements(user_id,product_id,acquired_at) VALUES(?,?,?)",
                           (user_id, product_id, utcnow()))

    async def has_access(self, user_id, product_id):
        return bool(await self.fetchone("SELECT 1 FROM entitlements WHERE user_id=? AND product_id=?", (user_id, product_id)))

    async def schedule(self, user_id, kind, minutes, payload=""):
        due = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
        await self.execute("INSERT INTO jobs(user_id,kind,payload,due_at,status,created_at) VALUES(?,?,?,?,?,?)",
                           (user_id, kind, payload, due, "pending", utcnow()))

    async def due_jobs(self):
        return await self.fetchall("SELECT * FROM jobs WHERE status='pending' AND due_at<=? ORDER BY id LIMIT 50", (utcnow(),))

    async def mark_job(self, job_id, status):
        await self.execute("UPDATE jobs SET status=? WHERE id=?", (status, job_id))
