"""Carga y validación de configuración desde .env.

Toda la parametrización del sistema vive acá: perfil del candidato,
pesos del scoring, queries, fuentes habilitadas, alertas, IA y Telegram.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT := PROJECT_ROOT)


# Modelo por defecto de cada backend CLI (esfuerzo medio); IA_CLI_MODEL o /modelo lo cambian.
CLI_MODELO_DEFAULT = {"claude_cli": "claude-haiku-5-5", "antigravity_cli": "gemini-4-neon-medium"}


def _env(key: str, default: str = "") -> str:
    val = os.environ.get(key, "")
    return val.strip() if val.strip() else default


def _env_int(key: str, default: int) -> int:
    try:
        return int(_env(key, str(default)))
    except ValueError:
        return default


def _env_float(key: str, default: float) -> float:
    try:
        return float(_env(key, str(default)))
    except ValueError:
        return default


def _env_bool(key: str, default: bool) -> bool:
    return _env(key, str(default)).strip().lower() in ("true", "1", "yes", "si")


def _env_list(key: str, default: str = "") -> list[str]:
    return [s.strip() for s in _env(key, default).split(",") if s.strip()]


def _env_pairs(key: str) -> dict[str, int]:
    """'tech lead:14,lead:10' → {'tech lead': 14, 'lead': 10}"""
    out = {}
    for pair in _env_list(key):
        if ":" in pair:
            k, v = pair.rsplit(":", 1)
            try:
                out[k.strip().lower()] = int(v)
            except ValueError:
                pass
    return out


@dataclass
class Profile:
    title: str
    years_exp: int
    techs: list[str]                      # orden = prioridad
    roles: list[str]
    english_level: str
    modality_pref: list[str]
    modality_bonus: dict[str, int]
    salary_min: int
    salary_max: int
    salary_flex: bool
    locations_accepted: list[str]
    locations_rejected: list[str]
    green_keywords: list[str]
    red_keywords: list[str]
    staffing_penalty: int


@dataclass
class Scoring:
    base: int
    n_tech_primary: int
    tech_primary: int
    tech_secondary: int
    role_keywords: dict[str, int]
    exp_match_bonus: int
    exp_mismatch_soft: int
    exp_mismatch_hard: int
    exp_hard_threshold: int
    english_excluyente: int
    english_deseable: int
    english_not_required: int
    us_hours_penalty: int
    salary_in_range_bonus: int
    salary_out_soft: int
    stack_overlap_per: float
    stack_overlap_max: float
    cap: int
    modality_bonus: dict[str, int] = field(default_factory=dict)
    role_profile: int = 6          # bonus si un PROFILE_ROLES aparece en el título


@dataclass
class Search:
    mode: str
    queries_linkedin: list[str]
    queries_computrabajo: list[str]
    queries_indeed: list[str]
    queries_glassdoor: list[str]
    queries_laborum: list[str]
    queries_jooble: list[str]
    queries_accenture: list[str]
    queries_getonboard: list[str]
    queries_himalayas: list[str]
    queries_remotive: list[str]
    sample_linkedin: list[str]
    sample_indeed: list[str]
    sample_computrabajo: list[str]
    sample_glassdoor: list[str]
    sample_rotation: float
    queries_chiletrabajos: list[str] = field(default_factory=list)
    queries_trabajando: list[str] = field(default_factory=list)
    max_pages: int = 3             # páginas por query (Computrabajo/Indeed/Accenture)
    linkedin_max_pages: int = 8    # LinkedIn tiene su propio tope (corta antes por antigüedad)


@dataclass
class IaConfig:
    enabled: bool
    model: str
    base_url: str
    api_key: str
    batch_size: int
    timeout: int
    retries: int
    run_hours_utc: list[int]
    concurrency: int = 2             # threads IA paralelos por lote (1 = secuencial)
    reasoning_effort: str = ""       # "" | low | medium | high (OpenAI-compat; "" = off)
    batch_prompt: int = 5            # ofertas por llamada IA (1 = individual; spec-enrich-lotes)
    # --- IA local (spec-ia-local v2.1) — opt-in, cero regresión si apagado ---
    local_enabled: bool = False      # true → pipeline local (2 tareas) con fallback cloud
    local_base_url: str = "http://localhost:8080/v1"
    local_model: str = "qwen-2.5-7b-instruct"
    local_timeout: int = 600         # el local es lento; margen amplio
    local_retries: int = 1
    local_fallback_cloud: bool = True  # si local falla → cloud (nunca se pierde oferta)
    local_concurrency: int = 2       # threads IA locales (patrón worker_ia/consume_lote)
    # --- Backend alterno: CLI instalada en vez de la API HTTP (spec: docs/IA-CLI.md) ---
    backend: str = "api"             # api | claude_cli | antigravity_cli
    cli_bin: str = ""                # ruta genérica del binario (fallback de las dos siguientes)
    claude_bin: str = ""             # IA_CLAUDE_BIN: ejecutable de claude ("" = PATH o ~/.local/bin)
    agy_bin: str = ""                # IA_AGY_BIN: ejecutable de agy ("" = PATH o ~/.local/bin)
    cli_model: str = ""              # modelo para la CLI (vacío en .env → default por backend, ver abajo)
    cli_effort: str = "medium"       # IA_CLI_EFFORT: --effort de claude (en agy va en el ID del modelo)
    cli_lean: bool = True            # IA_CLI_LEAN: claude sin skills/MCP/CLAUDE.md de la cuenta (≈600× más barato)
    cli_timeout: int = 300           # segundos por llamada a la CLI
    cli_retries: int = 1
    cli_extra_args: str = ""         # args extra (shlex) añadidos al comando
    cli_fallback_api: bool = True    # si la CLI falla y hay api_key → usa la API HTTP
    modelos_extra: tuple = ()        # IA_CLI_MODELS / IA_MODELS: opciones del selector /modelo
    base_model: str = ""             # valores del .env (sin la elección guardada por /modelo)
    base_cli_model: str = ""

    @property
    def usa_cli(self) -> bool:
        return self.backend in ("claude_cli", "antigravity_cli")

    @property
    def etiqueta_modelo(self) -> str:
        """Valor por defecto de ofertas.ia_model: el modelo que de verdad se configuró.
        Con backend CLI es `<backend>:<IA_CLI_MODEL>` (o `<backend>:default` si se usa el
        modelo por defecto de la CLI); sin CLI, IA_MODEL como siempre."""
        if self.usa_cli:
            return f"{self.backend}:{self.cli_model or 'default'}"
        return self.model

    @property
    def listo(self) -> bool:
        """IA nube disponible: habilitada y con api_key, o con backend CLI (sin key)."""
        return bool(self.enabled and (self.api_key or self.usa_cli))


@dataclass
class Alerts:
    min_score: int
    max_per_digest: int
    worth_it_score: int
    source_sweeps: int = 3         # avisa al admin si una fuente rinde 0 N barridos seguidos


@dataclass
class Daemon:
    interval_min: int = 240        # (legacy) minutos entre barridos — reemplazado por sweep_hours
    page_size: int = 5             # ofertas por página del digest paginado
    sweep_hours_utc: list[int] = field(default_factory=lambda: [0, 4, 8, 12, 16, 20])


@dataclass
class ReportCfg:
    enabled: bool = True
    ia_narrative: bool = True      # false = PDF solo con datos, sin llamadas IA
    max_salary_samples: int = 60
    out_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "reports")


@dataclass
class RelevanceCfg:
    mode: str = "hybrid"           # keywords | ia | hybrid | off
    areas_tech: str = r"data|digital|tecnolog|software|informatic|sistemas"
    areas_nontech: str = (r"venta|b2c|seguridad$|guardia|logistica|produccion|manufactura|"
                          r"finanzas|contabilidad|recursos_humanos|servicios_generales|"
                          r"prevencion_de_riesgos|inmobiliaria|administracion_y_secretarias|marketing")
    nontech_titles: str = (r"guardias?|cajer[ao]s?|repositor(?:a|es|as)?|recepcionistas?|vendedor(?:a|es|as)?|"
                           r"operari[ao]s?|bodegueros?|conductor(?:a|es|as)?|mozos?|auxiliar(?:es)?|"
                           r"captador(?:a|es|as)?")
    ia_batch: int = 30


@dataclass
class ChannelCfg:
    enabled: bool = True
    chat_id: str = ""              # vacío = modo canal OFF (no-op silencioso)
    min_score: int = 70            # market score mínimo para postear
    max_posts: int = 10            # tope por barrido (anti-flood)
    sleep_s: float = 2.0
    max_age_days: int = 14         # ventana canónica (date_canonical)
    max_first_seen_hours: int = 0  # 0=OFF; ej 72 = solo primeras 72h en el pool
    require_dev: bool = True       # rol_categoria ∈ set dev
    require_fit: bool = True       # exige encaje con el perfil (score + veredicto IA)
    min_fit_score: int = 45        # score de perfil mínimo (0 = sin piso; base=40 sin señales)
    encaje_bajo_override: int = 60  # IA 'bajo' NO veta si el score de perfil es >= esto (0 = el veto es absoluto)
    max_unseen_hours: int = 72     # no publicar ofertas que su fuente lleva >N h sin devolver (0 = OFF)
    digest_daily: bool = True
    digest_daily_hour_utc: int = 21
    digest_weekly: bool = True
    digest_weekly_day_utc: int = 6     # 0=lunes … 6=domingo
    digest_weekly_hour_utc: int = 13
    digest_tendencias: bool = True     # mensual, día 1 13:00 UTC
    digest_min_score: int = 60
    digest_max: int = 8
    silence_sweeps: int = 6            # alerta admin si N barridos sin publicar
    max_posts_per_sweep: int = 15      # presupuesto de posts POR BARRIDO (v4.1 A3)




@dataclass
class Telegram:
    enabled: bool
    bot_token: str
    chat_id: str
    digest_page_size: int
    allowed_chats: tuple[int, ...] = ()


@dataclass
class WebCfg:
    enabled: bool = False             # el daemon levanta la web en un hilo
    host: str = "127.0.0.1"           # SOLO local por defecto; 0.0.0.0 = toda la red (usar con Tailscale/HTTPS)
    port: int = 8787
    public_url: str = ""              # URL con la que TÚ llegas a la web (ej https://jobhunt.tu-tailnet.ts.net)
    token_minutes: int = 10           # vigencia del enlace de un solo uso que manda /web
    session_days: int = 7             # vigencia de la sesión del navegador
    cookie_secure: bool | None = None  # None = auto (Secure si public_url es https)
    ui: str = "v2"                    # "v2" (def.): la raíz (/) entra a la interfaz nueva; la clásica queda en /?clasica=1


@dataclass
class AnalyticsCfg:
    enabled: bool = True
    close_after_sweeps: int = 6       # barridos de su fuente sin verla → evento analítico 'cerrada'
    infer_modality: bool = True       # fallback de modalidad por texto (modality_source='inferida')
    band_min: int = 300_000           # sueldo mensual CLP plausible para estadística
    band_max: int = 15_000_000
    bootstrap_b: int = 500
    avisos_estado: bool = False       # Telegram: avisa si una oferta que sigues (guardada/postulada/entrevista) pudo cerrar


@dataclass
class Config:
    profile: Profile
    scoring: Scoring
    search: Search
    sources: dict[str, bool]
    premium_hours: list[int]
    ia: IaConfig
    telegram: Telegram
    daemon: Daemon
    alerts: Alerts
    report: ReportCfg
    relevance: RelevanceCfg
    channel: ChannelCfg
    web: WebCfg = field(default_factory=WebCfg)
    analytics: AnalyticsCfg = field(default_factory=AnalyticsCfg)
    jooble_api_key: str = ""
    aira_feeds: list[str] = field(default_factory=list)
    project_root: Path = PROJECT_ROOT
    data_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "data")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "ofertas.sqlite"

    @property
    def csv_path(self) -> Path:
        return self.data_dir / "ofertas_detalle.csv"


def load_config(env_file: Path | None = None) -> Config:
    if env_file:
        load_dotenv(env_file)
    else:
        load_dotenv(PROJECT_ROOT / ".env")

    techs = [t.strip().lower() for t in _env_list("PROFILE_TECHS")]
    scoring = Scoring(
        base=_env_int("SCORE_BASE", 40),
        n_tech_primary=_env_int("N_TECH_PRIMARY", 4),
        role_profile=_env_int("SCORE_ROLE_PROFILE", 6),
        tech_primary=_env_int("SCORE_TECH_PRIMARY", 15),
        tech_secondary=_env_int("SCORE_TECH_SECONDARY", 8),
        role_keywords=_env_pairs("SCORE_ROLE_KEYWORDS"),
        exp_match_bonus=_env_int("SCORE_EXP_MATCH_BONUS", 2),
        exp_mismatch_soft=_env_int("SCORE_EXP_MISMATCH_SOFT", -3),
        exp_mismatch_hard=_env_int("SCORE_EXP_MISMATCH_HARD", -8),
        exp_hard_threshold=_env_int("SCORE_EXP_HARD_THRESHOLD", 8),
        english_excluyente=_env_int("SCORE_ENGLISH_EXCLUYENTE", -6),
        english_deseable=_env_int("SCORE_ENGLISH_DESEABLE", 0),
        english_not_required=_env_int("SCORE_ENGLISH_NOT_REQUIRED", 2),
        us_hours_penalty=_env_int("SCORE_US_HOURS_PENALTY", -4),
        salary_in_range_bonus=_env_int("SCORE_SALARY_IN_RANGE_BONUS", 5),
        salary_out_soft=_env_int("SCORE_SALARY_OUT_SOFT", -2),
        stack_overlap_per=_env_float("SCORE_STACK_OVERLAP_PER", 2.5),
        stack_overlap_max=_env_float("SCORE_STACK_OVERLAP_MAX", 10),
        cap=_env_int("SCORE_CAP", 98),
        modality_bonus={
            "remoto": _env_int("PROFILE_MOD_REMOTO_BONUS", 3),
            "híbrido": _env_int("PROFILE_MOD_HIBRIDO_BONUS", 0),
            "presencial": _env_int("PROFILE_MODALIDAD_PRESENCIAL_PENALTY", -4),
        },
    )
    profile = Profile(
        title=_env("PROFILE_TITLE"),
        years_exp=_env_int("PROFILE_YEARS_EXP", 5),
        techs=techs,
        roles=[r.lower() for r in _env_list("PROFILE_ROLES")],
        english_level=_env("PROFILE_ENGLISH_LEVEL", "B2"),
        modality_pref=_env_list("PROFILE_MODALITY_PREFERENCE"),
        modality_bonus=scoring.modality_bonus,
        salary_min=_env_int("PROFILE_SALARY_MIN", 2_500_000),
        salary_max=_env_int("PROFILE_SALARY_MAX", 3_200_000),
        salary_flex=_env_bool("PROFILE_SALARY_FLEX", True),
        locations_accepted=[l.lower() for l in _env_list("PROFILE_LOCATIONS_ACCEPTED")],
        locations_rejected=[l.lower() for l in _env_list("PROFILE_LOCATIONS_REJECTED")],
        green_keywords=_env_list("PROFILE_GREEN_KEYWORDS"),
        red_keywords=[r.lower() for r in _env_list("PROFILE_RED_KEYWORDS")],
        staffing_penalty=_env_int("PROFILE_STAFFING_PENALTY", -5),
    )
    search = Search(
        mode=_env("SEARCH_MODE", "both"),
        queries_linkedin=_env_list("QUERIES_LINKEDIN"),
        queries_computrabajo=_env_list("QUERIES_COMPUTRABAJO"),
        queries_indeed=_env_list("QUERIES_INDEED"),
        queries_glassdoor=_env_list("QUERIES_GLASSDOOR"),
        queries_laborum=_env_list("QUERIES_LABORUM", "python,desarrollador,full stack,backend,java"),
        queries_jooble=_env_list("QUERIES_JOOBLE", "python,desarrollador full stack,backend"),
        queries_accenture=_env_list("QUERIES_ACCENTURE", "fullstack,python,tech lead"),
        queries_getonboard=_env_list("QUERIES_GETONBOARD", "python,full stack,tech lead,backend,java,spring boot,data engineer,devops"),
        queries_himalayas=_env_list("QUERIES_HIMALAYAS", "python,full stack,tech lead,java,backend,data engineer"),
        queries_remotive=_env_list("QUERIES_REMOTIVE", "python,full stack,backend,java,data engineer"),
        sample_linkedin=_env_list("SAMPLE_QUERIES_LINKEDIN"),
        sample_indeed=_env_list("SAMPLE_QUERIES_INDEED"),
        sample_computrabajo=_env_list("SAMPLE_QUERIES_COMPUTRABAJO"),
        sample_glassdoor=_env_list("SAMPLE_QUERIES_GLASSDOOR"),
        sample_rotation=_env_float("SAMPLE_ROTATION", 0.33),
        queries_chiletrabajos=_env_list("QUERIES_CHILETRABAJOS",
                                        "full stack,python,java,backend,tech lead,data engineer,devops"),
        queries_trabajando=_env_list("QUERIES_TRABAJANDO",
                                     "full stack,python,java,backend,tech lead,data engineer,devops"),
        max_pages=max(1, min(10, _env_int("SEARCH_MAX_PAGES", 3))),
        linkedin_max_pages=max(1, min(20, _env_int("LINKEDIN_MAX_PAGES", 8))),
    )
    sources = {
        "jooble": _env_bool("ENABLE_JOOBLE", True),
        "accenture": _env_bool("ENABLE_ACCENTURE", True),
        "laborum": _env_bool("ENABLE_LABORUM", True),
        "linkedin": _env_bool("ENABLE_LINKEDIN", True),
        "computrabajo": _env_bool("ENABLE_COMPUTRABAJO", True),
        "indeed": _env_bool("ENABLE_INDEED", True),
        "glassdoor": _env_bool("ENABLE_GLASSDOOR", True),
        "getonboard": _env_bool("ENABLE_GETONBOARD", True),
        "himalayas": _env_bool("ENABLE_HIMALAYAS", True),
        "remotive": _env_bool("ENABLE_REMOTIVE", True),
        "weworkremotely": _env_bool("ENABLE_WEWORKREMOTELY", True),
        "chiletrabajos": _env_bool("ENABLE_CHILETRABAJOS", True),
        "trabajando": _env_bool("ENABLE_TRABAJANDO", True),
        "staffy": _env_bool("ENABLE_STAFFY", True),
        "aira": _env_bool("ENABLE_AIRA", True),   # antes faltaba: el barrido nunca corría AIRA
    }
    premium_hours = [int(h) for h in _env_list("PREMIUM_TICK_HOURS_UTC", "00,12")]
    jooble_key = _env("JOOBLE_API_KEY")
    ia_key = _env("IA_API_KEY")
    # IA_API_KEY puede ser la key directa O el nombre de otra variable de entorno
    if not ia_key or ia_key.startswith("your_"):
        ref = os.environ.get("IA_API_KEY_NAME", "OLLAMA_API_KEY")
        ia_key = os.environ.get(ref, "")
    ia = IaConfig(
        enabled=_env_bool("IA_ENABLED", True),
        model=_env("IA_MODEL", "deepseek-v4-flash"),
        base_url=_env("IA_BASE_URL", "https://ollama.com/v1"),
        api_key=ia_key,
        batch_size=_env_int("IA_BATCH_SIZE", 40),
        timeout=_env_int("IA_TIMEOUT", 120),
        retries=_env_int("IA_RETRIES", 1),
        run_hours_utc=[int(h) for h in _env_list("IA_RUN_HOURS_UTC", "03")],
        concurrency=max(1, min(6, _env_int("IA_CONCURRENCY", 2))),
        batch_prompt=max(1, min(10, _env_int("IA_BATCH_PROMPT", 5))),
        reasoning_effort=_env("IA_REASONING_EFFORT", "").strip().lower(),
        # --- IA local (spec-ia-local v2.1) ---
        local_enabled=_env_bool("IA_LOCAL_ENABLED", False),
        local_base_url=_env("IA_LOCAL_BASE_URL", "http://localhost:8080/v1"),
        local_model=_env("IA_LOCAL_MODEL", "qwen-2.5-7b-instruct"),
        local_timeout=_env_int("IA_LOCAL_TIMEOUT", 600),
        local_retries=_env_int("IA_LOCAL_RETRIES", 1),
        local_fallback_cloud=_env_bool("IA_LOCAL_FALLBACK_CLOUD", True),
        local_concurrency=max(1, min(6, _env_int("IA_LOCAL_CONCURRENCY", 2))),
        backend=_env("IA_BACKEND", "api").strip().lower() or "api",
        cli_bin=_env("IA_CLI_BIN", "").strip(),
        claude_bin=_env("IA_CLAUDE_BIN", "").strip(),
        agy_bin=_env("IA_AGY_BIN", "").strip(),
        cli_model=_env("IA_CLI_MODEL", "").strip() or CLI_MODELO_DEFAULT.get(
            _env("IA_BACKEND", "api").strip().lower(), ""),
        cli_effort=_env("IA_CLI_EFFORT", "medium").strip().lower(),
        cli_lean=_env_bool("IA_CLI_LEAN", True),
        cli_timeout=_env_int("IA_CLI_TIMEOUT", 300),
        cli_retries=_env_int("IA_CLI_RETRIES", 1),
        cli_extra_args=_env("IA_CLI_EXTRA_ARGS", "").strip(),
        cli_fallback_api=_env_bool("IA_CLI_FALLBACK_API", True),
        modelos_extra=tuple(_env_list("IA_CLI_MODELS" if _env("IA_BACKEND", "api").strip().lower() != "api"
                                      else "IA_MODELS", "")),
    )
    tg = Telegram(
        enabled=_env_bool("TELEGRAM_ENABLED", True),
        bot_token=_env("TELEGRAM_BOT_TOKEN"),
        chat_id=_env("TELEGRAM_CHAT_ID"),
        digest_page_size=_env_int("TELEGRAM_DIGEST_PAGE_SIZE", 5),
        allowed_chats=tuple(
            int(x.strip()) for x in _env("TELEGRAM_ALLOWED_CHATS", "").split(",") if x.strip()
        ),
    )
    alerts = Alerts(
        min_score=_env_int("ALERT_MIN_SCORE", 70),
        max_per_digest=_env_int("ALERT_MAX_PER_DIGEST", 10),
        worth_it_score=_env_int("ALERT_WORTH_IT_SCORE", 60),
        source_sweeps=max(1, _env_int("ALERT_SOURCE_SWEEPS", 3)),
    )
    daemon = Daemon(
        interval_min=_env_int("DAEMON_INTERVAL_MIN", 240),
        page_size=_env_int("TELEGRAM_DIGEST_PAGE_SIZE", 5),
        sweep_hours_utc=[int(h) for h in _env_list("DAEMON_SWEEP_HOURS_UTC", "0,4,8,12,16,20")],
    )
    report = ReportCfg(
        enabled=_env_bool("REPORT_ENABLED", True),
        ia_narrative=_env_bool("REPORT_IA_NARRATIVE", True),
        max_salary_samples=_env_int("REPORT_MAX_SALARY_SAMPLES", 60),
        out_dir=PROJECT_ROOT / _env("REPORT_OUT_DIR", "data/reports"),
    )
    relevance = RelevanceCfg(
        mode=_env("RELEVANCE_MODE", "hybrid"),
        areas_tech=_env("RELEVANCE_AREAS_TECH", r"data|digital|tecnolog|software|informatic|sistemas"),
        areas_nontech=_env("RELEVANCE_AREAS_NOUTECH",
                           r"venta|b2c|logistica|produccion|manufactura|finanzas|contabilidad|"
                           r"recursos_humanos|servicios_generales|prevencion_de_riesgos|marketing"),
        nontech_titles=_env("RELEVANCE_NOUNTECH",
                            r"guardias?|cajer[ao]s?|repositor(?:a|es|as)?|recepcionistas?|vendedor(?:a|es|as)?|"
                            r"operari[ao]s?|bodegueros?|conductor(?:a|es|as)?|mozos?|auxiliar(?:es)?|"
                            r"captador(?:a|es|as)?"),
        ia_batch=_env_int("RELEVANCE_IA_BATCH", 30),
    )
    channel = ChannelCfg(
        enabled=_env_bool("CHANNEL_ENABLED", True),
        chat_id=_env("TELEGRAM_CHANNEL_ID", "").strip(),
        min_score=_env_int("CHANNEL_MIN_SCORE", 70),
        max_posts=_env_int("CHANNEL_MAX_POSTS", 10),
        sleep_s=float(_env("CHANNEL_SLEEP_S", "2.0")),
        max_age_days=_env_int("CHANNEL_MAX_AGE_DAYS", 14),
        max_first_seen_hours=_env_int("CHANNEL_MAX_FIRST_SEEN_HOURS", 0),
        require_dev=_env_bool("CHANNEL_REQUIRE_DEV", True),
        require_fit=_env_bool("CHANNEL_REQUIRE_FIT", True),
        min_fit_score=_env_int("CHANNEL_MIN_FIT_SCORE", 45),
        encaje_bajo_override=_env_int("CHANNEL_ENCAJE_BAJO_OVERRIDE", 60),
        max_unseen_hours=_env_int("CHANNEL_MAX_UNSEEN_HOURS", 72),
        digest_daily=_env_bool("CHANNEL_DIGEST_DAILY", True),
        digest_daily_hour_utc=_env_int("CHANNEL_DIGEST_DAILY_HOUR_UTC", 21),
        digest_weekly=_env_bool("CHANNEL_DIGEST_WEEKLY", True),
        digest_weekly_day_utc=_env_int("CHANNEL_DIGEST_WEEKLY_DAY_UTC", 6),
        digest_weekly_hour_utc=_env_int("CHANNEL_DIGEST_WEEKLY_HOUR_UTC", 13),
        digest_tendencias=_env_bool("CHANNEL_DIGEST_TENDENCIAS", True),
        digest_min_score=_env_int("CHANNEL_DIGEST_MIN_SCORE", 60),
        digest_max=_env_int("CHANNEL_DIGEST_MAX", 8),
        silence_sweeps=_env_int("CHANNEL_SILENCE_SWEEPS", 6),
        max_posts_per_sweep=_env_int("CHANNEL_MAX_POSTS_PER_SWEEP", 15),
    )
    web = WebCfg(
        enabled=_env_bool("WEB_ENABLED", False),
        host=_env("WEB_HOST", "127.0.0.1").strip() or "127.0.0.1",
        port=_env_int("WEB_PORT", 8787),
        public_url=_env("WEB_PUBLIC_URL", "").strip().rstrip("/"),
        token_minutes=max(1, min(60, _env_int("WEB_TOKEN_MINUTES", 10))),
        session_days=max(1, min(90, _env_int("WEB_SESSION_DAYS", 7))),
        ui="legacy" if _env("WEB_UI", "v2").strip().lower() == "legacy" else "v2",
        cookie_secure=(None if _env("WEB_COOKIE_SECURE", "").strip() == ""
                       else _env_bool("WEB_COOKIE_SECURE", False)),
    )
    analytics = AnalyticsCfg(
        enabled=_env_bool("ANALYTICS_ENABLED", True),
        close_after_sweeps=max(1, _env_int("ANALYTICS_CLOSE_AFTER_SWEEPS", 6)),
        infer_modality=_env_bool("ANALYTICS_INFER_MODALITY", True),
        band_min=_env_int("ANALYTICS_BAND_MIN", 300_000),
        band_max=_env_int("ANALYTICS_BAND_MAX", 15_000_000),
        bootstrap_b=max(50, _env_int("ANALYTICS_BOOTSTRAP_B", 500)),
        avisos_estado=_env_bool("ANALYTICS_AVISOS_ESTADO", False),
    )
    cfg = Config(
        profile=profile,
        scoring=scoring,
        search=search,
        sources=sources,
        premium_hours=premium_hours,
        ia=ia,
        telegram=tg,
        alerts=alerts,
        daemon=daemon,
        report=report,
        relevance=relevance,
        channel=channel,
        web=web,
        analytics=analytics,
        jooble_api_key=jooble_key,
        aira_feeds=_env_list("AIRA_FEEDS", "walmart,cencosud_scotiabank,tottus,entel,ripley,itau,bancoestado,wom,codelco,copec,cencosud"),
    )
    cfg.data_dir.mkdir(exist_ok=True)
    from .ia.modelo import aplicar_override   # elección de /modelo (data/ia_modelo.json)
    aplicar_override(cfg)
    return cfg