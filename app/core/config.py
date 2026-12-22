from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """App configuration, loaded from the .env file (or from real environment
    variables, which is how a deployment supplies them)."""

    database_url: str
    jwt_secret: str
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    # The origins a browser is allowed to call the API from, comma-separated.
    # The default is the local Vite dev server; a deployment sets its own site.
    cors_origins: str = "http://localhost:5173"

    # ONTAP storage. Off by default, so the app still runs where the lab isn't
    # reachable (the Vercel deploy, the Mac). Turn it on in .env on the home PC.
    ontap_enabled: bool = False
    ontap_host: str = "192.168.20.20"  # cluster management LIF
    ontap_user: str = "admin"
    ontap_password: str = ""
    ontap_verify_ssl: bool = False  # the lab cluster uses a self-signed certificate
    ontap_svm: str = "SVM-1"
    ontap_aggregate: str = "aggr1"
    ontap_domain: str = "OFEKLAB"  # AD domain the app users live in
    ontap_cifs_server: str = "SVM1.ofeklab.local"
    task_volume_size_mb: int = 500

    model_config = SettingsConfigDict(env_file=".env")

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def sqlalchemy_url(self) -> str:
        """The database URL in the form SQLAlchemy accepts.

        Hosted Postgres providers hand out URLs on the `postgres://` scheme,
        which SQLAlchemy 2 dropped; it only recognises `postgresql://`.
        """
        prefix = "postgres://"
        if self.database_url.startswith(prefix):
            return "postgresql://" + self.database_url[len(prefix):]
        return self.database_url


settings = Settings()
