"""
Föreningsbokningssystem för SD Skånebutiken - API (Railway).

Bokningssidan (sdskanebutiken.se/boka) och adminsidan (sdskanebutiken.se/admin)
ligger i WordPress-temat och anropar detta API. Föreningar loggar inte in här
själva: WordPress intygar vem som är inloggad med en signerad biljett (SSO).
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import date, datetime, timedelta
from functools import wraps

from flask import Flask, jsonify, request, session
from flask_cors import CORS
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import generate_password_hash, check_password_hash

from database import init_db, get_db, ensure_admin, hall_vaken
import email_utils

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__, static_folder=None)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-nyckel-byt-i-produktion")
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
app.config["SESSION_COOKIE_SAMESITE"] = "None"
app.config["SESSION_COOKIE_SECURE"] = True

# Hemsidan får alltid anropa API:t. Fler adresser kan läggas till i ALLOWED_ORIGINS.
_alltid = ["https://sdskanebutiken.se", "https://www.sdskanebutiken.se"]
_fran_env = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]
CORS(app, supports_credentials=True, origins=_alltid + _fran_env)

# Delad hemlig nyckel mellan WordPress och API:t (samma värde på båda ställena).
SSO_SECRET = os.environ.get("SSO_SECRET", "")

GILTIGA_STATUSAR = {"vantande", "bekraftad", "nekad", "avbokad", "raderad"}
AKTIVA = ("vantande", "bekraftad")

_token_serializer = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="forening-login")
TOKEN_MAX_ALDER = 30 * 24 * 3600


def skapa_token(forening_id, is_admin):
    return _token_serializer.dumps({"fid": forening_id, "admin": bool(is_admin)})


@app.before_request
def inloggning_via_token():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return
    try:
        data = _token_serializer.loads(auth[7:], max_age=TOKEN_MAX_ALDER)
    except (BadSignature, SignatureExpired):
        return
    session["forening_id"] = data["fid"]
    session["is_admin"] = bool(data["admin"])


# ---------------------------------------------------------------------------
# Hjälpfunktioner
# ---------------------------------------------------------------------------

def parse_datum(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def parse_tid(s):
    """'09:00' -> 9. Bara hela timmar."""
    try:
        t = datetime.strptime(s, "%H:%M")
    except (ValueError, TypeError):
        return None
    if t.minute != 0:
        return None
    return t.hour


def tid_str(h):
    return f"{h:02d}:00"


def json_lista(s, standard):
    try:
        v = json.loads(s or "")
        return v if isinstance(v, type(standard)) else standard
    except (ValueError, TypeError):
        return standard


def forening_till_dict(row):
    return {
        "id": row["id"],
        "namn": row["namn"],
        "telefonnr": row["telefonnr"],
        "email": row["email"],
        "is_admin": bool(row["is_admin"]),
    }


def objekt_till_dict(row):
    return {
        "id": row["id"],
        "namn": row["namn"],
        "typ": row["typ"],
        "grupp": row["grupp"],
        "antal": row["antal"],
        "valj_antal": bool(row["valj_antal"]),
        "max_per_bokning": row["max_per_bokning"],
        "enhet": row["enhet"],
        "max_dagar": row["max_dagar"],
        "max_timmar": row["max_timmar"],
        "oppet_fran": row["oppet_fran"],
        "oppet_till": row["oppet_till"],
        "info": row["info"],
        "bild": row["bild"],
        "tillval": json_lista(row["tillval"], []),
        "aktiv": bool(row["aktiv"]),
        "ordning": row["ordning"],
    }


def bokning_till_dict(row, med_forening=False):
    k = row.keys()
    d = {
        "id": row["id"],
        "objekt_id": row["objekt_id"],
        "objekt_namn": row["objekt_namn"] if "objekt_namn" in k else None,
        "objekt_typ": row["objekt_typ"] if "objekt_typ" in k else None,
        "enhet": row["objekt_enhet"] if "objekt_enhet" in k else None,
        "forening_id": row["forening_id"],
        "start_datum": row["start_datum"],
        "slut_datum": row["slut_datum"],
        "start_tid": row["start_tid"],
        "slut_tid": row["slut_tid"],
        "antal": row["antal"],
        "tillval": json_lista(row["tillval"], {}),
        "status": row["status"],
        "kommentar": row["kommentar"],
        "admin_kommentar": row["admin_kommentar"],
        "skapad_at": row["skapad_at"],
    }
    if med_forening and "forening_namn" in k:
        d["forening_namn"] = row["forening_namn"]
        d["forening_email"] = row["forening_email"]
        d["forening_telefonnr"] = row["forening_telefonnr"]
    return d


BOKNING_SELECT = (
    "SELECT b.*, o.namn AS objekt_namn, o.typ AS objekt_typ, o.enhet AS objekt_enhet, "
    "f.namn AS forening_namn, f.email AS forening_email, f.telefonnr AS forening_telefonnr "
    "FROM bokningar b JOIN objekt o ON o.id = b.objekt_id JOIN foreningar f ON f.id = b.forening_id "
)


def inloggad_krav(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if "forening_id" not in session:
            return jsonify({"fel": "Du måste logga in."}), 401
        return f(*args, **kwargs)
    return wrapper


def admin_krav(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if "forening_id" not in session:
            return jsonify({"fel": "Du måste logga in."}), 401
        if not session.get("is_admin"):
            return jsonify({"fel": "Endast administratörer har åtkomst."}), 403
        return f(*args, **kwargs)
    return wrapper


def dagar_mellan(start, slut):
    d = start
    while d <= slut:
        yield d
        d += timedelta(days=1)


def ledigt_antal(conn, objekt, start, slut, start_h=None, slut_h=None, undanta=None):
    """Hur många exemplar som är lediga hela perioden (dagbokning) eller
    hela tidsluckan (timbokning)."""
    params = [objekt["id"], slut.isoformat(), start.isoformat()]
    q = ("SELECT start_datum, slut_datum, start_tid, slut_tid, antal FROM bokningar "
         "WHERE objekt_id = ? AND status IN ('vantande', 'bekraftad') "
         "AND start_datum <= ? AND slut_datum >= ?")
    if undanta is not None:
        q += " AND id != ?"
        params.append(undanta)
    rader = conn.execute(q, params).fetchall()

    if objekt["enhet"] == "timme":
        upptagna = 0
        for r in rader:
            rs, re_ = parse_tid(r["start_tid"]), parse_tid(r["slut_tid"])
            if rs is None or re_ is None or (re_ > start_h and rs < slut_h):
                upptagna += r["antal"]
        return objekt["antal"] - upptagna

    minst = objekt["antal"]
    for dag in dagar_mellan(start, slut):
        ds = dag.isoformat()
        upptagna = sum(r["antal"] for r in rader if r["start_datum"] <= ds <= r["slut_datum"])
        minst = min(minst, objekt["antal"] - upptagna)
    return minst


def kontrollera_bokning(conn, objekt, data, undanta=None, admin=False):
    """Kontrollerar en bokning mot objektets regler och vad som är ledigt.
    Returnerar (fel, varden). varden innehåller tvättade fält."""
    start = parse_datum(data.get("start_datum"))
    if not start:
        return "Välj ett datum.", None
    if not admin and start < date.today():
        return "Datumet har redan varit.", None

    antal = data.get("antal", 1)
    try:
        antal = int(antal)
    except (TypeError, ValueError):
        return "Ogiltigt antal.", None
    max_antal = objekt["max_per_bokning"] if objekt["valj_antal"] else 1
    if antal < 1 or antal > max(1, min(max_antal, objekt["antal"])):
        return f"Ni kan låna 1 till {min(max_antal, objekt['antal'])} st.", None

    start_h = slut_h = None
    if objekt["enhet"] == "timme":
        slut = start
        start_h, slut_h = parse_tid(data.get("start_tid")), parse_tid(data.get("slut_tid"))
        if start_h is None or slut_h is None or slut_h <= start_h:
            return "Välj starttid och sluttid.", None
        if start_h < objekt["oppet_fran"] or slut_h > objekt["oppet_till"]:
            return f"{objekt['namn']} kan bokas mellan {tid_str(objekt['oppet_fran'])} och {tid_str(objekt['oppet_till'])}.", None
        if not admin and slut_h - start_h > objekt["max_timmar"]:
            return f"{objekt['namn']} kan bokas högst {objekt['max_timmar']} timmar.", None
        if not admin and start == date.today() and start_h <= datetime.now().hour:
            return "Den tiden har redan varit.", None
        start_tid, slut_tid = tid_str(start_h), tid_str(slut_h)
    else:
        slut = parse_datum(data.get("slut_datum")) or start
        if slut < start:
            return "Sista dagen kan inte vara före första dagen.", None
        dagar = (slut - start).days + 1
        if not admin and dagar > objekt["max_dagar"]:
            return f"{objekt['namn']} kan lånas 1 till {objekt['max_dagar']} dagar.", None
        # Önskade tider för hämtning och lämning (fritt, t.ex. för bilar).
        start_tid = (data.get("start_tid") or "").strip()[:20] or None
        slut_tid = (data.get("slut_tid") or "").strip()[:20] or None

    # Tillval: bara de som objektet har, med tillåtna värden.
    tillval = {}
    inskickat = data.get("tillval") or {}
    if not isinstance(inskickat, dict):
        inskickat = {}
    for t in json_lista(objekt["tillval"], []):
        v = inskickat.get(t.get("nyckel"))
        if t.get("typ") == "val":
            alt = t.get("alternativ") or []
            try:
                v = int(v)
            except (TypeError, ValueError):
                v = t.get("standard", alt[0] if alt else None)
            if v not in alt:
                return f"Ogiltigt val: {t.get('etikett')}.", None
            tillval[t["nyckel"]] = v
        elif t.get("typ") == "ja_nej":
            tillval[t["nyckel"]] = bool(v)

    if ledigt_antal(conn, objekt, start, slut, start_h, slut_h, undanta) < antal:
        if objekt["enhet"] == "timme":
            return "Tiden är redan bokad. Välj en annan tid.", None
        if objekt["antal"] > 1:
            return "Så många finns inte lediga alla dagar i perioden.", None
        return "Någon av dagarna är redan bokad. Välj andra datum.", None

    return None, {
        "start": start, "slut": slut, "start_tid": start_tid, "slut_tid": slut_tid,
        "antal": antal, "tillval": tillval,
    }


def hamta_installningar(conn):
    return {r["nyckel"]: r["varde"] for r in conn.execute("SELECT nyckel, varde FROM installningar").fetchall()}


def hamta_bokning(conn, booking_id):
    return conn.execute(BOKNING_SELECT + "WHERE b.id = ?", (booking_id,)).fetchone()


# ---------------------------------------------------------------------------
# Inloggning
# ---------------------------------------------------------------------------

def _b64url_decode(s):
    s = s + "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s.encode("ascii"))


@app.route("/api/sso", methods=["POST"])
def sso():
    """Inloggning via WordPress. WordPress skickar med en biljett
    (data + signatur) som bara kan skapas med den delade nyckeln."""
    if not SSO_SECRET:
        return jsonify({"fel": "Inloggningen via hemsidan är inte inställd än."}), 503
    data = request.get_json(force=True, silent=True) or {}
    rå = data.get("data") or ""
    sig = data.get("sig") or ""
    vantad = hmac.new(SSO_SECRET.encode("utf-8"), rå.encode("ascii", "ignore"), hashlib.sha256).hexdigest()
    if not rå or not hmac.compare_digest(vantad, sig):
        return jsonify({"fel": "Ogiltig inloggning. Ladda om sidan."}), 401
    try:
        info = json.loads(_b64url_decode(rå))
    except (ValueError, TypeError):
        return jsonify({"fel": "Ogiltig inloggning. Ladda om sidan."}), 401
    if int(info.get("exp", 0)) < time.time():
        return jsonify({"fel": "Inloggningen har gått ut. Ladda om sidan."}), 401

    epost = (info.get("email") or "").strip().lower()
    namn = (info.get("namn") or "").strip()[:200] or epost
    tel = (info.get("tel") or "").strip()[:50]
    admin = info.get("roll") == "admin"
    if "@" not in epost:
        return jsonify({"fel": "Kontot saknar e-postadress."}), 400

    with get_db() as conn:
        row = conn.execute("SELECT * FROM foreningar WHERE email = ?", (epost,)).fetchone()
        if row is None:
            cur = conn.execute(
                "INSERT INTO foreningar (namn, telefonnr, email, losenord_hash, is_admin) VALUES (?, ?, ?, ?, ?)",
                (namn, tel, epost, generate_password_hash(secrets.token_urlsafe(24)), 1 if admin else 0),
            )
            fid = cur.lastrowid
        else:
            fid = row["id"]
            # Håll namn och telefon i synk med kontot på hemsidan (inte för admin-kontot).
            if not row["is_admin"]:
                conn.execute("UPDATE foreningar SET namn = ?, telefonnr = ? WHERE id = ?",
                             (namn, tel or row["telefonnr"], fid))
        row = conn.execute("SELECT * FROM foreningar WHERE id = ?", (fid,)).fetchone()

    ar_admin = admin or bool(row["is_admin"])
    session.permanent = True
    session["forening_id"] = fid
    session["is_admin"] = ar_admin
    d = forening_till_dict(row)
    d["is_admin"] = ar_admin
    return jsonify({"ok": True, "forening": d, "token": skapa_token(fid, ar_admin)})


@app.route("/api/login", methods=["POST"])
def login():
    data = request.get_json(force=True, silent=True) or {}
    epost = (data.get("email") or "").strip().lower()
    losenord = data.get("losenord") or ""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM foreningar WHERE email = ?", (epost,)).fetchone()
    if row is None or not check_password_hash(row["losenord_hash"], losenord):
        return jsonify({"fel": "Fel e-postadress eller lösenord."}), 401
    session.permanent = True
    session["forening_id"] = row["id"]
    session["is_admin"] = bool(row["is_admin"])
    return jsonify({"ok": True, "forening": forening_till_dict(row), "token": skapa_token(row["id"], row["is_admin"])})


@app.route("/api/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/me", methods=["GET"])
def me():
    if "forening_id" not in session:
        return jsonify({"inloggad": False})
    with get_db() as conn:
        row = conn.execute("SELECT * FROM foreningar WHERE id = ?", (session["forening_id"],)).fetchone()
    if row is None:
        session.clear()
        return jsonify({"inloggad": False})
    d = forening_till_dict(row)
    d["is_admin"] = bool(session.get("is_admin"))
    return jsonify({"inloggad": True, "forening": d})


# ---------------------------------------------------------------------------
# Objekt (publikt)
# ---------------------------------------------------------------------------

@app.route("/api/objekt", methods=["GET"])
def lista_objekt():
    with get_db() as conn:
        rader = conn.execute("SELECT * FROM objekt WHERE aktiv = 1 ORDER BY ordning, id").fetchall()
    return jsonify([objekt_till_dict(r) for r in rader])


@app.route("/api/objekt/<int:objekt_id>/bokade-datum", methods=["GET"])
def bokade_datum(objekt_id):
    """Upptagna perioder (utan namn på föreningar), så att kalendern kan visa vad som är ledigt."""
    with get_db() as conn:
        rader = conn.execute(
            "SELECT start_datum, slut_datum, start_tid, slut_tid, antal, status FROM bokningar "
            "WHERE objekt_id = ? AND status IN ('vantande', 'bekraftad') AND slut_datum >= ? "
            "ORDER BY start_datum",
            (objekt_id, (date.today() - timedelta(days=1)).isoformat()),
        ).fetchall()
    return jsonify([dict(r) for r in rader])


# ---------------------------------------------------------------------------
# Bokningar (förening)
# ---------------------------------------------------------------------------

@app.route("/api/bokningar", methods=["POST"])
@inloggad_krav
def skapa_bokning():
    data = request.get_json(force=True, silent=True) or {}
    objekt_id = data.get("objekt_id")
    kommentar = (data.get("kommentar") or "").strip()[:1000]
    if not objekt_id:
        return jsonify({"fel": "Välj vad ni vill låna."}), 400

    with get_db() as conn:
        conn.las_objekt(objekt_id)
        objekt = conn.execute("SELECT * FROM objekt WHERE id = ? AND aktiv = 1", (objekt_id,)).fetchone()
        if objekt is None:
            return jsonify({"fel": "Det går inte att boka det här just nu."}), 404
        fel, v = kontrollera_bokning(conn, objekt, data)
        if fel:
            return jsonify({"fel": fel}), 409 if "bokad" in fel or "lediga" in fel else 400
        cur = conn.execute(
            "INSERT INTO bokningar (objekt_id, forening_id, start_datum, slut_datum, start_tid, slut_tid, "
            "antal, tillval, kommentar, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'vantande')",
            (objekt_id, session["forening_id"], v["start"].isoformat(), v["slut"].isoformat(),
             v["start_tid"], v["slut_tid"], v["antal"], json.dumps(v["tillval"], ensure_ascii=False), kommentar),
        )
        rad = hamta_bokning(conn, cur.lastrowid)
        objekt_d = objekt_till_dict(objekt)

    b = bokning_till_dict(rad, med_forening=True)
    email_utils.notify_admin_ny_bokning(b, objekt_d)
    email_utils.notify_forening_mottagen(b, objekt_d)
    return jsonify({"ok": True, "meddelande": "Förfrågan skickad. Den väntar på godkännande.", "bokning": b})


@app.route("/api/mina-bokningar", methods=["GET"])
@inloggad_krav
def mina_bokningar():
    with get_db() as conn:
        rader = conn.execute(
            BOKNING_SELECT + "WHERE b.forening_id = ? AND b.status != 'raderad' ORDER BY b.start_datum DESC, b.start_tid",
            (session["forening_id"],),
        ).fetchall()
    return jsonify([bokning_till_dict(r) for r in rader])


@app.route("/api/bokningar/<int:booking_id>/avboka", methods=["POST"])
@inloggad_krav
def avboka(booking_id):
    with get_db() as conn:
        rad = hamta_bokning(conn, booking_id)
        if rad is None or rad["forening_id"] != session["forening_id"]:
            return jsonify({"fel": "Bokningen hittades inte."}), 404
        if rad["status"] not in AKTIVA:
            return jsonify({"fel": "Bokningen kan inte avbokas."}), 400
        conn.execute(
            "UPDATE bokningar SET status = 'avbokad', andrad_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS') WHERE id = ?",
            (booking_id,),
        )
    email_utils.notify_admin_avbokad(bokning_till_dict(rad, med_forening=True))
    return jsonify({"ok": True, "meddelande": "Bokningen är avbokad."})


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

@app.route("/api/admin/bokningar", methods=["GET"])
@admin_krav
def admin_lista_bokningar():
    status_filter = request.args.get("status")
    query = BOKNING_SELECT + "WHERE b.status != 'raderad'"
    params = []
    if status_filter and status_filter in GILTIGA_STATUSAR:
        query += " AND b.status = ?"
        params.append(status_filter)
    fran = parse_datum(request.args.get("fran"))
    if fran:
        query += " AND b.slut_datum >= ?"
        params.append(fran.isoformat())
    query += " ORDER BY b.start_datum, b.start_tid NULLS FIRST, b.id"
    with get_db() as conn:
        rader = conn.execute(query, params).fetchall()
    return jsonify([bokning_till_dict(r, med_forening=True) for r in rader])


@app.route("/api/admin/bokningar/<int:booking_id>/godkann", methods=["POST"])
@admin_krav
def admin_godkann(booking_id):
    with get_db() as conn:
        rad = hamta_bokning(conn, booking_id)
        if rad is None:
            return jsonify({"fel": "Bokningen hittades inte."}), 404
        conn.execute(
            "UPDATE bokningar SET status = 'bekraftad', andrad_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS') WHERE id = ?",
            (booking_id,),
        )
        objekt = conn.execute("SELECT * FROM objekt WHERE id = ?", (rad["objekt_id"],)).fetchone()
        inst = hamta_installningar(conn)
    skickat = email_utils.notify_forening_bekraftad(bokning_till_dict(rad, med_forening=True), objekt_till_dict(objekt), inst)
    return jsonify({"ok": True, "mejl_skickat": skickat})


@app.route("/api/admin/bokningar/<int:booking_id>/neka", methods=["POST"])
@admin_krav
def admin_neka(booking_id):
    data = request.get_json(force=True, silent=True) or {}
    anledning = (data.get("anledning") or "").strip()[:1000]
    with get_db() as conn:
        rad = hamta_bokning(conn, booking_id)
        if rad is None:
            return jsonify({"fel": "Bokningen hittades inte."}), 404
        conn.execute(
            "UPDATE bokningar SET status = 'nekad', admin_kommentar = ?, andrad_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS') WHERE id = ?",
            (anledning, booking_id),
        )
    skickat = email_utils.notify_forening_nekad(bokning_till_dict(rad, med_forening=True), anledning)
    return jsonify({"ok": True, "mejl_skickat": skickat})


@app.route("/api/admin/bokningar/<int:booking_id>", methods=["PUT"])
@admin_krav
def admin_redigera_bokning(booking_id):
    data = request.get_json(force=True, silent=True) or {}
    with get_db() as conn:
        rad = conn.execute("SELECT * FROM bokningar WHERE id = ?", (booking_id,)).fetchone()
        if rad is None:
            return jsonify({"fel": "Bokningen hittades inte."}), 404
        conn.las_objekt(rad["objekt_id"])
        objekt = conn.execute("SELECT * FROM objekt WHERE id = ?", (rad["objekt_id"],)).fetchone()
        status = data.get("status", rad["status"])
        if status not in GILTIGA_STATUSAR:
            return jsonify({"fel": "Ogiltig status."}), 400
        ny = {
            "start_datum": data.get("start_datum", rad["start_datum"]),
            "slut_datum": data.get("slut_datum", rad["slut_datum"]),
            "start_tid": data.get("start_tid", rad["start_tid"]),
            "slut_tid": data.get("slut_tid", rad["slut_tid"]),
            "antal": data.get("antal", rad["antal"]),
            "tillval": data.get("tillval", json_lista(rad["tillval"], {})),
        }
        if status in AKTIVA:
            fel, v = kontrollera_bokning(conn, objekt, ny, undanta=booking_id, admin=True)
            if fel:
                return jsonify({"fel": fel}), 409
        else:
            v = {"start": parse_datum(ny["start_datum"]), "slut": parse_datum(ny["slut_datum"]),
                 "start_tid": ny["start_tid"], "slut_tid": ny["slut_tid"], "antal": int(ny["antal"] or 1),
                 "tillval": ny["tillval"] if isinstance(ny["tillval"], dict) else {}}
            if not v["start"] or not v["slut"]:
                return jsonify({"fel": "Ogiltiga datum."}), 400
        admin_kommentar = data.get("admin_kommentar", rad["admin_kommentar"])
        conn.execute(
            "UPDATE bokningar SET start_datum = ?, slut_datum = ?, start_tid = ?, slut_tid = ?, antal = ?, "
            "tillval = ?, status = ?, admin_kommentar = ?, andrad_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS') WHERE id = ?",
            (v["start"].isoformat(), v["slut"].isoformat(), v["start_tid"], v["slut_tid"], v["antal"],
             json.dumps(v["tillval"], ensure_ascii=False), status, admin_kommentar, booking_id),
        )
    return jsonify({"ok": True})


@app.route("/api/admin/bokningar/<int:booking_id>", methods=["DELETE"])
@admin_krav
def admin_radera_bokning(booking_id):
    # Tas aldrig bort på riktigt: döljs med statusen 'raderad'.
    with get_db() as conn:
        rad = conn.execute("SELECT id FROM bokningar WHERE id = ?", (booking_id,)).fetchone()
        if rad is None:
            return jsonify({"fel": "Bokningen hittades inte."}), 404
        conn.execute(
            "UPDATE bokningar SET status = 'raderad', andrad_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS') WHERE id = ?",
            (booking_id,),
        )
    return jsonify({"ok": True, "meddelande": "Bokningen är dold (inte borttagen för gott)."})


@app.route("/api/admin/bokningar", methods=["POST"])
@admin_krav
def admin_skapa_bokning():
    """Admin lägger in en bokning själv (t.ex. efter ett samtal). Blir godkänd direkt."""
    data = request.get_json(force=True, silent=True) or {}
    objekt_id = data.get("objekt_id")
    forening_id = data.get("forening_id")
    kommentar = (data.get("kommentar") or "").strip()[:1000]
    if not objekt_id or not forening_id:
        return jsonify({"fel": "Välj sak och förening."}), 400
    with get_db() as conn:
        conn.las_objekt(objekt_id)
        objekt = conn.execute("SELECT * FROM objekt WHERE id = ?", (objekt_id,)).fetchone()
        forening = conn.execute("SELECT * FROM foreningar WHERE id = ?", (forening_id,)).fetchone()
        if objekt is None or forening is None:
            return jsonify({"fel": "Sak eller förening hittades inte."}), 404
        fel, v = kontrollera_bokning(conn, objekt, data, admin=True)
        if fel:
            return jsonify({"fel": fel}), 409
        cur = conn.execute(
            "INSERT INTO bokningar (objekt_id, forening_id, start_datum, slut_datum, start_tid, slut_tid, "
            "antal, tillval, kommentar, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'bekraftad')",
            (objekt_id, forening_id, v["start"].isoformat(), v["slut"].isoformat(), v["start_tid"],
             v["slut_tid"], v["antal"], json.dumps(v["tillval"], ensure_ascii=False), kommentar),
        )
    return jsonify({"ok": True, "id": cur.lastrowid})


OBJEKT_FALT = {
    "namn": str, "typ": str, "grupp": str, "antal": int, "valj_antal": bool, "max_per_bokning": int,
    "enhet": str, "max_dagar": int, "max_timmar": int, "oppet_fran": int, "oppet_till": int,
    "info": str, "bild": str, "tillval": list, "aktiv": bool, "ordning": int,
}


def tvatta_objekt(data, tidigare=None):
    ut = {}
    for falt, typ in OBJEKT_FALT.items():
        if falt not in data:
            continue
        v = data[falt]
        try:
            if typ is int:
                v = int(v)
            elif typ is bool:
                v = 1 if v in (True, 1, "1", "true", "on") else 0
            elif typ is list:
                v = json.dumps(v if isinstance(v, list) else [], ensure_ascii=False)
            else:
                v = str(v or "").strip()
        except (TypeError, ValueError):
            return f"Ogiltigt värde för {falt}.", None
        ut[falt] = v
    if "enhet" in ut and ut["enhet"] not in ("dag", "timme"):
        return "Enheten måste vara dag eller timme.", None
    for falt in ("antal", "max_per_bokning", "max_dagar", "max_timmar"):
        if falt in ut and ut[falt] < 1:
            return f"{falt} måste vara minst 1.", None
    for falt in ("oppet_fran", "oppet_till"):
        if falt in ut and not 0 <= ut[falt] <= 24:
            return "Öppettiderna måste vara mellan 0 och 24.", None
    return None, ut


@app.route("/api/admin/objekt", methods=["GET"])
@admin_krav
def admin_lista_objekt():
    with get_db() as conn:
        rader = conn.execute("SELECT * FROM objekt ORDER BY ordning, id").fetchall()
    return jsonify([objekt_till_dict(r) for r in rader])


@app.route("/api/admin/objekt", methods=["POST"])
@admin_krav
def admin_skapa_objekt():
    data = request.get_json(force=True, silent=True) or {}
    fel, v = tvatta_objekt(data)
    if fel:
        return jsonify({"fel": fel}), 400
    if not v.get("namn"):
        return jsonify({"fel": "Skriv ett namn."}), 400
    v.setdefault("typ", "ovrigt")
    falt = list(v.keys())
    with get_db() as conn:
        cur = conn.execute(
            f"INSERT INTO objekt ({', '.join(falt)}, ordning) VALUES ({', '.join('?' for _ in falt)}, "
            "(SELECT COALESCE(MAX(ordning), 0) + 1 FROM objekt))",
            [v[f] for f in falt],
        )
    return jsonify({"ok": True, "id": cur.lastrowid})


@app.route("/api/admin/objekt/<int:objekt_id>", methods=["PUT"])
@admin_krav
def admin_redigera_objekt(objekt_id):
    data = request.get_json(force=True, silent=True) or {}
    fel, v = tvatta_objekt(data)
    if fel:
        return jsonify({"fel": fel}), 400
    with get_db() as conn:
        rad = conn.execute("SELECT id FROM objekt WHERE id = ?", (objekt_id,)).fetchone()
        if rad is None:
            return jsonify({"fel": "Saken hittades inte."}), 404
        if v:
            conn.execute(
                f"UPDATE objekt SET {', '.join(f + ' = ?' for f in v)} WHERE id = ?",
                [v[f] for f in v] + [objekt_id],
            )
    return jsonify({"ok": True})


@app.route("/api/admin/objekt/<int:objekt_id>", methods=["DELETE"])
@admin_krav
def admin_ta_bort_objekt(objekt_id):
    # Döljs i stället för att tas bort, så att gamla bokningar finns kvar.
    with get_db() as conn:
        conn.execute("UPDATE objekt SET aktiv = 0 WHERE id = ?", (objekt_id,))
    return jsonify({"ok": True})


@app.route("/api/admin/foreningar", methods=["GET"])
@admin_krav
def admin_lista_foreningar():
    with get_db() as conn:
        foreningar = conn.execute(
            "SELECT f.*, (SELECT COUNT(*) FROM bokningar b WHERE b.forening_id = f.id AND b.status != 'raderad') AS antal_bokningar "
            "FROM foreningar f WHERE is_admin = 0 ORDER BY namn"
        ).fetchall()
    ut = []
    for f in foreningar:
        d = forening_till_dict(f)
        d["antal_bokningar"] = f["antal_bokningar"]
        ut.append(d)
    return jsonify(ut)


@app.route("/api/admin/installningar", methods=["GET"])
@admin_krav
def admin_hamta_installningar():
    with get_db() as conn:
        return jsonify(hamta_installningar(conn))


@app.route("/api/admin/installningar", methods=["PUT"])
@admin_krav
def admin_spara_installningar():
    data = request.get_json(force=True, silent=True) or {}
    tillatna = {"dorrkod", "adress", "telefon"}
    with get_db() as conn:
        for k, v in data.items():
            if k in tillatna:
                conn.execute(
                    "INSERT INTO installningar (nyckel, varde) VALUES (?, ?) "
                    "ON CONFLICT (nyckel) DO UPDATE SET varde = EXCLUDED.varde",
                    (k, str(v or "").strip()[:200]),
                )
        return jsonify({"ok": True, "installningar": hamta_installningar(conn)})


# ---------------------------------------------------------------------------
# Hälsokontroll (för Railway)
# ---------------------------------------------------------------------------

@app.route("/")
@app.route("/health")
def halsokontroll():
    return jsonify({"status": "ok", "tjanst": "foreningsbokning-api"})


# ---------------------------------------------------------------------------
# Uppstart
# ---------------------------------------------------------------------------

def skapa_admin_fran_env():
    admin_email = os.environ.get("ADMIN_EMAIL")
    admin_losenord = os.environ.get("ADMIN_PASSWORD")
    if admin_email and admin_losenord:
        ensure_admin(admin_email.strip().lower(), generate_password_hash(admin_losenord))
        print(f"[OK] Adminkonto klart för {admin_email}")
    else:
        print("[VARNING] ADMIN_EMAIL / ADMIN_PASSWORD är inte satta - inget adminkonto skapat.")


init_db()
skapa_admin_fran_env()
if os.environ.get("HALL_VAKEN", "1") == "1":
    hall_vaken()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)
