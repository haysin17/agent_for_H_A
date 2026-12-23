import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

READ_DOMAINS = frozenset(
    {"light", "switch", "sensor", "binary_sensor", "climate", "camera", "weather"}
)
CONTROL_DOMAINS = frozenset({"light", "switch", "climate"})
CONFIRM_DOMAINS = frozenset({"climate", "switch"})
CLIMATE_SERVICES = ("set_temperature", "set_hvac_mode")
HVAC_MODES = ("heat", "auto", "off")
ALLOWED_SERVICES = frozenset({"turn_on", "turn_off", "toggle", *CLIMATE_SERVICES})
SERVICE_DATA_RULES = {
    ("light", "turn_on"): {"brightness_pct": (0, 100)},
    ("climate", "set_temperature"): {"temperature": (5, 30)},
}
ENTITY_ID_PATTERN = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")
ENTITY_ID_SCHEMA = {
    "type": "string",
    "pattern": r"^[a-z0-9_]+\.[a-z0-9_]+$",
}
DEFAULT_OLLAMA_CA_CERT = r"D:\porada-access-ca.crt"


def is_valid_entity_id(entity_id: str) -> bool:
    return isinstance(entity_id, str) and ENTITY_ID_PATTERN.fullmatch(entity_id) is not None


@dataclass(frozen=True)
class Settings:
    ollama_host: str = ""
    ollama_key: str = field(default="", repr=False)
    ollama_ca_cert: str | None = None
    model: str = "qwen3:14b"
    ha_url: str = "http://homeassistant:8123"
    ha_token: str = field(default="", repr=False)
    telegram_bot_token: str = field(default="", repr=False)
    telegram_allowed_user_ids: str = ""
    ollama_timeout: int = 120
    ha_timeout: int = 10
    ha_history_timeout: int = 30
    telegram_poll_timeout: int = 25
    home_timezone: str = "Europe/Kyiv"
    voice_model: str = ""
    max_steps: int = 8
    max_tool_calls: int = 12
    max_history_turns: int = 20
    max_tool_output_chars: int = 3500
    state_dir: Path = Path(".ha-agent")
    ha_dashboard_url: str = ""
    vision_model: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        cert = os.getenv("OLLAMA_CA_CERT")
        if cert is None and os.name == "nt" and Path(DEFAULT_OLLAMA_CA_CERT).is_file():
            cert = DEFAULT_OLLAMA_CA_CERT
        return cls(
            ollama_host=os.getenv("OLLAMA_HOST", "").strip(),
            ollama_key=os.getenv("OLLAMA_KEY", "").strip(),
            ollama_ca_cert=(cert or "").strip() or None,
            model=os.getenv("OLLAMA_MODEL", "qwen3:14b").strip(),
            vision_model=os.getenv("OLLAMA_VISION_MODEL", "").strip(),
            ha_url=os.getenv("HA_URL", "http://homeassistant:8123").rstrip("/"),
            ha_dashboard_url=os.getenv("HA_DASHBOARD_URL", "").strip(),
            ha_token=os.getenv("HA_TOKEN", "").strip(),
            home_timezone=os.getenv("HA_TIME_ZONE", "Europe/Kyiv").strip(),
            voice_model=os.getenv("WHISPER_MODEL", "").strip(),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_allowed_user_ids=os.getenv("TELEGRAM_ALLOWED_USER_IDS", "").strip(),
            state_dir=Path(os.getenv("HA_AGENT_STATE_DIR", "").strip() or ".ha-agent"),
        )

    @property
    def telegram_user_ids(self) -> frozenset[int]:
        if not self.telegram_allowed_user_ids:
            return frozenset()
        try:
            return frozenset(
                int(user_id.strip())
                for user_id in self.telegram_allowed_user_ids.split(",")
                if user_id.strip()
            )
        except ValueError as exc:
            raise RuntimeError(
                "TELEGRAM_ALLOWED_USER_IDS має містити числові Telegram user ID через кому."
            ) from exc

    def validate(self) -> None:
        missing = [
            name
            for name, value in (
                ("OLLAMA_HOST", self.ollama_host),
                ("OLLAMA_KEY", self.ollama_key),
                ("HA_TOKEN", self.ha_token),
            )
            if not value
        ]
        if missing:
            raise RuntimeError("Задай обов'язкові змінні середовища: " + ", ".join(missing))
        try:
            ZoneInfo(self.home_timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise RuntimeError("Перевір часовий пояс HA_TIME_ZONE.") from exc
        try:
            url = urlsplit(self.ha_url)
            if url.scheme not in ("http", "https") or not url.hostname or url.port == 0:
                raise ValueError
        except ValueError:
            raise RuntimeError(
                "Перевір HA_URL. Вкажи адресу HTTP або HTTPS із назвою хоста чи IP."
            ) from None
        if self.ollama_ca_cert and not Path(self.ollama_ca_cert).is_file():
            raise RuntimeError("Файл OLLAMA_CA_CERT не знайдено.")
        if self.telegram_bot_token and not self.telegram_user_ids:
            raise RuntimeError(
                "Задай TELEGRAM_ALLOWED_USER_IDS зі своїм числовим Telegram user ID."
            )
