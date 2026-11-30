"""
Envío de correos vía Gmail API (Google Workspace) con service account
y delegación de todo el dominio. Reemplaza a SendGrid en legal-apis.

Por qué Gmail API: va por HTTPS (443), DigitalOcean no la bloquea
(solo bloquea SMTP saliente). No usa contraseñas: solo el JSON de la
service account, autorizada únicamente con el scope gmail.send.

Variables de entorno:
  GMAIL_SA_FILE   Ruta al JSON de la service account dentro del contenedor
                  (por defecto /app/secrets/gmail-sa.json)
  GMAIL_SENDER    Buzón que envía (por defecto reclamos@fiberpro.com.pe)

Dependencias (requirements.txt):
  google-auth
  requests
"""
import base64
import logging
import mimetypes
import os
from email.message import EmailMessage
from email.utils import formataddr
from typing import Iterable, Optional, Sequence, Tuple, Union

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/gmail.send"]
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"

DEFAULT_SA_FILE = os.getenv("GMAIL_SA_FILE", "/app/secrets/gmail-sa.json")
DEFAULT_SENDER = os.getenv("GMAIL_SENDER", "reclamos@fiberpro.com.pe")

# Un adjunto puede ser:
#   - ruta a un archivo:            "/tmp/LRFP2026-000000021.pdf"
#   - tupla (nombre, bytes):        ("constancia.pdf", pdf_bytes)
#   - tupla (nombre, bytes, mime):  ("constancia.pdf", pdf_bytes, "application/pdf")
Attachment = Union[str, Tuple[str, bytes], Tuple[str, bytes, str]]

_sessions: dict = {}


def _session(sender: str, sa_file: str) -> AuthorizedSession:
    """Sesión autenticada que actúa en nombre de `sender` (cacheada por remitente)."""
    key = (sender, sa_file)
    if key not in _sessions:
        creds = service_account.Credentials.from_service_account_file(
            sa_file, scopes=SCOPES
        ).with_subject(sender)
        _sessions[key] = AuthorizedSession(creds)
    return _sessions[key]


def _as_list(value: Optional[Union[str, Iterable[str]]]) -> list:
    if not value:
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return [v for v in value if v]


def send_gmail(
    to: Union[str, Sequence[str]],
    subject: str,
    html: Optional[str] = None,
    text: Optional[str] = None,
    cc: Optional[Union[str, Sequence[str]]] = None,
    bcc: Optional[Union[str, Sequence[str]]] = None,
    attachments: Optional[Sequence[Attachment]] = None,
    sender: Optional[str] = None,
    sender_name: str = "FiberPro - Libro de Reclamaciones",
    reply_to: Optional[str] = None,
    sa_file: Optional[str] = None,
) -> bool:
    """
    Envía un correo. Devuelve True si Gmail lo aceptó, False si falló
    (el error queda en el log; nunca lanza excepción hacia la API).
    """
    sender = sender or DEFAULT_SENDER
    sa_file = sa_file or DEFAULT_SA_FILE
    to_list, cc_list, bcc_list = _as_list(to), _as_list(cc), _as_list(bcc)

    if not to_list:
        logger.error("send_gmail: sin destinatario (asunto=%r)", subject)
        return False

    msg = EmailMessage()
    msg["From"] = formataddr((sender_name, sender))
    msg["To"] = ", ".join(to_list)
    if cc_list:
        msg["Cc"] = ", ".join(cc_list)
    if bcc_list:
        msg["Bcc"] = ", ".join(bcc_list)
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["Subject"] = subject

    msg.set_content(text or "Este correo requiere un cliente compatible con HTML.")
    if html:
        msg.add_alternative(html, subtype="html")

    for att in attachments or []:
        if isinstance(att, str):
            filename = os.path.basename(att)
            with open(att, "rb") as fh:
                data = fh.read()
            mime = mimetypes.guess_type(filename)[0]
        else:
            filename, data = att[0], att[1]
            mime = att[2] if len(att) > 2 else mimetypes.guess_type(filename)[0]
        maintype, subtype = (mime or "application/octet-stream").split("/", 1)
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()

    try:
        resp = _session(sender, sa_file).post(SEND_URL, json={"raw": raw}, timeout=30)
    except Exception:
        logger.exception("Gmail API: error de conexión enviando a %s", to_list)
        return False

    if resp.status_code >= 300:
        logger.error(
            "Gmail API: HTTP %s enviando a %s: %s",
            resp.status_code, to_list, resp.text[:500],
        )
        return False

    logger.info(
        "Gmail API: enviado a %s (cc=%s) id=%s",
        to_list, cc_list, resp.json().get("id"),
    )
    return True


if __name__ == "__main__":
    # Prueba manual:
    #   docker exec fiberpro_fastapi python -m app.core.gmail_sender tu_correo@gmail.com
    import sys

    logging.basicConfig(level=logging.INFO)
    destino = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_SENDER
    ok = send_gmail(
        to=destino,
        subject="Prueba Gmail API - legal-apis",
        html="<p>Prueba de envío desde <b>legal-apis</b> vía Gmail API.</p>",
        text="Prueba de envío desde legal-apis vía Gmail API.",
    )
    print("OK" if ok else "FALLÓ")
    sys.exit(0 if ok else 1)