# -*- coding: utf-8 -*-
"""
Sistema de Ordenes de Fabricacion - servidor.

Fase 1: buscador de productos, ficha tecnica con los calculos aplicados,
tablas de molde y pantalla de reglas vigentes.

    INICIAR.bat        (o:  python app.py)

Queda escuchando en toda la red local: desde otra PC se entra con
http://<ip-de-esta-pc>:8000
"""

import hashlib
import hmac
import json
import os
import re
import shutil
import socket
import sqlite3
from datetime import datetime, timedelta, date
from pathlib import Path

import pymupdf
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import lector
import reglas as R

AQUI = Path(__file__).parent
BASE = AQUI / "datos" / "sistema_of.db"
PLANOS = AQUI / "datos" / "planos"
WEB = AQUI / "web"
EN_PROCESO = AQUI / "datos" / "en_proceso"   # OF derivadas desde Ariana (SPF-XXXX-CLIENTE/)
VAULT_CLIENTES = AQUI.parent / "Ariana-Vault" / "Clientes"   # notas de cliente (Obsidian): traen 'vendedor'


def _migrar():
    """Columnas agregadas después de la Fase 1 (idempotente)."""
    try:
        con = sqlite3.connect(BASE)
        cols = [r[1] for r in con.execute("PRAGMA table_info(linea)")]
        if "etiqueta" not in cols:
            con.execute("ALTER TABLE linea ADD COLUMN etiqueta TEXT")
            con.commit()
        if "reedicion" not in cols:
            # Marca que una línea (OF ya activa) está momentáneamente "en proceso"
            # porque Ingeniería la reabrió para editar planos/cotas.
            con.execute("ALTER TABLE linea ADD COLUMN reedicion INTEGER DEFAULT 0")
            con.commit()
        # Q/Hp/vueltas POR MEDIO (medio 2 y 3): asi un filtro con dos medios
        # rolados/plisados distintos guarda las vueltas/pliegues de cada uno.
        pcols = [r[1] for r in con.execute("PRAGMA table_info(producto)")]
        for col in ("vueltas_2", "vueltas_3", "q_2", "q_3", "hp_2", "hp_3"):
            if col not in pcols:
                con.execute(f"ALTER TABLE producto ADD COLUMN {col} REAL")
        # Demoras (registro de demoras productivas): se guardan en el lote al terminar
        # el ultimo item. entregado_en = fecha de finalizacion de la ultima linea;
        # demora_dias = entregado - fecha_entrega prometida; demora_estado = en_fecha | tarde.
        lcols = [r[1] for r in con.execute("PRAGMA table_info(lote)")]
        for col, tipo in (("entregado_en", "TEXT"), ("demora_dias", "INTEGER"), ("demora_estado", "TEXT"),
                          ("demora_excluir", "INTEGER DEFAULT 0"), ("demora_nota", "TEXT")):
            if col not in lcols:
                con.execute(f"ALTER TABLE lote ADD COLUMN {col} {tipo}")
        # Meses anteriores al sistema: KPI mensual tal como quedo en la planilla previa
        # (en_fecha / tarde por mes). Para esos meses el informe toma estos numeros
        # y no cuenta las OF del sistema (que serian un subconjunto).
        con.execute("""CREATE TABLE IF NOT EXISTS demora_historico (
            mes TEXT PRIMARY KEY, en_fecha INTEGER NOT NULL, tarde INTEGER NOT NULL,
            fuente TEXT, nota TEXT, actualizado TEXT)""")
        for mes, ef, ta in DEMORA_HISTORICO_PREVIO:
            con.execute("INSERT OR IGNORE INTO demora_historico(mes,en_fecha,tarde,fuente,nota,actualizado) VALUES (?,?,?,?,?,?)",
                        (mes, ef, ta, "planilla", "Planilla previa de calidad", datetime.now().isoformat(timespec="seconds")))
        con.commit()
        con.close()
    except sqlite3.Error:
        pass


# Meses anteriores al sistema, cargados una sola vez (INSERT OR IGNORE) y luego
# corregibles desde la pantalla. FICTICIO en esta version de portfolio.
DEMORA_HISTORICO_PREVIO = [
    ("2026-05", 14, 5), ("2026-06", 11, 7), ("2026-07", 16, 4), ("2026-08", 9, 9),
    ("2026-09", 19, 3), ("2026-10", 17, 6), ("2026-11", 20, 4),
]

_migrar()

app = FastAPI(title="Ordenes de Fabricacion")

# ───────────────────── Login (3 roles con contraseña) ─────────────────────
SECRET_FILE = AQUI / "datos" / "secret.key"
USUARIOS_GASPI = AQUI / "datos" / "usuarios_gaspi.json"
ROLES = ("ingenieria", "produccion", "compras")
_DEF_CLAVES = {"ingenieria": "changeme", "produccion": "changeme", "compras": "changeme"}


def _secret():
    if not SECRET_FILE.exists():
        SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
        SECRET_FILE.write_bytes(os.urandom(32))
    return SECRET_FILE.read_bytes()


def _hash_clave(clave, salt_hex):
    return hashlib.pbkdf2_hmac("sha256", clave.encode(), bytes.fromhex(salt_hex), 100_000).hex()


def _usuarios():
    if not USUARIOS_GASPI.exists():
        data = {}
        for r, p in _DEF_CLAVES.items():
            salt = os.urandom(16).hex()
            data[r] = {"salt": salt, "hash": _hash_clave(p, salt)}
        USUARIOS_GASPI.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return json.loads(USUARIOS_GASPI.read_text(encoding="utf-8"))


def _firmar(rol):
    return rol + "." + hmac.new(_secret(), rol.encode(), hashlib.sha256).hexdigest()


def _rol_de_token(token):
    try:
        rol, firma = token.split(".", 1)
    except (ValueError, AttributeError):
        return None
    esperada = hmac.new(_secret(), rol.encode(), hashlib.sha256).hexdigest()
    return rol if rol in ROLES and hmac.compare_digest(firma, esperada) else None


def _es_ariana(request):
    """Ariana (el proxy) firma sus pedidos con el mismo secret (comparten disco)."""
    tok = request.headers.get("X-Gaspi-Auth", "")
    esperada = hmac.new(_secret(), b"ariana", hashlib.sha256).hexdigest()
    return bool(tok) and hmac.compare_digest(tok, esperada)


class Credenciales(BaseModel):
    rol: str
    clave: str


@app.post("/api/login")
def gaspi_login(cred: Credenciales):
    u = _usuarios().get(cred.rol)
    if not u or not hmac.compare_digest(u["hash"], _hash_clave(cred.clave, u["salt"])):
        raise HTTPException(401, "Rol o contraseña incorrectos")
    resp = JSONResponse({"ok": True, "rol": cred.rol})
    resp.set_cookie("gaspi_sesion", _firmar(cred.rol), max_age=60 * 60 * 12,
                    httponly=True, samesite="lax", path="/")
    return resp


@app.post("/api/logout")
def gaspi_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("gaspi_sesion", path="/")
    return resp


@app.middleware("http")
async def gaspi_auth(request, call_next):
    p = request.url.path
    if p.startswith("/api/") and p != "/api/login":
        rol = _rol_de_token(request.cookies.get("gaspi_sesion", ""))
        if not rol and not _es_ariana(request):
            return JSONResponse({"detail": "no autenticado"}, status_code=401)
    return await call_next(request)


def conexion():
    if not BASE.exists():
        raise HTTPException(500, "No existe la base. Correr primero: python importar.py")
    con = sqlite3.connect(f"file:{BASE}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def conexion_escritura():
    con = sqlite3.connect(BASE)
    con.row_factory = sqlite3.Row
    return con


def como_dict(fila):
    return {k: fila[k] for k in fila.keys()}


# =============================================================================
#  Ficha calculada
# =============================================================================

def pieza_de(p, prefijo):
    """Arma el dict de nucleo o jaula a partir de la fila del producto."""
    return {
        "crudo": p[f"{prefijo}_crudo"],
        "material": p[f"{prefijo}_material"],
        "conformado": p[f"{prefijo}_conformado"],
        "tipo_chapa": p[f"{prefijo}_tipo_chapa"],
        "perforacion": p[f"{prefijo}_perforacion"],
        "espesor": p[f"{prefijo}_espesor"],
        "kg_m2": p[f"{prefijo}_kg_m2"],
        "molde": p[f"{prefijo}_molde"],
        "diam": p[f"{prefijo}_diam"],
        "diam_crudo": p[f"{prefijo}_diam_crudo"],
    }


def calcular(p, reg):
    """Todo lo que el sistema deduce del producto. Siempre con su explicacion."""
    d = como_dict(p)
    calc, avisos = calcular_dict(d, reg)
    if d.get("revisar"):
        avisos.append({"id": "importado_con_dudas", "nivel": "avisa",
                       "mensaje": d.get("nota_revision") or "Revisar la ficha"})
    return calc, avisos


# =============================================================================
#  API
# =============================================================================

@app.get("/api/resumen")
def resumen():
    con = conexion()
    r = {
        "productos": con.execute("SELECT COUNT(*) FROM producto").fetchone()[0],
        "lotes": con.execute("SELECT COUNT(*) FROM lote").fetchone()[0],
        "lineas": con.execute("SELECT COUNT(*) FROM linea").fetchone()[0],
        "revisar": con.execute("SELECT COUNT(*) FROM producto WHERE revisar=1").fetchone()[0],
        "clientes": con.execute("SELECT COUNT(DISTINCT cliente) FROM lote WHERE cliente IS NOT NULL").fetchone()[0],
        "moldes": con.execute("SELECT COUNT(*) FROM molde").fetchone()[0],
    }
    reg = R.cargar()
    r["reglas_version"] = reg.version
    r["reglas_desde"] = str(reg.vigente_desde)
    con.close()
    return r


@app.get("/api/buscar")
def buscar(q: str = "", solo_revisar: int = 0, limite: int = 60):
    """Busca por codigo, cliente, medio filtrante, material de nucleo o jaula."""
    con = conexion()
    q = (q or "").strip()

    # Los clientes salen de los lotes en los que se fabrico el producto.
    CLIENTES = """(SELECT GROUP_CONCAT(DISTINCT lo.cliente)
                   FROM linea l JOIN lote lo ON lo.codigo = l.lote_codigo
                   WHERE l.producto_codigo = p.codigo) AS clientes"""

    if q:
        # FTS con prefijos: "boro" encuentra "borosilicato"
        termino = " ".join(f'"{t}"*' for t in q.replace('"', " ").split() if t)
        try:
            filas = con.execute(
                f"""SELECT p.*, {CLIENTES}
                    FROM producto_fts f JOIN producto p ON p.codigo = f.codigo
                    WHERE producto_fts MATCH ? """
                + ("AND p.revisar=1 " if solo_revisar else "")
                + "LIMIT ?", (termino, limite)).fetchall()
        except sqlite3.OperationalError:
            filas = []
        if not filas:
            # si el FTS no encuentra nada, buscar por codigo parecido
            filas = con.execute(
                f"""SELECT p.*, {CLIENTES} FROM producto p
                    WHERE p.codigo LIKE ? LIMIT ?""", (f"%{q}%", limite)).fetchall()
    else:
        filas = con.execute(
            f"""SELECT p.*, {CLIENTES} FROM producto p """
            + ("WHERE p.revisar=1 " if solo_revisar else "")
            + "ORDER BY p.codigo LIMIT ?", (limite,)).fetchall()

    salida = []
    for p in filas:
        clientes = sorted(set(filter(None, (p["clientes"] or "").split(","))))
        salida.append({
            "codigo": p["codigo"], "altura": p["altura"], "od": p["od"],
            "id_int": p["id_int"], "medio": p["medio"],
            "tipo_medio": p["tipo_medio"], "revisar": p["revisar"],
            "variante_de": p["variante_de"],
            "clientes": ", ".join(clientes),
        })
    con.close()
    return {"total": len(salida), "resultados": salida}


@app.get("/api/producto/{codigo}")
def producto(codigo: str):
    con = conexion()
    p = con.execute("SELECT * FROM producto WHERE codigo=?", (codigo,)).fetchone()
    if not p:
        con.close()
        raise HTTPException(404, "No existe ese codigo")

    reg = R.cargar()
    calc, avisos = calcular(p, reg)

    historial = con.execute("""
        SELECT l.lote_codigo, l.nro, l.estado, l.cantidad, l.nombre_origen,
               lo.cliente
        FROM linea l LEFT JOIN lote lo ON lo.codigo = l.lote_codigo
        WHERE l.producto_codigo = ?
        ORDER BY l.lote_codigo DESC""", (codigo,)).fetchall()

    planos = con.execute(
        "SELECT nombre, ruta FROM plano WHERE producto_codigo=? LIMIT 10",
        (codigo,)).fetchall()

    variantes = con.execute(
        """SELECT codigo FROM producto
           WHERE variante_de=? OR codigo=(SELECT variante_de FROM producto WHERE codigo=?)""",
        (codigo, codigo)).fetchall()

    con.close()
    return {
        "producto": como_dict(p),
        "nucleo": pieza_de(p, "nucleo"),
        "jaula": pieza_de(p, "jaula"),
        "calculado": calc,
        "avisos": avisos,
        "tolerancias": reg.tolerancias,
        "criterios": reg.criterios,
        "historial": [como_dict(h) for h in historial],
        "planos": [como_dict(x) for x in planos],
        "variantes": [v[0] for v in variantes],
    }


@app.get("/api/moldes")
def moldes():
    con = conexion()
    filas = con.execute(
        "SELECT * FROM molde ORDER BY tipo, diam_molde, diam_interno").fetchall()
    con.close()
    return [como_dict(f) for f in filas]


@app.get("/api/reglas")
def ver_reglas():
    """La pantalla 'Reglas vigentes': sale del mismo archivo que se ejecuta."""
    reg = R.cargar(recargar=True)
    return {
        "version": reg.version,
        "vigente_desde": str(reg.vigente_desde),
        "archivo": str(reg.ruta),
        "parametros": reg.parametros,
        "formulas": reg.formulas,
        "validaciones": reg.validaciones,
        "tolerancias": reg.tolerancias,
        "criterios": reg.criterios,
        "lectura_plano": reg.lectura_plano,
    }


# =============================================================================
#  Lectura de planos
# =============================================================================

def nombre_seguro(nombre):
    return re.sub(r"[^\w.\- ]", "_", nombre or "plano.pdf")[:120]


@app.post("/api/leer")
async def leer_plano(archivo: UploadFile = File(...)):
    """Recibe un PDF, lo guarda y devuelve todo lo que pudo interpretar."""
    if not (archivo.filename or "").lower().endswith(".pdf"):
        raise HTTPException(400, "Solo se pueden leer archivos PDF")

    PLANOS.mkdir(parents=True, exist_ok=True)
    nombre = nombre_seguro(archivo.filename)
    destino = PLANOS / nombre
    destino.write_bytes(await archivo.read())

    try:
        lectura = lector.leer(destino)
    except Exception as e:
        raise HTTPException(400, f"No se pudo leer el PDF: {e}")

    lectura["archivo"] = nombre
    lectura["propuesta"] = lector.a_producto(lectura)

    # Si el codigo ya existe, se compara contra la ficha guardada
    codigo = (lectura["campos"].get("codigo") or {}).get("valor")
    lectura["ya_existe"] = None
    if codigo:
        con = conexion()
        fila = con.execute("SELECT * FROM producto WHERE codigo=?",
                           (codigo.strip().upper(),)).fetchone()
        if fila:
            guardado = como_dict(fila)
            difs = []
            for campo in ("altura", "od", "id_int", "q", "hp"):
                nuevo = lectura["propuesta"].get(campo)
                viejo = guardado.get(campo)
                if nuevo is not None and viejo is not None and abs(float(nuevo) - float(viejo)) > 0.05:
                    difs.append({"campo": campo, "guardado": viejo, "leido": nuevo})
            veces = con.execute(
                "SELECT COUNT(*) FROM linea WHERE producto_codigo=?",
                (guardado["codigo"],)).fetchone()[0]
            # La ficha guardada viaja entera: si el codigo ya se fabrico, no hay
            # que volver a confirmar todo, solo lo que difiere.
            lectura["ya_existe"] = {"codigo": guardado["codigo"],
                                    "diferencias": difs, "veces": veces,
                                    "ficha": guardado}
        con.close()

    return lectura


@app.get("/api/plano/{nombre}/imagen")
def imagen_plano(nombre: str, zoom: float = 2.0):
    """La primera pagina del plano como imagen, para mostrarla y marcarla."""
    ruta = PLANOS / nombre_seguro(nombre)
    if not ruta.exists():
        raise HTTPException(404, "No se encuentra el plano")
    doc = pymupdf.open(ruta)
    pix = doc[0].get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
    png = pix.tobytes("png")
    doc.close()
    return Response(png, media_type="image/png")


@app.get("/api/plano/{nombre}/pdf")
def pdf_plano(nombre: str):
    ruta = PLANOS / nombre_seguro(nombre)
    if not ruta.exists():
        raise HTTPException(404, "No se encuentra el plano")
    return FileResponse(ruta, media_type="application/pdf")


class FichaGuardar(BaseModel):
    producto: dict
    archivo: str | None = None
    nota: str | None = None


def _difieren(a, b):
    """True si dos valores son realmente distintos. Compara NÚMEROS como números
    (así 120 e 120.0 son iguales) y el resto como texto normalizado. Evita falsos
    'la ficha cambió' por int vs float o espacios."""
    if a in (None, "") and b in (None, ""):
        return False
    try:
        return abs(float(a) - float(b)) > 1e-9
    except (TypeError, ValueError):
        return str(a if a is not None else "").strip() != str(b if b is not None else "").strip()


@app.post("/api/guardar_ficha")
def guardar_ficha(datos: FichaGuardar):
    """Guarda la ficha confirmada por la persona. Lo leido nunca se guarda solo."""
    p = dict(datos.producto)
    codigo = (p.get("codigo") or "").strip().upper()
    if not codigo:
        raise HTTPException(400, "Falta el codigo del producto")
    p["codigo"] = codigo

    reg = R.cargar()
    ahora = datetime.now().isoformat(timespec="seconds")
    con = conexion_escritura()

    columnas = {c[1] for c in con.execute("PRAGMA table_info(producto)")}
    p = {k: v for k, v in p.items() if k in columnas}
    p.update({"origen": "plano", "revisar": 0, "reglas_version": reg.version,
              "actualizado": ahora, "familia": p.get("familia") or "cartucho"})

    anterior = con.execute("SELECT * FROM producto WHERE codigo=?", (codigo,)).fetchone()
    if anterior:
        sets = ", ".join(f"{k}=?" for k in p if k != "codigo")
        con.execute(f"UPDATE producto SET {sets} WHERE codigo=?",
                    [v for k, v in p.items() if k != "codigo"] + [codigo])
        for k, v in p.items():
            viejo = anterior[k] if k in anterior.keys() else None
            if _difieren(viejo, v):
                con.execute("""INSERT INTO historial
                    (fecha, entidad, entidad_id, campo, valor_anterior, valor_nuevo, nota)
                    VALUES (?,?,?,?,?,?,?)""",
                    (ahora, "producto", codigo, k, str(viejo), str(v),
                     datos.nota or "Confirmado desde el plano"))
    else:
        p["creado"] = ahora
        con.execute(f"INSERT INTO producto ({','.join(p)}) VALUES ({','.join('?' * len(p))})",
                    list(p.values()))
        con.execute("""INSERT INTO historial (fecha, entidad, entidad_id, nota)
                       VALUES (?,?,?,?)""",
                    (ahora, "producto", codigo, datos.nota or "Creado desde el plano"))

    if datos.archivo:
        con.execute("DELETE FROM plano WHERE producto_codigo=? AND nombre=?",
                    (codigo, datos.archivo))
        con.execute("""INSERT INTO plano (producto_codigo, nombre, ruta, normalizado, creado)
                       VALUES (?,?,?,?,?)""",
                    (codigo, datos.archivo, str(PLANOS / datos.archivo), 0, ahora))

    # reindexar el buscador para este producto
    con.execute("DELETE FROM producto_fts WHERE codigo=?", (codigo,))
    f = con.execute("""SELECT codigo, medio, soporte, nucleo_crudo, jaula_crudo
                       FROM producto WHERE codigo=?""", (codigo,)).fetchone()
    con.execute("""INSERT INTO producto_fts
                   (codigo, medio, soporte, nucleo_crudo, jaula_crudo, clientes)
                   VALUES (?,?,?,?,?,'')""",
                (f[0], f[1] or "", f[2] or "", f[3] or "", f[4] or ""))
    con.commit()
    con.close()
    return {"ok": True, "codigo": codigo, "creado": anterior is None}


# =============================================================================
#  Ordenes de fabricacion
# =============================================================================

DIAS_ENTREGA = 45          # fecha de entrega por defecto = fecha de OC + 45 dias
ESTADOS = ["pendiente", "en_produccion", "pausada", "finalizada"]


def materiales_de(d):
    """Los materiales de un elemento, candidatos a compra interna."""
    out = []

    def add(clave, etiqueta, texto):
        t = (str(texto).strip() if texto is not None else "")
        if t and t != "-":
            out.append({"clave": clave, "etiqueta": etiqueta, "texto": t})

    add("medio", "Medio filtrante", d.get("medio"))
    add("medio_2", "Medio filtrante 2", d.get("medio_2"))
    add("medio_3", "Medio filtrante 3", d.get("medio_3"))
    add("nucleo", "Material del núcleo", d.get("nucleo_material") or d.get("nucleo_crudo"))
    add("nucleo_int", "Material del núcleo interm.",
        d.get("nucleo_int_material") or d.get("nucleo_int_crudo"))
    add("jaula", "Material de la jaula", d.get("jaula_material") or d.get("jaula_crudo"))
    add("tapa", "Tapa", d.get("tapa"))
    add("tapa_2", "Tapa 2", d.get("tapa_2"))
    add("adhesivo", "Adhesivo", d.get("adhesivo"))
    add("sello", "Sello / junta", d.get("sello"))
    add("sello_2", "Sello / junta 2", d.get("sello_2"))
    return out


def _resumen_linea(fila, reg):
    """Los datos congelados de una linea, con sus calculos."""
    d = json.loads(fila["datos_json"]) if fila["datos_json"] else {}
    calc, avisos = calcular_dict(d, reg)
    return d, calc, avisos


RX_MOLDE_TXT = re.compile(r"molde\s*[ØO]?\s*(\d+(?:[.,]\d+)?)", re.I)


def molde_de_texto(texto):
    """Saca el numero de molde del texto crudo ('...Molde Ø105' -> 105.0).
    Para los espiralados viejos que tienen el molde en el texto pero no en el campo."""
    if not texto:
        return None
    m = RX_MOLDE_TXT.search(str(texto))
    return float(m.group(1).replace(",", ".")) if m else None


def _aplicar_manual(item, manual):
    """Si Ingenieria cargo el desarrollo a mano ('<pieza>_desarrollo_manual' en
    datos_json), ese valor pisa al calculado. El calculado no se pierde: queda
    en item['calculado'] y en el detalle, para poder volver atras (vacio =
    se calcula solo)."""
    if manual is None or str(manual).strip() == "":
        return item
    try:
        m = round(float(str(manual).replace(",", ".")), 1)
    except (TypeError, ValueError):
        return item
    calc_prev = item.get("valor")
    item["calculado"] = calc_prev
    item["manual"] = True
    item["valor"] = m
    item["detalle"] = ("Cargado a mano" +
                       (f" (calculado: {calc_prev:g} mm)" if calc_prev else " (no se calculaba)"))
    return item


def calcular_dict(d, reg):
    """Igual que calcular(), pero sobre un dict en vez de una fila."""
    calc = {}
    # Desarrollo de cada medio presente, segun su propia forma (plisado/rolado).
    # El rolado se calcula sobre el diametro de la estructura elegida:
    #   - estructura rolada:     Ø interno + sobreespesor
    #   - estructura espiralada: Ø externo del molde (tabla)
    calc["medio"] = {"valor": None, "detalle": "Sin medio"}
    sob = reg.parametros.get("sobreespesor_medio_rolado_mm", 2.5)
    for suf in ("", "_2", "_3"):
        mk = "medio" + suf
        if not d.get(mk):
            continue
        forma = d.get("tipo_medio" + suf)
        diam_rolado = None
        if forma == "rolado":
            pref = d.get(mk + "_sobre")
            if pref and d.get(f"{pref}_conformado") == "espiralado":
                molde = d.get(f"{pref}_molde") or molde_de_texto(d.get(f"{pref}_crudo"))
                if molde is not None:
                    diam_rolado = reg.externo_espiralado_rolado(float(molde))
            elif pref:
                di = d.get(f"{pref}_diam")
                if di is not None:
                    diam_rolado = float(di) + sob
        # Q/Hp/vueltas POR MEDIO: cada medio trae los suyos (q/q_2/q_3, etc.).
        v, expl = R.desarrollo_medio(reg, d, forma, diam_rolado,
                                     q=d.get("q" + suf), hp=d.get("hp" + suf),
                                     vueltas=d.get("vueltas" + suf))
        calc[mk] = {"valor": round(v, 1) if v else None, "detalle": expl,
                    "forma": forma, "sobre": d.get(mk + "_sobre")}
        _aplicar_manual(calc[mk], d.get(mk + "_desarrollo_manual"))

    # Altura de CADA estructura: la mas alta (principal) lleva la altura base;
    # las demas, 1 mm menos. Cual es la mas alta lo deciden las reglas de altura.
    base, alturas, ppal, expl = R.alturas_estructuras(reg, d)
    alt_est = round(base, 1) if base else None
    calc["altura_estructuras"] = {"valor": alt_est, "detalle": expl, "principal": ppal}

    for prefijo in ("nucleo", "nucleo_int", "jaula"):
        pieza = {k: d.get(f"{prefijo}_{k}") for k in
                 ("material", "conformado", "tipo_chapa", "espesor", "diam",
                  "molde", "kg_m2", "sin_molde")}
        if not R.lleva(d.get(f"{prefijo}_crudo")):
            calc[prefijo] = {"valor": None, "detalle": "No lleva"}
            continue
        alt_pieza = (alturas.get(prefijo) or {}).get("valor")
        alt_pieza = round(alt_pieza, 1) if alt_pieza is not None else None
        try:
            v, expl = R.desarrollo_estructura(reg, pieza)
        except R.ErrorDeRegla as e:
            v, expl = None, str(e)
        item = {"valor": round(v, 1) if v else None, "detalle": expl,
                "altura": alt_pieza,
                "principal": (alturas.get(prefijo) or {}).get("principal", False)}
        _aplicar_manual(item, d.get(f"{prefijo}_desarrollo_manual"))
        # etiqueta corta para la tabla de metalurgica: como cierra la chapa.
        # Los numeros salen de reglas.yaml (solapa y limite de espesor).
        if item["valor"]:
            tipo_chapa = pieza.get("tipo_chapa")
            esp = pieza.get("espesor")
            if tipo_chapa == "desplegado":
                item["corto"] = f"{reg.parametros['solapa_mm']:g} mm de solapa"
            elif esp is not None:
                limite = reg.parametros["espesor_limite_solapa_mm"]
                item["corto"] = (f"{reg.parametros['solapa_mm']:g} mm de solapa"
                                 if esp < limite else "a tope")
        if pieza.get("conformado") == "espiralado":
            try:
                # el material se consume por la altura de ESTA estructura
                g, det = R.consumo_espiralado(reg, pieza, alt_pieza or d.get("altura"),
                                              pieza.get("material"))
                if g:
                    item["consumo_g"] = round(g)
                    item["consumo_detalle"] = det
            except R.ErrorDeRegla:
                pass
        calc[prefijo] = item

    datos = {k: v for k, v in
             {"ID": d.get("id_int"), "OD": d.get("od"),
              "Q": d.get("q"), "Hp": d.get("hp")}.items() if v is not None}
    return calc, reg.validar(datos)


# =============================================================================
#  Editar y borrar
# =============================================================================

class DatosLinea(BaseModel):
    datos: dict
    usuario: str | None = None
    nota: str | None = None


@app.post("/api/linea/{linea_id}/datos")
def editar_linea(linea_id: int, cambio: DatosLinea):
    """
    Corrige los datos tecnicos de una linea ya lanzada.
    No toca la ficha del producto: corrige ESTA orden. Cada campo modificado
    queda en el historial.
    """
    ahora = datetime.now().isoformat(timespec="seconds")
    con = conexion_escritura()
    f = con.execute("SELECT datos_json FROM linea WHERE id=?", (linea_id,)).fetchone()
    if not f:
        con.close()
        raise HTTPException(404, "No existe esa linea")

    antes = json.loads(f["datos_json"] or "{}")
    despues = dict(antes)
    cambiados = []
    for k, v in cambio.datos.items():
        if str(antes.get(k) or "") != str(v or ""):
            cambiados.append({"campo": k, "antes": antes.get(k), "despues": v})
            despues[k] = v

    con.execute("UPDATE linea SET datos_json=?, actualizado=? WHERE id=?",
                (json.dumps(despues, ensure_ascii=False), ahora, linea_id))
    for c in cambiados:
        con.execute("""INSERT INTO historial
            (fecha, usuario, entidad, entidad_id, campo, valor_anterior, valor_nuevo, nota)
            VALUES (?,?,?,?,?,?,?,?)""",
            (ahora, cambio.usuario, "linea", str(linea_id), c["campo"],
             str(c["antes"]), str(c["despues"]),
             cambio.nota or "Corregido a mano en la orden"))
    con.commit()
    con.close()
    return {"ok": True, "cambiados": cambiados}


# =============================================================================
#  Re-edición completa de una OF activa (Ingeniería): planos + cotas, sin borrarla
# =============================================================================

class ReabrirIn(BaseModel):
    usuario: str | None = None


@app.post("/api/linea/{linea_id}/reabrir")
def reabrir_linea(linea_id: int, r: ReabrirIn = ReabrirIn()):
    """Marca la línea como 'en re-edición': sale de OF activas y aparece en
    'OF en proceso' hasta que Ingeniería confirme o cancele. No pierde nada."""
    ahora = datetime.now().isoformat(timespec="seconds")
    con = conexion_escritura()
    f = con.execute("SELECT id FROM linea WHERE id=?", (linea_id,)).fetchone()
    if not f:
        con.close()
        raise HTTPException(404, "No existe esa linea")
    con.execute("UPDATE linea SET reedicion=1, actualizado=? WHERE id=?", (ahora, linea_id))
    con.execute("""INSERT INTO historial (fecha, usuario, entidad, entidad_id, nota)
                   VALUES (?,?,?,?,?)""",
                (ahora, r.usuario, "linea", str(linea_id),
                 "Reabierta para editar (volvió a 'en proceso')"))
    con.commit()
    con.close()
    return {"ok": True}


@app.post("/api/linea/{linea_id}/cancelar_reedicion")
def cancelar_reedicion(linea_id: int, r: ReabrirIn = ReabrirIn()):
    """Cancela la re-edición sin cambiar nada: vuelve a activas tal cual estaba."""
    ahora = datetime.now().isoformat(timespec="seconds")
    con = conexion_escritura()
    con.execute("UPDATE linea SET reedicion=0, actualizado=? WHERE id=?", (ahora, linea_id))
    con.execute("""INSERT INTO historial (fecha, usuario, entidad, entidad_id, nota)
                   VALUES (?,?,?,?,?)""",
                (ahora, r.usuario, "linea", str(linea_id), "Re-edición cancelada"))
    con.commit()
    con.close()
    return {"ok": True}


class ReedicionIn(BaseModel):
    producto: dict
    cantidad: int | None = None
    archivos: list[str] = []
    etiqueta: str | None = None
    usuario: str | None = None


@app.post("/api/linea/{linea_id}/reeditar")
def reeditar_linea(linea_id: int, datos: ReedicionIn):
    """Confirma la re-edición: reemplaza planos y datos técnicos de ESTA orden y
    la devuelve a activas. NO toca la ficha de la biblioteca."""
    ahora = datetime.now().isoformat(timespec="seconds")
    con = conexion_escritura()
    f = con.execute("SELECT producto_codigo, datos_json FROM linea WHERE id=?",
                    (linea_id,)).fetchone()
    if not f:
        con.close()
        raise HTTPException(404, "No existe esa linea")

    codigo = (f["producto_codigo"] or "").strip().upper()
    # se parte de lo que había congelado y se superpone lo editado (no se pierde
    # ningún campo que el editor no muestre)
    congelado = json.loads(f["datos_json"] or "{}")
    congelado.update({k: v for k, v in (datos.producto or {}).items()})
    principal = datos.archivos[0] if datos.archivos else None

    con.execute("""UPDATE linea SET datos_json=?, cantidad=?, etiqueta=?,
                       plano_nombre=?, reedicion=0, actualizado=? WHERE id=?""",
                (json.dumps(congelado, ensure_ascii=False), datos.cantidad,
                 (datos.etiqueta or "").strip() or None, principal, ahora, linea_id))

    # se reemplazan los planos de la línea por los nuevos
    con.execute("DELETE FROM plano WHERE linea_id=?", (linea_id,))
    for archivo in datos.archivos:
        con.execute("""INSERT INTO plano (producto_codigo, linea_id, nombre, ruta, creado)
                       VALUES (?,?,?,?,?)""",
                    (codigo, linea_id, archivo, str(PLANOS / archivo), ahora))

    con.execute("""INSERT INTO historial (fecha, usuario, entidad, entidad_id, nota)
                   VALUES (?,?,?,?,?)""",
                (ahora, datos.usuario, "linea", str(linea_id),
                 f"Re-editada por Ingeniería · {len(datos.archivos)} plano(s)"))
    con.commit()
    con.close()
    return {"ok": True, "planos": datos.archivos}


@app.delete("/api/of/{lote}")
def borrar_orden(lote: str):
    """Borra un lote entero con sus lineas. No toca las fichas de la biblioteca."""
    con = conexion_escritura()
    f = con.execute("SELECT 1 FROM lote WHERE codigo=?", (lote,)).fetchone()
    if not f:
        con.close()
        raise HTTPException(404, "No existe ese lote")
    ids = [r[0] for r in con.execute("SELECT id FROM linea WHERE lote_codigo=?", (lote,))]
    for i in ids:
        con.execute("DELETE FROM comentario WHERE linea_id=?", (i,))
        con.execute("DELETE FROM plano WHERE linea_id=?", (i,))
    con.execute("DELETE FROM linea WHERE lote_codigo=?", (lote,))
    con.execute("DELETE FROM lote WHERE codigo=?", (lote,))
    con.execute("""INSERT INTO historial (fecha, entidad, entidad_id, nota)
                   VALUES (?,?,?,?)""",
                (datetime.now().isoformat(timespec="seconds"), "lote", lote,
                 f"Lote borrado con sus {len(ids)} linea(s)"))
    con.commit()
    con.close()
    return {"ok": True, "lineas_borradas": len(ids)}


@app.get("/api/of/proximo")
def proximo_lote(fecha_oc: str = None):
    """
    Propone el proximo numero de lote y la fecha de entrega.
    El numero es una propuesta: los SPF no siempre van de a uno, asi que
    queda editable.
    """
    con = conexion()
    numeros = []
    for (cod,) in con.execute("SELECT codigo FROM lote"):
        m = re.match(r"^SPF-(\d+)", cod or "", re.I)
        if m:
            numeros.append(int(m.group(1)))
    con.close()
    # Incluir las OF en proceso (carpeta que alimenta Ariana) para no repetir un SPF ya reservado
    if EN_PROCESO.is_dir():
        for d in EN_PROCESO.iterdir():
            m = re.match(r"^SPF-(\d+)", d.name, re.I)
            if m:
                numeros.append(int(m.group(1)))
    proximo = f"SPF-{max(numeros) + 1}" if numeros else "SPF-1"

    try:
        base = datetime.fromisoformat(fecha_oc) if fecha_oc else datetime.now()
    except ValueError:
        base = datetime.now()
    return {
        "lote": proximo,
        "ultimo": f"SPF-{max(numeros)}" if numeros else None,
        "fecha_oc": base.date().isoformat(),
        "fecha_entrega": (base + timedelta(days=DIAS_ENTREGA)).date().isoformat(),
        "dias_entrega": DIAS_ENTREGA,
    }


@app.get("/api/en_proceso")
def en_proceso():
    """OF EN PROCESO: lee en vivo la carpeta que alimenta Ariana (SPF-XXXX-CLIENTE/)."""
    items = []
    if EN_PROCESO.is_dir():
        exts = {".pdf", ".png", ".jpg", ".jpeg", ".dwg", ".dxf"}
        for d in sorted(EN_PROCESO.iterdir(), key=lambda p: p.name):
            if not d.is_dir():
                continue
            datos = {}
            dj = d / "datos.json"
            if dj.exists():
                try:
                    datos = json.loads(dj.read_text(encoding="utf-8"))
                except Exception:
                    datos = {}
            planos = [p.name for p in d.iterdir() if p.suffix.lower() in exts]
            spf = datos.get("spf") or "-".join(d.name.split("-")[:2])
            cliente = datos.get("cliente") or d.name.split("-", 2)[-1]
            items.append({
                "carpeta": d.name, "spf": spf, "cliente": cliente,
                "oc_numero": datos.get("oc_numero"), "vendedor": datos.get("vendedor"),
                "fecha_entrega": datos.get("fecha_entrega"), "origen": datos.get("origen", "manual"),
                "planos": planos, "tiene_plano": bool(planos),
            })

    # OF ya activas que Ingeniería reabrió para editar (reedicion=1): se muestran
    # acá para poder retomarlas; se editan en vivo, no viven en la carpeta.
    con = conexion()
    reab = con.execute("""SELECT l.id, l.lote_codigo, l.nro, l.producto_codigo, l.cantidad,
                                 lo.cliente, lo.fecha_entrega, lo.vendedor
                          FROM linea l JOIN lote lo ON lo.codigo = l.lote_codigo
                          WHERE COALESCE(l.reedicion,0) = 1
                          ORDER BY l.actualizado DESC""").fetchall()
    con.close()
    for r in reab:
        items.append({
            "carpeta": None, "reedicion": True, "linea_id": r["id"],
            "spf": f"{r['lote_codigo']}-{r['nro']}", "cliente": r["cliente"],
            "producto": r["producto_codigo"],
            "oc_numero": None, "vendedor": r["vendedor"],
            "fecha_entrega": r["fecha_entrega"], "origen": "re-edición",
            "planos": [], "tiene_plano": False,
        })
    return items


@app.delete("/api/en_proceso/{carpeta}")
def quitar_en_proceso(carpeta: str):
    """Se llama al confirmar una OF que venia de la carpeta: ya no esta 'en proceso'."""
    if "/" in carpeta or "\\" in carpeta or ".." in carpeta or not carpeta.upper().startswith("SPF-"):
        raise HTTPException(400, "Nombre de carpeta invalido")
    d = EN_PROCESO / carpeta
    if d.is_dir():
        shutil.rmtree(d, ignore_errors=True)
    return {"ok": True}


@app.get("/api/clientes")
def clientes():
    con = conexion()
    filas = con.execute("""SELECT cliente, COUNT(*) n FROM lote
                           WHERE cliente IS NOT NULL AND TRIM(cliente) <> ''
                           GROUP BY cliente ORDER BY n DESC""").fetchall()
    con.close()
    return [f["cliente"] for f in filas]


def _frontmatter(texto):
    """Dict del frontmatter YAML simple (key: value) de un .md de Obsidian."""
    if not texto.startswith("---"):
        return {}
    fin = texto.find("\n---", 3)
    if fin == -1:
        return {}
    datos = {}
    for linea in texto[3:fin].splitlines():
        if ":" in linea:
            k, _, v = linea.partition(":")
            datos[k.strip()] = v.strip()
    return datos


@app.get("/api/vendedores")
def vendedores():
    """Vendedores y el vendedor asignado a cada cliente (del vault de Ariana).
    Para autocompletar y precargar el vendedor al cargar una Nueva OF."""
    por_cliente, vends = {}, set()
    if VAULT_CLIENTES.is_dir():
        for md in VAULT_CLIENTES.glob("*.md"):
            try:
                fm = _frontmatter(md.read_text(encoding="utf-8"))
            except Exception:
                continue
            vend = (fm.get("vendedor") or "").strip()
            if vend and vend.lower() not in ("none", "null", "-"):
                por_cliente[md.stem.strip().upper()] = vend
                vends.add(vend)
    # sumar los vendedores que ya aparecen en el historial de GASPI
    try:
        con = conexion()
        for r in con.execute("SELECT DISTINCT vendedor FROM lote "
                             "WHERE vendedor IS NOT NULL AND TRIM(vendedor) <> ''"):
            vends.add(r["vendedor"].strip())
        con.close()
    except Exception:
        pass
    return {"vendedores": sorted(vends), "por_cliente": por_cliente}


class LineaNueva(BaseModel):
    producto: dict
    cantidad: int | None = None
    archivos: list[str] = []          # una linea puede tener varios planos
    guardar_ficha: bool = True
    etiqueta: str | None = None       # heredada al repetir un producto


class OrdenNueva(BaseModel):
    lote: str
    cliente: str
    fecha_oc: str | None = None
    fecha_entrega: str | None = None
    vendedor: str | None = None
    observaciones: str | None = None
    lineas: list[LineaNueva]


@app.post("/api/of")
def crear_orden(orden: OrdenNueva):
    """
    Crea el lote y una linea por plano.
    Los datos tecnicos de cada linea quedan CONGELADOS en datos_json.
    """
    lote = (orden.lote or "").strip().upper()
    if not lote:
        raise HTTPException(400, "Falta el numero de lote")
    if not orden.lineas:
        raise HTTPException(400, "La orden no tiene ninguna linea")

    reg = R.cargar()
    ahora = datetime.now().isoformat(timespec="seconds")
    con = conexion_escritura()

    if con.execute("SELECT 1 FROM lote WHERE codigo=?", (lote,)).fetchone():
        con.close()
        raise HTTPException(400, f"El lote {lote} ya existe")

    con.execute("""INSERT INTO lote
        (codigo, cliente, fecha_oc, fecha_entrega, vendedor, observaciones, creado)
        VALUES (?,?,?,?,?,?,?)""",
        (lote, orden.cliente, orden.fecha_oc, orden.fecha_entrega,
         orden.vendedor, orden.observaciones, ahora))

    columnas = {c[1] for c in con.execute("PRAGMA table_info(producto)")}
    creadas = []

    for i, ln in enumerate(orden.lineas, start=1):
        p = dict(ln.producto)
        codigo = (p.get("codigo") or "").strip().upper()
        if not codigo:
            con.rollback(); con.close()
            raise HTTPException(400, f"La linea {i} no tiene codigo de producto")
        p["codigo"] = codigo

        # La ficha del producto se actualiza (es la biblioteca)...
        if ln.guardar_ficha:
            campos = {k: v for k, v in p.items() if k in columnas}
            campos.update({"origen": "plano", "revisar": 0,
                           "reglas_version": reg.version, "actualizado": ahora,
                           "familia": campos.get("familia") or "cartucho"})
            existe = con.execute("SELECT 1 FROM producto WHERE codigo=?",
                                 (codigo,)).fetchone()
            if existe:
                sets = ", ".join(f"{k}=?" for k in campos if k != "codigo")
                con.execute(f"UPDATE producto SET {sets} WHERE codigo=?",
                            [v for k, v in campos.items() if k != "codigo"] + [codigo])
            else:
                campos["creado"] = ahora
                con.execute(
                    f"INSERT INTO producto ({','.join(campos)}) "
                    f"VALUES ({','.join('?' * len(campos))})", list(campos.values()))
            con.execute("DELETE FROM producto_fts WHERE codigo=?", (codigo,))
            f = con.execute("""SELECT codigo, medio, soporte, nucleo_crudo, jaula_crudo
                               FROM producto WHERE codigo=?""", (codigo,)).fetchone()
            con.execute("""INSERT INTO producto_fts
                (codigo, medio, soporte, nucleo_crudo, jaula_crudo, clientes)
                VALUES (?,?,?,?,?,?)""",
                (f[0], f[1] or "", f[2] or "", f[3] or "", f[4] or "", orden.cliente or ""))

        # ...pero la LINEA se queda con una copia congelada.
        # Se congela la FICHA COMO QUEDO, no lo que leyo el plano: la ficha
        # puede tener datos que el plano no menciona (los que ya estaban de
        # antes). Si congelaramos solo la lectura, el aviso "la ficha cambio"
        # saltaria en falso apenas creada la orden.
        guardada = con.execute("SELECT * FROM producto WHERE codigo=?",
                               (codigo,)).fetchone()
        congelado = como_dict(guardada) if guardada else {}
        # Los campos que trae la linea se conservan ENCIMA de la ficha de
        # biblioteca. Para un repetido, 'p' es la ficha CONGELADA de la
        # fabricacion anterior e incluye decisiones por-OF que no viven en la
        # biblioteca (tapa_tipo, tapa_2_tipo, tapas_distintas, etc.): asi al
        # repetir el lote quedan guardadas.
        congelado.update({k: v for k, v in p.items() if v is not None})

        # el primer plano queda como el "principal" (la miniatura de la lista)
        principal = ln.archivos[0] if ln.archivos else None
        cur = con.execute("""INSERT INTO linea
            (lote_codigo, nro, producto_codigo, cantidad, estado, datos_json,
             reglas_version, plano_nombre, etiqueta, creado, actualizado)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (lote, i, codigo, ln.cantidad, "pendiente",
             json.dumps(congelado, ensure_ascii=False), reg.version, principal,
             (ln.etiqueta or "").strip() or None, ahora, ahora))
        creadas.append({"id": cur.lastrowid, "nro": i, "codigo": codigo})

        for archivo in ln.archivos:
            con.execute("""INSERT INTO plano
                (producto_codigo, linea_id, nombre, ruta, creado)
                VALUES (?,?,?,?,?)""",
                (codigo, cur.lastrowid, archivo, str(PLANOS / archivo), ahora))

        con.execute("""INSERT INTO historial (fecha, entidad, entidad_id, nota)
                       VALUES (?,?,?,?)""",
                    (ahora, "linea", str(cur.lastrowid),
                     f"Linea creada en {lote} desde el plano"))

    con.commit()
    con.close()

    # Notificacion automatica por mail (si esta configurada): la OF se envio a
    # produccion (entro a 'activas'). Nunca rompe la creacion de la OF.
    try:
        import mailer
        lineas_txt = []
        for ln in orden.lineas:
            cod = (ln.producto.get("codigo") or "").strip().upper()
            lineas_txt.append(cod + (f" — {ln.cantidad} u" if ln.cantidad else ""))
        mailer.notificar_of_produccion(lote, orden.cliente, lineas_txt,
                                       fecha_entrega=orden.fecha_entrega,
                                       vendedor=orden.vendedor)
    except Exception:
        pass

    return {"ok": True, "lote": lote, "lineas": creadas}


@app.get("/api/of")
def listar_of(estado: str = "activas"):
    """Lotes con el resumen del estado de sus lineas."""
    con = conexion()
    filas = con.execute("""
        SELECT lo.codigo, lo.cliente, lo.fecha_oc, lo.fecha_entrega, lo.vendedor,
               COUNT(l.id) AS lineas,
               SUM(l.estado = 'finalizada')    AS finalizadas,
               SUM(l.estado = 'en_produccion') AS en_produccion,
               SUM(l.estado = 'pausada')       AS pausadas,
               SUM(l.estado = 'pendiente')     AS pendientes,
               SUM(COALESCE(l.reedicion,0) = 1) AS en_reedicion,
               SUM(l.compra_json IS NOT NULL AND l.compra_json <> '') AS con_compra,
               SUM(COALESCE(l.cantidad, 0))    AS total_piezas
        FROM lote lo JOIN linea l ON l.lote_codigo = lo.codigo
        GROUP BY lo.codigo
        ORDER BY lo.fecha_entrega IS NULL, lo.fecha_entrega, lo.codigo DESC""").fetchall()
    con.close()

    salida = []
    for f in filas:
        d = como_dict(f)
        d["completo"] = d["lineas"] > 0 and d["finalizadas"] == d["lineas"]
        # trabajo "vivo" que NO está en re-edición (las reabiertas viven en "en proceso")
        activas_reales = d["lineas"] - (d["finalizadas"] or 0) - (d["en_reedicion"] or 0)
        if estado == "activas" and (d["completo"] or activas_reales <= 0):
            continue
        if estado == "finalizadas" and not d["completo"]:
            continue
        salida.append(d)
    return {"total": len(salida), "lotes": salida}


# =============================================================================
#  Tablero de avance (% por OF). La pantalla vive en Ariana; aca esta la API.
# =============================================================================
_TAB_TAPAS = {
    "repujadas":   ["stock|compras", "repujado", "cincado"],
    "mecanizadas": ["stock|compras", "mecanizado", "cincado"],
    "impresas3d":  ["stock|compras"],
    "plasticas":   ["stock|compras"],
}
_TAB_ESTRUCTURA = ["stock|compra", "corte", "rolado", "soldado", "cincado"]
_TAB_MEDIO = {"plisado": ["stock|compra", "plisado", "corte"],
              "rolado":  ["stock|compra", "rolado"]}
_TAB_SELLO = ["stock|compra"]


def _tipo_tapa_de(texto):
    t = (texto or "").lower()
    if "repuj" in t: return "repujadas"
    if "mecaniz" in t or "tornead" in t: return "mecanizadas"
    if "3d" in t or "impres" in t: return "impresas3d"
    if "plastic" in t or "plástic" in t or "inyect" in t: return "plasticas"
    return "repujadas"


def avance_linea(d, procesos, estado=None):
    """% de avance de una linea = pasos hechos / pasos totales de las partes que
    lleva (tapas, sellos, nucleo, nucleo intermedio, jaula, cada medio). Una
    parte marcada 'completa' cuenta todos sus pasos. Linea finalizada = 100.
    Devuelve (porcentaje, hechos, totales, detalle)."""
    d = d or {}; procesos = procesos or {}
    partes = []
    if R.lleva(d.get("tapa")):
        tipo1 = d.get("tapa_tipo") or procesos.get("_tapa_tipo") or _tipo_tapa_de(d.get("tapa"))
        partes.append(("tapas", "Tapas", _TAB_TAPAS.get(tipo1, _TAB_TAPAS["repujadas"])))
        if d.get("tapas_distintas"):
            tipo2 = d.get("tapa_2_tipo") or _tipo_tapa_de(d.get("tapa_2")) or tipo1
            partes.append(("tapas_2", "Tapa 2", _TAB_TAPAS.get(tipo2, _TAB_TAPAS["repujadas"])))
    if R.lleva(d.get("sello")) or R.lleva(d.get("sello_2")):
        partes.append(("sellos", "Sellos", _TAB_SELLO))
    for pref, et in (("nucleo", "Núcleo"), ("nucleo_int", "Núcleo interm."), ("jaula", "Jaula")):
        if R.lleva(d.get(pref + "_crudo")):
            partes.append((pref, et, _TAB_ESTRUCTURA))
    for suf in ("", "_2", "_3"):
        if d.get("medio" + suf):
            forma = (d.get("tipo_medio" + suf) or "plisado").lower()
            partes.append(("medio" + suf, "Medio" + (suf.replace("_", " ") if suf else ""),
                           _TAB_MEDIO.get(forma, _TAB_MEDIO["plisado"])))
    hechos = totales = 0
    detalle = []
    for base, et, pasos in partes:
        completa = bool(procesos.get(base))
        h = 0
        for paso in pasos:
            ok = completa or any(procesos.get(f"{base}_{alt}") for alt in paso.split("|"))
            h += 1 if ok else 0
        hechos += h; totales += len(pasos)
        detalle.append({"parte": base, "etiqueta": et, "hechos": h, "total": len(pasos),
                        "completa": completa})
    if estado == "finalizada":
        return 100, totales, totales, detalle
    pct = round(100 * hechos / totales) if totales else 0
    return pct, hechos, totales, detalle


@app.get("/api/tablero")
def tablero(dias_hecho: int = 30):
    """Tarjetas del tablero de avance: una por OF (lote). Columna automatica:
    pendiente (0 %), en_curso (algo empezado), hecho (100 % o todas finalizadas)."""
    con = conexion()
    filas = con.execute("""
        SELECT l.id, l.lote_codigo, l.nro, l.producto_codigo, l.cantidad, l.estado,
               l.etiqueta, l.datos_json, l.procesos_json, l.actualizado,
               COALESCE(l.reedicion,0) AS reedicion,
               lo.cliente, lo.fecha_entrega, lo.vendedor
        FROM linea l JOIN lote lo ON lo.codigo = l.lote_codigo
        ORDER BY lo.fecha_entrega IS NULL, lo.fecha_entrega, l.lote_codigo DESC, l.nro""").fetchall()
    con.close()
    lotes = {}
    for f in filas:
        d = json.loads(f["datos_json"] or "{}")
        pr = json.loads(f["procesos_json"] or "{}")
        pct, h, t, det = avance_linea(d, pr, f["estado"])
        lo = lotes.setdefault(f["lote_codigo"], {
            "lote": f["lote_codigo"], "cliente": f["cliente"], "vendedor": f["vendedor"],
            "fecha_entrega": f["fecha_entrega"], "lineas": [], "ultimo_mov": None})
        lo["lineas"].append({
            "id": f["id"], "nro": f["nro"], "producto": f["producto_codigo"],
            "cantidad": f["cantidad"], "etiqueta": f["etiqueta"], "estado": f["estado"],
            "reedicion": bool(f["reedicion"]), "avance": pct, "hechos": h, "total": t, "partes": det})
        if f["actualizado"] and (lo["ultimo_mov"] is None or f["actualizado"] > lo["ultimo_mov"]):
            lo["ultimo_mov"] = f["actualizado"]
    hoy = datetime.now()
    salida = {"pendiente": [], "en_curso": [], "hecho": []}
    for lo in lotes.values():
        ls = lo["lineas"]
        lo["avance"] = round(sum(x["avance"] for x in ls) / len(ls)) if ls else 0
        lo["piezas"] = sum((x["cantidad"] or 0) for x in ls)
        todas_fin = all(x["estado"] == "finalizada" for x in ls)
        if todas_fin or lo["avance"] >= 100:
            col = "hecho"
            if lo["ultimo_mov"]:
                try:
                    if (hoy - datetime.fromisoformat(lo["ultimo_mov"])).days > dias_hecho:
                        continue
                except ValueError:
                    pass
        elif lo["avance"] > 0 or any(x["estado"] == "en_produccion" for x in ls):
            col = "en_curso"
        else:
            col = "pendiente"
        lo["columna"] = col
        salida[col].append(lo)
    salida["hecho"].sort(key=lambda x: x["ultimo_mov"] or "", reverse=True)
    return {"hoy": hoy.date().isoformat(), "dias_hecho": dias_hecho, "columnas": salida,
            "totales": {k: len(v) for k, v in salida.items()}}


# =============================================================================
#  Demoras productivas (registro de demoras de entrega). Reglas:
#   - Una OF esta "entregada" al finalizar su ULTIMA linea (fecha del historial,
#     campo=estado -> finalizada; no se usa linea.actualizado porque lo mueven
#     compras/edits posteriores).
#   - demora_dias = entregado - fecha_entrega prometida (dias corridos).
#   - TARDE si demora_dias >= DEMORA_UMBRAL (3); si no, en fecha.
#   - KPI mensual por mes de entregado. Lotes sin fecha prometida o sin fecha de
#     finalizacion quedan fuera del KPI, contados aparte.
#   - lote.demora_excluir=1 (con nota) saca la OF del informe (pruebas, ejemplos).
#   - demora_historico: meses anteriores con el KPI de la planilla previa.
# =============================================================================
DEMORA_UMBRAL = 3


class DemoraExcluir(BaseModel):
    lote: str
    excluir: bool = True
    nota: str | None = None


class DemoraHistorico(BaseModel):
    mes: str                       # YYYY-MM
    en_fecha: int | None = None    # None en ambos = borrar el mes
    tarde: int | None = None
    nota: str | None = None


def _rol_pedido(request: Request):
    """Rol de quien pide (cookie firmada) o 'ariana' si viene del proxy con firma."""
    r = _rol_de_token(request.cookies.get("gaspi_sesion", ""))
    if r:
        return r
    return "ariana" if _es_ariana(request) else None


def _actualizar_demora_lote(con, lote_codigo):
    """Recalcula entregado_en / demora_dias / demora_estado de un lote."""
    lo = con.execute("SELECT fecha_entrega FROM lote WHERE codigo=?", (lote_codigo,)).fetchone()
    if not lo:
        return None
    lineas = con.execute("SELECT id, estado FROM linea WHERE lote_codigo=?", (lote_codigo,)).fetchall()
    entregado = None
    if lineas and all(l["estado"] == "finalizada" for l in lineas):
        ids = [str(l["id"]) for l in lineas]
        fechas = [r[0] for r in con.execute(
            f"""SELECT MAX(fecha) FROM historial
                WHERE entidad='linea' AND campo='estado' AND valor_nuevo='finalizada'
                  AND entidad_id IN ({",".join("?" * len(ids))}) GROUP BY entidad_id""", ids)]
        if len(fechas) == len(ids) and all(fechas):
            entregado = max(fechas)
    dias, estado = None, None
    if entregado and lo["fecha_entrega"]:
        try:
            dias = (date.fromisoformat(entregado[:10]) - date.fromisoformat(str(lo["fecha_entrega"])[:10])).days
            estado = "tarde" if dias >= DEMORA_UMBRAL else "en_fecha"
        except ValueError:
            dias, estado = None, None
    con.execute("UPDATE lote SET entregado_en=?, demora_dias=?, demora_estado=? WHERE codigo=?",
                (entregado, dias, estado, lote_codigo))
    return {"lote": lote_codigo, "entregado_en": entregado, "demora_dias": dias, "demora_estado": estado}


def _recalcular_demoras_todas():
    con = conexion_escritura()
    n = 0
    for (c,) in con.execute("SELECT codigo FROM lote").fetchall():
        _actualizar_demora_lote(con, c); n += 1
    con.commit(); con.close()
    return n


@app.get("/api/demoras")
def demoras(request: Request, meses: int = 12, recalcular: int = 0):
    """Resumen mensual + detalle por OF. Lo ven ingenieria y produccion (no compras)."""
    rol = _rol_pedido(request)
    if rol == "compras":
        raise HTTPException(403, "Sin acceso a demoras")
    if recalcular and rol in ("ingenieria", "ariana"):
        _recalcular_demoras_todas()
    con = conexion()
    filas = con.execute("""
        SELECT lo.codigo, lo.cliente, lo.vendedor, lo.fecha_entrega, lo.entregado_en,
               lo.demora_dias, lo.demora_estado, lo.demora_excluir, lo.demora_nota,
               COUNT(l.id) AS lineas, SUM(l.estado='finalizada') AS finalizadas,
               GROUP_CONCAT(DISTINCT l.producto_codigo) AS productos
        FROM lote lo JOIN linea l ON l.lote_codigo = lo.codigo
        GROUP BY lo.codigo""").fetchall()
    historico = {h["mes"]: dict(h) for h in con.execute(
        "SELECT mes, en_fecha, tarde, fuente, nota FROM demora_historico ORDER BY mes").fetchall()}
    con.close()
    hoy = datetime.now().date()
    por_mes, detalle = {}, {}
    sin_prometida = sin_entregado = 0
    abiertas_vencidas, excluidas = [], []
    for mes, h in historico.items():
        por_mes[mes] = {"mes": mes, "en_fecha": h["en_fecha"], "tarde": h["tarde"],
                        "total": h["en_fecha"] + h["tarde"], "fuente": h["fuente"] or "planilla", "nota": h["nota"]}
        detalle[mes] = []
    for f in filas:
        completo = f["lineas"] > 0 and f["finalizadas"] == f["lineas"]
        if f["demora_excluir"]:
            excluidas.append({"spf": f["codigo"], "cliente": f["cliente"], "nota": f["demora_nota"],
                              "entregado": (f["entregado_en"] or "")[:10] or None, "estado": f["demora_estado"]})
            continue
        if completo:
            if not f["entregado_en"]:
                sin_entregado += 1
                continue
            if not f["fecha_entrega"] or f["demora_estado"] is None:
                sin_prometida += 1
                continue
            mes = f["entregado_en"][:7]
            m = por_mes.setdefault(mes, {"mes": mes, "en_fecha": 0, "tarde": 0, "total": 0, "fuente": "sistema"})
            if m["fuente"] == "sistema":        # mes historico: el KPI es el de la planilla, la OF solo se lista
                m["total"] += 1
                m["tarde" if f["demora_estado"] == "tarde" else "en_fecha"] += 1
            detalle.setdefault(mes, []).append({
                "spf": f["codigo"], "cliente": f["cliente"], "vendedor": f["vendedor"],
                "productos": f["productos"], "prometida": f["fecha_entrega"],
                "entregado": f["entregado_en"][:10], "dias": f["demora_dias"], "estado": f["demora_estado"]})
        elif f["fecha_entrega"]:
            try:
                atraso = (hoy - date.fromisoformat(str(f["fecha_entrega"])[:10])).days
            except ValueError:
                atraso = None
            if atraso is not None and atraso >= DEMORA_UMBRAL:
                abiertas_vencidas.append({"spf": f["codigo"], "cliente": f["cliente"], "prometida": f["fecha_entrega"],
                                          "dias": atraso, "finalizadas": f["finalizadas"], "lineas": f["lineas"]})
    mes_actual = hoy.strftime("%Y-%m")
    a_, m_ = map(int, (min(por_mes) if por_mes else mes_actual).split("-"))
    while f"{a_:04d}-{m_:02d}" <= mes_actual:
        k = f"{a_:04d}-{m_:02d}"
        por_mes.setdefault(k, {"mes": k, "en_fecha": 0, "tarde": 0, "total": 0, "fuente": "sistema"})
        detalle.setdefault(k, [])
        a_, m_ = (a_ + 1, 1) if m_ == 12 else (a_, m_ + 1)
    meses_lista = sorted(por_mes.values(), key=lambda m: m["mes"])[-max(1, meses):]
    for m in meses_lista:
        m["pct"] = round(100 * m["tarde"] / m["total"], 1) if m["total"] else 0.0
        detalle[m["mes"]].sort(key=lambda x: (x["estado"] != "tarde", -(x["dias"] or 0)))
    tot = {"en_fecha": sum(m["en_fecha"] for m in meses_lista), "tarde": sum(m["tarde"] for m in meses_lista)}
    tot["total"] = tot["en_fecha"] + tot["tarde"]
    tot["pct"] = round(100 * tot["tarde"] / tot["total"], 1) if tot["total"] else 0.0
    abiertas_vencidas.sort(key=lambda x: -x["dias"])
    excluidas.sort(key=lambda x: x["spf"])
    puede = rol in ("ingenieria", "ariana")
    return {"hoy": hoy.isoformat(), "umbral": DEMORA_UMBRAL, "meses": meses_lista,
            "detalle": {m["mes"]: detalle[m["mes"]] for m in meses_lista}, "totales": tot,
            "sin_datos": {"sin_entregado": sin_entregado, "sin_prometida": sin_prometida},
            "abiertas_vencidas": abiertas_vencidas, "excluidas": excluidas,
            "historico": sorted(historico.keys()),
            "puede_recalcular": puede, "puede_editar": puede}


@app.post("/api/demoras/excluir")
def demoras_excluir(d: DemoraExcluir, request: Request):
    """Saca (o vuelve a meter) una OF del informe de demoras. Solo ingenieria."""
    if _rol_pedido(request) not in ("ingenieria", "ariana"):
        raise HTTPException(403, "Solo ingenieria puede excluir OF del informe")
    con = conexion_escritura()
    if not con.execute("SELECT 1 FROM lote WHERE codigo=?", (d.lote,)).fetchone():
        con.close(); raise HTTPException(404, "OF inexistente")
    con.execute("UPDATE lote SET demora_excluir=?, demora_nota=? WHERE codigo=?",
                (1 if d.excluir else 0, (d.nota or "").strip() or None if d.excluir else None, d.lote))
    con.execute("INSERT INTO historial(fecha,usuario,entidad,entidad_id,campo,valor_anterior,valor_nuevo,nota) VALUES (?,?,?,?,?,?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), _rol_pedido(request), "lote", d.lote, "demora_excluir",
                 None, "1" if d.excluir else "0", d.nota))
    con.commit(); con.close()
    return {"ok": True, "lote": d.lote, "excluir": d.excluir}


@app.post("/api/demoras/historico")
def demoras_historico(d: DemoraHistorico, request: Request):
    """Carga o corrige el KPI de un mes anterior. en_fecha y tarde en None borran el mes."""
    if _rol_pedido(request) not in ("ingenieria", "ariana"):
        raise HTTPException(403, "Solo ingenieria puede cargar meses historicos")
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", d.mes or ""):
        raise HTTPException(400, "Mes invalido: usar AAAA-MM")
    con = conexion_escritura()
    if d.en_fecha is None and d.tarde is None:
        con.execute("DELETE FROM demora_historico WHERE mes=?", (d.mes,))
    else:
        ef, ta = max(0, int(d.en_fecha or 0)), max(0, int(d.tarde or 0))
        con.execute("""INSERT INTO demora_historico(mes,en_fecha,tarde,fuente,nota,actualizado) VALUES (?,?,?,?,?,?)
                       ON CONFLICT(mes) DO UPDATE SET en_fecha=excluded.en_fecha, tarde=excluded.tarde,
                       nota=COALESCE(excluded.nota, demora_historico.nota), actualizado=excluded.actualizado""",
                    (d.mes, ef, ta, "planilla", (d.nota or "").strip() or None, datetime.now().isoformat(timespec="seconds")))
    con.commit(); con.close()
    return {"ok": True, "mes": d.mes}


@app.get("/api/calendario_of")
def calendario_of(anio: int | None = None, mes: int | None = None):
    """Calendario de OF para produccion: una entrada por lote segun su fecha de
    entrega. Un lote esta 'completo' (se tacha) cuando TODAS sus lineas estan
    finalizadas. Ademas de los eventos del mes devuelve las vencidas sin
    terminar (de cualquier mes) y las activas sin fecha de entrega."""
    hoy = datetime.now().date()
    anio = anio or hoy.year
    mes = mes or hoy.month
    if not 1 <= mes <= 12:
        raise HTTPException(400, "mes invalido")
    ini = f"{anio:04d}-{mes:02d}-01"
    fin = f"{anio + (mes == 12):04d}-{(mes % 12) + 1:02d}-01"

    con = conexion()
    filas = con.execute("""
        SELECT l.id, l.lote_codigo, l.nro, l.producto_codigo, l.cantidad, l.estado,
               l.datos_json, l.procesos_json, l.actualizado,
               lo.cliente, lo.fecha_entrega, lo.vendedor
        FROM linea l JOIN lote lo ON lo.codigo = l.lote_codigo
        ORDER BY lo.fecha_entrega, l.lote_codigo, l.nro""").fetchall()
    fin_en = {int(r[0]): r[1] for r in con.execute("""
        SELECT entidad_id, MAX(fecha) FROM historial
        WHERE entidad='linea' AND campo='estado' AND valor_nuevo='finalizada'
        GROUP BY entidad_id""") if str(r[0]).isdigit()}
    con.close()

    lotes = {}
    for f in filas:
        d = json.loads(f["datos_json"] or "{}")
        pr = json.loads(f["procesos_json"] or "{}")
        pct = avance_linea(d, pr, f["estado"])[0]
        lo = lotes.setdefault(f["lote_codigo"], {
            "lote": f["lote_codigo"], "cliente": f["cliente"], "vendedor": f["vendedor"],
            "fecha_entrega": f["fecha_entrega"], "lineas": [], "completado_en": None})
        lo["lineas"].append({"id": f["id"], "nro": f["nro"], "producto": f["producto_codigo"],
                             "cantidad": f["cantidad"], "estado": f["estado"], "avance": pct})
        if f["estado"] == "finalizada":
            cuando = fin_en.get(f["id"]) or f["actualizado"]
            if cuando and (lo["completado_en"] is None or cuando > lo["completado_en"]):
                lo["completado_en"] = cuando

    eventos, vencidas, sin_fecha = [], [], []
    proximas7 = 0
    for lo in lotes.values():
        ls = lo["lineas"]
        lo["avance"] = round(sum(x["avance"] for x in ls) / len(ls)) if ls else 0
        lo["piezas"] = sum((x["cantidad"] or 0) for x in ls)
        lo["productos"] = ", ".join(x["producto"] or "?" for x in ls)
        lo["completo"] = bool(ls) and all(x["estado"] == "finalizada" for x in ls)
        lo["en_produccion"] = sum(1 for x in ls if x["estado"] == "en_produccion")
        if not lo["completo"]:
            lo["completado_en"] = None
        fe = lo["fecha_entrega"]
        lo["dias"] = None
        if fe:
            try:
                lo["dias"] = (date.fromisoformat(fe[:10]) - hoy).days
            except ValueError:
                pass
        if fe and ini <= fe[:10] < fin:
            eventos.append(lo)
        if not lo["completo"]:
            if not fe:
                sin_fecha.append(lo)
            elif lo["dias"] is not None and lo["dias"] < 0:
                vencidas.append(lo)
            elif lo["dias"] is not None and lo["dias"] <= 7:
                proximas7 += 1
    eventos.sort(key=lambda x: (x["fecha_entrega"], x["lote"]))
    vencidas.sort(key=lambda x: x["fecha_entrega"])
    sin_fecha.sort(key=lambda x: x["lote"], reverse=True)
    hechas = sum(1 for e in eventos if e["completo"])
    en_curso = sum(1 for e in eventos if not e["completo"] and (e["avance"] > 0 or e["en_produccion"]))
    return {
        "hoy": hoy.isoformat(), "anio": anio, "mes": mes,
        "eventos": eventos, "vencidas": vencidas, "sin_fecha": sin_fecha,
        "resumen": {"total": len(eventos), "hechas": hechas, "en_curso": en_curso,
                    "pendientes": len(eventos) - hechas - en_curso,
                    "vencidas": len(vencidas), "sin_fecha": len(sin_fecha), "proximas7": proximas7},
    }


@app.get("/api/of/{lote}")
def ver_of(lote: str):
    con = conexion()
    lo = con.execute("SELECT * FROM lote WHERE codigo=?", (lote,)).fetchone()
    if not lo:
        con.close()
        raise HTTPException(404, "No existe ese lote")
    lineas = con.execute("""
        SELECT l.*, p.medio, p.altura, p.od, p.id_int,
               (SELECT COUNT(*) FROM comentario c
                WHERE c.linea_id = l.id AND c.estado='abierto') AS comentarios
        FROM linea l LEFT JOIN producto p ON p.codigo = l.producto_codigo
        WHERE l.lote_codigo=? ORDER BY l.nro, l.id""", (lote,)).fetchall()
    con.close()

    salida = []
    for f in lineas:
        d = como_dict(f)
        cong = json.loads(d.pop("datos_json") or "{}")
        d["altura"] = cong.get("altura", d.get("altura"))
        d["od"] = cong.get("od", d.get("od"))
        d["id_int"] = cong.get("id_int", d.get("id_int"))
        d["medio"] = cong.get("medio", d.get("medio"))
        salida.append(d)
    return {"lote": como_dict(lo), "lineas": salida, "estados": ESTADOS}


@app.get("/api/producto/{codigo}/repetir")
def repetir_producto(codigo: str):
    """Para repetir un producto ya fabricado: devuelve la ficha CONGELADA de la
    ultima fabricacion, sus planos, la ultima etiqueta y los comentarios."""
    codigo = codigo.strip().upper()
    con = conexion()
    p = con.execute("SELECT * FROM producto WHERE codigo=?", (codigo,)).fetchone()
    ult = con.execute("""SELECT id, lote_codigo, etiqueta, creado, datos_json
                         FROM linea WHERE producto_codigo=?
                         ORDER BY creado DESC, id DESC LIMIT 1""", (codigo,)).fetchone()
    if not p and not ult:
        con.close()
        raise HTTPException(404, f"{codigo} no está en la biblioteca ni fue fabricado antes")

    planos, coments = [], []
    # Solo planos que existen como archivo en datos/planos: las lineas heredadas de la
    # base vieja tienen filas en `plano` con el NOMBRE DE LA CARPETA (sin PDF) y al
    # repetir el producto se arrastraban y despues daban 404 al abrirlos.
    def _reales(nombres):
        return [n for n in nombres if n and (PLANOS / nombre_seguro(n)).exists()]
    if ult:
        planos = _reales([r[0] for r in con.execute(
            "SELECT nombre FROM plano WHERE linea_id=? ORDER BY id", (ult["id"],))])
        coments = [{"fecha": r["fecha"], "usuario": r["usuario"], "tipo": r["tipo"],
                    "texto": r["texto"], "estado": r["estado"]}
                   for r in con.execute(
                       "SELECT fecha, usuario, tipo, texto, estado FROM comentario "
                       "WHERE linea_id=? ORDER BY fecha", (ult["id"],))]
    if not planos:   # sin linea previa (o sin planos reales en ella): los de la biblioteca
        planos = _reales([r[0] for r in con.execute(
            "SELECT nombre FROM plano WHERE producto_codigo=? "
            "ORDER BY creado DESC, id DESC LIMIT 12", (codigo,))])[:3]
    con.close()

    ficha = {}
    if ult and ult["datos_json"]:
        ficha = json.loads(ult["datos_json"])
    elif p:
        ficha = como_dict(p)
    ficha["codigo"] = codigo
    return {"codigo": codigo, "producto": ficha,
            "etiqueta": ult["etiqueta"] if ult else None,
            "ultimo_lote": ult["lote_codigo"] if ult else None,
            "fecha_ultima": ult["creado"] if ult else None,
            "planos": planos, "comentarios": coments}


class EtiquetaIn(BaseModel):
    etiqueta: str | None = None


@app.post("/api/linea/{linea_id}/etiqueta")
def poner_etiqueta(linea_id: int, e: EtiquetaIn):
    """Etiqueta manual de Ingeniería para la línea."""
    con = conexion_escritura()
    con.execute("UPDATE linea SET etiqueta=?, actualizado=? WHERE id=?",
                ((e.etiqueta or "").strip() or None,
                 datetime.now().isoformat(timespec="seconds"), linea_id))
    con.commit()
    con.close()
    return {"ok": True}


@app.get("/api/linea/{linea_id}")
def ver_linea(linea_id: int):
    """Detalle de una linea: datos congelados, calculos, plano y comentarios."""
    con = conexion()
    f = con.execute("""SELECT l.*, lo.cliente, lo.fecha_entrega, lo.fecha_oc
                       FROM linea l JOIN lote lo ON lo.codigo = l.lote_codigo
                       WHERE l.id=?""", (linea_id,)).fetchone()
    if not f:
        con.close()
        raise HTTPException(404, "No existe esa linea")

    reg = R.cargar()
    d = json.loads(f["datos_json"] or "{}")
    calc, avisos = calcular_dict(d, reg) if d else ({}, [])

    # ¿La ficha del producto cambio desde que se lanzo esta orden?
    cambios = []
    actual = con.execute("SELECT * FROM producto WHERE codigo=?",
                         (f["producto_codigo"],)).fetchone()
    if actual and d:
        for k in ("altura", "od", "id_int", "q", "hp", "medio",
                  "nucleo_crudo", "jaula_crudo"):
            if k in actual.keys():
                viejo, nuevo = d.get(k), actual[k]
                # Solo es un "cambio de ficha" si AMBOS lados tienen valor y difieren.
                # Si la ficha (o la orden) está vacía es dato incompleto, no un cambio:
                # no se avisa (evita notas confusas tipo "orden X → ficha —").
                if (viejo is not None and str(viejo).strip() != ""
                        and nuevo is not None and str(nuevo).strip() != ""
                        and _difieren(viejo, nuevo)):
                    cambios.append({"campo": k, "en_la_orden": viejo,
                                    "en_la_ficha": nuevo})

    comentarios = con.execute("""SELECT * FROM comentario WHERE linea_id=?
                                 ORDER BY fecha DESC""", (linea_id,)).fetchall()
    planos = con.execute("""SELECT nombre FROM plano WHERE linea_id=?
                            ORDER BY id""", (linea_id,)).fetchall()
    con.close()

    # estructuras con desarrollo numerico: las que se pueden optimizar el corte
    estructuras = []
    for pref, etq in (("nucleo", "Núcleo"), ("nucleo_int", "Núcleo intermedio"),
                      ("jaula", "Jaula")):
        item = calc.get(pref) or {}
        if item.get("valor") and calc.get("altura_estructuras", {}).get("valor"):
            estructuras.append({
                "pieza": pref, "etiqueta": etq,
                "desarrollo": item["valor"],
                "altura": item.get("altura") or calc["altura_estructuras"]["valor"],
                "material": d.get(f"{pref}_material"),
                "espesor": d.get(f"{pref}_espesor"),
                "tipo_chapa": d.get(f"{pref}_tipo_chapa"),
            })

    procesos = json.loads(f["procesos_json"] or "{}") if "procesos_json" in f.keys() else {}
    compra = (_compra_norm(json.loads(f["compra_json"] or "null"), d) or {}) if "compra_json" in f.keys() else {}

    return {
        "linea": {k: f[k] for k in f.keys()
                  if k not in ("datos_json", "procesos_json", "compra_json")},
        "datos": d, "calculado": calc, "avisos": avisos,
        "ficha_cambio": cambios,
        "planos": [p["nombre"] for p in planos],
        "estructuras_cortables": estructuras,
        "procesos": procesos,
        "materiales": materiales_de(d),
        "compra": compra,
        "tolerancias": reg.tolerancias, "criterios": reg.criterios,
        "comentarios": [como_dict(c) for c in comentarios],
        "estados": ESTADOS,
    }


# ───────────── Compras internas (pedido de compra por línea, v2) ─────────────
# compra_json v2:
#   {"items":[{"clave","etiqueta","texto","cantidad","unidad","comentario",
#              "pasos":{cotizado|proveedor|oc|factura|pago|planta: iso|None},
#              "pasos_por":{...}}],
#    "observaciones", "por", "fecha", "enviado":{"fecha","a":[...],"ok"}}
# v1 era {"materiales":{clave:true}, ...}: se convierte al leer (_compra_norm).
CP_PASOS = [("cotizado", "Cotizado"), ("proveedor", "Proveedor seleccionado"), ("oc", "Orden de compra emitida"),
            ("factura", "Factura recibida"), ("pago", "Pago realizado"), ("planta", "Producto en planta")]
CP_DIAS_COMPLETADOS = 30


def _compra_norm(compra, datos):
    """Devuelve el pedido en formato v2 (convierte v1 al vuelo). None si no hay pedido."""
    if not compra:
        return None
    if "items" not in compra:
        todos = {m["clave"]: m for m in materiales_de(datos or {})}
        marc = compra.get("materiales") or {}
        compra = {"items": [{"clave": k, "etiqueta": todos.get(k, {}).get("etiqueta", k),
                             "texto": todos.get(k, {}).get("texto", k),
                             "cantidad": None, "unidad": "u", "comentario": ""}
                            for k in marc if marc[k]],
                  "observaciones": compra.get("observaciones", ""),
                  "por": compra.get("por"), "fecha": compra.get("fecha"), "enviado": None}
    for it in compra.get("items") or []:
        it.setdefault("pasos", {})
        for k, _ in CP_PASOS:
            it["pasos"].setdefault(k, None)
        it.setdefault("pasos_por", {})
    return compra


def _compra_avance(items):
    tot = len(items) * len(CP_PASOS)
    hechos = sum(1 for it in items for k, _ in CP_PASOS if (it.get("pasos") or {}).get(k))
    return {"hechos": hechos, "totales": tot, "pct": round(100 * hechos / tot) if tot else 0}


class CompraLinea(BaseModel):
    items: list = []               # [{clave, etiqueta, texto, cantidad, unidad, comentario}]
    observaciones: str | None = None
    usuario: str | None = None
    enviar: bool = False           # True: además manda el mail a Compras (dormido en la demo)


@app.post("/api/linea/{linea_id}/compra")
def marcar_compra(linea_id: int, c: CompraLinea):
    """
    Producción arma el pedido de compra de la línea: qué, cuánto y comentarios.
    Con que haya un ítem, el lote aparece en el tablero de Compras (sin salir de activas).
    Si enviar=True, sale el mail a Compras (mailer.notificar_compra; dormido en la demo).
    Los pasos ya marcados por Compras se conservan por clave.
    """
    ahora = datetime.now().isoformat(timespec="seconds")
    con = conexion_escritura()
    f = con.execute("""SELECT l.compra_json, l.datos_json, l.lote_codigo, l.nro, l.producto_codigo,
                              l.cantidad, lo.cliente, lo.fecha_entrega
                       FROM linea l JOIN lote lo ON lo.codigo = l.lote_codigo
                       WHERE l.id=?""", (linea_id,)).fetchone()
    if not f:
        con.close()
        raise HTTPException(404, "No existe esa linea")
    datos = json.loads(f["datos_json"] or "{}")
    previo = _compra_norm(json.loads(f["compra_json"] or "null"), datos) or {"items": []}
    pasos_prev = {it["clave"]: (it.get("pasos"), it.get("pasos_por")) for it in previo["items"]}
    todos = {m["clave"]: m for m in materiales_de(datos)}
    items = []
    for it in c.items:
        clave = str(it.get("clave") or "").strip()
        texto = (it.get("texto") or todos.get(clave, {}).get("texto") or "").strip()
        if not clave or not texto:
            continue
        try:
            cant = float(it["cantidad"]) if it.get("cantidad") not in (None, "") else None
        except (TypeError, ValueError):
            cant = None
        if cant is not None and cant == int(cant):
            cant = int(cant)
        p, pp = pasos_prev.get(clave, (None, None))
        items.append({"clave": clave,
                      "etiqueta": (it.get("etiqueta") or todos.get(clave, {}).get("etiqueta") or "Otro").strip(),
                      "texto": texto, "cantidad": cant, "unidad": (it.get("unidad") or "u").strip(),
                      "comentario": (it.get("comentario") or "").strip(),
                      "pasos": p or {k: None for k, _ in CP_PASOS}, "pasos_por": pp or {}})
    payload = {"items": items, "observaciones": (c.observaciones or "").strip(),
               "por": c.usuario or previo.get("por"), "fecha": ahora,
               "enviado": previo.get("enviado")}
    mail = {"ok": False, "detalle": "no se pidió enviar", "a": []}
    if c.enviar and items:
        try:
            import mailer
            ok, detalle, dests = mailer.notificar_compra(
                f["lote_codigo"], f["cliente"], f["nro"], f["producto_codigo"], f["cantidad"],
                items, payload["observaciones"], payload["por"], fecha_entrega=f["fecha_entrega"])
        except Exception as e:                      # el mail nunca rompe el guardado
            ok, detalle, dests = False, f"error interno: {e}", []
        mail = {"ok": ok, "detalle": detalle, "a": dests}
        if ok:
            payload["enviado"] = {"fecha": ahora, "a": dests, "ok": True}
    con.execute("UPDATE linea SET compra_json=?, actualizado=? WHERE id=?",
                (json.dumps(payload, ensure_ascii=False) if items else None, ahora, linea_id))
    con.execute("""INSERT INTO historial
        (fecha, usuario, entidad, entidad_id, campo, valor_nuevo)
        VALUES (?,?,?,?,?,?)""",
        (ahora, c.usuario, "linea", str(linea_id), "compra",
         (", ".join(f"{i['texto']} x{i['cantidad'] if i['cantidad'] is not None else '?'} {i['unidad']}" for i in items)
          or "sin artículos") + (" · mail enviado" if mail["ok"] else "")))
    con.commit()
    con.close()
    return {"ok": True, "compra": payload if items else None, "mail": mail}


class CompraPaso(BaseModel):
    idx: int                       # posición del ítem en compra.items
    paso: str                      # cotizado | proveedor | oc | factura | pago | planta
    hecho: bool
    usuario: str | None = None


@app.post("/api/linea/{linea_id}/compra/paso")
def marcar_compra_paso(linea_id: int, p: CompraPaso):
    """Compras marca un paso del seguimiento de un artículo (ver CP_PASOS)."""
    if p.paso not in dict(CP_PASOS):
        raise HTTPException(400, "Paso desconocido")
    ahora = datetime.now().isoformat(timespec="seconds")
    con = conexion_escritura()
    f = con.execute("SELECT compra_json, datos_json FROM linea WHERE id=?", (linea_id,)).fetchone()
    if not f:
        con.close()
        raise HTTPException(404, "No existe esa linea")
    compra = _compra_norm(json.loads(f["compra_json"] or "null"), json.loads(f["datos_json"] or "{}"))
    if not compra or not (0 <= p.idx < len(compra["items"])):
        con.close()
        raise HTTPException(404, "Ese artículo no está en el pedido")
    it = compra["items"][p.idx]
    it["pasos"][p.paso] = ahora if p.hecho else None
    if p.hecho:
        it["pasos_por"][p.paso] = p.usuario
    else:
        it["pasos_por"].pop(p.paso, None)
    con.execute("UPDATE linea SET compra_json=?, actualizado=? WHERE id=?",
                (json.dumps(compra, ensure_ascii=False), ahora, linea_id))
    con.execute("""INSERT INTO historial
        (fecha, usuario, entidad, entidad_id, campo, valor_nuevo)
        VALUES (?,?,?,?,?,?)""",
        (ahora, p.usuario, "linea", str(linea_id), "compra:" + p.paso,
         f"{it['texto']}: {'hecho' if p.hecho else 'pendiente'}"))
    con.commit()
    con.close()
    return {"ok": True, "compra": compra, "avance": _compra_avance(compra["items"])}


@app.get("/api/compras")
def compras():
    """
    Tablero de Compras: una tarjeta por lote con pedido de compra.
    'pendientes' = algún artículo con pasos sin marcar; 'completados' = todo marcado
    (producto en planta en todos) en los últimos CP_DIAS_COMPLETADOS días.
    """
    con = conexion()
    filas = con.execute("""
        SELECT l.id, l.lote_codigo, l.nro, l.producto_codigo, l.cantidad, l.estado,
               l.compra_json, l.datos_json, lo.cliente, lo.fecha_entrega
        FROM linea l JOIN lote lo ON lo.codigo = l.lote_codigo
        WHERE l.compra_json IS NOT NULL AND l.compra_json <> ''
        ORDER BY lo.fecha_entrega IS NULL, lo.fecha_entrega, l.lote_codigo, l.nro""").fetchall()
    con.close()
    hoy = datetime.now().date()
    lotes = {}
    for f in filas:
        compra = _compra_norm(json.loads(f["compra_json"] or "null"), json.loads(f["datos_json"] or "{}"))
        if not compra or not compra["items"]:
            continue
        lo = lotes.setdefault(f["lote_codigo"], {
            "lote": f["lote_codigo"], "cliente": f["cliente"],
            "fecha_entrega": f["fecha_entrega"], "lineas": []})
        lo["lineas"].append({
            "linea_id": f["id"], "nro": f["nro"], "producto": f["producto_codigo"],
            "cantidad": f["cantidad"], "estado": f["estado"],
            "items": [dict(it, idx=i) for i, it in enumerate(compra["items"])],
            "observaciones": compra.get("observaciones", ""),
            "por": compra.get("por"), "fecha": compra.get("fecha"), "enviado": compra.get("enviado")})
    pendientes, completados = [], []
    for lo in lotes.values():
        items = [it for l in lo["lineas"] for it in l["items"]]
        lo["avance"] = _compra_avance(items)
        if lo["avance"]["hechos"] < lo["avance"]["totales"]:
            pendientes.append(lo)
            continue
        ultimo = max((v for it in items for v in (it.get("pasos") or {}).values() if v), default=None)
        lo["completado_en"] = ultimo
        try:
            dias = (hoy - datetime.fromisoformat(ultimo[:19]).date()).days if ultimo else 9999
        except ValueError:
            dias = 9999
        if dias <= CP_DIAS_COMPLETADOS:
            completados.append(lo)
    completados.sort(key=lambda x: x.get("completado_en") or "", reverse=True)
    return {"hoy": hoy.isoformat(), "pasos": CP_PASOS, "total": len(pendientes),
            "pendientes": pendientes, "completados": completados}


class Proceso(BaseModel):
    proceso: str
    completo: bool
    usuario: str | None = None


@app.post("/api/linea/{linea_id}/proceso")
def marcar_proceso(linea_id: int, p: Proceso):
    """Producción tilda un proceso como completo (tapas, etc.)."""
    ahora = datetime.now().isoformat(timespec="seconds")
    con = conexion_escritura()
    f = con.execute("SELECT procesos_json FROM linea WHERE id=?", (linea_id,)).fetchone()
    if not f:
        con.close()
        raise HTTPException(404, "No existe esa linea")
    procesos = json.loads(f["procesos_json"] or "{}")
    if p.completo:
        procesos[p.proceso] = {"por": p.usuario, "fecha": ahora}
    else:
        procesos.pop(p.proceso, None)
    con.execute("UPDATE linea SET procesos_json=?, actualizado=? WHERE id=?",
                (json.dumps(procesos, ensure_ascii=False), ahora, linea_id))
    con.execute("""INSERT INTO historial
        (fecha, usuario, entidad, entidad_id, campo, valor_nuevo)
        VALUES (?,?,?,?,?,?)""",
        (ahora, p.usuario, "linea", str(linea_id), "proceso:" + p.proceso,
         "completo" if p.completo else "pendiente"))
    con.commit()
    con.close()
    return {"ok": True, "procesos": procesos}


class TapaTipo(BaseModel):
    tipo: str
    cual: int = 1            # 1 = tapa; 2 = tapa 2 (cuando son distintas)


@app.post("/api/linea/{linea_id}/tapa_tipo")
def set_tapa_tipo(linea_id: int, t: TapaTipo):
    """Guarda el tipo de tapa elegido. Se guarda en datos_json (tapa_tipo /
    tapa_2_tipo) para que la ALTURA de estructuras lo use, y en procesos_json
    (compat) para el checklist."""
    ahora = datetime.now().isoformat(timespec="seconds")
    con = conexion_escritura()
    f = con.execute("SELECT procesos_json, datos_json FROM linea WHERE id=?",
                    (linea_id,)).fetchone()
    if not f:
        con.close()
        raise HTTPException(404, "No existe esa linea")
    procesos = json.loads(f["procesos_json"] or "{}")
    datos = json.loads(f["datos_json"] or "{}")
    clave = "tapa_2_tipo" if t.cual == 2 else "tapa_tipo"
    datos[clave] = t.tipo
    if t.cual != 2:
        procesos["_tapa_tipo"] = t.tipo    # compat con el checklist actual
    con.execute("UPDATE linea SET procesos_json=?, datos_json=?, actualizado=? WHERE id=?",
                (json.dumps(procesos, ensure_ascii=False),
                 json.dumps(datos, ensure_ascii=False), ahora, linea_id))
    con.commit()
    con.close()
    return {"ok": True, "tipo": t.tipo, "cual": t.cual}


class TapasDistintas(BaseModel):
    distintas: bool


@app.post("/api/linea/{linea_id}/tapas_distintas")
def set_tapas_distintas(linea_id: int, t: TapasDistintas):
    """Marca si las dos tapas son de tipo distinto (cada extremo con su descuento)."""
    ahora = datetime.now().isoformat(timespec="seconds")
    con = conexion_escritura()
    f = con.execute("SELECT datos_json FROM linea WHERE id=?", (linea_id,)).fetchone()
    if not f:
        con.close()
        raise HTTPException(404, "No existe esa linea")
    datos = json.loads(f["datos_json"] or "{}")
    datos["tapas_distintas"] = bool(t.distintas)
    con.execute("UPDATE linea SET datos_json=?, actualizado=? WHERE id=?",
                (json.dumps(datos, ensure_ascii=False), ahora, linea_id))
    con.commit()
    con.close()
    return {"ok": True, "distintas": bool(t.distintas)}


@app.get("/api/chapas")
def chapas():
    return R.cargar().chapas_estandar


class PiezaCorte(BaseModel):
    label: str = ""
    desarrollo: float
    altura: float
    cantidad: int


class Optimizar(BaseModel):
    ancho: float
    alto: float
    rotar: bool = True
    piezas: list[PiezaCorte]


@app.post("/api/optimizar")
def optimizar(o: Optimizar):
    reg = R.cargar()
    piezas = [{"label": p.label, "desarrollo": p.desarrollo,
               "altura": p.altura, "cantidad": p.cantidad} for p in o.piezas]
    return R.optimizar_multiple(reg, o.ancho, o.alto, piezas, o.rotar)


class CambioEstado(BaseModel):
    estado: str
    usuario: str | None = None


@app.post("/api/linea/{linea_id}/estado")
def cambiar_estado(linea_id: int, cambio: CambioEstado):
    if cambio.estado not in ESTADOS:
        raise HTTPException(400, f"Estado invalido. Son: {', '.join(ESTADOS)}")
    ahora = datetime.now().isoformat(timespec="seconds")
    con = conexion_escritura()
    f = con.execute("SELECT estado FROM linea WHERE id=?", (linea_id,)).fetchone()
    if not f:
        con.close()
        raise HTTPException(404, "No existe esa linea")
    lote_fila = con.execute("SELECT lote_codigo FROM linea WHERE id=?", (linea_id,)).fetchone()
    con.execute("UPDATE linea SET estado=?, actualizado=? WHERE id=?",
                (cambio.estado, ahora, linea_id))
    con.execute("""INSERT INTO historial
        (fecha, usuario, entidad, entidad_id, campo, valor_anterior, valor_nuevo)
        VALUES (?,?,?,?,?,?,?)""",
        (ahora, cambio.usuario, "linea", str(linea_id), "estado",
         f["estado"], cambio.estado))
    # Finalizar (o reabrir) una linea recalcula la demora de su lote.
    if lote_fila:
        _actualizar_demora_lote(con, lote_fila["lote_codigo"])
    con.commit()
    con.close()
    return {"ok": True, "estado": cambio.estado}


class ComentarioNuevo(BaseModel):
    texto: str
    usuario: str | None = None
    tipo: str = "comentario"
    campo: str | None = None
    valor_propuesto: str | None = None


@app.post("/api/linea/{linea_id}/comentario")
def comentar(linea_id: int, c: ComentarioNuevo):
    """Produccion no edita la orden, pero puede comentar o proponer un cambio."""
    if not (c.texto or "").strip():
        raise HTTPException(400, "El comentario esta vacio")
    ahora = datetime.now().isoformat(timespec="seconds")
    con = conexion_escritura()
    if not con.execute("SELECT 1 FROM linea WHERE id=?", (linea_id,)).fetchone():
        con.close()
        raise HTTPException(404, "No existe esa linea")
    con.execute("""INSERT INTO comentario
        (linea_id, fecha, usuario, tipo, texto, campo, valor_propuesto)
        VALUES (?,?,?,?,?,?,?)""",
        (linea_id, ahora, c.usuario, c.tipo, c.texto.strip(), c.campo,
         c.valor_propuesto))
    con.commit()
    con.close()
    return {"ok": True}


@app.post("/api/comentario/{cid}/{accion}")
def resolver_comentario(cid: int, accion: str):
    if accion not in ("aceptado", "rechazado"):
        raise HTTPException(400, "Accion invalida")
    con = conexion_escritura()
    con.execute("UPDATE comentario SET estado=? WHERE id=?", (accion, cid))
    con.commit()
    con.close()
    return {"ok": True, "estado": accion}


@app.get("/api/calcular")
def calcular_suelto(tipo: str, diam: float = None, esp: float = None,
                    q: float = None, hp: float = None):
    """Calculadora suelta, para verificar una cuenta a mano."""
    reg = R.cargar()
    try:
        if tipo == "plisado":
            v = reg.aplicar("desarrollo_medio_plisado", Q=q, Hp=hp)
            return {"valor": round(v, 1), "formula": reg.formulas["desarrollo_medio_plisado"]["formula"]}
        if tipo == "chapa":
            pieza = {"conformado": "rolado", "tipo_chapa": "perforado",
                     "espesor": esp, "diam": diam}
            v, expl = R.desarrollo_estructura(reg, pieza)
            return {"valor": round(v, 1) if v else None, "detalle": expl}
        if tipo == "molde":
            return reg.buscar_molde("perforado", diam) or {"error": "No existe ese molde"}
    except R.ErrorDeRegla as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    raise HTTPException(400, "Tipo desconocido")


# =============================================================================
#  Web
# =============================================================================

@app.get("/")
def inicio():
    return FileResponse(WEB / "index.html")


app.mount("/web", StaticFiles(directory=WEB), name="web")


PUERTO = int(os.environ.get("PUERTO_OF", "8000"))


def mis_ips():
    """Todas las direcciones de esta PC en la red, no una adivinada."""
    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith(("127.", "169.254.")) and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    # la que efectivamente sale a la red de la empresa, primero
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 1))
        principal = s.getsockname()[0]
        s.close()
        if principal in ips:
            ips.remove(principal)
        ips.insert(0, principal)
    except Exception:
        pass
    return ips or ["127.0.0.1"]


if __name__ == "__main__":
    import uvicorn
    ips = mis_ips()
    print()
    print("=" * 64)
    print("  SISTEMA DE ORDENES DE FABRICACION")
    print("=" * 64)
    print(f"  En esta PC:     http://localhost:{PUERTO}")
    for i, ip in enumerate(ips):
        etiqueta = "Desde la red:  " if i == 0 else "               "
        print(f"  {etiqueta} http://{ip}:{PUERTO}")
    print()
    print("  Esta ventana tiene que quedar abierta.")
    print("  Si desde otra PC no entra, falta abrir el puerto en el Firewall")
    print("  (ver ABRIR-PUERTO.txt).")
    print("=" * 64)
    print()
    uvicorn.run(app, host="0.0.0.0", port=PUERTO, log_level="warning")
