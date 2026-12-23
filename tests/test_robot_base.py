import datetime as dt
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import robot_base as R  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.dir = Path(self.t.name)
        self.addCleanup(self.t.cleanup)

    def robot(self, **politica):
        if politica:
            (self.dir / "politica.json").write_text(json.dumps(politica), encoding="utf-8")
        rb = R.Robot("prueba", carpeta=self.dir)
        self.addCleanup(rb.hechos.db.close)
        return rb


class Politica(Base):
    def test_sin_politica_nace_en_ensayo(self):
        rb, salio = self.robot(), []
        self.assertEqual(rb.efecto("a", lambda: salio.append(1)), "ensayo")
        self.assertEqual(salio, [])

    def test_politica_rota_vuelve_a_ensayo(self):
        (self.dir / "politica.json").write_text("{ esto no es json", encoding="utf-8")
        self.assertFalse(self.robot().activo)

    def test_modo_desconocido_vuelve_a_ensayo(self):
        self.assertEqual(self.robot(modo="turbo").politica["modo"], "ensayo")

    def test_apagado_no_corre(self):
        with self.assertRaises(SystemExit):
            with self.robot(modo="apagado").corrida():
                self.fail("no debía entrar")

    def test_horario(self):
        rb = self.robot(modo="activo")
        lunes = dt.datetime(2026, 12, 21, 9, 0, tzinfo=R.ZONA)
        self.assertTrue(rb.en_horario(lunes))
        self.assertFalse(rb.en_horario(lunes.replace(hour=18)))
        self.assertFalse(rb.en_horario(lunes + dt.timedelta(days=6)))


class Efectos(Base):
    def test_sale_una_sola_vez(self):
        rb, salio = self.robot(modo="activo"), []
        self.assertEqual(rb.efecto("cita:1", lambda: salio.append(1)), "hecho")
        self.assertEqual(rb.efecto("cita:1", lambda: salio.append(1)), "ya")
        self.assertEqual(salio, [1])

    def test_si_falla_en_la_mitad_no_se_repite_solo(self):
        rb = self.robot(modo="activo")

        def se_cae():
            raise RuntimeError("se fue la luz después de enviar")
        self.assertEqual(rb.efecto("cita:2", se_cae), "error")
        self.assertEqual(rb.efecto("cita:2", lambda: self.fail("se repitió")), "ya")
        self.assertEqual([c for c, _, _ in rb.hechos.a_medias()], ["cita:2"])

    def test_si_se_sabe_que_no_salio_se_reintenta(self):
        rb = self.robot(modo="activo")

        def rechazada():
            raise R.NoSalio("conexión rechazada")
        self.assertEqual(rb.efecto("cita:3", rechazada), "reintentar")
        self.assertEqual(rb.efecto("cita:3", lambda: None), "hecho")

    def test_topes(self):
        rb = self.robot(modo="activo", tope_por_corrida=2)
        self.assertEqual([rb.efecto(str(i), lambda: None) for i in range(3)], ["hecho", "hecho", "sin_cupo"])

    def test_cupo_de_ia(self):
        rb = self.robot(modo="activo", llm_tope_dia=1)
        self.assertTrue(rb.puede_llm())
        rb.gasto_llm()
        self.assertFalse(rb.puede_llm())


class Corrida(Base):
    def test_latido_ok_y_con_error(self):
        rb = self.robot(modo="activo")
        with rb.corrida():
            pass
        self.assertTrue(json.loads((self.dir / "latido.json").read_text())["ok"])
        with self.assertRaises(ValueError):
            with rb.corrida():
                raise ValueError("dato malo")
        self.assertFalse(json.loads((self.dir / "latido.json").read_text())["ok"])

    def test_dos_corridas_no_se_pisan(self):
        rb = self.robot(modo="activo")
        otro = "import sys; sys.path.insert(0, %r)\nfrom robot_base import Robot\nwith Robot('prueba', carpeta=%r).corrida(): print('ENTRO')"
        with rb.corrida():
            r = subprocess.run([sys.executable, "-c", otro % (str(Path(R.__file__).parent), str(self.dir))], capture_output=True, text=True)
        self.assertNotIn("ENTRO", r.stdout)
        self.assertIn("ya_corre", r.stdout)


class Utiles(unittest.TestCase):
    def test_registro_tapa_claves(self):
        limpio = R.Registro("x")._limpio({"api_key": "abc", "cliente": "Ana"})
        self.assertEqual(limpio, {"api_key": "***", "cliente": "Ana"})

    def test_reintentar(self):
        veces = []

        @R.reintentar(intentos=3, mult=0, jitter=0)
        def f():
            veces.append(1)
            if len(veces) < 3:
                raise OSError("red")
            return "ok"
        self.assertEqual(f(), "ok")
        self.assertEqual(len(veces), 3)

    def test_reintentar_no_repite_errores_de_logica(self):
        veces = []

        @R.reintentar(intentos=3, mult=0, jitter=0)
        def f():
            veces.append(1)
            raise KeyError("dato")
        self.assertRaises(KeyError, f)
        self.assertEqual(len(veces), 1)

    def test_varios_procesos_estrenan_la_base_a_la_vez(self):
        codigo = ("import sys\nimport robot_base as M\nprint('listo', flush=True)\nsys.stdin.readline()\n"
                  "for ruta in sys.argv[1:]:\n    M.Hechos(ruta)")
        with tempfile.TemporaryDirectory() as d:
            rutas = [f"{d}/{n}.db" for n in range(20)]
            procesos = [subprocess.Popen([sys.executable, "-W", "ignore", "-c", codigo, *rutas], cwd=Path(__file__).resolve().parents[1], text=True,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(6)]
            for p in procesos:
                p.stdout.readline()
            for p in procesos:
                p.stdin.write("ya\n")
                p.stdin.flush()
            self.assertEqual([p.communicate()[1] for p in procesos], [""] * 6)


if __name__ == "__main__":
    unittest.main()
