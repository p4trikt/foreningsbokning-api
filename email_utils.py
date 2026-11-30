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

# ---------------------------------------------------------------- HTML-mejl i hemsidans tema
import html as _html
import re as _re

_NAVY, _GULD, _GULD_LJUS, _KREM, _INK, _STEN = "#0E2045", "#E3A900", "#F5CB45", "#F6F3EA", "#1C1A14", "#726C59"
_LOGGA = "https://sdskanebutiken.se/wp-content/themes/skanebutiken/assets/img/sd-skrift.png"


def _lank(t):
    t = _html.escape(t)
    return _re.sub(r"(https?://[^\s<]+)", rf'<a href="\1" style="color:{_NAVY};font-weight:bold">\1</a>', t)


def _html_fran_text(rubrik: str, body: str) -> str:
    """Bygger ett mejl i hemsidans färger av den vanliga texten.
    Rader som 'Vad: …' blir en tabell, 'Kod till dörren: …' lyfts fram."""
    block = [b.strip("\n") for b in _re.split(r"\n\s*\n", body.strip()) if b.strip()]
    delar = []
    for i, b in enumerate(block):
        rader = [r for r in b.split("\n") if r.strip()]
        if i == len(block) - 1 and rader and rader[0].startswith("Hälsningar"):
            delar.append(f'<p style="margin:24px 0 0;color:{_STEN};font-size:14px">Hälsningar<br><strong style="color:{_NAVY}">SD Skånebutiken</strong></p>')
            continue
        kod = [r for r in rader if r.startswith("Kod till dörren")]
        andra = [r for r in rader if not r.startswith("Kod till dörren")]
        nyckel = [r for r in andra if _re.match(r"^[^:\n]{2,28}: \S", r)]
        if andra and len(nyckel) == len(andra):
            tr = ""
            for r in andra:
                k, v = r.split(": ", 1)
                tr += (f'<tr><td style="padding:9px 14px 9px 0;color:{_STEN};font-size:12px;font-weight:bold;text-transform:uppercase;'
                       f'letter-spacing:.06em;vertical-align:top;white-space:nowrap;border-top:1px solid #e4dfd0">{_html.escape(k)}</td>'
                       f'<td style="padding:9px 0;color:{_INK};font-size:15px;border-top:1px solid #e4dfd0">{_lank(v)}</td></tr>')
            delar.append(f'<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;margin:6px 0 16px">{tr}</table>')
        elif andra:
            delar.append(f'<p style="margin:0 0 16px;font-size:15px;line-height:1.6;color:{_INK}">{"<br>".join(_lank(r) for r in andra)}</p>')
        for r in kod:
            k, v = r.split(": ", 1) if ": " in r else (r, "")
            delar.append(f'<div style="margin:6px 0 18px;padding:16px 18px;background:{_NAVY};border-top:4px solid {_GULD};border-radius:8px">'
                         f'<div style="color:{_GULD_LJUS};font-size:12px;font-weight:bold;text-transform:uppercase;letter-spacing:.06em">{_html.escape(k)}</div>'
                         f'<div style="color:{_KREM};font-size:28px;font-weight:bold;letter-spacing:.12em;margin-top:4px">{_html.escape(v)}</div></div>')
    inre = "".join(delar)
    return (
        '<!doctype html><html lang="sv"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        f'<body style="margin:0;padding:0;background:{_KREM};font-family:Arial,Helvetica,sans-serif">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{_KREM}"><tr><td align="center" style="padding:24px 12px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;background:#ffffff;border-radius:10px;overflow:hidden">'
        f'<tr><td style="background:{_NAVY};padding:20px 26px;border-bottom:4px solid {_GULD}">'
        f'<img src="{_LOGGA}" alt="Sverigedemokraterna" height="26" style="height:26px;vertical-align:middle;border:0">'
        f'<span style="color:{_KREM};font-size:20px;font-weight:bold;vertical-align:middle;margin-left:10px"><span style="color:{_GULD_LJUS}">Skåne</span>butiken</span></td></tr>'
        f'<tr><td style="padding:26px 26px 28px"><h1 style="margin:0 0 16px;font-size:22px;line-height:1.3;color:{_NAVY}">{_html.escape(rubrik)}</h1>{inre}</td></tr>'
        f'<tr><td style="background:{_KREM};padding:14px 26px;color:{_STEN};font-size:12px">SD Skånebutiken &middot; Ängdalavägen 11i, 281 33 Hässleholm &middot; skanebutiken@sd.se</td></tr>'
        '</table></td></tr></table></body></html>'
    )


def _send_via_wordpress(to_email: str, subject: str, body: str, html: str = "") -> bool:
    import hashlib
    import hmac
    import time
    payload = json.dumps({"to": to_email, "subject": subject, "body": body,
                          "reply_to": REPLY_TO, "html": html, "ts": int(time.time())}, ensure_ascii=False).encode("utf-8")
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


def send_email(to_email: str, subject: str, body: str, rubrik: str = "") -> bool:
    """Skickar ett textmejl. Returnerar True om det skickades (eller
    loggades, i icke-konfigurerat läge), False om ett fel uppstod."""
    if not to_email:
        return False

    if SSO_SECRET and MAIL_VIA_WP_URL:
        try:
            html = _html_fran_text(rubrik or subject, body)
        except Exception as e:  # noqa: BLE001
            print(f"[E-POST] Kunde inte bygga HTML: {e}")
            html = ""
        if _send_via_wordpress(to_email, subject, body, html):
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
        delar = []
        if b.get("start_tid"):
            delar.append(f"hämtas ca {b['start_tid']}")
        if b.get("slut_tid"):
            delar.append(f"lämnas ca {b['slut_tid']}")
        text += f" ({', '.join(delar)})"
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
