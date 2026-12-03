# -*- coding: utf-8 -*-
"""
Demo seed for GASPI (sanitized portfolio version).

Builds datos/sistema_of.db from the fictional data in sample_data/ so the
system can be explored end to end without any real drawings, database or
mailbox. It runs the REAL schema and the REAL rules engine (reglas.yaml):
the molde tables, the calculated developments and the validations are all
produced by the same code the production system uses.

    python seed_demo.py      # builds datos/sistema_of.db
    python app.py            # http://127.0.0.1:8000

Login (generated on first run): ingenieria / produccion / compras  —  password: changeme
"""

import json
import sqlite3
from datetime import datetime, timedelta, date
from pathlib import Path

import reglas as R
from importar import importar_moldes

AQUI = Path(__file__).parent
DATOS = AQUI / "datos"
BASE = DATOS / "sistema_of.db"
ESQUEMA = AQUI / "esquema.sql"
MUESTRA = AQUI / "sample_data"
EN_PROCESO = DATOS / "en_proceso"
HOY = datetime.now()
AHORA = HOY.isoformat(timespec="seconds")

# Seguimiento de compra (6 pasos) y demoras — mismos nombres que app.py.
CP_PASOS = ["cotizado", "proveedor", "oc", "factura", "pago", "planta"]
DEMORA_UMBRAL = 3
MAT_LABEL = {"medio": "Medio filtrante", "medio_2": "Medio filtrante 2", "medio_3": "Medio filtrante 3",
             "nucleo": "Material del núcleo", "nucleo_int": "Material del núcleo interm.",
             "jaula": "Material de la jaula", "tapa": "Tapa", "tapa_2": "Tapa 2",
             "adhesivo": "Adhesivo", "sello": "Sello / junta", "sello_2": "Sello / junta 2"}
# KPI mensual de la planilla previa (FICTICIO en el portfolio): (mes, en_fecha, tarde).
DEMORA_HISTORICO_PREVIO = [
    ("2026-05", 14, 5), ("2026-06", 11, 7), ("2026-07", 16, 4), ("2026-08", 9, 9),
    ("2026-09", 19, 3), ("2026-10", 17, 6), ("2026-11", 20, 4),
]


def _dia(delta):
    return (HOY + timedelta(days=delta)).date().isoformat()


def _ts(delta):
    """Un momento del dia 'delta' dias desde hoy (para el historial de finalizacion)."""
    return (HOY + timedelta(days=delta)).replace(hour=15, minute=0, second=0,
                                                 microsecond=0).isoformat(timespec="seconds")


def _mat_texto(g, clave):
    return {"medio": g.get("medio"), "medio_2": g.get("medio_2"), "medio_3": g.get("medio_3"),
            "nucleo": g.get("nucleo_material") or g.get("nucleo_crudo"),
            "nucleo_int": g.get("nucleo_int_material") or g.get("nucleo_int_crudo"),
            "jaula": g.get("jaula_material") or g.get("jaula_crudo"),
            "tapa": g.get("tapa"), "tapa_2": g.get("tapa_2"), "adhesivo": g.get("adhesivo"),
            "sello": g.get("sello"), "sello_2": g.get("sello_2")}.get(clave) or clave


def como_dict(fila):
    return {k: fila[k] for k in fila.keys()}


def crear_base(con):
    con.executescript(ESQUEMA.read_text(encoding="utf-8"))
    con.commit()


def cargar_productos(con, reg):
    columnas = {c[1] for c in con.execute("PRAGMA table_info(producto)")}
    productos = json.loads((MUESTRA / "productos.json").read_text(encoding="utf-8"))
    for p in productos:
        p = {k: v for k, v in p.items() if k in columnas}
        p.update({"origen": "demo", "revisar": 0, "reglas_version": reg.version,
                  "creado": AHORA, "actualizado": AHORA})
        p.setdefault("familia", "cartucho")
        con.execute(
            f"INSERT INTO producto ({','.join(p)}) VALUES ({','.join('?' * len(p))})",
            list(p.values()))
    con.commit()
    return len(productos)


def cargar_ordenes(con, reg):
    """Carga los lotes/lineas de muestra. Las fechas vienen como OFFSETS en dias
    respecto de HOY (oc_dias, entrega_dias) para que la demo siempre se vea 'viva'.
    Las lineas finalizadas dejan una fila de historial con su fecha de finalizacion
    (fin_dias), que es lo que usa el informe de demoras."""
    ordenes = json.loads((MUESTRA / "ordenes.json").read_text(encoding="utf-8"))
    n_lineas = 0
    for o in ordenes:
        fecha_oc = _dia(-abs(o.get("oc_dias", 45)))
        ed = o.get("entrega_dias")
        fecha_entrega = _dia(ed) if ed is not None else None
        con.execute("""INSERT INTO lote
            (codigo, cliente, fecha_oc, fecha_entrega, vendedor, creado)
            VALUES (?,?,?,?,?,?)""",
            (o["lote"], o.get("cliente"), fecha_oc, fecha_entrega, o.get("vendedor"), fecha_oc))

        comp = o.get("compra")
        for i, ln in enumerate(o["lineas"], start=1):
            codigo = ln["codigo"]
            # la linea CONGELA la ficha del producto tal como esta al lanzarla
            fila = con.execute("SELECT * FROM producto WHERE codigo=?", (codigo,)).fetchone()
            congelado = como_dict(fila) if fila else {"codigo": codigo}
            estado = ln.get("estado", "pendiente")

            # procesos tildados (para que el % de avance de produccion no sea 0)
            procesos = {b: {"por": "demo", "fecha": AHORA} for b in ln.get("procesos", [])}

            # pedido de compra v2 (si el lote lo trae en esta linea)
            compra_json = None
            if comp and comp.get("nro") == i:
                items = []
                for it in comp.get("items", []):
                    clave, done = it["clave"], set(it.get("pasos", []))
                    items.append({
                        "clave": clave, "etiqueta": MAT_LABEL.get(clave, "Otro"),
                        "texto": it.get("comentario") or _mat_texto(congelado, clave),
                        "cantidad": it.get("cantidad"), "unidad": it.get("unidad", "u"),
                        "comentario": it.get("comentario", ""),
                        "pasos": {k: (AHORA if k in done else None) for k in CP_PASOS},
                        "pasos_por": {k: "Compras" for k in done}})
                compra_json = json.dumps({"items": items, "observaciones": comp.get("obs", ""),
                                          "por": comp.get("por"), "fecha": AHORA, "enviado": None},
                                         ensure_ascii=False)

            fin_ts = _ts(-abs(ln["fin_dias"])) if (estado == "finalizada" and ln.get("fin_dias") is not None) else None
            cur = con.execute("""INSERT INTO linea
                (lote_codigo, nro, producto_codigo, cantidad, estado, datos_json,
                 reglas_version, procesos_json, compra_json, creado, actualizado)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (o["lote"], i, codigo, ln.get("cantidad"), estado,
                 json.dumps(congelado, ensure_ascii=False), reg.version,
                 json.dumps(procesos, ensure_ascii=False) if procesos else None,
                 compra_json, fecha_oc, fin_ts or AHORA))
            if fin_ts:
                con.execute("""INSERT INTO historial
                    (fecha, usuario, entidad, entidad_id, campo, valor_anterior, valor_nuevo, nota)
                    VALUES (?,?,?,?,?,?,?,?)""",
                    (fin_ts, "demo", "linea", str(cur.lastrowid), "estado",
                     "en_produccion", "finalizada", "Finalizada (demo)"))
            n_lineas += 1
    con.commit()
    return len(ordenes), n_lineas


def calcular_demoras(con):
    """Igual que _actualizar_demora_lote de app.py: entregado = finalizacion de la
    ULTIMA linea del lote; demora = entregado - fecha prometida; tarde si >= umbral."""
    n = 0
    for (codigo,) in con.execute("SELECT codigo FROM lote").fetchall():
        lo = con.execute("SELECT fecha_entrega FROM lote WHERE codigo=?", (codigo,)).fetchone()
        lineas = con.execute("SELECT id, estado FROM linea WHERE lote_codigo=?", (codigo,)).fetchall()
        entregado = None
        if lineas and all(l["estado"] == "finalizada" for l in lineas):
            ids = [str(l["id"]) for l in lineas]
            fechas = [r[0] for r in con.execute(
                f"""SELECT MAX(fecha) FROM historial WHERE entidad='linea' AND campo='estado'
                    AND valor_nuevo='finalizada' AND entidad_id IN ({",".join("?" * len(ids))})
                    GROUP BY entidad_id""", ids)]
            if len(fechas) == len(ids) and all(fechas):
                entregado = max(fechas)
        dias = estado = None
        if entregado and lo["fecha_entrega"]:
            dias = (date.fromisoformat(entregado[:10]) - date.fromisoformat(lo["fecha_entrega"][:10])).days
            estado = "tarde" if dias >= DEMORA_UMBRAL else "en_fecha"
        con.execute("UPDATE lote SET entregado_en=?, demora_dias=?, demora_estado=? WHERE codigo=?",
                    (entregado, dias, estado, codigo))
        n += 1
    # KPI mensual de meses anteriores al sistema (planilla previa, ficticio)
    for mes, ef, ta in DEMORA_HISTORICO_PREVIO:
        con.execute("""INSERT OR IGNORE INTO demora_historico
            (mes, en_fecha, tarde, fuente, nota, actualizado) VALUES (?,?,?,?,?,?)""",
            (mes, ef, ta, "planilla", "Planilla previa de calidad", AHORA))
    con.commit()
    return n


def indexar_busqueda(con):
    con.execute("DELETE FROM producto_fts")
    # clientes por producto (de los lotes en los que se fabrico)
    clientes = {}
    for r in con.execute("""SELECT l.producto_codigo, lo.cliente
                            FROM linea l JOIN lote lo ON lo.codigo = l.lote_codigo
                            WHERE lo.cliente IS NOT NULL"""):
        clientes.setdefault(r[0], set()).add(r[1])
    for r in con.execute("""SELECT codigo, medio, soporte, nucleo_crudo, jaula_crudo
                            FROM producto"""):
        cli = " ".join(sorted(clientes.get(r[0], [])))
        con.execute("""INSERT INTO producto_fts
                       (codigo, medio, soporte, nucleo_crudo, jaula_crudo, clientes)
                       VALUES (?,?,?,?,?,?)""",
                    (r[0], r[1] or "", r[2] or "", r[3] or "", r[4] or "", cli))
    con.commit()


def crear_en_proceso():
    """OF derivadas desde Ariana, esperando el plano de Ingenieria."""
    items = json.loads((MUESTRA / "en_proceso.json").read_text(encoding="utf-8"))
    for it in items:
        carpeta = EN_PROCESO / f"{it['spf']}-{it['cliente'].split()[0]}"
        carpeta.mkdir(parents=True, exist_ok=True)
        (carpeta / "datos.json").write_text(
            json.dumps({**it, "creado": AHORA}, ensure_ascii=False, indent=2),
            encoding="utf-8")
    return len(items)


def main():
    print("=" * 64)
    print("  GASPI — demo seed")
    print("=" * 64)
    reg = R.cargar()
    print(f"Reglas version {reg.version} (vigente desde {reg.vigente_desde})")

    DATOS.mkdir(parents=True, exist_ok=True)
    if BASE.exists():
        BASE.unlink()
    con = sqlite3.connect(BASE)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    crear_base(con)

    n_moldes = importar_moldes(con, reg)
    n_prod = cargar_productos(con, reg)
    n_lotes, n_lineas = cargar_ordenes(con, reg)
    n_dem = calcular_demoras(con)
    indexar_busqueda(con)
    con.close()
    n_proc = crear_en_proceso()

    print(f"  moldes            {n_moldes}")
    print(f"  productos         {n_prod}")
    print(f"  lotes             {n_lotes}")
    print(f"  lineas            {n_lineas}")
    print(f"  demoras calc.     {n_dem}")
    print(f"  OF en proceso     {n_proc}")
    print("-" * 64)
    print(f"  Base: {BASE}")
    print("  Ahora:  python app.py    ->  http://127.0.0.1:8000")
    print("  Login: ingenieria / produccion / compras   —   clave: changeme")
    print("=" * 64)


if __name__ == "__main__":
    main()
