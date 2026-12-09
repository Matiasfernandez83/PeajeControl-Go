# Tests de la landing lista para vender: precios, botones de plan, nombre unificado y titulo de la demo.
import os, re, glob
import pytest
import _entorno   # prepara el entorno (SQLite o PostgreSQL) antes de importar app

import app as A

app = A.app; app.config["TESTING"] = False
RAIZ = _entorno.RAIZ


@pytest.fixture(autouse=True)
def sin_contacto(monkeypatch):
    monkeypatch.delenv("CONTACTO_WHATSAPP", raising=False); monkeypatch.delenv("CONTACTO_EMAIL", raising=False)


def landing():
    return app.test_client().get("/landing").get_data(as_text=True)


def test_muestra_precios_y_notas():
    t = landing()
    for precio in ("$49.000", "$119.000", "desde $219.000"):
        assert precio in t
    assert "Hasta 25 unidades" in t and "26 a 100 unidades" in t and "Más de 100 unidades" in t
    assert "Recomendado" in t
    assert "Precios finales en pesos, sin IVA. Se actualizan cada 3 meses." in t
    assert "30 días de prueba gratis" in t and "Primeros 5 clientes: 50% de descuento por 12 meses" in t


def test_botones_de_plan_apuntan_a_whatsapp_con_el_plan(monkeypatch):
    monkeypatch.setenv("CONTACTO_WHATSAPP", "+54 9 11 1234-5678")
    t = landing()
    enlaces = re.findall(r'<a class="btn [^"]+" href="(https://wa\.me/[^"]+)"[^>]*>Pedir mi prueba</a>', t)
    assert len(enlaces) == 3
    for e, plan in zip(enlaces, ("Chico", "Mediano", "Flota")):
        assert e.startswith("https://wa.me/5491112345678?text=") and f"Plan%20{plan}" in e
    assert "Pedir mi prueba gratis" in t   # boton secundario del hero


def test_botones_de_plan_van_a_demo_sin_whatsapp():
    t = landing()
    assert len(re.findall(r'<a class="btn [^"]+" href="/demo">Pedir mi prueba</a>', t)) == 3
    assert "wa.me" not in t


def test_hero_claro_y_seccion_contacto():
    t = landing()
    assert "Ver demo, sin registrarte" in t and "Solicitar demo" not in t
    assert 'id="contacto"' in t   # el ancla que usan "Pedir mi prueba" de la demo y /landing#contacto


def test_nombre_unificado_en_texto():
    # Fuera del logo dibujado (wm-stack con "Peajes" / "Control" en lineas separadas), ningun texto dice otro nombre.
    malos = re.compile(r"Peajes ?Control|PeajeControl ?\+ ?GO|PeajesControl", re.I)
    archivos = [os.path.join(RAIZ, "app.py")] + glob.glob(os.path.join(RAIZ, "templates", "*.html")) \
        + glob.glob(os.path.join(RAIZ, "static", "**", "*.*"), recursive=True)
    for f in archivos:
        if f.endswith((".png", ".jpg", ".ico", ".woff2", ".woff", ".svg")): continue
        assert not malos.search(open(f, encoding="utf-8", errors="ignore").read()), f
    assert "sin IA" not in landing()


def test_demo_tiene_su_propio_title():
    A.sembrar_demo()
    c = app.test_client(); assert c.get("/demo").status_code == 302
    r = c.get("/")
    assert "<title>Demo · PeajeControl Go</title>" in r.get_data(as_text=True)
    con = A._conectar()
    for e in con.execute("SELECT id FROM empresas WHERE demo=1").fetchall():
        for t in A.TABLAS_TENANT:
            con.execute(f"DELETE FROM {t} WHERE empresa_id=?", (e["id"],))
        con.execute("DELETE FROM empresas WHERE id=?", (e["id"],))
    con.commit(); con.close()
