"""Gmail API sender for MaxPro using a service account with domain-wide delegation."""
import base64
import logging
import mimetypes
import os
from email.message import EmailMessage
from email.utils import formataddr
from typing import Iterable, Optional, Sequence, Tuple, Union

from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account
from requests.exceptions import RequestException

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/gmail.send"]
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
SENDER_NAME = "MAXPRO - Libro de Reclamaciones"

MAXPRO_GMAIL_SENDER = os.getenv("MAXPRO_GMAIL_SENDER", "reclamos@maxpro.com.pe").strip()
DEFAULT_MAXPRO_GMAIL_SA_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "secrets",
    "maxpro-gmail-sa.json",
)
MAXPRO_GMAIL_SA_FILE = os.getenv(
    "MAXPRO_GMAIL_SA_FILE", DEFAULT_MAXPRO_GMAIL_SA_FILE
).strip()

Attachment = Union[str, Tuple[str, bytes], Tuple[str, bytes, str]]

_sessions: dict = {}

def _as_list(value: Optional[Union[str, Iterable[str]]]) -> list:
    if not value:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return [item for item in value if item]

def _get_session(sender: str, sa_file: str) -> AuthorizedSession:
    key = (sender, sa_file)
    if key not in _sessions:
        credentials = service_account.Credentials.from_service_account_file(
            sa_file, scopes=SCOPES
        ).with_subject(sender)
        _sessions[key] = AuthorizedSession(credentials)
    return _sessions[key]

def send_gmail_mp(
    to: Union[str, Sequence[str]],
    subject: str,
    text: Optional[str] = None,
    html: Optional[str] = None,
    cc: Optional[Union[str, Sequence[str]]] = None,
    bcc: Optional[Union[str, Sequence[str]]] = None,
    attachments: Optional[Sequence[Attachment]] = None,
) -> bool:
    """Send a MaxPro email using Gmail API and domain-wide delegation."""
    if not MAXPRO_GMAIL_SENDER:
        logger.error("MaxPro Gmail configuration is missing: MAXPRO_GMAIL_SENDER")
        return False

    to_list = _as_list(to)
    cc_list = _as_list(cc)
    bcc_list = _as_list(bcc)
    if not to_list:
        logger.error("MaxPro Gmail: no recipient (subject=%r)", subject)
        return False

    message = EmailMessage()
    message["From"] = formataddr((SENDER_NAME, MAXPRO_GMAIL_SENDER))
    message["To"] = ", ".join(to_list)
    if cc_list:
        message["Cc"] = ", ".join(cc_list)
    if bcc_list:
        message["Bcc"] = ", ".join(bcc_list)
    message["Subject"] = subject
    message.set_content(text or "This email requires a client that supports HTML.")
    if html:
        message.add_alternative(html, subtype="html")

    for attachment in attachments or []:
        if isinstance(attachment, str):
            filename = os.path.basename(attachment)
            with open(attachment, "rb") as file:
                data = file.read()
            content_type = mimetypes.guess_type(filename)[0]
        else:
            filename, data = attachment[0], attachment[1]
            content_type = attachment[2] if len(attachment) > 2 else mimetypes.guess_type(filename)[0]

        maintype, separator, subtype = (content_type or "application/octet-stream").partition("/")
        if not separator:
            maintype, subtype = "application", "octet-stream"
        message.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)

    raw_message = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
    try:
        session = _get_session(MAXPRO_GMAIL_SENDER, MAXPRO_GMAIL_SA_FILE)
        response = session.post(SEND_URL, json={"raw": raw_message}, timeout=30)
    except (GoogleAuthError, OSError, RequestException, ValueError):
        logger.exception("MaxPro Gmail API request failed for recipients %s", to_list)
        return False

    if response.status_code >= 300:
        logger.error(
            "MaxPro Gmail API returned HTTP %s for recipients %s: %s",
            response.status_code,
            to_list,
            response.text[:500],
        )
        return False

    logger.info("MaxPro email accepted by Gmail API for recipients %s", to_list)
    return True
