import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


DEFAULT_OCR_ENDPOINT = "https://gateway.pltplt.com/ai/process"
PROJECT_DIR = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Settings:
    deepseek_api_key: str = field(default="", repr=False)
    deepseek_model: str = "deepseek-flash"
    accounting_entity: str | None = None
    accounting_aliases: tuple[str, ...] = ()
    ocr_endpoint: str = DEFAULT_OCR_ENDPOINT
    ocr_public_base_url: str = ""
    audit_dir: Path | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(PROJECT_DIR / ".env")
        aliases = os.getenv("ACCOUNTING_ENTITY_ALIASES", "").split("|")
        audit_directory = os.getenv("FREIGHT_AUDIT_DIR", "").strip() or ".audit"
        return cls(
            deepseek_api_key=os.getenv("DEEPSEEK_API_KEY", "").strip(),
            deepseek_model=os.getenv("DEEPSEEK_MODEL", "").strip() or cls.deepseek_model,
            accounting_entity=os.getenv("ACCOUNTING_ENTITY", "").strip() or None,
            accounting_aliases=tuple(alias.strip() for alias in aliases if alias.strip()),
            ocr_endpoint=os.getenv("OCR_ENDPOINT", "").strip() or DEFAULT_OCR_ENDPOINT,
            ocr_public_base_url=os.getenv("OCR_PUBLIC_BASE_URL", "").strip().rstrip("/"),
            audit_dir=PROJECT_DIR / Path(audit_directory).expanduser(),
        )
