"""Selección de modelo de IA persistente (comando /modelo de Telegram).

La elección se guarda por backend en data/ia_modelo.json y se aplica sobre `cfg.ia`
(`model` para api, `cli_model` para claude_cli/antigravity_cli) al cargar la config y al elegir,
así sobrevive reinicios y la usan las siguientes llamadas sin tocar el .env.
"""
from __future__ import annotations

import json
import subprocess
import time

from ..config import Config
from ..logging_setup import get_logger
from .client import CliClient

log = get_logger(__name__)

# claude no tiene subcomando para listar modelos: lista fija (editable con IA_CLI_MODELS).
CLAUDE_MODELOS = ("claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
_CACHE: dict[str, tuple[float, list[str]]] = {}
_CACHE_TTL = 600


def _archivo(cfg: Config):
    return cfg.data_dir / "ia_modelo.json"


def _leer(cfg: Config) -> dict:
    try:
        d = json.loads(_archivo(cfg).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _campo(cfg: Config) -> str:
    return "model" if cfg.ia.backend == "api" else "cli_model"


def valor_por_defecto(cfg: Config) -> str:
    """Valor de .env (sin override): para restablecer."""
    return cfg.ia.base_model if cfg.ia.backend == "api" else cfg.ia.base_cli_model


def aplicar_override(cfg: Config) -> None:
    """Carga data/ia_modelo.json y lo aplica a cfg.ia (llamado desde load_config)."""
    cfg.ia.base_model, cfg.ia.base_cli_model = cfg.ia.model, cfg.ia.cli_model
    elegido = _leer(cfg).get(cfg.ia.backend)
    if isinstance(elegido, str) and elegido.strip():
        setattr(cfg.ia, _campo(cfg), elegido.strip())


def guardar(cfg: Config, modelo: str | None) -> None:
    """Persiste (o borra con None) la elección del backend activo y la aplica ya."""
    d = _leer(cfg)
    if modelo:
        d[cfg.ia.backend] = modelo
        setattr(cfg.ia, _campo(cfg), modelo)
    else:
        d.pop(cfg.ia.backend, None)
        setattr(cfg.ia, _campo(cfg), valor_por_defecto(cfg))
    tmp = _archivo(cfg).with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
    tmp.replace(_archivo(cfg))


def actual(cfg: Config) -> str:
    """Modelo efectivo; '' = el default de la CLI."""
    return getattr(cfg.ia, _campo(cfg))


def parsear_agy_models(salida: str) -> list[str]:
    """`agy models`: líneas `id<TAB>Nombre`; ignora 'Fetching available models...'."""
    ids = []
    for ln in (salida or "").splitlines():
        if "\t" not in ln:
            continue
        mid = ln.split("\t", 1)[0].strip()
        if mid and " " not in mid and mid not in ids:
            ids.append(mid)
    return ids


def modelos_disponibles(cfg: Config) -> tuple[list[str], str]:
    """(lista, fuente). Solo modelos reales: `agy models` en vivo (caché 10 min), la lista de
    IA_CLI_MODELS / IA_MODELS si la defines, o los IDs conocidos de claude."""
    b = cfg.ia.backend
    if b == "antigravity_cli":
        t, ids = _CACHE.get(b, (0.0, []))
        if ids and time.time() - t < _CACHE_TTL:
            return ids, "agy models"
        try:
            p = subprocess.run([CliClient(cfg).bin, "models"], capture_output=True, text=True, timeout=60)
            ids = parsear_agy_models(p.stdout)
        except Exception as e:
            log.warning("agy models falló: %s", e)
            ids = []
        if ids:
            _CACHE[b] = (time.time(), ids)
            return ids, "agy models"
        viejo = _CACHE.get(b, (0.0, []))[1]
        if viejo:
            return viejo, "agy models (caché)"
        return list(cfg.ia.modelos_extra), "IA_CLI_MODELS" if cfg.ia.modelos_extra else "sin lista"
    if cfg.ia.modelos_extra:
        return list(cfg.ia.modelos_extra), "IA_CLI_MODELS" if b != "api" else "IA_MODELS"
    if b == "claude_cli":
        return list(CLAUDE_MODELOS), "lista fija de claude"
    return [cfg.ia.base_model], "IA_MODEL"
