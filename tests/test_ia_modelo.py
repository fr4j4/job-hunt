"""/modelo: selector de modelo persistente (backend CLI/API) y su comando de Telegram."""
from __future__ import annotations

import json

from jobhunt import bot
from jobhunt.ia import modelo as M

AGY_OUT = ("Fetching available models...\n"
           "gemini-4-neon-high\tGemini 4 Neon (High)\n"
           "claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)\n"
           "claude-sonnet-5-5-medium\tduplicado\n")


def _cfg(tmp_path, backend="claude_cli"):
    from jobhunt.config import load_config
    c = load_config()
    c.data_dir = tmp_path
    c.ia.backend = backend
    c.ia.cli_model = c.ia.base_cli_model = ""
    c.ia.modelos_extra = ()
    c.telegram.allowed_chats = (111,)
    c.telegram.chat_id = ""
    c.channel.chat_id = ""
    M._CACHE.clear()
    return c


def test_parsear_agy_models():
    assert M.parsear_agy_models(AGY_OUT) == ["gemini-4-neon-high", "claude-sonnet-5-5-medium"]


def test_guardar_persiste_y_actualiza_etiqueta(tmp_path):
    c = _cfg(tmp_path)
    M.guardar(c, "claude-sonnet-5-5")
    assert c.ia.cli_model == "claude-sonnet-5-5"
    assert c.ia.etiqueta_modelo == "claude_cli:claude-sonnet-5-5"     # ia_model coherente
    assert json.loads((tmp_path / "ia_modelo.json").read_text()) == {"claude_cli": "claude-sonnet-5-5"}
    c2 = _cfg(tmp_path)                    # "reinicio": config nueva + override del archivo
    M.aplicar_override(c2)
    assert c2.ia.cli_model == "claude-sonnet-5-5"
    M.guardar(c2, None)                    # restablecer
    assert c2.ia.cli_model == "" and json.loads((tmp_path / "ia_modelo.json").read_text()) == {}


def test_override_por_backend_y_api(tmp_path):
    c = _cfg(tmp_path, "api")
    c.ia.model = c.ia.base_model = "m-env"
    M.guardar(c, "otro")
    assert c.ia.model == "otro" and c.ia.etiqueta_modelo == "otro"
    c.ia.backend = "claude_cli"            # la elección de api no afecta a claude_cli
    M.aplicar_override(c)
    assert c.ia.cli_model == ""


def test_lista_agy_en_vivo_con_cache_y_fallback(tmp_path, monkeypatch):
    c = _cfg(tmp_path, "antigravity_cli")
    n = {"c": 0}

    class P:
        stdout = AGY_OUT

    def run(*a, **k):
        n["c"] += 1
        return P()

    monkeypatch.setattr(M.subprocess, "run", run)
    assert M.modelos_disponibles(c) == (["gemini-4-neon-high", "claude-sonnet-5-5-medium"], "agy models")
    M.modelos_disponibles(c)
    assert n["c"] == 1                      # caché
    M._CACHE.clear()
    monkeypatch.setattr(M.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    assert M.modelos_disponibles(c) == ([], "sin lista")     # nada inventado
    c.ia.modelos_extra = ("a", "b")
    assert M.modelos_disponibles(c) == (["a", "b"], "IA_CLI_MODELS")


def test_lista_claude_fija_o_configurada(tmp_path):
    c = _cfg(tmp_path)
    assert M.modelos_disponibles(c) == (list(M.CLAUDE_MODELOS), "lista fija de claude")
    c.ia.modelos_extra = ("sonnet",)
    assert M.modelos_disponibles(c)[0] == ["sonnet"]


# ---- Telegram ----
def _tg(monkeypatch):
    llamadas = []
    monkeypatch.setattr(bot, "_tg_api", lambda cfg, m, p=None: llamadas.append((m, p)) or {"ok": True})
    return llamadas


def test_comando_modelo_muestra_botones(tmp_path, monkeypatch):
    c = _cfg(tmp_path)
    llam = _tg(monkeypatch)
    bot._handle_command(c, {"chat": {"id": 111}, "text": "/modelo"}, {})
    m, p = llam[0]
    assert m == "sendMessage" and "claude_cli" in p["text"]
    kb = json.loads(p["reply_markup"])["inline_keyboard"]
    datos = [b["callback_data"] for r in kb for b in r]
    assert "mdl:s:claude-sonnet-5-5" in datos and "mdl:r" in datos


def test_comando_modelo_rechaza_chat_no_autorizado(tmp_path, monkeypatch):
    c = _cfg(tmp_path)
    llam = _tg(monkeypatch)
    bot._handle_command(c, {"chat": {"id": 999}, "text": "/modelo"}, {})
    assert llam == []


def test_callback_elige_y_valida(tmp_path, monkeypatch):
    c = _cfg(tmp_path)
    llam = _tg(monkeypatch)
    q = lambda d, chat=111: {"id": "q", "data": d, "message": {"chat": {"id": chat}, "message_id": 5}}
    bot.handle_modelo_callback(c, q("mdl:s:claude-opus-5-5"))
    assert c.ia.cli_model == "claude-opus-5-5"
    assert [m for m, _ in llam] == ["editMessageText", "answerCallbackQuery"]
    bot.handle_modelo_callback(c, q("mdl:s:modelo-inventado"))        # fuera de la lista
    assert c.ia.cli_model == "claude-opus-5-5"
    bot.handle_modelo_callback(c, q("mdl:s:claude-haiku-5-5", chat=999))   # chat ajeno
    assert c.ia.cli_model == "claude-opus-5-5"
    bot.handle_modelo_callback(c, q("mdl:r"))
    assert c.ia.cli_model == ""
