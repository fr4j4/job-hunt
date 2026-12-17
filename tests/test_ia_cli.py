"""Backend alterno IA por CLI (claude_cli / antigravity_cli): subprocess mockeado."""
from __future__ import annotations

import json
import subprocess

import requests

from jobhunt.ia import client as C
from jobhunt.ia.client import CliClient, CloudClient, nube_client


def _cfg(backend="claude_cli", key="", fallback=True):
    from jobhunt.config import load_config
    c = load_config()
    c.ia.backend = backend
    c.ia.api_key = key
    c.ia.cli_retries = 1
    c.ia.cli_bin = "fakeclaude"
    c.ia.cli_fallback_api = fallback
    c.ia.cli_model = ""
    c.ia.base_cli_model = ""
    return c


class _P:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def _patch(monkeypatch, fn):
    monkeypatch.setattr(C.shutil, "which", lambda b: "/usr/bin/" + b)
    monkeypatch.setattr(C.time, "sleep", lambda s: None)
    monkeypatch.setattr(C.subprocess, "run", fn)


def _env(**kw):
    return json.dumps({"type": "result", "is_error": False, **kw})


def test_factory_elige_backend():
    assert isinstance(nube_client(_cfg("claude_cli")), CliClient)
    assert isinstance(nube_client(_cfg("api", key="k")), CloudClient)


def test_listo_sin_api_key_con_cli():
    assert _cfg("claude_cli").ia.listo is True
    assert _cfg("api").ia.listo is False


def test_resultado_json_y_comando(monkeypatch):
    visto = {}

    def run(cmd, **kw):
        visto.update(cmd=cmd, kw=kw)
        return _P(0, _env(result='```json\n{"opinion": "ok"}\n```'))

    _patch(monkeypatch, run)
    d, err = CliClient(_cfg()).chat_json(
        [{"role": "system", "content": "SYS"}, {"role": "user", "content": "hola"}])
    assert (d, err) == ({"opinion": "ok"}, "")
    cmd = visto["cmd"]
    assert cmd[0].endswith("fakeclaude") and cmd[1] == "-p" and "--system-prompt" in cmd
    assert cmd[cmd.index("--system-prompt") + 1] == "SYS"
    assert cmd[cmd.index("--tools") + 1] == ""          # sin herramientas
    assert visto["kw"]["input"] == "hola"               # prompt por stdin
    assert visto["kw"]["timeout"] == 300


def test_json_schema_y_structured_output(monkeypatch):
    schema = {"type": "object", "properties": {"a": {"type": "integer"}}}
    visto = {}

    def run(cmd, **kw):
        visto["cmd"] = cmd
        return _P(0, _env(result="", structured_output={"a": 1}))

    _patch(monkeypatch, run)
    rf = {"type": "json_schema", "json_schema": {"name": "x", "schema": schema}}
    d, err = CliClient(_cfg()).chat_json([{"role": "user", "content": "x"}], response_format=rf)
    assert (d, err) == ({"a": 1}, "")
    assert json.loads(visto["cmd"][visto["cmd"].index("--json-schema") + 1]) == schema


def test_timeout_reintenta_y_clasifica(monkeypatch):
    n = {"c": 0}

    def run(cmd, **kw):
        n["c"] += 1
        raise subprocess.TimeoutExpired(cmd, 1)

    _patch(monkeypatch, run)
    assert CliClient(_cfg()).chat_json([{"role": "user", "content": "x"}]) == (None, "timeout")
    assert n["c"] == 2


def test_rate_limit_en_stderr(monkeypatch):
    _patch(monkeypatch, lambda *a, **k: _P(1, "", "Claude usage limit reached"))
    assert CliClient(_cfg()).chat_json([{"role": "user", "content": "x"}]) == (None, "rate")


def test_is_error_del_envelope(monkeypatch):
    _patch(monkeypatch, lambda *a, **k: _P(0, _env(is_error=True, result="boom")))
    assert CliClient(_cfg()).chat_json([{"role": "user", "content": "x"}]) == (None, "other")


def test_basura_no_lanza(monkeypatch):
    _patch(monkeypatch, lambda *a, **k: _P(0, _env(result="no es json")))
    assert CliClient(_cfg()).chat_json([{"role": "user", "content": "x"}]) == (None, "other")
    _patch(monkeypatch, lambda *a, **k: _P(0, "ni envelope"))
    assert CliClient(_cfg()).chat_json([{"role": "user", "content": "x"}]) == (None, "other")


def test_binario_inexistente_sin_reintentos(monkeypatch):
    monkeypatch.setattr(C.shutil, "which", lambda b: None)
    monkeypatch.setattr(C.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    assert CliClient(_cfg()).chat_json([{"role": "user", "content": "x"}]) == (None, "other")


def test_fallback_a_api_si_hay_key(monkeypatch):
    _patch(monkeypatch, lambda *a, **k: _P(1, "", "fallo"))
    payload = {"choices": [{"message": {"content": '{"via": "api"}'}}]}

    class R:
        status_code = 200
        text = ""
        def json(self): return payload

    monkeypatch.setattr(requests, "post", lambda *a, **k: R())
    d, err = CliClient(_cfg(key="k")).chat_json([{"role": "user", "content": "x"}])
    assert (d, err) == ({"via": "api"}, "")


def test_sin_fallback_si_desactivado(monkeypatch):
    _patch(monkeypatch, lambda *a, **k: _P(1, "", "fallo"))
    monkeypatch.setattr(requests, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    d, err = CliClient(_cfg(key="k", fallback=False)).chat_json([{"role": "user", "content": "x"}])
    assert (d, err) == (None, "other")


# ---- antigravity (agy) ----
def _agy(**kw):
    c = _cfg("antigravity_cli")
    c.ia.cli_bin = "fakeagy"
    return c


def test_agy_comando_y_respuesta(monkeypatch):
    visto = {}

    def run(cmd, **kw):
        visto.update(cmd=cmd, kw=kw)
        return _P(0, json.dumps({"status": "SUCCESS", "response": '{"ok": true}\n'}))

    _patch(monkeypatch, run)
    d, err = CliClient(_agy()).chat_json(
        [{"role": "system", "content": "SYS"}, {"role": "user", "content": "hola"}])
    assert (d, err) == ({"ok": True}, "")
    cmd = visto["cmd"]
    assert cmd[0].endswith("fakeagy") and cmd[1:3] == ["--output-format", "json"]
    assert cmd[-1] == "-p=SYS\n\nhola"           # `-p=` pegado, system antepuesto
    assert visto["kw"]["input"] is None


def test_agy_status_error(monkeypatch):
    _patch(monkeypatch, lambda *a, **k: _P(0, json.dumps({"status": "ERROR", "response": "quota exceeded"})))
    assert CliClient(_agy()).chat_json([{"role": "user", "content": "x"}]) == (None, "rate")


def test_agy_prompt_demasiado_largo(monkeypatch):
    monkeypatch.setattr(C.shutil, "which", lambda b: "/x/" + b)
    monkeypatch.setattr(C.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    assert CliClient(_agy()).chat_json([{"role": "user", "content": "a" * 130_000}]) == (None, "other")


def test_resolver_bin_cae_a_local_bin(monkeypatch):
    monkeypatch.setattr(C.shutil, "which", lambda b: None)
    assert C._resolver_bin("agy").endswith("/.local/bin/agy")
    assert C._resolver_bin("/opt/x/claude") == "/opt/x/claude"


def test_bin_prioridad_especifico_sobre_generico_sobre_default(monkeypatch):
    monkeypatch.setattr(C.shutil, "which", lambda b: "/usr/bin/" + b)
    c = _cfg("claude_cli")
    c.ia.cli_bin = "/otro/generico"
    c.ia.claude_bin = "/cuenta2/claude"
    assert CliClient(c).bin == "/cuenta2/claude"
    c.ia.claude_bin = ""
    assert CliClient(c).bin == "/otro/generico"
    c.ia.cli_bin = ""
    assert CliClient(c).bin == "/usr/bin/claude"
    a = _cfg("antigravity_cli")
    a.ia.cli_bin = ""
    a.ia.agy_bin = "/cuenta2/agy"
    assert CliClient(a).bin == "/cuenta2/agy"
    a.ia.agy_bin = ""
    assert CliClient(a).bin == "/usr/bin/agy"


# ---- modelo ----
def test_model_se_pasa_a_ambas_clis(monkeypatch):
    visto = []

    def run(cmd, **kw):
        visto.append(cmd)
        if "--output-format" in cmd and cmd[0].endswith("fakeagy"):
            return _P(0, json.dumps({"status": "SUCCESS", "response": "{}"}))
        return _P(0, _env(result="{}"))

    _patch(monkeypatch, run)
    c = _cfg("claude_cli"); c.ia.cli_model = "claude-sonnet-5-5"
    CliClient(c).chat_json([{"role": "user", "content": "x"}])
    assert visto[-1][visto[-1].index("--model") + 1] == "claude-sonnet-5-5"
    a = _agy(); a.ia.cli_model = "gemini-4-neon-high"
    CliClient(a).chat_json([{"role": "user", "content": "x"}])
    assert visto[-1][visto[-1].index("--model") + 1] == "gemini-4-neon-high"
    c2 = _cfg("claude_cli")      # sin modelo → no manda --model (default de la CLI)
    CliClient(c2).chat_json([{"role": "user", "content": "x"}])
    assert "--model" not in visto[-1]


def test_etiqueta_modelo_dice_la_verdad(monkeypatch):
    assert _cfg("api").ia.etiqueta_modelo == _cfg("api").ia.model
    c = _cfg("claude_cli")
    assert c.ia.etiqueta_modelo == "claude_cli:default"
    c.ia.cli_model = "x"
    assert c.ia.etiqueta_modelo == "claude_cli:x"
    # sin IA_CLI_MODEL, claude informa el modelo real en modelUsage
    _patch(monkeypatch, lambda *a, **k: _P(0, _env(result="{}", modelUsage={"claude-haiku-5-5": {}})))
    cli = CliClient(_cfg("claude_cli"))
    cli.chat_json([{"role": "user", "content": "x"}])
    assert cli.modelo_real == "claude_cli:claude-haiku-5-5"
    # fallback a la API → la etiqueta es la del modelo API
    _patch(monkeypatch, lambda *a, **k: _P(1, "", "fallo"))
    payload = {"choices": [{"message": {"content": "{}"}}]}

    class R:
        status_code = 200; text = ""
        def json(self): return payload

    monkeypatch.setattr(requests, "post", lambda *a, **k: R())
    c3 = _cfg("claude_cli", key="k")
    cli = CliClient(c3)
    cli.chat_json([{"role": "user", "content": "x"}])
    assert cli.modelo_real == c3.ia.model


def test_lote_etiqueta_ia_model(monkeypatch):
    from jobhunt import enrich
    _patch(monkeypatch, lambda *a, **k: _P(0, _env(
        result=json.dumps({"ofertas": [{"idx": 0}]}), modelUsage={"claude-haiku-5-5": {}})))
    arr, err = enrich.ia_extract_lote(_cfg("claude_cli"), [{"title": "t", "description": "d"}], "perfil")
    assert err == "" and arr[0]["_ia_model"] == "claude_cli:claude-haiku-5-5"


# ---- defaults, esfuerzo y modo liviano ----
def test_defaults_por_backend(monkeypatch):
    from jobhunt.config import load_config
    for k in ("IA_CLI_MODEL", "IA_CLI_EFFORT", "IA_CLI_LEAN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("IA_BACKEND", "claude_cli")
    c = load_config()
    assert (c.ia.cli_model, c.ia.cli_effort, c.ia.cli_lean) == ("claude-haiku-5-5", "medium", True)
    assert c.ia.etiqueta_modelo == "claude_cli:claude-haiku-5-5"
    monkeypatch.setenv("IA_BACKEND", "antigravity_cli")
    assert load_config().ia.cli_model == "gemini-4-neon-medium"
    monkeypatch.setenv("IA_CLI_MODEL", "gemini-4-neon-low")
    assert load_config().ia.cli_model == "gemini-4-neon-low"


def test_claude_effort_y_lean(monkeypatch):
    visto = {}
    _patch(monkeypatch, lambda cmd, **kw: visto.setdefault("cmd", cmd) and _P(0, _env(result="{}")))
    c = _cfg("claude_cli"); c.ia.cli_effort = "medium"; c.ia.cli_lean = True
    CliClient(c).chat_json([{"role": "user", "content": "x"}])
    cmd = visto["cmd"]
    assert cmd[cmd.index("--effort") + 1] == "medium"
    assert cmd[cmd.index("--setting-sources") + 1] == "" and "--disable-slash-commands" in cmd
    visto.clear()
    c.ia.cli_lean = False; c.ia.cli_effort = ""
    CliClient(c).chat_json([{"role": "user", "content": "x"}])
    assert not {"--effort", "--setting-sources", "--disable-slash-commands"} & set(visto["cmd"])


def test_agy_nunca_pasa_effort(monkeypatch):
    visto = {}
    _patch(monkeypatch, lambda cmd, **kw: visto.setdefault("cmd", cmd) and
           _P(0, json.dumps({"status": "SUCCESS", "response": "{}"})))
    a = _agy(); a.ia.cli_effort = "high"; a.ia.cli_model = "gemini-4-neon-medium"
    CliClient(a).chat_json([{"role": "user", "content": "x"}])
    assert "--effort" not in visto["cmd"]      # conflicta con el sufijo del ID
