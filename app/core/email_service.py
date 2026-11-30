"""
Servicio de envío de correos legales (libro de reclamaciones).

- FiberPro: Gmail API (Google Workspace) con service account y delegación
  de dominio, enviando como MAIL_USERNAME (reclamos@fiberpro.com.pe).
  Ver app/core/gmail_sender.py.
- MaxPro: sigue por SendGrid (SENDGRID_API_KEY_MP) mientras maxpro.com.pe
  no esté en el mismo Google Workspace.

Motivo del cambio (2026-11-30): la SENDGRID_API_KEY de FiberPro era inválida
(HTTP 401) y las constancias no se estaban enviando. DigitalOcean bloquea SMTP
saliente, por eso se usa Gmail API (HTTPS).

La firma de send_legal_email no cambió: services.py no necesita cambios.
"""
import base64
import logging
from typing import List, Optional, Tuple

from sendgrid import SendGridAPIClient
from sendgrid.helpers.mail import Mail, From, To, Content, Attachment, MimeType

from app.core.config import settings
from app.core.gmail_sender import send_gmail

logger = logging.getLogger("email_service")

SENDER_NAME = "FiberPro - Libro de Reclamaciones"


def _safe(value) -> str:
    """Devuelve `value` como string sin espacios, o '' si es None."""
    return (str(value) if value is not None else "").strip()


def _build_sendgrid_attachment(filename: str, content_type: str, file_bytes: bytes) -> Attachment:
    att = Attachment()
    att.file_content = base64.b64encode(file_bytes).decode("ascii")
    att.file_name = filename
    att.file_type = content_type or "application/octet-stream"
    att.disposition = "attachment"
    return att


def _collect_attachments(
    pdf_path: Optional[str],
    attachments: Optional[List[Tuple[str, str, bytes]]],
) -> List[Tuple[str, str, bytes]]:
    """Une el PDF de constancia y los adjuntos del frontend en (nombre, mime, bytes)."""
    result: List[Tuple[str, str, bytes]] = []
    if pdf_path:
        try:
            with open(pdf_path, "rb") as f:
                result.append(("Constancia_Legal.pdf", "application/pdf", f.read()))
        except Exception as e:
            logger.error("Error adjuntando PDF %s: %s", pdf_path, e)
    for item in attachments or []:
        try:
            name, mime, file_bytes = item
            result.append((name, mime or "application/octet-stream", file_bytes))
        except Exception as e:
            logger.warning("Adjunto inválido %r: %s", item, e)
    return result


def _send_via_sendgrid(
    api_key: str,
    from_addr: str,
    to_list: List[str],
    subject: str,
    body: str,
    files: List[Tuple[str, str, bytes]],
) -> bool:
    mail = Mail(
        from_email=From(from_addr),
        to_emails=[To(e) for e in to_list],
        subject=subject,
    )
    mail.add_content(Content(MimeType.text, body))
    for name, mime, file_bytes in files:
        mail.add_attachment(_build_sendgrid_attachment(name, mime, file_bytes))
    try:
        response = SendGridAPIClient(api_key).send(mail)
        status = getattr(response, "status_code", 0)
        if 200 <= status < 300:
            logger.info("Email enviado vía SendGrid a %s (status=%s)", to_list, status)
            return True
        logger.error("SendGrid status=%s enviando a %s", status, to_list)
        return False
    except Exception as e:
        logger.exception("Error enviando email vía SendGrid a %s: %s", to_list, e)
        return False


def send_legal_email(
    recipient: str,
    subject: str,
    body: str,
    pdf_path: Optional[str] = None,
    attachments: Optional[List[Tuple[str, str, bytes]]] = None,
    cc_receptor: bool = True,
    from_email_maxpro: Optional[str] = None,
    api_key_override: Optional[str] = None,
) -> bool:
    """
    Envía la constancia. Devuelve True solo si el proveedor aceptó el correo.
    """
    recipient_clean = _safe(recipient)
    receptor = _safe(getattr(settings, "MAIL_USERNAME", None)) or _safe(
        getattr(settings, "MAIL_RECEPTOR", None)
    )

    files = _collect_attachments(pdf_path, attachments)

    # --- MaxPro: se mantiene en SendGrid ---
    if from_email_maxpro:
        from_addr = _safe(from_email_maxpro)
        api_key = _safe(api_key_override) or _safe(getattr(settings, "SENDGRID_API_KEY_MP", None))
        if not api_key:
            logger.error("SENDGRID_API_KEY_MP no configurada — abortando envío MaxPro")
            return False
        to_list = [e for e in [recipient_clean] if e]
        if cc_receptor and receptor and receptor != recipient_clean:
            to_list.append(receptor)
        if not to_list:
            logger.warning("No hay destinatarios válidos (MaxPro)")
            return False
        return _send_via_sendgrid(api_key, from_addr, to_list, subject, body, files)

    # --- FiberPro: Gmail API ---
    from_addr = _safe(getattr(settings, "MAIL_USERNAME", None)) or "reclamos@fiberpro.com.pe"

    if not recipient_clean:
        logger.warning("No hay destinatario válido")
        return False

    cc = [receptor] if (cc_receptor and receptor and receptor != recipient_clean) else []

    return send_gmail(
        to=recipient_clean,
        cc=cc,
        subject=subject,
        text=body,
        attachments=[(name, data, mime) for name, mime, data in files],
        sender=from_addr,
        sender_name=SENDER_NAME,
    )