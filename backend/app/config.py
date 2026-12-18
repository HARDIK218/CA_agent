from functools import lru_cache
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Indian CA Document Chase & Pre-Filing Extraction System"
    app_env: str = "development"
    debug: bool = True
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    in_process_pipeline: bool = False

    # Database
    database_url: str = Field(
        default="postgresql+asyncpg://ca_user:ca_password@localhost:5432/ca_doc_chase"
    )
    database_url_sync: str = Field(
        default="postgresql+psycopg2://ca_user:ca_password@localhost:5432/ca_doc_chase"
    )

    # Redis & Celery
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"
    debounce_ttl_seconds: int = 60

    # S3 / MinIO / Local Disk Storage
    storage_backend: str = "s3"
    local_storage_dir: str = ".local_storage"
    s3_endpoint_url: str = "http://localhost:9000"
    s3_access_key: str = "minioadmin"
    s3_secret_key: str = "minioadmin"
    s3_bucket_name: str = "ca-documents"
    s3_region: str = "ap-south-1"

    # Security (AES-256 Fernet)
    fernet_key: str = "8bH3cK2pQ9xL5mN7vR1tY4wZ6aD0fG3jK8lP2sU5vX8="

    # OCR & LLM
    ocr_provider: str = "llamaparse"
    llama_cloud_api_key: str = ""
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"

    # WhatsApp & Email
    whatsapp_api_version: str = "v20.0"
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_verify_token: str = "ca_verify_token"
    whatsapp_app_secret: str = ""
    whatsapp_template_name: str = "ca_doc_checklist_reminder"
    whatsapp_template_lang: str = "en"
    upload_portal_base_url: str = "https://portal.cafirm.example.in/upload"
    email_provider: str = "resend"
    resend_api_key: str = ""
    email_from_address: str = "docs@cafirm.example.in"
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_username: str = ""
    smtp_password: str = ""

    # Accounting & Archive
    gdrive_parent_folder_id: str = ""
    gdrive_credentials_json: str = ""
    zoho_books_org_id: str = ""
    zoho_books_access_token: str = ""
    zoho_books_base_url: str = "https://www.zohoapis.in/books/v3"
    tally_company_name: str = "Sample CA Client Pvt Ltd"


@lru_cache
def get_settings() -> Settings:
    """Return cached application Settings instance."""
    return Settings()
