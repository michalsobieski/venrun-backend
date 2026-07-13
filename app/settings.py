"""Runtime settings (environment-driven). Game tuning does NOT live here —
that's game_config in the DB. These are deployment concerns only."""
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql://territory:territory@localhost:5432/territory"
    environment: str = "dev"          # dev | staging | prod
    # Sign in with Apple verification (wired in api/auth.py; the app sends
    # its identity token, we verify against Apple's JWKS).
    apple_bundle_id: str = "com.CHANGEME.territoryrunner"

    class Config:
        env_prefix = "TERRITORY_"


settings = Settings()
