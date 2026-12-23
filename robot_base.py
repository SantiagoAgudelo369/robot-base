# -*- coding: utf-8 -*-
"""Base para robots que corren solos y le escriben a gente de verdad. Solo librería estándar.

    from robot_base import Robot

    rb = Robot("recordatorios", carpeta="./recordatorios")
    with rb.corrida():                                  # candado, política, latido y resumen al final
        for cita in pendientes():
            rb.efecto("cita:%s" % cita["id"], lambda: enviar(cita), detalle=cita["hora"])

Qué resuelve:
  - Todo robot nace en ensayo. Sin politica.json, o con el archivo roto, registra lo que haría y no manda nada.
  - Un efecto sale a lo sumo una vez. Se marca "enviando" antes y "hecho" después; si el proceso muere en la mitad,
    queda "enviando" y no se repite solo.
  - Horario, topes por corrida y por día, y cupo diario de llamadas a modelos de IA.
  - Dos corridas a la vez no se pisan (flock).
  - Registro JSON por línea, con las claves tapadas, y un latido.json para que otro proceso note si dejó de correr.
"""
import contextlib
import datetime as dt
import fcntl
import json
import os
import random
import sqlite3
import sys
import time
import traceback
import urllib.request
from pathlib import Path

from zoneinfo import ZoneInfo

ZONA = ZoneInfo(os.environ.get("ROBOT_ZONA", "America/Bogota"))

POLITICA_DEFECTO = {
    "modo": "ensayo",                      # apagado | ensayo | activo
    "horario": {"dias": [0, 1, 2, 3, 4, 5], "desde": "08:00", "hasta": "18:00"},  # lunes=0
    "respetar_horario": True,
    "tope_por_corrida": 20,
    "tope_por_dia": 100,
    "llm_tope_dia": 0,                     # 0 = este robot no llama modelos
    "url_vigilancia": "",                  # opcional, estilo healthchecks
}


def ahora():
    return dt.datetime.now(ZONA)


class Registro:
    """Una línea JSON por evento. Nada de secretos: los valores con nombre de clave se tapan."""

    # 'clave' sola NO se tapa: en este archivo es la clave del hecho (item:123), no una contraseña
    TAPAR = ("token", "password", "contrasena", "contraseña", "secret", "authorization", "api_key", "apikey",
             "cookie", "clave_api", "passphrase")

    def __init__(self, robot, archivo=None):
        self.robot, self.archivo, self.ctx = robot, archivo, {}

    def _limpio(self, d):
        return {k: ("***" if any(t in k.lower() for t in self.TAPAR) else v) for k, v in d.items()}

    def __call__(self, evento, **campos):
        linea = {"ts": ahora().isoformat(timespec="seconds"), "robot": self.robot, "evento": evento}
        linea.update(self._limpio(self.ctx))
        linea.update(self._limpio(campos))
        txt = json.dumps(linea, ensure_ascii=False, default=str)
        try:
            print(txt, flush=True)
        except BrokenPipeError:  # quien leía la salida se fue (un head, un ssh cortado): el robot sigue
            pass
        if self.archivo:
            with open(self.archivo, "a", encoding="utf-8") as f:
                f.write(txt + "\n")


def _a_wal(db, maximo=30.0):
    """Pasar a WAL una base recién creada pide el archivo entero. Si otro proceso también la está estrenando,
    SQLite contesta «database is locked» de una vez, sin gastar el tiempo de espera: por eso se reintenta aquí."""
    limite = time.monotonic() + maximo
    while True:
        try:
            db.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as x:
            if "locked" not in str(x) or time.monotonic() > limite:
                raise
            time.sleep(random.uniform(0.001, 0.015))


class Hechos:
    """Idempotencia: cada efecto hacia afuera tiene una clave única y un estado."""

    def __init__(self, ruta):
        self.db = sqlite3.connect(str(ruta), timeout=30, isolation_level=None)
        _a_wal(self.db)
        self.db.execute("""CREATE TABLE IF NOT EXISTS hechos (clave TEXT PRIMARY KEY, estado TEXT NOT NULL,
                           ts TEXT NOT NULL, detalle TEXT)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS cupo (dia TEXT, que TEXT, n INTEGER, PRIMARY KEY (dia, que))""")

    def ya(self, clave):
        """True si ya se hizo o quedó a medias ('enviando'): en ambos casos no se repite solo."""
        return self.db.execute("SELECT 1 FROM hechos WHERE clave=?", (clave,)).fetchone() is not None

    def reservar(self, clave, detalle=""):
        """Marca 'enviando' antes del efecto. Devuelve False si otro proceso ya la tomó."""
        try:
            self.db.execute("INSERT INTO hechos VALUES (?,?,?,?)", (clave, "enviando", ahora().isoformat(), detalle))
            return True
        except sqlite3.IntegrityError:
            return False

    def marcar(self, clave, estado="hecho", detalle=""):
        self.db.execute("INSERT INTO hechos VALUES (?,?,?,?) ON CONFLICT(clave) DO UPDATE SET estado=excluded.estado, "
                        "ts=excluded.ts, detalle=excluded.detalle", (clave, estado, ahora().isoformat(), detalle))

    def soltar(self, clave):
        self.db.execute("DELETE FROM hechos WHERE clave=? AND estado='enviando'", (clave,))

    def a_medias(self):
        return self.db.execute("SELECT clave, ts, detalle FROM hechos WHERE estado='enviando'").fetchall()

    def contar_hoy(self, que):
        r = self.db.execute("SELECT n FROM cupo WHERE dia=? AND que=?", (ahora().date().isoformat(), que)).fetchone()
        return r[0] if r else 0

    def sumar_hoy(self, que, n=1):
        self.db.execute("INSERT INTO cupo VALUES (?,?,?) ON CONFLICT(dia, que) DO UPDATE SET n = n + excluded.n",
                        (ahora().date().isoformat(), que, n))


class NoSalio(Exception):
    """Lanzarla dentro de una acción cuando se sabe que nada llegó afuera (conexión rechazada, 401 antes de
    enviar). La reserva se borra y el item se vuelve a intentar en la próxima corrida."""


def reintentar(fn=None, *, intentos=4, mult=1.0, tope=30.0, jitter=1.0, en=(OSError, TimeoutError), log=None):
    """Decorador. Repite solo los errores de 'en' (red, tiempo, 5xx que el llamado convierta en OSError).
    Un 4xx, un dato malo o un error de lógica NO se repite: se registra y se sigue con el siguiente item.
    """
    def deco(f):
        def envuelta(*a, **kw):
            for n in range(1, intentos + 1):
                try:
                    return f(*a, **kw)
                except en as e:
                    if n == intentos:
                        raise
                    espera = max(0.0, min(mult * (2 ** (n - 1)) + random.uniform(0, jitter), tope))
                    if log:
                        log("reintento", funcion=f.__name__, intento=n, espera=round(espera, 1), error=repr(e)[:200])
                    time.sleep(espera)
        envuelta.__name__ = f.__name__
        return envuelta
    return deco(fn) if fn else deco


class Robot:
    def __init__(self, nombre, carpeta=None, archivo_log=None):
        self.nombre = nombre
        self.carpeta = Path(carpeta or Path(sys.argv[0]).resolve().parent)
        self.carpeta.mkdir(parents=True, exist_ok=True)
        self.log = Registro(nombre, archivo_log)
        self.hechos = Hechos(self.carpeta / ("%s.db" % nombre))
        self.politica = self._politica()
        self.cuenta = {"hechos": 0, "ensayo": 0, "saltados": 0, "errores": 0, "llm": 0}

    # ---- política
    def _politica(self):
        p = dict(POLITICA_DEFECTO)
        ruta = self.carpeta / "politica.json"
        try:
            p.update(json.loads(ruta.read_text(encoding="utf-8")))
        except FileNotFoundError:
            self.log("politica_falta", ruta=str(ruta), modo="ensayo")
        except Exception as e:  # noqa: BLE001
            self.log("politica_rota", ruta=str(ruta), error=repr(e)[:200], modo="ensayo")
            p["modo"] = "ensayo"
        if p.get("modo") not in ("apagado", "ensayo", "activo"):
            p["modo"] = "ensayo"
        return p

    @property
    def activo(self):
        return self.politica["modo"] == "activo"

    def en_horario(self, momento=None):
        if not self.politica.get("respetar_horario", True):
            return True
        m = momento or ahora()
        h = self.politica["horario"]
        hhmm = m.strftime("%H:%M")
        return m.weekday() in h["dias"] and h["desde"] <= hhmm < h["hasta"]

    def queda_cupo(self, que="acciones"):
        return (self.cuenta["hechos"] + self.cuenta["ensayo"] < self.politica["tope_por_corrida"]
                and self.hechos.contar_hoy(que) < self.politica["tope_por_dia"])

    def puede_llm(self):
        tope = int(self.politica.get("llm_tope_dia", 0))
        return tope > 0 and self.hechos.contar_hoy("llm") < tope

    def gasto_llm(self):
        self.hechos.sumar_hoy("llm")
        self.cuenta["llm"] += 1

    # ---- latido
    def _ping(self, sufijo=""):
        url = self.politica.get("url_vigilancia")
        if not url:
            return
        try:
            urllib.request.urlopen(url.rstrip("/") + sufijo, timeout=10).read()
        except Exception as e:  # noqa: BLE001  (la vigilancia nunca tumba el trabajo)
            self.log("ping_fallo", sufijo=sufijo, error=repr(e)[:120])

    def _latido(self, ok, segundos, error=None):
        d = {"robot": self.nombre, "ts": ahora().isoformat(timespec="seconds"), "ok": ok, "segundos": round(segundos, 1),
             "modo": self.politica["modo"], **self.cuenta}
        if error:
            d["error"] = error
        tmp = self.carpeta / "latido.json.tmp"
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.carpeta / "latido.json")  # escritura atómica

    # ---- corrida
    @contextlib.contextmanager
    def corrida(self):
        lock = open(self.carpeta / ("%s.lock" % self.nombre), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.log("ya_corre")
            lock.close()
            raise SystemExit(0)
        t0 = time.time()
        if self.politica["modo"] == "apagado":
            self.log("apagado_por_politica")
            self._latido(True, 0)
            lock.close()
            raise SystemExit(0)
        a_medias = self.hechos.a_medias()
        if a_medias:
            self.log("quedaron_a_medias", n=len(a_medias), claves=[c for c, _, _ in a_medias][:10])
        self._ping("/start")
        try:
            yield self
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001
            self.cuenta["errores"] += 1
            self.log("corrida_fallo", error=repr(e)[:300], traza=traceback.format_exc()[-1500:])
            self._latido(False, time.time() - t0, repr(e)[:300])
            self._ping("/fail")
            raise
        else:
            self._latido(True, time.time() - t0)
            self._ping("")
        finally:
            self.log("fin_corrida", modo=self.politica["modo"], segundos=round(time.time() - t0, 1), **self.cuenta)
            lock.close()

    def efecto(self, clave, accion, detalle="", que="acciones"):
        """Ejecuta un efecto hacia afuera una sola vez. En ensayo solo registra lo que habría hecho."""
        if self.hechos.ya(clave):
            self.cuenta["saltados"] += 1
            return "ya"
        if not self.queda_cupo(que):
            self.log("sin_cupo", clave=clave)
            return "sin_cupo"
        if not self.activo:
            self.cuenta["ensayo"] += 1
            self.log("ensayo", clave=clave, detalle=detalle)
            return "ensayo"
        if not self.hechos.reservar(clave, detalle):
            self.cuenta["saltados"] += 1
            return "ya"
        try:
            accion()
        except NoSalio as e:
            self.hechos.soltar(clave)
            self.cuenta["errores"] += 1
            self.log("efecto_no_salio", clave=clave, error=repr(e)[:300])
            return "reintentar"
        except Exception as e:  # noqa: BLE001  (queda 'enviando': una persona decide si se repite)
            self.cuenta["errores"] += 1
            self.log("efecto_fallo", clave=clave, error=repr(e)[:300])
            return "error"
        self.hechos.marcar(clave, "hecho", detalle)
        self.hechos.sumar_hoy(que)
        self.cuenta["hechos"] += 1
        self.log("hecho", clave=clave, detalle=detalle)
        return "hecho"
