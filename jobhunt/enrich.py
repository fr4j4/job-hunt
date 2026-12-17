# compat: re-export — eliminar en v6 cuando los imports apunten al paquete nuevo
"""Enriquecimiento por anillos.

Anillo A — JSON-LD estructurado (gratis, LinkedIn/Glassdoor/Computrabajo ficha)
Anillo B — regex nuevos (seniority_real, staffing, matices)
Anillo C — IA (deepseek-v4-flash vía ollama-cloud, batch nocturno)
"""
from __future__ import annotations

import json
import re
import threading
import sqlite3
import time

import requests

from .config import Config
from .domain.roles import _NONDEV_CATEGORIES  # noqa: F401 (compat: monkeypatch/import viejo)
from .domain.roles import _DEV_CATEGORIES, _categorias_dev
from .domain.techs import ABBR_BY_ALIAS as _TECH_ABBR  # noqa: F401 (compat)
from .domain.techs import _extract_techs, _TECH_PATTERNS  # noqa: F401 (compat)
from .domain.texto import _norm
from .fetch.page import fetch_page, parse_jobposting, _extract_aira_spa  # noqa: F401 (compat)
from .fetch.page import _jsonld_blocks, _jobposting  # noqa: F401 (compat)
from .ia.client import CloudClient, LocalClient, nube_client  # noqa: F401 (CloudClient: compat)
from .ia.coercion import _coerce_salario, _normalizar_extract_local  # noqa: F401 (compat)
from .ia.prompts import (  # noqa: F401 (compat: los tests leen estos nombres en jobhunt.enrich)
    IA_SCHEMA,
    LOTE_SYSTEM,
    _PROMPT_EXTRACT_LOCAL,
    _PROMPT_OPINION_LOCAL,
    _lote_prompt,
    _prompt_extract_local,
    _prompt_opinion_local,
)
from .ia.schemas import _LOTE_SCHEMA  # noqa: F401 (compat)
from .ia import validar as _val
from .logging_setup import get_logger
from .salarios.arbiter import SalaryArbitrator
from .salarios.texto import sueldo_respaldado
from .domain.fechas import canonical_date, resolver_fecha
from .domain.texto import MAX_DESC

log = get_logger(__name__)


# ============ Anillo A: JSON-LD ============

def extract_structured(url: str) -> dict:
    """Anillo A: campos oficiales del JSON-LD + badges CB. Fiabilidad 100%.
    Usa fetch_page v2: access ∈ {ok, not_found, blocked, error} — el llamador
    (enrich_pending) decide qué hacer según access (§1.4).
    Resuelve fetch_page vía el namespace de este módulo (compat: tests monkeypatchean
    en.fetch_page); el parseo puro vive en jobhunt.fetch.page.parse_jobposting."""
    try:
        html, access = fetch_page(url)
    except Exception as e:
        return {"_access": "error", "error": str(e)[:100]}
    if access != "ok":
        return {"_access": access, "error": f"access={access}"}
    info = parse_jobposting(html, url)
    info["_access"] = access
    return info


# ============ Anillo C: batch IA (deepseek-v4-flash) ============

def compute_market_context(conn) -> str:
    """Contexto de mercado para el comentario editorial — v2 spec salarios-robustos §3.
    Se calcula UNA vez por lote en el MAIN y se pasa como argumento (workers NO tocan DB).

    - Parser único _salary_to_clp_monthly (A1: maneja formato CB sin crashear)
    - Cuarentena física (stats.FLOOR/CEILING) — outliers fuera de stats, no del pool
    - Stats: mediana percentil, P75, n, % declarantes, CV (A8: SIN lista de crudos
      anómalos — la anomalía individual viaja por §4.2, no por el contexto de lote)
    - <10 muestras → modo insuficiente (ordena NO citar stats)
    """
    from . import stats as _st
    try:
        rows = conn.execute(
            "SELECT salary FROM ofertas WHERE active=1 AND salary != '' AND salary IS NOT NULL"
        ).fetchall()
        vals = []
        for (raw,) in rows:
            v = _st.parse_salary_clp(raw or "")
            if v > 0:
                vals.append(v)
        n_tot = conn.execute("SELECT COUNT(*) FROM ofertas WHERE active=1").fetchone()[0]
        n_rem = conn.execute(
            "SELECT COUNT(*) FROM ofertas WHERE active=1 AND modality='remoto'").fetchone()[0]
        n_decl = len(vals)
        pct_decl = int(100 * n_decl / n_tot) if n_tot else 0
        if n_decl < _st.CV_MIN_N:
            return (f"muestra salarial insuficiente ({n_decl} ofertas declaran de {n_tot} activas) — "
                    f"NO cites estadísticas de salario en opinion; describe solo la oferta. "
                    f"remoto: {n_rem} de {n_tot} activas")
        clean = sorted(v for v in vals if _st.FLOOR <= v <= _st.CEILING)
        med = int(_st._median(clean))
        p75 = int(clean[min(len(clean) - 1, int(len(clean) * 0.75))])
        cv, cv_label = _st.cv_health(vals)
        return (f"mediana salarial dev ${med:,} (P75: ${p75:,}) calculada de {len(clean)} ofertas "
                f"con sueldo declarado · CV {cv} ({cv_label}) · {pct_decl}% declara · "
                f"remoto: {n_rem} de {n_tot} activas")
    except Exception:
        return "estadística de mercado no disponible — no cites números de mercado en opinion"


DETAIL_SYSTEM = (
    "Eres un extractor de datos de ofertas de empleo chilenas. "
    "Respondes SOLO JSON válido. Dato ausente → null. No inventes. "
    "El campo 'opinion' es un comentario editorial sobre la oferta "
    "(contexto de mercado, señal notable, comparación salarial) — "
    "NUNCA consejos al candidato (prohibido 'destaca', 'pregunta', "
    "'no apliques', 'practica'). "
    "Si el sueldo está declarado, la opinion DEBE comentarlo "
    "(comparar contra la mediana del CONTEXTO provisto); no digas 'sin salario' "
    "si el campo Sueldo declarado trae un valor. "
    "ANTI-ALUCINACIÓN: los únicos números de mercado que puedes citar en "
    "opinion son los del CONTEXTO DE MERCADO provisto arriba — prohibido "
    "citar medianas, percentiles o estadísticas de tu conocimiento propio "
    "o de otras fuentes. Si el contexto dice que la muestra es insuficiente, "
    "no compares salarios: describe solo la oferta. "
    "Si el sueldo de ESTA oferta viene marcado como anómalo en la Nota, la "
    "opinion DEBE: (1) citar el valor declarado tal cual, (2) señalar la "
    "anomalía con la hipótesis provista (probable anual/error de fuente), "
    "(3) comparar contra la mediana provista. NUNCA corrijas el valor ni lo "
    "omitas. Prohibido comentar anomalías de OTRAS ofertas.")


def ia_extract_detail(cfg: Config, job: dict, profile_desc: str,
                      mercado: str = "") -> tuple[dict | None, str]:
    """Igual que ia_extract pero retorna (parsed, err_kind) para el breaker B5:
    '' = ok · 'rate' = 429/5xx (cuenta para el breaker) · 'timeout' · 'other'.
    HTTP PURO — sin SQLite (P0-3). Nunca lanza."""
    if not cfg.ia.listo:
        return None, "other"
    # §4.2/A8: línea individual de anomalía — SOLO si ESTA oferta es la anómala
    from . import stats as _st
    nota_anomalia = ""
    sal_raw_esta = (job.get("salary_raw") or "").strip()
    sal_esta = _st.parse_salary_clp(job.get("salary") or "")
    if job.get("salary_status") in ("suspect", "implausible") and sal_esta > 0:
        if _st.annual_likely(sal_esta, _st.parse_salary_clp("CLP 2150000") or 2150000):
            hipotesis = f"probable cifra anual (≈ ${sal_esta // 12:,}/mes)"
        else:
            hipotesis = "error de la fuente"
        nota_anomalia = (f"\nNota: el sueldo declarado de esta oferta (${sal_raw_esta or sal_esta:,}) "
                         f"fue clasificado anómalo (motivo: {job.get('salary_note') or 'estadística'}; "
                         f"hipótesis: {hipotesis}) — coméntalo en opinion según las reglas.")
    prompt = (f'Perfil del candidato: {profile_desc}\n\n'
              f'Contexto de mercado (para el campo opinion): {mercado}\n\n'
              f'Oferta:\nTítulo: {job.get("title","")}\nEmpresa: {job.get("company","")}\n'
              f'Ubicación: {job.get("location","")}\n'
              f'Sueldo declarado: {job.get("salary") or "(no declarado)"}\n'
              f'Modalidad declarada: {job.get("modality") or "(no declarada)"}\n'
              f'Descripción: {(job.get("description") or "")[:6000]}'
              f'{nota_anomalia}\n\n'
              f'Responde SOLO JSON: {IA_SCHEMA}')
    messages = [{"role": "system",
                 "content": DETAIL_SYSTEM},
                {"role": "user", "content": prompt}]
    cli = nube_client(cfg, tag=f"IA {job.get('group_id', '?')}")
    data, err = cli.chat_json(messages, extra={"format": "json"})
    if err:
        return None, err   # B5: timeout aislado NO alimenta el breaker
    # DEV-3b: garantiza dict (json.loads acepta list/str)
    if not isinstance(data, dict):
        return None, "other"
    if cfg.ia.usa_cli:
        data["_ia_model"] = cli.modelo_real   # trazabilidad: ia_model dice el modelo real
    return data, ""


def ia_extract(cfg: Config, job: dict, profile_desc: str, mercado: str = "") -> dict | None:
    """Llama al modelo IA con JSON forzado. Nunca lanza: retorna dict o None."""
    return ia_extract_detail(cfg, job, profile_desc, mercado)[0]


# ============ IA local (spec-ia-local v2.1) — 2 tareas por oferta ============

def _llm_local(cfg: Config, prompt: str) -> tuple[dict | None, str]:
    """Llamada HTTP al endpoint local (Ollama/llama.cpp/vLLM). HTTP puro, sin SQLite.

    Retorna (dict, "") si OK, (None, "timeout"|"rate"|"other") en fallo.
    Connection refused → fallback inmediato (sin esperar timeout — P2-3).
    """
    data, err = LocalClient(cfg).chat_json(
        [{"role": "user", "content": prompt}],
        response_format={"type": "json_object"})
    if err:
        return None, err
    return (data, "") if isinstance(data, dict) else (None, "other")


def ia_extract_local_con_fallback(cfg: Config, job: dict, profile_desc: str,
                                  mercado: str = "") -> tuple[dict | None, str, str]:
    """Local (2 tareas) y, si falla y local_fallback_cloud, cloud individual.
    Retorna (parsed, err_kind, modelo_real) — IA-1: ia_model etiqueta SIEMPRE
    el modelo que produjo el resultado, nunca local_model para un fallback cloud."""
    parsed, err = ia_extract_local(cfg, job, profile_desc, mercado)
    if parsed is not None:
        return parsed, err, cfg.ia.local_model
    if cfg.ia.local_fallback_cloud:
        parsed, err = ia_extract_detail(cfg, job, profile_desc, mercado)
    return parsed, err, ((parsed or {}).get("_ia_model") or cfg.ia.etiqueta_modelo)


def ia_extract_local(cfg: Config, job: dict, profile_desc: str,
                     mercado: str = "") -> tuple[dict | None, str]:
    """TAREA 1 (EXTRACT) + TAREA 2 (OPINION) en 2 llamadas locales.

    Retorna (dict combinado, "") si ambas tareas OK; (None, err_kind) si alguna falla.
    El dict combinado tiene la MISMA forma que ia_extract_detail (incluye ingles).
    """
    if not cfg.ia.local_enabled:
        return None, "other"
    from . import stats as _st
    # TAREA 1 — EXTRACT
    d1, err1 = _llm_local(cfg, _prompt_extract_local(job))
    if d1 is None:
        return None, err1
    d1 = _normalizar_extract_local(d1)
    # TAREA 2 — OPINION (input: datos extraídos + contexto + perfil)
    nota = ""
    sal_esta = _st.parse_salary_clp(job.get("salary") or "")
    if job.get("salary_status") in ("suspect", "implausible") and sal_esta > 0:
        if _st.annual_likely(sal_esta, _st.parse_salary_clp("CLP 2150000") or 2150000):
            hip = f"probable cifra anual (≈ ${sal_esta // 12:,}/mes)"
        else:
            hip = "error de la fuente"
        raw = (job.get("salary_raw") or job.get("salary") or "").strip()
        monto = raw if raw else f"{sal_esta:,}"
        nota = (f"\nNota: el sueldo declarado de esta oferta (${monto}) fue clasificado "
                f"anómalo (motivo: {job.get('salary_note') or 'estadística'}; hipótesis: {hip}) "
                f"— coméntalo en opinion según las reglas.")
    d2, err2 = _llm_local(cfg, _prompt_opinion_local(job, profile_desc, mercado, d1, nota))
    if d2 is None:
        return None, err2
    d1.update(d2)
    return d1, ""


_PROMPT_ENCAJE = (
    "Eres un reclutador tech estricto. Decide cuánto calza esta oferta con el PERFIL.\n"
    "Perfil del candidato: {perfil}\n\n"
    "Oferta:\nTítulo: {title}\nEmpresa: {company}\nRol: {rol}\nTechs: {techs}\n"
    "Descripción: {desc}\n\n"
    "encaje: \"alto\" (rol y stack coinciden) | \"medio\" (rol de desarrollo/datos afín pero "
    "stack o seniority parcial) | \"bajo\" (rol tech de otra área o stack ajeno) | "
    "\"ninguno\" (no es tecnología o sin relación con el perfil). "
    "Ante duda elige el nivel MÁS BAJO.\n"
    "Responde SOLO JSON: {{\"encaje\": \"alto|medio|bajo|ninguno\"}}")


def ia_encaje(cfg: Config, job: dict, profile_desc: str) -> str:
    """Veredicto de encaje de UNA oferta ya procesada (backfill). Local si está activo,
    si no cloud. Retorna 'alto'|'medio'|'bajo'|'ninguno' o '' si la IA falla."""
    prompt = _PROMPT_ENCAJE.format(
        perfil=profile_desc, title=job.get("title") or "", company=job.get("company") or "",
        rol=job.get("rol_categoria") or "(sin clasificar)", techs=job.get("techs") or "(ninguna)",
        desc=(job.get("description") or "")[:1200])
    if cfg.ia.local_enabled:
        data, err = _llm_local(cfg, prompt)
    elif cfg.ia.listo:
        data, err = nube_client(cfg, tag="IA encaje").chat_json(
            [{"role": "user", "content": prompt}], extra={"format": "json"})
    else:
        return ""
    if err or not isinstance(data, dict):
        return ""
    v = _clean_text(data.get("encaje"), 10, lower=True)
    return v if v in ("alto", "medio", "bajo", "ninguno") else ""


def backfill_encaje(conn, cfg: Config, max_n: int | None = None, on_progress=None) -> tuple[int, int]:
    """Asigna ai_encaje a ofertas activas con IA previa pero sin veredicto.
    Mejores primero (score DESC). Retorna (hechas, fallidas). Commit POR oferta (no retiene el lock de escritura durante las llamadas IA)."""
    rows = conn.execute(
        "SELECT group_id, title, company, rol_categoria, techs, description FROM ofertas "
        "WHERE active=1 AND ia_model != '' AND ai_encaje = '' ORDER BY score DESC"
        + (" LIMIT ?" if max_n else ""), (max_n,) if max_n else ()).fetchall()
    p_desc = profile_description(cfg)
    hechas = fallidas = 0
    for i, r in enumerate(rows, 1):
        v = ia_encaje(cfg, dict(r), p_desc)
        if v:
            conn.execute("UPDATE ofertas SET ai_encaje=? WHERE group_id=?", (v, r["group_id"]))
            conn.commit()      # transacción corta: la IA tarda segundos y el barrido necesita el lock
            hechas += 1
        else:
            fallidas += 1
        if on_progress:
            try:
                on_progress(i, len(rows))
            except Exception:
                pass
    conn.commit()
    return hechas, fallidas


# --- Modo lote (spec-enrich-lotes §2) ---
def ia_extract_lote(cfg: Config, rows: list[dict], profile_desc: str,
                    mercado: str = "") -> tuple[list[dict] | None, str]:
    """Llamada IA por LOTE (spec-enrich-lotes §2). HTTP PURO — sin SQLite.
    Retorna (lista de dicts con idx, o None) + err_kind ('' | 'rate' | 'timeout' | 'other').
    El schema estricto garantiza estructura; el mapeo idx→fila lo hace el llamador."""
    if not cfg.ia.listo or not rows:
        return None, "other"
    cli = nube_client(cfg, tag=f"IA lote ({len(rows)} ofertas)")
    data, err = cli.chat_json(
        [{"role": "system", "content": LOTE_SYSTEM},
         {"role": "user", "content": _lote_prompt(rows, profile_desc, mercado)}],
        response_format={"type": "json_schema",
                         "json_schema": {"name": "lote_ofertas", "strict": True,
                                         "schema": _LOTE_SCHEMA}})
    if err:
        return None, err
    arr = data.get("ofertas") if isinstance(data, dict) else data
    if not isinstance(arr, list):
        return None, "other"
    arr = [i for i in arr if isinstance(i, dict)]   # IA-3: item basura no aborta el lote
    # normalizar idiomas: el modelo puede devolver strings o dicts (spike verificado)
    for item in arr:
        if isinstance(item.get("idiomas"), list):
            item["idiomas"] = [
                {"idioma": str(i).lower()[:20], "nivel": "", "excluyente": False}
                if isinstance(i, str) else i
                for i in item["idiomas"] if i]
    if cfg.ia.usa_cli:
        for item in arr:
            item["_ia_model"] = cli.modelo_real
    return arr, ""


def _extract_aira_spa(url: str) -> dict:
    """Ficha AIRA (SPA client-side): requiere browser. Extrae el <p> más largo = descripción."""
    info: dict = {"description": "", "description_source": "aira-spa"}
    try:
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        try:
            br = pw.chromium.launch(headless=False, args=["--no-sandbox"])
            pg = br.new_page()
            try:
                pg.goto(url, wait_until="domcontentloaded", timeout=25000)
                pg.wait_for_timeout(3500)
                ps = pg.evaluate(
                    "() => Array.from(document.querySelectorAll('p'))"
                    ".filter(e => e.innerText && e.innerText.length > 200)"
                    ".map(e => e.innerText.trim())"
                    ".sort((a, b) => b.length - a.length).slice(0, 2).join(' ')")
                info["description"] = re.sub(r"\s+", " ", ps or "").strip()[:MAX_DESC]
            finally:
                br.close()
        finally:
            pw.stop()
    except Exception as e:
        log.warning("aira-spa falló (%s): %s", url[:50], e)
    return info


# destinos de Jooble que no se pueden leer: appcast.io detrás de DataDome (captcha), fitly.work
# (SPA que no renderiza sin sesión). No se intenta saltar el captcha: se marcan 'blocked'.
_JOOBLE_DESTINOS_VEDADOS = ("appcast.io", "captcha-delivery.com", "fitly.work")
_JOOBLE_SEM = threading.BoundedSemaphore(2)   # Chromium es pesado: máx 2 a la vez
# cortacircuitos: si el /away/ de Jooble se queda en el challenge N veces seguidas, se deja de lanzar
# Chromium por un rato (cada intento perdido cuesta ~25 s y quemaba un intento de fetch_fails)
_JOOBLE_BREAKER = {"fallos": 0, "hasta": 0.0}
_JOOBLE_FALLOS_MAX = 4
_JOOBLE_PAUSA_S = 6 * 3600


def _jooble_en_pausa() -> bool:
    return time.time() < _JOOBLE_BREAKER["hasta"]


def _jooble_resultado(ok: bool, challenge: bool = False) -> None:
    if ok:
        _JOOBLE_BREAKER["fallos"] = 0
    elif challenge:
        _JOOBLE_BREAKER["fallos"] += 1
        if _JOOBLE_BREAKER["fallos"] >= _JOOBLE_FALLOS_MAX:
            _JOOBLE_BREAKER["hasta"] = time.time() + _JOOBLE_PAUSA_S
            _JOOBLE_BREAKER["fallos"] = 0
            log.warning("jooble-destino: %d challenges seguidos → pausa de %dh sin lanzar Chromium",
                        _JOOBLE_FALLOS_MAX, _JOOBLE_PAUSA_S // 3600)


def _extract_jooble_destino(url: str) -> dict:
    """Ficha de una oferta de Jooble: el extracto de la tarjeta viene cortado ('...') y la página
    interna /desc/ exige pasar el challenge de Cloudflare. El enlace /away/ redirige al sitio del
    empleador o agregador; se sigue con un browser y se lee la descripción completa de ahí
    (JSON-LD JobPosting; si no hay, el bloque principal de texto)."""
    from urllib.parse import urlparse
    info: dict = {"_access": "blocked", "description": "", "description_source": "jooble-destino"}
    if _jooble_en_pausa():
        return {"_access": "skip", "error": "jooble-destino en pausa (challenge)"}
    with _JOOBLE_SEM:
        try:
            from playwright.sync_api import sync_playwright
            pw = sync_playwright().start()
            try:
                br = pw.chromium.launch(headless=False, args=["--no-sandbox",
                                        "--disable-blink-features=AutomationControlled"])
                pg = br.new_context(user_agent=("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                                                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
                                    locale="es-CL").new_page()
                try:
                    pg.goto(url, wait_until="commit", timeout=30000)
                    host = ""
                    for _ in range(25):                      # el /away/ pasa por challenge + redirects
                        pg.wait_for_timeout(1000)
                        host = urlparse(pg.url).netloc.lower()
                        if any(v in host for v in _JOOBLE_DESTINOS_VEDADOS):
                            info["error"] = f"destino vedado: {host}"
                            return info
                        if host and "jooble.org" not in host:
                            break
                    if not host or "jooble.org" in host:
                        info["error"] = "sin redirect (challenge)"
                        _jooble_resultado(False, challenge=True)
                        return info
                    try:
                        pg.wait_for_load_state("networkidle", timeout=8000)
                    except Exception:
                        pass
                    ficha = parse_jobposting(pg.content(), pg.url)
                    desc = ficha.get("description") or ""
                    if len(desc) < 400:
                        desc = pg.evaluate(
                            "() => { const c = [...document.querySelectorAll("
                            "'main, article, [class*=description], [class*=Description], "
                            "[id*=description], [class*=job-detail]')]"
                            ".map(e => e.innerText || '').sort((a, b) => b.length - a.length)[0];"
                            " return c || ''; }") or ""
                        desc = re.sub(r"[ \t]+", " ", re.sub(r"\n{3,}", "\n\n", desc)).strip()
                    if len(desc) < 400:
                        info["error"] = f"destino sin descripción útil ({host})"
                        return info
                    ficha["description"] = desc[:MAX_DESC]
                    ficha.update(_access="ok", description_source="jooble-destino")
                    _jooble_resultado(True)
                    return ficha
                finally:
                    br.close()
            finally:
                pw.stop()
        except Exception as e:
            log.warning("jooble-destino falló (%s): %s", url[:50], e)
            info["error"] = str(e)[:100]
            return info


def get_salary_pool(conn) -> list[int]:
    """Pool de salarios activos, calculado UNA vez por invocación (spec-enrich-lotes §4).
    Leave-one-out se aplica en el llamador (excluir el valor evaluado)."""
    from . import stats as _st
    return [v for (s,) in conn.execute(
        "SELECT salary FROM ofertas WHERE active=1 AND salary!='' AND salary IS NOT NULL")
        if (v := _st.parse_salary_clp(s)) > 0]


def _fetch_ficha(r: dict) -> dict:
    """Solo HTTP — NUNCA toca la DB (spec-enrich-lotes §3.1.2, patrón P0-3).
    Retorna info (con _access) o {"_access": "error"}.
    LinkedIn: la ficha normal está auth-walled (fetch_page → blocked); se usa el
    endpoint guest de detalle (sources.linkedin.fetch_description), que responde
    200 con la desc completa (verificado 30-09-2026)."""
    try:
        url = r.get("url") or ""
        if "airavirtual.com" in url:
            return _extract_aira_spa(url)
        if "jooble.org/away/" in url:
            return _extract_jooble_destino(url)
        if "chiletrabajos.cl/trabajo/" in url:
            from .sources.chiletrabajos import fetch_ficha
            return fetch_ficha(url)
        if "wearestaffy.com/positions/" in url:
            from .sources.staffy import fetch_ficha
            return fetch_ficha(url)
        if "trabajando.cl/trabajo/" in url or "trabajando.cl/trabajo-empleo/" in url:   # el 2.º es el enlace antiguo roto
            from .sources.trabajando import fetch_ficha
            return fetch_ficha(url)
        if "linkedin.com/jobs/view/" in url:
            from .sources.linkedin import fetch_description
            meta = fetch_description(url)
            desc = meta.get("description") or ""
            if desc:
                info = {"_access": "ok", "description": desc,
                        "date_text": meta.get("date_text", ""),
                        "description_source": "linkedin-guest",
                        "employment_type": meta.get("employment_type", ""),
                        "industry": meta.get("industry", "")}
                if meta.get("seniority_oficial"):
                    # mapeo a los niveles que usa seniority_real/IA
                    sen = meta["seniority_oficial"].lower()
                    if "intern" in sen or "trainee" in sen:
                        info["years_official"] = 0
                    info["seniority_oficial"] = meta["seniority_oficial"]
                if meta.get("applicants_hint"):
                    info["applicants_hint"] = meta["applicants_hint"]
                return info
            return {"_access": "blocked", "error": "linkedin guest sin desc"}
        return extract_structured(url)
    except Exception as e:
        log.warning("enrich falló para %s (%s): %s", r["group_id"], (r.get("title") or "")[:40], e)
        return {"_access": "error"}


def _aplicar_ficha(conn, r: dict, info: dict, pool: list[int], cfg: Config | None = None) -> str:
    """Aplica la ficha en el MAIN (árbitro + UPDATE + commit). Retorna 'ok' | 'expired' | 'blocked'.

    cfg: opcional — si cfg.ia.enabled=false (modo degradado), extrae techs con
    _extract_techs(title, desc) (spec-techs-dev-gate §2.1). Con IA activa, la
    regex NO se ejecuta (la IA es la única fuente de techs)."""
    from . import stats as _st
    access = info.get("_access", "ok")
    if access == "skip":      # fuente en pausa: no cuenta como intento fallido de la oferta
        return "blocked"
    if info.get("_cb_expired") or access == "not_found":
        conn.execute("UPDATE ofertas SET active=0 WHERE group_id=?", (r["group_id"],))
        conn.commit()
        log.info("oferta expirada (%s): %s — active=0", access, (r.get("title") or "")[:40])
        return "expired"
    if access in ("blocked", "error"):
        conn.execute("UPDATE ofertas SET fetch_fails=COALESCE(fetch_fails,0)+1 WHERE group_id=?",
                     (r["group_id"],))
        conn.commit()
        log.info("enrich bloqueado (%s) para %s — fetch_fails+1, reintenta después",
                 access, (r.get("title") or "")[:40])
        return "blocked"
    conn.execute("UPDATE ofertas SET fetch_fails=0, last_fetch_ok=datetime('now') WHERE group_id=?",
                 (r["group_id"],))
    new_desc = (info.get("description") or "")[:MAX_DESC]
    extra = (f" · {info['contrato']}" if info.get("contrato") else "") + \
            (f" · {info['jornada']}" if info.get("jornada") else "")
    desc = ((new_desc + extra) if new_desc else r.get("description") or "")[:MAX_DESC]
    # ---- árbitro de salario (§1.3, ACCESO_OK únicamente) ----
    sal_fila = conn.execute(
        "SELECT salary, salary_raw, salary_source, salary_status, date_posted, date_posted_raw, "
        "date_precision, first_seen FROM ofertas WHERE group_id=?",
        (r["group_id"],)).fetchone()
    # ---- fecha de publicación: la del JSON-LD (exacta) manda; si la ficha solo trae texto
    # relativo ("hace 2 semanas") y no hay fecha, se resuelve contra la hora del fetch ----
    f_iso = sal_fila["date_posted"] if sal_fila else ""
    f_raw = sal_fila["date_posted_raw"] if sal_fila else ""
    f_prec = sal_fila["date_precision"] if sal_fila else ""
    if (info.get("date_posted") or "")[:10]:
        f_iso, f_raw, f_prec = info["date_posted"][:10], "", "exact"
    elif not f_iso and info.get("date_text"):
        iso_t, prec_t = resolver_fecha(info["date_text"])
        if iso_t:
            f_iso, f_raw, f_prec = iso_t, info["date_text"][:60], prec_t
    f_canon = canonical_date({"date_posted": f_iso, "first_seen": sal_fila["first_seen"] if sal_fila else ""})
    dec = SalaryArbitrator(cfg).decide(
        {**r,
         "db_salary": sal_fila["salary"] if sal_fila else "",
         "db_source": sal_fila["salary_source"] if sal_fila else "",
         "db_status": sal_fila["salary_status"] if sal_fila else ""},
        info, pool)
    arb_salary, arb_source = dec.salary, dec.salary_source
    arb_status, arb_note = dec.salary_status, dec.salary_note
    # clasificación estadística con pool cacheado + leave-one-out (spec-enrich-lotes §4)
    # (se queda aquí: los tests parchean _st.classify_salary sobre jobhunt.stats)
    if dec.extra:
        stat_status, stat_note = _st.classify_salary(dec.extra["value"], dec.extra["pool_loo"])
        arb_status, arb_note = stat_status, stat_note or arb_note
    # ---- techs: modo degradado (IA apagada) — spec-techs-dev-gate §2.1 ----
    # Con IA activa, techs_desc viene vacío (la regex de la ficha se eliminó) y
    # el COALESCE preserva el feed; la IA escribe techs vía apply_ia_result.
    techs_join = ";".join(info.get("techs_desc", []))
    if cfg and not cfg.ia.enabled:
        techs_join = ";".join(_extract_techs(r.get("title") or "", info.get("description") or ""))
    # ---- regla §2.5: salario llegó después de la IA → desmarcar (auto-curativo) ----
    if dec.unmark_ia:
        conn.execute("UPDATE ofertas SET ia_model='' WHERE group_id=?", (r["group_id"],))
        log.info("salario llegó después de la IA (%s) — desmarcada para re-enriquecer",
                 (r.get("title") or "")[:40])
    conn.execute("""UPDATE ofertas SET
        description=?,
        company=CASE WHEN company='' OR company IS NULL THEN ? ELSE company END,
        modality=COALESCE(NULLIF(modality,''), ?),
        salary=COALESCE(?, salary),
        salary_source=COALESCE(?, salary_source),
        salary_status=COALESCE(?, salary_status),
        salary_note=COALESCE(?, salary_note),
        salary_raw=CASE WHEN salary_raw='' OR salary_raw IS NULL THEN COALESCE(salary, '') ELSE salary_raw END,
        techs=COALESCE(NULLIF(techs,''), ?),
        date_posted=?, date_posted_raw=?, date_precision=?, date_canonical=?,
        location=CASE WHEN location='' OR location IS NULL THEN ? ELSE location END,
        contrato=COALESCE(NULLIF(contrato,''), ?),
        jornada=COALESCE(NULLIF(jornada,''), ?),
        job_benefits=COALESCE(NULLIF(job_benefits,''), ?),
        skills_official=COALESCE(NULLIF(skills_official,''), ?),
        direct_apply=COALESCE(direct_apply, ?),
        valid_through=COALESCE(NULLIF(valid_through,''), ?),
        employment_type=COALESCE(NULLIF(employment_type,''), ?),
        years_official=COALESCE(years_official, ?),
        remote_official=COALESCE(remote_official, ?),
        description_source=?,
        industry=COALESCE(NULLIF(industry,''), ?),
        applicants_hint=COALESCE(NULLIF(applicants_hint,''), ?),
        seniority_oficial=COALESCE(NULLIF(seniority_oficial,''), ?)
        WHERE group_id=?""",
        (desc, info.get("company") or "", info.get("modality_badge") or "", arb_salary,
         arb_source, arb_status, arb_note,
         techs_join, f_iso or "", f_raw or "", f_prec or "", f_canon or "",
         info.get("location") or "", info.get("contrato") or "", info.get("jornada") or "",
         info.get("job_benefits") or "", info.get("skills_official") or "", info.get("direct_apply"),
         info.get("valid_through") or "", info.get("employment_type") or "",
         info.get("years_official"), info.get("remote_official"),
         "jsonld" if info.get("description") else "section",
         info.get("industry") or "",
         info.get("applicants_hint") or "",
         info.get("seniority_oficial") or "",
         r["group_id"]))
    conn.commit()
    return "ok"


def enrich_pending(conn, cfg: Config | None, max_n: int | None = None,
                   groups: set[str] | None = None, stop_event=None,
                   solo_fetch: bool = False) -> int:
    """Enriquece ofertas activas con descripción corta: Anillo A primero, C si sigue vacío.
    Los extractos de Jooble ('jooble-serp', 250-400 caracteres) NO se piden aparte: el /away/ de
    Jooble hoy se queda en el challenge de Cloudflare ('sin redirect') y cada intento cuesta ~25 s
    de Chromium sin rendir ficha (probado 19-oct-2026: 0 de 249).

    spec-enrich-lotes v2 (§3-5): fetch paralelo (threads SOLO HTTP, el main escribe),
    recarga N' tras fetch, pool de salarios cacheado con LOO, modo lote IA si
    cfg.ia.batch_prompt > 1, sleeps reducidos, stop_event entre grupos, ctx_version.
    groups: si se pasa, SOLO esas group_id. Commit POR FICHA.
    solo_fetch: True = solo Anillo A + árbitro (FIX B del scan, sin IA — P1-3)."""
    import hashlib
    from concurrent.futures import ThreadPoolExecutor
    from . import stats as _st
    cols = ("group_id, title, company, location, url, description, salary, modality, "
            "salary_raw, salary_status, salary_note, ai_opinion, ia_model")
    if groups:
        qs = ",".join("?" for _ in groups)
        rows = conn.execute(
            f"SELECT {cols} FROM ofertas "
            f"WHERE active=1 AND (description IS NULL OR length(description)<200 OR "
            f"salary_status IN ('implausible','suspect')) "
            f"AND COALESCE(fetch_fails,0) < 3 "
            f"AND group_id IN ({qs}) ORDER BY score DESC", tuple(groups)).fetchall()
    else:
        rows = conn.execute(
            f"SELECT {cols} FROM ofertas "
            "WHERE active=1 AND (description IS NULL OR length(description)<200 OR "
            "salary_status IN ('implausible','suspect')) "
            "AND COALESCE(fetch_fails,0) < 3 "
            "ORDER BY score DESC").fetchall()
    pending = [dict(r) for r in rows]
    if max_n:
        pending = pending[:max_n]
    if not pending:
        return 0
    # pool cacheado UNA vez por invocación (§4) + contexto + ctx_version
    pool = get_salary_pool(conn)
    mercado = compute_market_context(conn) if cfg else ""
    ctx_version = "ctx-" + hashlib.sha256(mercado.encode()).hexdigest()[:8] if cfg else ""
    perfil = profile_description(cfg) if cfg else ""
    N = cfg.ia.batch_prompt if (cfg and cfg.ia.batch_prompt > 1 and not solo_fetch) else 1
    local = bool(cfg and cfg.ia.local_enabled)
    N_fetch = 5 if local else N   # P1-7: fetch agrupado en paralelo aunque la IA sea individual
    done = 0
    for i in range(0, len(pending), N_fetch):
        if stop_event is not None and stop_event.is_set():
            log.info("enrich_pending: stop_event seteado — corte entre grupos")
            break
        grupo = pending[i:i + N_fetch]
        # fetch paralelo: threads SOLO HTTP (P0-3); AIRA serializado (5 chromium = no)
        if len(grupo) > 1 and not any("airavirtual.com" in (r.get("url") or "") for r in grupo):
            with ThreadPoolExecutor(max_workers=min(len(grupo), 5)) as ex:
                infos = list(ex.map(_fetch_ficha, grupo))
        else:
            infos = [_fetch_ficha(r) for r in grupo]
        # el MAIN aplica árbitro + UPDATE por ficha (los threads no tocan la DB)
        vivas = []
        for r, info in zip(grupo, infos):
            estado = _aplicar_ficha(conn, r, info, pool, cfg)
            done += 1
            if estado == "ok":
                vivas.append(r["group_id"])
            time.sleep(0.5)
        if solo_fetch or not vivas or not cfg:
            continue
        # recarga N' (active=1) — el árbitro actualizó salary_status/note (§3.1.4)
        qs = ",".join("?" for _ in vivas)
        recargadas = [dict(x) for x in conn.execute(
            f"SELECT group_id, title, company, location, description, salary, modality, "
            f"salary_raw, salary_status, salary_note, techs FROM ofertas "
            f"WHERE active=1 AND group_id IN ({qs})", tuple(vivas))]
        if not recargadas:
            continue
        if local:
            # spec-ia-local: IA individual (2 tareas) con fallback cloud por oferta.
            # Paralelo con IA_LOCAL_CONCURRENCY (speedup 1.54x medido en prod).
            # Los workers usan ia_extract_local_con_fallback (etiqueta el modelo
            # REAL — IA-1 del PR2) y el MAIN escribe (patrón conexión única).
            max_w = max(1, min(cfg.ia.local_concurrency, len(recargadas)))
            if max_w > 1 and len(recargadas) > 1:
                from concurrent.futures import ThreadPoolExecutor, as_completed

                def _work_local(rr):
                    parsed, _, modelo = ia_extract_local_con_fallback(cfg, rr, perfil, mercado)
                    return rr, parsed, modelo

                with ThreadPoolExecutor(max_workers=max_w) as ex:
                    futures = [ex.submit(_work_local, r) for r in recargadas]
                    for fut in as_completed(futures):
                        rr, parsed, modelo = fut.result()
                        if parsed:
                            apply_ia_result(conn, cfg, rr, parsed,
                                            ctx_version=ctx_version, model=modelo)
                            conn.commit()   # commit por resultado (C3)
            else:
                for r in recargadas:
                    parsed, _, modelo = ia_extract_local_con_fallback(cfg, r, perfil, mercado)
                    if parsed:
                        apply_ia_result(conn, cfg, r, parsed, ctx_version=ctx_version, model=modelo)
                        conn.commit()   # commit por resultado (C3)
        elif N > 1:
            arr, err = ia_extract_lote(cfg, recargadas, perfil, mercado)
            if arr is None:
                if err == "rate":
                    log.warning("IA lote rate-limit — grupo queda en cola para el batch nocturno")
                    continue
                # fallback individual (timeout/other) — §2.5
                for r in recargadas:
                    parsed, _ = ia_extract_detail(cfg, r, perfil, mercado)
                    if parsed:
                        apply_ia_result(conn, cfg, r, parsed, ctx_version=ctx_version)
            else:
                idxs: dict[int, dict] = {}
                for item in arr:
                    try:
                        k = int(item.get("idx") or 0)
                    except (TypeError, ValueError):
                        continue
                    if k not in idxs:      # política de duplicados: gana el primero (§2.3)
                        idxs[k] = item
                for i, r in enumerate(recargadas, 1):
                    if i in idxs:
                        apply_ia_result(conn, cfg, r, idxs[i], ctx_version=ctx_version)
                    else:
                        parsed, _ = ia_extract_detail(cfg, r, perfil, mercado)
                        if parsed:
                            apply_ia_result(conn, cfg, r, parsed, ctx_version=ctx_version)
        else:
            for r in recargadas:
                parsed, _ = ia_extract_detail(cfg, r, perfil, mercado)
                if parsed:
                    apply_ia_result(conn, cfg, r, parsed, ctx_version=ctx_version)
    return done


def profile_description(cfg: Config) -> str:
    """Descriptor del candidato para el prompt IA (única fuente)."""
    p = cfg.profile
    return (f"{p.title}, {p.years_exp} años exp, stack {', '.join(p.techs[:6])}, "
            f"inglés {p.english_level}, prefiere {'/'.join(p.modality_pref[:2])}, "
            f"banda {p.salary_min}-{p.salary_max} CLP")


def ia_queue_count(conn) -> int:
    """Ofertas en cola para el batch IA (con descripción, faltan datos, sin IA).
    C9 ampliado: salarios implausible/suspect SIEMPRE califican (auto-curativo).
    C9 extendido (spec-techs-dev-gate §2.5, P1-6): opinions que dicen "sin salario"
    con salary presente también califican (salario llegó después de la IA)."""
    return conn.execute(
        "SELECT COUNT(*) FROM ofertas WHERE active=1 AND ia_model='' AND "
        "length(description)>=200 AND "
        "(modality='' OR salary='' OR description IS NULL OR "
        "salary_status IN ('implausible','suspect') OR "
        "(salary != '' AND (ai_opinion LIKE '%sin salario%' OR ai_opinion LIKE '%sin sueldo%' "
        "OR ai_opinion LIKE '%no declara%' OR ai_opinion LIKE '%carece de datos monetarios%')))"
    ).fetchone()[0]


def ia_sin_ficha_count(conn) -> int:
    """Sin IA y sin texto suficiente (<200 chars: extracto de listado, p.ej. jooble-serp).
    No entran a la cola (ia_queue_count exige >=200): requieren bajar la ficha. Antes /stats y
    el ACK de /enrich excluían las que traían description_source aunque el texto fuera un
    extracto, y esas ofertas no aparecían en ningún contador."""
    return conn.execute(
        "SELECT COUNT(*) FROM ofertas WHERE active=1 AND ia_model='' AND "
        "(description IS NULL OR length(description)<200)").fetchone()[0]


_ALIAS_POR_ABBR: dict[str, tuple[str, ...]] = {}
for _alias, _abbr in _TECH_ABBR.items():
    _ALIAS_POR_ABBR.setdefault(_norm(_abbr), []).append(_alias)   # type: ignore[arg-type]
_ALIAS_POR_ABBR = {k: tuple(v) for k, v in _ALIAS_POR_ABBR.items()}


def _clean_text(s, max_len=None, lower=False):
    """Limpia texto salido de la IA: unescape HTML (el modelo 1-2 bit emite
    entidades rotas: 'm&eacute;tricas', 'integraci&oacute') y normaliza
    espacios. max_len: trunca con '…' si el texto REAL supera el largo.
    Si tras unescape el texto queda vacío devuelve ''."""
    if not s:
        return ""
    import html as _html
    t = _html.unescape(str(s))
    t = re.sub(r"\s+", " ", t).strip()
    if lower:
        t = t.lower()
    if max_len and len(t) > max_len:
        t = t[: max_len - 1] + "…"
    return t


# conceptos que NO son tecnologías (el modelo 1-2 bit los mete en techs)
# — spec: techs = solo tecnologías escritas literalmente en la oferta.
_TECH_NO_TECNOLOGIA = {
    "ci", "ai", "apis", "api", "rest", "backend", "frontend", "front end",
    "full stack", "fullstack", "devops", "microservicios", "microservice",
    "microservices", "cloud", "cloud native", "observabilidad", "observability",
    "ia generativa", "generative ai", "inteligencia artificial",
    "developer experience", "devx", "versionamiento", "despliegue", "deploy",
    "slo", "slos", "sli", "slis", "error budgets", "arquitectura",
    "architecture", "scalability", "escalabilidad", "automatización",
    "automatizacion", "automation", "pipelines", "pipeline", "agile", "scrum",
    "kanban", "ci/cd", "cicd", "developer", "programador", "engineer", "ingeniero",
    "site reliability", "platform", "plataforma", "software", "datos", "data",
}


def _clean_tech(t: str) -> str:
    """Limpia UNA tech: unescape HTML, quita conceptos no-tecnología y
    puntuación rara al inicio/final. Devuelve '' si no es válida."""
    raw = str(t)
    # entidades partidas: 'integraci&oacute' (sin ;) — html.unescape a veces
    # las procesa igual y deja texto incompleto. Toda & debe ser una entidad
    # COMPLETA (&name; o &#nn;) — el match incluye el ';' opcional.
    for m in re.finditer(r"&([a-zA-Z#0-9]+);?", raw):
        if not m.group(0).endswith(";"):
            return ""
    t = _clean_text(raw)
    t = t.strip("·.,;\"'()[]{}<>*#")
    if not t:
        return ""
    if t.lower() in _TECH_NO_TECNOLOGIA:
        return ""
    # conceptos compuestos partidos: 'Inteligencia Artific' (truncado)
    if any(t.lower().startswith(c) for c in ("inteligencia artific", "desarrollo de ", "experiencia en ")):
        return ""
    return t


def _clean_rol(rc) -> str:
    """Normaliza rol_categoria de la IA contra el enum canónico (domain.roles).

    El modelo 1-2bit reproduce variantes sin tilde del prompt ('Ingenieria
    no-software', 'Profesor/Formacion') que rompen el gate dev (is_dev no las
    reconoce y _categorias_dev matchea 'software' dentro de 'no-software' →
    falso positivo masivo). Mapeo de variantes conocidas + categoría dev más
    cercana vía _categorias_dev; si no matchea nada → 'Otro'."""
    rc = _clean_text(rc, 40)
    if not rc:
        return ""
    # variantes sin tilde / grafías del modelo → enum canónico
    _MAP = {
        "ingenieria no-software": "Ingeniería no-software",
        "profesor/formacion": "Profesor/Formación",
        "ingeniería no-software": "Ingeniería no-software",
        "profesor/formación": "Profesor/Formación",
    }
    key = rc.lower().strip()
    if key in _MAP:
        return _MAP[key]
    if rc in _DEV_CATEGORIES or rc in _NONDEV_CATEGORIES:
        return rc
    # inventado (Gestión, Mantenimiento, SAP, Liderazgo...): categoría dev más
    # cercana si matchea reglas; si no → Otro (no-dev por defecto)
    cats = _categorias_dev(rc)
    if cats & _DEV_CATEGORIES:
        return sorted(cats & _DEV_CATEGORIES)[0]
    return "Otro"


def apply_ia_result(conn, cfg: Config, r: dict, parsed: dict | None,
                    ctx_version: str = "", model: str | None = None) -> bool:
    """Escribe los campos IA de UNA oferta en la DB. Solo el MAIN la llama
    (patrón conexión única). Retorna True si escribió algo. parsed=None → no-op.

    Guard anti-alucinación (spec-techs-dev-gate §2.2): rol no-software → techs=''
    (la IA no puede contradecirse). Import local de channel — sin ciclo (P2-7).

    ctx_version: hash8 del contexto de mercado usado (spec salarios-robustos §7.4)
    — trazabilidad para regenerar opinions de eras obsoletas.
    model: etiqueta ia_model a escribir (spec-ia-local P1-2) — default cfg.ia.model
    (cloud); en modo local el dispatch pasa cfg.ia.local_model para que la
    trazabilidad diga la verdad.
    Guard A3: SOLO escribe salary si salary_source='' — nunca pisa procedencia
    (feed/text) ni rellena un salary='' que el árbitro vació."""
    if not parsed:
        return False
    # F1/F3: el dict r viene de SELECTs que no traen salary_source/ia_model/ai_*
    # (guard A3 y sanitización de fósiles eran no-op). Se lee la fila fresca UNA
    # vez aquí — todos los callers quedan cubiertos sin tocar la firma.
    fila = conn.execute(
        "SELECT salary, salary_source, modality, ia_model, ai_opinion, ai_resumen, "
        "ai_fit_reason, title, description FROM ofertas WHERE group_id=?",
        (r["group_id"],)).fetchone()
    if fila is not None:
        cols = ("salary", "salary_source", "modality", "ia_model", "ai_opinion",
                "ai_resumen", "ai_fit_reason", "title", "description")
        r = {**dict(r), **dict(zip(cols, tuple(fila)))}
    model = model or parsed.get("_ia_model") or None
    # validación contra el texto (ia/validar.py): la IA no puede afirmar lo que la
    # oferta no dice. Sin texto suficiente solo se guarda una frase fija.
    texto_of = f"{r.get('title') or ''} {r.get('description') or ''}"
    con_texto = _val.texto_suficiente(r.get("description"))
    parsed = dict(parsed)
    if not con_texto:
        for k in ("resumen", "fit_reason"):
            parsed.pop(k, None)
        parsed["opinion"] = _val.FRASE_SIN_TEXTO
    else:
        if _val.texto_cita_perfil_ajeno(str(parsed.get("opinion") or ""), texto_of, cfg.profile.techs):
            log.warning("opinión IA descartada (cita el stack del perfil, no de la oferta) %s",
                        r.get("group_id"))
            parsed["opinion"] = _val.FRASE_NO_RESPALDADA
        if _val.texto_cita_perfil_ajeno(str(parsed.get("resumen") or ""), texto_of, cfg.profile.techs):
            parsed.pop("resumen", None)
    if str(parsed.get("ingles") or "desconocido").lower() in ("", "desconocido", "none", "null"):
        ing_txt = _val.ingles_desde_texto(texto_of)
        if ing_txt:
            parsed["ingles"] = ing_txt
    mod = {"R": "remoto", "H": "híbrido", "P": "presencial"}.get(parsed.get("modalidad"), "")
    ia_fields = []
    sets, params = [], []
    # registro sin marca IA pero con contenido generado previamente (fósil de otra
    # era del pool): la opinión nueva reemplaza SIEMPRE — si la IA no trae un campo
    # regenerable, el fósil se limpia (iaclear solo desmarca; el enrich sanitiza)
    if not r.get("ia_model") and (r.get("ai_opinion") or r.get("ai_resumen") or r.get("ai_fit_reason")):
        sets += ["ai_opinion=?", "ai_resumen=?", "ai_fit_reason=?"]
        params += ["", "", ""]
    if not r.get("modality") and mod:
        sets.append("modality=?"); params.append(mod); ia_fields.append("modality")
    # guard A3: la IA propone salary SOLO si no hay procedencia ya establecida
    sal_ia = _coerce_salario(parsed.get("salario_clp_mensual"))
    # anti-invención: el monto DEBE aparecer en el texto de la oferta; un LLM local
    # rellena con valores plausibles cuando no hay dato (ver salarios/texto.py)
    if sal_ia and "salario_evidencia" in parsed and not str(parsed.get("salario_evidencia") or "").strip():
        sal_ia = 0   # monto sin cita literal = inventado
    if sal_ia and not sueldo_respaldado(sal_ia, r.get("title") or "", r.get("description") or ""):
        log.warning("sueldo IA descartado (no figura en el texto) %s: %s",
                    r.get("group_id"), sal_ia)
        sal_ia = 0
    if not r.get("salary") and not r.get("salary_source") and sal_ia:
        sets.append("salary=?"); params.append(f"CLP {sal_ia}")
        sets.append("salary_source=?"); params.append("ia")
        ia_fields.append("salary")
    if parsed.get("seniority_real") or parsed.get("seniority"):
        sets.append("seniority_real=?"); params.append(parsed.get("seniority_real") or parsed.get("seniority"))
        ia_fields.append("seniority")
    for field in ("resumen", "fit_reason", "ingles"):
        if parsed.get(field):
            sets.append(f"ai_{field}=?")
            params.append(_clean_text(parsed[field], 300))
            ia_fields.append(field)
    encaje = _clean_text(parsed.get("encaje"), 10, lower=True)
    if encaje in ("alto", "medio", "bajo", "ninguno"):
        sets.append("ai_encaje=?")
        params.append(encaje)
        ia_fields.append("encaje")
    if parsed.get("opinion"):
        sets.append("ai_opinion=?")
        params.append(_clean_text(parsed["opinion"], 300))
        ia_fields.append("opinion")
    if parsed.get("rol_categoria"):
        rol = _clean_rol(parsed["rol_categoria"])
        if rol:
            sets.append("rol_categoria=?")
            params.append(rol)
            ia_fields.append("rol_categoria")
    # techs de la IA: SIEMPRE se regeneran (decisión usuario 2026-09-05) — si la
    # IA detecta [] limpia la columna, no preserva lo existente (una run anterior
    # pudo detectar techs que ya no aplican o alucinadas).
    if "techs" in parsed and isinstance(parsed["techs"], list):
        techs_limpio = []
        for t in _val.limpiar_techs(parsed["techs"], texto_of, _ALIAS_POR_ABBR)[:8]:
            t = _clean_tech(t)
            if not t:
                continue
            t = _TECH_ABBR.get(_norm(t), t[:20])
            techs_limpio.append(t)
        sets.append("techs=?")
        params.append(";".join(techs_limpio))
        ia_fields.append("techs")
    # Guard anti-alucinación (spec-techs-dev-gate §2.2, P1-1): DESPUÉS del REFRESCA
    # — si la IA clasifica el rol como no-software, NO puede haber techs (contradicción).
    # En SQLite gana la ÚLTIMA asignación del SET, así que este append pisa la lista
    # alucinada. No agrega techs a ia_fields (la IA no escribió un valor válido).
    rol_ia = _clean_rol(parsed.get("rol_categoria"))
    if rol_ia in _NONDEV_CATEGORIES:
        sets.append("techs=?")
        params.append("")
    if parsed.get("idiomas") and isinstance(parsed["idiomas"], list) and parsed["idiomas"]:
        idiomas_limpio = [
            {"idioma": str(i.get("idioma", ""))[:20].lower(),
             "nivel": str(i.get("nivel", ""))[:20].lower(),
             "excluyente": bool(i.get("excluyente"))}
            for i in parsed["idiomas"] if isinstance(i, dict) and i.get("idioma")
        ]
        if idiomas_limpio:
            sets.append("ai_idiomas=?")
            params.append(json.dumps(idiomas_limpio, ensure_ascii=False)[:400])
            ia_fields.append("idiomas")
    parsed["red_flags"] = _val.limpiar_flags(parsed.get("red_flags") or [])
    parsed["green_flags"] = _val.limpiar_flags(parsed.get("green_flags") or [])
    parsed["benefits"] = _val.quitar_duplicados(_val.limpiar_flags(parsed.get("benefits") or []),
                                                parsed["green_flags"])
    for field in ("red_flags", "green_flags", "benefits"):
        if parsed.get(field):
            limpio = [_clean_text(x, 120) for x in parsed[field] if _clean_text(x, 120)]
            if limpio:
                sets.append(f"ai_{field}=?")
                params.append(json.dumps(limpio, ensure_ascii=False))
                ia_fields.append(field)
    if not sets:
        return False
    sets.append("ia_model=?"); params.append(model or cfg.ia.etiqueta_modelo)
    sets.append("ia_fields=?"); params.append(",".join(ia_fields))
    if ctx_version:
        sets.append("ctx_version=?"); params.append(ctx_version)
    params.append(r["group_id"])
    conn.execute(f"UPDATE ofertas SET {', '.join(sets)} WHERE group_id=?", params)
    return True


def run_ia_batch(conn, cfg: Config, profile_desc: str, max_n: int | None = None,
                 groups: list[str] | None = None, progress=None,
                 stop_event=None, all_pending: bool = False) -> int:
    """Anillo C: IA para los que A+B no resolvieron. 1x/día (o grupos específicos).

    all_pending=True → TODAS las activas sin IA con descripción (enrich_all —
    incluye las completas, no solo la cola C9).

    groups: si se pasa, procesa SOLO esos group_id (ofertas recién indexadas),
    sin exigir descripción larga — la IA trabaja con lo que haya.
    progress: callback opcional (done, total, título) para reportar avance.
    """
    if not cfg.ia.enabled:
        return 0
    mercado = compute_market_context(conn)
    import hashlib
    ctx_version = "ctx-" + hashlib.sha256(mercado.encode()).hexdigest()[:8]
    if groups:
        qs = ",".join("?" * len(groups))
        rows = conn.execute(
            f"SELECT group_id, title, company, location, description, modality, salary, "
            f"salary_raw, salary_status, salary_note, techs FROM ofertas "
            f"WHERE active=1 AND group_id IN ({qs})", list(groups)).fetchall()
    elif all_pending:
        # enrich_all: TODAS las activas sin IA con descripción (incluye completas)
        rows = conn.execute(
            "SELECT group_id, title, company, location, description, modality, salary, "
            "salary_raw, salary_status, salary_note, techs FROM ofertas "
            "WHERE active=1 AND ia_model='' AND "
            "length(description)>=200 "
            "ORDER BY score DESC").fetchall()
    else:
        # C9 (v4.1) ampliado: cola relajada — la IA puede trabajar con lo que haya
        # (desc corta OK si la fuente ya dejó algo); solo excluye desc vacía total.
        # Salarios implausible/suspect SIEMPRE califican (auto-curativo — el árbitro
        # intenta corregir con la ficha y la IA comenta la anomalía).
        # C9 extendido (spec-techs-dev-gate §2.5, P1-6): opinions "sin salario" con
        # salary presente también califican (salario llegó después de la IA).
        rows = conn.execute(
            "SELECT group_id, title, company, location, description, modality, salary, "
            "salary_raw, salary_status, salary_note, techs FROM ofertas "
            "WHERE active=1 AND ia_model='' AND length(description)>=200 AND "
            "(modality='' OR salary='' OR description IS NULL OR "
            "salary_status IN ('implausible','suspect') OR "
            "(salary != '' AND (ai_opinion LIKE '%sin salario%' OR ai_opinion LIKE '%sin sueldo%' "
            "OR ai_opinion LIKE '%no declara%' OR ai_opinion LIKE '%carece de datos monetarios%'))) "
            "ORDER BY score DESC").fetchall()   # primero las de mejor score (las visibles)
    # max_n=None con groups = TODAS las ofertas del grupo (sin tope de batch);
    # all_pending=True = TODAS las pendientes (enrich_all procesa todo, no 40);
    # sin groups/all_pending, el default sigue siendo cfg.ia.batch_size (batch nocturno controlado)
    limit = max_n if (max_n is not None or groups or all_pending) else cfg.ia.batch_size
    pending = [dict(r) for r in rows][:limit] if limit else [dict(r) for r in rows]
    total = len(pending)
    done = 0
    rate_racha = 0   # OPS-4: circuito nocturno ante tormenta 429/5xx (backoff + corte)
    local = cfg.ia.local_enabled
    N = 1 if local else (cfg.ia.batch_prompt if cfg.ia.batch_prompt > 1 else 1)
    if N > 1:
        # modo lote cloud: antes 100% secuencial (un ia_extract_lote detrás de
        # otro) — ahora respeta IA_CONCURRENCY (mismo patrón que el modo local
        # de abajo): varios lotes en vuelo vía threads SOLO HTTP (P0-3), el
        # MAIN sigue siendo el único que escribe/commitea (patrón conexión única).
        lotes = [pending[i:i + N] for i in range(0, total, N)]
        n_lotes = len(lotes)
        concurrency = max(1, min(cfg.ia.concurrency, n_lotes))

        def _aplicar_resultado_lote(grupo, arr, err):
            nonlocal rate_racha, done
            if arr is None:
                if err == "rate":
                    rate_racha += 1
                    if rate_racha >= 10:
                        return False   # señal: cortar el circuito (breaker)
                    time.sleep(min(60, 5 * rate_racha))
                    return True
                rate_racha = 0
                for r in grupo:   # fallback individual (timeout/other) — §2.5
                    parsed, _ = ia_extract_detail(cfg, r, profile_desc, mercado)
                    if apply_ia_result(conn, cfg, r, parsed, ctx_version=ctx_version):
                        conn.commit()
                        done += 1
                    time.sleep(0.5)
                return True
            rate_racha = 0
            idxs: dict[int, dict] = {}
            for item in arr:
                try:
                    k = int(item.get("idx") or 0)
                except (TypeError, ValueError):
                    continue
                if k not in idxs:
                    idxs[k] = item
            for j, r in enumerate(grupo, 1):
                if j in idxs:
                    ok = apply_ia_result(conn, cfg, r, idxs[j], ctx_version=ctx_version)
                else:
                    parsed, _ = ia_extract_detail(cfg, r, profile_desc, mercado)
                    ok = apply_ia_result(conn, cfg, r, parsed, ctx_version=ctx_version)
                if ok:
                    conn.commit()
                    done += 1
                time.sleep(0.5)
            return True

        if concurrency > 1 and n_lotes > 1:
            from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
            n_vistos = 0
            siguiente = 0
            en_vuelo: dict = {}
            parar = False
            # Ventana deslizante: nunca más de `concurrency` lotes en vuelo. Así el breaker de
            # 429/5xx y /stop frenan de verdad (no hay decenas de llamadas ya lanzadas).
            with ThreadPoolExecutor(max_workers=concurrency) as ex:
                while True:
                    while (not parar and siguiente < n_lotes and len(en_vuelo) < concurrency
                           and not (stop_event is not None and stop_event.is_set())):
                        g = lotes[siguiente]
                        en_vuelo[ex.submit(ia_extract_lote, cfg, g, profile_desc, mercado)] = g
                        siguiente += 1
                    if not en_vuelo:
                        break
                    hechos, _ = wait(list(en_vuelo), return_when=FIRST_COMPLETED)
                    for fut in hechos:
                        grupo = en_vuelo.pop(fut)
                        arr, err = fut.result()
                        n_vistos += 1
                        if not parar and not _aplicar_resultado_lote(grupo, arr, err):
                            log.warning("batch IA nocturno: %d fallos 429/5xx seguidos — circuito cortado, "
                                        "resto queda en cola para el próximo batch", rate_racha)
                            parar = True
                        if progress:
                            try:
                                progress(min(n_vistos * N, total), total, f"lote {n_vistos}/{n_lotes}")
                            except Exception:
                                pass
                    if stop_event is not None and stop_event.is_set():
                        log.warning("batch IA detenido por /stop tras %d/%d lotes", n_vistos, n_lotes)
                        parar = True
        else:
            for i, grupo in enumerate(lotes, 1):
                if stop_event is not None and stop_event.is_set():
                    log.warning("batch IA detenido por /stop tras %d/%d", done, total)
                    break
                arr, err = ia_extract_lote(cfg, grupo, profile_desc, mercado)
                if not _aplicar_resultado_lote(grupo, arr, err):
                    log.warning("batch IA nocturno: %d fallos 429/5xx seguidos — circuito cortado, "
                                "resto queda en cola para el próximo batch", rate_racha)
                    break
                if progress:
                    try:
                        progress(min(i * N, total), total, f"lote {i}/{n_lotes}")
                    except Exception:
                        pass
    else:
        for i in range(0, total, N):
            # /stop: corte limpio ENTRE grupos — lo procesado ya está commiteado
            if stop_event is not None and stop_event.is_set():
                log.warning("batch IA detenido por /stop tras %d/%d", done, total)
                break
            grupo = pending[i:i + N]
            # spec-ia-local: paralelo por oferta (2 tareas/oferta) — usa
            # local_concurrency (decisión #3, speedup 1.54x). Los workers usan
            # ia_extract_local_con_fallback (etiqueta el modelo REAL — IA-1 del
            # PR2) y el MAIN escribe (patrón conexión única).
            max_w = max(1, min(cfg.ia.local_concurrency, len(grupo))) if local else 1
            if local and max_w > 1 and len(grupo) > 1:
                from concurrent.futures import ThreadPoolExecutor, as_completed

                def _work_batch(rr):
                    d, ek, m = ia_extract_local_con_fallback(cfg, rr, profile_desc, mercado)
                    return rr, d, ek, m

                t0g = time.time()
                with ThreadPoolExecutor(max_workers=max_w) as ex:
                    futs = {ex.submit(_work_batch, rr): rr for rr in grupo}
                    results = []
                    for fut in as_completed(futs):
                        if stop_event is not None and stop_event.is_set():
                            for f in futs:
                                f.cancel()
                            break
                        results.append(fut.result())
                # ordenar por group_id original para logs deterministas
                order = {r["group_id"]: idx for idx, r in enumerate(grupo)}
                results.sort(key=lambda x: order.get(x[0]["group_id"], 999))
                for rr, parsed, err_kind, modelo in results:
                    idx = order.get(rr["group_id"], i) + 1
                    log.info("IA %d/%d %s — %s (%.1fs)", idx, total, rr["group_id"][:20],
                             (rr.get("title") or "")[:40], time.time() - t0g)
                    if err_kind == "rate":
                        rate_racha += 1
                        if rate_racha >= 10:
                            log.warning("batch IA nocturno: %d fallos 429/5xx seguidos — circuito cortado, "
                                        "resto queda en cola para el próximo batch", rate_racha)
                            return done
                        time.sleep(min(60, 5 * rate_racha))
                        continue
                    rate_racha = 0
                    if progress:
                        try:
                            progress(idx, total, rr.get("title") or "")
                        except Exception:
                            pass
                    if apply_ia_result(conn, cfg, rr, parsed, ctx_version=ctx_version, model=modelo):
                        conn.commit()
                        done += 1
                    time.sleep(0.5)
            else:
                for r in grupo:
                    t0 = time.time()
                    modelo = None
                    if local:
                        # spec-ia-local: 2 tareas con fallback cloud por oferta
                        parsed, err_kind, modelo = ia_extract_local_con_fallback(
                            cfg, r, profile_desc, mercado)
                    else:
                        parsed, err_kind = ia_extract_detail(cfg, r, profile_desc, mercado)
                    log.info("IA %d/%d %s — %s (%.1fs)", i + 1, total, r["group_id"][:20],
                             (r.get("title") or "")[:40], time.time() - t0)
                    if err_kind == "rate":
                        rate_racha += 1
                        if rate_racha >= 10:
                            log.warning("batch IA nocturno: %d fallos 429/5xx seguidos — circuito cortado, "
                                        "resto queda en cola para el próximo batch", rate_racha)
                            return done
                        time.sleep(min(60, 5 * rate_racha))
                        continue
                    rate_racha = 0
                    if progress:
                        try:
                            progress(i + 1, total, r.get("title") or "")
                        except Exception:
                            pass
                    if apply_ia_result(conn, cfg, r, parsed, ctx_version=ctx_version, model=modelo):
                        conn.commit()
                        done += 1
                    time.sleep(0.5)
    conn.commit()
    return done