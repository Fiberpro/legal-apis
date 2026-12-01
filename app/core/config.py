from typing import Optional
from pydantic_settings import BaseSettings, SettingsConfigDict
class Settings(BaseSettings):
    # --- Odoo principal (FiberPro / Lima) -------------------------------
    ODOO_URL: str
    ODOO_DB: str
    ODOO_USER: str
    ODOO_PASSWORD: str
    # --- Odoo secundario (MaxPro / Chincha - Pisco) ---------------------
    # Si tu despliegue no usa la segunda instancia, puedes omitirlas del .env;
    # la inicialización del cliente se validará al primer uso.
    ODOO_URL_2: Optional[str] = None
    ODOO_DB_2: Optional[str] = None
    ODOO_USER_2: Optional[str] = None
    ODOO_PASSWORD_2: Optional[str] = None
    # --- SMTP (legacy / fallback opcional) -------------------------------
    MAIL_SERVER: Optional[str] = None
    MAIL_PORT: Optional[int] = None
    MAIL_USE_TLS: Optional[bool] = None
    MAIL_USE_SSL: Optional[bool] = None
    MAIL_USERNAME: Optional[str] = None
    MAIL_PASSWORD: Optional[str] = None
    # --- Copia interna obligatoria ---------------------------------------
    # MAIL_RECEPTOR recibe siempre una copia del correo para registro
    # interno, independientemente de si el usuario autorizó el envío.
    MAIL_RECEPTOR: Optional[str] = None
    # --- Destinatario de copia administrativa de MaxPro ----------------
    MAIL_USERNAME_MP: Optional[str] = None
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )
settings = Settings()