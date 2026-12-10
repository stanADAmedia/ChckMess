"""Настройки бота: всё берётся из переменных окружения (или файла .env)."""

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo


def _load_dotenv(path: Path) -> None:
    """Минимальный загрузчик .env, чтобы не тянуть лишнюю зависимость."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Config:
    bot_token: str
    owner_id: int  # ваш Telegram user id
    owner_name: str  # как бот называет вас в группе
    group_ids: frozenset[int]  # группы, где бот работает
    tz: ZoneInfo
    digest_times: tuple[str, ...]  # "09:00", "19:00"
    remind_time: str  # во сколько слать напоминания о сроках
    model: str
    effort: str
    db_path: Path
    knowledge_path: Path
    # approve — научные ответы только после вашего одобрения;
    # auto — бот сам отвечает на простые вопросы из базы знаний.
    science_mode: str


def load_config() -> Config:
    _load_dotenv(Path(".env"))

    def need(name: str) -> str:
        value = os.environ.get(name, "").strip()
        if not value:
            raise SystemExit(f"Не задана переменная окружения {name} (см. .env.example)")
        return value

    groups = os.environ.get("GROUP_IDS", "").replace(" ", "")
    return Config(
        bot_token=need("BOT_TOKEN"),
        owner_id=int(need("OWNER_ID")),
        owner_name=os.environ.get("OWNER_NAME", "владелец"),
        group_ids=frozenset(int(g) for g in groups.split(",") if g),
        tz=ZoneInfo(os.environ.get("TZ_NAME", "Europe/Moscow")),
        digest_times=tuple(
            t.strip() for t in os.environ.get("DIGEST_TIMES", "09:00,19:00").split(",") if t.strip()
        ),
        remind_time=os.environ.get("REMIND_TIME", "10:00"),
        model=os.environ.get("CLAUDE_MODEL", "claude-opus-5-5"),
        effort=os.environ.get("CLAUDE_EFFORT", "medium"),
        db_path=Path(os.environ.get("DB_PATH", "data/chckmess.db")),
        knowledge_path=Path(os.environ.get("KNOWLEDGE_PATH", "knowledge.md")),
        science_mode=os.environ.get("SCIENCE_MODE", "approve"),
    )
