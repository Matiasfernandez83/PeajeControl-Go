# Tests de: cruce de pasadas con la flota por PATENTE cuando el TAG no esta en la flota (o no hay TAG). Datos anonimos.
# SQLite: python3 -m pytest tests -q   |   PostgreSQL: bash tests/run_pg_tests.sh
import pytest
import _entorno   # elige SQLite o PostgreSQL y prepara las variables antes de importar app

import app as A
from test_total_sin_match import q, n, crear_empresa, crear_usuario, entrar, post, mov

@pytest.fixture()
def mundo():
    ea, eb = crear_empresa("Patente A SA"), crear_empresa("Patente B SA")
    crear_usuario(ea, "pat-a@t.com", "admin")
    yield {"ea": ea, "eb": eb}
    for t in ("movimientos", "flota", "usuarios"):
        for e in (ea, eb): q(f"DELETE FROM {t} WHERE empresa_id=?", (e,))
    for e in (ea, eb): q("DELETE FROM empresas WHERE id=?", (e,))

def flota(e, tag, patente, dueno, equipo):
    q("INSERT INTO flota(empresa_id,tag,patente,dueno,equipo,estado,marca) VALUES(?,?,?,?,?,?,?)", (e, tag, patente, dueno, equipo, "", ""))

def reasignar(e):
    """Corre reasignar_movimientos dentro de un request de la empresa e."""
    with A.app.test_request_context():
        A.session["empresa_id"] = e
        con = A._conectar()
        try:
            r = A.reasignar_movimientos(con); con.commit(); return r
        finally:
            con.close()

def fila(e, tag):
    return q("SELECT dueno,equipo,tag,patente,verificado FROM movimientos WHERE empresa_id=? AND tag=?", (e, tag), uno=True)

def test_tag_desconocido_con_patente_en_flota_se_asigna(mundo):
    e = mundo["ea"]
    flota(e, "70000001", "AB123CD", "Dueno Uno", "CAMION 1")
    mov(e, "79999999", "01/01/2026", 100.0, patente="AB123CD")
    assert reasignar(e) == 1
    f = fila(e, "79999999")
    assert (f["dueno"], f["equipo"], f["verificado"], f["tag"]) == ("Dueno Uno", "CAMION 1", 1, "79999999")   # no pisa el TAG

def test_patente_con_guion_o_espacio_se_asigna_de_los_dos_lados(mundo):
    e = mundo["ea"]
    flota(e, "70000002", "ab 123-cd", "Dueno Dos", "CAMION 2")             # flota guardada con espacio y guion
    mov(e, "79999998", "01/01/2026", 10.0, patente="AB-123 CD")            # movimiento con otro formato
    mov(e, "", "01/01/2026", 20.0, patente="ab123cd")                      # sin TAG y en minusculas
    assert reasignar(e) == 2
    assert n("SELECT COUNT(*) n FROM movimientos WHERE empresa_id=? AND verificado=1 AND dueno='Dueno Dos'", (e,)) == 2

def test_el_tag_en_flota_tiene_prioridad_sobre_la_patente(mundo):
    e = mundo["ea"]
    flota(e, "70000003", "AA111AA", "Por Tag", "E1")
    flota(e, "70000004", "BB222BB", "Por Patente", "E2")
    mov(e, "70000003", "01/01/2026", 5.0, patente="BB222BB")               # TAG de uno, patente del otro
    reasignar(e)
    assert fila(e, "70000003")["dueno"] == "Por Tag"

def test_no_cruza_patentes_de_otra_empresa_ni_toca_verificados(mundo):
    ea, eb = mundo["ea"], mundo["eb"]
    flota(eb, "70000005", "CC333CC", "Otra Empresa", "X")
    mov(ea, "79999997", "01/01/2026", 5.0, patente="CC333CC")
    flota(ea, "70000006", "DD444DD", "Mio", "Y")
    mov(ea, "79999996", "01/01/2026", 5.0, dueno="Manual", verificado=1, patente="DD444DD")
    assert reasignar(ea) == 0
    assert fila(ea, "79999997")["verificado"] == 0
    assert fila(ea, "79999996")["dueno"] == "Manual"

def test_alta_de_equipo_con_solo_patente_reasigna(mundo):
    e = mundo["ea"]
    mov(e, "79999995", "01/01/2026", 7.0, patente="EE555EE")
    mov(e, "", "01/01/2026", 8.0, patente="EE555EE")
    c = entrar("pat-a@t.com")
    post(c, "/flota/agregar", {"patente": "EE 555-EE", "dueno": "Solo Patente", "equipo": "E5"}, "/flota")
    assert n("SELECT COUNT(*) n FROM movimientos WHERE empresa_id=? AND verificado=1 AND dueno='Solo Patente' AND equipo='E5'", (e,)) == 2
    assert fila(e, "79999995")["tag"] == "79999995"

def test_importacion_cruza_por_patente_si_el_tag_no_esta(mundo, monkeypatch):
    e = mundo["ea"]
    flota(e, "70000007", "FF666FF", "Importado", "E7")
    item = {"fecha": "05/03/2026", "tag": "79999994", "patente": "FF-666 FF", "concepto": "PEAJE", "monto": 50.0}
    monkeypatch.setattr(A, "extraer_items_peajes", lambda arch, contenido: ([item], 50.0, "AUSA", 50.0, 0))
    import io
    c = entrar("pat-a@t.com")
    r = post(c, "/importar", {"archivo": (io.BytesIO(b"%PDF-x"), "t-patente.pdf")}, "/importar")
    assert r.status_code == 302
    f = fila(e, "79999994")
    assert f and (f["dueno"], f["verificado"]) == ("Importado", 1)
    q("DELETE FROM archivos WHERE empresa_id=?", (e,))
