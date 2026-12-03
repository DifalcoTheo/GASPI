# -*- coding: utf-8 -*-
"""
Notificaciones por mail (SMTP).

Queda DORMIDO hasta que exista datos/notificaciones.json con la casilla
configurada y enabled=true. Mientras tanto, enviar() no hace nada y no rompe
nada: solo devuelve (False, motivo). En esta version de portfolio el archivo
de configuracion NO se incluye (ver datos/notificaciones.json.ejemplo), asi
que la demo nunca envia correo.

Diseno pedido:
  - Automatico, disparado desde el sistema cuando una OF se envia a produccion
    y cuando Produccion pide una compra.
  - Sale de una casilla propia del sistema (no de la casilla de pedidos).
  - Reintenta; si el error persiste, deja el mail "en borrador"
    (datos/mail_pendientes.json) y avisa en el log.

La contrasena (app-password) va en datos/notificaciones.json, que NO se sube
a ningun repo (igual que secret.key): esta en .gitignore.
"""
import datetime
import json
import smtplib
import ssl
import time
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.application import MIMEApplication
from email.utils import formataddr
from pathlib import Path
from urllib.parse import quote

AQUI = Path(__file__).parent
CONFIG = AQUI / "datos" / "notificaciones.json"
PENDIENTES = AQUI / "datos" / "mail_pendientes.json"   # borradores si falla el envio
LOG = AQUI / "datos" / "mail.log"


def _log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')}  {msg}\n")
    except Exception:
        pass


def _config():
    """Devuelve la config si esta completa y habilitada; si no, None (dormido)."""
    if not CONFIG.exists():
        return None
    try:
        c = json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception as e:
        _log(f"config invalida: {e}")
        return None
    faltan = [k for k in ("remitente", "password", "destinatarios") if not c.get(k)]
    if not c.get("enabled") or faltan or not isinstance(c.get("destinatarios"), list):
        return None
    return c


def configurado():
    return _config() is not None


def enviar(asunto, cuerpo_html, destinatarios=None, adjuntos=None):
    """
    Envia un mail HTML, con adjuntos opcionales. Devuelve (ok: bool, detalle: str).
    'adjuntos' es una lista de rutas de archivo (ej. los planos de la OF).
    Si las notificaciones no estan configuradas, no envia (y no es error):
    devuelve (False, 'deshabilitado...').
    """
    c = _config()
    if not c:
        return False, "notificaciones deshabilitadas (falta configurar datos/notificaciones.json)"

    dests = [d for d in (destinatarios or c["destinatarios"]) if d]
    if not dests:
        return False, "sin destinatarios"

    msg = MIMEMultipart()
    msg["Subject"] = asunto
    msg["From"] = formataddr((c.get("nombre_remitente", "Sistema"), c["remitente"]))
    msg["To"] = ", ".join(dests)
    msg.attach(MIMEText(cuerpo_html, "html", "utf-8"))

    for ruta in (adjuntos or []):
        try:
            p = Path(ruta)
            if not p.is_file():
                _log(f"adjunto no encontrado, se omite: {ruta}")
                continue
            sub = p.suffix.lstrip(".").lower() or "octet-stream"
            parte = MIMEApplication(p.read_bytes(), _subtype=sub)
            parte.add_header("Content-Disposition", "attachment", filename=p.name)
            msg.attach(parte)
        except Exception as e:
            _log(f"no se pudo adjuntar {ruta}: {e}")

    host = c.get("smtp_host", "smtp.example.com")
    port = int(c.get("smtp_port", 465))
    ctx = ssl.create_default_context()

    ultimo = None
    for intento in range(1, 4):                       # 3 intentos
        try:
            if port == 465:
                srv = smtplib.SMTP_SSL(host, port, context=ctx, timeout=25)
            else:                                     # 587 u otro: STARTTLS
                srv = smtplib.SMTP(host, port, timeout=25)
                srv.starttls(context=ctx)
            with srv:
                srv.login(c["remitente"], c["password"])
                srv.sendmail(c["remitente"], dests, msg.as_string())
            _log(f"OK enviado '{asunto}' a {dests}")
            return True, "enviado"
        except Exception as e:
            ultimo = str(e)
            _log(f"intento {intento} fallo: {ultimo}")
            time.sleep(2 * intento)

    _guardar_borrador(asunto, cuerpo_html, dests, ultimo, adjuntos)
    _log(f"FALLO definitivo '{asunto}': {ultimo} -> guardado en borradores")
    return False, f"fallo tras 3 intentos: {ultimo} (queda en borrador)"


def _guardar_borrador(asunto, cuerpo, dests, error, adjuntos=None):
    arr = []
    if PENDIENTES.exists():
        try:
            arr = json.loads(PENDIENTES.read_text(encoding="utf-8"))
        except Exception:
            arr = []
    arr.append({
        "fecha": datetime.datetime.now().isoformat(timespec="seconds"),
        "asunto": asunto, "destinatarios": dests, "cuerpo": cuerpo,
        "adjuntos": adjuntos or [], "error": error,
    })
    try:
        PENDIENTES.write_text(json.dumps(arr, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        _log(f"no se pudo guardar borrador: {e}")


def reintentar_borradores():
    """Reintenta los mails que habian quedado en borrador. Devuelve (enviados, quedan)."""
    if not PENDIENTES.exists():
        return 0, 0
    try:
        arr = json.loads(PENDIENTES.read_text(encoding="utf-8"))
    except Exception:
        return 0, 0
    quedan, enviados = [], 0
    for m in arr:
        ok, _ = enviar(m["asunto"], m["cuerpo"], m.get("destinatarios"), m.get("adjuntos"))
        if ok:
            enviados += 1
        else:
            quedan.append(m)
    PENDIENTES.write_text(json.dumps(quedan, ensure_ascii=False, indent=2), encoding="utf-8")
    return enviados, len(quedan)


# =============================================================================
#  Notificaciones concretas
# =============================================================================

def notificar_of_produccion(lote, cliente, lineas, fecha_entrega=None,
                            vendedor=None, adjuntos=None, destinatarios=None):
    """Aviso: una OF paso de 'en proceso' a 'activa' (se envio a produccion).
    Adjunta los planos de la OF si se pasan en 'adjuntos'. El vendedor, la fecha
    y el enlace directo a la OF se muestran solo si hay dato (hechos, no inventos)."""
    asunto = f"{lote}-{cliente}" if (cliente and str(cliente).strip()) else f"{lote}"
    extra = ""
    if vendedor and str(vendedor).strip():
        extra += f'      <p style="margin:0 0 10px">Solicitado por {_esc(vendedor)}</p>\n'
    fecha = _fecha_ddmmaaaa(fecha_entrega)
    if fecha:
        extra += f'      <p style="margin:0 0 10px">Fecha de entrega: {fecha}</p>\n'
    enlace = _link_of(lote)
    link_html = (f'      <p style="margin:16px 0 10px">Pueden ver la orden completa '
                 f'<a href="{enlace}" style="color:#0d9488;font-weight:600">AQUÍ</a></p>\n'
                 if enlace else "")
    cuerpo = f"""<div style="font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#0f172a;line-height:1.5">
      <p style="margin:0 0 10px">Buenas,</p>
      <p style="margin:0 0 10px">Se ha generado una nueva orden de fabricación: <b>{_esc(lote)}</b>.</p>
{extra}{link_html}      <p style="margin:18px 0 0">Saludos!</p>
    </div>"""
    return enviar(asunto, cuerpo, destinatarios=destinatarios, adjuntos=adjuntos)


def notificar_compra(lote, cliente, nro, producto, cantidad_of, items, observaciones,
                     por, fecha_entrega=None, destinatarios=None):
    """Pedido de compra de Producción → Compras. Tabla Artículo / Cantidad /
    Comentario + observaciones + quién pide + enlace a la OF. Destinatarios:
    'destinatarios_compras' de notificaciones.json. Devuelve (ok, detalle, usados)."""
    cfg = _config() or {}
    dests = [d for d in (destinatarios or cfg.get("destinatarios_compras") or ["compras@example.com"]) if d]
    asunto = f"Pedido de compra {lote}-{cliente}" if (cliente and str(cliente).strip()) else f"Pedido de compra {lote}"

    td = 'style="padding:8px 10px;border:1px solid #cbd5e1"'
    th = 'style="padding:8px 10px;border:1px solid #cbd5e1;font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:#475569"'
    filas = ""
    for it in items:
        cant = it.get("cantidad")
        cant_txt = f"{cant} {_esc(it.get('unidad') or 'u')}" if cant not in (None, "") else "—"
        filas += (f'<tr><td {td}><b>{_esc(it.get("etiqueta") or "Otro")}:</b> {_esc(it.get("texto"))}</td>'
                  f'<td align="right" {td[:-1]};white-space:nowrap;font-family:Consolas,monospace">{cant_txt}</td>'
                  f'<td {td}>{_esc(it.get("comentario")) or "<span style=color:#94a3b8>—</span>"}</td></tr>\n')
    fecha = _fecha_ddmmaaaa(fecha_entrega)
    detalle = f"{_esc(cliente)}" + (f" · entrega {fecha}" if fecha else "")
    obs_html = ""
    if observaciones and str(observaciones).strip():
        obs_html = ('      <p style="margin:0 0 4px;font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:#475569"><b>Observaciones</b></p>\n'
                    f'      <p style="margin:0 0 14px;padding:10px 12px;background:#f8fafc;border-left:3px solid #0d9488;white-space:pre-line">{_esc(observaciones)}</p>\n')
    quien = f"Pedido por {_esc(por)} · " if por else "Pedido "
    linea_txt = f"Línea {_esc(lote)}-{nro}" + (f" · {_esc(producto)}" if producto else "") + (f" · {cantidad_of} u." if cantidad_of else "")
    enlace = _link_of(lote)
    link_html = (f'      <p style="margin:16px 0 10px">Pueden ver la orden completa <a href="{enlace}" style="color:#0d9488;font-weight:600">AQUÍ</a></p>\n'
                 if enlace else "")
    cuerpo = f"""<div style="font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#0f172a;line-height:1.5">
      <p style="margin:0 0 10px">Buenas,</p>
      <p style="margin:0 0 14px">Producción pide comprar materiales para la orden de fabricación <b>{_esc(lote)}</b> ({detalle}).</p>
      <table cellpadding="0" cellspacing="0" style="border-collapse:collapse;width:100%;font-size:14px;margin:0 0 14px">
        <thead><tr style="background:#f1f5f9"><th align="left" {th}>Artículo</th><th align="right" {th}>Cantidad</th><th align="left" {th}>Comentario</th></tr></thead>
        <tbody>
{filas}        </tbody></table>
{obs_html}      <p style="margin:0 0 10px">{quien}{datetime.datetime.now().strftime("%d/%m/%Y %H:%M")} · {linea_txt}</p>
{link_html}      <p style="margin:18px 0 0">Saludos!</p>
    </div>"""
    ok, det = enviar(asunto, cuerpo, destinatarios=dests)
    return ok, det, dests


def _fecha_ddmmaaaa(valor):
    """Pasa una fecha ISO (YYYY-MM-DD) a DD/MM/AAAA. Si no se puede, devuelve ''."""
    if not valor:
        return ""
    s = str(valor).strip()
    if not s:
        return ""
    try:
        return datetime.date.fromisoformat(s[:10]).strftime("%d/%m/%Y")
    except Exception:
        return _esc(s)


def _link_of(lote):
    """Enlace directo a la OF (se entra por el proxy en /gaspi; el front lee
    ?of=SPF-XXXX y abre el lote). La base se configura con 'base_url' en
    notificaciones.json; por defecto, localhost. Sin lote, devuelve ''."""
    if not lote:
        return ""
    cfg = _config() or {}
    base = (cfg.get("base_url") or "http://localhost:5000").rstrip("/")
    return f"{base}/gaspi/?of={quote(str(lote))}"


def _esc(s):
    return (str(s) if s is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


if __name__ == "__main__":
    # Prueba manual:  python mailer.py
    print("configurado:", configurado())
    ok, det = enviar("Prueba", "<b>Funciona el envio de notificaciones.</b>")
    print(ok, det)
