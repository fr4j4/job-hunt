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
