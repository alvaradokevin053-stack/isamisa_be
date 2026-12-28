from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    app_name: str = "G.I. ISAMISA API"
    database_url: str = "sqlite:///./gi_isamisa.db"
    database_pool_size: int = 10
    database_max_overflow: int = 20
    database_pool_recycle: int = 3600
    database_ssl: bool = False
    production: bool = False
    initial_admin_password: SecretStr | None = None
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    auth_cookie_secure: bool = False
    # Minutos sin actividad tras los cuales la sesión se cierra y se pide ingresar de nuevo.
    session_idle_minutes: int = 10
    # Carpeta de las fotos de catálogo; vacío = backend/product_photos.
    product_photos_dir: str = ""
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def allowed_origins(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

settings = Settings()
