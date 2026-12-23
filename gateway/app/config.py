"""Settings from the environment, and the model catalogue from config/models.json."""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    base_url: str
    api_key: str
    max_tokens_field: str


@dataclass(frozen=True)
class Model:
    name: str
    provider: str
    input_usd_per_million: float
    output_usd_per_million: float
    speed_rank: int
    quality_rank: int
    # Settings this model needs, sent unless the caller chose a value.
    defaults: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Settings:
    database_url: str
    redis_url: str
    inr_per_usd: float
    eval_hooks_enabled: bool
    eval_daily_inr: float
    admin_token: str
    viewer_token: str
    embedding_dir: Path
    providers: dict[str, ProviderConfig]
    models: list[Model]


def load_settings() -> Settings:
    catalogue = json.loads(Path(os.environ["MODELS_CONFIG"]).read_text())

    providers = {}
    for name, item in catalogue["providers"].items():
        api_key = os.environ.get(item["api_key_env"], "").strip()
        if not api_key:
            continue  # no key means the provider is switched off
        # <NAME>_BASE_URL lets tests point a provider at a local fake.
        base_url = os.environ.get(f"{name.upper()}_BASE_URL", item["base_url"])
        providers[name] = ProviderConfig(name, base_url, api_key, item["max_tokens_field"])

    models = [Model(**item) for item in catalogue["models"] if item["provider"] in providers]
    return Settings(
        database_url=os.environ["DATABASE_URL"],
        redis_url=os.environ["REDIS_URL"],
        inr_per_usd=catalogue["inr_per_usd"],
        eval_hooks_enabled=os.environ.get("EVAL_HOOKS_ENABLED", "false").lower() == "true",
        eval_daily_inr=float(os.environ.get("EVAL_DAILY_INR") or 200),
        admin_token=os.environ.get("ADMIN_TOKEN", "").strip(),
        viewer_token=os.environ.get("VIEWER_TOKEN", "").strip(),
        embedding_dir=Path(os.environ.get("EMBEDDING_DIR") or "/srv/model/onnx"),
        providers=providers,
        models=models,
    )
