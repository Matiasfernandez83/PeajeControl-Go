# PeajeControl Go - Flask + pdfplumber. BD: SQLite (dev) o PostgreSQL (prod, via DATABASE_URL). Sin IA, sin API keys.
import csv, hashlib, io, os, re, sqlite3, sys, base64, secrets, hmac, time, unicodedata
from collections import defaultdict
from datetime import datetime, timedelta
from urllib.parse import quote, urlparse
from flask import (Flask, g, request, redirect, session, render_template, send_file, url_for, flash, jsonify,
                   abort, has_request_context, make_response, send_from_directory)
from werkzeug.security import generate_password_hash, check_password_hash
from openpyxl import load_workbook, Workbook

app = Flask(__name__)
# Sin clave fija: si falta SECRET_KEY se genera una al azar (las sesiones no sobreviven al reinicio).
IN_PROD = bool(os.environ.get("RENDER")) or os.environ.get("FLASK_ENV") == "production"
app.secret_key = os.environ.get("SECRET_KEY")
if not app.secret_key:
    app.secret_key = secrets.token_hex(32)
    print("ADVERTENCIA: falta la variable SECRET_KEY; se usa una clave aleatoria "
          "(las sesiones se pierden al reiniciar). Definila en el entorno.")
# Estaticos (CSS/JS/fuentes): el navegador los guarda 1 año. Para que un cambio llegue igual,
# las URLs de templates llevan ?v=<huella del contenido> (ver url_for mas abajo).
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = timedelta(days=365)
app.config["MAX_CONTENT_LENGTH"] = 60 * 1024 * 1024  # tope de subida por request (varios archivos): 60 MB
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=IN_PROD,
                  PERMANENT_SESSION_LIFETIME=timedelta(hours=8))

# ================= SEGURIDAD: headers, CSRF, rate limit =================
@app.after_request
def headers_seguridad(resp):
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    resp.headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
    # Con sesion iniciada nada se guarda en cache (datos de la empresa). Los estaticos conservan su cache y las
    # respuestas que ya fijaron su propio Cache-Control (ej. archivos) no se pisan.
    if session.get("uid") and request.endpoint != "static" and "Cache-Control" not in resp.headers:
        resp.headers["Cache-Control"] = "no-store"
    # La app usa estilos y scripts inline, por eso 'unsafe-inline'.
    resp.headers.setdefault("Content-Security-Policy", (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; font-src 'self'; "
        "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"))
    if IN_PROD:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return resp

# ================= ESTATICOS VERSIONADOS Y DATOS DE CONTACTO =================
def _huellas_estaticos():
    """Huella corta (md5, 10 caracteres) del contenido de cada archivo de static/. Se calcula una sola vez al arrancar."""
    base = app.static_folder
    huellas = {}
    for raiz, _, archivos in os.walk(base):
        for nombre in archivos:
            ruta = os.path.join(raiz, nombre)
            with open(ruta, "rb") as f:
                huellas[os.path.relpath(ruta, base).replace(os.sep, "/")] = hashlib.md5(f.read()).hexdigest()[:10]
    return huellas

HUELLAS_ESTATICOS = _huellas_estaticos()

@app.context_processor
def inyectar_url_for_versionado():
    """url_for('static', filename=...) en las plantillas agrega ?v=<huella>: si el archivo cambia, cambia la URL y se invalida la cache."""
    def url_for_v(endpoint, **valores):
        if endpoint == "static" and "v" not in valores:
            v = HUELLAS_ESTATICOS.get(valores.get("filename", ""))
            if v: valores["v"] = v
        return url_for(endpoint, **valores)
    return {"url_for": url_for_v}

@app.after_request
def cache_estaticos(resp):
    # Con ?v= la URL cambia cuando cambia el archivo, asi que se puede guardar sin revalidar.
    if request.endpoint == "static" and "v" in request.args and resp.status_code == 200:
        resp.cache_control.immutable = True
    return resp

# Contacto de la landing: UN solo lugar. Se cambia con las variables CONTACTO_EMAIL y CONTACTO_WHATSAPP
# (en Render: Environment). Si faltan o estan vacias, la landing NO muestra ese dato (nunca datos de relleno).
def datos_contacto():
    email = (os.environ.get("CONTACTO_EMAIL") or "").strip()
    whatsapp = (os.environ.get("CONTACTO_WHATSAPP") or "").strip()
    digitos = re.sub(r"[^0-9]", "", whatsapp)   # wa.me pide solo digitos, con codigo de pais y sin +
    if not digitos: whatsapp = ""
    asunto = "Quiero una demo de PeajeControl Go"
    return {
        "email": email,
        "whatsapp": whatsapp,
        "mailto": f"mailto:{email}?subject={quote(asunto)}" if email else "",
        "whatsapp_url": f"https://wa.me/{digitos}?text={quote(asunto)}" if whatsapp else "",
        "hay": bool(email or whatsapp),
        "prueba_url": f"https://wa.me/{digitos}?text={quote('Hola, quiero pedir mi prueba gratis de PeajeControl Go.')}" if whatsapp else "",
        # Un enlace por plan: WhatsApp con el plan nombrado; sin WhatsApp configurado, lleva a /demo.
        "planes": {n: (f"https://wa.me/{digitos}?text={quote(f'Hola, quiero pedir mi prueba gratis de PeajeControl Go: Plan {n} ({r}).')}" if whatsapp else "/demo")
                   for n, r in (("Chico", "hasta 25 unidades"), ("Mediano", "26 a 100 unidades"), ("Flota", "más de 100 unidades"))},
    }

@app.context_processor
def inyectar_contacto():
    return {"contacto": datos_contacto()}

# ================= MODO DEMO (solo lectura) =================
# La demo entra por /demo, sin registrarse, a la empresa de ejemplo (empresas.demo=1). Es una sesion con rol "demo".
# Seguridad: (1) LISTA BLANCA: en modo demo solo pasan las rutas de DEMO_PERMITIDAS y solo con GET/HEAD; todo lo demas
# (incluidas rutas que se agreguen en el futuro) se bloquea por defecto. (2) la base se abre en solo lectura. (3) vence a los 30 min.
DEMO_DURACION = 30 * 60
DEMO_AVISO = "En la demo no se modifica nada. ¿Querés probarlo con tus facturas?"
DEMO_PERMITIDAS = frozenset({
    "dashboard", "ver", "ver_archivo", "ver_factura", "movimientos", "importar", "flota", "gastos", "reportes",
    "descargar_archivo", "exportar", "exportar_gastos", "sin_match", "static", "landing", "salir", "demo_entrar",
    "privacidad", "terminos", "favicon"})
DEMO_LIMITES = {"entrada": (20, 3600), "excel": (5, 3600)}   # ingresos a /demo y exportaciones Excel: maximo por hora y por IP
USOS_DEMO = defaultdict(list)                                  # (tipo, ip) -> instantes de uso (en memoria, como INTENTOS)

def _ip_cliente():
    # Render agrega la IP real al FINAL de X-Forwarded-For: el ultimo valor es el confiable.
    return request.headers.get("X-Forwarded-For", "").split(",")[-1].strip() or request.remote_addr

def demo_excedido(tipo):
    """Cuenta un uso de `tipo` para la IP del visitante. True si ya se pasó del maximo por hora (y no lo cuenta)."""
    maximo, ventana = DEMO_LIMITES[tipo]
    clave, ahora = (tipo, str(_ip_cliente())), time.time()
    usos = [t for t in USOS_DEMO[clave] if ahora - t < ventana]
    if len(usos) >= maximo:
        USOS_DEMO[clave] = usos; return True
    usos.append(ahora); USOS_DEMO[clave] = usos
    if len(USOS_DEMO) > 5000:   # que la memoria no crezca sin tope
        for k in [k for k, v in USOS_DEMO.items() if not v or ahora - v[-1] >= ventana]: USOS_DEMO.pop(k, None)
    return False

def _volver():
    """A donde volver tras un POST (o un bloqueo del modo demo): la pagina de la que venia (si es de esta misma app) o el tablero."""
    ref = urlparse(request.referrer or "")
    # La barra invertida se descarta: los navegadores tratan "/\\sitio.com" como "//sitio.com" (redireccion externa).
    if ref.netloc == request.host and ref.path.startswith("/") and not ref.path.startswith("//") and "\\" not in ref.path:
        return ref.path + (("?" + ref.query) if ref.query else "")
    return "/"

@app.before_request
def modo_demo():
    if session.get("rol") != "demo":
        return None   # usuarios normales: esto no los toca
    if time.time() > session.get("demo_hasta", 0):
        session.clear()
        flash("La demo terminó (dura 30 minutos). ¿Querés probarlo con tus facturas?")
        return redirect("/")
    ep = request.endpoint
    if ep is None and request.url_rule is None and type(request.routing_exception).__name__ == "NotFound":
        return None   # ninguna ruta coincide: sale la pagina 404 amistosa (no hay nada que bloquear)
    if request.method in ("GET", "HEAD") and ep in DEMO_PERMITIDAS:
        if ep in ("exportar", "exportar_gastos") and demo_excedido("excel"):
            flash("Llegaste al máximo de exportaciones de la demo (5 por hora).")
            return redirect(_volver(), 303)
        return None
    flash(DEMO_AVISO)
    return redirect("/" if request.method in ("GET", "HEAD") else _volver(), 303)

@app.context_processor
def inyectar_demo():
    return {"es_demo": session.get("rol") == "demo"}

def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_hex(16)
    return session["_csrf"]

@app.context_processor
def inyectar_csrf():
    return {"csrf_token": csrf_token}

@app.before_request
def validar_csrf():
    if request.method == "POST":
        enviado, esperado = request.form.get("_csrf", ""), session.get("_csrf", "")
        if not esperado or not hmac.compare_digest(enviado, esperado):
            return "Solicitud inválida (CSRF). Recargá la página e intentá de nuevo.", 400

INTENTOS = defaultdict(list)  # clave (email o IP) -> instantes de logins fallidos
MAX_INTENTOS, VENTANA = 5, 300  # 5 fallos cada 5 minutos

def _claves_login(email):
    return ["e:" + email, "i:" + str(_ip_cliente())]

def _bloqueado(claves):
    ahora = time.time()
    for k in claves:
        INTENTOS[k] = [t for t in INTENTOS[k] if ahora - t < VENTANA]
        if len(INTENTOS[k]) >= MAX_INTENTOS: return True
    return False

# ================= BASE DE DATOS (SQLite en dev / PostgreSQL en produccion) =================
# Si existe DATABASE_URL (p.ej. la conexion de Supabase en Render) se usa PostgreSQL;
# si no, se cae a un archivo SQLite local. El resto del codigo es agnostico al motor.
DATABASE_URL = os.environ.get("DATABASE_URL")
USE_PG = bool(DATABASE_URL)
DB = os.environ.get("DB_PATH", "furlong.db")

if USE_PG:
    import psycopg2, psycopg2.extras, psycopg2.pool

    # Pool de conexiones tibias: evita re-conectar y re-hacer el handshake SSL en cada
    # request (clave porque la base esta lejos del servidor). Cada request toma una
    # conexion del pool y la devuelve; conserva las transacciones por request.
    _POOL = None
    def _get_pool():
        global _POOL
        if _POOL is None:
            kw = {"keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3}
            if "sslmode=" not in DATABASE_URL and not any(h in DATABASE_URL for h in ("localhost", "127.0.0.1")):
                kw["sslmode"] = "require"
            _POOL = psycopg2.pool.ThreadedConnectionPool(1, 5, DATABASE_URL, **kw)
        return _POOL

    class _Cur:
        """Envuelve un cursor de psycopg2 imitando la API de sqlite3 (fetchone/all, iter)."""
        def __init__(self, c): self._c = c
        def fetchone(self): return self._c.fetchone()
        def fetchall(self): return self._c.fetchall()
        def __iter__(self): return iter(self._c.fetchall())

    class PGConn:
        """Conexion PostgreSQL (tomada del pool) con la misma interfaz que se usa sobre sqlite3."""
        def __init__(self):
            self._conn = _get_pool().getconn()
            self._bad = False
            self._ro = False
        @staticmethod
        def _sql(sql):
            # psycopg2 usa % como marca de parametro: un % literal escrito a mano (ej. LIKE '%x%')
            # revienta con IndexError. Primero se duplican los % del SQL de entrada y recien despues
            # se cambian los ? por %s (en ese orden, para no escapar los %s que genera este metodo).
            return sql.replace("%", "%%").replace("?", "%s")
        def execute(self, sql, params=()):
            try:
                cur = self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
                cur.execute(self._sql(sql), params)
                return _Cur(cur)
            except (psycopg2.OperationalError, psycopg2.InterfaceError):
                self._bad = True; raise
        def executemany(self, sql, seq):
            try:
                # execute_batch manda las filas en bloques (1 viaje por bloque, no 1 por fila): con la
                # base remota, executemany tardaba >120s con ~800 filas y gunicorn mataba el worker.
                cur = self._conn.cursor()
                psycopg2.extras.execute_batch(cur, self._sql(sql), list(seq), page_size=500)
                cur.close()
            except (psycopg2.OperationalError, psycopg2.InterfaceError):
                self._bad = True; raise
        def executescript(self, sql):
            cur = self._conn.cursor(); cur.execute(sql); cur.close()
        def commit(self): self._conn.commit()
        def rollback(self):
            try: self._conn.rollback()
            except Exception: self._bad = True
        def solo_lectura(self):
            # Toda transaccion de esta conexion sera READ ONLY: la base rechaza cualquier escritura (modo demo).
            self._conn.rollback()   # set_session no se puede usar dentro de una transaccion
            self._conn.set_session(readonly=True); self._ro = True
        def close(self):
            # Devuelve la conexion al pool (o la descarta si quedo en mal estado).
            if self._ro:   # la conexion vuelve al pool: que no quede en solo lectura para el proximo request
                try: self._conn.rollback(); self._conn.set_session(readonly=False)
                except Exception: self._bad = True
            try: _get_pool().putconn(self._conn, close=self._bad)
            except Exception:
                try: self._conn.close()
                except Exception: pass

    INTEGRITY_ERRORS = (sqlite3.IntegrityError, psycopg2.IntegrityError)
else:
    INTEGRITY_ERRORS = (sqlite3.IntegrityError,)

def _conectar():
    if USE_PG:
        return PGConn()
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con

def db():
    if "db" not in g:
        g.db = _conectar()
        if has_request_context() and session.get("rol") == "demo":   # 2da barrera del modo demo: la base no deja escribir
            if USE_PG: g.db.solo_lectura()
            else: g.db.execute("PRAGMA query_only=ON")
    return g.db

@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d: d.close()

# Tablas que pertenecen a una empresa (multi-inquilino: cada fila lleva empresa_id).
TABLAS_TENANT = ("usuarios", "flota", "movimientos", "archivos", "resumenes", "gastos")

def _esquema():
    pk = "SERIAL PRIMARY KEY" if USE_PG else "INTEGER PRIMARY KEY"
    real = "DOUBLE PRECISION" if USE_PG else "REAL"
    return f"""
    CREATE TABLE IF NOT EXISTS empresas(id {pk}, nombre TEXT, creado TEXT, demo INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS usuarios(id {pk}, empresa_id INTEGER, email TEXT UNIQUE,
        clave TEXT, nombre TEXT, rol TEXT DEFAULT 'operador');
    CREATE TABLE IF NOT EXISTS flota(id {pk}, empresa_id INTEGER, tag TEXT, patente TEXT,
        dueno TEXT, equipo TEXT, estado TEXT, marca TEXT);
    CREATE TABLE IF NOT EXISTS movimientos(id {pk}, empresa_id INTEGER, fecha TEXT, tag TEXT,
        patente TEXT, concepto TEXT, monto {real}, dueno TEXT, equipo TEXT,
        verificado INTEGER DEFAULT 0, archivo TEXT, creado TEXT);
    CREATE TABLE IF NOT EXISTS archivos(id {pk}, empresa_id INTEGER, nombre TEXT, tipo TEXT,
        total_doc {real} DEFAULT 0, contenido TEXT, mime TEXT, creado TEXT, huella TEXT,
        total_pagar {real} DEFAULT 0, bonificacion {real} DEFAULT 0, emisor TEXT);
    CREATE TABLE IF NOT EXISTS resumenes(id {pk}, empresa_id INTEGER, archivo TEXT, banco TEXT,
        titular TEXT, periodo TEXT, vencimiento TEXT, total_resumen {real}, creado TEXT);
    CREATE TABLE IF NOT EXISTS gastos(id {pk}, empresa_id INTEGER, resumen_id INTEGER,
        fecha TEXT, concepto TEXT, categoria TEXT, monto {real});
    CREATE INDEX IF NOT EXISTS idx_mov_tag ON movimientos(tag);
    CREATE INDEX IF NOT EXISTS idx_flota_tag ON flota(tag);
    """

def _columnas(con, tabla):
    if USE_PG:
        rows = con.execute("SELECT column_name FROM information_schema.columns "
                           "WHERE table_schema='public' AND table_name=?", (tabla,)).fetchall()
        return {r["column_name"] for r in rows}
    return {r["name"] for r in con.execute(f"PRAGMA table_info({tabla})").fetchall()}

def _fix_archivos_unique(con):
    # Antes archivos.nombre era UNIQUE global. Con multi-empresa se quita: el mismo
    # nombre de archivo puede repetirse entre empresas distintas.
    if USE_PG:
        con.execute("ALTER TABLE archivos DROP CONSTRAINT IF EXISTS archivos_nombre_key")
        return
    for idx in con.execute("PRAGMA index_list(archivos)").fetchall():
        if idx["unique"]:
            cols = [c["name"] for c in con.execute(f"PRAGMA index_info({idx['name']})").fetchall()]
            if cols == ["nombre"]:
                con.execute("""CREATE TABLE archivos_new(id INTEGER PRIMARY KEY, empresa_id INTEGER,
                    nombre TEXT, tipo TEXT, total_doc REAL DEFAULT 0, contenido TEXT, mime TEXT, creado TEXT, huella TEXT,
                    total_pagar REAL DEFAULT 0, bonificacion REAL DEFAULT 0, emisor TEXT)""")
                tiene = _columnas(con, "archivos")   # copia solo las columnas que la tabla vieja ya tenia
                lc = ",".join(c for c in ("id", "empresa_id", "nombre", "tipo", "total_doc", "contenido", "mime", "creado",
                                          "huella", "total_pagar", "bonificacion", "emisor") if c in tiene)
                con.execute(f"INSERT INTO archivos_new({lc}) SELECT {lc} FROM archivos")
                con.execute("DROP TABLE archivos")
                con.execute("ALTER TABLE archivos_new RENAME TO archivos")
                break

# Columnas esperadas por tabla (sin id/empresa_id/email). CREATE TABLE IF NOT EXISTS no agrega
# columnas a tablas ya existentes, asi que las bases viejas se completan con _agregar_columnas.
# Todas NULLables (con DEFAULT cuando corresponde) para no romper filas existentes.
def _columnas_esperadas():
    real = "DOUBLE PRECISION" if USE_PG else "REAL"
    return {
        "empresas": [("demo", "INTEGER DEFAULT 0")],   # 1 = empresa de ejemplo de la demo online
        "usuarios": [("clave", "TEXT"), ("nombre", "TEXT"), ("rol", "TEXT DEFAULT 'operador'")],
        "flota": [("tag", "TEXT"), ("patente", "TEXT"), ("dueno", "TEXT"), ("equipo", "TEXT"),
                  ("estado", "TEXT"), ("marca", "TEXT")],
        "movimientos": [("fecha", "TEXT"), ("tag", "TEXT"), ("patente", "TEXT"), ("concepto", "TEXT"),
                        ("monto", real), ("dueno", "TEXT"), ("equipo", "TEXT"),
                        ("verificado", "INTEGER DEFAULT 0"), ("archivo", "TEXT"), ("creado", "TEXT")],
        "archivos": [("nombre", "TEXT"), ("tipo", "TEXT"), ("total_doc", real + " DEFAULT 0"),
                     ("contenido", "TEXT"), ("mime", "TEXT"), ("creado", "TEXT"), ("huella", "TEXT"),
                     ("total_pagar", real + " DEFAULT 0"), ("bonificacion", real + " DEFAULT 0"), ("emisor", "TEXT")],
        "resumenes": [("archivo", "TEXT"), ("banco", "TEXT"), ("titular", "TEXT"), ("periodo", "TEXT"),
                      ("vencimiento", "TEXT"), ("total_resumen", real), ("creado", "TEXT")],
        "gastos": [("resumen_id", "INTEGER"), ("fecha", "TEXT"), ("concepto", "TEXT"),
                   ("categoria", "TEXT"), ("monto", real)],
    }

def _agregar_columnas(con):
    # Idempotente: solo agrega lo que falta. Un fallo no corta el arranque.
    for tabla, cols in _columnas_esperadas().items():
        try:
            existentes = _columnas(con, tabla)
        except Exception as e:
            print(f"migrar: no se pudo leer columnas de {tabla}: {e}"); continue
        if not existentes:   # la tabla todavia no existe (se crea con _esquema): no hay nada que completar
            continue
        for col, tipo in cols:
            if col in existentes:
                continue
            try:
                con.execute(f"ALTER TABLE {tabla} ADD COLUMN {col} {tipo}")
                con.commit()
                print(f"migrar: agregada columna {tabla}.{col}")
            except Exception as e:
                try: con.rollback()
                except Exception: pass
                print(f"migrar: no se pudo agregar {tabla}.{col}: {e}")

def _indice_unico_huella(con):
    """Un mismo contenido (huella) no puede guardarse dos veces en la misma empresa, ni con cargas simultaneas.
    Indice unico PARCIAL (solo huellas no vacias): sirve igual en SQLite y PostgreSQL y es idempotente.
    Si la base ya trae duplicados, a los repetidos se les borra la huella (los datos se conservan) y se reintenta."""
    ddl = ("CREATE UNIQUE INDEX IF NOT EXISTS ux_arch_emp_huella ON archivos(empresa_id, huella) "
           "WHERE huella IS NOT NULL AND huella<>''")
    con.commit()
    try:
        con.execute(ddl); con.commit()
    except INTEGRITY_ERRORS:
        con.rollback()
        con.execute("""UPDATE archivos SET huella='' WHERE huella IS NOT NULL AND huella<>'' AND id NOT IN
            (SELECT MIN(id) FROM archivos WHERE huella IS NOT NULL AND huella<>'' GROUP BY empresa_id, huella)""")
        con.execute(ddl); con.commit()
        print("migrar: habia archivos duplicados; se les quito la huella a las copias para crear el indice unico")

def migrar(con):
    # Actualiza bases creadas antes de multi-empresa sin perder datos.
    for tabla in TABLAS_TENANT:
        if "empresa_id" not in _columnas(con, tabla):
            con.execute(f"ALTER TABLE {tabla} ADD COLUMN empresa_id INTEGER")
    _agregar_columnas(con)
    _fix_archivos_unique(con)
    # Indices por empresa (se crean recien aca, ya con la columna presente).
    con.execute("CREATE INDEX IF NOT EXISTS idx_mov_emp ON movimientos(empresa_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_arch_emp ON archivos(empresa_id, nombre)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_arch_huella ON archivos(empresa_id, huella)")
    _indice_unico_huella(con)
    # Indices para las pantallas pesadas (filtros por empresa + orden/agrupacion). Compatibles con SQLite y Postgres.
    for ddl in ("idx_mov_emp_id ON movimientos(empresa_id, id)",
                "idx_mov_emp_patente ON movimientos(empresa_id, patente)",
                "idx_flota_emp_tag ON flota(empresa_id, tag)",
                "idx_gastos_emp ON gastos(empresa_id, id)",
                "idx_gastos_resumen ON gastos(resumen_id)",
                "idx_res_emp ON resumenes(empresa_id)",
                "idx_usr_emp ON usuarios(empresa_id)"):
        con.execute("CREATE INDEX IF NOT EXISTS " + ddl)

def init_db():
    con = _conectar()
    con.executescript(_esquema())
    migrar(con)
    row = con.execute("SELECT id FROM empresas WHERE COALESCE(demo,0)=0 ORDER BY id LIMIT 1").fetchone()   # nunca la demo
    if row:
        emp_id = row["id"]
    else:
        emp_id = con.execute("INSERT INTO empresas(nombre,creado) VALUES(?,?) RETURNING id",
                             ("Administración", datetime.now().strftime("%d/%m/%Y"))).fetchone()["id"]
    # Asigna a la empresa por defecto cualquier dato preexistente (migracion).
    for tabla in TABLAS_TENANT:
        con.execute(f"UPDATE {tabla} SET empresa_id=? WHERE empresa_id IS NULL", (emp_id,))
    if not con.execute("SELECT 1 FROM usuarios").fetchone():
        # Instancia nueva: la clave del admin sale de ADMIN_PASSWORD o se genera y se imprime en el log.
        clave_admin = os.environ.get("ADMIN_PASSWORD")
        if not clave_admin:
            clave_admin = secrets.token_urlsafe(12)
            print(f"ADMIN INICIAL: admin@peajecontrol.com / {clave_admin}  (cambiala desde Configuracion)")
        con.execute("INSERT INTO usuarios(empresa_id,email,clave,nombre,rol) VALUES(?,?,?,?,?)",
                    (emp_id, "admin@peajecontrol.com", generate_password_hash(clave_admin),
                     "Administrador", "superadmin"))
    else:
        # El admin original pasa a superadmin (contempla el email viejo y el nuevo).
        con.execute("UPDATE usuarios SET rol='superadmin' WHERE email IN (?,?) AND rol='admin'",
                    ("admin@peajecontrol.com", "admin@transportefurlong.com.ar"))
    # Transicion de marca (idempotente): renombra el admin y la empresa por defecto viejos.
    if not con.execute("SELECT 1 FROM usuarios WHERE email='admin@peajecontrol.com'").fetchone():
        con.execute("UPDATE usuarios SET email='admin@peajecontrol.com', nombre='Administrador' "
                    "WHERE email='admin@transportefurlong.com.ar'")
    con.execute("UPDATE empresas SET nombre='Administración' WHERE nombre='Transporte Furlong'")
    con.commit(); con.close()

# ================= UTILIDADES =================
def norm_tag(v):
    s = re.sub(r"[^A-Z0-9]", "", str(v or "").upper())
    d = re.sub(r"[^0-9]", "", s)
    return d[-8:] if len(d) >= 8 else d

def norm_monto(v):
    """Dinero en coma argentina (40.000,00) o punto (9896.82). Acepta negativos y '$'."""
    if isinstance(v, (int, float)): return float(v)
    s = re.sub(r"[^\d.,\-]", "", str(v or ""))
    neg = s.startswith("-"); s = s.replace("-", "")
    if not s: return 0.0
    if "," in s and "." in s:   # el ultimo separador es el decimal
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:              # solo coma: decimal (salvo miles tipo 1,234,567)
        s = s.replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+", s) else s.replace(",", ".")
    elif "." in s:
        if s.count(".") > 1 or re.fullmatch(r"\d{1,3}\.\d{3}", s):   # 1.234.567 o .000 = miles
            s = s.replace(".", "")
    try: r = float(s)
    except ValueError: return 0.0
    return -r if neg else r

RE_FECHA = re.compile(r"\b(\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4})\b")

def fmt_fecha(v):
    if isinstance(v, datetime): return v.strftime("%d/%m/%Y")
    m = RE_FECHA.search(str(v or ""))
    if not m: return str(v or "").strip()[:10]
    d, mo, y = re.split(r"[/.\-]", m.group(1))
    if len(y) == 2: y = "20" + y
    try: return f"{int(d):02d}/{int(mo):02d}/{int(y):04d}"
    except ValueError: return m.group(1)

def pesos(n):
    return f"${n:,.2f}".replace(",", "@").replace(".", ",").replace("@", ".")

app.jinja_env.filters["pesos"] = pesos

KEYS = {
    "tag": ["NUMERO DE TAG", "NUMERO TAG", "NUMEROTAG", "NRO TAG", "N TAG", "TAG", "DISPOSITIVO"],
    "patente": ["PATENTE", "DOMINIO"],
    "dueno": ["RESPONSABLE DE USUARIO", "RESPONSABLE", "DUENO", "DUEÑO", "TITULAR"],
    "equipo": ["EQUIPOS", "EQUIPO"], "estado": ["ESTADO"], "marca": ["MARCA"],
    "fecha": ["FECHA"], "concepto": ["CONCEPTO", "DESCRIPCION", "ESTACION", "DETALLE", "PEAJE"],
    "monto": ["IMPORTE", "MONTO", "VALOR", "TOTAL"],
}

def leer_filas(archivo, campos=None, clave=None):
    """CSV/Excel -> filas. En Excel con varias hojas y `campos`/`clave`, usa la primera hoja
    cuyo encabezado contiene `clave` (si no hay ninguna, junta todas como antes)."""
    nombre = archivo.filename.lower()
    if nombre.endswith(".csv"):
        texto = archivo.read().decode("utf-8-sig", errors="replace")
        sep = ";" if texto.count(";") > texto.count(",") else ","
        return [row for row in csv.reader(io.StringIO(texto), delimiter=sep)]
    wb = load_workbook(archivo, read_only=True, data_only=True)
    hojas = [[list(row) for row in hoja.iter_rows(values_only=True)] for hoja in wb.worksheets]
    if campos and clave:
        for filas in hojas:
            mapa, _ = mapear_columnas(filas, campos)
            if mapa and clave in mapa: return filas
    return [f for filas in hojas for f in filas]

def mapear_columnas(filas, campos):
    for i, fila in enumerate(filas[:15]):
        celdas = [re.sub(r"[^A-ZÑ ]", "", str(c or "").upper().strip()) for c in fila]
        mapa = {}
        for campo in campos:   # la clave mas especifica (primera de KEYS) gana, sin importar la columna
            for k in KEYS[campo]:
                j = next((j for j, c in enumerate(celdas) if c and k in c and j not in mapa.values()), None)
                if j is not None:
                    mapa[campo] = j; break
        if len(mapa) >= 2:
            return mapa, i + 1
    return None, 0

# ================= EXTRACCION PDF (sin IA) =================
RE_MONTO = re.compile(r"\$?\s*\d{1,3}(?:\.\d{3})*,\d{2}|\$?\s*\d+,\d{2}")
RE_TOTAL_TARJETA = re.compile(r"(TOTAL\s+A\s+PAGAR|SALDO\s+ACTUAL|TOTAL\s+CONSUMOS|PAGO\s+TOTAL)\D*?([\d.,]+,\d{2})", re.I)
RE_PERIODO = re.compile(r"(CIERRE|PERIODO|RESUMEN)\D{0,20}(\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4})", re.I)
RE_VENC = re.compile(r"(VENCIMIENTO|VENCE|VTO)\D{0,20}(\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4})", re.I)
BANCOS = ["GALICIA", "SANTANDER", "BBVA", "MACRO", "NACION", "PROVINCIA", "ICBC", "HSBC",
          "PATAGONIA", "SUPERVIELLE", "CREDICOOP", "COMAFI", "ITAU", "CITI", "BIND", "HIPOTECARIO",
          "CIUDAD", "SANTA FE", "CORDOBA", "ENTRE RIOS", "SAN JUAN", "ROELA", "COLUMBIA",
          "BRUBANK", "UALA", "UALÁ", "MERCADO PAGO", "MERCADOPAGO", "REBA", "WILOBANK",
          "VISA", "MASTERCARD", "MAESTRO", "AMEX", "AMERICAN EXPRESS", "CABAL", "NARANJA", "CENCOSUD"]

class LecturaError(ValueError):
    """Error de lectura con mensaje pensado para el usuario (castellano, sin detalles tecnicos).
    Cualquier OTRA excepcion al leer un archivo es inesperada: se registra en el log y el usuario ve un aviso generico."""

def msg_no_leido(nombre):
    return f"No pudimos leer «{nombre}». Revisá que sea el formato correcto."

def texto_pdf(archivo):
    import pdfplumber
    texto = ""
    with pdfplumber.open(archivo) as pdf:
        for pag in pdf.pages:
            texto += (pag.extract_text() or "") + "\n"
    if len(texto.strip()) < 40 or texto.count("(cid:") * 7 > len(texto) * 0.3:
        raise LecturaError("El PDF parece escaneado o ilegible; subí el Excel/CSV del resumen.")
    return texto

def categorizar(desc):
    d = desc.upper()
    if any(k in d for k in ("PEAJE", "AUSA", "AUSOL", "AUTOPISTA", "TELEPASE", "TELEPEAJE", "AUBASA",
        "CORREDOR VIAL", "RICCHERI", "ILLIA", "DELLEPIANE", "ACCESO OESTE", "ACCESO NORTE",
        "CAMINOS DEL", "AUTOPISTAS DEL", "RUTAS DEL", "PANAMERICANA", "PASE URBANO")): return "PEAJE"
    if any(k in d for k in ("YPF", "AXION", "SHELL", "PUMA", "GNC", "COMBUSTIBLE", "NAFTA", "GASOIL",
        "REFINOR", "ESTACION DE SERVICIO", "LUBRICANTES YPF")): return "COMBUSTIBLE"
    if any(k in d for k in ("SERVICE", "TALLER", "REPUESTO", "GOMERIA", "NEUMATICO", "LUBRICANTE",
        "MECANIC", "FILTRO", "ACEITE", "AUTOELEVADOR", "CUBIERTA")): return "MANTENIMIENTO"
    return "GASTO"

# --- Lector de facturas de peaje: un lector por emisor (ver docs/FORMATOS_PEAJE.md) ---
# Dinero con dos estilos: coma argentina (40.000,00) o punto (9896.82). Siempre 2 decimales.
_MONTO = r"(?:-?\d{1,3}(?:\.\d{3})*,\d{2}|-?\d+[.,]\d{2})"
RE_MONTO_PEAJE = re.compile(r"(?<![\d.,])(?:" + _MONTO + r")(?![\d.,]*\d)")
RE_PASE_TAG = re.compile(r"\bSI(\d{8,14})(?:-[A-Z]{1,3})?\b")
RE_PATENTE = re.compile(r"\b(?:[A-Z]{2}\d{3}[A-Z]{2}|[A-Z]{3}\d{3})\b")
RE_CABECERA_DETALLE = re.compile(r"^\s*Cant(?:idad)?\b.*(?:Descripci[oó]n|Precio)", re.I)
RE_FIN_DETALLE = re.compile(r"^\s*(Su saldo|TOTAL|CAE\b|Por falta|SUBTOTAL|Subtotal|Total s/|Comprobante|La presente|\*Redondeo|Esta Agencia|Vencimiento)", re.I)
RE_SOLO_NUMEROS = re.compile(r"^[\d.,\s\-]*(?:Bs\.As\.|Total)?[\d.,\s\-]*$")

# (nombre, texto del encabezado en mayusculas sin tildes, modo de lectura)
EMISORES = [
    ("AUSA", r"AUTOPISTAS URBANAS", "tag"),
    ("AUSOL (Autopistas del Sol)", r"AUTOPISTAS DEL SOL", "tag_previo"),
    ("AUBASA", r"AUTOPISTAS DE BUENOS AIRES|IMPRESO POR AUBASA", "tag"),
    ("Autovia del Mercosur", r"AUTOVIA DEL MERCOSUR", "tag"),
    ("GCO (Grupo Concesionario del Oeste)", r"GRUPO CONCESIONARIO DEL OESTE", "tag"),
    ("CEAMSE (Oeste km 22)", r"C\.?E\.?A\.?M\.?S\.?E", "tag_previo"),
    ("Caminos de las Sierras", r"CAMINOS DE LAS SIERRAS", "patente"),
    ("AP01 Santa Fe", r"AUTOPISTA PROVINCIAL AP ?01|ESTANISLAO LOPEZ", "tag"),
]

def sin_tildes(t):
    return "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")

def norm_patente(v):
    return re.sub(r"[^A-Z0-9]", "", str(v or "").upper())

def detectar_emisor(texto):
    cab = sin_tildes(texto[:2500]).upper()
    for nombre, patron, modo in EMISORES:
        if re.search(patron, cab): return nombre, modo
    return None, "tag"

def _fecha_doc(texto):
    m = re.search(r"Fecha\s*:?\s*(\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4})", texto) or RE_FECHA.search(texto)
    return fmt_fecha(m.group(1)) if m else ""

def _neto_declarado(texto, emisor):
    """Subtotal neto (sin IVA) que declara la factura: primera cifra de la fila de totales."""
    neto = 0.0
    for linea in texto.split("\n"):
        if not RE_SOLO_NUMEROS.match(linea): continue
        toks = RE_MONTO_PEAJE.findall(linea)
        if len(toks) >= 4:
            i = 2 if emisor == "Caminos de las Sierras" else 0   # Caminos: Total s/desc | descuento | Subtotal
            neto = norm_monto(toks[i])
    return neto

RE_TOTAL_A_PAGAR = re.compile(r"TOTAL A PAGAR\s+(" + _MONTO + r")(?![\d.,]*\d)")

def _total_a_pagar(texto):
    """Importe final de la factura (con IVA e impuestos, bonificacion ya descontada). 0.0 si no lo declara."""
    lineas = texto.split("\n")
    total = 0.0
    for i, linea in enumerate(lineas):
        m = RE_TOTAL_A_PAGAR.search(linea)           # AUBASA, Mercosur, GCO, AP01 (ultima hoja)
        if m:
            total = norm_monto(m.group(1)); continue
        if linea.strip() == "Total":                  # AUSA: "Total" y debajo el importe
            if i + 1 < len(lineas):
                mt = RE_MONTO_PEAJE.fullmatch(lineas[i + 1].strip())
                if mt: total = norm_monto(mt.group(0))
        elif RE_SOLO_NUMEROS.match(linea):
            toks = RE_MONTO_PEAJE.findall(linea)
            if len(toks) >= 6:                        # CEAMSE / AUSOL: ultima cifra de la fila de totales
                total = norm_monto(toks[-1])
            elif len(toks) >= 4 and "Total" in linea:  # Caminos: "... Total 967922.86" (a veces con un solo decimal: "5119085.5")
                mc = re.search(r"Total\s+(\d+[.,]\d{1,2})\s*$", linea)
                total = norm_monto(mc.group(1)) if mc else norm_monto(toks[-1])
    return total

def _bonificacion(items, ajustes):
    """Suma (en positivo) de las bonificaciones de la factura, con o sin TAG."""
    b = sum(m for n, m in ajustes if re.search(r"BONIF|DESCUENTO", n, re.I))
    b += sum(i["monto"] for i in items if re.search(r"BONIF|DESCUENTO", i["concepto"], re.I) and i["monto"] < 0)
    return round(abs(b), 2)

def _fecha_en_texto(txt):
    """Fecha dd/mm/aa o dd/mm/aaaa dentro de un texto -> dd/mm/aaaa ('' si no hay)."""
    m = re.search(r"(\d{2})/(\d{2})/(\d{4}|\d{2})\b", txt or "")
    if not m: return ""
    a = m.group(3) if len(m.group(3)) == 4 else "20" + m.group(3)
    return f"{m.group(1)}/{m.group(2)}/{a}"

def _limpiar_concepto(seg):
    seg = re.sub(r"^\s*GASTOS ADMINISTRATIVOS\s+" + _MONTO + r"\s*", "", seg, flags=re.I)
    seg = re.sub(r"^\s*\d+\s+", "", seg)
    return re.sub(r"\s{2,}", " ", seg).strip(" -|$") or "Peaje"

def parsear_factura_peajes(archivo):
    """Lee una factura de peaje (PDF con texto). Devuelve dict: emisor, items, ajustes, neto, total_doc."""
    return analizar_texto_peajes(texto_pdf(archivo))

def analizar_texto_peajes(texto):
    emisor, modo = detectar_emisor(texto)
    fecha_doc = _fecha_doc(texto)
    items, ajustes = [], []
    en_detalle, tag_actual = False, None
    for linea in texto.split("\n"):
        if RE_CABECERA_DETALLE.match(linea):
            en_detalle = True; continue
        if en_detalle and RE_FIN_DETALLE.match(linea):
            en_detalle = False; continue
        if not en_detalle: continue
        if modo == "patente":
            m = re.match(r"^\s*(\d+)\s*-\s*([A-Z0-9]{6,7})\s*-\s*(.*?)\s+" + _MONTO + r"\s+\(\d+[.,]\d+\)\s+(" + _MONTO + r")\s*$", linea)
            if m:
                items.append({"fecha": fecha_doc, "tag": "", "patente": norm_patente(m.group(2)),
                              "concepto": m.group(3)[:80], "monto": norm_monto(m.group(4)), "cantidad": int(m.group(1))})
                continue
            # Linea sin patente (descuento por promocion, o un cargo suelto como un resarcimiento): tambien suma al total del documento.
            ml = re.match(r"^\s*(\d+)\s*-\s*(.*?)\s+" + _MONTO + r"\s+\(\d+[.,]\d+\)\s+(" + _MONTO + r")\s*$", linea)
            if ml:
                desc, monto = re.sub(r"^\s*-\s*", "", ml.group(2)).strip(), norm_monto(ml.group(3))
                if monto < 0 or re.search(r"DESC|BONIF", desc, re.I):
                    ajustes.append((desc, monto))
                elif monto != 0:
                    items.append({"fecha": _fecha_en_texto(desc) or fecha_doc, "tag": "", "patente": "",
                                  "concepto": desc[:80], "monto": monto, "cantidad": int(ml.group(1))})
            continue
        if modo == "tag_previo":
            mt = re.match(r"^\s*SI(\d{8,14})\b", linea)
            if mt:
                tag_actual = norm_tag(mt.group(1)); continue
            md = re.match(r"^\s*(\d+)\s+(.+?)\s+(" + _MONTO + r")\s*$", linea) or \
                 re.match(r"^\s*()(GASTOS ADMINISTRATIVOS.*?)\s+(" + _MONTO + r")\s*$", linea, re.I)
            if md:
                monto = norm_monto(md.group(3))
                if tag_actual and md.group(1):
                    if monto != 0:
                        items.append({"fecha": fecha_doc, "tag": tag_actual, "concepto": md.group(2)[:80],
                                      "monto": monto, "cantidad": int(md.group(1))})
                else:
                    ajustes.append((md.group(2), monto))
            continue
        # modo "tag": el importe de cada pase es el numero que sigue a su TAG (hay varios pases por linea)
        ms = list(RE_PASE_TAG.finditer(linea))
        ini = 0
        for k, mt in enumerate(ms):
            resto = linea[mt.end():]
            ma = re.match(r"\s*(" + _MONTO + r")(?![\d.,]*\d)", resto)
            if not ma: continue
            seg = linea[ini:mt.start()]
            gm = re.match(r"^\s*GASTOS ADMINISTRATIVOS\s+(" + _MONTO + r")", seg, re.I)
            if gm: ajustes.append(("GASTOS ADMINISTRATIVOS", norm_monto(gm.group(1))))
            q = re.match(r"^\s*(?:GASTOS ADMINISTRATIVOS\s+" + _MONTO + r"\s*)?(\d+)\s", seg, re.I)
            monto = norm_monto(ma.group(1))
            ini = mt.end() + ma.end()
            if monto == 0: continue
            items.append({"fecha": fecha_doc, "tag": norm_tag(mt.group(1)), "concepto": _limpiar_concepto(seg)[:80],
                          "monto": monto, "cantidad": int(q.group(1)) if q else 1})
        if not ms:
            # El importe puede traer el menos AL FINAL ("6.044,83-"), como la bonificacion de AUSA.
            ma = re.match(r"^\s*(?:\d+\s+)?([A-Za-zÁÉÍÓÚÑ][^\d]*?)\s+(" + _MONTO + r")(-?)\s*$", linea)
            if ma and re.search(r"GASTOS|BONIF|DESC|AJUSTE|REDONDEO", ma.group(1), re.I):
                monto = norm_monto(ma.group(2))
                ajustes.append((ma.group(1).strip(), -abs(monto) if ma.group(3) else monto))
    neto = _neto_declarado(texto, emisor)
    # AUSA: el AJUSTE CONTRIBUCION ESPECIAL va como "No gravado", fuera del neto de pases.
    aj = sum(m for n, m in ajustes if "CONTRIBUCION" not in n.upper())
    return {"emisor": emisor, "items": items, "ajustes": ajustes, "neto": neto,
            "total_doc": round(neto - aj, 2) if neto else 0.0,
            "total_pagar": _total_a_pagar(texto), "bonificacion": _bonificacion(items, ajustes)}

def parsear_pdf_peajes(archivo):
    r = parsear_factura_peajes(archivo)
    if not r["emisor"] and not r["items"]:
        raise LecturaError("no reconozco el emisor de este PDF (no es una factura de peaje conocida).")
    return r["items"], r["total_doc"], r["emisor"], r["total_pagar"], r["bonificacion"]

def parsear_pdf_tarjeta(archivo):
    texto = texto_pdf(archivo)
    tu = texto.upper()
    banco = next((b for b in BANCOS if b in tu), "Banco")
    titular = ""
    for pat in (r"TITULAR\W{0,5}([A-ZÑÁÉÍÓÚ][A-ZÑÁÉÍÓÚ ,.]{3,40})",
                r"SR[A]?\.?\W{1,3}([A-ZÑÁÉÍÓÚ][A-ZÑÁÉÍÓÚ ,.]{3,40})"):
        m = re.search(pat, tu)
        if m:
            titular = re.sub(r"\s{2,}", " ", m.group(1)).strip(" ,.").title()
            break
    m = RE_PERIODO.search(texto)
    periodo = fmt_fecha(m.group(2)) if m else (fmt_fecha(RE_FECHA.search(texto).group(1)) if RE_FECHA.search(texto) else "")
    m = RE_VENC.search(texto)
    venc = fmt_fecha(m.group(2)) if m else "-"
    total = 0.0
    for m in RE_TOTAL_TARJETA.finditer(texto):
        total = max(total, norm_monto(m.group(2)))
    items = []
    for linea in texto.split("\n"):
        lu = linea.upper()
        if any(p in lu for p in ("TOTAL", "SALDO", "PAGO MINIMO", "CIERRE", "VENCIMIENTO", "CUIT", "LIMITE", "TASA", "INTERES")):
            continue
        f = RE_FECHA.search(linea); montos = RE_MONTO.findall(linea)
        if not f or not montos: continue
        monto = norm_monto(montos[-1])
        if monto <= 0: continue
        desc = re.sub(r"\s{2,}", " ", RE_MONTO.sub("", RE_FECHA.sub("", linea))).strip(" -|$*")
        if len(desc) < 3: continue
        items.append({"fecha": fmt_fecha(f.group(1)), "concepto": desc[:80],
                      "categoria": categorizar(desc), "monto": monto})
    return {"banco": banco.title(), "titular": titular, "periodo": periodo,
            "vencimiento": venc, "total": total}, items

def extraer_items_peajes(arch, contenido):
    if arch.filename.lower().endswith(".pdf"):
        return parsear_pdf_peajes(io.BytesIO(contenido))
    arch.seek(0)
    campos = ["fecha", "tag", "patente", "concepto", "monto"]
    filas = leer_filas(arch, campos, "monto")
    mapa, inicio = mapear_columnas(filas, campos)
    if not mapa or "monto" not in mapa:
        raise LecturaError("no se detectaron las columnas (se necesita al menos IMPORTE/MONTO).")
    items = []
    for fila in filas[inicio:]:
        get = lambda c: fila[mapa[c]] if c in mapa and mapa[c] < len(fila) else ""
        monto = norm_monto(get("monto"))
        if monto == 0: continue
        items.append({"fecha": fmt_fecha(get("fecha")), "tag": norm_tag(get("tag")),
                      "patente": str(get("patente") or "").strip().upper(),
                      "concepto": str(get("concepto") or "Peaje").strip(), "monto": monto})
    return items, 0.0, "Excel/CSV", 0.0, 0.0

def guardar_archivo(nombre, tipo, total_doc, contenido, mime, huella="", total_pagar=0.0, bonificacion=0.0, emisor=""):
    """Guarda el archivo original. Nunca pisa otro: el nombre ya llega libre (ver nombre_libre)."""
    b64 = base64.b64encode(contenido).decode() if contenido else ""
    db().execute("""INSERT INTO archivos(empresa_id,nombre,tipo,total_doc,contenido,mime,creado,huella,total_pagar,bonificacion,emisor)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (emp(), nombre, tipo, total_doc, b64, mime, datetime.now().strftime("%d/%m/%Y %H:%M"), huella,
         total_pagar or 0, bonificacion or 0, emisor or ""))

def huella_de(contenido):
    return hashlib.sha256(contenido or b"").hexdigest()

def _cantidad_registros(d, tipo, nombre):
    """Cuantos movimientos (o gastos) quedaron ligados a ese archivo en esta empresa."""
    if tipo == "Peajes":
        sql = "SELECT COUNT(*) n FROM movimientos WHERE empresa_id=? AND archivo=?"
    else:
        sql = ("SELECT COUNT(*) n FROM gastos g JOIN resumenes r ON r.id=g.resumen_id "
               "WHERE g.empresa_id=? AND r.archivo=?")
    return d.execute(sql, (emp(), nombre)).fetchone()["n"]

def buscar_duplicado(d, tipo, nombre, huella, total_doc, cantidad):
    """Devuelve el archivo ya cargado en ESTA empresa con el mismo contenido (o None).
    Archivos viejos sin huella: se considera el mismo si coinciden nombre + total + cantidad."""
    E = emp()
    filas = d.execute("""SELECT id,nombre,total_doc,huella,creado FROM archivos WHERE empresa_id=? AND tipo=?
        AND (huella=? OR ((huella IS NULL OR huella='') AND nombre=?)) ORDER BY id""",
        (E, tipo, huella, nombre)).fetchall()
    for f in filas:
        cant = _cantidad_registros(d, tipo, f["nombre"])
        if cant == 0:   # quedo huerfano (se borraron sus registros): no cuenta, se limpia
            d.execute("DELETE FROM archivos WHERE id=? AND empresa_id=?", (f["id"], E)); continue
        if f["huella"] or (abs((f["total_doc"] or 0) - (total_doc or 0)) < 1 and cant == cantidad):
            return f
    return None

def nombre_libre(d, nombre):
    """Si ya hay otro archivo (de otro contenido) con ese nombre en la empresa, devuelve 'nombre (2).ext'."""
    E = emp()
    def ocupado(n):
        return any(d.execute(f"SELECT 1 FROM {t} WHERE empresa_id=? AND {c}=? LIMIT 1", (E, n)).fetchone()
                   for t, c in (("archivos", "nombre"), ("movimientos", "archivo"), ("resumenes", "archivo")))
    if not ocupado(nombre):
        return nombre
    base, ext = os.path.splitext(nombre); i = 2
    while ocupado(f"{base} ({i}){ext}"):
        i += 1
    return f"{base} ({i}){ext}"

def aviso_duplicado(nombre, previo):
    dia = (previo["creado"] or "")[:5]   # "DD/MM" de "DD/MM/AAAA HH:MM"
    cuando = f" (el {dia})" if dia else ""
    return f"«{nombre}» ya estaba cargado{cuando}. No se duplicó."

# ================= AUTENTICACION =================
def emp():
    """Empresa (inquilino) del usuario logueado. Toda consulta de datos se filtra por esto."""
    return session.get("empresa_id")

MIN_CLAVE = 8
MSG_CLAVE = f"La clave debe tener al menos {MIN_CLAVE} caracteres."

def es_admin():
    return session.get("rol") in ("admin", "superadmin")

@app.context_processor
def inyectar_rol():
    return {"es_admin": es_admin()}

def _huella_clave(hash_clave):
    """Marca corta de la clave guardada: si la clave cambia, las sesiones abiertas con la clave vieja dejan de valer."""
    return hashlib.sha256((hash_clave or "").encode()).hexdigest()[:16]

PUBLICAS = ("login", "static", "landing", "dashboard", "demo_entrar", "privacidad", "terminos", "favicon")

@app.before_request
def requiere_login():
    # "dashboard" es la raiz "/": sin sesion muestra la landing (ver dashboard()); con sesion, el tablero.
    ep = request.endpoint
    if ep is None:
        return None   # ninguna ruta coincide (404/405): sale la pagina amigable, sin redirigir al login
    if not session.get("uid"):
        return None if ep in PUBLICAS else redirect("/login")
    if session.get("rol") == "demo" or ep in PUBLICAS + ("salir",):
        return None
    # Revalida la sesion contra la base en cada request (una consulta por clave primaria): si el usuario o su empresa
    # ya no existen, o le cambiaron la clave, se cierra la sesion; el rol y la empresa se toman SIEMPRE de la base.
    u = db().execute("""SELECT u.rol, u.nombre, u.email, u.empresa_id, u.clave, e.id eid FROM usuarios u
        LEFT JOIN empresas e ON e.id=u.empresa_id WHERE u.id=?""", (session["uid"],)).fetchone()
    ck = _huella_clave(u["clave"]) if u else None
    if not u or u["eid"] is None or u["rol"] == "demo" or session.get("ck", ck) != ck:
        session.clear()
        flash("Tu sesión ya no es válida. Iniciá sesión de nuevo.")
        return redirect("/login")
    actual = dict(rol=u["rol"], empresa_id=u["empresa_id"], nombre=u["nombre"], email=u["email"], ck=ck)
    if any(session.get(k) != v for k, v in actual.items()):
        session.update(actual)

@app.route("/landing")
def landing():
    return render_template("landing.html")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        claves = _claves_login(email)
        if _bloqueado(claves):
            flash("Demasiados intentos fallidos. Esperá 5 minutos e intentá de nuevo.")
            return render_template("login.html"), 429
        u = db().execute("SELECT * FROM usuarios WHERE email=?", (email,)).fetchone()
        if u and u["rol"] != "demo" and check_password_hash(u["clave"], request.form.get("clave", "")):   # "demo" no entra por aca
            for k in claves: INTENTOS.pop(k, None)
            session.clear()  # anti session-fixation
            session.permanent = True
            session.update(uid=u["id"], email=u["email"], nombre=u["nombre"],
                           rol=u["rol"], empresa_id=u["empresa_id"], ck=_huella_clave(u["clave"]))
            return redirect("/")
        for k in claves: INTENTOS[k].append(time.time())
        flash("Credenciales inválidas.")
    return render_template("login.html")

@app.route("/salir")
def salir():
    era_demo = session.get("rol") == "demo"
    session.clear(); return redirect("/" if era_demo else "/login")

@app.route("/demo")
def demo_entrar():
    """Entrada publica a la demo: sesion de solo lectura (rol "demo") atada a la empresa de ejemplo."""
    if session.get("uid") and session.get("rol") != "demo":
        flash("Ya tenés una sesión iniciada. Salí de tu cuenta para ver la demo."); return redirect("/")
    if demo_excedido("entrada"):
        flash("Demasiados ingresos a la demo desde tu red. Probá de nuevo en un rato o pedí tu prueba.")
        return render_template("login.html"), 429
    e = db().execute("SELECT id FROM empresas WHERE demo=1 ORDER BY id LIMIT 1").fetchone()
    if not e:
        app.logger.error("demo: no existe la empresa de ejemplo (python app.py sembrar-demo)")
        return "La demo no está disponible por el momento.", 503
    session.clear()   # anti session-fixation
    session.update(uid="demo", email="", nombre="Demo", rol="demo", empresa_id=e["id"],
                   demo_hasta=time.time() + DEMO_DURACION)
    return redirect(url_for("dashboard"))

@app.errorhandler(413)
def archivo_muy_grande(_):
    mb = app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024)
    return f"Lo que subiste supera el límite permitido ({mb} MB por envío). Dividilo en partes o comprimilo.", 413

# ================= PAGINAS LEGALES, ICONO, PAGINAS DE ERROR Y REGISTRO DE ERRORES =================
LEGAL_ACTUALIZADO = "16 de noviembre de 2026"   # cambiar cada vez que se edite el texto de /privacidad o /terminos

@app.context_processor
def inyectar_legal():
    """Datos del responsable para /privacidad y /terminos. Domicilio y CUIT salen de variables de entorno OPCIONALES
    (LEGAL_DOMICILIO, LEGAL_CUIT): si faltan, la pagina no los muestra (nunca datos inventados)."""
    return {"legal": {"actualizado": LEGAL_ACTUALIZADO,
                      "domicilio": (os.environ.get("LEGAL_DOMICILIO") or "").strip(),
                      "cuit": (os.environ.get("LEGAL_CUIT") or "").strip()}}

@app.route("/privacidad")
def privacidad():
    return render_template("privacidad.html")

@app.route("/terminos")
def terminos():
    return render_template("terminos.html")

@app.route("/favicon.ico")
def favicon():
    return send_from_directory(os.path.join(app.static_folder, "img"), "favicon.ico", max_age=86400)

def pagina_error(codigo, titulo, texto):
    """Pagina de error amigable (con o sin sesion, tambien en la demo). Si hasta la plantilla falla, texto simple."""
    try:
        return render_template("error.html", codigo=codigo, titulo=titulo, texto=texto), codigo
    except Exception:
        return (f"<!doctype html><meta charset=utf-8><title>{titulo}</title><h1>{titulo}</h1><p>{texto}</p>"
                f"<p><a href=\"/\">Volver al inicio</a></p>"), codigo

@app.errorhandler(404)
def error_404(_):
    return pagina_error(404, "No encontramos esa página", "La dirección puede estar mal escrita o la página ya no existe.")

@app.errorhandler(405)
def error_405(_):
    return pagina_error(405, "Esa acción no está disponible", "Volvé al inicio y probá de nuevo desde ahí.")

@app.errorhandler(429)
def error_429(_):
    return pagina_error(429, "Demasiados intentos", "Esperá unos minutos y volvé a probar.")

@app.errorhandler(500)
def error_500(_):
    # El detalle ya quedo en el log (Flask lo registra antes de llegar acá, con el formato de abajo).
    return pagina_error(500, "Algo salió mal de nuestro lado", "El problema quedó registrado. Probá de nuevo en unos minutos.")

# --- Registro de errores: va a stderr (los logs de Render). Cada linea lleva fecha, metodo, ruta (sin parametros),
# usuario y empresa (solo numeros internos, nunca correos ni datos cargados) y se tapan URLs con clave y claves sueltas. ---
import logging
from flask.logging import default_handler

class _ContextoRequest(logging.Filter):
    def filter(self, r):
        enreq = has_request_context()
        r.metodo = request.method if enreq else "-"
        r.ruta = request.path if enreq else "-"
        r.uid = session.get("uid", "-") if enreq else "-"
        r.empresa = session.get("empresa_id", "-") if enreq else "-"
        return True

class _FormatoSeguro(logging.Formatter):
    _SECRETOS = ((re.compile(r"([a-z][a-z0-9+.\-]*://)[^/\s:@]+:[^@\s]+@", re.I), r"\1***:***@"),
                 (re.compile(r"(password|passwd|pwd|clave|secret|token|api[_-]?key)(\s*[=:]\s*)\S+", re.I), r"\1\2***"))
    def format(self, record):
        texto = super().format(record)
        for rx, reemplazo in self._SECRETOS:
            texto = rx.sub(reemplazo, texto)
        return texto

def configurar_logs():
    app.logger.removeHandler(default_handler)
    h = logging.StreamHandler(sys.stderr)
    h.addFilter(_ContextoRequest())
    h.setFormatter(_FormatoSeguro("%(asctime)s %(levelname)s %(metodo)s %(ruta)s uid=%(uid)s empresa=%(empresa)s | %(message)s",
                                  "%Y-%m-%d %H:%M:%S"))
    app.logger.addHandler(h)
    app.logger.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
    app.logger.propagate = False

configurar_logs()

def xl(v):
    """Anti inyeccion de formulas: un texto que empieza con = + - @ (o control) se prefija con comilla."""
    if isinstance(v, str) and v and (v[0] in "=+-@" or ord(v[0]) < 32):
        return "'" + v
    return v

# ================= 1) TABLERO =================
@app.route("/")
def dashboard():
    if not session.get("uid"):   # visita sin sesion: se ve la landing (en la misma direccion, para compartir el link)
        return render_template("landing.html")
    d = db(); E = emp()
    kpi = d.execute("""SELECT COUNT(*) n, COALESCE(SUM(monto),0) total,
        COUNT(DISTINCT NULLIF(patente,'')) patentes, COUNT(DISTINCT NULLIF(dueno,'')) duenos,
        COALESCE(SUM(verificado),0) ok FROM movimientos WHERE empresa_id=?""", (E,)).fetchone()
    top = d.execute("""SELECT COALESCE(NULLIF(dueno,''),'Sin asignar') dueno, SUM(monto) t,
        COUNT(*) n FROM movimientos WHERE empresa_id=? GROUP BY 1 ORDER BY t DESC LIMIT 10""", (E,)).fetchall()
    dist = d.execute("""SELECT CASE WHEN verificado=1 THEN 'Verificados en flota'
        ELSE 'Sin match de TAG' END k, COUNT(*) n, SUM(monto) t FROM movimientos
        WHERE empresa_id=? GROUP BY 1""", (E,)).fetchall()
    ult = d.execute(SEL_MOV + " WHERE m.empresa_id=? ORDER BY m.id DESC LIMIT 20", (E,)).fetchall()
    maximo = max([r["t"] for r in top], default=1)
    pagar = d.execute("""SELECT COALESCE(SUM(total_pagar),0) tp, COALESCE(SUM(bonificacion),0) bon, COUNT(*) n
        FROM archivos WHERE empresa_id=? AND tipo='Peajes' AND total_pagar>0""", (E,)).fetchone()   # lo que dicen las facturas
    return render_template("dashboard.html", kpi=kpi, top=top, dist=dist, ult=ult, maximo=maximo, pagar=pagar,
                           hay_sin_match=any('Sin' in r['k'] for r in dist))

# --- Trazabilidad: cada movimiento sale con el id del archivo (factura) del que viene ---
SEL_MOV = ("SELECT m.*, a.id archivo_id FROM movimientos m LEFT JOIN archivos a "
           "ON a.empresa_id=m.empresa_id AND a.nombre=m.archivo")
MOV_POR_PAGINA = 50

def _entero(v, defecto=1):
    """Entero positivo de hasta 9 digitos ASCII, o `defecto`. (str.isdigit acepta '²' y int() revienta: daba error 500.)"""
    v = str(v or "")
    return int(v) if re.fullmatch(r"[0-9]{1,9}", v) else defecto

def paginar(total, por=MOV_POR_PAGINA):
    """(pagina, paginas, offset) a partir de ?p=, igual que /flota."""
    pagina = max(_entero(request.args.get("p")), 1)
    paginas = max((total + por - 1) // por, 1)
    pagina = min(pagina, paginas)
    return pagina, paginas, (pagina - 1) * por

def cond_busqueda(q):
    """Condicion de busqueda libre sobre movimientos (alias m)."""
    if not q: return [], []
    return ["(m.tag LIKE ? OR m.patente LIKE ? OR m.dueno LIKE ? OR m.concepto LIKE ?)"], [f"%{q}%"] * 4

# Detalle por tipo: (titulo, condicion SQL sobre alias m, args, orden, a donde vuelve)
def filtro_detalle(tipo, arg):
    if tipo == "dueno":
        if arg == "Sin asignar":
            return "Detalle: Sin asignar", "(m.dueno IS NULL OR m.dueno='')", [], "m.monto DESC, m.id", "/movimientos?vista=responsable"
        return f"Detalle: {arg}", "m.dueno=?", [arg], "m.monto DESC, m.id", "/movimientos?vista=responsable"
    if tipo == "vehiculo":
        if arg == "S/D":
            return "Vehículo S/D (sin patente)", "(m.patente IS NULL OR m.patente='')", [], "m.id DESC", "/movimientos?vista=vehiculo"
        return f"Vehículo: {arg}", "m.patente=?", [arg], "m.id DESC", "/movimientos?vista=vehiculo"
    if tipo == "factura":
        return f"Factura: {arg}", "m.archivo=?", [arg], "m.id", "/reportes"
    if tipo == "verificados":
        return "Verificados en flota", "m.verificado=1", [], "m.id DESC", "/"
    if tipo == "sinmatch":
        return "Sin match de TAG", "(m.verificado=0 OR m.verificado IS NULL)", [], "m.id DESC", "/"
    if tipo == "monto":
        return "Monto total", "1=1", [], "m.monto DESC, m.id", "/"
    return "Operaciones", "1=1", [], "m.id DESC", "/"

# --- Paginas de detalle standalone (abribles en otra pestaña, con paginado y filtros por URL) ---
# /ver/<tipo>?v=<valor>&q=<busqueda>&p=<pagina>
# tipos: monto, operaciones, verificados, sinmatch (listas) | camiones, duenos (agrupados)
#        dueno, vehiculo, factura (v=nombre; vehiculo v=S/D son los movimientos sin patente)
@app.route("/ver/<tipo>")
def ver(tipo):
    TIPOS = ("monto", "operaciones", "verificados", "sinmatch", "camiones", "duenos", "dueno", "vehiculo", "factura")
    if tipo not in TIPOS: abort(404)
    d = db(); E = emp()
    arg = request.args.get("v", "").strip()
    q = request.args.get("q", "").strip()
    if tipo in ("camiones", "duenos"):
        if tipo == "camiones":
            titulo, volver = "Camiones activos", "/"
            cond, key, sub = "patente IS NOT NULL AND patente<>''", "patente", "MAX(dueno)"
            enlace = "vehiculo"
        else:
            titulo, volver = "Responsables", "/"
            cond, key, sub = "dueno IS NOT NULL AND dueno<>''", "dueno", "COUNT(DISTINCT patente)"
            enlace = "dueno"
        total = d.execute(f"SELECT COUNT(DISTINCT {key}) n FROM movimientos WHERE empresa_id=? AND {cond}", (E,)).fetchone()["n"]
        pagina, paginas, off = paginar(total)
        grupos = d.execute(f"""SELECT {key} g, COUNT(*) n, SUM(monto) t, {sub} sub FROM movimientos
            WHERE empresa_id=? AND {cond} GROUP BY {key} ORDER BY t DESC, {key} LIMIT ? OFFSET ?""",
            (E, MOV_POR_PAGINA, off)).fetchall()
        return render_template("detalle.html", modo="grupo", titulo=titulo, volver=volver, tipo=tipo, enlace=enlace,
                               grupos=grupos, total=total, pagina=pagina, paginas=paginas, por_pagina=MOV_POR_PAGINA,
                               arg=arg, q=q, archivo=None, resumen=None, movs=[])
    titulo, cond, args, orden, volver = filtro_detalle(tipo, arg)
    cq, aq = cond_busqueda(q)
    where = " WHERE m.empresa_id=? AND " + " AND ".join([cond] + cq)
    args = [E] + args + aq
    resumen = d.execute("SELECT COUNT(*) n, COALESCE(SUM(m.monto),0) t FROM movimientos m" + where, args).fetchone()
    pagina, paginas, off = paginar(resumen["n"])
    movs = d.execute(SEL_MOV + where + f" ORDER BY {orden} LIMIT ? OFFSET ?", args + [MOV_POR_PAGINA, off]).fetchall()
    archivo = None
    if tipo == "factura":
        archivo = d.execute("SELECT id,nombre,tipo,total_doc,total_pagar,bonificacion,mime,creado FROM archivos WHERE empresa_id=? AND nombre=?",
                            (E, arg)).fetchone()
    return render_template("detalle.html", modo="detalle", titulo=titulo, volver=volver, tipo=tipo, enlace="",
                           movs=movs, grupos=[], total=resumen["n"], resumen=resumen, pagina=pagina, paginas=paginas,
                           por_pagina=MOV_POR_PAGINA, arg=arg, q=q, archivo=archivo)

# --- Ver la factura (PDF) guardada, inline en el navegador ---
def _servir_archivo(fila):
    if not fila or not fila["contenido"]:
        return None
    try:
        data = base64.b64decode(fila["contenido"])
    except Exception:
        return None
    mime = fila["mime"] or "application/octet-stream"
    es_pdf = mime == "application/pdf"
    resp = send_file(io.BytesIO(data), mimetype=mime, as_attachment=not es_pdf, download_name=fila["nombre"])
    if es_pdf:
        # Se puede mostrar embebido (iframe/embed) solo desde la propia app.
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        resp.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'"
    resp.headers["Cache-Control"] = "private, no-store"
    return resp

@app.route("/archivo/<int:aid>")
def ver_archivo(aid):
    r = db().execute("SELECT nombre,mime,contenido FROM archivos WHERE id=? AND empresa_id=?", (aid, emp())).fetchone()
    return _servir_archivo(r) or ("Archivo no disponible.", 404)

@app.route("/factura/<path:nombre>")
def ver_factura(nombre):
    r = db().execute("SELECT nombre,mime,contenido FROM archivos WHERE nombre=? AND empresa_id=?", (nombre, emp())).fetchone()
    return _servir_archivo(r) or ("Archivo no disponible.", 404)

@app.route("/movimientos")
def movimientos():
    q = request.args.get("q", "").strip()
    dueno = request.args.get("dueno", "").strip()
    vista = request.args.get("vista", "detalle")
    d = db(); E = emp()
    if vista == "vehiculo":
        grupos = d.execute("""SELECT COALESCE(NULLIF(patente,''),'S/D') g, COUNT(*) n,
            SUM(monto) t, MAX(dueno) sub FROM movimientos WHERE empresa_id=? GROUP BY 1 ORDER BY t DESC""", (E,)).fetchall()
        return render_template("movimientos.html", vista=vista, grupos=grupos, q=q, movs=[], etiqueta="Vehículo")
    if vista == "responsable":
        grupos = d.execute("""SELECT COALESCE(NULLIF(dueno,''),'Sin asignar') g, COUNT(*) n,
            SUM(monto) t, COUNT(DISTINCT patente) sub FROM movimientos WHERE empresa_id=? GROUP BY 1 ORDER BY t DESC""", (E,)).fetchall()
        return render_template("movimientos.html", vista=vista, grupos=grupos, q=q, movs=[], etiqueta="Responsable")
    filtro = request.args.get("filtro", "")
    args, conds = [E], ["m.empresa_id=?"]
    cq, aq = cond_busqueda(q)
    conds += cq; args += aq
    if dueno:
        conds.append("COALESCE(NULLIF(m.dueno,''),'Sin asignar')=?"); args.append(dueno)
    if filtro == "verificado":
        conds.append("m.verificado=1")
    elif filtro == "sinmatch":
        conds.append("m.verificado=0")
    where = " WHERE " + " AND ".join(conds)
    resumen = d.execute("SELECT COUNT(*) n, COALESCE(SUM(m.monto),0) t FROM movimientos m" + where, args).fetchone()
    pagina, paginas, off = paginar(resumen["n"])
    movs = d.execute(SEL_MOV + where + " ORDER BY m.id DESC LIMIT ? OFFSET ?", args + [MOV_POR_PAGINA, off]).fetchall()
    return render_template("movimientos.html", vista="detalle", movs=movs, q=q or dueno,
                           qtext=q, dueno=dueno, filtro=filtro, resumen=resumen, grupos=[],
                           pagina=pagina, paginas=paginas, total=resumen["n"], por_pagina=MOV_POR_PAGINA)

@app.route("/movimientos/borrar", methods=["POST"])
def borrar_movimientos():
    if not es_admin():
        flash("Solo un administrador puede eliminar movimientos."); return redirect(_volver())
    ids = [int(i) for i in request.form.getlist("ids") if re.fullmatch(r"[0-9]{1,9}", str(i))]
    arch = request.form.get("archivo")
    d = db(); E = emp()
    if ids:
        d.executemany("DELETE FROM movimientos WHERE id=? AND empresa_id=?", [(i, E) for i in ids])
    elif arch:
        d.execute("DELETE FROM movimientos WHERE archivo=? AND empresa_id=?", (arch, E))
        d.execute("DELETE FROM archivos WHERE nombre=? AND tipo='Peajes' AND empresa_id=?", (arch, E))   # y el archivo guardado
    d.commit(); flash("Registros eliminados.")
    return redirect(_volver() if request.referrer else "/movimientos")

# ================= 2) IMPORTAR =================
MAX_ARCHIVOS_CARGA = 15   # tope de archivos por carga multiple

def procesar_peaje(arch, flota_map, flota_pat):
    """Procesa UN archivo de peajes. Devuelve el resumen: archivo, emisor, pasadas, estado, mensaje."""
    r = {"archivo": arch.filename, "emisor": "", "pasadas": 0, "estado": "error", "mensaje": ""}
    try:
        contenido = arch.read()
        items, total_doc, r["emisor"], total_pagar, bonif = extraer_items_peajes(arch, contenido)
    except LecturaError as e:
        r["mensaje"] = str(e); return r
    except Exception:   # inesperado (archivo corrupto, formato raro): el detalle tecnico va al log, nunca al usuario
        app.logger.exception("importar: no se pudo leer %s", arch.filename)
        r["mensaje"] = msg_no_leido(arch.filename); r["completo"] = True; return r
    if not items:
        r["mensaje"] = ("sin movimientos (si es un PDF escaneado, subi el Excel/CSV)"
                        if arch.filename.lower().endswith(".pdf") else "sin movimientos")
        return r
    d = db()
    huella = huella_de(contenido)
    previo = buscar_duplicado(d, "Peajes", arch.filename, huella, total_doc, len(items))
    if previo:
        r["estado"] = "duplicado"; r["mensaje"] = aviso_duplicado(arch.filename, previo)
        d.commit()   # cierra la lectura; si se limpio un archivo huerfano, queda guardado
        return r
    nombre = nombre_libre(d, arch.filename)
    nuevos, total = [], 0.0
    for it in items:   # por TAG (ultimos 8 digitos); sin TAG o con TAG fuera de flota, por patente
        m = flota_map.get(it["tag"]) if it["tag"] else None   # primero por TAG; si no esta (o no hay), por patente
        if not m and it.get("patente"): m = flota_pat.get(norm_patente(it["patente"]))
        nuevos.append((emp(), it["fecha"], it["tag"], (m["patente"] if m else it.get("patente", "")),
                       it["concepto"], it["monto"], (m["dueno"] if m else ""),
                       (m["equipo"] if m else ""), 1 if m else 0, nombre, datetime.now().isoformat()))
        total += it["monto"]
    mime = "application/pdf" if arch.filename.lower().endswith(".pdf") else "application/vnd.ms-excel"
    try:   # todo o nada por archivo: si algo falla, no queda ningun movimiento a medio cargar
        d.executemany("""INSERT INTO movimientos(empresa_id,fecha,tag,patente,concepto,monto,
            dueno,equipo,verificado,archivo,creado) VALUES(?,?,?,?,?,?,?,?,?,?,?)""", nuevos)
        guardar_archivo(nombre, "Peajes", total_doc, contenido, mime, huella, total_pagar, bonif, r["emisor"])
        d.commit()
    except INTEGRITY_ERRORS:   # dos cargas iguales a la vez: el indice unico (empresa, huella) deja pasar solo una
        d.rollback()
        previo = buscar_duplicado(d, "Peajes", arch.filename, huella, total_doc, len(items))
        d.commit()
        r["estado"] = "duplicado"; r["mensaje"] = aviso_duplicado(arch.filename, previo or {"creado": ""})
        return r
    except Exception:
        d.rollback()   # en PostgreSQL la transaccion fallida queda abortada hasta este rollback
        app.logger.exception("importar: fallo al guardar %s", arch.filename)
        r["mensaje"] = "no se pudo guardar el archivo. No se cargó nada de este archivo; probá de nuevo."
        return r
    ok = sum(1 for n in nuevos if n[8])
    r["pasadas"] = len(nuevos)
    r["mensaje"] = f"{len(nuevos)} pasadas ({pesos(total)}), verificadas {ok}."
    if nombre != arch.filename:
        r["mensaje"] += f" Ya había otro archivo distinto con ese nombre: este se guardó como «{nombre}»."
    if not total_doc:
        r["estado"] = "sin_control"
    elif abs(total_doc - total) < 1:
        r["estado"] = "ok"; r["mensaje"] += f" Control OK ({pesos(total_doc)})."
    else:
        r["estado"] = "diferencia"
        r["mensaje"] += f" Documento declara {pesos(total_doc)}, diferencia {pesos(abs(total_doc - total))}."
    return r

@app.route("/importar", methods=["GET", "POST"])
def importar():
    d = db()
    if request.method == "POST":
        archivos = [a for a in request.files.getlist("archivo") if a and a.filename]
        if not archivos:
            flash("Elegí al menos un archivo.")
            return redirect("/importar")
        omitidos = archivos[MAX_ARCHIVOS_CARGA:]
        archivos = archivos[:MAX_ARCHIVOS_CARGA]
        flota_rows = d.execute("SELECT * FROM flota WHERE empresa_id=?", (emp(),)).fetchall()   # una sola vez
        flota_map = {f["tag"]: f for f in flota_rows}
        flota_pat = {norm_patente(f["patente"]): f for f in flota_rows if f["patente"]}
        iconos = {"ok": "✔", "sin_control": "✔", "diferencia": "⚠", "duplicado": "⚠", "error": "✖"}
        for a in archivos:   # si un archivo falla, los demas igual se procesan
            r = procesar_peaje(a, flota_map, flota_pat)
            emisor = f" [{r['emisor']}]" if r["emisor"] else ""
            if r["estado"] == "duplicado" or r.get("completo"):   # el aviso ya trae el nombre del archivo
                flash(f"{iconos[r['estado']]} {r['mensaje']}")
            else:
                flash(f"{iconos[r['estado']]} {r['archivo']}{emisor}: {r['mensaje']}")
        if omitidos:
            flash(f"⚠ Se procesaron los primeros {MAX_ARCHIVOS_CARGA} archivos; quedaron sin procesar {len(omitidos)}.")
        return redirect("/importar")
    flota_n = d.execute("SELECT COUNT(*) n FROM flota WHERE empresa_id=?", (emp(),)).fetchone()["n"]
    archivos = d.execute("""SELECT m.archivo, COUNT(*) n, SUM(m.monto) t, COALESCE(MAX(a.total_doc),0) td,
        COALESCE(MAX(a.total_pagar),0) tp, COALESCE(MAX(a.bonificacion),0) bon
        FROM movimientos m LEFT JOIN archivos a ON a.nombre=m.archivo AND a.empresa_id=?
        WHERE m.empresa_id=? GROUP BY m.archivo ORDER BY MAX(m.id) DESC""", (emp(), emp())).fetchall()
    return render_template("importar.html", archivos=archivos, flota_n=flota_n)

@app.route("/flota/plantilla")
def flota_plantilla():
    wb = Workbook(); ws = wb.active; ws.title = "Flota"
    ws.append(["NUMERO DE TAG", "PATENTE", "RESPONSABLE", "EQUIPO", "ESTADO", "MARCA"])
    ws.append(["94281610", "NTF780", "REQUIERE APROB GP", "EQUIPO 464", "ACTIVO", "IVECO"])
    ws.append(["99694502", "AB120KT", "REQUIERE APROB WM", "EQUIPO 854", "ACTIVO", "MERCEDES BENZ"])
    for col, ancho in zip("ABCDEF", (16, 12, 24, 14, 10, 18)):
        ws.column_dimensions[col].width = ancho
    b = io.BytesIO(); wb.save(b); b.seek(0)
    return send_file(b, as_attachment=True, download_name="plantilla_flota.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

FLOTA_POR_PAGINA = 50

@app.route("/flota", methods=["GET", "POST"])
def flota():
    d = db()
    if request.method == "POST" and request.files.get("archivo"):
        if not es_admin():   # reemplaza TODA la flota: solo administradores (el operador agrega/edita de a uno)
            flash("Solo un administrador puede reemplazar la flota completa. Podés agregar o editar equipos de a uno.")
            return redirect("/flota")
        try:
            campos = ["tag", "patente", "dueno", "equipo", "estado", "marca"]
            filas = leer_filas(request.files["archivo"], campos, "tag")
            mapa, inicio = mapear_columnas(filas, campos)
        except Exception:   # detalle tecnico al log, aviso generico al usuario
            app.logger.exception("flota: no se pudo leer %s", request.files["archivo"].filename)
            mapa, inicio, filas = None, 0, []
            flash(msg_no_leido(request.files["archivo"].filename))
        if filas and (not mapa or "tag" not in mapa):
            flash("No se detectaron las columnas (se necesita al menos TAG).")
        elif mapa:
            vistos, nuevos = set(), []
            for fila in filas[inicio:]:
                get = lambda c: str(fila[mapa[c]] or "").strip() if c in mapa and mapa[c] < len(fila) else ""
                t = norm_tag(get("tag"))
                if t and t not in vistos:
                    vistos.add(t)
                    nuevos.append((emp(), t, get("patente").upper(), get("dueno"), get("equipo"), get("estado"), get("marca")))
            d.execute("DELETE FROM flota WHERE empresa_id=?", (emp(),))
            d.executemany("INSERT INTO flota(empresa_id,tag,patente,dueno,equipo,estado,marca) VALUES(?,?,?,?,?,?,?)", nuevos)
            n = reasignar_movimientos(d)
            d.commit()
            flash(f"Base actualizada: {len(nuevos)} unidades únicas." + _aviso_reasignados(n))
        return redirect("/flota")
    q = request.args.get("q", "").strip()
    pagina = max(_entero(request.args.get("p")), 1)
    where, args = " WHERE empresa_id=?", [emp()]
    if q:
        like = "%" + q.upper() + "%"
        where += " AND (UPPER(tag) LIKE ? OR UPPER(patente) LIKE ? OR UPPER(dueno) LIKE ?)"
        args += [like, like, like]
    total_flota = d.execute("SELECT COUNT(*) n FROM flota WHERE empresa_id=?", (emp(),)).fetchone()["n"]
    total = d.execute("SELECT COUNT(*) n FROM flota" + where, args).fetchone()["n"] if q else total_flota
    paginas = max((total + FLOTA_POR_PAGINA - 1) // FLOTA_POR_PAGINA, 1)
    pagina = min(pagina, paginas)
    unidades = d.execute("SELECT * FROM flota" + where + " ORDER BY dueno, patente, id LIMIT ? OFFSET ?",
                         args + [FLOTA_POR_PAGINA, (pagina - 1) * FLOTA_POR_PAGINA]).fetchall()
    return render_template("flota.html", unidades=unidades, q=q, pagina=pagina, paginas=paginas,
                           total=total, total_flota=total_flota, por_pagina=FLOTA_POR_PAGINA)

# --- ABM manual de equipos (de a uno). Alta/edicion: cualquier usuario; baja: solo admin/superadmin ---
def _datos_equipo():
    f = request.form
    c = lambda k: f.get(k, "").strip()[:80]
    return norm_tag(c("tag")), norm_patente(c("patente")), c("dueno"), c("equipo"), c("estado"), c("marca")

def _duplicado(d, tag, patente, excluir_id=0):
    """Otro equipo de la empresa con el mismo TAG o la misma patente."""
    if tag:
        r = d.execute("SELECT id FROM flota WHERE empresa_id=? AND tag=? AND id<>?", (emp(), tag, excluir_id)).fetchone()
        if r: return f"Ya existe un equipo con el TAG {tag}."
    if patente:
        r = d.execute("SELECT id FROM flota WHERE empresa_id=? AND REPLACE(REPLACE(UPPER(patente),' ',''),'-','')=? AND id<>?",
                      (emp(), patente, excluir_id)).fetchone()
        if r: return f"Ya existe un equipo con la patente {patente}."
    return None

_PAT_SQL = "REPLACE(REPLACE(UPPER(f.patente),' ',''),'-','')"

def reasignar_movimientos(d, tag=None):
    """La flota manda: los movimientos de la empresa cuyo TAG esta en la flota toman su responsable, equipo y patente
    y pasan a verificados. Con `tag`, solo ese TAG. Los que no matchean por TAG (sin TAG, o TAG fuera de la flota)
    se cruzan por patente.
    Devuelve cuantos movimientos que estaban SIN match quedaron asignados."""
    E = emp()
    filtro, args = ("AND m.tag=?", [tag]) if tag else ("", [])
    sin_match = "(m.verificado=0 OR m.verificado IS NULL)"
    asignados = d.execute(f"""SELECT COUNT(*) n FROM movimientos m WHERE m.empresa_id=? AND m.tag<>'' AND {sin_match} {filtro}
        AND EXISTS (SELECT 1 FROM flota f WHERE f.empresa_id=m.empresa_id AND f.tag=m.tag)""", [E] + args).fetchone()["n"]
    d.execute(f"""UPDATE movimientos SET
        dueno=COALESCE((SELECT f.dueno FROM flota f WHERE f.empresa_id=movimientos.empresa_id AND f.tag=movimientos.tag ORDER BY f.id LIMIT 1),''),
        equipo=COALESCE((SELECT f.equipo FROM flota f WHERE f.empresa_id=movimientos.empresa_id AND f.tag=movimientos.tag ORDER BY f.id LIMIT 1),''),
        patente=COALESCE(NULLIF((SELECT f.patente FROM flota f WHERE f.empresa_id=movimientos.empresa_id AND f.tag=movimientos.tag ORDER BY f.id LIMIT 1),''),patente),
        verificado=1
        WHERE empresa_id=? AND tag<>'' {filtro.replace('m.', '')}
        AND EXISTS (SELECT 1 FROM flota f WHERE f.empresa_id=movimientos.empresa_id AND f.tag=movimientos.tag)""", [E] + args)
    # Sin match por TAG (sin TAG, como Caminos de las Sierras, o con un TAG que no esta en la flota): se cruzan por
    # patente, normalizada de los dos lados. El TAG de la flota manda: si el TAG esta en la flota, ya se asigno arriba.
    # No se pisa el TAG ni la patente del movimiento.
    pat_mov = "REPLACE(REPLACE(UPPER({}),' ',''),'-','')"
    sin_tag_en_flota = "(m.tag IS NULL OR m.tag='' OR NOT EXISTS (SELECT 1 FROM flota ft WHERE ft.empresa_id=m.empresa_id AND ft.tag=m.tag))"
    hay_pat = f"EXISTS (SELECT 1 FROM flota f WHERE f.empresa_id=m.empresa_id AND {_PAT_SQL}={pat_mov.format('m.patente')})"
    asignados += d.execute(f"""SELECT COUNT(*) n FROM movimientos m WHERE m.empresa_id=? AND m.patente IS NOT NULL AND m.patente<>''
        AND {sin_match} AND {sin_tag_en_flota} AND {hay_pat}""", (E,)).fetchone()["n"]
    pm = pat_mov.format("movimientos.patente")
    d.execute(f"""UPDATE movimientos SET
        dueno=COALESCE((SELECT f.dueno FROM flota f WHERE f.empresa_id=movimientos.empresa_id AND {_PAT_SQL}={pm} ORDER BY f.id LIMIT 1),''),
        equipo=COALESCE((SELECT f.equipo FROM flota f WHERE f.empresa_id=movimientos.empresa_id AND {_PAT_SQL}={pm} ORDER BY f.id LIMIT 1),''),
        verificado=1
        WHERE id IN (SELECT m.id FROM movimientos m WHERE m.empresa_id=? AND m.patente IS NOT NULL AND m.patente<>''
            AND {sin_match} AND {sin_tag_en_flota} AND {hay_pat})""", (E,))
    return asignados

def _aviso_reasignados(n):
    return f" Se asignaron {n} movimiento{'s' if n != 1 else ''} que estaban sin match." if n else ""

@app.route("/flota/agregar", methods=["POST"])
def flota_agregar():
    d = db(); tag, pat, dueno, equipo, estado, marca = _datos_equipo()
    if not tag and not pat:
        flash("Cargá al menos el TAG o la patente.")
    elif (dup := _duplicado(d, tag, pat)):
        flash(dup + " No se agregó.")
    else:
        d.execute("INSERT INTO flota(empresa_id,tag,patente,dueno,equipo,estado,marca) VALUES(?,?,?,?,?,?,?)",
                  (emp(), tag, pat, dueno, equipo, estado, marca))
        n = reasignar_movimientos(d, tag or None)
        d.commit(); flash("Equipo agregado." + _aviso_reasignados(n))
    return redirect("/sin-match" if request.form.get("volver") == "sin-match" else "/flota")

@app.route("/flota/editar/<int:fid>", methods=["POST"])
def flota_editar(fid):
    d = db(); tag, pat, dueno, equipo, estado, marca = _datos_equipo()
    if not d.execute("SELECT 1 FROM flota WHERE id=? AND empresa_id=?", (fid, emp())).fetchone():
        flash("Equipo no encontrado.")
    elif not tag and not pat:
        flash("Cargá al menos el TAG o la patente.")
    elif (dup := _duplicado(d, tag, pat, fid)):
        flash(dup + " No se guardaron los cambios.")
    else:
        d.execute("UPDATE flota SET tag=?,patente=?,dueno=?,equipo=?,estado=?,marca=? WHERE id=? AND empresa_id=?",
                  (tag, pat, dueno, equipo, estado, marca, fid, emp()))
        n = reasignar_movimientos(d, tag or None)
        d.commit(); flash("Equipo actualizado." + _aviso_reasignados(n))
    return redirect("/flota")

@app.route("/flota/borrar/<int:fid>", methods=["POST"])
def flota_borrar(fid):
    if not es_admin():
        flash("Solo un administrador puede eliminar equipos."); return redirect("/flota")
    d = db()
    existe = d.execute("SELECT 1 FROM flota WHERE id=? AND empresa_id=?", (fid, emp())).fetchone()
    if existe:
        d.execute("DELETE FROM flota WHERE id=? AND empresa_id=?", (fid, emp())); d.commit()
    flash("Equipo eliminado." if existe else "Equipo no encontrado.")
    return redirect("/flota")

# --- Panel de TAGs que aparecen en las facturas pero no estan en la flota ---
def _fecha_orden(col):
    """Expresion SQL que vuelve 'dd/mm/aaaa' en 'aaaaMMdd' (se ordena como fecha real, no como texto)."""
    return f"(substr({col},7,4)||substr({col},4,2)||substr({col},1,2))"

def _completar_emisores(d, ids):
    """Facturas viejas guardadas sin concesionaria: se lee del PDF (solo la 1ra hoja) y queda guardada. Maximo 15 por vez."""
    if not ids or session.get("rol") == "demo": return
    import pdfplumber
    marcas = ",".join("?" * len(ids))
    d.execute(f"UPDATE archivos SET emisor='Excel/CSV' WHERE empresa_id=? AND mime<>'application/pdf' AND id IN ({marcas})", [emp()] + list(ids))
    for r in d.execute(f"SELECT id,contenido FROM archivos WHERE empresa_id=? AND mime='application/pdf' AND id IN ({marcas})",
                       [emp()] + list(ids)).fetchall():
        try:
            with pdfplumber.open(io.BytesIO(base64.b64decode(r["contenido"] or ""))) as pdf:
                nombre = detectar_emisor(pdf.pages[0].extract_text() or "")[0] or "—"
        except Exception:
            nombre = "—"
        d.execute("UPDATE archivos SET emisor=? WHERE id=? AND empresa_id=?", (nombre, r["id"], emp()))
    d.commit()

SQL_SIN_MATCH = f"""SELECT m.tag, a.id archivo_id, a.emisor, COUNT(*) n, SUM(m.monto) t, MAX({_fecha_orden('m.fecha')}) ult
    FROM movimientos m LEFT JOIN archivos a ON a.empresa_id=m.empresa_id AND a.nombre=m.archivo
    WHERE m.empresa_id=? AND (m.verificado=0 OR m.verificado IS NULL) AND m.tag IS NOT NULL AND m.tag<>''
    GROUP BY m.tag, a.id, a.emisor"""

@app.route("/sin-match")
def sin_match():
    d = db(); E = emp()
    filas = d.execute(SQL_SIN_MATCH, (E,)).fetchall()
    pendientes = {f["archivo_id"] for f in filas if f["archivo_id"] and not f["emisor"]}
    if pendientes:
        _completar_emisores(d, sorted(pendientes)[:15])
        filas = d.execute(SQL_SIN_MATCH, (E,)).fetchall()
    tags = {}
    for f in filas:
        g = tags.setdefault(f["tag"], {"tag": f["tag"], "n": 0, "t": 0.0, "ult": "", "emisores": set()})
        g["n"] += f["n"]; g["t"] += f["t"] or 0; g["ult"] = max(g["ult"], f["ult"] or "")
        if f["emisor"] and f["emisor"] != "—": g["emisores"].add(f["emisor"])
    lista = sorted(tags.values(), key=lambda g: (-g["t"], g["tag"]))
    for g in lista:
        u = g["ult"]; g["ult"] = f"{u[6:8]}/{u[4:6]}/{u[:4]}" if len(u) == 8 else "—"
        g["emisores"] = ", ".join(sorted(g["emisores"])) or "—"
    pagina, paginas, off = paginar(len(lista))
    # Pasadas sin TAG (Caminos de las Sierras, que factura por patente) que tampoco estan en la flota: no tienen TAG para
    # agregar, pero cuentan en el "Sin match" del tablero. Se avisan aparte para que los numeros no parezcan contradictorios.
    sin_tag = d.execute("""SELECT COUNT(*) n, COALESCE(SUM(monto),0) t FROM movimientos WHERE empresa_id=?
        AND (verificado=0 OR verificado IS NULL) AND (tag IS NULL OR tag='')""", (E,)).fetchone()
    return render_template("sin_match.html", tags=lista[off:off + MOV_POR_PAGINA], total=len(lista),
                           pasadas=sum(g["n"] for g in lista), monto=sum(g["t"] for g in lista),
                           pagina=pagina, paginas=paginas, por_pagina=MOV_POR_PAGINA,
                           sin_tag_n=sin_tag["n"], sin_tag_monto=sin_tag["t"])

# ================= 3) GASTOS TARJETAS =================
def procesar_resumen(arch):
    """Procesa UN resumen de tarjeta. Devuelve (ok, mensaje): ok True/False, o None si ya estaba cargado."""
    d = db()
    try:
        contenido = arch.read()
        if arch.filename.lower().endswith(".pdf"):
            meta, items = parsear_pdf_tarjeta(io.BytesIO(contenido))
        else:
            arch.seek(0); campos = ["fecha", "concepto", "monto"]
            filas = leer_filas(arch, campos, "monto")
            mapa, inicio = mapear_columnas(filas, campos)
            if not mapa or "monto" not in mapa:
                raise LecturaError("no se detectaron columnas FECHA/DESCRIPCION/MONTO.")
            items = []
            for fila in filas[inicio:]:
                get = lambda c: fila[mapa[c]] if c in mapa and mapa[c] < len(fila) else ""
                monto = norm_monto(get("monto"))
                if monto == 0: continue
                desc = str(get("concepto") or "").strip()
                items.append({"fecha": fmt_fecha(get("fecha")), "concepto": desc,
                              "categoria": categorizar(desc), "monto": monto})
            meta = {"banco": "Excel", "titular": "", "periodo": "", "vencimiento": "-",
                    "total": sum(i["monto"] for i in items)}
        if not items:
            raise LecturaError("El PDF parece escaneado o ilegible; subí el Excel/CSV del resumen."
                               if arch.filename.lower().endswith(".pdf") else "no se encontraron consumos en el resumen.")
        huella = huella_de(contenido)
        previo = buscar_duplicado(d, "Resumen tarjeta", arch.filename, huella, meta["total"], len(items))
        if previo:
            d.commit()   # cierra la lectura; deja guardada la limpieza de un archivo huerfano
            return None, aviso_duplicado(arch.filename, previo)
        nombre = nombre_libre(d, arch.filename)
        mime = "application/pdf" if arch.filename.lower().endswith(".pdf") else "application/vnd.ms-excel"
    except LecturaError as e:
        d.rollback()
        return False, f"{arch.filename}: {e}"
    except Exception:   # inesperado: detalle tecnico al log, aviso generico al usuario
        d.rollback()
        app.logger.exception("gastos: no se pudo leer %s", arch.filename)
        return False, msg_no_leido(arch.filename)
    try:   # todo o nada por archivo
        cur = d.execute("""INSERT INTO resumenes(empresa_id,archivo,banco,titular,periodo,vencimiento,total_resumen,creado)
            VALUES(?,?,?,?,?,?,?,?) RETURNING id""", (emp(), nombre, meta["banco"], meta["titular"], meta["periodo"],
            meta["vencimiento"], meta["total"], datetime.now().isoformat()))
        rid = cur.fetchone()["id"]
        d.executemany("INSERT INTO gastos(empresa_id,resumen_id,fecha,concepto,categoria,monto) VALUES(?,?,?,?,?,?)",
                      [(emp(), rid, i["fecha"], i["concepto"], i["categoria"], i["monto"]) for i in items])
        guardar_archivo(nombre, "Resumen tarjeta", meta["total"], contenido, mime, huella)
        d.commit()
    except INTEGRITY_ERRORS:   # carga identica simultanea: ya quedo guardada por la otra
        d.rollback()
        previo = buscar_duplicado(d, "Resumen tarjeta", arch.filename, huella, meta["total"], len(items))
        d.commit()
        return None, aviso_duplicado(arch.filename, previo or {"creado": ""})
    except Exception:
        d.rollback()   # en PostgreSQL la transaccion fallida queda abortada hasta este rollback
        app.logger.exception("gastos: fallo al guardar %s", arch.filename)
        return False, f"{arch.filename}: no se pudo guardar. No se cargó nada de este archivo; probá de nuevo."
    extra = f" Ya había otro archivo distinto con ese nombre: este se guardó como «{nombre}»." if nombre != arch.filename else ""
    return True, f"{arch.filename}: resumen {meta['banco']} procesado, {len(items)} consumos, total {pesos(meta['total'])}.{extra}"

@app.route("/gastos", methods=["GET", "POST"])
def gastos():
    d = db()
    if request.method == "POST":
        archivos = [a for a in request.files.getlist("archivo") if a and a.filename]
        if not archivos:
            flash("Elegí al menos un archivo.")
            return redirect("/gastos")
        for a in archivos[:MAX_ARCHIVOS_CARGA]:
            ok, msg = procesar_resumen(a)
            flash(("✔ " if ok else "⚠ " if ok is None else "✖ ") + msg)
        if len(archivos) > MAX_ARCHIVOS_CARGA:
            flash(f"⚠ Se procesaron los primeros {MAX_ARCHIVOS_CARGA} archivos; quedaron sin procesar {len(archivos) - MAX_ARCHIVOS_CARGA}.")
        return redirect("/gastos")
    E = emp()
    resumenes = d.execute("""SELECT r.*, COUNT(g.id) n, COALESCE(SUM(g.monto),0) suma,
        COALESCE(SUM(CASE WHEN g.categoria='PEAJE' THEN g.monto ELSE 0 END),0) peajes
        FROM resumenes r LEFT JOIN gastos g ON g.resumen_id=r.id
        WHERE r.empresa_id=? GROUP BY r.id ORDER BY r.id DESC""", (E,)).fetchall()
    cat = request.args.get("cat", "")
    base = (" FROM gastos g JOIN resumenes r ON r.id=g.resumen_id LEFT JOIN archivos a "
            "ON a.empresa_id=g.empresa_id AND a.nombre=r.archivo WHERE g.empresa_id=?")
    args = [E]
    if cat: base += " AND g.categoria=?"; args.append(cat)
    total = d.execute("SELECT COUNT(*) n" + base, args).fetchone()["n"]
    pagina, paginas, off = paginar(total)
    detalle = d.execute("SELECT g.*, r.banco, r.archivo, a.id archivo_id" + base + " ORDER BY g.id DESC LIMIT ? OFFSET ?",
                        args + [MOV_POR_PAGINA, off]).fetchall()
    deuda = d.execute("SELECT COALESCE(SUM(total_resumen),0) t, COUNT(*) n FROM resumenes WHERE empresa_id=?", (E,)).fetchone()
    cats = d.execute("SELECT categoria, COUNT(*) n, SUM(monto) t FROM gastos WHERE empresa_id=? GROUP BY categoria ORDER BY t DESC", (E,)).fetchall()
    return render_template("gastos.html", resumenes=resumenes, detalle=detalle, deuda=deuda, cat=cat, cats=cats,
                           pagina=pagina, paginas=paginas, total=total, por_pagina=MOV_POR_PAGINA)

@app.route("/gastos/borrar/<int:rid>", methods=["POST"])
def borrar_resumen(rid):
    if not es_admin():
        flash("Solo un administrador puede eliminar resúmenes."); return redirect("/gastos")
    d = db(); E = emp()
    d.execute("DELETE FROM gastos WHERE resumen_id=? AND empresa_id=?", (rid, E))
    d.execute("DELETE FROM resumenes WHERE id=? AND empresa_id=?", (rid, E))
    d.commit(); flash("Resumen eliminado.")
    return redirect("/gastos")

@app.route("/gastos/exportar")
def exportar_gastos():
    wb = Workbook(); ws = wb.active; ws.title = "Gastos"
    ws.append(["FECHA", "CONCEPTO", "CATEGORIA", "MONTO", "BANCO", "RESUMEN ORIGEN"])
    for m in db().execute("""SELECT g.*, r.banco, r.archivo FROM gastos g
        JOIN resumenes r ON r.id=g.resumen_id WHERE g.empresa_id=? ORDER BY r.id, g.id""", (emp(),)):
        ws.append([xl(v) for v in (m["fecha"], m["concepto"], m["categoria"], m["monto"], m["banco"], m["archivo"])])
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"gastos_tarjetas_{datetime.now():%Y%m%d}.xlsx")

# ================= 4) REPORTES =================
@app.route("/reportes")
def reportes():
    d = db(); E = emp()
    n = d.execute("SELECT COUNT(*) n FROM movimientos WHERE empresa_id=?", (E,)).fetchone()["n"]
    ng = d.execute("SELECT COUNT(*) n FROM gastos WHERE empresa_id=?", (E,)).fetchone()["n"]
    historial = d.execute("SELECT id,nombre,tipo,total_doc,total_pagar,bonificacion,creado FROM archivos WHERE empresa_id=? ORDER BY id DESC", (E,)).fetchall()
    return render_template("reportes.html", n=n, ng=ng, historial=historial)

@app.route("/reportes/descargar/<path:nombre>")
def descargar_archivo(nombre):
    r = db().execute("SELECT contenido,mime,nombre FROM archivos WHERE nombre=? AND empresa_id=?", (nombre, emp())).fetchone()
    if not r or not r["contenido"]:
        flash("Archivo no disponible."); return redirect("/reportes")
    data = base64.b64decode(r["contenido"])
    return send_file(io.BytesIO(data), as_attachment=True, download_name=r["nombre"],
                     mimetype=r["mime"] or "application/octet-stream")

@app.route("/reportes/borrar", methods=["POST"])
def borrar_archivo():
    if not es_admin():
        flash("Solo un administrador puede eliminar archivos."); return redirect("/reportes")
    nombres = request.form.getlist("nombres") or ([request.form["nombre"]] if request.form.get("nombre") else [])
    d = db(); E = emp()
    for nombre in nombres:
        d.execute("DELETE FROM movimientos WHERE archivo=? AND empresa_id=?", (nombre, E))
        for r in d.execute("SELECT id FROM resumenes WHERE archivo=? AND empresa_id=?", (nombre, E)).fetchall():
            d.execute("DELETE FROM gastos WHERE resumen_id=? AND empresa_id=?", (r["id"], E))
        d.execute("DELETE FROM resumenes WHERE archivo=? AND empresa_id=?", (nombre, E))
        d.execute("DELETE FROM archivos WHERE nombre=? AND empresa_id=?", (nombre, E))
    d.commit(); flash(f"{len(nombres)} archivo(s) y sus registros eliminados.")
    return redirect("/reportes")

def _fecha_excel(v):
    """'dd/mm/aaaa' -> fecha real de Excel (se ordena y filtra bien). Si no se puede leer, queda el texto."""
    try: return datetime.strptime(str(v or ""), "%d/%m/%Y")
    except ValueError: return v

@app.route("/exportar")
def exportar():
    wb = Workbook(); ws = wb.active; ws.title = "Movimientos"
    ws.append(["FECHA", "TAG", "PATENTE", "CONCEPTO", "MONTO", "RESPONSABLE", "EQUIPO", "VERIFICADO", "ARCHIVO"])
    # por responsable y, dentro de cada uno, por fecha REAL (la fecha se guarda como texto dd/mm/aaaa: no se ordena como texto)
    for m in db().execute(f"SELECT * FROM movimientos m WHERE empresa_id=? ORDER BY dueno, {_fecha_orden('fecha')}, id", (emp(),)):
        ws.append([xl(v) for v in (_fecha_excel(m["fecha"]), m["tag"], m["patente"], m["concepto"], m["monto"],
                   m["dueno"], m["equipo"], "SI" if m["verificado"] else "NO", m["archivo"])])
        if isinstance(ws.cell(ws.max_row, 1).value, datetime):
            ws.cell(ws.max_row, 1).number_format = "DD/MM/YYYY"
    ws2 = wb.create_sheet("Gastos tarjetas")
    ws2.append(["FECHA", "CONCEPTO", "CATEGORIA", "MONTO", "BANCO", "RESUMEN"])
    for m in db().execute("""SELECT g.*, r.banco, r.archivo FROM gastos g
        JOIN resumenes r ON r.id=g.resumen_id WHERE g.empresa_id=? ORDER BY r.id, g.id""", (emp(),)):
        ws2.append([xl(v) for v in (m["fecha"], m["concepto"], m["categoria"], m["monto"], m["banco"], m["archivo"])])
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"reporte_maestro_{datetime.now():%Y%m%d}.xlsx")

# ================= 5) CONFIGURACION =================
@app.route("/config")
def config():
    d = db(); E = emp()
    usuarios = d.execute("SELECT id,email,nombre,rol FROM usuarios WHERE empresa_id=? ORDER BY id", (E,)).fetchall()
    stats = {
        "movs": d.execute("SELECT COUNT(*) n FROM movimientos WHERE empresa_id=?", (E,)).fetchone()["n"],
        "gastos": d.execute("SELECT COUNT(*) n FROM gastos WHERE empresa_id=?", (E,)).fetchone()["n"],
        "flota": d.execute("SELECT COUNT(*) n FROM flota WHERE empresa_id=?", (E,)).fetchone()["n"],
        "archivos": d.execute("SELECT COUNT(*) n FROM archivos WHERE empresa_id=?", (E,)).fetchone()["n"],
    }
    if session.get("rol") == "superadmin":   # el tamaño de la base es de toda la plataforma: solo lo ve el superadmin
        stats["mb"] = (round(d.execute("SELECT pg_database_size(current_database()) s").fetchone()["s"] / 1048576, 2)
                       if USE_PG else (round(os.path.getsize(DB) / 1048576, 2) if os.path.exists(DB) else 0))
    return render_template("config.html", usuarios=usuarios, stats=stats)

@app.route("/config/clave", methods=["POST"])
def cambiar_clave():
    k = f"c:{session['uid']}"   # tope de intentos fallidos con la clave actual (igual que el login)
    if _bloqueado([k]):
        flash("Demasiados intentos fallidos. Esperá 5 minutos e intentá de nuevo."); return redirect("/config")
    nueva = request.form.get("nueva", "").strip()
    d = db()
    u = d.execute("SELECT clave FROM usuarios WHERE id=?", (session["uid"],)).fetchone()
    if not u or not check_password_hash(u["clave"], request.form.get("actual", "")):
        INTENTOS[k].append(time.time()); flash("La clave actual no es correcta.")
    elif len(nueva) < MIN_CLAVE:
        flash(MSG_CLAVE)
    else:
        nuevo_hash = generate_password_hash(nueva)
        d.execute("UPDATE usuarios SET clave=? WHERE id=?", (nuevo_hash, session["uid"])); d.commit()
        session["ck"] = _huella_clave(nuevo_hash)   # esta sesion sigue valida; las demas abiertas con la clave vieja se cierran
        INTENTOS.pop(k, None); flash("Clave actualizada.")
    return redirect("/config")

@app.route("/config/usuario", methods=["POST"])
def crear_usuario():
    if not es_admin():
        flash("Solo un administrador puede crear usuarios."); return redirect("/config")
    email = request.form.get("email", "").strip().lower()
    clave = request.form.get("clave", "").strip()
    nombre = request.form.get("nombre", "").strip()
    if "@" not in email:
        flash("Ingresá un correo válido.")
    elif len(clave) < MIN_CLAVE:
        flash(MSG_CLAVE)
    else:
        try:
            db().execute("INSERT INTO usuarios(empresa_id,email,clave,nombre) VALUES(?,?,?,?)",
                         (emp(), email, generate_password_hash(clave), nombre))
            db().commit(); flash(f"Usuario {email} creado.")
        except INTEGRITY_ERRORS:
            db().rollback(); flash("Ese correo ya existe.")
    return redirect("/config")

@app.route("/config/usuario/borrar/<int:uid>", methods=["POST"])
def borrar_usuario(uid):
    if not es_admin():
        flash("Solo un administrador puede eliminar usuarios."); return redirect("/config")
    if uid == session["uid"]:
        flash("No podés eliminar tu propio usuario.")
    else:   # un admin de empresa no puede tocar a un superadmin (solo otro superadmin)
        extra = "" if session.get("rol") == "superadmin" else " AND rol<>'superadmin'"
        db().execute("DELETE FROM usuarios WHERE id=? AND empresa_id=?" + extra, (uid, emp())); db().commit()
        flash("Usuario eliminado.")
    return redirect("/config")

@app.route("/usuarios/clave/<int:uid>", methods=["POST"])
def resetear_clave(uid):
    """Asigna una clave nueva a OTRO usuario. Superadmin: a cualquiera. Admin: solo a usuarios de su empresa
    (y nunca a un superadmin). Si no se escribe una clave, se genera una temporal que se muestra una sola vez."""
    if not es_admin():
        flash("Solo un administrador puede asignar claves."); return redirect("/config")
    super_ = session.get("rol") == "superadmin"
    volver = "/empresas" if super_ and request.form.get("volver") == "empresas" else "/config"
    if uid == session["uid"]:
        flash("Tu propia clave se cambia desde «Seguridad de la cuenta», con la clave actual."); return redirect(volver)
    d = db()
    if super_:
        u = d.execute("SELECT id,email FROM usuarios WHERE id=?", (uid,)).fetchone()
    else:
        u = d.execute("SELECT id,email FROM usuarios WHERE id=? AND empresa_id=? AND rol<>'superadmin'", (uid, emp())).fetchone()
    if not u:
        flash("Usuario no encontrado."); return redirect(volver)
    escrita = request.form.get("nueva", "").strip()
    if escrita and len(escrita) < MIN_CLAVE:
        flash(MSG_CLAVE); return redirect(volver)
    nueva = escrita or secrets.token_urlsafe(9)
    d.execute("UPDATE usuarios SET clave=? WHERE id=?", (generate_password_hash(nueva), u["id"])); d.commit()
    if escrita:
        flash(f"Clave de {u['email']} actualizada."); return redirect(volver)
    resp = make_response(render_template("clave_nueva.html", email=u["email"], clave=nueva, volver=volver))
    resp.headers["Cache-Control"] = "no-store"   # la clave temporal se ve una sola vez: que no quede en el cache
    return resp

# ================= 6) EMPRESAS (solo superadmin) =================
@app.route("/empresas")
def empresas():
    if session.get("rol") != "superadmin":
        flash("Acceso solo para el administrador de la plataforma."); return redirect("/")
    filas = db().execute("""SELECT e.id, e.nombre, e.creado,
        (SELECT COUNT(*) FROM usuarios u WHERE u.empresa_id=e.id) usuarios,
        (SELECT COUNT(*) FROM flota f WHERE f.empresa_id=e.id) flota,
        (SELECT COUNT(*) FROM movimientos m WHERE m.empresa_id=e.id) movimientos
        FROM empresas e ORDER BY e.id""").fetchall()
    usuarios = db().execute("""SELECT u.id, u.nombre, u.email, u.rol, e.nombre empresa FROM usuarios u
        JOIN empresas e ON e.id=u.empresa_id WHERE COALESCE(e.demo,0)=0 ORDER BY e.id, u.id""").fetchall()
    return render_template("empresas.html", empresas=filas, usuarios=usuarios)

@app.route("/empresas/crear", methods=["POST"])
def crear_empresa():
    if session.get("rol") != "superadmin":
        flash("Acceso solo para el administrador de la plataforma."); return redirect("/")
    nombre_emp = request.form.get("empresa", "").strip()
    email = request.form.get("email", "").strip().lower()
    clave = request.form.get("clave", "").strip()
    nombre_admin = request.form.get("nombre", "").strip()
    if not nombre_emp or "@" not in email or len(clave) < MIN_CLAVE:
        flash(f"Completá empresa, email y una clave de al menos {MIN_CLAVE} caracteres.")
        return redirect("/empresas")
    d = db()
    try:
        rid = d.execute("INSERT INTO empresas(nombre,creado) VALUES(?,?) RETURNING id",
                        (nombre_emp, datetime.now().strftime("%d/%m/%Y"))).fetchone()["id"]
        d.execute("INSERT INTO usuarios(empresa_id,email,clave,nombre,rol) VALUES(?,?,?,?,?)",
                  (rid, email, generate_password_hash(clave), nombre_admin or "Administrador", "admin"))
        d.commit()
        flash(f"Empresa '{nombre_emp}' creada. Admin: {email}")
    except INTEGRITY_ERRORS:
        d.rollback(); flash("Ese correo ya está en uso por otro usuario.")
    return redirect("/empresas")

@app.route("/empresas/borrar/<int:eid>", methods=["POST"])
def borrar_empresa(eid):
    if session.get("rol") != "superadmin":
        flash("Acceso solo para el administrador de la plataforma."); return redirect("/")
    if eid == emp():
        flash("No podés borrar tu propia empresa."); return redirect("/empresas")
    d = db()
    if d.execute("SELECT 1 FROM empresas WHERE id=? AND demo=1", (eid,)).fetchone():
        flash("La empresa de la demo no se borra desde acá."); return redirect("/empresas")
    for tabla in ("movimientos", "flota", "archivos", "resumenes", "gastos", "usuarios"):
        d.execute(f"DELETE FROM {tabla} WHERE empresa_id=?", (eid,))
    d.execute("DELETE FROM empresas WHERE id=?", (eid,))
    d.commit(); flash("Empresa y todos sus datos eliminados.")
    return redirect("/empresas")

# ================= 7) EMPRESA DE EJEMPLO PARA LA DEMO =================
DEMO_LOCK = 7351001   # candado de PostgreSQL: que dos procesos no siembren la demo a la vez

def sembrar_demo(reiniciar=False, hoy=None):
    """Crea la empresa de ejemplo (datos ficticios de demo_datos.py) si no existe. Idempotente: correrla de nuevo no
    duplica nada. Con reiniciar=True borra la demo y la vuelve a crear. Devuelve True si sembro."""
    import demo_datos
    con = _conectar()
    try:
        if USE_PG: con.execute("SELECT pg_advisory_lock(?)", (DEMO_LOCK,))
        viejo = con.execute("SELECT id FROM empresas WHERE demo=1 ORDER BY id LIMIT 1").fetchone()
        if viejo and not reiniciar:
            return False
        if viejo:   # solo toca filas de la empresa demo
            for tabla in ("movimientos", "flota", "archivos", "gastos", "resumenes", "usuarios"):
                con.execute(f"DELETE FROM {tabla} WHERE empresa_id=?", (viejo["id"],))
            con.execute("DELETE FROM empresas WHERE id=? AND demo=1", (viejo["id"],))
        datos = demo_datos.generar(hoy)
        ahora = datetime.now()
        eid = con.execute("INSERT INTO empresas(nombre,creado,demo) VALUES(?,?,1) RETURNING id",
                          (datos["empresa"], ahora.strftime("%d/%m/%Y"))).fetchone()["id"]
        con.executemany("INSERT INTO flota(empresa_id,tag,patente,dueno,equipo,estado,marca) VALUES(?,?,?,?,?,?,?)",
                        [(eid, f["tag"], f["patente"], f["dueno"], f["equipo"], f["estado"], f["marca"]) for f in datos["flota"]])
        flota = {f["tag"]: f for f in datos["flota"] if f["tag"]}
        creado = ahora.strftime("%d/%m/%Y %H:%M")
        for fac in datos["facturas"]:
            movs = []
            for it in fac["items"]:
                f = flota.get(it["tag"])   # TAG que no esta en la flota: queda "sin control", como en la app real
                movs.append((eid, it["fecha"], it["tag"], f["patente"] if f else "", it["concepto"], it["monto"],
                             f["dueno"] if f else "", f["equipo"] if f else "", 1 if f else 0, fac["nombre"], ahora.isoformat()))
            con.executemany("""INSERT INTO movimientos(empresa_id,fecha,tag,patente,concepto,monto,dueno,equipo,
                verificado,archivo,creado) VALUES(?,?,?,?,?,?,?,?,?,?,?)""", movs)
            con.execute("""INSERT INTO archivos(empresa_id,nombre,tipo,total_doc,contenido,mime,creado,huella,total_pagar,emisor)
                VALUES(?,?,?,?,?,?,?,?,?,?)""", (eid, fac["nombre"], "Peajes", fac["total_doc"],
                base64.b64encode(fac["pdf"]).decode(), "application/pdf", creado, fac["huella"],
                fac["total_pagar"], fac["emisor"]))
        for res in datos["resumenes"]:
            rid = con.execute("""INSERT INTO resumenes(empresa_id,archivo,banco,titular,periodo,vencimiento,total_resumen,creado)
                VALUES(?,?,?,?,?,?,?,?) RETURNING id""", (eid, res["nombre"], res["banco"], res["titular"], res["periodo"],
                res["vencimiento"], res["total"], ahora.isoformat())).fetchone()["id"]
            con.executemany("INSERT INTO gastos(empresa_id,resumen_id,fecha,concepto,categoria,monto) VALUES(?,?,?,?,?,?)",
                            [(eid, rid, g["fecha"], g["concepto"], g["categoria"], g["monto"]) for g in res["gastos"]])
            con.execute("""INSERT INTO archivos(empresa_id,nombre,tipo,total_doc,contenido,mime,creado,huella)
                VALUES(?,?,?,?,?,?,?,?)""", (eid, res["nombre"], "Resumen tarjeta", res["total"],
                base64.b64encode(res["pdf"]).decode(), "application/pdf", creado, res["huella"]))
        con.commit()
        return True
    except Exception:
        con.rollback(); raise
    finally:
        if USE_PG:
            try: con.execute("SELECT pg_advisory_unlock(?)", (DEMO_LOCK,)); con.commit()
            except Exception: pass
        con.close()

init_db()
if os.environ.get("DEMO_AUTO", "1") != "0":   # al arrancar se asegura que exista la demo (si falla, la app arranca igual)
    try:
        if sembrar_demo(): print("demo: empresa de ejemplo creada")
    except Exception as e:
        print(f"demo: no se pudo crear la empresa de ejemplo: {e}")
if __name__ == "__main__":
    if sys.argv[1:2] == ["sembrar-demo"]:   # python app.py sembrar-demo [--reiniciar]
        print("demo: sembrada" if sembrar_demo(reiniciar="--reiniciar" in sys.argv) else "demo: ya existia, no se tocó nada")
    else:
        app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5000)), debug=False)
