# Tests de: total a pagar / bonificacion por factura, panel "TAGs sin match" (con reasignacion automatica) y Excel por fecha real.
# SQLite: python3 -m pytest tests -q   |   PostgreSQL: bash tests/run_pg_tests.sh
import io, os
import pytest
import _entorno   # elige SQLite o PostgreSQL y prepara las variables antes de importar app

import app as A
from openpyxl import Workbook, load_workbook

app = A.app; app.config["TESTING"] = False
CLAVE = "clave-larga-1"


# ---------------- ayudas ----------------
def q(sql, params=(), uno=False):
    con = A._conectar()
    try:
        cur = con.execute(sql, params)
        devuelve = sql.lstrip().upper().startswith("SELECT") or "RETURNING" in sql.upper()
        r = (cur.fetchone() if uno else cur.fetchall()) if devuelve else None
        con.commit()
        return r
    finally:
        con.close()

def n(sql, params=()):
    return q(sql, params, uno=True)["n"]

def crear_empresa(nombre):
    return q("INSERT INTO empresas(nombre,creado) VALUES(?,?) RETURNING id", (nombre, "01/01/2026"), uno=True)["id"]

def crear_usuario(eid, email, rol):
    q("INSERT INTO usuarios(empresa_id,email,clave,nombre,rol) VALUES(?,?,?,?,?)",
      (eid, email, A.generate_password_hash(CLAVE), email.split("@")[0], rol))

def token(c, ruta="/login"):
    c.get(ruta)
    with c.session_transaction() as s:
        return s["_csrf"]

def entrar(email):
    A.INTENTOS.clear()
    c = app.test_client()
    r = c.post("/login", data={"email": email, "clave": CLAVE, "_csrf": token(c)})
    assert r.status_code == 302 and not r.headers["Location"].endswith("/login"), email
    return c

def post(c, ruta, data=None, ref="/flota"):
    d = dict(data or {}); d["_csrf"] = token(c, ref)
    return c.post(ruta, data=d, content_type="multipart/form-data")

def mov(eid, tag, fecha, monto, archivo="f.pdf", dueno="", verificado=0, patente=""):
    q("""INSERT INTO movimientos(empresa_id,fecha,tag,patente,concepto,monto,dueno,equipo,verificado,archivo,creado)
         VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (eid, fecha, tag, patente, "PEAJE X", monto, dueno, "", verificado, archivo, "2026-01-01"))

def archivo(eid, nombre, emisor="AUSA", total_doc=0, total_pagar=0, bonif=0):
    q("""INSERT INTO archivos(empresa_id,nombre,tipo,total_doc,contenido,mime,creado,huella,total_pagar,bonificacion,emisor)
         VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (eid, nombre, "Peajes", total_doc, "", "application/pdf", "01/01/2026 10:00",
         nombre, total_pagar, bonif, emisor))

def xlsx(filas):
    wb = Workbook(); ws = wb.active
    for f in filas: ws.append(f)
    b = io.BytesIO(); wb.save(b); b.seek(0); return b

@pytest.fixture(scope="module")
def mundo():
    ea, eb = crear_empresa("Final A SA"), crear_empresa("Final B SA")
    crear_usuario(ea, "fin-adm-a@t.com", "admin"); crear_usuario(ea, "fin-op-a@t.com", "operador")
    crear_usuario(eb, "fin-adm-b@t.com", "admin")
    yield {"ea": ea, "eb": eb}
    for t in ("movimientos", "flota", "archivos", "usuarios"):
        for e in (ea, eb): q(f"DELETE FROM {t} WHERE empresa_id=?", (e,))
    for e in (ea, eb): q("DELETE FROM empresas WHERE id=?", (e,))


# ---------------- a) total a pagar y bonificacion ----------------
def test_esquema_tiene_las_columnas_nuevas():
    con = A._conectar()
    try: cols = A._columnas(con, "archivos")
    finally: con.close()
    assert {"total_pagar", "bonificacion", "emisor"} <= cols

def test_la_importacion_guarda_y_muestra_total_a_pagar(mundo, monkeypatch):
    c = entrar("fin-adm-a@t.com")
    item = {"fecha": "05/03/2026", "tag": "61000001", "patente": "", "concepto": "PEAJE", "monto": 1000.0}
    monkeypatch.setattr(A, "extraer_items_peajes", lambda arch, cont: ([item], 1000.0, "AUSA", 1210.0, 50.0))
    r = post(c, "/importar", {"archivo": (xlsx([["x"]]), "tp.pdf")}, "/importar"); assert r.status_code == 302
    a = q("SELECT total_doc,total_pagar,bonificacion,emisor FROM archivos WHERE empresa_id=? AND nombre='tp.pdf'", (mundo["ea"],), uno=True)
    assert (a["total_doc"], a["total_pagar"], a["bonificacion"], a["emisor"]) == (1000.0, 1210.0, 50.0, "AUSA")
    assert n("SELECT COUNT(*) n FROM movimientos WHERE empresa_id=? AND archivo='tp.pdf'", (mundo["ea"],)) == 1   # la bonificacion no es movimiento
    h = c.get("/importar").get_data(as_text=True)
    assert "Neto documento" in h and "Bonificación" in h and "Total a pagar" in h
    assert "$1.210,00" in h and "$50,00" in h and 'class="pill ok"' in h   # el semaforo sigue comparando contra el neto
    d = c.get("/ver/factura?v=tp.pdf").get_data(as_text=True)
    assert "total a pagar $1.210,00" in d and "bonificación $50,00" in d
    assert "$1.210,00" in c.get("/reportes").get_data(as_text=True)

def test_tablero_aclara_que_monto_total_es_suma_de_pasadas(mundo):
    c = entrar("fin-adm-b@t.com")
    assert "A pagar según" not in c.get("/").get_data(as_text=True)          # sin facturas con total a pagar: no inventa nada
    mov(mundo["eb"], "62000001", "01/02/2026", 1000.0, "fb.pdf"); archivo(mundo["eb"], "fb.pdf", total_doc=1000, total_pagar=1210, bonif=0)
    h = c.get("/").get_data(as_text=True)
    assert "Suma de pasadas" in h and "A pagar según 1 factura" in h and "$1.210,00" in h

def test_archivos_viejos_sin_total_a_pagar_muestran_guion(mundo):
    c = entrar("fin-adm-b@t.com")
    mov(mundo["eb"], "62000002", "01/02/2026", 10.0, "vieja.pdf"); archivo(mundo["eb"], "vieja.pdf", total_doc=10)
    assert c.get("/importar").status_code == 200 and c.get("/ver/factura?v=vieja.pdf").status_code == 200


# ---------------- b) panel de TAGs sin match ----------------
def test_panel_agrupa_por_tag_con_datos_y_no_mezcla_empresas(mundo):
    ea, eb = mundo["ea"], mundo["eb"]
    archivo(ea, "s1.pdf", "AUSA"); archivo(ea, "s2.pdf", "AUBASA")
    mov(ea, "63000001", "10/12/2025", 100.0, "s1.pdf"); mov(ea, "63000001", "02/01/2026", 50.0, "s2.pdf")   # 2 pasadas, 2 concesionarias
    mov(ea, "63000002", "05/03/2026", 900.0, "s1.pdf")
    mov(ea, "63000003", "05/03/2026", 7.0, "s1.pdf", dueno="Ya Asignado", verificado=1)                    # verificado: no aparece
    mov(eb, "63000009", "05/03/2026", 5000.0, "otra.pdf")                                                  # otra empresa: no aparece
    c = entrar("fin-op-a@t.com")
    h = c.get("/sin-match").get_data(as_text=True)
    assert "63000001" in h and "63000002" in h and "63000003" not in h and "63000009" not in h
    assert h.index("63000002") < h.index("63000001")               # ordenado por monto
    assert "02/01/2026" in h                                       # ultima fecha REAL (no 10/12/2025 por texto)
    assert "AUBASA, AUSA" in h and "$150,00" in h
    assert "abrirEquipo(this)" in h and 'data-tag="63000001"' in h and 'name="volver" value="sin-match"' in h

def test_panel_avisa_de_pasadas_sin_tag_que_no_estan_en_flota():
    """Caminos de las Sierras no tiene TAG: sus pasadas sin match cuentan en el tablero y el panel las avisa aparte."""
    e1, e2 = crear_empresa("Sin Tag A SA"), crear_empresa("Sin Tag B SA")
    crear_usuario(e1, "sintag-a@t.com", "admin"); crear_usuario(e2, "sintag-b@t.com", "admin")
    try:
        c1, c2 = entrar("sintag-a@t.com"), entrar("sintag-b@t.com")
        assert "no usan TAG" not in c1.get("/sin-match").get_data(as_text=True)          # sin pasadas: sin aviso
        mov(e1, "", "05/03/2026", 1000.0, "cam.pdf", patente="ZZZ999")                    # sin TAG, patente fuera de flota
        mov(e1, "", "06/03/2026", 234.5, "cam.pdf", patente="YYY888")
        mov(e1, "", "06/03/2026", 99.0, "cam.pdf", patente="XXX777", verificado=1)        # verificada: no cuenta
        mov(e2, "", "06/03/2026", 7777.0, "otra.pdf", patente="WWW666")                   # otra empresa: no se mezcla
        h = c1.get("/sin-match").get_data(as_text=True)
        assert "no usan TAG" in h and "<strong>2</strong>" in h and "$1.234,50" in h
        assert "7.777" not in h and "No hay TAGs sin match" in h                           # la tabla de TAGs sigue vacia
    finally:
        for t in ("movimientos", "usuarios"):
            for e in (e1, e2): q(f"DELETE FROM {t} WHERE empresa_id=?", (e,))
        for e in (e1, e2): q("DELETE FROM empresas WHERE id=?", (e,))

def test_agregar_desde_el_panel_reasigna_solo_y_respeta_roles(mundo):
    ea = mundo["ea"]
    c = entrar("fin-op-a@t.com")                                   # el operador puede agregar equipos (#38)
    r = post(c, "/flota/agregar", {"tag": "63000001", "patente": "AA111AA", "dueno": "Juan", "equipo": "CAMION 1", "volver": "sin-match"}, "/sin-match")
    assert r.status_code == 302 and r.headers["Location"].endswith("/sin-match")
    filas = q("SELECT dueno,equipo,patente,verificado FROM movimientos WHERE empresa_id=? AND tag='63000001'", (ea,))
    assert len(filas) == 2 and all((f["dueno"], f["equipo"], f["patente"], f["verificado"]) == ("Juan", "CAMION 1", "AA111AA", 1) for f in filas)
    h = c.get(r.headers["Location"]).get_data(as_text=True)
    assert "Se asignaron 2 movimientos que estaban sin match" in h
    assert "63000001" not in h.split("<table>")[1] and "63000002" in h      # desaparece de la lista; el otro TAG sigue
    assert n("SELECT COUNT(*) n FROM movimientos WHERE empresa_id=? AND tag='63000002' AND verificado=0", (ea,)) == 1   # los demas siguen igual

def test_editar_equipo_actualiza_sus_movimientos(mundo):
    ea = mundo["ea"]
    c = entrar("fin-op-a@t.com")
    fid = q("SELECT id FROM flota WHERE empresa_id=? AND tag='63000001'", (ea,), uno=True)["id"]
    post(c, f"/flota/editar/{fid}", {"tag": "63000001", "patente": "AA111AA", "dueno": "Pedro", "equipo": "CAMION 9"}, "/flota")
    assert {(f["dueno"], f["equipo"]) for f in q("SELECT dueno,equipo FROM movimientos WHERE empresa_id=? AND tag='63000001'", (ea,))} == {("Pedro", "CAMION 9")}

def test_subir_la_base_de_flota_reasigna(mundo):
    ea = mundo["ea"]
    mov(ea, "63000004", "01/01/2026", 10.0, "s1.pdf"); mov(ea, "", "01/01/2026", 20.0, "s1.pdf", patente="BB222BB")   # TAG y sin TAG (por patente)
    c = entrar("fin-adm-a@t.com")
    base = xlsx([["TAG", "PATENTE", "RESPONSABLE", "EQUIPO"], ["63000004", "CC333CC", "Maria", "E4"]])
    r = post(c, "/flota", {"archivo": (base, "flota.xlsx")}, "/flota"); assert r.status_code == 302
    post(c, "/flota/agregar", {"patente": "BB 222-BB", "dueno": "Luis", "equipo": "E5"}, "/flota")   # sin TAG: se cruza por patente
    f = q("SELECT dueno,verificado,patente FROM movimientos WHERE empresa_id=? AND tag='63000004'", (ea,), uno=True)
    assert (f["dueno"], f["verificado"], f["patente"]) == ("Maria", 1, "CC333CC")
    g = q("SELECT dueno,verificado FROM movimientos WHERE empresa_id=? AND (tag IS NULL OR tag='') AND patente='BB222BB'", (ea,), uno=True)
    assert (g["dueno"], g["verificado"]) == ("Luis", 1)

def test_reasignar_no_toca_otra_empresa(mundo):
    eb = mundo["eb"]
    mov(eb, "63000010", "01/01/2026", 1.0, "x.pdf")
    c = entrar("fin-op-a@t.com")
    post(c, "/flota/agregar", {"tag": "63000010", "dueno": "Intruso"}, "/flota")       # mismo TAG, pero en la empresa A
    assert q("SELECT dueno,verificado FROM movimientos WHERE empresa_id=? AND tag='63000010'", (eb,), uno=True)["verificado"] == 0
    q("DELETE FROM flota WHERE empresa_id=? AND tag='63000010'", (mundo["ea"],))

def test_demo_ve_el_panel_pero_no_agrega():
    A.sembrar_demo()
    try:
        c = app.test_client(); assert c.get("/demo").status_code == 302
        r = c.get("/sin-match"); h = r.get_data(as_text=True)
        assert r.status_code == 200 and "TAGs sin match" in h
        assert "abrirEquipo(this)" not in h and 'id="modal-equipo"' not in h
        antes = n("SELECT COUNT(*) n FROM flota")
        with c.session_transaction() as s: s["_csrf"] = "t"
        r = c.post("/flota/agregar", data={"_csrf": "t", "tag": "99999999", "volver": "sin-match"})
        assert r.status_code == 303 and n("SELECT COUNT(*) n FROM flota") == antes
    finally:
        con = A._conectar()
        for e in con.execute("SELECT id FROM empresas WHERE demo=1").fetchall():
            for t in A.TABLAS_TENANT: con.execute(f"DELETE FROM {t} WHERE empresa_id=?", (e["id"],))
            con.execute("DELETE FROM empresas WHERE id=?", (e["id"],))
        con.commit(); con.close()


# ---------------- c) Excel por fecha real ----------------
def test_exportar_ordena_por_fecha_real_y_escribe_fechas(mundo):
    e = crear_empresa("Excel SA"); crear_usuario(e, "fin-xl@t.com", "admin")
    try:
        for f in ("02/01/2026", "15/12/2025", "01/02/2026", "31/12/2025"):   # como texto: 01/02 < 02/01 < 15/12 < 31/12 (mal)
            mov(e, "64000001", f, 1.0, "x.pdf", dueno="Z")
        mov(e, "64000002", "20/01/2026", 1.0, "x.pdf", dueno="A")
        c = entrar("fin-xl@t.com")
        r = c.get("/exportar"); assert r.status_code == 200
        ws = load_workbook(io.BytesIO(r.data))["Movimientos"]
        filas = [(row[5].value, row[0].value) for row in ws.iter_rows(min_row=2)]
        assert [f for d, f in filas if d == "Z"] and all(hasattr(f, "year") for _, f in filas), "las fechas son fechas reales de Excel"
        assert [(d, f.strftime("%d/%m/%Y")) for d, f in filas] == [("A", "20/01/2026"), ("Z", "15/12/2025"), ("Z", "31/12/2025"),
                                                                  ("Z", "02/01/2026"), ("Z", "01/02/2026")]
    finally:
        for t in ("movimientos", "usuarios"): q(f"DELETE FROM {t} WHERE empresa_id=?", (e,))
        q("DELETE FROM empresas WHERE id=?", (e,))
