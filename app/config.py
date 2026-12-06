"""
Configuration management using Pydantic Settings
"""
import os

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from functools import lru_cache


class Settings(BaseSettings):
    """Application settings"""

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=False,
        env_ignore_empty=True,
        extra="ignore",
    )
    
    # Database
    database_url: str
    
    # WhatsApp
    whatsapp_api_token: str
    whatsapp_phone_number_id: str
    whatsapp_business_account_id: str
    whatsapp_verify_token: str
    
    # AI (Groq - FREE!)
    groq_api_key: str

    # AI chat/vision — Google Gemini Flash (free tier, confirmed in AI
    # Studio's own rate-limit page 2026-10: 500 requests/day per model, not
    # a token budget — see the "Uso de IA" admin dashboard's daily_requests
    # limit for gemini-3.5-flash-lite / gemini-3.1-flash-lite)
    gemini_api_key: str = ""

    # AI chat — Cerebras (free tier: 1M tokens/day for gpt-oss-120b, the
    # same model Groq's "IA120b" variant uses — OpenAI-compatible endpoint,
    # see app/bot/ai_handler.py's _PROVIDER_ENDPOINTS)
    cerebras_api_key: str = ""

    # AI chat — OpenRouter (added 2026-12 for high-season headroom: one key
    # gives access to many open-weight models; the free ones rotate, so
    # which exact models we use can go stale — see _PROVIDER_ENDPOINTS and
    # the "ia_openrouter_*" bot_ab_variants rows for the current picks)
    openrouter_api_key: str = ""

    # AI Vision — Anthropic Claude (receipt scanning)
    anthropic_api_key: str = ""

    # Google Sheets — bidirectional sync for the "Flujo de Caja" ledger
    # (app/booking/sheets_sync.py). Full service-account JSON as a string.
    google_service_account_json: str = ""
    google_flujo_caja_sheet_id: str = "1-EMhpS4r2yfpCg-Rc2d1fBhcRdRNhedrGzCEqR95_U4"

    # Google Sheets — read-only ingestion of Tomás's real finance ledger
    # (app/booking/finanzas_movimientos_sync.py), reuses the same service
    # account as above.
    google_finanzas_sheet_id: str = "1uuRKhKRi3JfC8rxcs1bnA6I_apxfaB1jdsqeSUK2CFQ"

    # Bot
    bot_name: str = "Capitan HotBoat"
    business_name: str = "Hot Boat"
    business_phone: str = "+56 9 75780920"
    business_email: str = "info@hotboatchile.com"
    business_website: str = "https://hotboatchile.com/es/"
    # Meta Pixel (optional). Injected on /pagar for PageView + InitiateCheckout.
    meta_pixel_id: str = ""
    # TikTok Pixel (optional). Same pages as meta_pixel_id. Env: TIKTOK_PIXEL_ID.
    tiktok_pixel_id: str = ""
    # Google Tag Manager (optional). Same pages as meta_pixel_id.
    gtm_container_id: str = ""
    # Meta Marketing API token for ad name lookup (optional — falls back to whatsapp_api_token)
    meta_marketing_token: str = ""
    # Facebook Page ID linked to the WhatsApp Business Account (required for Conversions API)
    meta_page_id: str = ""
    
    # Automations
    automation_phone_numbers: str = ""  # Comma-separated phone numbers for automation notifications
    
    # Email notifications (using Resend API - works on Railway)
    email_enabled: bool = False
    resend_api_key: str = ""
    email_from: str = "onboarding@resend.dev"  # Change to your verified domain
    # Booking confirmations (e.g. Reservas HotBoat <noreply@reservas.hotboat.cl>)
    resend_from_confirmations: str = ""
    # Optional BCC for every transactional booking email (comma-separated)
    resend_bcc_booking: str = ""
    notification_emails: str = ""  # Comma-separated list of emails to notify
    # Direct URL of the logo image used in booking emails (must be publicly accessible)
    email_logo_url: str = ""

    # Which provider app/email/send_email.py uses: "resend" or "ses". Global
    # flag, not per-trigger — see app/email/send_email.py for why.
    email_provider: str = "resend"
    # AWS SES (sesv2) — alternate provider, gradual cutover from Resend
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_region: str = "us-east-2"
    # Required for SES to publish Bounce/Complaint/Delivery events to SNS —
    # without a configuration set attached to the send, no events fire at all.
    ses_configuration_set: str = ""
    # Non-negotiable staging safety valve: when set, ALL outgoing mail (any
    # provider) is redirected to this single address instead of the real
    # recipient/bcc. Must never be set in production.
    email_override_to: str = ""

    # Web Push (PWA notifications) — generate with: openssl ecparam -name prime256v1 -genkey
    vapid_private_key: str = ""
    vapid_public_key: str = ""

    # Chat authentication
    chat_username: str = "administrador"
    chat_password: str = "administrador"
    session_secret: str = ""  # Set in Railway env vars for persistence across restarts
    
    # Server
    port: int = 8000
    host: str = "0.0.0.0"
    environment: str = "production"  # Options: production, staging, development
    log_level: str = "INFO"
    
    @property
    def is_production(self) -> bool:
        """Check if running in production"""
        return self.environment.lower() == "production"
    
    @property
    def is_staging(self) -> bool:
        """Check if running in staging/beta"""
        return self.environment.lower() in ["staging", "beta"]
    
    @property
    def is_development(self) -> bool:
        """Check if running in development"""
        return self.environment.lower() == "development"

    @model_validator(mode="after")
    def resolve_meta_pixel_id_from_aliases(self):
        """Railway/UI may use another env name or paste IDs with invisible characters."""
        from app.meta_pixel import is_meta_pixel_enabled

        if is_meta_pixel_enabled(self.meta_pixel_id):
            return self
        for key in ("META_PIXEL_ID", "FACEBOOK_PIXEL_ID", "FB_PIXEL_ID"):
            raw = os.environ.get(key)
            if raw is None:
                continue
            if is_meta_pixel_enabled(raw):
                object.__setattr__(self, "meta_pixel_id", str(raw).strip())
                break
        return self


@lru_cache()
def get_settings() -> Settings:
    """Get cached settings instance"""
    return Settings()








