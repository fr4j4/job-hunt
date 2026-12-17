"""Cliente HTTP JSON de la IA (cloud y local).

Encapsula el requests.post + retries + clasificación de err_kind que estaba
duplicada en enrich._llm_local / ia_extract_detail / ia_extract_lote.
err_kind: '' ok · 'rate' 429/5xx · 'timeout' · 'other'.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time

import requests

from ..config import Config
from ..logging_setup import get_logger

log = get_logger(__name__)

_VALLA = re.compile(r"^\s*```[\w-]*[ \t]*\n?(.*?)\n?[ \t]*```\s*$", re.S)


def es_anthropic(base_url: str) -> bool:
    return "anthropic.com" in (base_url or "")


def ajustar_temperature(body: dict, base_url: str) -> dict:
    """Los modelos nuevos de Claude responden HTTP 400 si el body trae `temperature`
    (\"temperature is deprecated for this model\"): se quita solo para api.anthropic.com;
    el resto de proveedores conserva el valor que pidió el llamador."""
    if es_anthropic(base_url):
        body.pop("temperature", None)
    return body


def parse_json_content(text):
    """json.loads tolerante al formato de Claude. Si `text` ya es JSON válido devuelve
    exactamente lo mismo que json.loads (los proveedores que ya funcionaban no cambian).
    Solo si falla intenta: (1) quitar una valla ```json … ``` y (2) tomar el primer
    objeto/arreglo JSON del texto (prosa antes o después). Si nada sirve, relanza el
    error original, así 'vacío' o 'basura' siguen fallando como antes."""
    try:
        return json.loads(text)
    except json.JSONDecodeError as primero:
        m = _VALLA.match(text)
        candidato = m.group(1) if m else text
        try:
            return json.loads(candidato)
        except json.JSONDecodeError:
            pass
        dec = json.JSONDecoder()
        for i, ch in enumerate(candidato):
            if ch in "{[":
                try:
                    obj, _ = dec.raw_decode(candidato, i)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, (dict, list)):
                    return obj
        raise primero


class IAClient:
    """Base: no se instancia sola (usa CloudClient/LocalClient)."""

    refused_inmediato = False   # LocalClient: connection refused → fallback sin retries

    def __init__(self, cfg: Config, tag: str):
        self.cfg = cfg
        self.tag = tag

    def _extra_body(self) -> dict:
        return {}

    def chat_json(self, messages: list[dict], response_format: dict | None = None,
                  model: str | None = None,
                  extra: dict | None = None) -> tuple[dict | list | None, str]:
        """POST /chat/completions y json.loads del content. Nunca lanza."""
        body: dict = {"model": model or self.model, "messages": messages, "temperature": 0}
        if response_format:
            body["response_format"] = response_format
        body.update(self._extra_body())
        if extra:
            body.update(extra)
        ajustar_temperature(body, self.base_url)   # incluye el `temperature` que pase `extra`
        for attempt in range(self.retries + 1):
            try:
                req = requests.post(f"{self.base_url}/chat/completions",
                                    json=body, timeout=self.timeout, headers=self.headers)
                if req.status_code >= 400:
                    kind = "rate" if (req.status_code == 429 or req.status_code >= 500) else "other"
                    if attempt == self.retries:
                        log.warning("%s HTTP %d: %s", self.tag, req.status_code, req.text[:120])
                        return None, kind
                    time.sleep(2)
                    continue
                d = req.json()
                return parse_json_content(d["choices"][0]["message"]["content"]), ""
            except Exception as e:
                # orden = el de los 3 call sites originales: local corta en refused;
                # cloud clasifica ConnectTimeout (subclase de ambas) como timeout.
                if self.refused_inmediato and isinstance(e, requests.exceptions.ConnectionError):
                    log.warning("%s connection refused (fallback inmediato)", self.tag)
                    return None, "other"
                timeout = isinstance(e, requests.exceptions.Timeout)
                if attempt == self.retries:
                    if timeout:
                        log.warning("%s timeout", self.tag)
                        return None, "timeout"
                    log.warning("%s falló: %s", self.tag, e)
                    return None, "other"
                time.sleep(2)
        return None, "other"


class CloudClient(IAClient):
    def __init__(self, cfg: Config, tag: str = "IA"):
        super().__init__(cfg, tag)
        self.base_url = cfg.ia.base_url
        self.timeout = cfg.ia.timeout
        self.retries = cfg.ia.retries
        self.model = cfg.ia.model
        self.headers = {"Authorization": f"Bearer {cfg.ia.api_key}",
                        "Content-Type": "application/json"}

    def _extra_body(self) -> dict:
        # knob opcional (default: off — flash ya responde rápido)
        return {"reasoning_effort": self.cfg.ia.reasoning_effort} if self.cfg.ia.reasoning_effort else {}


class LocalClient(IAClient):
    refused_inmediato = True

    def __init__(self, cfg: Config, tag: str = "IA local"):
        super().__init__(cfg, tag)
        self.base_url = cfg.ia.local_base_url
        self.timeout = cfg.ia.local_timeout
        self.retries = cfg.ia.local_retries
        self.model = cfg.ia.local_model
        self.headers = {"Authorization": "Bearer local", "Content-Type": "application/json"}

    def _extra_body(self) -> dict:
        # Qwen3 con thinking consume tokens en reasoning y devuelve content vacío
        # (JSON fail). Ollama respeta "think" top-level; llama.cpp respeta
        # chat_template_kwargs.enable_thinking. Mandar ambos es seguro: cada
        # backend ignora el que no conoce (verificado empíricamente, ninguno da 400).
        return {"think": False, "chat_template_kwargs": {"enable_thinking": False}}


# ---------------------------------------------------------------------------
# Backend alterno: CLI instalada (IA_BACKEND=claude_cli | antigravity_cli).
# Mismo contrato que IAClient.chat_json → (dict|list|None, err_kind); nunca lanza.
# ---------------------------------------------------------------------------

_RATE_PAT = re.compile(r"rate.?limit|429|overloaded|usage limit|quota|too many requests|529", re.I)
_BIN_DEFAULT = {"claude_cli": "claude", "antigravity_cli": "agy"}   # la CLI de Antigravity es `agy`
_ARG_MAX_STR = 120_000   # Linux limita cada argumento a 128 KiB; agy recibe el prompt como `-p=…`


def _resolver_bin(nombre: str) -> str:
    """PATH, y si no está (servicio systemd --user sin ~/.local/bin) ~/.local/bin/<nombre>."""
    if os.path.isabs(nombre) or os.sep in nombre:
        return nombre
    return shutil.which(nombre) or os.path.join(os.path.expanduser("~/.local/bin"), nombre)


def _flatten(messages: list[dict]) -> tuple[str, str]:
    """(system, user): los mensajes system van aparte; el resto se concatena en orden."""
    sys_parts, user_parts = [], []
    for m in messages or []:
        c = m.get("content") or ""
        if m.get("role") == "system":
            sys_parts.append(c)
        else:
            user_parts.append(c)
    return "\n\n".join(sys_parts), "\n\n".join(user_parts)


def _schema_de(response_format: dict | None) -> dict | None:
    if response_format and response_format.get("type") == "json_schema":
        return (response_format.get("json_schema") or {}).get("schema")
    return None


class CliClient(IAClient):
    """Ejecuta la CLI de Claude/Antigravity en modo no interactivo (sin API key HTTP).

    El prompt viaja por stdin (sin límite de argv); se corre en un directorio temporal
    para que la CLI no cargue el CLAUDE.md/contexto del repo. La salida pasa por el mismo
    parse_json_content que la API, así que el contrato (JSON → schemas/validar) no cambia.
    """

    def __init__(self, cfg: Config, tag: str = "IA cli"):
        super().__init__(cfg, tag)
        self.flavor = cfg.ia.backend
        self.timeout = cfg.ia.cli_timeout
        self.retries = cfg.ia.cli_retries
        self.model = cfg.ia.cli_model
        propio = cfg.ia.claude_bin if self.flavor == "claude_cli" else cfg.ia.agy_bin
        # prioridad: IA_CLAUDE_BIN / IA_AGY_BIN > IA_CLI_BIN > default (PATH, luego ~/.local/bin)
        self.bin = _resolver_bin(propio or cfg.ia.cli_bin or _BIN_DEFAULT.get(self.flavor, ""))
        self.base_url = ""
        self.modelo_real = cfg.ia.etiqueta_modelo   # qué modelo produjo la última respuesta

    # -- construcción del comando ------------------------------------------------
    def _build_cmd(self, system: str, schema: dict | None, model: str | None,
                   user: str = "") -> list[str]:
        extra = shlex.split(self.cfg.ia.cli_extra_args) if self.cfg.ia.cli_extra_args else []
        if self.flavor == "claude_cli":
            cmd = [self.bin, "-p", "--output-format", "json", "--tools", "",
                   "--no-session-persistence"]
            if model or self.model:
                cmd += ["--model", model or self.model]
            if self.cfg.ia.cli_effort:
                cmd += ["--effort", self.cfg.ia.cli_effort]
            if self.cfg.ia.cli_lean:
                # sin settings/skills/MCP/CLAUDE.md de la cuenta: medido en kali 385k → 0 tokens
                # de cache por llamada (US$0.385 → US$0.00004 con haiku)
                cmd += ["--setting-sources", "", "--disable-slash-commands"]
            if system:
                cmd += ["--system-prompt", system]
            if schema:
                cmd += ["--json-schema", json.dumps(schema, ensure_ascii=False)]
            return cmd + extra
        if self.flavor == "antigravity_cli":
            # agy no lee stdin ni tiene --system-prompt: el prompt va pegado con `=`
            # (`-p=PROMPT`; `-p PROMPT` falla) y el system se antepone al texto.
            prompt = f"{system}\n\n{user}" if system else user
            if len(prompt.encode("utf-8")) > _ARG_MAX_STR:
                raise ValueError("prompt demasiado largo para agy (límite de argv)")
            # agy: el razonamiento va en el ID del modelo (-low/-medium/-high); `--effort` NO se
            # pasa porque entra en conflicto con el sufijo (verificado: "conflicts with --effort").
            cmd = [self.bin, "--output-format", "json"]
            if model or self.model:
                cmd += ["--model", model or self.model]
            if schema:
                cmd += ["--json-schema", json.dumps(schema, ensure_ascii=False)]
            return cmd + extra + [f"-p={prompt}"]
        raise ValueError(f"backend CLI no soportado: {self.flavor}")

    def _extraer(self, stdout: str) -> tuple[dict | list | None, str]:
        """stdout de la CLI → (JSON, err_kind)."""
        if self.flavor == "claude_cli":
            try:
                env = json.loads(stdout)
            except json.JSONDecodeError:
                return None, "other"
            if not isinstance(env, dict):
                return None, "other"
            if env.get("is_error"):
                msg = str(env.get("result") or env.get("subtype") or "")
                log.warning("%s la CLI reportó error: %s", self.tag, msg[:160])
                return None, "rate" if _RATE_PAT.search(msg) else "other"
            usados = env.get("modelUsage")
            if isinstance(usados, dict) and usados:
                # la CLI informa el modelo real (también cuando se usó el default de la cuenta)
                self.modelo_real = "claude_cli:" + ",".join(sorted(usados))
            so = env.get("structured_output")
            if isinstance(so, (dict, list)):
                return so, ""
            res = env.get("result")
            if isinstance(res, (dict, list)):
                return res, ""
            return parse_json_content(res or ""), ""
        if self.flavor == "antigravity_cli":
            try:
                env = json.loads(stdout)
            except json.JSONDecodeError:
                return None, "other"
            if not isinstance(env, dict):
                return None, "other"
            if str(env.get("status", "")).upper() != "SUCCESS":
                msg = str(env.get("response") or env.get("status") or "")
                log.warning("%s agy status=%s: %s", self.tag, env.get("status"), msg[:160])
                return None, "rate" if _RATE_PAT.search(msg) else "other"
            res = env.get("response")
            if isinstance(res, (dict, list)):
                return res, ""
            return parse_json_content(res or ""), ""
        return None, "other"

    # -- API pública -------------------------------------------------------------
    def chat_json(self, messages: list[dict], response_format: dict | None = None,
                  model: str | None = None,
                  extra: dict | None = None) -> tuple[dict | list | None, str]:
        """Ejecuta la CLI; `extra` (format/temperature de la API HTTP) no aplica y se ignora."""
        self.modelo_real = (f"{self.flavor}:{model}" if model else self.cfg.ia.etiqueta_modelo)
        data, err = self._run(messages, response_format, model)
        if err and self.cfg.ia.cli_fallback_api and self.cfg.ia.api_key:
            log.warning("%s CLI falló (%s) → fallback a la API HTTP", self.tag, err)
            self.modelo_real = self.cfg.ia.model   # la etiqueta dice la verdad: lo hizo la API
            return CloudClient(self.cfg, tag=self.tag).chat_json(
                messages, response_format=response_format, model=None, extra=extra)
        return data, err

    def _run(self, messages, response_format, model) -> tuple[dict | list | None, str]:
        if not (shutil.which(self.bin) or os.path.isfile(self.bin)):
            log.warning("%s binario no encontrado: %r (IA_CLI_BIN)", self.tag, self.bin)
            return None, "other"
        system, user = _flatten(messages)
        try:
            cmd = self._build_cmd(system, _schema_de(response_format), model, user)
        except ValueError as e:
            log.warning("%s %s", self.tag, e)
            return None, "other"
        for attempt in range(self.retries + 1):
            try:
                proc = subprocess.run(cmd, input=user if self.flavor == "claude_cli" else None,
                                      capture_output=True, text=True,
                                      timeout=self.timeout, cwd=tempfile.gettempdir())
            except subprocess.TimeoutExpired:
                if attempt == self.retries:
                    log.warning("%s timeout (%ss)", self.tag, self.timeout)
                    return None, "timeout"
                continue
            except Exception as e:  # OSError, etc.
                log.warning("%s no se pudo ejecutar la CLI: %s", self.tag, e)
                return None, "other"
            if proc.returncode == 0:
                try:
                    data, err = self._extraer(proc.stdout)
                except Exception as e:      # JSON de contenido inválido
                    log.warning("%s salida no parseable: %s", self.tag, e)
                    data, err = None, "other"
                if not err:
                    return data, ""
            else:
                blob = (proc.stderr or "") + (proc.stdout or "")
                err = "rate" if _RATE_PAT.search(blob) else "other"
                log.warning("%s CLI rc=%s: %s", self.tag, proc.returncode, blob[:160])
            if attempt == self.retries:
                return None, err
            time.sleep(2)
        return None, "other"


def nube_client(cfg: Config, tag: str = "IA") -> IAClient:
    """CloudClient (API HTTP) o CliClient según IA_BACKEND. Punto único de elección."""
    return CliClient(cfg, tag) if cfg.ia.usa_cli else CloudClient(cfg, tag)
