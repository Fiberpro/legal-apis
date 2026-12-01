"""Shared Gmail API email service for FiberPro."""
import logging
from typing import List, Optional, Tuple

from app.core.config import settings
from app.core.gmail_sender import send_gmail

logger = logging.getLogger("email_service")

SENDER_NAME = "FiberPro - Libro de Reclamaciones"


def _safe(value) -> str:
    """Devuelve `value` como string sin espacios, o '' si es None."""
    return (str(value) if value is not None else "").strip()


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


def send_legal_email(
    recipient: str,
    subject: str,
    body: str,
    pdf_path: Optional[str] = None,
    attachments: Optional[List[Tuple[str, str, bytes]]] = None,
    cc_receptor: bool = True,
) -> bool:
    """
    Envía la constancia. Devuelve True solo si el proveedor aceptó el correo.
    """
    recipient_clean = _safe(recipient)
    receptor = _safe(getattr(settings, "MAIL_USERNAME", None)) or _safe(
        getattr(settings, "MAIL_RECEPTOR", None)
    )

    files = _collect_attachments(pdf_path, attachments)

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