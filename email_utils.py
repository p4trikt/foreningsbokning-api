"""
Mejlutskick via SMTP (inbyggt i Python, inga externa paket).
Konfigureras via miljövariabler (se .env.example). Om SMTP inte är
konfigurerat loggas mejlet bara till konsolen istället för att skickas,
så resten av systemet fungerar även innan mejlkontot är på plats.
"""
import json
import os
import smtplib
import ssl
import urllib.request
from email.mime.text import MIMEText

SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
FROM_EMAIL = os.environ.get("FROM_EMAIL", SMTP_USER)
ADMIN_NOTIFY_EMAIL = os.environ.get("ADMIN_NOTIFY_EMAIL", "")


BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "")
FROM_NAME = os.environ.get("FROM_NAME", "SD Skånebutiken")


def _is_configured() -> bool:
    return bool(SMTP_HOST and SMTP_USER and SMTP_PASSWORD and FROM_EMAIL)


def _send_via_brevo(to_email: str, subject: str, body: str) -> bool:
    """Skickar via Brevos HTTP-API (port 443). Fungerar på Railway, som
    blockerar vanlig SMTP på de flesta planer."""
    payload = json.dumps({
        "sender": {"name": FROM_NAME, "email": FROM_EMAIL},
        "to": [{"email": to_email}],
        "subject": subject,
        "textContent": body,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=payload,
        headers={
            "api-key": BREVO_API_KEY,
            "content-type": "application/json",
            "accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception as e:
        print(f"[E-POST-FEL] Brevo kunde inte skicka till {to_email}: {e}")
        return False


# Mejlen skickas helst via hemsidan (WordPress + WP Mail SMTP), samma väg som
# orderbekräftelserna. Anropet signeras med den delade nyckeln SSO_SECRET.
SSO_SECRET = os.environ.get("SSO_SECRET", "")
MAIL_VIA_WP_URL = os.environ.get("MAIL_VIA_WP_URL", "https://sdskanebutiken.se/?rest_route=/skb/v1/mejl")
REPLY_TO = os.environ.get("REPLY_TO", "skanebutiken@sd.se")


def _send_via_wordpress(to_email: str, subject: str, body: str) -> bool:
    import hashlib
    import hmac
    import time
    payload = json.dumps({"to": to_email, "subject": subject, "body": body,
                          "reply_to": REPLY_TO, "ts": int(time.time())}, ensure_ascii=False).encode("utf-8")
    sig = hmac.new(SSO_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        MAIL_VIA_WP_URL, data=payload, method="POST",
        headers={"Content-Type": "application/json", "X-SKB-Signatur": sig, "User-Agent": "Skanebutiken-bokning/2"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            svar = json.loads(resp.read().decode("utf-8") or "{}")
            if svar.get("ok"):
                print(f"[E-POST] Skickat via hemsidan till {to_email}: {subject}")
                return True
            print(f"[E-POST-FEL] Hemsidan kunde inte skicka till {to_email}: {svar}")
    except Exception as e:  # noqa: BLE001
        print(f"[E-POST-FEL] Kunde inte nå hemsidan för mejl till {to_email}: {e}")
    return False


def send_email(to_email: str, subject: str, body: str) -> bool:
    """Skickar ett textmejl. Returnerar True om det skickades (eller
    loggades, i icke-konfigurerat läge), False om ett fel uppstod."""
    if not to_email:
        return False

    if SSO_SECRET and MAIL_VIA_WP_URL:
        if _send_via_wordpress(to_email, subject, body):
            return True
        if not (BREVO_API_KEY or _is_configured()):
            return False

    if BREVO_API_KEY and FROM_EMAIL:
        return _send_via_brevo(to_email, subject, body)

    if not _is_configured():
        print("=" * 60)
        print("[E-POST EJ KONFIGURERAD - visar bara innehållet]")
        print(f"Till: {to_email}")
        print(f"Ämne: {subject}")
        print(body)
        print("=" * 60)
        return True

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = FROM_EMAIL
    msg["To"] = to_email

    try:
        context = ssl.create_default_context()
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            server.starttls(context=context)
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(FROM_EMAIL, [to_email], msg.as_string())
        return True
    except Exception as e:
        print(f"[E-POST-FEL] Kunde inte skicka till {to_email}: {e}")
        return False


MANADER = ["januari", "februari", "mars", "april", "maj", "juni", "juli",
           "augusti", "september", "oktober", "november", "december"]


def _datum(s):
    try:
        y, m, d = (int(x) for x in s.split("-"))
        return f"{d} {MANADER[m - 1]} {y}"
    except (ValueError, AttributeError, IndexError):
        return s or ""


def _vad(b):
    """T.ex. '2 st Trådlösa headset'."""
    namn = b.get("objekt_namn") or "Bokning"
    return f"{b['antal']} st {namn}" if (b.get("antal") or 1) > 1 else namn


def _nar(b):
    if b.get("enhet") == "timme":
        return f"{_datum(b['start_datum'])} kl. {b.get('start_tid')}–{b.get('slut_tid')}"
    if b["start_datum"] == b["slut_datum"]:
        text = _datum(b["start_datum"])
    else:
        text = f"{_datum(b['start_datum'])} till {_datum(b['slut_datum'])}"
    if b.get("start_tid") or b.get("slut_tid"):
        text += f" (hämtas ca {b.get('start_tid') or '–'}, lämnas ca {b.get('slut_tid') or '–'})"
    return text


def _tillval_text(b, objekt):
    rader = []
    for t in objekt.get("tillval") or []:
        v = (b.get("tillval") or {}).get(t.get("nyckel"))
        if t.get("typ") == "val" and v:
            rader.append(f"{t.get('etikett')}: {v}")
        elif t.get("typ") == "ja_nej" and v:
            rader.append(t.get("etikett"))
    return "".join(f"{r}\n" for r in rader)


def notify_admin_ny_bokning(b, objekt):
    if not ADMIN_NOTIFY_EMAIL:
        print("[VARNING] ADMIN_NOTIFY_EMAIL är inte satt - ingen adminnotis skickad.")
        return False
    body = (
        "En ny bokning väntar på godkännande.\n\n"
        f"Förening: {b.get('forening_namn')} ({b.get('forening_email')}"
        f"{', ' + b['forening_telefonnr'] if b.get('forening_telefonnr') else ''})\n"
        f"Vad: {_vad(b)}\n"
        f"När: {_nar(b)}\n"
        f"{_tillval_text(b, objekt)}"
        f"{'Meddelande: ' + b['kommentar'] + chr(10) if b.get('kommentar') else ''}"
        f"Bokningsnummer: {b['id']}\n\n"
        "Godkänn eller neka på https://sdskanebutiken.se/admin/"
    )
    return send_email(ADMIN_NOTIFY_EMAIL, f"Ny bokning: {_vad(b)}", body)


def notify_admin_avbokad(b):
    if not ADMIN_NOTIFY_EMAIL:
        return False
    body = (
        f"{b.get('forening_namn')} har avbokat:\n\n"
        f"Vad: {_vad(b)}\nNär: {_nar(b)}\nBokningsnummer: {b['id']}\n"
    )
    return send_email(ADMIN_NOTIFY_EMAIL, f"Avbokad: {_vad(b)}", body)


def notify_forening_mottagen(b, objekt):
    body = (
        "Tack! Vi har tagit emot er bokningsförfrågan. Den väntar på godkännande, "
        "och ni får ett nytt mejl när vi har gått igenom den.\n\n"
        f"Vad: {_vad(b)}\n"
        f"När: {_nar(b)}\n"
        f"{_tillval_text(b, objekt)}"
        f"Bokningsnummer: {b['id']}\n\n"
        "Era bokningar finns på https://sdskanebutiken.se/boka/\n\n"
        "Hälsningar\nSD Skånebutiken"
    )
    return send_email(b.get("forening_email"), f"Vi har tagit emot er bokning: {_vad(b)}", body)


def notify_forening_bekraftad(b, objekt, inst):
    adress = inst.get("adress") or "Ängdalavägen 11i, 281 33 Hässleholm"
    kod = (inst.get("dorrkod") or "").strip()
    tel = inst.get("telefon") or ""
    if objekt.get("typ") == "bil":
        hamtning = (
            f"Bilen hämtas och lämnas på {adress}, på den tid ni har kommit överens om. "
            "Det går bra även kväll och natt. Nycklarna hämtas i och hängs tillbaka i nyckelskåpet."
        )
        kodtext = f"Kod till dörren och nyckelskåpet: {kod}" if kod else ""
    elif objekt.get("enhet") == "timme":
        hamtning = f"Videohörnan finns i vår lokal på {adress}. Kom på er bokade tid."
        if (b.get("tillval") or {}).get("hjalp"):
            hamtning += " Ni har bett om hjälp, så någon från Skånebutiken möter er."
        kodtext = f"Kod till dörren: {kod}" if kod else ""
    else:
        hamtning = (
            f"Ni hämtar och lämnar på {adress}, i stort sett när det passar er. "
            "Vi har bemanning varje torsdag kl. 10-17, men ni kommer in själva med koden även andra tider."
        )
        kodtext = f"Kod till dörren: {kod}" if kod else ""
    body = (
        "Er bokning är godkänd.\n\n"
        f"Vad: {_vad(b)}\n"
        f"När: {_nar(b)}\n"
        f"{_tillval_text(b, objekt)}"
        f"Bokningsnummer: {b['id']}\n\n"
        f"{hamtning}\n"
        f"{kodtext + chr(10) if kodtext else ''}"
        "Lämna tillbaka allt i samma skick och på samma plats.\n\n"
        f"{'Frågor? Ring ' + tel + ' eller svara på det här mejlet.' if tel else 'Frågor? Svara på det här mejlet.'}\n\n"
        "Hälsningar\nSD Skånebutiken"
    )
    return send_email(b.get("forening_email"), f"Bokningen är godkänd: {_vad(b)}", body)


def notify_forening_nekad(b, anledning=""):
    body = (
        "Tyvärr kan vi inte godkänna den här bokningen:\n\n"
        f"Vad: {_vad(b)}\nNär: {_nar(b)}\n"
        f"{'Anledning: ' + anledning + chr(10) if anledning else ''}"
        "\nVälkomna att boka en annan tid på https://sdskanebutiken.se/boka/\n\n"
        "Hälsningar\nSD Skånebutiken"
    )
    return send_email(b.get("forening_email"), f"Bokningen kunde inte godkännas: {_vad(b)}", body)
