"""Commit por oferta en el lote IA (write lock corto), progreso por oferta y /web que falla rápido."""
from __future__ import annotations

import sqlite3
import time
from queue import Queue

from jobhunt import bot
from jobhunt.app.batch import consume_lote


class _Conn:
    def __init__(self):
        self.commits = 0

    def commit(self):
        self.commits += 1


def _cola(n):
    q = Queue()
    for i in range(n):
        q.put(({"group_id": f"g{i}"}, {"opinion": "ok"}, "", 0))
    return q


def test_commit_tras_cada_oferta_y_progreso():
    conn, avance, aplicadas = _Conn(), [], []
    st = consume_lote(conn, None, _cola(4), [{"group_id": f"g{i}"} for i in range(4)], 0,
                      time.time() + 30, apply_fn=lambda c, cfg, job, parsed: aplicadas.append(job["group_id"]),
                      progreso=avance.append)
    assert st["recibidos"] == 4 and len(aplicadas) == 4
    assert conn.commits == 4                 # antes: 0 dentro de consume_lote (solo al cerrar el lote)
    assert avance == [1, 2, 3, 4]


def test_falla_de_commit_o_progreso_no_tumba_el_lote():
    class Mala(_Conn):
        def commit(self):
            raise sqlite3.OperationalError("locked")

    def boom(n):
        raise RuntimeError("x")

    st = consume_lote(Mala(), None, _cola(2), [{"group_id": "a"}, {"group_id": "b"}], 0,
                      time.time() + 30, apply_fn=lambda *a: None, progreso=boom)
    assert st["recibidos"] == 2


def test_web_con_base_bloqueada_responde_rapido(tmp_path, monkeypatch):
    from jobhunt.config import load_config
    cfg = load_config()
    cfg.data_dir = tmp_path
    from jobhunt import db as database
    bloqueador = database.connect(cfg)
    bloqueador.execute("CREATE TABLE IF NOT EXISTS web_tokens (hash TEXT PRIMARY KEY, expira REAL NOT NULL, usado INTEGER DEFAULT 0)")
    bloqueador.commit()
    bloqueador.execute("BEGIN IMMEDIATE")          # simula el lote reteniendo el write lock
    enviados = []
    monkeypatch.setattr(bot, "_tg_api", lambda cfg, m, p=None, **k: enviados.append((m, p)) or {"ok": True})
    t0 = time.time()
    bot._web_enlace(cfg, 111)
    bloqueador.rollback()
    bloqueador.close()
    assert time.time() - t0 < 15                    # antes: 60 s + error
    assert "ocupada" in enviados[0][1]["text"]
