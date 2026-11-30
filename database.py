"""
Databaslager för föreningsbokningssystemet.
Ansluter till Postgres (Supabase) via psycopg2, i ett eget schema
("foreningsbokning") så att tabellerna inte krockar med andra appar.

Ett tunt kompatibilitetslager gör att app.py kan skrivas med "?"-platshållare
och cur.lastrowid som med sqlite3.
"""
import json
import os
import re
import threading
import time
from contextlib import contextmanager

import psycopg2
import psycopg2.extras

DATABASE_URL = os.environ.get("DATABASE_URL")
DB_SCHEMA = os.environ.get("DB_SCHEMA", "foreningsbokning")

# En uppkoppling per process (gunicorn-worker) som återanvänds. Att öppna en ny
# för varje förfrågan tar 1-3 sekunder mot Supabase.
_conn = None
_conn_lock = threading.Lock()


def _ny_anslutning():
    return psycopg2.connect(
        DATABASE_URL,
        connect_timeout=10,
        # Håll TCP-förbindelsen vid liv så att den inte dör tyst i bakgrunden.
        keepalives=1, keepalives_idle=60, keepalives_interval=10, keepalives_count=5,
    )


def _hamta_anslutning():
    global _conn
    with _conn_lock:
        if _conn is None or _conn.closed:
            _conn = _ny_anslutning()
        return _conn


def _slang_anslutning(conn):
    """Stänger en trasig anslutning så att nästa anrop öppnar en ny."""
    global _conn
    with _conn_lock:
        try:
            conn.close()
        except Exception:
            pass
        if _conn is conn:
            _conn = None


_PLACEHOLDER = re.compile(r"\?")

SCHEMA = f"""
CREATE SCHEMA IF NOT EXISTS {DB_SCHEMA};

CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.foreningar (
    id SERIAL PRIMARY KEY,
    namn TEXT NOT NULL,
    telefonnr TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    losenord_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    skapad_at TEXT NOT NULL DEFAULT to_char(now(), 'YYYY-MM-DD HH24:MI:SS')
);

CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.kontaktpersoner (
    id SERIAL PRIMARY KEY,
    forening_id INTEGER NOT NULL REFERENCES {DB_SCHEMA}.foreningar(id) ON DELETE CASCADE,
    namn TEXT NOT NULL,
    telefon TEXT,
    email TEXT
);

CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.objekt (
    id SERIAL PRIMARY KEY,
    namn TEXT NOT NULL,
    typ TEXT NOT NULL,
    max_dagar INTEGER NOT NULL DEFAULT 7,
    aktiv INTEGER NOT NULL DEFAULT 1,
    ordning INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.bokningar (
    id SERIAL PRIMARY KEY,
    objekt_id INTEGER NOT NULL REFERENCES {DB_SCHEMA}.objekt(id),
    forening_id INTEGER NOT NULL REFERENCES {DB_SCHEMA}.foreningar(id),
    start_datum TEXT NOT NULL,
    slut_datum TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'vantande',
    kommentar TEXT,
    admin_kommentar TEXT,
    skapad_at TEXT NOT NULL DEFAULT to_char(now(), 'YYYY-MM-DD HH24:MI:SS'),
    andrad_at TEXT
);

CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.installningar (
    nyckel TEXT PRIMARY KEY,
    varde TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.meta (
    nyckel TEXT PRIMARY KEY,
    varde TEXT NOT NULL
);

-- Version 2: antal, grupper, timbokning, tillval.
ALTER TABLE {DB_SCHEMA}.objekt ADD COLUMN IF NOT EXISTS grupp TEXT NOT NULL DEFAULT '';
ALTER TABLE {DB_SCHEMA}.objekt ADD COLUMN IF NOT EXISTS antal INTEGER NOT NULL DEFAULT 1;
ALTER TABLE {DB_SCHEMA}.objekt ADD COLUMN IF NOT EXISTS valj_antal INTEGER NOT NULL DEFAULT 0;
ALTER TABLE {DB_SCHEMA}.objekt ADD COLUMN IF NOT EXISTS max_per_bokning INTEGER NOT NULL DEFAULT 1;
ALTER TABLE {DB_SCHEMA}.objekt ADD COLUMN IF NOT EXISTS enhet TEXT NOT NULL DEFAULT 'dag';
ALTER TABLE {DB_SCHEMA}.objekt ADD COLUMN IF NOT EXISTS max_timmar INTEGER NOT NULL DEFAULT 3;
ALTER TABLE {DB_SCHEMA}.objekt ADD COLUMN IF NOT EXISTS oppet_fran INTEGER NOT NULL DEFAULT 8;
ALTER TABLE {DB_SCHEMA}.objekt ADD COLUMN IF NOT EXISTS oppet_till INTEGER NOT NULL DEFAULT 18;
ALTER TABLE {DB_SCHEMA}.objekt ADD COLUMN IF NOT EXISTS info TEXT NOT NULL DEFAULT '';
ALTER TABLE {DB_SCHEMA}.objekt ADD COLUMN IF NOT EXISTS bild TEXT NOT NULL DEFAULT '';
ALTER TABLE {DB_SCHEMA}.objekt ADD COLUMN IF NOT EXISTS tillval TEXT NOT NULL DEFAULT '[]';

ALTER TABLE {DB_SCHEMA}.bokningar ADD COLUMN IF NOT EXISTS antal INTEGER NOT NULL DEFAULT 1;
ALTER TABLE {DB_SCHEMA}.bokningar ADD COLUMN IF NOT EXISTS start_tid TEXT;
ALTER TABLE {DB_SCHEMA}.bokningar ADD COLUMN IF NOT EXISTS slut_tid TEXT;
ALTER TABLE {DB_SCHEMA}.bokningar ADD COLUMN IF NOT EXISTS tillval TEXT NOT NULL DEFAULT '{{}}';

CREATE INDEX IF NOT EXISTS bokningar_objekt_datum ON {DB_SCHEMA}.bokningar (objekt_id, start_datum, slut_datum);
"""

SCHEMA_VERSION = "6"

_TEXT_BIL = ("Hämtas och lämnas på Ängdalavägen 11i i Hässleholm, när det passar er, "
             "även kväll och natt. Nycklarna hämtas i och hängs tillbaka i nyckelskåpet. "
             "Koden till dörren och nyckelskåpet får ni i bekräftelsen.")
_TEXT_SAK = ("Hämtas och lämnas på Ängdalavägen 11i i Hässleholm. "
             "Koden till dörren får ni i bekräftelsen.")
_TEXT_VIDEO = ("Videohörnan finns i vår lokal på Ängdalavägen 11i i Hässleholm. Kameror, lampor "
               "och bakgrunder är uppställda, så ni behöver bara komma hit och spela in. "
               "Ni kommer in med koden som skickas i bekräftelsen.")

_MIK = [{"nyckel": "mikrofoner", "typ": "val", "etikett": "Mikrofoner per högtalare",
         "alternativ": [1, 2], "standard": 1}]
_HJALP = [{"nyckel": "hjalp", "typ": "ja_nej",
           "etikett": "Vi vill ha hjälp från Skånebutiken vid inspelningen"}]

# (namn, typ, grupp, antal, valj_antal, max_per_bokning, enhet, max_dagar, info, tillval)
SEED_OBJEKT = [
    ("Volvo (Gul) – Diesel", "bil", "Fordon", 1, 0, 1, "dag", 7, _TEXT_BIL, []),
    ("Volvo (Rosa) – Bensin", "bil", "Fordon", 1, 0, 1, "dag", 7, _TEXT_BIL, []),
    ("Multivan", "bil", "Fordon", 1, 0, 1, "dag", 7, _TEXT_BIL, []),
    ("Släp", "slap", "Fordon", 1, 0, 1, "dag", 7, _TEXT_SAK, []),
    ("Popcornmaskin", "popcornmaskin", "Popcornmaskin och elefant", 2, 0, 1, "dag", 7, _TEXT_SAK, []),
    ("Elefantdräkt", "elefantdrakt", "Popcornmaskin och elefant", 2, 0, 1, "dag", 7, _TEXT_SAK, []),
    ("Högtalare med mikrofon", "hogtalare", "Ljud och bild", 2, 1, 2, "dag", 7,
     "Trådlösa högtalare, till exempel för tal på torg. Välj 1 eller 2 mikrofoner per högtalare. " + _TEXT_SAK, _MIK),
    ("Trådlösa headset", "headset", "Ljud och bild", 4, 1, 4, "dag", 7, _TEXT_SAK, []),
    ("Videohörna", "video", "Ljud och bild", 1, 0, 1, "timme", 1, _TEXT_VIDEO, _HJALP),
    ("Skånebutiken", "skanebutiken", "Skånebutiken", 1, 0, 1, "dag", 2, _TEXT_SAK, []),
]

STANDARD_INSTALLNINGAR = {
    "dorrkod": "",
    "adress": "Ängdalavägen 11i, 281 33 Hässleholm",
    "telefon": "076-004 74 73",
}


class _CompatCursor:
    """Efterliknar sqlite3: "?" blir "%s", .lastrowid efter INSERT, rader som dict."""

    def __init__(self, cur):
        self._cur = cur
        self.lastrowid = None

    def execute(self, query, params=None):
        q = _PLACEHOLDER.sub("%s", query)
        stripped = q.strip().upper()
        is_insert = stripped.startswith("INSERT")
        if is_insert and "RETURNING" not in stripped and "ON CONFLICT" not in stripped:
            q = q.rstrip().rstrip(";") + " RETURNING id"
        self._cur.execute(q, params if params is not None else [])
        if is_insert and "RETURNING" in q.upper():
            try:
                row = self._cur.fetchone()
                self.lastrowid = row["id"] if row else None
            except psycopg2.ProgrammingError:
                self.lastrowid = None
        return self

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    def __getattr__(self, name):
        return getattr(self._cur, name)


class _CompatConnection:
    def __init__(self, conn):
        self._conn = conn

    def execute(self, query, params=None):
        cur = _CompatCursor(self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor))
        cur.execute(query, params)
        return cur

    def executescript(self, script):
        with self._conn.cursor() as cur:
            cur.execute(script)

    def las_objekt(self, objekt_id):
        """Låser objektet under transaktionen så att två bokningar inte
        kan ta samma lediga plats samtidigt."""
        with self._conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (int(objekt_id),))

    def commit(self):
        self._conn.commit()


def _forbered(conn):
    with conn.cursor() as cur:
        cur.execute(f"SET search_path TO {DB_SCHEMA}, public")


@contextmanager
def get_db():
    conn = _hamta_anslutning()
    # Första kontakten: är anslutningen död (t.ex. stängd av poolern) tar vi en ny.
    try:
        _forbered(conn)
    except psycopg2.Error:
        _slang_anslutning(conn)
        conn = _hamta_anslutning()
        _forbered(conn)
    try:
        yield _CompatConnection(conn)
        conn.commit()
    except Exception as e:
        trasig = conn.closed or isinstance(e, (psycopg2.OperationalError, psycopg2.InterfaceError))
        if not trasig:
            try:
                conn.rollback()
            except psycopg2.Error:
                trasig = True
        if trasig:
            _slang_anslutning(conn)
        raise


def _migrera_till_v2(conn):
    """Byter ut de gamla exempelobjekten mot de riktiga, men bara om
    inga bokningar finns ännu (databasen är ny)."""
    antal_bokningar = conn.execute("SELECT COUNT(*) AS c FROM bokningar").fetchone()["c"]
    if antal_bokningar == 0:
        conn.execute("DELETE FROM objekt")
        for i, (namn, typ, grupp, antal, valj, maxper, enhet, maxd, info, tillval) in enumerate(SEED_OBJEKT):
            conn.execute(
                "INSERT INTO objekt (namn, typ, grupp, antal, valj_antal, max_per_bokning, enhet, "
                "max_dagar, info, tillval, ordning) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (namn, typ, grupp, antal, valj, maxper, enhet, maxd, info, json.dumps(tillval, ensure_ascii=False), i),
            )


def init_db():
    with get_db() as conn:
        conn.executescript(SCHEMA)
        for k, v in STANDARD_INSTALLNINGAR.items():
            conn.execute("INSERT INTO installningar (nyckel, varde) VALUES (?, ?) ON CONFLICT (nyckel) DO NOTHING", (k, v))
        rad = conn.execute("SELECT varde FROM meta WHERE nyckel = 'schema_version'").fetchone()
        version = rad["varde"] if rad else "0"
        if version < "2":
            _migrera_till_v2(conn)
        if version < "3":
            # Solstolar och Cornhole lånas inte ut (beslut 2026-11-30). Döljs, så att
            # eventuella gamla bokningar finns kvar.
            conn.execute("UPDATE objekt SET aktiv = 0 WHERE typ IN ('solstolar', 'cornhole')")
        if version < "4":
            # Beachvolleybollar och Beachfotbollsmål tas bort från utlåningen (beslut 2026-11-30).
            conn.execute("UPDATE objekt SET aktiv = 0 WHERE typ IN ('beachvolley', 'beachmal')")
        if version < "5":
            # Solstolar, Cornhole, Beachvolleybollar och Beachfotbollsmål tas bort helt (beslut 2026-12-01).
            # Har något av dem bokningar behålls det dolt, så att historiken finns kvar.
            conn.execute(
                "DELETE FROM objekt WHERE typ IN ('solstolar', 'cornhole', 'beachvolley', 'beachmal') "
                "AND NOT EXISTS (SELECT 1 FROM bokningar b WHERE b.objekt_id = objekt.id)"
            )
        if version < "6":
            # Nya grupper (beslut 2026-12-01): Fordon, Popcornmaskin och elefant, Ljud och bild, Skånebutiken.
            conn.execute("UPDATE objekt SET grupp = 'Fordon' WHERE typ IN ('bil', 'slap')")
            conn.execute("UPDATE objekt SET grupp = 'Popcornmaskin och elefant' WHERE typ IN ('popcornmaskin', 'elefantdrakt')")
        if version < SCHEMA_VERSION:
            conn.execute(
                "INSERT INTO meta (nyckel, varde) VALUES ('schema_version', ?) "
                "ON CONFLICT (nyckel) DO UPDATE SET varde = EXCLUDED.varde",
                (SCHEMA_VERSION,),
            )


def ensure_admin(email: str, password_hash: str, namn: str = "Administratör", telefonnr: str = ""):
    """Skapar admin-kontot, eller uppdaterar dess lösenord så att det alltid
    stämmer med ADMIN_PASSWORD i Railway."""
    with get_db() as conn:
        row = conn.execute("SELECT id FROM foreningar WHERE email = ?", (email,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO foreningar (namn, telefonnr, email, losenord_hash, is_admin) "
                "VALUES (?, ?, ?, ?, 1)",
                (namn, telefonnr, email, password_hash),
            )
        else:
            conn.execute("UPDATE foreningar SET is_admin = 1, losenord_hash = ? WHERE id = ?", (password_hash, row["id"]))


def hall_vaken(intervall_sekunder=6 * 3600):
    """Gör ett litet anrop mot databasen med jämna mellanrum. Supabase pausar
    gratisprojekt efter en vecka utan aktivitet."""
    def loop():
        while True:
            time.sleep(intervall_sekunder)
            try:
                c = psycopg2.connect(DATABASE_URL, connect_timeout=10)
                with c.cursor() as cur:
                    cur.execute("SELECT 1")
                c.close()
            except Exception as e:  # noqa: BLE001
                print(f"[HÅLL VAKEN] Misslyckades: {e}")

    t = threading.Thread(target=loop, name="hall-vaken", daemon=True)
    t.start()
