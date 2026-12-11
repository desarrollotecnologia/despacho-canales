"""
Despacho de Canales — Colbeef
Backend FastAPI con conexión directa a PostgreSQL (solo lectura)
v1.0 — Medias canales: Media Canal 1 (sufijo -1001) y Media Canal 2 (sufijo -1002)
"""
from fastapi import FastAPI, HTTPException, Header, Request, UploadFile, File, Form
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import hashlib
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from io import BytesIO
from threading import Lock
from typing import Optional, List, Dict, Any, Tuple
from urllib.parse import quote
from pathlib import Path

from dotenv import load_dotenv
import psycopg2
import psycopg2.extras
from psycopg2.pool import ThreadedConnectionPool
import apps_script_local
import db_gestor
import etiquetas
import usability

load_dotenv()

# Rollo 2/4 manillas: lee la preferencia guardada en local_data (UI Reetiquetado).
etiquetas.set_columnas_provider(apps_script_local.get_etiquetas_rollo_columnas)

app = FastAPI(title="Despacho de Canales Colbeef", version="1.0")

# ─── IDs tipo_parte_producto para canales (verificados en BD sirt) ──
ID_MC1 = 4   # "Media Canal 1"
ID_MC2 = 5   # "Media Canal 2 Cola"
IDS_CANAL = (ID_MC1, ID_MC2)

# Turno según weekday de la fecha (Python: lunes=0 ... domingo=6)
TURNO_POR_WEEKDAY = {0: "LxM", 1: "MxM", 2: "MxJ", 3: "JxV", 4: "VxS", 5: "SxD", 6: "DxL"}


def turno_de_fecha(fecha_str: Optional[str] = None) -> str:
    d = date.fromisoformat(fecha_str) if fecha_str else date.today()
    return TURNO_POR_WEEKDAY[d.weekday()]


def resolver_turno(fecha_str: Optional[str], turno: Optional[str]) -> Optional[str]:
    """Si turno viene vacío o None, usa el de la fecha. 'Todos' = sin filtro."""
    if turno is None:
        return turno_de_fecha(fecha_str)
    t = str(turno).strip()
    if t.lower() == "todos":
        return None
    if t == "":
        return turno_de_fecha(fecha_str)
    return t


TURNOS_CODIGO = ("DxL", "LxM", "MxM", "MxJ", "JxV", "VxS", "SxD")

# Corte horario: canal cuya salida se ASIGNA desde esta hora = adicional.
# Override: CANALES_SALIDA_ADICIONAL_HORA / CANALES_SALIDA_ADICIONAL_MINUTO
# Pendientes y progreso cuentan normales + adicionales por igual.
def get_salida_adicional_corte():
    try:
        hora = int(os.getenv("CANALES_SALIDA_ADICIONAL_HORA", "15"))
    except ValueError:
        hora = 15
    try:
        minuto = int(os.getenv("CANALES_SALIDA_ADICIONAL_MINUTO", "30"))
    except ValueError:
        minuto = 30
    return {
        "hora": max(0, min(23, hora)),
        "minuto": max(0, min(59, minuto)),
    }


def get_salida_adicional_corte_label() -> str:
    c = get_salida_adicional_corte()
    return f"{c['hora']:02d}:{c['minuto']:02d}"


# Destinos/puestos de stock interno (no despacho a plaza), igual idea que Gestor Vísceras
PUESTOS_EXCLUIDOS = {
    "01305", "03105", "05200", "12157", "379P",
    "CAVA AJR", "CAVA FORTUNATO", "CAVA MIREYA", "CAVA.", "CAVA",
    "CCARNES CAVA", "OLIMPICA", "RH32", "DRA CAVA", "CAVA WO",
    "CAVAYERSON", "CAVA JUDITH", "CAVA CV", "CAVA EMERGENCIA",
}

# Puestos con salida temprana (prioridad en planilla). Igual catálogo que Vísceras.
# Override: CANALES_PUESTOS_TEMPRANAS=NSF,6505,ARIR,LHMV,WMERCAN
_PUESTOS_TEMPRANAS_DEFAULT = ("NSF", "6505", "ARIR", "LHMV", "WMERCAN")


def get_puestos_tempranas() -> set:
    raw = (os.getenv("CANALES_PUESTOS_TEMPRANAS") or "").strip()
    src = [p.strip() for p in raw.split(",")] if raw else list(_PUESTOS_TEMPRANAS_DEFAULT)
    out = set()
    for p in src:
        u = str(p or "").strip().upper()
        if not u:
            continue
        if u.isdigit():
            out.add(str(int(u)))
        else:
            out.add(u)
    return out


def _codigo_candidato_temprana(texto) -> str:
    raw = str(texto or "").strip()
    if not raw:
        return ""
    first = raw.split("/")[0].strip().upper()
    if not first:
        return ""
    if first.isdigit():
        return str(int(first))
    return first


def es_destino_marcador_temprana(zona) -> bool:
    """TEMP1 / TEMPRANA / 'Temp 2 …' = marcador logístico (no usar como nombre de zona)."""
    u = " ".join(str(zona or "").strip().upper().split())
    if not u:
        return False
    compact = u.replace(" ", "")
    if re.match(r"^TEMP\d*$", compact):
        return True
    if re.match(r"^TEMP\s*\d*\b", u):
        return True
    if u.startswith("TEMPRANA") and "PROVENZA" not in u:
        return True
    return False


# OPL que sacan tempranas (marcador en Excel/planilla). Por defecto todos ("*").
# Override: CANALES_TEMPRANAS_OPL=TRANSCARNES,CAVA AJR
def get_opls_tempranas() -> set:
    raw = (os.getenv("CANALES_TEMPRANAS_OPL") or "*").strip()
    return {o.strip().upper() for o in raw.split(",") if o.strip()}


# OPL cuya impresión de TEMP1 va por el botón Tempranas (no en el lote normal).
# Override: CANALES_TEMPRANAS_IMPRIMIR_OPL=TRANSCARNES
def opl_tempranas_impresion() -> str:
    return (os.getenv("CANALES_TEMPRANAS_IMPRIMIR_OPL") or "TRANSCARNES").strip().upper() or "TRANSCARNES"


def _es_destino_temp1(destino) -> bool:
    u = " ".join(str(destino or "").strip().upper().split())
    return bool(re.match(r"^TEMP\s*1(?!\d)", u))


def marcador_destino_temp(destino, opl) -> str:
    """Temprana = destino SIRT 'TEMP1' o 'Temp 1 <zona>' → 'TEMP1'. TEMP2/3 no cuentan."""
    if not _es_destino_temp1(destino):
        return ""
    opls = get_opls_tempranas()
    return "TEMP1" if "*" in opls or str(opl or "").strip().upper() in opls else ""


def es_temprana_impresion_separada(destino, opl) -> bool:
    """TEMP1 del OPL de impresión separada (Transcarnes): van solo con el botón Tempranas."""
    return (
        str(opl or "").strip().upper() == opl_tempranas_impresion()
        and _es_destino_temp1(destino)
    )


def es_pieza_adicional_asignacion(r: dict, asignacion: Optional[dict] = None) -> bool:
    """
    Adicional para impresión = primera asignación del día desde el corte (15:30),
    o media cargada por Excel de adicionales (origen local).
    """
    if str(r.get("origen") or "").strip().lower() == "adicional":
        return True
    if r.get("adicional") is True:
        return True
    info = _info_asignacion(r, asignacion) if asignacion is not None else {}
    return bool(info.get("adicional"))


def es_adicional_impresion_separada(r: dict, opl=None, asignacion: Optional[dict] = None) -> bool:
    """
    Van solo con el botón Adicionales (no en lote normal ni en Tempranas).
    Si también es TEMP1 Transcarnes, gana Tempranas (no se duplica aquí).
    """
    opl_r = opl if opl is not None else r.get("opl")
    if es_temprana_impresion_separada(r.get("destino_real"), opl_r):
        return False
    return es_pieza_adicional_asignacion(r, asignacion)


def _orden_marcador_temp(m) -> int:
    """TEMP1 < TEMP2 < TEMP3 < TEMP (catálogo sin número) < sin marcador."""
    if not m:
        return 999
    d = re.sub(r"\D", "", str(m))
    return int(d) if d else 99


def _mejor_marcador_temp(actual, nuevo) -> str:
    """Un puesto con varias medias: gana la tanda más temprana."""
    cands = [m for m in (actual, nuevo) if m]
    return min(cands, key=_orden_marcador_temp) if cands else ""


def es_puesto_temprana(sucursal_or_puesto, puesto_full: str = "") -> bool:
    """Temprana = código de sucursal/puesto en catálogo (NSF, 6505…)."""
    cat = get_puestos_tempranas()
    for t in (sucursal_or_puesto, puesto_full):
        cod = _codigo_candidato_temprana(t)
        if cod and cod in cat:
            return True
        u = str(t or "").strip().upper()
        if not u:
            continue
        for p in cat:
            if u == p or u.startswith(p + "/") or f"/{p}/" in u:
                return True
    return False


# Catálogo puesto → plaza/zona (mismo origen que Gestor Vísceras).
_PLAZAS_MAP_CACHE = None
_PLAZAS_MAP_LOCK = Lock()
PLAZAS_CATALOG_PATH = Path(__file__).resolve().parent / "plazas_catalog.json"


def _etiqueta_zona_planilla(zona: str) -> str:
    u = str(zona or "").strip().upper()
    if u == "CUMBRE":
        return "LA CUMBRE"
    return str(zona or "").strip()


def cargar_plazas_map() -> dict:
    """Carga plazas_catalog.json (puesto → zona comercial)."""
    global _PLAZAS_MAP_CACHE
    with _PLAZAS_MAP_LOCK:
        if _PLAZAS_MAP_CACHE is not None:
            return _PLAZAS_MAP_CACHE
        out = {}
        try:
            import json
            if PLAZAS_CATALOG_PATH.exists():
                raw = json.loads(PLAZAS_CATALOG_PATH.read_text(encoding="utf-8"))
                src = raw.get("plazasMap") if isinstance(raw, dict) else {}
                if isinstance(src, dict):
                    for k, v in src.items():
                        p = formatear_codigo_sucursal(k) or str(k or "").strip()
                        pl = str(v or "").strip()
                        if p and pl:
                            out[p] = pl
                            out[str(p).upper()] = pl
        except Exception as e:
            print(f"[WARN] plazas_catalog: {e}")
        _PLAZAS_MAP_CACHE = out
        return out


def zona_desde_catalogo_plazas(puesto_or_ruta: str, mapa: Optional[dict] = None) -> str:
    """6505→PROVENZA, NSF→GIRON, etc. Prioridad sobre marcadores TEMP de SIRT."""
    mapa = mapa if mapa is not None else cargar_plazas_map()
    if not mapa:
        return ""
    raw = str(puesto_or_ruta or "").strip()
    if not raw:
        return ""
    cod = formatear_codigo_sucursal(_codigo_candidato_temprana(raw) or raw)
    candidatos = [cod, str(raw.split("/")[0]).strip()]
    for k in candidatos:
        if not k:
            continue
        kf = formatear_codigo_sucursal(k) or k
        if kf in mapa:
            return _etiqueta_zona_planilla(mapa[kf])
        if k in mapa:
            return _etiqueta_zona_planilla(mapa[k])
        ku = str(k).upper()
        if ku in mapa:
            return _etiqueta_zona_planilla(mapa[ku])
    u = raw.upper()
    for k, zona in mapa.items():
        ku = str(k).upper()
        if u.startswith(ku + "/") or f"/{ku}/" in u:
            return _etiqueta_zona_planilla(zona)
    return ""


# Segmentos de ruta/observación → zona comercial (igual idea que Vísceras).
ZONA_POR_SEGMENTO_RUTA = [
    ("SAN FRANCISCO", "SAN FRANCISCO"),
    ("PROVENZA", "PROVENZA"),
    ("CUMBRE", "LA CUMBRE"),
    ("GIRON", "GIRON"),
    ("GIRÓN", "GIRON"),
    ("LAGOS", "LAGOS"),
    ("FLORIDA", "FLORIDA"),
    ("FLORIDABLANCA", "FLORIDABLANCA"),
    ("PIEDECUESTA", "PIEDECUESTA"),
    ("BUCARAMANGA", "CENTRO"),
    ("NORTE", "NORTE"),
    ("CPA", "CPA"),
    ("REAL DE MINAS", "REAL DE MINAS"),
    ("LEBRIJA", "LEBRIJA"),
    ("RIONEGRO", "RIONEGRO"),
]


def inferir_zona_desde_ruta(puesto_full: str) -> str:
    """
    Lee la zona en la misma ruta/observación (ej. 6505/Temp 2 Florida/...).
    En segmentos TEMP busca el nombre de ciudad; en TEMP puros salta.
    """
    parts = [p.strip() for p in re.split(r"\s*/\s*", str(puesto_full or "")) if p.strip()]
    for part in parts:
        u = part.upper()
        compact = u.replace(" ", "")
        # TEMP1 / TEMPRANA solo → sin zona en ese segmento
        if re.match(r"^TEMP\d*$", compact) or u == "TEMPRANA":
            continue
        sin_prefijo = re.sub(r"^\d+\s+", "", u).strip()
        # "TEMP 2 FLORIDA" → "FLORIDA"
        sin_temp = re.sub(r"^TEMP\s*\d*\s*", "", u, flags=re.I).strip()
        sin_temp = re.sub(r"^\d+\s+", "", sin_temp).strip()
        for candidato in (sin_temp, sin_prefijo, u):
            if not candidato or re.match(r"^TEMP\d*$", candidato.replace(" ", "")):
                continue
            for needle, zona in ZONA_POR_SEGMENTO_RUTA:
                if needle in candidato:
                    return _etiqueta_zona_planilla(zona)
    return ""


def resolver_zona_planilla(puesto: str, zona_explicita: str = "", ruta: str = "", observaciones: str = "") -> str:
    """
    Zona comercial — prioriza observación/ruta:
    1) Inferir desde observaciones o ruta (Temp 2 Florida → FLORIDA)
    2) Segmento de ruta si no es marcador TEMP
    3) Zona SIRT explícita si no es TEMP
    4) Catálogo de plazas como respaldo
    5) SIN ZONA
    """
    textos = [
        str(observaciones or "").strip(),
        str(ruta or "").strip(),
        str(puesto or "").strip(),
    ]
    for t in textos:
        if not t:
            continue
        inferred = inferir_zona_desde_ruta(t)
        if inferred:
            return inferred
        if "/" in t:
            po = parse_puesto_operacion(t)
            zseg = str(po.get("zona") or "").strip()
            if zseg and not es_destino_marcador_temprana(zseg):
                return _etiqueta_zona_planilla(zseg)

    z = str(zona_explicita or "").strip()
    if z and not es_destino_marcador_temprana(z):
        inferred = inferir_zona_desde_ruta(z)
        if inferred:
            return inferred
        return _etiqueta_zona_planilla(z)

    desde_cat = zona_desde_catalogo_plazas(puesto) or zona_desde_catalogo_plazas(ruta)
    if desde_cat:
        return desde_cat
    return "SIN ZONA"


def normalizar_zona_planilla(zona: str) -> str:
    """Compat: limpia marcadores TEMP sin catálogo."""
    z = str(zona or "").strip()
    if not z or es_destino_marcador_temprana(z):
        return "SIN ZONA"
    return _etiqueta_zona_planilla(z)


# Joins de ruta (puesto/zona). Sin filtrar por fecha de programación.
# Importante: en SIRT pp.id NO es único (MC1=4, MC2=5); siempre cruzar también id_producto.
SQL_JOINS_LOGISTICA = """
        LEFT JOIN trazabilidad_proceso.producto_empresa pe
            ON pe.id_producto::text = pp.id_producto::text AND pe.activo = true
        LEFT JOIN organizaciones.empresa e3
            ON e3.id = pe.id_empresa
        LEFT JOIN trazabilidad_proceso.parte_producto_empresa ppe
            ON ppe.id_producto::text = pp.id_producto::text
           AND ppe.id_parte_producto = pp.id
        LEFT JOIN trazabilidad_proceso.parte_producto_empresa_local ppel
            ON ppel.id_parte_producto_empresa = ppe.id
        LEFT JOIN organizaciones.sucursal s
            ON s.id = ppel.id_local
        LEFT JOIN trazabilidad_proceso.destino de
            ON de.id = s.id_destino
"""

# Solo piezas con fecha_programacion_despacho del día (dato real de despacho).
# El %s del JOIN es la fecha seleccionada.
SQL_JOINS_PROGRAMADO = """
        LEFT JOIN trazabilidad_proceso.producto_empresa pe
            ON pe.id_producto::text = pp.id_producto::text AND pe.activo = true
        LEFT JOIN organizaciones.empresa e3
            ON e3.id = pe.id_empresa
        JOIN trazabilidad_proceso.parte_producto_empresa ppe
            ON ppe.id_producto::text = pp.id_producto::text
           AND ppe.id_parte_producto = pp.id
        JOIN trazabilidad_proceso.parte_producto_empresa_local ppel
            ON ppel.id_parte_producto_empresa = ppe.id
           AND ppel.fecha_programacion_despacho IS NOT NULL
           AND ppel.fecha_programacion_despacho::date = %s::date
        LEFT JOIN organizaciones.sucursal s
            ON s.id = ppel.id_local
        LEFT JOIN trazabilidad_proceso.destino de
            ON de.id = s.id_destino
"""

SQL_PPCR_JOIN = """
        JOIN trazabilidad_proceso.parte_producto_cava_riel ppcr
            ON ppcr.id_parte_producto = pp.id
           AND ppcr.id_producto::text = pp.id_producto::text
"""

SQL_EXISTS_PROGRAMADO = """
          AND EXISTS (
            SELECT 1
            FROM trazabilidad_proceso.parte_producto_empresa ppe_p
            JOIN trazabilidad_proceso.parte_producto_empresa_local ppel_p
              ON ppel_p.id_parte_producto_empresa = ppe_p.id
            WHERE ppe_p.id_parte_producto = pp.id
              AND ppe_p.id_producto::text = pp.id_producto::text
              AND ppel_p.fecha_programacion_despacho IS NOT NULL
              AND ppel_p.fecha_programacion_despacho::date = %s::date
          )
"""

# Igual que SQL_EXISTS_PROGRAMADO pero sin las medias que se quedan en la cava
# de planta (ver es_stock_planta): esas nunca salen y no deben entrar a la meta.
SQL_EXISTS_PROGRAMADO_DESPACHO = """
          AND EXISTS (
            SELECT 1
            FROM trazabilidad_proceso.parte_producto_empresa ppe_p
            JOIN trazabilidad_proceso.parte_producto_empresa_local ppel_p
              ON ppel_p.id_parte_producto_empresa = ppe_p.id
            LEFT JOIN organizaciones.sucursal s_p ON s_p.id = ppel_p.id_local
            LEFT JOIN trazabilidad_proceso.destino de_p ON de_p.id = s_p.id_destino
            WHERE ppe_p.id_parte_producto = pp.id
              AND ppe_p.id_producto::text = pp.id_producto::text
              AND ppel_p.fecha_programacion_despacho IS NOT NULL
              AND ppel_p.fecha_programacion_despacho::date = %s::date
              AND UPPER(COALESCE(TRIM(de_p.nombre), '')) NOT IN ('CAVA', 'PLANTA')
              AND UPPER(COALESCE(TRIM(s_p.nombre), '')) <> 'COLBEEF'
          )
"""


def patron_turno(turno: Optional[str]) -> Optional[str]:
    """Patrón ILIKE si el texto trae el código (ej. /JxV/). None = sin filtro."""
    return f"%{turno}%" if turno else None


def formatear_codigo_sucursal(codigo) -> str:
    """09404 → 9404 (como Gestor Vísceras)."""
    raw = str(codigo or "").strip()
    if not raw:
        return ""
    if raw.isdigit():
        try:
            return str(int(raw))
        except ValueError:
            return raw
    return raw


def parse_puesto_operacion(puesto_full: str) -> dict:
    """
    Descompone ruta SIRT:
    09404/Floridablanca/PLAZA DE MERCADO... /JxV/
    → puesto 9404, zona Floridablanca, dirección, turno JxV
    """
    raw = str(puesto_full or "").strip()
    parts = [p.strip() for p in raw.split("/") if p.strip()]
    sin_turno = [p for p in parts if p not in TURNOS_CODIGO]
    codigo = formatear_codigo_sucursal(sin_turno[0] if sin_turno else "")
    zona = sin_turno[1].strip() if len(sin_turno) > 1 else ""
    direccion = sin_turno[2] if len(sin_turno) > 2 else ""
    turno = next((p for p in parts if p in TURNOS_CODIGO), "")
    etiqueta = f"{codigo} · {zona}" if codigo and zona else (codigo or zona or raw[:96])
    zona_key = zona.upper()
    if codigo and zona_key:
        clave = f"{str(codigo).upper()}|{zona_key}"
    elif codigo:
        clave = str(codigo).upper()
    else:
        clave = " ".join(raw.split()).upper()
    return {
        "codigo": codigo,
        "zona": zona,
        "direccion": direccion,
        "turno": turno,
        "etiqueta": etiqueta,
        "ruta": " / ".join(sin_turno),
        "ruta_completa": raw,
        "clave": clave,
    }


def construir_ruta(puesto: str, zona: str, direccion: str = "", turno: str = "") -> str:
    bits = [str(puesto or "").strip(), str(zona or "").strip(), str(direccion or "").strip()]
    bits = [b for b in bits if b]
    base = "/".join(bits)
    if turno:
        base = f"{base}/{turno}" if base else str(turno)
    return f"{base}/" if base else ""


def _ruta_cruda_desde_campos(con_destino: str, observaciones: str) -> str:
    """Prioriza con_destino u observaciones si ya traen la ruta con / (estilo Vísceras)."""
    for cand in (con_destino, observaciones):
        t = str(cand or "").strip()
        if not t or t.upper() in ("S", "N", "SI", "NO"):
            continue
        if "/" in t:
            return t
    return ""


def resolver_logistica_pieza(row: dict, turno_calendario: Optional[str] = None) -> dict:
    """Arma puesto/zona/turno como el Gestor de Vísceras (zona desde observación/ruta)."""
    con_dest = str(row.get("destino") or row.get("con_destino") or "").strip()
    obs = str(row.get("observaciones") or "").strip()
    suc = str(row.get("sucursal_origen") or row.get("sucursal") or "").strip()
    zona_db = str(row.get("destino_real") or row.get("zona") or "").strip()
    dir_db = str(row.get("direccion_entrega") or row.get("direccion") or "").strip()

    ruta_cruda = _ruta_cruda_desde_campos(con_dest, obs)
    if ruta_cruda:
        po = parse_puesto_operacion(ruta_cruda)
        puesto = po["codigo"] or formatear_codigo_sucursal(suc)
        direccion = po["direccion"] or dir_db
        turno = po["turno"] or (turno_calendario or "")
        zona = resolver_zona_planilla(puesto, zona_db or po.get("zona") or "", ruta_cruda, obs)
    else:
        puesto = formatear_codigo_sucursal(suc) or suc
        direccion = dir_db
        turno = turno_calendario or ""
        zona = resolver_zona_planilla(puesto, zona_db, "", obs)

    ruta = construir_ruta(puesto, zona, direccion, turno)
    po2 = parse_puesto_operacion(ruta)
    return {
        "puesto": puesto,
        "zona": zona,
        "direccion": direccion,
        "turno_ruta": turno,
        "ruta": ruta,
        "observaciones": obs,
        "etiqueta": po2["etiqueta"] or (f"{puesto} · {zona}" if puesto or zona else "Sin ruta"),
        "clave": po2["clave"] or "SIN RUTA",
    }


def es_destino_despacho(log: dict) -> bool:
    """Excluye stock de cava / puestos internos."""
    zona = str(log.get("zona") or "").strip().upper()
    puesto = str(log.get("puesto") or "").strip().upper()
    if not zona and not puesto:
        return False
    if zona in ("CAVA", "PLANTA"):
        return False
    if puesto.startswith("CAVA") or puesto in {p.upper() for p in PUESTOS_EXCLUIDOS}:
        return False
    return True


DESTINOS_STOCK_PLANTA = {"CAVA", "PLANTA"}
SUCURSALES_STOCK_PLANTA = {"COLBEEF"}


def es_stock_planta(destino, sucursal) -> bool:
    """Media programada para quedarse en la cava de planta: nunca sale, no entra a la meta."""
    d = str(destino or "").strip().upper()
    s = str(sucursal or "").strip().upper()
    return d in DESTINOS_STOCK_PLANTA or s in SUCURSALES_STOCK_PLANTA


def pasa_filtro_turno(log: dict, turno: Optional[str]) -> bool:
    if not turno:
        return True
    return str(log.get("turno_ruta") or "").upper() == str(turno).upper()


def enriquecer_logistica(
    rows: List[dict],
    fecha_filtro: str,
    turno: Optional[str],
    solo_despacho: bool = True,
    filtrar_turno: bool = True,
) -> List[dict]:
    """
    Aplica parseo de ruta. `filtrar_turno=False` en foto del día / Excel para
    cuadrar con el progreso (que cuenta todas las programadas del día, sin
    exigir que la ruta SIRT traiga el mismo código de turno).
    """
    cal = turno or turno_de_fecha(fecha_filtro)
    out = []
    for r in rows:
        log = resolver_logistica_pieza(r, cal)
        if solo_despacho and not es_destino_despacho(log):
            continue
        if filtrar_turno and not pasa_filtro_turno(log, turno):
            continue
        r.update(log)
        # Destino visible = zona (Floridablanca), no la bandera "S"
        r["destino"] = log["zona"] or log["ruta"] or r.get("destino")
        out.append(r)
    return out


def sql_filtro_turno(col: str = "pp.con_destino") -> str:
    """Filtro SQL legacy (ILIKE). Preferir enriquecer_logistica en despacho/planilla."""
    return f"(%s::text IS NULL OR {col} ILIKE %s::text)"

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

OFFICIAL_HOST = (os.getenv("OFFICIAL_HOST") or "").strip()
OFFICIAL_PORT = os.getenv("APP_PORT", "8012")
OFFICIAL_BASE_URL = f"http://{OFFICIAL_HOST}:{OFFICIAL_PORT}" if OFFICIAL_HOST else ""


@app.middleware("http")
async def redirect_to_official_host(request: Request, call_next):
    """Fuerza el enlace fijo de LAN (mismo patrón que las otras apps Colbeef)."""
    if not OFFICIAL_BASE_URL:
        return await call_next(request)
    if request.url.path.startswith("/api/"):
        return await call_next(request)
    host_only = (request.headers.get("host") or "").split(":")[0].lower()
    if host_only in ("localhost", "127.0.0.1"):
        target = request.url.path
        if request.url.query:
            target = f"{target}?{request.url.query}"
        return RedirectResponse(url=f"{OFFICIAL_BASE_URL}{target}", status_code=302)
    return await call_next(request)

DB_CONFIG = {
    "host":            os.getenv("POSTGRES_HOST", "10.64.1.47"),
    "port":            int(os.getenv("POSTGRES_PORT", "5432")),
    "dbname":          os.getenv("POSTGRES_DB", "sirt"),
    "user":            os.getenv("POSTGRES_USER", "acceso"),
    "password":        os.getenv("POSTGRES_PASSWORD", ""),
    "connect_timeout": int(os.getenv("POSTGRES_CONNECT_TIMEOUT", "5")),
    "options": f"-c statement_timeout={os.getenv('POSTGRES_STATEMENT_TIMEOUT_MS', '20000')}",
}

_POOL = None
_POOL_LOCK = Lock()
_CACHE = {}
_CACHE_LOCK = Lock()
# Equilibrio velocidad / frescura: máx. ~1 min; Refrescar invalida de inmediato
CACHE_TTL_SEG = 60


def get_pool():
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = ThreadedConnectionPool(2, 10, **DB_CONFIG)
        return _POOL


def get_conn():
    try:
        return get_pool().getconn()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"No se pudo conectar a la BD: {str(e)}")


def put_conn(conn):
    try:
        get_pool().putconn(conn)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass


def query(sql: str, params=None):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params or ())
            return [dict(r) for r in cur.fetchall()]
    finally:
        put_conn(conn)


def cache_get(key):
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and (time.time() - hit[0]) < CACHE_TTL_SEG:
            return hit[1]
    return None


def cache_set(key, value):
    with _CACHE_LOCK:
        _CACHE[key] = (time.time(), value)


def cache_invalidate_fecha(fecha: Optional[str] = None):
    """Borra caché de una fecha (o toda si fecha es None)."""
    with _CACHE_LOCK:
        if not fecha:
            _CACHE.clear()
            return 0
        drop = [k for k in _CACHE if isinstance(k, tuple) and fecha in k]
        for k in drop:
            del _CACHE[k]
        return len(drop)


def es_refresh(refresh: Optional[str] = None) -> bool:
    return str(refresh or "").strip().lower() in ("1", "true", "yes", "si", "sí")



def safe_query(sql: str, params=None, label: str = "consulta"):
    try:
        return query(sql, params)
    except Exception as e:
        print(f"[WARN] {label} falló: {e}")
        return []


def safe_query_many(tasks):
    if not tasks:
        return {}
    max_workers = min(len(tasks), 6)
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(safe_query, sql, params, label): key
            for key, sql, params, label in tasks
        }
        return {key: future.result() for future, key in futures.items()}


def serializable(rows):
    result = []
    for row in rows:
        clean = {}
        for k, v in row.items():
            if isinstance(v, (date, datetime)):
                clean[k] = v.isoformat()
            else:
                clean[k] = v
        result.append(clean)
    return result


def tipo_canal_label(id_tipo: int) -> str:
    if id_tipo == ID_MC1:
        return "Media Canal 1"
    if id_tipo == ID_MC2:
        return "Media Canal 2"
    return str(id_tipo)


def codigo_completo_canal(codigo: str, id_tipo: int) -> str:
    """
    Devuelve el código completo con sufijo numérico:
    Media Canal 1 → ...-1001
    Media Canal 2 → ...-1002
    Si la BD ya trae el sufijo, se respeta.
    """
    codigo = (codigo or "").strip()
    if not codigo:
        return ""
    partes = codigo.split("-")
    # Ya trae sufijo 1001/1002
    if len(partes) >= 3 and partes[-1] in ("1001", "1002", "001", "002"):
        return codigo
    sufijo_num = "1001" if id_tipo == ID_MC1 else ("1002" if id_tipo == ID_MC2 else "")
    if not sufijo_num:
        return codigo
    return f"{codigo}-{sufijo_num}"


def enriquecer_codigo(row: dict) -> dict:
    """Código completo tipo 2608-09418-1001 (nunca letras MC1/MC2)."""
    id_tipo = row.get("id_tipo", 0)
    codigo = row.get("codigo") or ""
    completo = codigo_completo_canal(codigo, id_tipo)
    row["sufijo"] = tipo_canal_label(id_tipo)
    row["codigo_completo"] = completo
    row["codigo_sufijo"] = completo
    row["codigo"] = completo  # el frontend muestra siempre el completo
    return row


def _fmt_hora_local(valor) -> str:
    if isinstance(valor, datetime):
        return valor.strftime("%d/%m %H:%M")
    return str(valor or "")


HIST_VENTANA_IDS = int(os.getenv("CANALES_HIST_VENTANA_IDS", "400000"))

# Primera vez que cada asignación (ppel.id) quedó programada para la fecha, según
# la auditoría de SIRT. ppel.fecha_registro/hora_registro cambian si editan la
# asignación, así que no sirven para saber cuándo se asignó de verdad.
SQL_HIST_PRIMERA_PROGRAMACION = f"""
        hist AS (
            SELECT a.id, MIN(a.fecha + a.hora::time) AS primera_programacion
            FROM a_trazabilidad_proceso.a_parte_producto_empresa_local a
            WHERE a.id_a > (
                SELECT MAX(id_a) - {HIST_VENTANA_IDS}
                FROM a_trazabilidad_proceso.a_parte_producto_empresa_local
            )
              AND a.fecha_programacion_despacho::date = %s::date
            GROUP BY a.id
        ),
"""


def consultar_asignadas_dia(fecha_filtro: str) -> dict:
    """
    Medias asignadas (programadas) para la fecha, con la hora de su PRIMERA
    programación para ese día (auditoría a_parte_producto_empresa_local).
    Si la auditoría no está disponible se usa ppel.fecha_registro + hora_registro.

    Adicional = media cuya salida se programó por primera vez a partir del
    corte (15:30) del día programado. La hora de pistoleo no decide, así que
    el conteo no baja cuando la canal se despacha.

    Estado por el último movimiento de cava: abierto = en cava; cerrado =
    despachada. Un traslado entre cavas deja un movimiento abierto, así que
    no cuenta como salida.
    """
    corte = get_salida_adicional_corte()
    corte_lbl = get_salida_adicional_corte_label()
    corte_ts = datetime.combine(
        date.fromisoformat(fecha_filtro),
        datetime.min.time().replace(hour=int(corte["hora"]), minute=int(corte["minuto"])),
    )

    def armar_sql(con_historial: bool) -> str:
        hist_cte = SQL_HIST_PRIMERA_PROGRAMACION if con_historial else ""
        hist_join = "LEFT JOIN hist h ON h.id = ppel.id" if con_historial else ""
        registro = (
            "COALESCE(h.primera_programacion, ppel.fecha_registro + ppel.hora_registro)"
            if con_historial else "ppel.fecha_registro + ppel.hora_registro"
        )
        en_hist = "BOOL_OR(h.id IS NOT NULL)" if con_historial else "false"
        return f"""
        WITH {hist_cte}
        programadas AS (
            SELECT
                pp.id_producto::text AS id_producto,
                pp.id AS id_parte,
                pp.id_tipo_parte_producto AS id_tipo,
                MIN({registro}) AS registro,
                {en_hist} AS en_historial,
                MIN(ppel.id_local) AS id_local
            FROM trazabilidad_proceso.parte_producto pp
            JOIN trazabilidad_proceso.parte_producto_empresa ppe
              ON ppe.id_parte_producto = pp.id
             AND ppe.id_producto::text = pp.id_producto::text
            JOIN trazabilidad_proceso.parte_producto_empresa_local ppel
              ON ppel.id_parte_producto_empresa = ppe.id
             AND ppel.fecha_programacion_despacho IS NOT NULL
             AND ppel.fecha_programacion_despacho::date = %s::date
            {hist_join}
            WHERE pp.id_tipo_parte_producto IN %s
            GROUP BY 1, 2, 3
        ),
        ult AS (
            SELECT DISTINCT ON (p.id_producto, p.id_parte)
                p.*,
                mov.fecha_salida,
                c.nombre AS cava
            FROM programadas p
            JOIN trazabilidad_proceso.parte_producto_cava_riel mov
              ON mov.id_parte_producto = p.id_parte
             AND mov.id_producto::text = p.id_producto
            LEFT JOIN trazabilidad_proceso.cava c ON c.id = mov.id_cava
            ORDER BY p.id_producto, p.id_parte, mov.fecha_ingreso DESC NULLS LAST, mov.id DESC
        )
        SELECT
            u.id_producto, u.id_tipo, u.registro, u.en_historial, u.fecha_salida, u.cava,
            COALESCE(NULLIF(TRIM(prop.nombre), ''), 'Sin propietario') AS propietario,
            COALESCE(NULLIF(TRIM(de.nombre), ''), NULLIF(TRIM(s.nombre), ''), '') AS zona,
            COALESCE(TRIM(de.nombre), '') AS destino_real,
            COALESCE(TRIM(s.nombre), '') AS sucursal
        FROM ult u
        LEFT JOIN LATERAL (
            SELECT e3.nombre
            FROM trazabilidad_proceso.producto_empresa pe
            JOIN organizaciones.empresa e3 ON e3.id = pe.id_empresa
            WHERE pe.id_producto::text = u.id_producto AND pe.activo = true
            LIMIT 1
        ) prop ON true
        LEFT JOIN organizaciones.sucursal s ON s.id = u.id_local
        LEFT JOIN trazabilidad_proceso.destino de ON de.id = s.id_destino
        -- misma ventana que el progreso: salidas hasta 2 días antes del programado
        WHERE u.fecha_salida IS NULL OR u.fecha_salida::date >= (%s::date - 2)
    """

    params = (fecha_filtro, IDS_CANAL, fecha_filtro)
    fuente = "historial"
    try:
        rows = query(armar_sql(True), (fecha_filtro,) + params)
    except Exception as e:
        print(f"[WARN] asignadas_dia con historial falló, uso fecha_registro: {e}")
        fuente = "registro"
        rows = safe_query(armar_sql(False), params, "asignadas_dia")

    filas = []
    excluidas_stock = 0
    for r in rows:
        if es_stock_planta(r.get("destino_real"), r.get("sucursal")):
            excluidas_stock += 1
            continue
        id_tipo = int(r.get("id_tipo") or 0)
        cod = str(r.get("id_producto") or "")
        reg = r.get("registro")
        adicional = bool(reg is not None and reg >= corte_ts)
        fs = r.get("fecha_salida")
        prop = r.get("propietario") or ""
        item = {
            "codigo": codigo_completo_canal(cod, id_tipo),
            "id_tipo": id_tipo,
            "tipo": tipo_canal_label(id_tipo),
            "propietario": prop,
            "opl": resolver_opl_de_propietario(prop),
            "zona": r.get("zona") or "",
            "cava": r.get("cava") or "",
            "horaAsignacion": _fmt_hora_local(reg),
            "registroAsignacion": reg.isoformat() if isinstance(reg, datetime) else "",
            "fecha_salida": fs.isoformat() if isinstance(fs, datetime) else "",
            "horaSalida": _fmt_hora_local(fs) if fs is not None else "",
            "despachada": fs is not None,
            "estado": "Despachada" if fs is not None else "En cava",
            "adicional": adicional,
            "tipoSalida": "adicional" if adicional else "normal",
            "horaDesdeHistorial": bool(r.get("en_historial")),
        }
        filas.append(item)

    filas.sort(key=lambda f: (
        0 if f["adicional"] else 1,
        "" if not f["registroAsignacion"] else f["registroAsignacion"],
        f["codigo"],
    ))
    filas_adi = [f for f in filas if f["adicional"]]
    adi_desp = sum(1 for f in filas_adi if f["despachada"])
    n_tot = len(filas)
    n_adi = len(filas_adi)
    n_nor = n_tot - n_adi
    n_pend = sum(1 for f in filas if not f["despachada"])
    return {
        "success": True,
        "fecha": fecha_filtro,
        "corteAdicional": corte_lbl,
        "adicionalesPorAsignacion": True,
        "fuenteHoraAsignacion": fuente,
        "totalMediasStockPlanta": excluidas_stock,
        "totalFilas": n_tot,
        "totalNormales": n_nor,
        "totalAdicionales": n_adi,
        "totalMediasNormales": n_nor,
        "totalMediasAdicionales": n_adi,
        "totalMediasAsignadas": n_tot,
        "totalCanalesNormales": round(n_nor * 0.5, 2),
        "totalCanalesAdicionales": round(n_adi * 0.5, 2),
        "totalCanalesAsignadas": round(n_tot * 0.5, 2),
        # alias usado por la pantalla anterior
        "totalCanalesSalida": round(n_tot * 0.5, 2),
        "totalCanalesAdicionalesDespachadas": round(adi_desp * 0.5, 2),
        "totalCanalesAdicionalesPendientes": round((n_adi - adi_desp) * 0.5, 2),
        "totalCanalesPendientes": round(n_pend * 0.5, 2),
        "totalCanalesDespachadas": round((n_tot - n_pend) * 0.5, 2),
        "filas": filas,
        "nota": (
            f"Normales = programadas por primera vez antes de las {corte_lbl}; adicionales = "
            f"desde las {corte_lbl}. Normales + adicionales = total asignado. "
            f"No cuentan las medias programadas para quedarse en la cava de planta "
            f"(destino CAVA/PLANTA o puesto COLBEEF): {excluidas_stock}."
        ),
    }


def obtener_asignadas_dia(fecha_filtro: str) -> dict:
    ck = ("asignadas_dia", fecha_filtro, "v3_sin_stock")
    out = cache_get(ck)
    if out is None:
        out = consultar_asignadas_dia(fecha_filtro)
        cache_set(ck, out)
    return out


def _nombres_opl_conocidos():
    cfg = apps_script_local.getOplConfig()
    names = {apps_script_local._as_str(o).upper() for o in (cfg.get("opls") or [])}
    names.add(apps_script_local.OPL_DEFAULT.upper())
    return names


def resolver_opl_de_propietario(propietario: str) -> str:
    prop = (propietario or "").strip()
    if not prop:
        return apps_script_local.OPL_DEFAULT
    conocidos = _nombres_opl_conocidos()
    prop_up = prop.upper()
    if prop_up in conocidos:
        return prop
    mapa = apps_script_local._opl_map()
    return apps_script_local._resolver_opl(prop, mapa)


def _parse_fecha_val(val) -> Optional[date]:
    if val in (None, ""):
        return None
    try:
        if isinstance(val, datetime):
            return val.date()
        if isinstance(val, date):
            return val
        return date.fromisoformat(str(val)[:10])
    except Exception:
        return None


def _estado_pieza(r: dict, fecha_filtro: Optional[str] = None) -> str:
    """
    En cava = movimiento abierto (sin fecha_salida).
    Despachado = ya pistoleó (tiene fecha_salida en el movimiento de la foto).
    """
    fs = r.get("fecha_salida")
    if fs in (None, ""):
        return "En cava"
    return "Despachado"


def _marcar_estado_pieza(r: dict, fecha_filtro: Optional[str] = None) -> dict:
    fecha = fecha_filtro or r.get("fecha_programacion") or r.get("fecha")
    r["estado"] = _estado_pieza(r, fecha)
    r["en_cava"] = r["estado"] == "En cava"
    return r


def consultar_canales_planilla(
    fecha_filtro: str,
    turno: Optional[str],
    incluir_despachadas: bool = False,
):
    """
    Medias programadas para la fecha (fecha_programacion_despacho),
    con ruta puesto/zona como Gestor Vísceras.
    Por defecto solo en cava; con incluir_despachadas=True también las ya
    pistoleadas (foto del día para planilla/Excel).

    Foto del día: MISMO universo que el progreso (/api/planilla_opl y
    asignadas_dia) — programadas del día sin stock de planta, último
    movimiento por fecha_ingreso. Abierto (fecha_salida NULL) = En cava;
    cerrado = Despachado. Sin filtrar por código de turno en la ruta SIRT
    (el progreso tampoco lo filtra).
    """
    # Progreso usa PROGRAMADO_DESPACHO (excluye CAVA/PLANTA/COLBEEF).
    exists_sql = SQL_EXISTS_PROGRAMADO_DESPACHO if incluir_despachadas else SQL_EXISTS_PROGRAMADO
    if incluir_despachadas:
        filtro_mov = """
            WHERE (
                    mov.fecha_salida IS NULL
                 OR mov.fecha_salida::date >= (%s::date - 2)
              )
        """
        order_mov = """
            ORDER BY
                pp.id_producto,
                pp.id,
                mov.fecha_ingreso DESC NULLS LAST,
                mov.id DESC
        """
        # IDS + EXISTS fecha + filtro_mov fecha + JOINS fecha
        params = (IDS_CANAL, fecha_filtro, fecha_filtro, fecha_filtro)
    else:
        filtro_mov = "WHERE mov.fecha_salida IS NULL"
        order_mov = """
            ORDER BY
                pp.id_producto,
                pp.id,
                mov.fecha_ingreso DESC NULLS LAST,
                mov.id DESC
        """
        # IDS + EXISTS fecha + JOINS fecha
        params = (IDS_CANAL, fecha_filtro, fecha_filtro)

    sql = f"""
        WITH programadas AS MATERIALIZED (
            SELECT pp.*
            FROM trazabilidad_proceso.parte_producto pp
            WHERE pp.id_tipo_parte_producto IN %s
              {exists_sql}
        ),
        actuales AS MATERIALIZED (
            SELECT DISTINCT ON (pp.id_producto, pp.id)
                pp.*,
                mov.id_cava AS movimiento_id_cava,
                mov.id_riel AS movimiento_id_riel,
                mov.fecha_salida AS movimiento_fecha_salida
            FROM programadas pp
            JOIN trazabilidad_proceso.parte_producto_cava_riel mov
              ON mov.id_parte_producto = pp.id
             AND mov.id_producto::text = pp.id_producto::text
            {filtro_mov}
            {order_mov}
        )
        SELECT DISTINCT ON (pp.id_producto, pp.id)
            pp.id_producto                          AS codigo,
            tpp.id                                  AS id_tipo,
            COALESCE(NULLIF(TRIM(e3.nombre), ''), 'Sin propietario') AS propietario,
            c.nombre                                AS cava,
            r.nombre                                AS riel,
            pp.movimiento_fecha_salida              AS fecha_salida,
            pp.con_destino                          AS con_destino,
            pp.observaciones                        AS observaciones,
            s.nombre                                AS sucursal_origen,
            s.direccion                             AS direccion_entrega,
            de.nombre                               AS destino_real,
            prod.peso_media_canal_1                 AS peso_media_canal_1,
            prod.peso_media_canal_2                 AS peso_media_canal_2,
            prod.peso_animal_pie                    AS peso_pie,
            prod.sexo                               AS sexo
        FROM actuales pp
        JOIN trazabilidad_proceso.tipo_parte_producto tpp ON tpp.id = pp.id_tipo_parte_producto
        LEFT JOIN trazabilidad_proceso.cava c ON c.id = pp.movimiento_id_cava
        LEFT JOIN trazabilidad_proceso.riel r ON r.id = pp.movimiento_id_riel
        LEFT JOIN trazabilidad_proceso.producto prod
            ON prod.id::text = pp.id_producto::text
        {SQL_JOINS_PROGRAMADO}
        ORDER BY pp.id_producto, pp.id, e3.nombre NULLS LAST, c.orden NULLS LAST, r.nombre
    """
    rows = safe_query(sql, params, "planilla_puntos")
    # Foto del día: mismo universo que progreso (EXISTS_DESPACHO ya excluyó
    # stock de planta). No filtrar otra vez por zona/turno de ruta.
    # Solo en cava (impresión/etiquetas): sí aplicar filtros operativos.
    data = enriquecer_logistica(
        serializable(rows),
        fecha_filtro,
        turno,
        solo_despacho=not incluir_despachadas,
        filtrar_turno=not incluir_despachadas,
    )
    for r in data:
        enriquecer_codigo(r)
        r["opl"] = resolver_opl_de_propietario(r.get("propietario") or "")
        r["destino"] = r.get("zona") or ""
        r["fecha_programacion"] = fecha_filtro
        _marcar_estado_pieza(r, fecha_filtro)
        id_tipo = int(r.get("id_tipo") or 0)
        r["descripcion"] = tipo_canal_label(id_tipo)
        if id_tipo == ID_MC1:
            r["peso"] = r.get("peso_media_canal_1")
        elif id_tipo == ID_MC2:
            r["peso"] = r.get("peso_media_canal_2")
        else:
            r["peso"] = None
    data.sort(key=lambda x: (
        0 if x.get("en_cava") else 1,
        str(x.get("zona") or "").upper(),
        str(x.get("puesto") or ""),
        str(x.get("propietario") or ""),
        str(x.get("codigo") or ""),
    ))
    return data


def obtener_piezas_programadas(
    fecha_filtro: str,
    turno: Optional[str],
    incluir_despachadas: bool = False,
) -> List[dict]:
    """
    Listado de medias programadas (fecha + turno).
    incluir_despachadas=False → solo en cava (despachos / reetiquetado).
    incluir_despachadas=True → foto del día (planilla / Excel con Estado).
    """
    ck = ("programados", fecha_filtro, turno, "v10_con_peso", bool(incluir_despachadas))
    hit = cache_get(ck)
    if hit is not None:
        return hit
    data = consultar_canales_planilla(fecha_filtro, turno, incluir_despachadas=incluir_despachadas)
    data = fusionar_adicionales(data, fecha_filtro, turno)
    for r in data:
        _marcar_estado_pieza(r, fecha_filtro)
    cache_set(ck, data)
    return data


def piezas_en_cava(piezas: List[dict]) -> List[dict]:
    """Filtra medias aún sin pistolear."""
    return [r for r in piezas if r.get("en_cava", _estado_pieza(r) == "En cava")]


def _inferir_id_tipo(codigo: str, descripcion: str = "") -> int:
    c = (codigo or "").strip().upper()
    d = (descripcion or "").strip().upper()
    if c.endswith("-1002") or c.endswith("-002") or "MEDIA CANAL 2" in d or "MC2" in d:
        return ID_MC2
    if c.endswith("-1001") or c.endswith("-001") or "MEDIA CANAL 1" in d or "MC1" in d:
        return ID_MC1
    # Por defecto MC1 si no se puede inferir
    return ID_MC1


def _leer_filas_excel_adicionales(raw: bytes, nombre: str = "") -> List[list]:
    """Lee Excel adicionales (.xlsx/.xls). Datos desde fila 16 (1-based) como Vísceras."""
    nombre_l = (nombre or "").lower()
    # openpyxl para xlsx
    if nombre_l.endswith(".xlsx") or raw[:2] == b"PK":
        try:
            from openpyxl import load_workbook
        except ImportError:
            raise HTTPException(status_code=500, detail="Falta openpyxl")
        wb = load_workbook(BytesIO(raw), data_only=True, read_only=True)
        ws = wb.active
        rows = []
        for i, row in enumerate(ws.iter_rows(values_only=True), 1):
            if i < 16:
                continue
            vals = list(row[:15]) if row else []
            while len(vals) < 15:
                vals.append("")
            rows.append(vals)
        return rows

    # .xls con xlrd si está disponible
    try:
        import xlrd
    except ImportError:
        raise HTTPException(
            status_code=400,
            detail="Para archivos .xls instala xlrd, o sube .xlsx",
        )
    book = xlrd.open_workbook(file_contents=raw)
    sheet = book.sheet_by_index(0)
    rows = []
    for r in range(15, sheet.nrows):  # 0-based → desde fila 16
        vals = [sheet.cell_value(r, c) if c < sheet.ncols else "" for c in range(15)]
        rows.append(vals)
    return rows


def _detectar_tipo_fila_adicional(fila: list) -> str:
    col_j = str((fila[9] if len(fila) > 9 else "") or "").strip().upper()
    col_o = str((fila[14] if len(fila) > 14 else "") or "").strip().upper()
    if "QUEDA EN CAVA" in col_j:
        return "CANCELACION"
    if "CAMBIO DE DESTINO" in col_o:
        return "CAMBIO"
    return "ADICIONAL"


def _fila_excel_a_pieza(fila: list, fecha: str) -> Optional[dict]:
    codigo_raw = str((fila[1] if len(fila) > 1 else "") or "").strip()
    if not codigo_raw:
        return None
    desc = str((fila[2] if len(fila) > 2 else "") or "").strip()
    prop = str((fila[4] if len(fila) > 4 else "") or "").strip() or "Sin propietario"
    destino = str((fila[9] if len(fila) > 9 else "") or "").strip()
    cava = str((fila[10] if len(fila) > 10 else "") or "").strip()
    riel = str((fila[11] if len(fila) > 11 else "") or "").strip()
    id_tipo = _inferir_id_tipo(codigo_raw, desc)
    pieza = {
        "codigo": codigo_raw,
        "id_tipo": id_tipo,
        "descripcion": tipo_canal_label(id_tipo),
        "propietario": prop,
        "cava": cava,
        "riel": riel,
        "zona": destino,
        "destino": destino,
        "puesto": "",
        "direccion": "",
        "ruta": destino,
        "etiqueta": destino or "Adicional",
        "clave": f"ADIC|{destino}|{prop}|{codigo_raw}",
        "con_destino": destino,
        "observaciones": str((fila[14] if len(fila) > 14 else "") or "").strip(),
        "origen": "adicional",
        "fecha_adicional": fecha,
        "peso": None,
        "peso_pie": None,
        "sexo": None,
    }
    enriquecer_codigo(pieza)
    pieza["opl"] = resolver_opl_de_propietario(prop)
    return pieza


def procesar_excel_adicionales(raw: bytes, nombre: str, fecha: str) -> dict:
    filas = _leer_filas_excel_adicionales(raw, nombre)
    filas = [f for f in filas if str((f[1] if len(f) > 1 else "") or "").strip()]
    adicionales, cancelaciones, cambios = [], [], []
    for f in filas:
        tipo = _detectar_tipo_fila_adicional(f)
        if tipo == "CANCELACION":
            cancelaciones.append(f)
        elif tipo == "CAMBIO":
            cambios.append(f)
        else:
            adicionales.append(f)

    piezas_nuevas = []
    for f in adicionales:
        p = _fila_excel_a_pieza(f, fecha)
        if p:
            piezas_nuevas.append(p)

    res_add = apps_script_local.agregarAdicionales(fecha, piezas_nuevas)

    codigos_cancel = [
        str((f[1] if len(f) > 1 else "") or "").strip()
        for f in cancelaciones
        if str((f[1] if len(f) > 1 else "") or "").strip()
    ]
    res_cancel = (
        apps_script_local.quitarAdicionalesPorCodigos(fecha, codigos_cancel)
        if codigos_cancel else {"eliminados": 0}
    )

    cambios_payload = []
    for f in cambios:
        codigo = str((f[1] if len(f) > 1 else "") or "").strip()
        dest = str((f[9] if len(f) > 9 else "") or "").strip()
        if codigo and dest:
            cambios_payload.append({"codigo": codigo, "zona": dest})
    res_cambio = (
        apps_script_local.actualizarDestinoAdicionales(fecha, cambios_payload)
        if cambios_payload else {"actualizados": 0}
    )

    cache_invalidate_fecha(fecha)
    return {
        "success": True,
        "nombreArchivo": nombre,
        "fecha": fecha,
        "totalAdicional": int(res_add.get("agregados") or 0),
        "ignorados": int(res_add.get("ignorados") or 0),
        "totalCancel": int(res_cancel.get("eliminados") or 0),
        "totalCambio": int(res_cambio.get("actualizados") or 0),
        "totalLocal": int(res_add.get("total") or 0),
        "mensaje": (
            f"✅ {int(res_add.get('agregados') or 0)} medias adicionales agregadas"
            + (f" ({int(res_add.get('ignorados') or 0)} ya existían)" if res_add.get("ignorados") else "")
            + (f". {int(res_cancel.get('eliminados') or 0)} cancelaciones aplicadas" if res_cancel.get("eliminados") else "")
            + (f". {int(res_cambio.get('actualizados') or 0)} cambios de destino" if res_cambio.get("actualizados") else "")
        ),
    }


def _codigos_sirt_programados_dia(fecha_filtro: str) -> set:
    """Códigos (completos) ya presentes en SIRT para la fecha de programación."""
    sql = f"""
        WITH programadas AS (
            SELECT DISTINCT
                pp.id_producto::text AS id_producto,
                pp.id AS id_parte,
                pp.id_tipo_parte_producto AS id_tipo
            FROM trazabilidad_proceso.parte_producto pp
            WHERE pp.id_tipo_parte_producto IN %s
              {SQL_EXISTS_PROGRAMADO}
        )
        SELECT id_producto, id_tipo FROM programadas
    """
    rows = safe_query(sql, (IDS_CANAL, fecha_filtro), "adicionales.codigos_sirt")
    out = set()
    for r in serializable(rows):
        code = codigo_completo_canal(r.get("id_producto") or "", int(r.get("id_tipo") or 0))
        if code:
            out.add(code.upper())
            # también base sin sufijo
            base = str(r.get("id_producto") or "").strip().upper()
            if base:
                out.add(base)
    return out


def _adicionales_efectivos(fecha: str) -> List[dict]:
    """Adicionales locales que aún no están en SIRT (evita doble conteo)."""
    adic = apps_script_local.getAdicionales(fecha).get("filas") or []
    if not adic:
        return []
    sirt = _codigos_sirt_programados_dia(fecha)
    out = []
    for a in adic:
        code = str(a.get("codigo") or "").strip().upper()
        if not code:
            continue
        if code in sirt:
            continue
        # base sin últimos 5 chars -1001
        partes = code.split("-")
        if len(partes) >= 3 and partes[-1] in ("1001", "1002", "001", "002"):
            base = "-".join(partes[:-1]).upper()
            if base in sirt:
                continue
        out.append(a)
    return out


def fusionar_adicionales(piezas: List[dict], fecha: str, turno: Optional[str]) -> List[dict]:
    """Une piezas SIRT + adicionales locales no duplicados."""
    adic = _adicionales_efectivos(fecha)
    if not adic:
        return piezas
    vistos = set()
    out = []
    for r in piezas:
        code = str(r.get("codigo") or "").strip().upper()
        if code:
            vistos.add(code)
        out.append(r)
    cal = turno or turno_de_fecha(fecha)
    for a in adic:
        code = str(a.get("codigo") or "").strip().upper()
        if not code or code in vistos:
            continue
        row = dict(a)
        log = resolver_logistica_pieza(row, cal)
        row.update(log)
        row["destino"] = row.get("zona") or row.get("destino") or ""
        row["opl"] = resolver_opl_de_propietario(row.get("propietario") or "")
        enriquecer_codigo(row)
        row["fecha_programacion"] = fecha
        _marcar_estado_pieza(row, fecha)
        vistos.add(str(row.get("codigo") or "").strip().upper())
        out.append(row)
    out.sort(key=lambda x: (
        str(x.get("zona") or "").upper(),
        str(x.get("puesto") or ""),
        str(x.get("propietario") or ""),
        str(x.get("codigo") or ""),
    ))
    return out


def _aplicar_adicionales_a_planilla_opl(lista: List[dict], fecha: str) -> List[dict]:
    """Suma adicionales pendientes (locales, no en SIRT) a la lista por propietario."""
    adic = _adicionales_efectivos(fecha)
    if not adic:
        return lista
    by_prop = {r["propietario"]: dict(r) for r in lista}
    for a in adic:
        prop = (a.get("propietario") or "Sin propietario").strip() or "Sin propietario"
        id_tipo = int(a.get("id_tipo") or ID_MC1)
        row = by_prop.get(prop)
        if not row:
            row = {
                "propietario": prop,
                "mc1_pendiente": 0,
                "mc2_pendiente": 0,
                "mc1_despachado": 0,
                "mc2_despachado": 0,
                "total_pendiente": 0,
                "total_despachado": 0,
                "canales_pendiente": 0,
                "canales_despachado": 0,
                "total_inicial": 0,
                "progreso_pct": 0,
                "opl": resolver_opl_de_propietario(prop),
            }
            by_prop[prop] = row
        if id_tipo == ID_MC2:
            row["mc2_pendiente"] = int(row.get("mc2_pendiente") or 0) + 1
        else:
            row["mc1_pendiente"] = int(row.get("mc1_pendiente") or 0) + 1
        row["total_pendiente"] = int(row["mc1_pendiente"]) + int(row["mc2_pendiente"])
        row["canales_pendiente"] = row["total_pendiente"] * 0.5
        total_ini = row["total_pendiente"] + int(row.get("total_despachado") or 0)
        row["total_inicial"] = total_ini
        pct = round((int(row.get("total_despachado") or 0) / total_ini) * 100) if total_ini else 0
        if row["total_pendiente"] > 0:
            pct = min(99, pct)
        elif total_ini > 0:
            pct = 100
        row["progreso_pct"] = pct
    out = list(by_prop.values())
    out.sort(key=lambda x: x["total_pendiente"], reverse=True)
    return out


def agrupar_despachos_por_puesto(piezas: List[dict]) -> tuple:
    grupos = {}
    for r in piezas:
        clave = r.get("clave") or "SIN RUTA"
        g = grupos.get(clave)
        if not g:
            g = {
                "clave": clave,
                "puesto": r.get("puesto") or "",
                "zona": r.get("zona") or "",
                "direccion": r.get("direccion") or "",
                "ruta": r.get("ruta") or "",
                "etiqueta": r.get("etiqueta") or "",
                "destino": r.get("zona") or r.get("ruta") or "",
                "propietario": r.get("propietario") or "Sin propietario",
                "codigo": r.get("codigo"),
                "id_tipo": r.get("id_tipo"),
                "mc1": 0,
                "mc2": 0,
                "total_medias": 0,
                "props": {},
            }
            grupos[clave] = g
        if r.get("id_tipo") == ID_MC1:
            g["mc1"] += 1
        elif r.get("id_tipo") == ID_MC2:
            g["mc2"] += 1
        g["total_medias"] += 1
        prop = r.get("propietario") or "Sin propietario"
        g["props"][prop] = g["props"].get(prop, 0) + 1
        if not g.get("codigo"):
            g["codigo"] = r.get("codigo")
            g["id_tipo"] = r.get("id_tipo")

    data = []
    for g in grupos.values():
        if g["props"]:
            g["propietario"] = max(g["props"].items(), key=lambda kv: kv[1])[0]
        g["total_partes"] = g["total_medias"] * 0.5
        g["total_canales"] = g["total_partes"]
        g["mas_de_una"] = g["total_medias"] > 1
        g["clientes"] = len(g["props"])
        enriquecer_codigo(g)
        del g["props"]
        data.append(g)

    data.sort(key=lambda x: (str(x.get("zona") or "").upper(), str(x.get("puesto") or "")))
    total_partes = sum(float(r.get("total_partes") or 0) for r in data)
    totales = {
        "mc1": sum(r.get("mc1", 0) or 0 for r in data),
        "mc2": sum(r.get("mc2", 0) or 0 for r in data),
        "total_partes": total_partes,
        "total_canales": total_partes,
        "clientes": len(data),
        "puestos": len(data),
    }
    return data, totales


def resumen_planilla_puntos(items: List[dict]):
    por_opl = {}
    for r in items:
        opl = r.get("opl") or apps_script_local.OPL_DEFAULT
        bucket = por_opl.setdefault(opl, {"opl": opl, "mc1": 0, "mc2": 0, "total_medias": 0})
        if r.get("id_tipo") == ID_MC1:
            bucket["mc1"] += 1
        elif r.get("id_tipo") == ID_MC2:
            bucket["mc2"] += 1
        bucket["total_medias"] += 1
    total_general = sum(b["total_medias"] for b in por_opl.values()) * 0.5
    lista = []
    for bucket in por_opl.values():
        partes = bucket["total_medias"] * 0.5
        bucket["total_partes"] = partes
        bucket["totalJuegos"] = partes  # alias estilo Vísceras (aquí = canales)
        bucket["totalCanales"] = partes
        pct = (partes / total_general * 100) if total_general > 0 else 0
        bucket["porcentaje"] = round(pct, 1)
        lista.append(bucket)
    lista.sort(key=lambda x: (-x["total_partes"], x["opl"]))
    return lista, round(total_general, 2)


def _sanear_nombre_hoja(nombre: str, usados: set) -> str:
    raw = re.sub(r'[\\/*?:\[\]]', "-", str(nombre or "OPL")).strip() or "OPL"
    base = raw[:31]
    candidato = base
    i = 2
    while candidato.upper() in usados:
        suf = f"_{i}"
        candidato = (base[: max(1, 31 - len(suf))] + suf)[:31]
        i += 1
    usados.add(candidato.upper())
    return candidato


def mapa_asignacion_dia(fecha: str) -> dict:
    """Código de media → {adicional, hora} según la hora de asignación en SIRT."""
    out = {}
    for f in obtener_asignadas_dia(fecha).get("filas") or []:
        cod = str(f.get("codigo") or "").strip()
        if cod:
            out[cod] = {"adicional": bool(f.get("adicional")), "hora": f.get("horaAsignacion") or ""}
    return out


def _info_asignacion(r: dict, asignacion: Optional[dict]) -> dict:
    if not asignacion:
        return {}
    for k in ("codigo_completo", "codigo_sufijo", "codigo"):
        cod = str(r.get(k) or "").strip()
        if cod and cod in asignacion:
            return asignacion[cod]
    return {}


def destino_sirt_completo(r: dict, turno=None) -> str:
    """Como lo muestra SIRT: '09309/Temp 1 Florida/CLL 200 # 19-14 LA PAZ /MxM/'."""
    suc = str(r.get("sucursal_origen") or r.get("puesto") or "").strip()
    dest = str(r.get("destino_real") or "").strip()
    dire = str(r.get("direccion_entrega") or r.get("direccion") or "").strip()
    trn = str(r.get("turno_ruta") or turno or "").strip()
    return f"{suc}/{dest}/{dire} /{trn}/"


def _fmt_canales(v: float) -> str:
    return f"{v:g}".replace(".", ",")


def _escribir_hoja_excel_opl(
    ws,
    opl: str,
    fecha: str,
    turno,
    filas: List[dict],
    asignacion: Optional[dict] = None,
    incluir_opl: bool = False,
    titulo_hoja: Optional[str] = None,
):
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    verde = PatternFill("solid", fgColor="259C39")
    verde_claro = PatternFill("solid", fgColor="E8F5E9")
    azul_adicional = PatternFill("solid", fgColor="CFE8FF")
    rojo_temprana = PatternFill("solid", fgColor="FDE2E2")
    gris_desp = PatternFill("solid", fgColor="E5E7EB")
    rojo = PatternFill("solid", fgColor="DC2626")
    blanco = Font(color="FFFFFF", bold=True, name="Calibri", size=11)
    titulo = Font(color="FFFFFF", bold=True, name="Calibri", size=16)
    normal = Font(name="Calibri", size=11)
    thin = Border(
        left=Side(style="thin", color="C8E6C9"),
        right=Side(style="thin", color="C8E6C9"),
        top=Side(style="thin", color="C8E6C9"),
        bottom=Side(style="thin", color="C8E6C9"),
    )

    columnas = []
    if incluir_opl:
        columnas.append(("OPL", 18, lambda r, a: r.get("opl") or ""))
    columnas += [
        ("Código", 22, lambda r, a: r.get("codigo") or ""),
        ("Propietario/Cliente", 36, lambda r, a: r.get("propietario") or ""),
        ("Zona / Destino", 22, lambda r, a: r.get("zona") or r.get("destino") or ""),
        ("Puesto", 12, lambda r, a: r.get("puesto") or ""),
        ("Cava", 16, lambda r, a: r.get("cava") or ""),
        ("Riel", 14, lambda r, a: r.get("riel") or ""),
        ("Destino SIRT", 60, lambda r, a: destino_sirt_completo(r, turno)),
        ("Temprana", 11, lambda r, a: marcador_destino_temp(r.get("destino_real"), r.get("opl") or opl)),
        ("Estado", 12, lambda r, a: r.get("estado") or _estado_pieza(r)),
        ("Descripción", 16, lambda r, a: r.get("descripcion") or r.get("sufijo") or tipo_canal_label(int(r.get("id_tipo") or 0))),
        ("Peso", 10, lambda r, a: r.get("peso") if r.get("peso") not in (None, "") else ""),
        ("Peso en pie", 12, lambda r, a: r.get("peso_pie") if r.get("peso_pie") not in (None, "") else ""),
        ("Sexo", 10, lambda r, a: r.get("sexo") or ""),
        ("Tipo", 12, lambda r, a: "Adicional" if a.get("adicional") else "Normal"),
        ("Hora asignación", 16, lambda r, a: a.get("hora") or ""),
    ]
    col_temprana = next(i for i, c in enumerate(columnas, 1) if c[0] == "Temprana")
    col_estado = next(i for i, c in enumerate(columnas, 1) if c[0] == "Estado")
    col_peso = next(i for i, c in enumerate(columnas, 1) if c[0] == "Peso")
    col_destino = next(i for i, c in enumerate(columnas, 1) if c[0] == "Destino SIRT")
    ncol = len(columnas)
    ultima = get_column_letter(ncol)

    ws.merge_cells(f"A1:{ultima}1")
    ws["A1"] = titulo_hoja or f"OPL {opl}"
    ws["A1"].font = titulo
    ws["A1"].fill = verde
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    for col in range(2, ncol + 1):
        ws.cell(1, col).fill = verde
    ws.row_dimensions[1].height = 28

    infos = [_info_asignacion(r, asignacion) for r in filas]
    tempranas = [bool(marcador_destino_temp(r.get("destino_real"), r.get("opl") or opl)) for r in filas]
    estados = [r.get("estado") or _estado_pieza(r) for r in filas]
    n_adi = sum(1 for a in infos if a.get("adicional"))
    n_temp = sum(tempranas)
    n_cava = sum(1 for e in estados if e == "En cava")
    n_desp = sum(1 for e in estados if e == "Despachado")
    n_tot = len(filas)
    can_cava = round(n_cava * 0.5, 2)
    can_desp = round(n_desp * 0.5, 2)
    can_tot = round(n_tot * 0.5, 2)
    pct = round((n_desp / n_tot) * 100) if n_tot else 0
    if n_cava > 0:
        pct = min(99, pct)
    elif n_tot > 0:
        pct = 100
    turno_txt = turno or "Todos"
    ws.merge_cells(f"A2:{ultima}2")
    ws["A2"] = (
        f"Foto del día (= progreso) · {fecha} · ref. turno {turno_txt}"
        f" · {n_tot} medias ({_fmt_canales(can_tot)} canales)"
        f" · En cava: {n_cava} medias / {_fmt_canales(can_cava)} c."
        f" · Despachado: {n_desp} medias / {_fmt_canales(can_desp)} c."
        f" · Progreso {pct}%"
        f" · TEMP1: {n_temp} · Adic.: {n_adi}"
        f" · Filtra Estado = «En cava» para pendientes"
        f" · Rojo=temprana · Azul=adicional · Gris=despachada"
    )
    ws["A2"].font = Font(name="Calibri", size=10, italic=True, color="374151")
    ws["A2"].alignment = Alignment(horizontal="center", wrap_text=True)
    ws.row_dimensions[2].height = 28


    for i, (h, ancho, _) in enumerate(columnas, 1):
        cell = ws.cell(3, i, h)
        cell.font = blanco
        cell.fill = verde
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = thin
        ws.column_dimensions[get_column_letter(i)].width = ancho

    for idx, (r, a, temp, est) in enumerate(zip(filas, infos, tempranas, estados), 4):
        if est == "Despachado":
            fill = gris_desp
        elif temp:
            fill = rojo_temprana
        elif a.get("adicional"):
            fill = azul_adicional
        else:
            fill = verde_claro if idx % 2 == 0 else None
        for col, (_, _, fn) in enumerate(columnas, 1):
            cell = ws.cell(idx, col, fn(r, a))
            cell.font = normal
            cell.border = thin
            if fill:
                cell.fill = fill
        ws.cell(idx, col_destino).alignment = Alignment(wrap_text=True, vertical="center")
        ws.cell(idx, col_estado).alignment = Alignment(horizontal="center")
        ws.cell(idx, col_peso).alignment = Alignment(horizontal="center")
        if temp and est != "Despachado":
            c = ws.cell(idx, col_temprana)
            c.fill = rojo
            c.font = blanco
            c.alignment = Alignment(horizontal="center")

    ws.freeze_panes = "A4"
    ws.auto_filter.ref = f"A3:{ultima}{max(3, 3 + len(filas))}"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = "1:3"


def construir_excel_opl(opl: str, fecha: str, turno, filas: List[dict]) -> BytesIO:
    try:
        from openpyxl import Workbook
    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="Falta openpyxl. En el servidor ejecuta: pip install openpyxl",
        )

    wb = Workbook()
    ws = wb.active
    ws.title = _sanear_nombre_hoja(opl or "OPL", set())
    _escribir_hoja_excel_opl(ws, opl, fecha, turno, filas, asignacion=mapa_asignacion_dia(fecha))
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def construir_excel_particulares(fecha: str, turno, por_opl: dict) -> BytesIO:
    """
    Un Excel con una hoja por OPL particular (foto del día: en cava + despachadas).
    Con 2 o más OPLs se agrega primero la hoja GENERAL con todos, ordenada por OPL.
    Columna Estado = En cava | Despachado. Las adicionales van en azul claro.
    """
    try:
        from openpyxl import Workbook
    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="Falta openpyxl. En el servidor ejecuta: pip install openpyxl",
        )

    asignacion = mapa_asignacion_dia(fecha)
    wb = Workbook()
    usados = set()
    primero = True

    if len(por_opl) >= 2:
        general = []
        for opl, filas in por_opl.items():
            for r in filas:
                item = dict(r)
                item["opl"] = item.get("opl") or opl
                general.append(item)
        general.sort(key=lambda x: (
            str(x.get("opl") or "").upper(),
            str(x.get("zona") or "").upper(),
            str(x.get("puesto") or ""),
            str(x.get("codigo") or ""),
        ))
        ws = wb.active
        ws.title = _sanear_nombre_hoja("GENERAL", usados)
        _escribir_hoja_excel_opl(
            ws, "GENERAL", fecha, turno, general,
            asignacion=asignacion, incluir_opl=True, titulo_hoja="GENERAL · Todos los OPL",
        )
        primero = False

    for opl, filas in por_opl.items():
        titulo = _sanear_nombre_hoja(opl, usados)
        if primero:
            ws = wb.active
            ws.title = titulo
            primero = False
        else:
            ws = wb.create_sheet(titulo)
        _escribir_hoja_excel_opl(ws, opl, fecha, turno, filas, asignacion=asignacion)

    if primero:
        # Sin datos: hoja vacía informativa
        ws = wb.active
        ws.title = "Sin pendientes"
        _escribir_hoja_excel_opl(ws, "PARTICULARES", fecha, turno, [], asignacion=asignacion)

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


# ═══════════════════════════════════════════════════════
# PING
# ═══════════════════════════════════════════════════════
@app.get("/api/ping")
def ping():
    try:
        rows = query("SELECT current_database() AS db, now() AS ts")
        return {"ok": True, "db": rows[0]["db"], "ts": str(rows[0]["ts"])}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ═══════════════════════════════════════════════════════
# TIPOS DE CANAL — detección automática de IDs reales
# ═══════════════════════════════════════════════════════
@app.get("/api/diagnostico")
def get_diagnostico():
    """Diagnóstico ultraligero: muestra los últimos 5 registros de medias canales."""
    sql_sample = """
        SELECT id, id_producto, id_tipo_parte_producto, con_destino
        FROM trazabilidad_proceso.parte_producto
        WHERE id_tipo_parte_producto IN (4,5)
        LIMIT 5
    """
    return {
        "muestra_registros": serializable(safe_query(sql_sample, label="diag.sample")),
        "ids_buscados": [4, 5],
        "nombres": ["Media Canal 1", "Media Canal 2 Cola"],
    }


@app.get("/api/tipos_canal")
def get_tipos_canal():
    """Devuelve TODOS los tipos de parte_producto para identificar cuáles son canales."""
    sql = """
        SELECT id, nombre, abreviatura
        FROM trazabilidad_proceso.tipo_parte_producto
        ORDER BY id
    """
    rows = safe_query(sql, label="tipos_canal")
    return {"tipos": serializable(rows)}


# ═══════════════════════════════════════════════════════
# INVENTARIO × CAVAS — ocupación (solo lectura)
# Capacidad fija (SIRT no la trae). Stock = movimiento abierto.
# ═══════════════════════════════════════════════════════
# Capacidades operativas Inventario × Cavas (planilla Participación por cava).
# Fórmulas (sin usar Cuartos de Canal):
#   Canales en inventario = Medias / 2
#   Participación fila    = Canales / Capacidad
#   Total canales         = suma de todas las cavas (incluye Pre-refri y Cava 7)
#   Total capacidad       = suma sin Pre-refri ni Cava 7
#   Total participación   = Total canales / Total capacidad
#   Disponibilidad        = Total capacidad − Total canales
#   % libre               = Disponibilidad / Total capacidad
CAVA_CAPACIDADES = [
    ("Cava de Pre-refrigeración", 200),
    ("Cava 1", 160),
    ("Cava 2", 160),
    ("Cava 3", 160),
    ("Cava 4", 144),
    ("Cava 5", 160),
    ("Cava 6A", 80),
    ("Cava 6B", 80),
    ("Cava 7", 144),
    ("Cava 8", 80),
    ("Cava 9", 90),
    ("Cava 10", 75),
]
CAVAS_EXCLUIDAS_TOTAL_CAP = frozenset({"PRE_REFRI", "CAVA_7"})


def _norm_cava_nombre(nombre: str) -> str:
    txt = (nombre or "").strip().upper()
    # Unifica acentos / variantes de escritura de Pre-refrigeración.
    repl = (
        ("Á", "A"), ("É", "E"), ("Í", "I"), ("Ó", "O"), ("Ú", "U"), ("Ü", "U"), ("Ñ", "N"),
    )
    for a, b in repl:
        txt = txt.replace(a, b)
    txt = re.sub(r"\s+", " ", txt)
    return txt


def _clave_cava_inventario(nombre: str) -> Optional[str]:
    """Clave estable para emparejar SIRT ↔ capacidades (evita Cava 1 ⊂ Cava 10)."""
    key = _norm_cava_nombre(nombre)
    if not key:
        return None
    if "PRE-REFRIGERACION" in key or "PREREFRIGERACION" in key or "PRE REFRIGERACION" in key:
        return "PRE_REFRI"
    m = re.search(r"\bCAVA\s*(\d+)\s*([A-Z])?\b", key)
    if m:
        return f"CAVA_{m.group(1)}{(m.group(2) or '').upper()}"
    return None


def _pct_inventario_cava(numer, denom):
    if not denom:
        return 0.0
    return round((float(numer) / float(denom)) * 100, 1)


def _parse_momento_inventario(momento: Optional[str] = None, hace_horas: Optional[str] = None):
    """
    Devuelve (dt_momento, es_ahora).
    Acepta ISO (YYYY-MM-DDTHH:MM[:SS]) o hace_horas (1, 2, 4…).
    """
    ahora = datetime.now().replace(microsecond=0)
    if hace_horas not in (None, ""):
        try:
            h = float(str(hace_horas).replace(",", "."))
        except ValueError:
            raise HTTPException(status_code=400, detail="hace_horas inválido")
        if h < 0:
            raise HTTPException(status_code=400, detail="hace_horas no puede ser negativo")
        if h == 0:
            return ahora, True
        return ahora - timedelta(hours=h), False
    raw = (momento or "").strip()
    if not raw:
        return ahora, True
    raw = raw.replace("Z", "").replace("z", "").strip()
    if "T" not in raw and " " in raw:
        raw = raw.replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(raw)
        # Si el usuario eligió momento explícito, siempre reconstruir (no forzar "ahora").
        return dt.replace(microsecond=0), False
    except ValueError:
        raise HTTPException(status_code=400, detail="momento inválido (use YYYY-MM-DDTHH:MM)")


def _stock_inventario_cavas_ahora() -> dict:
    rows = safe_query(
        """
        SELECT
            c.id AS id_cava,
            c.nombre AS cava,
            c.orden AS cava_orden,
            COUNT(*) FILTER (WHERE pp.id_tipo_parte_producto = 4)::int AS mc1,
            COUNT(*) FILTER (WHERE pp.id_tipo_parte_producto = 5)::int AS mc2,
            COUNT(*)::int AS medias
        FROM trazabilidad_proceso.parte_producto_cava_riel ppcr
        JOIN trazabilidad_proceso.parte_producto pp
          ON pp.id = ppcr.id_parte_producto
         AND pp.id_producto::text = ppcr.id_producto::text
        JOIN trazabilidad_proceso.cava c
          ON c.id = ppcr.id_cava
        WHERE ppcr.fecha_salida IS NULL
          AND pp.id_tipo_parte_producto IN %s
        GROUP BY c.id, c.nombre, c.orden
        ORDER BY c.orden NULLS LAST, c.nombre
        """,
        (IDS_CANAL,),
        "inventario_cavas",
    )
    return _agregar_stock_por_clave(rows)


def _stock_inventario_cavas_en(momento: datetime) -> dict:
    """Reconstruye ocupación a un instante: ingreso ≤ T y (sin salida o salida > T)."""
    ts = momento.strftime("%Y-%m-%d %H:%M:%S")
    rows = safe_query(
        """
        SELECT
            c.id AS id_cava,
            c.nombre AS cava,
            c.orden AS cava_orden,
            COUNT(*) FILTER (WHERE pp.id_tipo_parte_producto = 4)::int AS mc1,
            COUNT(*) FILTER (WHERE pp.id_tipo_parte_producto = 5)::int AS mc2,
            COUNT(*)::int AS medias
        FROM trazabilidad_proceso.parte_producto_cava_riel ppcr
        JOIN trazabilidad_proceso.parte_producto pp
          ON pp.id = ppcr.id_parte_producto
         AND pp.id_producto::text = ppcr.id_producto::text
        JOIN trazabilidad_proceso.cava c
          ON c.id = ppcr.id_cava
        WHERE pp.id_tipo_parte_producto IN %s
          AND ppcr.fecha_ingreso IS NOT NULL
          AND ppcr.fecha_ingreso <= %s::timestamp
          AND (ppcr.fecha_salida IS NULL OR ppcr.fecha_salida > %s::timestamp)
        GROUP BY c.id, c.nombre, c.orden
        ORDER BY c.orden NULLS LAST, c.nombre
        """,
        (IDS_CANAL, ts, ts),
        "inventario_cavas_hist",
    )
    return _agregar_stock_por_clave(rows)


def _agregar_stock_por_clave(rows) -> dict:
    stock_por_clave = {}
    for r in rows or []:
        nom = (r.get("cava") or "").strip()
        clave = _clave_cava_inventario(nom)
        if not clave:
            continue
        prev = stock_por_clave.get(clave)
        entry = {
            "cava": nom,
            "mc1": int(r.get("mc1") or 0),
            "mc2": int(r.get("mc2") or 0),
            "medias": int(r.get("medias") or 0),
            "orden": r.get("cava_orden"),
        }
        if prev:
            entry["mc1"] += prev["mc1"]
            entry["mc2"] += prev["mc2"]
            entry["medias"] += prev["medias"]
        stock_por_clave[clave] = entry
    return stock_por_clave


def _armar_payload_inventario_cavas(
    stock_por_clave: dict,
    momento: datetime,
    es_ahora: bool,
) -> dict:
    filas = []
    tot_cap = 0
    tot_medias = 0  # todas las cavas (planilla: inventario total incluye Pre-refri y Cava 7)
    for nom_cfg, capacidad in CAVA_CAPACIDADES:
        clave = _clave_cava_inventario(nom_cfg)
        st = stock_por_clave.get(clave or "") or {}
        medias = int(st.get("medias") or 0)
        canales = medias / 2.0
        cap = int(capacidad)
        pct = _pct_inventario_cava(canales, cap)
        cuenta_en_total = clave not in CAVAS_EXCLUIDAS_TOTAL_CAP
        tot_medias += medias
        if cuenta_en_total:
            tot_cap += cap
        filas.append({
            "cava": st.get("cava") or nom_cfg,
            "capacidad": cap,
            "medias": medias,
            "mc1": int(st.get("mc1") or 0),
            "mc2": int(st.get("mc2") or 0),
            "canales": canales if canales != int(canales) else int(canales),
            "participacion_pct": pct,
            "cuenta_en_total": cuenta_en_total,
        })

    # Planilla: Participación = Inventario(todas) / Capacidad(total sin Pre-refri ni C7)
    #           Disponibilidad = Capacidad − Inventario(todas)
    tot_canales = tot_medias / 2.0
    tot_pct = _pct_inventario_cava(tot_canales, tot_cap)
    disponibilidad = tot_cap - tot_canales
    libre_pct = _pct_inventario_cava(disponibilidad, tot_cap)
    momento_iso = momento.isoformat(timespec="seconds")
    return {
        "success": True,
        "solo_lectura": True,
        "es_ahora": es_ahora,
        "momento": momento_iso,
        "origen": "ahora" if es_ahora else "reconstruido",
        "generado_en": datetime.now().isoformat(timespec="seconds"),
        "filas": filas,
        "totales": {
            "capacidad": tot_cap,
            "medias": tot_medias,
            "canales": tot_canales if tot_canales != int(tot_canales) else int(tot_canales),
            "participacion_pct": tot_pct,
            "disponibilidad_canales": (
                disponibilidad if disponibilidad != int(disponibilidad) else int(disponibilidad)
            ),
            "disponibilidad_pct": libre_pct,
        },
    }


@app.get("/api/inventario_cavas")
def get_inventario_cavas(
    refresh: Optional[str] = None,
    momento: Optional[str] = None,
    hace_horas: Optional[str] = None,
    guardar: Optional[str] = None,
):
    """
    Ocupación por cava (solo lectura).
    - Sin momento: foto actual (movimiento abierto).
    - Con momento / hace_horas: reconstrucción SIRT a ese instante.
    - guardar=1 en foto actual: persiste snapshot en gestor_canales.
    """
    dt_momento, es_ahora = _parse_momento_inventario(momento, hace_horas)
    momento_iso = dt_momento.isoformat(timespec="seconds")
    ck = ("inventario_cavas", "v7_formulas_planilla", momento_iso if not es_ahora else "ahora")
    if not es_refresh(refresh) and not es_refresh(guardar):
        hit = cache_get(ck)
        if hit is not None:
            return hit

    if es_ahora:
        stock = _stock_inventario_cavas_ahora()
    else:
        stock = _stock_inventario_cavas_en(dt_momento)
    payload = _armar_payload_inventario_cavas(stock, dt_momento, es_ahora)

    # Guardar historial propio (gestor_canales): al actualizar "ahora" o si piden guardar
    snap_info = None
    debe_guardar = es_ahora and (es_refresh(refresh) or es_refresh(guardar))
    if debe_guardar:
        try:
            snap_info = apps_script_local.saveInventarioCavasSnapshot(
                momento_iso,
                {"filas": payload["filas"], "totales": payload["totales"]},
                origen="ahora",
                min_minutes=0 if es_refresh(guardar) else 10,
            )
        except Exception as e:
            print(f"[WARN] inventario_cavas snapshot: {e}")
            snap_info = {"error": str(e)}
    payload["historial"] = snap_info

    cache_set(ck, payload)
    return payload


@app.get("/api/inventario_cavas/historial")
def get_inventario_cavas_historial(limit: int = 50):
    """Lista snapshots guardados en gestor_canales."""
    return apps_script_local.listInventarioCavasSnapshots(limit=limit)


@app.get("/api/inventario_cavas/historial/{snap_id}")
def get_inventario_cavas_historial_item(snap_id: int):
    """Recupera un snapshot guardado (no recalcula SIRT)."""
    row = apps_script_local.getInventarioCavasSnapshot(snap_id)
    if not row.get("success"):
        raise HTTPException(status_code=404, detail=row.get("message") or "No encontrado")
    data = row.get("payload") or {}
    return {
        "success": True,
        "solo_lectura": True,
        "es_ahora": False,
        "origen": "historial",
        "momento": row.get("momento"),
        "guardado_en": row.get("guardado_en"),
        "snapshot_id": row.get("id"),
        "generado_en": datetime.now().isoformat(timespec="seconds"),
        "filas": data.get("filas") or [],
        "totales": data.get("totales") or {},
    }


@app.post("/api/inventario_cavas/guardar")
def post_inventario_cavas_guardar():
    """Fuerza foto actual + guardado en historial gestor_canales."""
    return get_inventario_cavas(refresh="1", guardar="1")


# ═══════════════════════════════════════════════════════
# CAVAS — canales en cava a una fecha dada
# ═══════════════════════════════════════════════════════
@app.get("/api/cavas")
def get_cavas(
    fecha: Optional[str] = None,
    turno: Optional[str] = None,
    refresh: Optional[str] = None,
):
    fecha_filtro = fecha or date.today().isoformat()
    turno = resolver_turno(fecha_filtro, turno)
    if es_refresh(refresh):
        cache_invalidate_fecha(fecha_filtro)
    ck = ("cavas", fecha_filtro, turno, "v1")
    hit = cache_get(ck)
    if hit is not None:
        return hit
    turno_filtro = None  # turno se aplica en logística (despachos/planilla); cavas = stock en cava
    sql = """
        SELECT
            pp.id                               AS id_parte_producto,
            pp.id_producto                      AS codigo,
            tpp.id                              AS id_tipo,
            tpp.nombre                          AS descripcion,
            tpp.abreviatura                     AS abrev_tipo,
            pp.identificacion                   AS identificacion,
            pp.con_destino                      AS destino,
            pp.observaciones                    AS observaciones,
            pp.reetiquetado,
            c.nombre                            AS cava,
            c.orden                             AS cava_orden,
            r.nombre                            AS riel,
            ppcr.fecha_ingreso                  AS fecha_ingreso_cava,
            ppcr.fecha_salida                   AS fecha_salida_cava,
            ppcr.numero_informacion_ingreso     AS numero_ingreso,
            p.peso_animal_pie                   AS peso_pie_kg,
            e3.nombre                           AS propietario,
            s.nombre                            AS sucursal_origen,
            de.nombre                           AS destino_real
        FROM trazabilidad_proceso.parte_producto pp
        JOIN trazabilidad_proceso.tipo_parte_producto tpp
            ON tpp.id = pp.id_tipo_parte_producto
        JOIN trazabilidad_proceso.parte_producto_cava_riel ppcr
            ON ppcr.id_parte_producto = pp.id
           AND ppcr.id_producto::text = pp.id_producto::text
        LEFT JOIN trazabilidad_proceso.cava c
            ON c.id = ppcr.id_cava
        LEFT JOIN trazabilidad_proceso.riel r
            ON r.id = ppcr.id_riel
        LEFT JOIN trazabilidad_proceso.producto p
            ON p.id::text = pp.id_producto::text
        LEFT JOIN trazabilidad_proceso.producto_empresa pe
            ON pe.id_producto::text = p.id::text AND pe.activo = true
        LEFT JOIN organizaciones.empresa e3
            ON e3.id = pe.id_empresa
        LEFT JOIN trazabilidad_proceso.parte_producto_empresa ppe
            ON ppe.id_producto::text = pp.id_producto::text AND ppe.id_parte_producto = pp.id
        LEFT JOIN trazabilidad_proceso.parte_producto_empresa_local ppel
            ON ppel.id_parte_producto_empresa = ppe.id
        LEFT JOIN organizaciones.sucursal s
            ON s.id = ppel.id_local
        LEFT JOIN trazabilidad_proceso.destino de
            ON de.id = s.id_destino
        WHERE
            pp.id_tipo_parte_producto IN %s
            AND ppcr.fecha_salida IS NULL
            AND ppcr.fecha_ingreso < (%s::date + INTERVAL '1 day')
            AND """ + sql_filtro_turno() + """
        ORDER BY
            c.orden NULLS LAST,
            r.nombre,
            pp.id_producto
    """
    rows = safe_query(sql, (IDS_CANAL, fecha_filtro, turno_filtro, turno_filtro), "cavas")
    data = serializable(rows)
    for r in data:
        enriquecer_codigo(r)
    payload = {"fecha": fecha_filtro, "turno": turno, "total": len(data), "data": data}
    cache_set(ck, payload)
    return payload


# ═══════════════════════════════════════════════════════
# DASHBOARD — resumen ejecutivo de canales en cava
# ═══════════════════════════════════════════════════════
@app.get("/api/dashboard")
def get_dashboard(
    fecha: Optional[str] = None,
    turno: Optional[str] = None,
    refresh: Optional[str] = None,
):
    fecha_filtro = fecha or date.today().isoformat()
    turno = resolver_turno(fecha_filtro, turno)
    if es_refresh(refresh):
        cache_invalidate_fecha(fecha_filtro)
    ck = ("dashboard", fecha_filtro, turno, "prog_v1")
    hit = cache_get(ck)
    if hit is not None:
        return hit
    sql_totales = f"""
        SELECT
            COUNT(*) FILTER (WHERE pp.id_tipo_parte_producto = %s) AS mc1,
            COUNT(*) FILTER (WHERE pp.id_tipo_parte_producto = %s) AS mc2,
            COUNT(*) AS total_partes,
            COUNT(DISTINCT SPLIT_PART(pp.id_producto, '-', 1)||'-'||SPLIT_PART(pp.id_producto, '-', 2)) AS animales
        FROM trazabilidad_proceso.parte_producto pp
        {SQL_PPCR_JOIN}
        WHERE pp.id_tipo_parte_producto IN %s
          AND ppcr.fecha_salida IS NULL
          {SQL_EXISTS_PROGRAMADO}
    """
    sql_cavas = f"""
        SELECT c.nombre AS cava,
               COUNT(*) FILTER (WHERE pp.id_tipo_parte_producto = %s) AS mc1,
               COUNT(*) FILTER (WHERE pp.id_tipo_parte_producto = %s) AS mc2,
               COUNT(*) AS total
        FROM trazabilidad_proceso.parte_producto pp
        {SQL_PPCR_JOIN}
        JOIN trazabilidad_proceso.cava c ON c.id = ppcr.id_cava
        WHERE pp.id_tipo_parte_producto IN %s
          AND ppcr.fecha_salida IS NULL
          {SQL_EXISTS_PROGRAMADO}
        GROUP BY c.id, c.nombre, c.orden ORDER BY c.orden NULLS LAST
    """
    sql_destinos = f"""
        SELECT COALESCE(NULLIF(TRIM(de.nombre), ''), NULLIF(TRIM(s.nombre), ''), 'Sin zona') AS destino,
               COUNT(*) AS total
        FROM trazabilidad_proceso.parte_producto pp
        {SQL_PPCR_JOIN}
        JOIN trazabilidad_proceso.parte_producto_empresa ppe
            ON ppe.id_producto::text = pp.id_producto::text AND ppe.id_parte_producto = pp.id
        JOIN trazabilidad_proceso.parte_producto_empresa_local ppel
            ON ppel.id_parte_producto_empresa = ppe.id
           AND ppel.fecha_programacion_despacho::date = %s::date
        LEFT JOIN organizaciones.sucursal s ON s.id = ppel.id_local
        LEFT JOIN trazabilidad_proceso.destino de ON de.id = s.id_destino
        WHERE pp.id_tipo_parte_producto IN %s
          AND ppcr.fecha_salida IS NULL
        GROUP BY 1 ORDER BY total DESC LIMIT 10
    """

    results = safe_query_many([
        ("totales", sql_totales, (ID_MC1, ID_MC2, IDS_CANAL, fecha_filtro), "dashboard.totales"),
        ("cavas",   sql_cavas,   (ID_MC1, ID_MC2, IDS_CANAL, fecha_filtro), "dashboard.cavas"),
        ("destinos",sql_destinos,(fecha_filtro, IDS_CANAL),                 "dashboard.destinos"),
    ])
    t  = results.get("totales", [{}])
    cv = results.get("cavas", [])
    ds = results.get("destinos", [])

    tot = t[0] if t else {}
    mc1 = int(tot.get("mc1") or 0)
    mc2 = int(tot.get("mc2") or 0)
    # Un animal completo = MC1 + MC2 → cada media vale 0.5 canales
    canales_completas = (mc1 + mc2) / 2

    payload = {
        "fecha":             fecha_filtro,
        "turno":             turno or "Todos",
        "mc1":               mc1,
        "mc2":               mc2,
        "total_partes":      int(tot.get("total_partes") or 0),
        "animales_distintos":int(tot.get("animales") or 0),
        "canales_completas": canales_completas,
        "cavas":             serializable(cv),
        "top_destinos":      serializable(ds),
    }
    cache_set(ck, payload)
    return payload


# ═══════════════════════════════════════════════════════
# DESPACHOS — agrupado por puesto/zona (como Gestor Vísceras)
# Ruta: 09404/Floridablanca/.../JxV/  → puesto 9404, zona Floridablanca
# ═══════════════════════════════════════════════════════
@app.get("/api/despachos")
def get_despachos(
    fecha: Optional[str] = None,
    turno: Optional[str] = None,
    refresh: Optional[str] = None,
):
    fecha_filtro = fecha or date.today().isoformat()
    turno = resolver_turno(fecha_filtro, turno)
    if es_refresh(refresh):
        cache_invalidate_fecha(fecha_filtro)
    ck = ("despachos", fecha_filtro, turno, "prog_v1")
    hit = cache_get(ck)
    if hit is not None:
        return hit

    piezas = obtener_piezas_programadas(fecha_filtro, turno)
    data, totales = agrupar_despachos_por_puesto(piezas)
    payload = {"fecha": fecha_filtro, "turno": turno, "totales": totales, "data": data}
    cache_set(ck, payload)
    return payload


# ═══════════════════════════════════════════════════════
# DETALLE DESPACHO — por puesto/zona (clave) o propietario
# ═══════════════════════════════════════════════════════
@app.get("/api/despachos/detalle")
def get_despacho_detalle(
    propietario: Optional[str] = None,
    destino: Optional[str] = None,
    puesto: Optional[str] = None,
    zona: Optional[str] = None,
    clave: Optional[str] = None,
    fecha: Optional[str] = None,
    turno: Optional[str] = None,
    refresh: Optional[str] = None,
):
    fecha_filtro = fecha or date.today().isoformat()
    turno = resolver_turno(fecha_filtro, turno)
    if es_refresh(refresh):
        cache_invalidate_fecha(fecha_filtro)
    data = obtener_piezas_programadas(fecha_filtro, turno)

    clave_q = (clave or "").strip()
    puesto_q = formatear_codigo_sucursal(puesto or "")
    zona_q = (zona or destino or "").strip().upper()
    prop_q = (propietario or "").strip()

    filtradas = []
    for r in data:
        if clave_q and r.get("clave") != clave_q:
            continue
        if puesto_q and formatear_codigo_sucursal(r.get("puesto")) != puesto_q:
            continue
        if zona_q and str(r.get("zona") or "").strip().upper() != zona_q:
            continue
        if prop_q and not clave_q and not puesto_q and str(r.get("propietario") or "").strip() != prop_q:
            continue
        item = dict(r)
        enriquecer_codigo(item)
        item["destino"] = item.get("zona") or item.get("ruta") or ""
        item["total_partes"] = 0.5
        filtradas.append(item)

    etiqueta = filtradas[0]["etiqueta"] if filtradas else (clave_q or prop_q or zona_q or "—")
    return {
        "fecha": fecha_filtro,
        "turno": turno,
        "propietario": prop_q or (filtradas[0].get("propietario") if filtradas else ""),
        "puesto": puesto_q or (filtradas[0].get("puesto") if filtradas else ""),
        "zona": zona_q or (filtradas[0].get("zona") if filtradas else ""),
        "destino": etiqueta,
        "total": len(filtradas),
        "data": filtradas,
    }


# ═══════════════════════════════════════════════════════
# OPL — canales por operador logístico
# Cada canal vale 0.5 (MC1 o MC2 = 0.5; par completo = 1.0)
# ═══════════════════════════════════════════════════════
@app.get("/api/opl")
def get_opl(fecha: Optional[str] = None, turno: Optional[str] = None):
    fecha_filtro = fecha or date.today().isoformat()
    turno = resolver_turno(fecha_filtro, turno)
    sql = f"""
        SELECT
            e3.nombre                           AS propietario,
            COALESCE(NULLIF(TRIM(de.nombre), ''), NULLIF(TRIM(s.nombre), ''), 'Sin zona') AS destino,
            COUNT(*) FILTER (WHERE pp.id_tipo_parte_producto = %s) AS mc1,
            COUNT(*) FILTER (WHERE pp.id_tipo_parte_producto = %s) AS mc2,
            COUNT(*) AS total_partes,
            COUNT(*) * 0.5                  AS total_canales
        FROM trazabilidad_proceso.parte_producto pp
        {SQL_PPCR_JOIN}
        LEFT JOIN trazabilidad_proceso.producto_empresa pe ON pe.id_producto::text = pp.id_producto::text AND pe.activo = true
        LEFT JOIN organizaciones.empresa e3 ON e3.id = pe.id_empresa
        JOIN trazabilidad_proceso.parte_producto_empresa ppe
            ON ppe.id_producto::text = pp.id_producto::text AND ppe.id_parte_producto = pp.id
        JOIN trazabilidad_proceso.parte_producto_empresa_local ppel
            ON ppel.id_parte_producto_empresa = ppe.id
           AND ppel.fecha_programacion_despacho::date = %s::date
        LEFT JOIN organizaciones.sucursal s ON s.id = ppel.id_local
        LEFT JOIN trazabilidad_proceso.destino de ON de.id = s.id_destino
        WHERE pp.id_tipo_parte_producto IN %s
          AND ppcr.fecha_salida IS NULL
        GROUP BY e3.nombre, 2
        ORDER BY e3.nombre NULLS LAST, 2
    """
    rows = safe_query(sql, (ID_MC1, ID_MC2, fecha_filtro, IDS_CANAL), "opl")
    data = serializable(rows)
    # Agrupar por propietario
    opls = {}
    for r in data:
        prop = r.get("propietario") or "SIN PROPIETARIO"
        if prop not in opls:
            opls[prop] = {"propietario": prop, "mc1": 0, "mc2": 0, "total_partes": 0, "total_canales": 0.0, "destinos": []}
        opls[prop]["mc1"]          += int(r.get("mc1") or 0)
        opls[prop]["mc2"]          += int(r.get("mc2") or 0)
        opls[prop]["total_partes"] += int(r.get("total_partes") or 0)
        opls[prop]["total_canales"] = opls[prop]["mc1"] * 0.5 + opls[prop]["mc2"] * 0.5
        if r.get("destino"):
            opls[prop]["destinos"].append(r["destino"])
    lista = sorted(opls.values(), key=lambda x: x["total_canales"], reverse=True)
    return {"fecha": fecha_filtro, "turno": turno, "total_opls": len(lista), "data": lista}


# ═══════════════════════════════════════════════════════
# OPL DETALLE — lista completa de canales para un propietario
# Columnas: código con sufijo, cliente/propietario, cava, riel, fecha salida
# ═══════════════════════════════════════════════════════
@app.get("/api/opl/detalle")
def get_opl_detalle(propietario: str, fecha: Optional[str] = None):
    fecha_filtro = fecha or date.today().isoformat()
    sql = f"""
        SELECT DISTINCT ON (pp.id_producto, pp.id)
            pp.id_producto                          AS codigo,
            tpp.id                                  AS id_tipo,
            tpp.nombre                              AS descripcion,
            pp.con_destino                          AS destino,
            pp.observaciones,
            e3.nombre                               AS propietario,
            c.nombre                                AS cava,
            r.nombre                                AS riel,
            ppcr.fecha_ingreso                      AS fecha_ingreso,
            ppcr.fecha_salida                       AS fecha_salida,
            EXTRACT(EPOCH FROM (NOW() - ppcr.fecha_ingreso))/3600 AS horas_en_cava
        FROM trazabilidad_proceso.parte_producto pp
        JOIN trazabilidad_proceso.tipo_parte_producto tpp ON tpp.id = pp.id_tipo_parte_producto
        {SQL_PPCR_JOIN}
        LEFT JOIN trazabilidad_proceso.cava c ON c.id = ppcr.id_cava
        LEFT JOIN trazabilidad_proceso.riel r ON r.id = ppcr.id_riel
        LEFT JOIN trazabilidad_proceso.producto_empresa pe ON pe.id_producto::text = pp.id_producto::text AND pe.activo = true
        LEFT JOIN organizaciones.empresa e3 ON e3.id = pe.id_empresa
        WHERE pp.id_tipo_parte_producto IN %s
          AND ppcr.fecha_salida IS NULL
          AND e3.nombre = %s
          {SQL_EXISTS_PROGRAMADO}
        ORDER BY pp.id_producto, pp.id, c.orden NULLS LAST, r.nombre
    """
    rows = safe_query(sql, (IDS_CANAL, propietario, fecha_filtro), "opl_detalle")
    data = serializable(rows)
    for r in data:
        enriquecer_codigo(r)
        r["horas_en_cava"] = round(float(r.get("horas_en_cava") or 0), 1)
    mc1 = sum(1 for r in data if r.get("id_tipo") == ID_MC1)
    mc2 = sum(1 for r in data if r.get("id_tipo") == ID_MC2)
    return {
        "fecha": fecha_filtro,
        "propietario": propietario,
        "mc1": mc1, "mc2": mc2,
        "total_partes": len(data),
        "total_canales": (mc1 + mc2) * 0.5,
        "data": data
    }


# ═══════════════════════════════════════════════════════
# SALIDAS — canales despachadas (pistoleadas) en el rango
# ═══════════════════════════════════════════════════════
@app.get("/api/salidas")
def get_salidas(fecha: Optional[str] = None, dias: int = 1, turno: Optional[str] = None):
    fecha_fin = fecha or date.today().isoformat()
    turno = resolver_turno(fecha_fin, turno)
    turno_filtro = None  # turno se aplica en logística (despachos/planilla); cavas = stock en cava
    sql = """
        SELECT
            pp.id_producto          AS codigo,
            tpp.id                  AS id_tipo,
            tpp.nombre              AS descripcion,
            pp.con_destino          AS destino,
            pp.observaciones,
            e3.nombre               AS propietario,
            c.nombre                AS cava,
            r.nombre                AS riel,
            ppcr.fecha_ingreso      AS ingreso_cava,
            ppcr.fecha_salida       AS fecha_salida,
            EXTRACT(EPOCH FROM (ppcr.fecha_salida - ppcr.fecha_ingreso))/3600 AS horas_en_cava
        FROM trazabilidad_proceso.parte_producto pp
        JOIN trazabilidad_proceso.tipo_parte_producto tpp ON tpp.id = pp.id_tipo_parte_producto
        JOIN trazabilidad_proceso.parte_producto_cava_riel ppcr ON ppcr.id_parte_producto = pp.id AND ppcr.id_producto = pp.id_producto
        LEFT JOIN trazabilidad_proceso.cava c ON c.id = ppcr.id_cava
        LEFT JOIN trazabilidad_proceso.riel r ON r.id = ppcr.id_riel
        LEFT JOIN trazabilidad_proceso.producto p ON p.id::text = pp.id_producto::text
        LEFT JOIN trazabilidad_proceso.producto_empresa pe ON pe.id_producto::text = p.id::text AND pe.activo = true
        LEFT JOIN organizaciones.empresa e3 ON e3.id = pe.id_empresa
        LEFT JOIN trazabilidad_proceso.parte_producto_empresa ppe ON ppe.id_producto::text = pp.id_producto::text AND ppe.id_parte_producto = pp.id
        LEFT JOIN trazabilidad_proceso.parte_producto_empresa_local ppel ON ppel.id_parte_producto_empresa = ppe.id
        WHERE pp.id_tipo_parte_producto IN %s
          AND ppcr.fecha_salida IS NOT NULL
          AND ppcr.fecha_salida >= (%s::date - (%s * INTERVAL '1 day'))
          AND ppcr.fecha_salida < (%s::date + INTERVAL '1 day')
          AND """ + sql_filtro_turno() + """
        ORDER BY ppcr.fecha_salida DESC, pp.id_producto
    """
    rows = safe_query(sql, (IDS_CANAL, fecha_fin, dias, fecha_fin, turno_filtro, turno_filtro), "salidas")
    data = serializable(rows)
    for r in data:
        enriquecer_codigo(r)
        r["horas_en_cava"] = round(float(r.get("horas_en_cava") or 0), 1)
    mc1 = sum(1 for r in data if r.get("id_tipo") == ID_MC1)
    mc2 = sum(1 for r in data if r.get("id_tipo") == ID_MC2)
    return {
        "fecha": fecha_fin, "dias_rango": dias, "turno": turno,
        "mc1": mc1, "mc2": mc2,
        "total_partes": len(data),
        "total_canales": (mc1 + mc2) * 0.5,
        "data": data,
    }


# ═══════════════════════════════════════════════════════
# PLANILLA OPL — progreso de despacho por propietario
# ═══════════════════════════════════════════════════════
@app.get("/api/planilla_opl")
def get_planilla_opl(
    fecha: Optional[str] = None,
    turno: Optional[str] = None,
    refresh: Optional[str] = None,
):
    """
    Progreso OPL del día programado:
    - Pendientes: en cava con fecha_programacion_despacho = fecha
    - Despachadas: salida del día con esa misma programación
    """
    fecha_filtro = fecha or date.today().isoformat()
    turno = resolver_turno(fecha_filtro, turno)
    if es_refresh(refresh):
        cache_invalidate_fecha(fecha_filtro)
    ck = ("planilla_opl", fecha_filtro, turno, "prog_v6_sin_stock")
    hit = cache_get(ck)
    if hit is not None:
        return hit

    sql_estado = f"""
        WITH programadas AS (
            SELECT DISTINCT
                pp.id_producto::text AS id_producto,
                pp.id AS id_parte_producto,
                pp.id_tipo_parte_producto
            FROM trazabilidad_proceso.parte_producto pp
            WHERE pp.id_tipo_parte_producto IN %s
              {SQL_EXISTS_PROGRAMADO_DESPACHO}
        ),
        ultimo_movimiento AS (
            SELECT DISTINCT ON (p.id_producto, p.id_parte_producto)
                p.id_producto,
                p.id_parte_producto,
                p.id_tipo_parte_producto,
                mov.fecha_salida
            FROM programadas p
            JOIN trazabilidad_proceso.parte_producto_cava_riel mov
              ON mov.id_parte_producto = p.id_parte_producto
             AND mov.id_producto::text = p.id_producto
            ORDER BY
                p.id_producto,
                p.id_parte_producto,
                mov.fecha_ingreso DESC NULLS LAST,
                mov.id DESC
        )
        SELECT
            e3.nombre                           AS propietario,
            COUNT(*) FILTER (WHERE u.id_tipo_parte_producto = {ID_MC1} AND u.fecha_salida IS NULL) AS mc1_pend,
            COUNT(*) FILTER (WHERE u.id_tipo_parte_producto = {ID_MC2} AND u.fecha_salida IS NULL) AS mc2_pend,
            COUNT(*) FILTER (WHERE u.fecha_salida IS NULL) AS total_pend,
            COUNT(*) FILTER (WHERE u.id_tipo_parte_producto = {ID_MC1} AND u.fecha_salida::date >= (%s::date - 2)) AS mc1_sal,
            COUNT(*) FILTER (WHERE u.id_tipo_parte_producto = {ID_MC2} AND u.fecha_salida::date >= (%s::date - 2)) AS mc2_sal,
            COUNT(*) FILTER (WHERE u.fecha_salida::date >= (%s::date - 2)) AS total_sal
        FROM ultimo_movimiento u
        LEFT JOIN trazabilidad_proceso.producto_empresa pe
          ON pe.id_producto::text = u.id_producto AND pe.activo = true
        LEFT JOIN organizaciones.empresa e3 ON e3.id = pe.id_empresa
        -- >= fecha: el turno cruza medianoche y lo pistoleado de madrugada sigue siendo del día programado
        WHERE u.fecha_salida IS NULL OR u.fecha_salida::date >= (%s::date - 2)
        GROUP BY e3.nombre
        ORDER BY total_pend DESC
    """

    rows_estado = serializable(safe_query(
        sql_estado,
        (
            IDS_CANAL,
            fecha_filtro,
            fecha_filtro,
            fecha_filtro,
            fecha_filtro,
            fecha_filtro,
        ),
        "planilla.estado",
    ))

    idx_cava = {
        (r.get("propietario") or "SIN PROPIETARIO"): r
        for r in rows_estado
    }
    idx_salidas = {
        (r.get("propietario") or "SIN PROPIETARIO"): r
        for r in rows_estado
    }

    lista = []
    for prop in sorted(set(idx_cava) | set(idx_salidas)):
        cava = idx_cava.get(prop, {})
        sal  = idx_salidas.get(prop, {})
        mc1_pend = int(cava.get("mc1_pend") or 0)
        mc2_pend = int(cava.get("mc2_pend") or 0)
        mc1_sal  = int(sal.get("mc1_sal") or 0)
        mc2_sal  = int(sal.get("mc2_sal") or 0)
        total_pend = mc1_pend + mc2_pend
        total_sal  = mc1_sal  + mc2_sal
        total_ini  = total_pend + total_sal
        # Despachado = pistoleo real (fecha_salida del día)
        pct = round((total_sal / total_ini) * 100) if total_ini else 0
        if total_pend > 0:
            pct = min(99, pct)
        elif total_ini > 0:
            pct = 100
        lista.append({
            "propietario": prop,
            "mc1_pendiente":  mc1_pend,
            "mc2_pendiente":  mc2_pend,
            "mc1_despachado": mc1_sal,
            "mc2_despachado": mc2_sal,
            "total_pendiente": total_pend,
            "total_despachado": total_sal,
            "canales_pendiente":  total_pend * 0.5,
            "canales_despachado": total_sal  * 0.5,
            "total_inicial":     total_ini,
            "progreso_pct":      pct,
            "opl":               resolver_opl_de_propietario(prop),
        })

    lista.sort(key=lambda x: x["total_pendiente"], reverse=True)
    lista = _aplicar_adicionales_a_planilla_opl(lista, fecha_filtro)

    by_opl = {}
    for r in lista:
        opl = r.get("opl") or apps_script_local.OPL_DEFAULT
        b = by_opl.setdefault(opl, {"opl": opl, "pend": 0, "sal": 0, "mc1": 0, "mc2": 0})
        b["pend"] += int(r["total_pendiente"] or 0)
        b["sal"] += int(r["total_despachado"] or 0)
        b["mc1"] += int(r["mc1_pendiente"] or 0) + int(r["mc1_despachado"] or 0)
        b["mc2"] += int(r["mc2_pendiente"] or 0) + int(r["mc2_despachado"] or 0)

    totales_vivos = {
        "mc1_pend":  sum(r["mc1_pendiente"]   for r in lista),
        "mc2_pend":  sum(r["mc2_pendiente"]   for r in lista),
        "mc1_sal":   sum(r["mc1_despachado"]  for r in lista),
        "mc2_sal":   sum(r["mc2_despachado"]  for r in lista),
        "pend_total":sum(r["total_pendiente"] for r in lista),
        "sal_total": sum(r["total_despachado"]for r in lista),
    }
    # Snapshot vivo = universo asignado del día (pendientes + pistoleadas).
    # El pistoleo no lo mueve: solo sube con más asignaciones y baja si
    # cancelan / una salida deja de contar.
    snapshot = {
        "medias": totales_vivos["pend_total"] + totales_vivos["sal_total"],
        "mc1": totales_vivos["mc1_pend"] + totales_vivos["mc1_sal"],
        "mc2": totales_vivos["mc2_pend"] + totales_vivos["mc2_sal"],
        "por_opl": {
            opl: {"medias": b["pend"] + b["sal"], "mc1": b["mc1"], "mc2": b["mc2"]}
            for opl, b in by_opl.items()
        },
    }
    congelado = apps_script_local.actualizar_asignado_congelado(
        fecha_filtro, turno or turno_de_fecha(fecha_filtro), snapshot
    )
    por_opl_cong = congelado.get("por_opl") or {}

    todos_opl = []
    for opl, b in by_opl.items():
        # Despachadas = pistoleo real; pendientes = aún en cava. Derivarlas de
        # la meta congelada (meta − pendientes) inflaba despachadas cuando la
        # meta subía o un propietario cambiaba de OPL.
        pend = b["pend"]
        sal = b["sal"]
        total = pend + sal
        cong = por_opl_cong.get(opl) or {}
        pct = round((sal / total) * 100) if total else 0
        if pend > 0:
            pct = min(99, pct)
        elif total > 0:
            pct = 100
        todos_opl.append({
            "opl": opl,
            "total": total * 0.5,
            "despachados": sal * 0.5,
            "pendientes": pend * 0.5,
            "progreso": pct,
            "total_medias": total,
            "pendientes_medias": pend,
            "despachados_medias": sal,
            "asignado_medias": int(cong.get("medias") or total),
        })
    todos_opl.sort(key=lambda x: (-x["pendientes"], -x["total"], x["opl"]))
    progreso_activos = [x for x in todos_opl if x["pendientes"] > 0]

    asignado_medias = int(congelado.get("medias") or 0)
    pend_total = totales_vivos["pend_total"]
    pend_total = min(asignado_medias, pend_total) if asignado_medias else pend_total
    sal_total = max(0, asignado_medias - pend_total)
    totales = {
        "mc1_pend":  totales_vivos["mc1_pend"],
        "mc2_pend":  totales_vivos["mc2_pend"],
        "mc1_sal":   totales_vivos["mc1_sal"],
        "mc2_sal":   totales_vivos["mc2_sal"],
        "pend_total": pend_total,
        "sal_total": sal_total,
        "canales_pend": pend_total * 0.5,
        "canales_sal":  sal_total * 0.5,
        # Meta congelada del día (no baja con pistoleo)
        "asignado_medias": asignado_medias,
        "asignado_canales": asignado_medias * 0.5,
        "mc1_asignado": int(congelado.get("mc1") or 0),
        "mc2_asignado": int(congelado.get("mc2") or 0),
        "asignado_congelado": True,
    }
    t_ini = asignado_medias
    totales["progreso_global"] = round((sal_total / t_ini) * 100) if t_ini else 0
    if pend_total > 0:
        totales["progreso_global"] = min(99, totales["progreso_global"])
    elif t_ini > 0:
        totales["progreso_global"] = 100

    adi = obtener_asignadas_dia(fecha_filtro)
    payload = {
        "fecha": fecha_filtro,
        "turno": turno or turno_de_fecha(fecha_filtro),
        "totales": totales,
        "data": lista,
        "todosOPL": todos_opl,
        "progreso": progreso_activos,
        "operacionFinalizada": bool(todos_opl) and not progreso_activos,
        "unidad": "canales",
        "success": True,
        # Antes del corte + adicionales = total asignado (por hora de asignación)
        "adicionalesPorAsignacion": True,
        "totalCanalesNormales": adi.get("totalCanalesNormales") or 0,
        "totalMediasNormales": adi.get("totalMediasNormales") or 0,
        "totalCanalesAdicionales": adi.get("totalCanalesAdicionales") or 0,
        "totalMediasAdicionales": adi.get("totalMediasAdicionales") or 0,
        "totalCanalesAsignadasDia": adi.get("totalCanalesAsignadas") or 0,
        "totalCanalesSalidaDia": adi.get("totalCanalesAsignadas") or 0,
        "totalCanalesAdicionalesDespachadas": adi.get("totalCanalesAdicionalesDespachadas") or 0,
        "totalCanalesAdicionalesPendientes": adi.get("totalCanalesAdicionalesPendientes") or 0,
        "corteAdicional": adi.get("corteAdicional") or get_salida_adicional_corte_label(),
    }
    cache_set(ck, payload)
    return payload


# ═══════════════════════════════════════════════════════
# PLANILLA DE PUNTOS — lista por OPL para logística
# ═══════════════════════════════════════════════════════
def armar_planilla_estilo_visceras(items: List[dict], opl_sel: Optional[str], fecha: str, turno: Optional[str]) -> dict:
    """
    Misma estructura que Gestor Vísceras generarPlanillaPuntos:
    zonas[{nombre, total, puestos[{puesto, cantidad, temprana}]}] + lista plana puestos.
    Cantidad = medias × 0.5 (equivalente canal) del día completo (en cava + despachadas).
    Tempranas: destino SIRT TEMP1 o 'Temp 1 <zona>', de todos los OPL
    (ver get_opls_tempranas) — prioridad visual, no cambian pendientes.
    """
    opl_sel = (opl_sel or "").strip()
    total_global = round(len(items) * 0.5, 2)
    zonas_map = {}
    puestos_flat = []
    total_opl = 0.0
    total_en_cava = 0.0
    total_despachado = 0.0

    for r in items:
        opl_reg = r.get("opl") or apps_script_local.OPL_DEFAULT
        if opl_sel and opl_sel.upper() != "TODOS" and opl_reg != opl_sel:
            continue
        cantidad = 0.5
        total_opl += cantidad
        en_cava = r.get("en_cava", _estado_pieza(r) == "En cava")
        if en_cava:
            total_en_cava += cantidad
        else:
            total_despachado += cantidad
        puesto = formatear_codigo_sucursal(r.get("puesto") or "") or "—"
        obs = str(r.get("observaciones") or "").strip()
        ruta = (
            r.get("ruta")
            or _ruta_cruda_desde_campos(r.get("con_destino") or r.get("destino") or "", obs)
            or construir_ruta(puesto, r.get("zona") or "", r.get("direccion") or "", turno or "")
        )
        zona = resolver_zona_planilla(puesto, r.get("zona") or "", ruta, obs)
        marcador = marcador_destino_temp(r.get("destino_real"), opl_reg)
        temprana = bool(marcador)
        clave = f"{puesto}|{zona.upper()}"
        if zona not in zonas_map:
            zonas_map[zona] = {"total": 0.0, "enCava": 0.0, "despachado": 0.0, "puestos_map": {}}
        zonas_map[zona]["total"] += cantidad
        if en_cava:
            zonas_map[zona]["enCava"] += cantidad
        else:
            zonas_map[zona]["despachado"] += cantidad
        pm = zonas_map[zona]["puestos_map"]
        if clave not in pm:
            pm[clave] = {
                "puesto": puesto, "cantidad": 0.0, "enCava": 0.0, "despachado": 0.0,
                "temprana": temprana, "marcadorTemp": marcador,
            }
        pm[clave]["cantidad"] += cantidad
        if en_cava:
            pm[clave]["enCava"] += cantidad
        else:
            pm[clave]["despachado"] += cantidad
        if temprana:
            pm[clave]["temprana"] = True
            pm[clave]["marcadorTemp"] = _mejor_marcador_temp(pm[clave].get("marcadorTemp"), marcador)
        puestos_flat.append({
            "puesto": ruta,
            "etiqueta": f"{puesto} · {zona}" if puesto and zona else (puesto or zona),
            "sucursal": puesto,
            "zona": zona,
            "cantidad": cantidad,
            "enCava": cantidad if en_cava else 0.0,
            "despachado": 0.0 if en_cava else cantidad,
            "estado": "En cava" if en_cava else "Despachado",
            "opl": opl_reg,
            "codigo": r.get("codigo"),
            "propietario": r.get("propietario"),
            "temprana": temprana,
            "marcadorTemp": marcador,
        })

    # Consolidar flat por puesto+zona
    flat_agg = {}
    for p in puestos_flat:
        k = f"{p['sucursal']}|{str(p['zona']).upper()}"
        if k not in flat_agg:
            flat_agg[k] = {
                "puesto": p["puesto"],
                "etiqueta": p["etiqueta"],
                "sucursal": p["sucursal"],
                "zona": p["zona"],
                "cantidad": 0.0,
                "enCava": 0.0,
                "despachado": 0.0,
                "opl": p["opl"],
                "temprana": bool(p.get("temprana")),
                "marcadorTemp": p.get("marcadorTemp") or "",
            }
        flat_agg[k]["cantidad"] += p["cantidad"]
        flat_agg[k]["enCava"] += float(p.get("enCava") or 0)
        flat_agg[k]["despachado"] += float(p.get("despachado") or 0)
        if p.get("temprana"):
            flat_agg[k]["temprana"] = True
            flat_agg[k]["marcadorTemp"] = _mejor_marcador_temp(
                flat_agg[k].get("marcadorTemp"), p.get("marcadorTemp")
            )
    puestos_lista = sorted(
        ({
            **v,
            "cantidad": round(v["cantidad"], 2),
            "enCava": round(v["enCava"], 2),
            "despachado": round(v["despachado"], 2),
            "estado": (
                "Despachado" if float(v.get("enCava") or 0) <= 0 and float(v.get("despachado") or 0) > 0
                else ("En cava" if float(v.get("despachado") or 0) <= 0 else "Parcial")
            ),
        } for v in flat_agg.values()),
        key=lambda x: (
            0 if x.get("temprana") else 1,
            _orden_marcador_temp(x.get("marcadorTemp")),
            str(x.get("zona") or ""),
            str(x.get("sucursal") or ""),
        ),
    )

    zonas_array = []
    for zona, bucket in zonas_map.items():
        puestos_arr = sorted(
            [
                {
                    "puesto": v["puesto"],
                    "cantidad": round(v["cantidad"], 2),
                    "enCava": round(v.get("enCava") or 0, 2),
                    "despachado": round(v.get("despachado") or 0, 2),
                    "estado": (
                        "Despachado" if float(v.get("enCava") or 0) <= 0 and float(v.get("despachado") or 0) > 0
                        else ("En cava" if float(v.get("despachado") or 0) <= 0 else "Parcial")
                    ),
                    "temprana": bool(v.get("temprana")),
                    "marcadorTemp": (v.get("marcadorTemp") or "TEMP") if v.get("temprana") else "",
                }
                for v in bucket["puestos_map"].values()
            ],
            key=lambda x: (
                0 if x.get("temprana") else 1,
                _orden_marcador_temp(x.get("marcadorTemp")),
                str(x["puesto"]),
            ),
        )
        zonas_array.append({
            "nombre": zona,
            "total": round(bucket["total"], 2),
            "enCava": round(bucket.get("enCava") or 0, 2),
            "despachado": round(bucket.get("despachado") or 0, 2),
            "puestos": puestos_arr,
            "tieneTempranas": any(p.get("temprana") for p in puestos_arr),
        })
    zonas_array.sort(
        key=lambda z: (0 if z.get("tieneTempranas") else 1, -z["total"], z["nombre"])
    )

    total_tempranas = round(
        sum(float(p.get("cantidad") or 0) for p in puestos_lista if p.get("temprana")),
        2,
    )
    pct = f"{(total_opl / total_global * 100):.1f}" if total_global > 0 else "0.0"
    return {
        "success": True,
        "opl": opl_sel or "TODOS",
        "zonas": zonas_array,
        "puestos": puestos_lista,
        "totalOPL": round(total_opl, 2),
        "totalEnCava": round(total_en_cava, 2),
        "totalDespachado": round(total_despachado, 2),
        "totalGlobal": total_global,
        "porcentaje": pct,
        "turno": turno or "Todos",
        "fecha": fecha,
        "totalTempranas": total_tempranas,
        "tieneTempranas": total_tempranas > 0,
        "puestosTempranas": sorted(get_puestos_tempranas()),
    }


@app.get("/api/planilla_puntos")
def get_planilla_puntos(
    fecha: Optional[str] = None,
    turno: Optional[str] = None,
    opl: Optional[str] = None,
    refresh: Optional[str] = None,
):
    fecha_filtro = fecha or date.today().isoformat()
    turno = resolver_turno(fecha_filtro, turno)
    if es_refresh(refresh):
        cache_invalidate_fecha(fecha_filtro)
    opl_key = (opl or "").strip() or "TODOS"
    ck = ("planilla_puntos", fecha_filtro, turno, opl_key, "v9_igual_progreso")
    hit = cache_get(ck)
    if hit is not None:
        return hit
    items = obtener_piezas_programadas(fecha_filtro, turno, incluir_despachadas=True)
    resumen, total_general = resumen_planilla_puntos(items)
    cfg = apps_script_local.getOplConfig()
    opls_cfg = cfg.get("opls") or []
    opls_data = [r["opl"] for r in resumen]
    opls = sorted(set(opls_cfg) | set(opls_data))
    pack = armar_planilla_estilo_visceras(items, opl, fecha_filtro, turno)
    pack["opls"] = opls
    pack["resumen"] = resumen
    pack["totalGeneral"] = total_general
    pack["success"] = True
    # Detalle pieza a pieza (Excel / apoyo)
    opl_sel = (opl or "").strip()
    detalle = items if not opl_sel or opl_sel.upper() == "TODOS" else [
        r for r in items if (r.get("opl") or "") == opl_sel
    ]
    pack["data"] = detalle
    pack["total"] = len(detalle)
    pack["total_partes"] = round(len(detalle) * 0.5, 2)
    cache_set(ck, pack)
    return pack


def _html_esc(val) -> str:
    import html as _html
    return _html.escape(str(val if val is not None else ""), quote=True)


def _fmt_cant_planilla(v) -> str:
    try:
        n = float(v or 0)
    except (TypeError, ValueError):
        return str(v or "0")
    return str(int(n)) if n == int(n) else f"{n:.2f}".rstrip("0").rstrip(".")


def construir_html_planilla_pdf(datos: dict) -> str:
    """
    Vista imprimible estilo Gestor Vísceras: tarjetas por zona con Puesto + Cant.
    Se abre en ventana nueva; el usuario guarda/imprime como PDF desde el navegador.
    """
    head_bg = "#259c39"
    border = "#b7e4c7"
    th_bg = "#e8f5e9"
    zonas_html = []
    for z in datos.get("zonas") or []:
        filas = []
        for p in z.get("puestos") or []:
            cant = _fmt_cant_planilla(p.get("cantidad"))
            puesto = _html_esc(p.get("puesto") or "—")
            if p.get("temprana"):
                marc = _html_esc(p.get("marcadorTemp") or "TEMP")
                filas.append(
                    "<tr style='background:#fef2f2;border-left:3px solid #dc2626;'>"
                    f"<td style='padding:5px 6px;font-weight:700;color:#dc2626;'>"
                    f"<span style='display:inline-block;background:#dc2626;color:#fff;"
                    f"font-size:0.62rem;padding:1px 5px;border-radius:3px;margin-right:4px;'>"
                    f"{marc}</span>{puesto}</td>"
                    f"<td style='padding:5px 6px;text-align:center;font-weight:700;color:#dc2626;'>"
                    f"{cant}</td></tr>"
                )
            else:
                filas.append(
                    f"<tr style='border-bottom:1px solid {border};'>"
                    f"<td style='padding:5px 6px;'>{puesto}</td>"
                    f"<td style='padding:5px 6px;text-align:center;font-weight:700;color:#1a6fc4;'>"
                    f"{cant}</td></tr>"
                )
        nombre = _html_esc(z.get("nombre") or "—")
        total = _fmt_cant_planilla(z.get("total"))
        zonas_html.append(
            "<div style='background:white;border-radius:8px;border:1px solid "
            f"{border};overflow:hidden;min-width:160px;max-width:200px;flex:0 0 auto;"
            "page-break-inside:avoid;'>"
            f"<div style='background:{head_bg};color:white;font-weight:700;padding:6px 8px;"
            "text-align:center;font-size:0.8rem;white-space:nowrap;"
            "-webkit-print-color-adjust:exact;print-color-adjust:exact;'>"
            f"{nombre} <span style='background:rgba(255,255,255,0.2);padding:2px 6px;"
            f"border-radius:20px;font-size:0.7rem;'>{total}</span></div>"
            "<table style='width:100%;border-collapse:collapse;font-size:0.7rem;'>"
            f"<thead><tr><th style='background:{th_bg};padding:5px 6px;text-align:left;"
            f"font-size:0.7rem;'>Puesto</th>"
            f"<th style='background:{th_bg};padding:5px 6px;text-align:center;"
            f"font-size:0.7rem;'>Cant</th></tr></thead>"
            f"<tbody>{''.join(filas)}</tbody></table></div>"
        )
    opl = _html_esc(datos.get("opl") or "")
    total_opl = _fmt_cant_planilla(datos.get("totalOPL"))
    pct = _html_esc(datos.get("porcentaje") or "0")
    fecha = _html_esc(datos.get("fecha") or "")
    turno = _html_esc(datos.get("turno") or "")
    return (
        "<!DOCTYPE html><html lang='es'><head><meta charset='UTF-8'>"
        f"<title>Planilla {opl}</title>"
        "<style>@media print{.no-print{display:none!important;}body{padding:0.5rem;}}</style>"
        "</head><body style='font-family:Segoe UI,Arial,sans-serif;padding:1rem;'>"
        "<div class='no-print' style='text-align:center;margin-bottom:1rem;'>"
        "<button onclick='window.print()' style='padding:0.55rem 1.2rem;background:#259c39;"
        "color:#fff;border:none;border-radius:30px;font-weight:700;cursor:pointer;font-size:0.9rem;'>"
        "🖨️ Imprimir / Guardar PDF</button></div>"
        "<h2 style='color:#259c39;text-align:center;margin:0 0 0.4rem;'>"
        "LISTA DE PUESTOS: CANALES DE SALIDA DE CAVA</h2>"
        f"<p style='text-align:center;color:#6b7280;margin:0 0 1rem;'>"
        f"OPL: <strong>{opl}</strong> · {fecha} · turno {turno} · "
        f"Total: {total_opl} canales · {pct}%</p>"
        f"<div style='display:flex;flex-wrap:wrap;gap:0.5rem;justify-content:center;'>"
        f"{''.join(zonas_html)}</div></body></html>"
    )


@app.get("/api/planilla_puntos/pdf_html")
def planilla_puntos_pdf_html(
    opl: str,
    fecha: Optional[str] = None,
    turno: Optional[str] = None,
    refresh: Optional[str] = None,
):
    """
    HTML imprimible de la planilla del OPL (como Exportar PDF en Gestor Vísceras).
    Abre en ventana nueva; no guarda archivo en historial.
    """
    opl = (opl or "").strip()
    if not opl or opl.upper() == "TODOS":
        raise HTTPException(status_code=400, detail="Selecciona un OPL primero")
    fecha_filtro = fecha or date.today().isoformat()
    turno = resolver_turno(fecha_filtro, turno)
    if es_refresh(refresh):
        cache_invalidate_fecha(fecha_filtro)
    items = obtener_piezas_programadas(fecha_filtro, turno, incluir_despachadas=True)
    datos = armar_planilla_estilo_visceras(items, opl, fecha_filtro, turno)
    if not (datos.get("zonas") or []):
        raise HTTPException(
            status_code=404,
            detail=f"No hay puestos para el OPL {opl} en {fecha_filtro}",
        )
    return {
        "success": True,
        "opl": opl,
        "fecha": fecha_filtro,
        "turno": turno,
        "html": construir_html_planilla_pdf(datos),
    }


@app.get("/api/planilla_puntos/excel")
def excel_planilla_puntos(
    opl: str,
    fecha: Optional[str] = None,
    turno: Optional[str] = None,
    refresh: Optional[str] = None,
):
    opl = (opl or "").strip()
    if not opl:
        raise HTTPException(status_code=400, detail="Indica el OPL")
    fecha_filtro = fecha or date.today().isoformat()
    turno = resolver_turno(fecha_filtro, turno)
    # Siempre datos vivos al descargar (igual que progreso)
    cache_invalidate_fecha(fecha_filtro)
    items = [
        r for r in obtener_piezas_programadas(fecha_filtro, turno, incluir_despachadas=True)
        if (r.get("opl") or "") == opl
    ]
    buf = construir_excel_opl(opl, fecha_filtro, turno, items)
    fname = f"OPL_{opl.replace(' ', '_')}_{fecha_filtro}.xlsx"
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"
    }
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )


class ParticularesIn(BaseModel):
    opls: List[str] = []


@app.get("/api/planilla_puntos/particulares")
def get_particulares():
    return apps_script_local.getOplsParticulares()


@app.post("/api/planilla_puntos/particulares")
def set_particulares(payload: ParticularesIn):
    return apps_script_local.setOplsParticulares(payload.opls or [])


@app.get("/api/planilla_puntos/excel_particulares")
def excel_planilla_particulares(
    fecha: Optional[str] = None,
    turno: Optional[str] = None,
    refresh: Optional[str] = None,
    opls: Optional[str] = None,
):
    """
    Excel multi-hoja de OPLs particulares (foto del día).
    Incluye en cava y despachadas; columna Estado para filtrar lo pendiente.
    `opls` (JSON) = OPLs marcados en pantalla; sin él se usa la selección guardada.
    """
    fecha_filtro = fecha or date.today().isoformat()
    turno = resolver_turno(fecha_filtro, turno)
    # Siempre refrescar: el Excel debe cuadrar con el progreso del momento
    cache_invalidate_fecha(fecha_filtro)

    origen = None
    if opls:
        try:
            import json
            parsed = json.loads(opls)
            if isinstance(parsed, list) and parsed:
                origen = parsed
        except ValueError:
            origen = None
    if origen is None:
        origen = apps_script_local.getOplsParticulares().get("opls") or []
    seleccion = []
    for x in origen:
        o = str(x or "").strip()
        if o and o.upper() not in {s.upper() for s in seleccion}:
            seleccion.append(o)
    if not seleccion:
        raise HTTPException(
            status_code=400,
            detail="No hay OPLs particulares configurados. Selecciónalos primero.",
        )

    seleccion_up = {x.upper() for x in seleccion}
    piezas = obtener_piezas_programadas(fecha_filtro, turno, incluir_despachadas=True)
    por_opl = {opl: [] for opl in seleccion}
    mapa_nombre = {opl.upper(): opl for opl in seleccion}
    for r in piezas:
        opl = (r.get("opl") or "").strip()
        if opl.upper() in seleccion_up:
            por_opl[mapa_nombre[opl.upper()]].append(r)

    # Mantener orden de selección; incluir hojas aunque queden en 0 (ya despachados)
    ordenado = {opl: por_opl.get(opl, []) for opl in seleccion}
    buf = construir_excel_particulares(fecha_filtro, turno, ordenado)
    fname = f"Particulares_{fecha_filtro}.xlsx"
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"
    }
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )


# ═══════════════════════════════════════════════════════
# SALIDAS FÍSICAS — normales vs adicionales por hora
# ═══════════════════════════════════════════════════════
@app.get("/api/salidas_fisicas")
@app.get("/api/asignadas_dia")
def api_asignadas_dia(fecha: Optional[str] = None, refresh: Optional[str] = None):
    """
    Canales asignadas del día: normales (asignadas antes del corte) y
    adicionales (asignadas desde CANALES_SALIDA_ADICIONAL_HORA:MINUTO,
    defecto 15:30), con estado En cava / Despachada. Solo lectura.
    """
    fecha_filtro = fecha or date.today().isoformat()
    if es_refresh(refresh):
        cache_invalidate_fecha(fecha_filtro)
    return obtener_asignadas_dia(fecha_filtro)


# ═══════════════════════════════════════════════════════
# ADICIONALES — Excel manual (flujo aparte; no es el corte horario)
# ═══════════════════════════════════════════════════════
@app.get("/api/adicionales")
def api_get_adicionales(fecha: Optional[str] = None):
    fecha_filtro = fecha or date.today().isoformat()
    return apps_script_local.getAdicionales(fecha_filtro)


@app.post("/api/adicionales/procesar")
async def api_procesar_adicionales(
    file: UploadFile = File(...),
    fecha: Optional[str] = Form(None),
):
    fecha_filtro = fecha or date.today().isoformat()
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Archivo vacío")
    nombre = file.filename or "adicionales.xlsx"
    try:
        return procesar_excel_adicionales(raw, nombre, fecha_filtro)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.delete("/api/adicionales")
def api_limpiar_adicionales(fecha: Optional[str] = None):
    return apps_script_local.limpiarAdicionales(fecha)


@app.post("/api/cache/invalidate")
def api_cache_invalidate(fecha: Optional[str] = None):
    """Invalida caché de la fecha (o toda). Usado por el botón Refrescar."""
    n = cache_invalidate_fecha(fecha)
    return {"ok": True, "fecha": fecha, "cleared": n, "ttl_seg": CACHE_TTL_SEG}


# ═══════════════════════════════════════════════════════
# SERVIDOR
# ═══════════════════════════════════════════════════════
app.mount("/static", StaticFiles(directory="static"), name="static")


class AppsScriptRequest(BaseModel):
    args: list = []


class UsageEventIn(BaseModel):
    usuario: str = "anonimo"
    action: str = "event"
    module: str = ""
    detail: str = ""
    sessionId: str = ""
    page: str = ""
    meta: dict = {}


class UsageLoginIn(BaseModel):
    password: str = ""


@app.post("/api/usability/event")
def usability_event(payload: UsageEventIn, request: Request):
    ip = request.client.host if request.client else ""
    ua = request.headers.get("user-agent", "")
    return usability.record_event(payload.dict(), ip=ip, user_agent=ua)


@app.post("/api/usability/login")
def usability_login(payload: UsageLoginIn):
    token = usability.login_admin(payload.password)
    if not token:
        return {"success": False, "message": "Contraseña incorrecta"}
    return {"success": True, "token": token}


@app.get("/api/usability/stats")
def usability_stats(
    days: int = 30,
    x_usability_admin: str = Header(default="", alias="X-Usability-Admin"),
    authorization: str = Header(default=""),
):
    token = (x_usability_admin or "").strip()
    if not token and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not usability.verify_admin(token):
        raise HTTPException(status_code=401, detail="No autorizado")
    return usability.get_stats(days)


@app.get("/usabilidad.html")
def usabilidad_page():
    return FileResponse("static/usabilidad.html")


@app.get("/api/opl/propietarios")
def get_opl_propietarios(fecha: Optional[str] = None, turno: Optional[str] = None):
    """Propietarios del día con canales y OPL actual (para Configuración)."""
    fecha_filtro = fecha or date.today().isoformat()
    turno = resolver_turno(fecha_filtro, turno)
    planilla = get_planilla_opl(fecha=fecha_filtro, turno=turno or "Todos")
    cfg = apps_script_local.getOplConfig()
    opls = cfg.get("opls") or [apps_script_local.OPL_DEFAULT]
    por_prop = {}
    for r in planilla.get("data") or []:
        prop = (r.get("propietario") or "SIN PROPIETARIO").strip()
        b = por_prop.setdefault(prop, {
            "propietario": prop,
            "canales": 0.0,
            "medias": 0,
            "opl": r.get("opl") or apps_script_local.OPL_DEFAULT,
        })
        b["medias"] += int(r.get("total_inicial") or 0)
        b["canales"] = b["medias"] * 0.5
        b["opl"] = r.get("opl") or b["opl"]
    resultado = sorted(por_prop.values(), key=lambda x: (-x["canales"], x["propietario"]))
    return {
        "success": True,
        "fecha": fecha_filtro,
        "turno": planilla.get("turno"),
        "opls": opls,
        "resultado": resultado,
    }


@app.post("/api/opl/asignar")
def post_opl_asignar(propietario: str, opl: str):
    """Asigna propietario → OPL e invalida caché de progreso."""
    res = apps_script_local.upsertOpl(propietario, opl)
    cache_invalidate_fecha(None)
    return res


# ─── Beneficio (plan de faena / insensibilizado) — aparte de Despacho ───

def _beneficio_fecha_plan(fecha_plan: Optional[str] = None) -> str:
    return (fecha_plan or date.today().isoformat())[:10]


@app.get("/api/beneficio")
def get_beneficio(fecha_plan: Optional[str] = None):
    """
    Resumen del plan de faena: planificados vs ya insensibilizados (solo SIRT).
    Solo cuenta reses vigentes en ese día: plan_faena_producto.fecha_fin_vigencia
    = fecha_plan. Si la sacan del plan (pasan a otro día), dejan fin_vigencia en NULL
    y dejan de contar aunque el vínculo al plan del día siga en SIRT.
    """
    fecha = _beneficio_fecha_plan(fecha_plan)
    rows = safe_query(
        """
        WITH animales AS (
            SELECT DISTINCT pfp.id_producto
            FROM trazabilidad_proceso.plan_faena pf
            JOIN trazabilidad_proceso.plan_faena_producto pfp
              ON pfp.id_plan_faena = pf.id
            WHERE pf.fecha_plan = %s
              AND pfp.fecha_fin_vigencia IS NOT NULL
              AND pfp.fecha_fin_vigencia = pf.fecha_plan
        ),
        base AS (
            SELECT
                a.id_producto,
                COALESCE(NULLIF(TRIM(e.nombre), ''), '(sin propietario)') AS cliente,
                p.fecha_insensibilizacion
            FROM animales a
            LEFT JOIN trazabilidad_proceso.producto p ON p.id = a.id_producto
            LEFT JOIN trazabilidad_proceso.producto_empresa pe
              ON pe.id_producto = a.id_producto AND pe.activo = true
            LEFT JOIN organizaciones.empresa e ON e.id = pe.id_empresa
        )
        SELECT
            cliente,
            COUNT(*)::int AS animales_plan,
            COUNT(fecha_insensibilizacion)::int AS animales_insensibilizados,
            (COUNT(*) - COUNT(fecha_insensibilizacion))::int AS animales_pendientes,
            MIN(fecha_insensibilizacion) AS primera_ins,
            MAX(fecha_insensibilizacion) AS ultima_ins
        FROM base
        GROUP BY cliente
        ORDER BY animales_plan DESC, cliente
        """,
        (fecha,),
        "beneficio.resumen",
    )
    cfg = apps_script_local.getBeneficioOplConfig()
    clientes = []
    por_opl: dict = {}
    tot_plan = tot_ins = tot_pend = 0
    primera = None
    ultima = None
    for r in rows or []:
        cliente = (r.get("cliente") or "(sin propietario)").strip()
        plan_n = int(r.get("animales_plan") or 0)
        ins_n = int(r.get("animales_insensibilizados") or 0)
        pend_n = int(r.get("animales_pendientes") or 0)
        opl = apps_script_local.resolver_opl_beneficio(cliente)
        item = {
            "cliente": cliente,
            "opl": opl,
            "animales_plan": plan_n,
            "animales_insensibilizados": ins_n,
            "animales_pendientes": pend_n,
            "canales_plan": plan_n,
            "canales_insensibilizados": ins_n,
            "canales_pendientes": pend_n,
            "primera_ins": str(r["primera_ins"]) if r.get("primera_ins") else None,
            "ultima_ins": str(r["ultima_ins"]) if r.get("ultima_ins") else None,
        }
        clientes.append(item)
        tot_plan += plan_n
        tot_ins += ins_n
        tot_pend += pend_n
        if r.get("primera_ins") and (primera is None or r["primera_ins"] < primera):
            primera = r["primera_ins"]
        if r.get("ultima_ins") and (ultima is None or r["ultima_ins"] > ultima):
            ultima = r["ultima_ins"]
        g = por_opl.setdefault(opl, {
            "opl": opl,
            "clientes": 0,
            "animales_plan": 0,
            "animales_insensibilizados": 0,
            "animales_pendientes": 0,
        })
        g["clientes"] += 1
        g["animales_plan"] += plan_n
        g["animales_insensibilizados"] += ins_n
        g["animales_pendientes"] += pend_n
    for g in por_opl.values():
        g["canales_plan"] = g["animales_plan"]
        g["canales_insensibilizados"] = g["animales_insensibilizados"]
        g["canales_pendientes"] = g["animales_pendientes"]
        g["progreso_pct"] = round(100.0 * g["animales_insensibilizados"] / g["animales_plan"], 1) if g["animales_plan"] else 0.0
    pct = round(100.0 * tot_ins / tot_plan, 1) if tot_plan else 0.0
    return {
        "success": True,
        "fecha_plan": fecha,
        "totales": {
            "animales_plan": tot_plan,
            "animales_insensibilizados": tot_ins,
            "animales_pendientes": tot_pend,
            "canales_plan": tot_plan,
            "canales_insensibilizados": tot_ins,
            "canales_pendientes": tot_pend,
            "progreso_pct": pct,
            "primera_ins": str(primera) if primera else None,
            "ultima_ins": str(ultima) if ultima else None,
        },
        "por_opl": sorted(por_opl.values(), key=lambda x: (-x["animales_plan"], x["opl"])),
        "clientes": clientes,
        "opls": cfg.get("opls") or [apps_script_local.OPL_DEFAULT],
    }


@app.get("/api/beneficio/detalle")
def get_beneficio_detalle(fecha_plan: Optional[str] = None, cliente: Optional[str] = None, opl: Optional[str] = None):
    """Detalle por animal del plan (solo vigentes ese día: fecha_fin_vigencia = fecha_plan)."""
    fecha = _beneficio_fecha_plan(fecha_plan)
    rows = safe_query(
        """
        WITH animales AS (
            SELECT DISTINCT pfp.id_producto, MIN(pfp.secuencia) AS secuencia
            FROM trazabilidad_proceso.plan_faena pf
            JOIN trazabilidad_proceso.plan_faena_producto pfp
              ON pfp.id_plan_faena = pf.id
            WHERE pf.fecha_plan = %s
              AND pfp.fecha_fin_vigencia IS NOT NULL
              AND pfp.fecha_fin_vigencia = pf.fecha_plan
            GROUP BY pfp.id_producto
        )
        SELECT
            a.id_producto AS codigo_animal,
            a.secuencia,
            COALESCE(NULLIF(TRIM(e.nombre), ''), '(sin propietario)') AS cliente,
            p.fecha_insensibilizacion,
            COUNT(*) FILTER (WHERE pp.id_tipo_parte_producto = 4)::int AS mc1,
            COUNT(*) FILTER (WHERE pp.id_tipo_parte_producto = 5)::int AS mc2
        FROM animales a
        LEFT JOIN trazabilidad_proceso.producto p ON p.id = a.id_producto
        LEFT JOIN trazabilidad_proceso.producto_empresa pe
          ON pe.id_producto = a.id_producto AND pe.activo = true
        LEFT JOIN organizaciones.empresa e ON e.id = pe.id_empresa
        LEFT JOIN trazabilidad_proceso.parte_producto pp
          ON pp.id_producto = a.id_producto AND pp.id_tipo_parte_producto IN (4, 5)
        GROUP BY a.id_producto, a.secuencia, e.nombre, p.fecha_insensibilizacion
        ORDER BY (p.fecha_insensibilizacion IS NULL), p.fecha_insensibilizacion NULLS LAST,
                 a.secuencia NULLS LAST, a.id_producto
        """,
        (fecha,),
        "beneficio.detalle",
    )
    cliente_f = (cliente or "").strip().upper()
    opl_f = (opl or "").strip().upper()
    out = []
    for r in rows or []:
        cli = (r.get("cliente") or "(sin propietario)").strip()
        opl_cli = apps_script_local.resolver_opl_beneficio(cli)
        if cliente_f and cli.upper() != cliente_f:
            continue
        if opl_f and opl_cli.upper() != opl_f:
            continue
        ts = r.get("fecha_insensibilizacion")
        out.append({
            "codigo_animal": r.get("codigo_animal"),
            "secuencia": r.get("secuencia"),
            "cliente": cli,
            "opl": opl_cli,
            "fecha_insensibilizacion": str(ts) if ts else None,
            "estado": "Insensibilizado" if ts else "Pendiente",
            "mc1": int(r.get("mc1") or 0),
            "mc2": int(r.get("mc2") or 0),
        })
    return {
        "success": True,
        "fecha_plan": fecha,
        "cliente": cliente,
        "opl": opl,
        "total": len(out),
        "animales": out,
    }


@app.get("/api/beneficio/planes")
def get_beneficio_planes(fecha_plan: Optional[str] = None):
    """
    Listado de planes de faena SIRT del día (uno o varios registros plan_faena).
    Vigentes = fecha_fin_vigencia = fecha_plan (misma regla que el resumen Beneficio).
    """
    fecha = _beneficio_fecha_plan(fecha_plan)
    rows = safe_query(
        """
        SELECT
            pf.id                                   AS id_plan,
            pf.fecha_plan,
            pf.hora_plan,
            pf.cerrado,
            pf.user_name,
            pf.fecha_registro,
            COUNT(DISTINCT pfp.id_producto)::int    AS reses_en_plan,
            COUNT(DISTINCT pfp.id_producto) FILTER (
                WHERE pfp.fecha_fin_vigencia IS NOT NULL
                  AND pfp.fecha_fin_vigencia = pf.fecha_plan
            )::int                                  AS reses_vigentes,
            COUNT(DISTINCT pfp.id_producto) FILTER (
                WHERE pfp.fecha_fin_vigencia IS NULL
                   OR pfp.fecha_fin_vigencia <> pf.fecha_plan
            )::int                                  AS reses_fuera,
            COUNT(DISTINCT pfp.id_producto) FILTER (
                WHERE pfp.fecha_fin_vigencia IS NOT NULL
                  AND pfp.fecha_fin_vigencia = pf.fecha_plan
                  AND p.fecha_insensibilizacion IS NOT NULL
            )::int                                  AS reses_insensibilizadas
        FROM trazabilidad_proceso.plan_faena pf
        LEFT JOIN trazabilidad_proceso.plan_faena_producto pfp
          ON pfp.id_plan_faena = pf.id
        LEFT JOIN trazabilidad_proceso.producto p
          ON p.id = pfp.id_producto
        WHERE pf.fecha_plan = %s
        GROUP BY pf.id, pf.fecha_plan, pf.hora_plan, pf.cerrado, pf.user_name, pf.fecha_registro
        ORDER BY pf.id
        """,
        (fecha,),
        "beneficio.planes",
    )
    planes = []
    tot_plan = tot_vig = tot_fuera = tot_ins = 0
    for r in rows or []:
        en_plan = int(r.get("reses_en_plan") or 0)
        vig = int(r.get("reses_vigentes") or 0)
        fuera = int(r.get("reses_fuera") or 0)
        ins = int(r.get("reses_insensibilizadas") or 0)
        pend = max(0, vig - ins)
        tot_plan += en_plan
        tot_vig += vig
        tot_fuera += fuera
        tot_ins += ins
        hora = r.get("hora_plan")
        planes.append({
            "id_plan": r.get("id_plan"),
            "fecha_plan": str(r.get("fecha_plan") or fecha),
            "hora_plan": str(hora)[:8] if hora is not None else None,
            "cerrado": bool(r.get("cerrado")),
            "user_name": r.get("user_name") or "",
            "fecha_registro": str(r.get("fecha_registro") or "")[:10] or None,
            "reses_en_plan": en_plan,
            "reses_vigentes": vig,
            "reses_fuera": fuera,
            "reses_insensibilizadas": ins,
            "reses_pendientes": pend,
            "progreso_pct": round(100.0 * ins / vig, 1) if vig else 0.0,
        })
    _beneficio_anotar_reimpresion(planes, fecha)
    alertas = [p for p in planes if p.get("alerta_reimpresion")]
    return {
        "success": True,
        "fecha_plan": fecha,
        "total_planes": len(planes),
        "totales": {
            "reses_en_plan": tot_plan,
            "reses_vigentes": tot_vig,
            "reses_fuera": tot_fuera,
            "reses_insensibilizadas": tot_ins,
            "reses_pendientes": max(0, tot_vig - tot_ins),
        },
        "alertas_reimpresion": [
            {
                "id_plan": a["id_plan"],
                "motivo": a.get("alerta_reimpresion"),
                "cerrado": a.get("cerrado"),
            }
            for a in alertas
        ],
        "planes": planes,
    }


_BEN_PLAN_SCHEMA_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_BEN_PLAN_SCHEMA_TTL = 120


def _beneficio_fingerprint(codigos: List[str]) -> str:
    raw = "|".join(sorted({str(c).strip() for c in (codigos or []) if str(c).strip()}))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _beneficio_anotar_reimpresion(planes: List[dict], fecha: str) -> None:
    impresos = apps_script_local.listBeneficioPlanImpresiones(fecha).get("items") or {}
    rows = safe_query(
        """
        SELECT
            pf.id AS id_plan,
            pfp.id_producto::text AS codigo
        FROM trazabilidad_proceso.plan_faena pf
        JOIN trazabilidad_proceso.plan_faena_producto pfp
          ON pfp.id_plan_faena = pf.id
        WHERE pf.fecha_plan = %s
          AND pfp.fecha_fin_vigencia IS NOT NULL
          AND pfp.fecha_fin_vigencia = pf.fecha_plan
        """,
        (fecha,),
        "beneficio.plan_codigos_dia",
    )
    by_plan: Dict[int, List[str]] = {}
    for r in rows or []:
        try:
            pid = int(r.get("id_plan"))
        except (TypeError, ValueError):
            continue
        cod = str(r.get("codigo") or "").strip()
        if not cod:
            continue
        by_plan.setdefault(pid, []).append(cod)
    for p in planes or []:
        pid = p.get("id_plan")
        try:
            pid_i = int(pid)
        except (TypeError, ValueError):
            continue
        prev = impresos.get(pid_i)
        p["impreso_en"] = (prev or {}).get("printed_at")
        p["fingerprint_impreso"] = (prev or {}).get("fingerprint")
        p["alerta_reimpresion"] = None
        if not prev:
            continue
        fp_now = _beneficio_fingerprint(by_plan.get(pid_i) or [])
        p["fingerprint_actual"] = fp_now
        if fp_now != prev.get("fingerprint"):
            if p.get("cerrado"):
                p["alerta_reimpresion"] = "Cambió el listado de animales tras la última impresión"
            else:
                p["alerta_reimpresion"] = "Plan reabierto / modificado después de imprimir"


def _beneficio_emergencia_like() -> str:
    """Patrón ILIKE/LIKE para puesto o destino de sacrificio de emergencia."""
    raw = (os.getenv("BENEFICIO_EMERGENCIA_ILIKE") or "%EMERGENCIA%").strip()
    if not raw:
        raw = "%EMERGENCIA%"
    return raw.upper() if "%" in raw else f"%{raw.upper()}%"


def _beneficio_ident_ok(name: Optional[str]) -> bool:
    return bool(name) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(name) or "") is not None


def _beneficio_pick_col(cols: set, candidates: List[str]) -> Optional[str]:
    lower = {c.lower(): c for c in cols if _beneficio_ident_ok(c)}
    for cand in candidates:
        if cand.lower() in lower:
            return lower[cand.lower()]
    return None


def _beneficio_sample_table_cols(table: str) -> set:
    """Columnas reales vía SELECT * (information_schema suele estar bloqueado al rol acceso)."""
    if not _beneficio_ident_ok(table):
        return set()
    rows = safe_query(
        f"SELECT * FROM trazabilidad_proceso.{table} LIMIT 1",
        None,
        f"beneficio.sample_cols.{table}",
    )
    if not rows:
        # Sin filas: intenta LIMIT 0 no trae keys en psycopg RealDict; probar con WHERE false
        # y fallback vacío.
        return set()
    return {str(k) for k in (rows[0] or {}).keys()}


def _beneficio_plan_schema() -> Dict[str, Any]:
    now = time.time()
    if _BEN_PLAN_SCHEMA_CACHE["data"] and (now - float(_BEN_PLAN_SCHEMA_CACHE["ts"] or 0)) < _BEN_PLAN_SCHEMA_TTL:
        return _BEN_PLAN_SCHEMA_CACHE["data"]

    by_table: Dict[str, set] = {}
    # 1) Catálogo (si el rol lo permite)
    rows = safe_query(
        """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = 'trazabilidad_proceso'
          AND (
            table_name IN ('producto', 'plan_faena', 'plan_faena_producto', 'parte_producto', 'destino')
            OR table_name ILIKE '%corral%'
            OR table_name ILIKE '%ingreso%'
            OR column_name ILIKE '%beneficio%'
            OR column_name ILIKE '%corral%'
            OR column_name ILIKE '%llegada%'
            OR column_name ILIKE '%pesaje%'
          )
        ORDER BY table_name, ordinal_position
        """,
        None,
        "beneficio.plan_schema",
    )
    for r in rows or []:
        t = str(r.get("table_name") or "")
        c = str(r.get("column_name") or "")
        if not t or not c:
            continue
        by_table.setdefault(t, set()).add(c)

    # 2) Fallback: muestrear tablas conocidas (rol acceso sí puede SELECT)
    for tname in (
        "producto",
        "plan_faena_producto",
        "parte_producto",
        "producto_corral",
        "corral_producto",
        "animal_corral",
        "ingreso_corral",
        "ingreso_animal",
        "lote_ingreso",
    ):
        if tname in by_table and by_table[tname]:
            continue
        sampled = _beneficio_sample_table_cols(tname)
        if sampled:
            by_table[tname] = sampled

    # Override explícito por env (si ya conocen el nombre del campo)
    env_benef = (os.getenv("BENEFICIO_COL_FECHA_BENEFICIO") or "").strip()
    env_llegada = (os.getenv("BENEFICIO_COL_FECHA_LLEGADA") or "").strip()
    env_guia = (os.getenv("BENEFICIO_COL_GUIA") or "").strip()
    env_corral_table = (os.getenv("BENEFICIO_CORRAL_TABLA") or "").strip()
    env_corral_prod = (os.getenv("BENEFICIO_CORRAL_COL_PRODUCTO") or "").strip()
    env_corral_fecha = (os.getenv("BENEFICIO_CORRAL_COL_FECHA") or "").strip()

    prod_cols = by_table.get("producto") or set()
    pfp_cols = by_table.get("plan_faena_producto") or set()

    benef_candidates = [
        "fecha_hora_beneficio",
        "fecha_beneficio",
        "hora_beneficio",
        "fecha_para_beneficio",
        "fecha_minima_beneficio",
        "fecha_aptitud_beneficio",
        "fecha_hora_para_beneficio",
        "fecha_sacrificio",
        "hora_sacrificio",
        "fecha_faena",
        "fecha_hora_faena",
        "disponible_beneficio",
        "fecha_disponible",
    ]
    llegada_candidates = [
        "fecha_llegada",
        "fecha_llegada_planta",
        "fecha_ingreso_planta",
        "fecha_ingreso_corral",
        "fecha_ingreso",
        "fecha_pesaje",
        "fecha_hora_pesaje",
        "fecha_bascula",
        "fecha_hora_bascula",
        "fecha_desembarque",
        "fecha_registro",
        "fecha_creacion",
        "created_at",
    ]

    # 3) Probar columnas candidatas con SELECT (más fiable que information_schema)
    def _probe_cols(table: str, candidates: List[str]) -> List[str]:
        found = []
        if not _beneficio_ident_ok(table):
            return found
        for cand in candidates:
            if not _beneficio_ident_ok(cand):
                continue
            try:
                query(f"SELECT {cand} FROM trazabilidad_proceso.{table} LIMIT 1")
                found.append(cand)
                by_table.setdefault(table, set()).add(cand)
            except Exception:
                continue
        return found

    if not prod_cols:
        _probe_cols("producto", ["sexo", "id"] + benef_candidates + llegada_candidates)
        prod_cols = by_table.get("producto") or set()
    else:
        # Asegura candidatas aunque el sample haya venido incompleto
        for c in _probe_cols("producto", benef_candidates + llegada_candidates):
            prod_cols.add(c)

    if not pfp_cols:
        _probe_cols("plan_faena_producto", ["id_producto", "secuencia", "fecha_fin_vigencia"] + benef_candidates)
        pfp_cols = by_table.get("plan_faena_producto") or set()

    col_sexo = _beneficio_pick_col(prod_cols, ["sexo"]) or "sexo"
    col_benef = env_benef if _beneficio_ident_ok(env_benef) else _beneficio_pick_col(prod_cols, benef_candidates)
    if not col_benef:
        hit = _beneficio_pick_col(pfp_cols, benef_candidates)
        if hit:
            col_benef = f"pfp_via:{hit}"
    col_llegada = (
        env_llegada if _beneficio_ident_ok(env_llegada) else _beneficio_pick_col(prod_cols, llegada_candidates)
    )

    corral_table = env_corral_table if _beneficio_ident_ok(env_corral_table) else None
    corral_prod_col = env_corral_prod if _beneficio_ident_ok(env_corral_prod) else None
    corral_fecha_col = env_corral_fecha if _beneficio_ident_ok(env_corral_fecha) else None
    corral_hora_col = None
    if not corral_table:
        for tname, cols in by_table.items():
            if "corral" not in tname.lower() and "ingreso" not in tname.lower():
                continue
            prod_c = _beneficio_pick_col(cols, ["id_producto", "producto_id", "codigo_producto"])
            fecha_c = _beneficio_pick_col(
                cols,
                ["fecha_ingreso", "fecha_llegada", "fecha_registro", "fecha_entrada", "fecha_pesaje", "created_at"],
            )
            hora_c = _beneficio_pick_col(cols, ["hora_registro", "hora_ingreso", "hora_llegada", "hora_pesaje"])
            if prod_c and fecha_c and _beneficio_ident_ok(tname):
                corral_table = tname
                corral_prod_col = prod_c
                corral_fecha_col = fecha_c
                corral_hora_col = hora_c
                break
    elif corral_table and corral_table in by_table:
        corral_hora_col = _beneficio_pick_col(
            by_table[corral_table],
            ["hora_registro", "hora_ingreso", "hora_llegada", "hora_pesaje"],
        )

    # Hora en producto (fecha_registro + hora_registro)
    col_hora_prod = _beneficio_pick_col(prod_cols, ["hora_registro", "hora_ingreso", "hora_llegada", "hora_pesaje"])

    guia_candidates = [
        "numero_informacion_ingreso",
        "numero_guia",
        "num_guia",
        "nro_guia",
        "guia",
        "guia_movilizacion",
        "numero_guia_ica",
        "id_guia",
    ]
    col_guia = env_guia if _beneficio_ident_ok(env_guia) else _beneficio_pick_col(prod_cols, guia_candidates)
    if not col_guia:
        _probe_cols("producto", guia_candidates)
        prod_cols = by_table.get("producto") or set()
        col_guia = env_guia if _beneficio_ident_ok(env_guia) else _beneficio_pick_col(prod_cols, guia_candidates)

    # Si beneficio quedó marcado pfp_via, lo dejamos solo en fuentes y no como col de prod
    col_benef_prod = None if (col_benef or "").startswith("pfp_via:") else col_benef
    col_benef_pfp = (col_benef.split(":", 1)[1] if (col_benef or "").startswith("pfp_via:") else None)

    data = {
        "by_table": {k: sorted(v) for k, v in by_table.items()},
        "col_sexo": col_sexo or "sexo",
        "col_beneficio": col_benef_prod,
        "col_beneficio_pfp": col_benef_pfp,
        "col_llegada": col_llegada,
        "col_hora_prod": col_hora_prod,
        "col_guia": col_guia,
        "corral_table": corral_table,
        "corral_prod_col": corral_prod_col,
        "corral_fecha_col": corral_fecha_col,
        "corral_hora_col": corral_hora_col,
        "descanso_horas": float(os.getenv("BENEFICIO_DESCANSO_HORAS", "0") or 0),
        "producto_cols_sample": sorted(prod_cols),
    }
    _BEN_PLAN_SCHEMA_CACHE["ts"] = now
    _BEN_PLAN_SCHEMA_CACHE["data"] = data
    return data


def _fmt_horas_corrales(seconds: Optional[float]) -> Optional[str]:
    if seconds is None:
        return None
    try:
        sec = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return None
    hrs, rem = divmod(sec, 3600)
    mins = rem // 60
    return f"{hrs} hrs, {mins} min"


def _fmt_dt_beneficio(val) -> Tuple[Optional[str], Optional[str]]:
    if val is None or val == "":
        return None, None
    if isinstance(val, datetime):
        dt = val
    elif isinstance(val, date) and not isinstance(val, datetime):
        return val.strftime("%d/%m/%Y"), None
    else:
        s = str(val).strip()
        dt = None
        for fmt in (
            "%Y-%m-%d %H:%M:%S.%f",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S.%f",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%d",
        ):
            try:
                dt = datetime.strptime(s[:26], fmt)
                break
            except ValueError:
                continue
        if dt is None:
            return s, None
    return dt.strftime("%d/%m/%Y"), dt.strftime("%I:%M %p").lstrip("0").replace("AM", "a. m.").replace("PM", "p. m.")


def _beneficio_plan_impresion_data(id_plan: int) -> Dict[str, Any]:
    schema = _beneficio_plan_schema()
    meta = safe_query(
        """
        SELECT id, fecha_plan, hora_plan, cerrado, user_name, fecha_registro
        FROM trazabilidad_proceso.plan_faena
        WHERE id = %s
        """,
        (int(id_plan),),
        "beneficio.plan_meta",
    )
    if not meta:
        raise HTTPException(status_code=404, detail=f"Plan {id_plan} no encontrado")
    plan = meta[0]
    fecha_plan = str(plan.get("fecha_plan") or "")[:10]

    # Numeración continua del día: plan 1 → 1..N, plan 2 continúa, etc.
    prev = safe_query(
        """
        SELECT COUNT(DISTINCT pfp.id_producto)::int AS n_prev
        FROM trazabilidad_proceso.plan_faena pf
        JOIN trazabilidad_proceso.plan_faena_producto pfp
          ON pfp.id_plan_faena = pf.id
        WHERE pf.fecha_plan = %s
          AND pf.id < %s
          AND pfp.fecha_fin_vigencia IS NOT NULL
          AND pfp.fecha_fin_vigencia = pf.fecha_plan
        """,
        (fecha_plan, int(id_plan)),
        "beneficio.plan_num_offset",
    )
    num_desde = int((prev[0].get("n_prev") if prev else 0) or 0) + 1

    sexo_sql = f"prod.{schema['col_sexo']}" if schema.get("col_sexo") else "NULL"
    guia_sql = (
        f"prod.{schema['col_guia']}"
        if schema.get("col_guia") and _beneficio_ident_ok(schema.get("col_guia"))
        else "NULL"
    )
    if schema.get("col_beneficio"):
        benef_sql = f"prod.{schema['col_beneficio']}"
    elif schema.get("col_beneficio_pfp") and _beneficio_ident_ok(schema.get("col_beneficio_pfp")):
        # Campo en plan_faena_producto: tomar el valor del vínculo vigente
        benef_sql = f"""(
            SELECT pfp2.{schema['col_beneficio_pfp']}
            FROM trazabilidad_proceso.plan_faena_producto pfp2
            WHERE pfp2.id_plan_faena = %s
              AND pfp2.id_producto::text = a.id_producto::text
              AND pfp2.fecha_fin_vigencia IS NOT NULL
            ORDER BY pfp2.secuencia NULLS LAST
            LIMIT 1
        )"""
    else:
        benef_sql = "NULL"

    # Llegada / ingreso: preferir timestamp (fecha+hora) de corral_producto; si no, producto.
    if schema.get("col_llegada") and schema.get("col_hora_prod"):
        llegada_sql = (
            f"(prod.{schema['col_llegada']}::timestamp + "
            f"COALESCE(prod.{schema['col_hora_prod']}::time, time '00:00'))"
        )
    elif schema.get("col_llegada"):
        llegada_sql = f"prod.{schema['col_llegada']}"
    else:
        llegada_sql = "NULL"

    corral_join = ""
    corral_select = "NULL::timestamp AS fecha_corral"
    if schema.get("corral_table") and schema.get("corral_prod_col") and schema.get("corral_fecha_col"):
        t = schema["corral_table"]
        pc = schema["corral_prod_col"]
        fc = schema["corral_fecha_col"]
        hc = schema.get("corral_hora_col")
        if hc and _beneficio_ident_ok(hc):
            ts_expr = (
                f"(c.{fc}::timestamp + COALESCE(c.{hc}::time, time '00:00'))"
            )
            order_extra = f", c.{hc} ASC NULLS LAST"
        else:
            ts_expr = f"c.{fc}::timestamp"
            order_extra = ""
        corral_join = f"""
        LEFT JOIN LATERAL (
            SELECT {ts_expr} AS fecha_corral
            FROM trazabilidad_proceso.{t} c
            WHERE c.{pc}::text = a.id_producto::text
            ORDER BY c.{fc} ASC NULLS LAST{order_extra}
            LIMIT 1
        ) cor ON TRUE
        """
        corral_select = "cor.fecha_corral AS fecha_corral"

    rows = safe_query(
        f"""
        WITH animales AS (
            SELECT pfp.id_producto, MIN(pfp.secuencia) AS secuencia
            FROM trazabilidad_proceso.plan_faena pf
            JOIN trazabilidad_proceso.plan_faena_producto pfp
              ON pfp.id_plan_faena = pf.id
            WHERE pf.id = %s
              AND pfp.fecha_fin_vigencia IS NOT NULL
              AND pfp.fecha_fin_vigencia = pf.fecha_plan
            GROUP BY pfp.id_producto
        )
        SELECT
            a.id_producto::text AS codigo_animal,
            a.secuencia,
            COALESCE(NULLIF(TRIM(e.nombre), ''), '(sin propietario)') AS cliente,
            {sexo_sql} AS sexo,
            {guia_sql} AS guia,
            {benef_sql} AS fecha_beneficio_raw,
            {llegada_sql} AS fecha_llegada_raw,
            {corral_select},
            COALESCE(
                (
                    SELECT NULLIF(TRIM(de.nombre), '')
                    FROM trazabilidad_proceso.parte_producto pp
                    JOIN trazabilidad_proceso.parte_producto_empresa ppe
                      ON ppe.id_parte_producto = pp.id
                     AND ppe.id_producto::text = pp.id_producto::text
                    JOIN trazabilidad_proceso.parte_producto_empresa_local ppel
                      ON ppel.id_parte_producto_empresa = ppe.id
                    JOIN organizaciones.sucursal s ON s.id = ppel.id_local
                    LEFT JOIN trazabilidad_proceso.destino de ON de.id = s.id_destino
                    WHERE pp.id_producto::text = a.id_producto::text
                      AND pp.id_tipo_parte_producto IN (4, 5)
                      AND UPPER(COALESCE(de.nombre, s.nombre, '')) LIKE '%%CAVA%%'
                    ORDER BY pp.id
                    LIMIT 1
                ),
                (
                    SELECT NULLIF(TRIM(pp.con_destino), '')
                    FROM trazabilidad_proceso.parte_producto pp
                    WHERE pp.id_producto::text = a.id_producto::text
                      AND pp.id_tipo_parte_producto IN (4, 5)
                      AND UPPER(COALESCE(pp.con_destino, '')) LIKE '%%CAVA%%'
                    ORDER BY pp.id
                    LIMIT 1
                ),
                'CAVA'
            ) AS destino_media,
            EXISTS (
                SELECT 1
                FROM trazabilidad_proceso.parte_producto pp
                LEFT JOIN trazabilidad_proceso.parte_producto_empresa ppe
                  ON ppe.id_parte_producto = pp.id
                 AND ppe.id_producto::text = pp.id_producto::text
                LEFT JOIN trazabilidad_proceso.parte_producto_empresa_local ppel
                  ON ppel.id_parte_producto_empresa = ppe.id
                LEFT JOIN organizaciones.sucursal s
                  ON s.id = ppel.id_local
                WHERE pp.id_producto::text = a.id_producto::text
                  AND (
                    UPPER(COALESCE(s.nombre, '')) LIKE %s
                    OR UPPER(COALESCE(pp.con_destino, '')) LIKE %s
                    OR UPPER(COALESCE(pp.observaciones, '')) LIKE %s
                  )
            ) AS es_emergencia,
            (
                SELECT NULLIF(TRIM(s.nombre), '')
                FROM trazabilidad_proceso.parte_producto pp
                JOIN trazabilidad_proceso.parte_producto_empresa ppe
                  ON ppe.id_parte_producto = pp.id
                 AND ppe.id_producto::text = pp.id_producto::text
                JOIN trazabilidad_proceso.parte_producto_empresa_local ppel
                  ON ppel.id_parte_producto_empresa = ppe.id
                JOIN organizaciones.sucursal s
                  ON s.id = ppel.id_local
                WHERE pp.id_producto::text = a.id_producto::text
                  AND UPPER(COALESCE(s.nombre, '')) LIKE %s
                ORDER BY pp.id
                LIMIT 1
            ) AS puesto_emergencia
        FROM animales a
        LEFT JOIN trazabilidad_proceso.producto prod ON prod.id::text = a.id_producto::text
        LEFT JOIN trazabilidad_proceso.producto_empresa pe
          ON pe.id_producto = a.id_producto AND pe.activo = true
        LEFT JOIN organizaciones.empresa e ON e.id = pe.id_empresa
        {corral_join}
        ORDER BY a.secuencia NULLS LAST, a.id_producto
        """,
        tuple(
            ([int(id_plan), int(id_plan)] if schema.get("col_beneficio_pfp") and not schema.get("col_beneficio") else [int(id_plan)])
            + [
                _beneficio_emergencia_like(),
                _beneficio_emergencia_like(),
                _beneficio_emergencia_like(),
                _beneficio_emergencia_like(),
            ]
        ),
        "beneficio.plan_impresion",
    )

    descanso_h = float(schema.get("descanso_horas") or 0)
    animales = []
    for i, r in enumerate(rows or []):
        n = num_desde + i
        llegada = r.get("fecha_corral") or r.get("fecha_llegada_raw")
        benef_raw = r.get("fecha_beneficio_raw")
        secs = None
        llegada_dt = None
        if llegada is not None:
            try:
                if isinstance(llegada, datetime):
                    llegada_dt = llegada
                elif isinstance(llegada, date):
                    llegada_dt = datetime.combine(llegada, datetime.min.time())
                elif isinstance(llegada, str):
                    for fmt in (
                        "%Y-%m-%d %H:%M:%S.%f",
                        "%Y-%m-%d %H:%M:%S",
                        "%Y-%m-%dT%H:%M:%S.%f",
                        "%Y-%m-%dT%H:%M:%S",
                        "%Y-%m-%d",
                    ):
                        try:
                            llegada_dt = datetime.strptime(llegada[:26], fmt)
                            break
                        except ValueError:
                            continue
                if llegada_dt is not None:
                    secs = (datetime.now() - llegada_dt).total_seconds()
            except Exception:
                secs = None
        if benef_raw is None and llegada_dt is not None and descanso_h > 0:
            benef_raw = llegada_dt + timedelta(hours=descanso_h)
        elif benef_raw is None:
            benef_raw = llegada_dt or llegada
        elif isinstance(benef_raw, date) and not isinstance(benef_raw, datetime) and llegada_dt is not None:
            # Solo venía la fecha: completar con la hora de ingreso a corral
            benef_raw = datetime.combine(benef_raw, llegada_dt.time())
        fecha_b, hora_b = _fmt_dt_beneficio(benef_raw)
        sexo = (r.get("sexo") or "").strip()
        if sexo.upper() in ("M", "MACHO", "1"):
            sexo = "Macho"
        elif sexo.upper() in ("H", "HEMBRA", "F", "2"):
            sexo = "Hembra"
        dest = (r.get("destino_media") or "CAVA").strip() or "CAVA"
        if "CAVA" in dest.upper() and dest.upper() not in ("CAVA", "CAVA CV"):
            # Normaliza destinos largos tipo "CAVA ..." a etiqueta corta de planilla
            if dest.upper().startswith("CAVA"):
                dest = "CAVA"
        es_emerg = bool(r.get("es_emergencia"))
        puesto_em = (r.get("puesto_emergencia") or "").strip()
        if not es_emerg and "EMERGENCIA" in dest.upper():
            es_emerg = True
        if es_emerg and dest.upper() in ("CAVA", "CAVA CV"):
            dest_mostrar = f"{dest} · EMERGENCIA"
        else:
            dest_mostrar = dest
        guia_val = r.get("guia")
        if guia_val is None or str(guia_val).strip() == "":
            guia_txt = ""
        else:
            guia_txt = str(guia_val).strip()
        animales.append({
            "n": n,
            "codigo_animal": r.get("codigo_animal"),
            "guia": guia_txt,
            "cliente": (r.get("cliente") or "").strip(),
            "sexo": sexo or "—",
            "destino_media": dest_mostrar,
            "es_emergencia": es_emerg,
            "puesto_emergencia": puesto_em or ("CAVA EMERGENCIA" if es_emerg else None),
            "etiqueta_emergencia": (
                "Sacrificio de emergencia" if es_emerg else None
            ),
            "fecha_beneficio": fecha_b,
            "hora_beneficio": hora_b,
            "fecha_hora_beneficio": (
                f"{fecha_b} {hora_b}".strip() if fecha_b or hora_b else None
            ),
            "horas_en_corrales": _fmt_horas_corrales(secs),
            "fecha_llegada": str(llegada) if llegada is not None else None,
        })

    codigos = [a["codigo_animal"] for a in animales if a.get("codigo_animal")]
    fingerprint = _beneficio_fingerprint(codigos)
    prev = apps_script_local.getBeneficioPlanImpresion(int(id_plan))
    alerta = None
    if prev.get("success") and prev.get("fingerprint") and prev["fingerprint"] != fingerprint:
        alerta = (
            "Cambió el listado de animales tras la última impresión"
            if bool(plan.get("cerrado"))
            else "Plan reabierto / modificado después de imprimir"
        )

    return {
        "success": True,
        "id_plan": int(id_plan),
        "fecha_plan": fecha_plan,
        "hora_plan": str(plan.get("hora_plan") or "")[:8] or None,
        "cerrado": bool(plan.get("cerrado")),
        "user_name": plan.get("user_name") or "",
        "fingerprint": fingerprint,
        "alerta_reimpresion": alerta,
        "impreso_en": prev.get("printed_at") if prev.get("success") else None,
        "fuentes": {
            "sexo": schema.get("col_sexo"),
            "guia": schema.get("col_guia"),
            "fecha_beneficio": schema.get("col_beneficio") or schema.get("col_beneficio_pfp"),
            "fecha_llegada": schema.get("col_llegada"),
            "corral": (
                f"{schema.get('corral_table')}.{schema.get('corral_fecha_col')}"
                + (f"+{schema.get('corral_hora_col')}" if schema.get("corral_hora_col") else "")
                if schema.get("corral_table")
                else None
            ),
            "hora_producto": schema.get("col_hora_prod"),
            "descanso_horas": schema.get("descanso_horas"),
            "producto_cols": (schema.get("producto_cols_sample") or [])[:80],
        },
        "total": len(animales),
        "num_desde": num_desde if animales else None,
        "num_hasta": (num_desde + len(animales) - 1) if animales else None,
        "total_emergencia": sum(1 for a in animales if a.get("es_emergencia")),
        "animales": animales,
        "papel_default": (db_gestor.get_setting("beneficio_plan_papel") or "media_carta"),
    }


@app.get("/api/beneficio/planes/schema")
def get_beneficio_planes_schema(refresh: Optional[str] = None):
    """Diagnóstico: columnas SIRT detectadas para impresión de planes."""
    if es_refresh(refresh):
        _BEN_PLAN_SCHEMA_CACHE["ts"] = 0.0
        _BEN_PLAN_SCHEMA_CACHE["data"] = None
    return {"success": True, **_beneficio_plan_schema()}


@app.get("/api/beneficio/planes/{id_plan}/impresion")
def get_beneficio_plan_impresion(id_plan: int, refresh: Optional[str] = None):
    """
    Datos para las 2 hojas de impresión de un plan:
    1) fecha/hora para beneficio
    2) horas en corrales
    """
    if es_refresh(refresh):
        _BEN_PLAN_SCHEMA_CACHE["ts"] = 0.0
        _BEN_PLAN_SCHEMA_CACHE["data"] = None
    return _beneficio_plan_impresion_data(int(id_plan))


def _beneficio_excel_page_setup(ws, papel: str) -> None:
    """Carta = Letter landscape; media carta ≈ Statement (5.5×8.5) landscape."""
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.page_margins.left = 0.25
    ws.page_margins.right = 0.25
    ws.page_margins.top = 0.3
    ws.page_margins.bottom = 0.3
    try:
        ws.sheet_properties.pageSetUpPr.fitToPage = True
    except Exception:
        pass
    # openpyxl: LETTER=1, STATEMENT=6 (5.5 x 8.5 in)
    if papel == "carta":
        ws.page_setup.paperSize = getattr(ws, "PAPERSIZE_LETTER", 1)
    else:
        ws.page_setup.paperSize = getattr(ws, "PAPERSIZE_STATEMENT", 6)


def construir_excel_beneficio_plan(data: dict, papel: str = "media_carta") -> BytesIO:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="Falta openpyxl. En el servidor ejecuta: pip install openpyxl",
        )

    papel = (papel or "media_carta").strip().lower()
    if papel not in ("carta", "media_carta"):
        papel = "media_carta"

    wb = Workbook()
    thin = Border(
        left=Side(style="thin", color="334155"),
        right=Side(style="thin", color="334155"),
        top=Side(style="thin", color="334155"),
        bottom=Side(style="thin", color="334155"),
    )
    head_fill = PatternFill("solid", fgColor="1D4ED8")
    head_font = Font(color="FFFFFF", bold=True, size=10)
    emerg_fill = PatternFill("solid", fgColor="FFEDD5")
    fecha_fill = PatternFill("solid", fgColor="DCFCE7")
    body_font = Font(size=9)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)

    animales = data.get("animales") or []
    id_plan = data.get("id_plan")
    fecha_plan = data.get("fecha_plan") or ""
    rango = ""
    if data.get("num_desde") and data.get("num_hasta"):
        rango = f"  ·  #{data['num_desde']}–{data['num_hasta']}"

    # —— Hoja 1: hora para beneficio (+ guía)
    ws1 = wb.active
    ws1.title = "Hora beneficio"
    ws1["A1"] = f"Hoja 1 · Hora para beneficio  ·  Plan {id_plan}  ·  {fecha_plan}{rango}"
    ws1["A1"].font = Font(bold=True, size=12)
    headers1 = [
        "#",
        "Id del animal",
        "Guía",
        "Cliente / Propietario",
        "Sexo",
        "Destino media canal",
        "Fecha y hora para beneficio",
    ]
    for col, h in enumerate(headers1, 1):
        cell = ws1.cell(3, col, h)
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = center
        cell.border = thin
    for i, a in enumerate(animales, 4):
        fecha_hora = " ".join(
            x for x in [(a.get("fecha_beneficio") or ""), (a.get("hora_beneficio") or "")] if x
        ).strip() or "—"
        vals = [
            a.get("n"),
            a.get("codigo_animal") or "",
            a.get("guia") or "",
            a.get("cliente") or "",
            a.get("sexo") or "—",
            a.get("destino_media") or "CAVA",
            fecha_hora,
        ]
        emerg = bool(a.get("es_emergencia"))
        for col, val in enumerate(vals, 1):
            cell = ws1.cell(i, col, val)
            cell.font = body_font
            cell.border = thin
            cell.alignment = center if col in (1, 5) else left
            if emerg:
                cell.fill = emerg_fill
            elif col == 7:
                cell.fill = fecha_fill
            if emerg and col == 4 and a.get("etiqueta_emergencia"):
                cell.value = f"{vals[3]}\n{a.get('etiqueta_emergencia')}"
    widths1 = [5, 14, 18, 36, 10, 18, 26]
    for idx, w in enumerate(widths1, 1):
        ws1.column_dimensions[chr(64 + idx)].width = w
    ws1.freeze_panes = "A4"
    ws1.print_title_rows = "1:3"
    _beneficio_excel_page_setup(ws1, papel)

    # —— Hoja 2: horas en corrales
    ws2 = wb.create_sheet("Horas corrales")
    ws2["A1"] = f"Hoja 2 · Horas en corrales  ·  Plan {id_plan}  ·  {fecha_plan}{rango}"
    ws2["A1"].font = Font(bold=True, size=12)
    headers2 = [
        "#",
        "Id del animal",
        "Cliente / Propietario",
        "Sexo",
        "Destino media canal",
        "Horas en corrales",
    ]
    for col, h in enumerate(headers2, 1):
        cell = ws2.cell(3, col, h)
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = center
        cell.border = thin
    for i, a in enumerate(animales, 4):
        vals = [
            a.get("n"),
            a.get("codigo_animal") or "",
            a.get("cliente") or "",
            a.get("sexo") or "—",
            a.get("destino_media") or "CAVA",
            a.get("horas_en_corrales") or "—",
        ]
        emerg = bool(a.get("es_emergencia"))
        for col, val in enumerate(vals, 1):
            cell = ws2.cell(i, col, val)
            cell.font = body_font
            cell.border = thin
            cell.alignment = center if col in (1, 4) else left
            if emerg:
                cell.fill = emerg_fill
            if emerg and col == 3 and a.get("etiqueta_emergencia"):
                cell.value = f"{vals[2]}\n{a.get('etiqueta_emergencia')}"
    widths2 = [5, 14, 36, 10, 18, 18]
    for idx, w in enumerate(widths2, 1):
        ws2.column_dimensions[chr(64 + idx)].width = w
    ws2.freeze_panes = "A4"
    ws2.print_title_rows = "1:3"
    _beneficio_excel_page_setup(ws2, papel)

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


class BeneficioPlanImprimirIn(BaseModel):
    papel: str = "media_carta"
    usuario: Optional[str] = None
    fingerprint: Optional[str] = None


@app.post("/api/beneficio/planes/{id_plan}/impresion")
def post_beneficio_plan_impresion(id_plan: int, payload: BeneficioPlanImprimirIn):
    """Registra la descarga/impresión (huella) para detectar cambios posteriores."""
    data = _beneficio_plan_impresion_data(int(id_plan))
    if not data.get("cerrado"):
        raise HTTPException(
            status_code=400,
            detail="Solo se registra descarga de planes cerrados",
        )
    papel = (payload.papel or "media_carta").strip().lower()
    if papel not in ("carta", "media_carta"):
        papel = "media_carta"
    db_gestor.set_setting("beneficio_plan_papel", papel)
    fp = payload.fingerprint or data.get("fingerprint")
    saved = apps_script_local.saveBeneficioPlanImpresion(
        id_plan=int(id_plan),
        fecha_plan=data.get("fecha_plan"),
        fingerprint=fp,
        papel=papel,
        usuario=payload.usuario or "",
    )
    return {
        "success": True,
        "id_plan": int(id_plan),
        "papel": papel,
        "fingerprint": fp,
        "printed_at": saved.get("printed_at"),
        "alerta_reimpresion": data.get("alerta_reimpresion"),
    }


@app.get("/api/beneficio/planes/{id_plan}/excel")
def get_beneficio_plan_excel(
    id_plan: int,
    papel: Optional[str] = "media_carta",
    usuario: Optional[str] = None,
    registrar: Optional[str] = "1",
):
    """
    Descarga Excel con las 2 hojas del plan (beneficio + corrales).
    Abrir en Excel e imprimir con la impresora por defecto del PC.
    """
    data = _beneficio_plan_impresion_data(int(id_plan))
    papel_n = (papel or "media_carta").strip().lower()
    if papel_n not in ("carta", "media_carta"):
        papel_n = "media_carta"
    buf = construir_excel_beneficio_plan(data, papel_n)
    if str(registrar or "1").strip().lower() in ("1", "true", "yes", "si", "sí") and data.get("cerrado"):
        try:
            db_gestor.set_setting("beneficio_plan_papel", papel_n)
            apps_script_local.saveBeneficioPlanImpresion(
                id_plan=int(id_plan),
                fecha_plan=data.get("fecha_plan"),
                fingerprint=data.get("fingerprint") or "",
                papel=papel_n,
                usuario=usuario or "",
            )
        except Exception as e:
            print(f"[WARN] registro descarga plan {id_plan}: {e}")
    fname = f"Plan_faena_{id_plan}_{data.get('fecha_plan') or 'sin_fecha'}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


@app.get("/api/beneficio/opl/propietarios")
def get_beneficio_opl_propietarios(fecha_plan: Optional[str] = None):
    """Propietarios del plan con su OPL de Beneficio (para Configuración)."""
    data = get_beneficio(fecha_plan=fecha_plan)
    cfg = apps_script_local.getBeneficioOplConfig()
    resultado = [
        {
            "propietario": c["cliente"],
            "canales": c["canales_plan"],
            "animales": c["animales_plan"],
            "insensibilizados": c["animales_insensibilizados"],
            "pendientes": c["animales_pendientes"],
            "opl": c["opl"],
        }
        for c in data.get("clientes") or []
    ]
    return {
        "success": True,
        "fecha_plan": data.get("fecha_plan"),
        "opls": cfg.get("opls") or [apps_script_local.OPL_DEFAULT],
        "resultado": resultado,
    }


@app.post("/api/beneficio/opl/asignar")
def post_beneficio_opl_asignar(propietario: str, opl: str):
    """Asigna propietario → OPL solo para el módulo Beneficio."""
    return apps_script_local.upsertBeneficioOpl(propietario, opl)


@app.post("/api/asignado/recalcular")
def post_asignado_recalcular(fecha: Optional[str] = None):
    """Reinicia la meta congelada del día (p. ej. tras cancelaciones reales)."""
    fecha_filtro = fecha or date.today().isoformat()
    res = apps_script_local.recalcular_asignado_congelado(fecha_filtro)
    cache_invalidate_fecha(fecha_filtro)
    return res


# ═══════════════════════════════════════════════════════
# REETIQUETADO — segunda etiqueta de la media canal (Zebra ZPL)
# ═══════════════════════════════════════════════════════
RE_CODIGO_ETIQUETA = re.compile(r"^(\d{4}-\d{3,6})(?:-(\d{3,4}))?$")

SQL_ETIQUETA = """
    SELECT
        pp.id_producto                  AS codigo,
        pp.id_tipo_parte_producto       AS id_tipo,
        pp.reetiquetado,
        pp.con_destino, pp.observaciones,
        mov.cava, mov.riel, mov.fecha_salida,
        prog.sucursal, prog.direccion_entrega, prog.destino_real, prog.fecha_prog,
        prop.propietario
    FROM trazabilidad_proceso.parte_producto pp
    LEFT JOIN LATERAL (
        SELECT c.nombre AS cava, r.nombre AS riel, m.fecha_salida
        FROM trazabilidad_proceso.parte_producto_cava_riel m
        LEFT JOIN trazabilidad_proceso.cava c ON c.id = m.id_cava
        LEFT JOIN trazabilidad_proceso.riel r ON r.id = m.id_riel
        WHERE m.id_parte_producto = pp.id AND m.id_producto::text = pp.id_producto::text
        ORDER BY m.fecha_ingreso DESC NULLS LAST, m.id DESC
        LIMIT 1
    ) mov ON true
    LEFT JOIN LATERAL (
        SELECT s.nombre AS sucursal, s.direccion AS direccion_entrega,
               de.nombre AS destino_real,
               ppel.fecha_programacion_despacho AS fecha_prog
        FROM trazabilidad_proceso.parte_producto_empresa ppe
        JOIN trazabilidad_proceso.parte_producto_empresa_local ppel
          ON ppel.id_parte_producto_empresa = ppe.id
        LEFT JOIN organizaciones.sucursal s ON s.id = ppel.id_local
        LEFT JOIN trazabilidad_proceso.destino de ON de.id = s.id_destino
        WHERE ppe.id_parte_producto = pp.id AND ppe.id_producto::text = pp.id_producto::text
        ORDER BY ppel.fecha_programacion_despacho DESC NULLS LAST, ppel.id DESC
        LIMIT 1
    ) prog ON true
    LEFT JOIN LATERAL (
        SELECT NULLIF(TRIM(e.nombre), '') AS propietario
        FROM trazabilidad_proceso.producto_empresa pe
        JOIN organizaciones.empresa e ON e.id = pe.id_empresa
        WHERE pe.id_producto::text = pp.id_producto::text AND pe.activo = true
        LIMIT 1
    ) prop ON true
    WHERE pp.id_producto = %s AND pp.id_tipo_parte_producto IN %s
    ORDER BY pp.id_tipo_parte_producto
"""


def parsear_codigo_etiqueta(codigo: str) -> tuple:
    """'2609-11032-1001' → ('2609-11032', (4,)) · sin sufijo → ambas medias."""
    limpio = re.sub(r"\s+", "", str(codigo or "")).upper()
    m = RE_CODIGO_ETIQUETA.match(limpio)
    if not m:
        raise HTTPException(status_code=400, detail=f"Código no válido: {codigo!r} (ej. 2609-11032-1001)")
    base, suf = m.group(1), m.group(2)
    if suf is None:
        return base, IDS_CANAL
    if suf in ("1001", "001"):
        return base, (ID_MC1,)
    if suf in ("1002", "002"):
        return base, (ID_MC2,)
    raise HTTPException(status_code=400, detail=f"Sufijo {suf} no es de media canal (1001 / 1002)")


def armar_datos_etiqueta(row: dict) -> dict:
    id_tipo = int(row.get("id_tipo") or 0)
    base = str(row.get("codigo") or "")
    fecha_prog = row.get("fecha_prog")
    turno = turno_de_fecha(fecha_prog.date().isoformat()) if isinstance(fecha_prog, datetime) else ""
    sucursal = str(row.get("sucursal") or "").strip()
    log = resolver_logistica_pieza(row, turno) if sucursal else {}
    puesto = str(log.get("puesto") or sucursal).strip()
    turno = str(log.get("turno_ruta") or turno).strip()
    cliente = str(row.get("propietario") or "").strip()
    return _datos_etiqueta(
        base, id_tipo,
        cava=row.get("cava"), riel=row.get("riel"),
        puesto=puesto, turno=turno, cliente=cliente,
        opl=resolver_opl_de_propietario(cliente) if cliente else "",
        zona=log.get("zona"), destino=row.get("destino_real"),
        direccion=log.get("direccion") or row.get("direccion_entrega"),
        fecha_programacion=fecha_prog.date().isoformat() if isinstance(fecha_prog, datetime) else "",
        en_cava=bool(row.get("cava")) and row.get("fecha_salida") is None,
        sucursal=sucursal,
        reetiquetado_sirt=bool(row.get("reetiquetado")),
    )


def _datos_etiqueta(base: str, id_tipo: int, *, cava, riel, puesto, turno, cliente, opl,
                    zona, destino, direccion, fecha_programacion, en_cava, **extra) -> dict:
    n = 1 if id_tipo == ID_MC1 else 2
    puesto = str(puesto or "").strip()
    turno = str(turno or "").strip()
    datos = {
        "codigo_barras": codigo_completo_canal(base, id_tipo),
        "codigo_animal": base,
        "id_tipo": id_tipo,
        "tipo": tipo_canal_label(id_tipo),
        "cam": f"CAM{n}",
        "cuarto": f"Cuarto Anterior M{n}",
        "ubicacion": etiquetas.abreviar_ubicacion(cava, riel),
        "cava": cava or "",
        "riel": riel or "",
        "puesto": puesto,
        "turno": turno,
        "puesto_turno": f"{puesto} /{turno}/" if puesto and turno else puesto,
        "cliente": str(cliente or "").strip(),
        "opl": str(opl or "").strip(),
        "zona": str(zona or "").strip(),
        "destino": str(destino or "").strip(),
        "direccion": str(direccion or "").strip(),
        "fecha_programacion": fecha_programacion or "",
        "en_cava": bool(en_cava),
        **extra,
    }
    datos["layout"] = etiquetas.layout_etiqueta(datos)
    return datos


def datos_etiqueta_desde_pieza(r: dict, fecha: str) -> dict:
    """Etiqueta de despacho a partir de una media de la planilla de puntos (sin consultar SIRT)."""
    codigo = str(r.get("codigo_completo") or r.get("codigo") or "").strip()
    id_tipo = int(r.get("id_tipo") or 0) or _inferir_id_tipo(codigo, r.get("sufijo") or "")
    base = re.sub(r"-(1001|1002|001|002)$", "", codigo)
    return _datos_etiqueta(
        base, id_tipo,
        cava=r.get("cava"), riel=r.get("riel"),
        puesto=r.get("puesto"), turno=r.get("turno_ruta") or turno_de_fecha(fecha),
        cliente=r.get("propietario"), opl=r.get("opl"),
        zona=r.get("zona"), destino=r.get("destino_real"),
        direccion=r.get("direccion") or r.get("direccion_entrega"),
        fecha_programacion=fecha, en_cava=True,
    )


def buscar_etiquetas(codigo: str) -> List[dict]:
    base, tipos = parsear_codigo_etiqueta(codigo)
    rows = safe_query(SQL_ETIQUETA, (base, tipos), "etiqueta")
    if not rows:
        raise HTTPException(status_code=404, detail=f"No se encontró la media canal {codigo} en SIRT")
    return [armar_datos_etiqueta(r) for r in rows]


def _layouts_con_copias(datos: List[dict], copias: int) -> List[list]:
    copias = max(1, min(int(copias or 1), 20))
    return [d["layout"] for d in datos for _ in range(copias)]


class EtiquetaImprimirIn(BaseModel):
    codigos: List[str]
    copias: int = 1
    # True = solo devuelve el ZPL; lo imprime el navegador en la Zebra del equipo
    solo_zpl: bool = False


@app.get("/api/etiqueta")
def get_etiqueta(codigo: str):
    datos = buscar_etiquetas(codigo)
    return {
        "success": True,
        "etiquetas": datos,
        "zpl": etiquetas.zpl_lote([d["layout"] for d in datos]),
        "impresora": etiquetas.config_impresora(),
    }


@app.get("/api/etiqueta/zpl")
def get_etiqueta_zpl(codigo: str, copias: int = 1):
    datos = buscar_etiquetas(codigo)
    zpl = etiquetas.zpl_lote(_layouts_con_copias(datos, copias))
    nombre = re.sub(r"[^\w\-]", "_", codigo.strip()) or "etiqueta"
    return StreamingResponse(
        BytesIO(zpl.encode("utf-8")),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="reetiquetado_{nombre}.zpl"'},
    )


@app.post("/api/etiqueta/imprimir")
def post_etiqueta_imprimir(payload: EtiquetaImprimirIn):
    codigos = [c for c in (payload.codigos or []) if str(c or "").strip()]
    if not codigos:
        raise HTTPException(status_code=400, detail="Sin códigos para imprimir")
    datos = []
    for c in codigos[:200]:
        datos.extend(buscar_etiquetas(c))
    copias = max(1, min(int(payload.copias or 1), 20))
    layouts = _layouts_con_copias(datos, copias)
    # Un slot por layout (con copias); fecha de programación para marcar.
    slots = []
    for d in datos:
        fecha_m = d.get("fecha_programacion") or ""
        for _ in range(copias):
            slots.append((d.get("codigo_barras") or "", fecha_m))
    zpl = etiquetas.zpl_lote(layouts)
    marcas = [{"codigo": d["codigo_barras"], "fecha": d["fecha_programacion"]}
              for d in datos if d.get("fecha_programacion")]
    # Pasadas: agrupar códigos; marcas con la fecha de cada slot
    n_cols = max(1, int(etiquetas.config_impresora().get("columnas") or 4))
    pasadas = []
    for i in range(0, len(slots), n_cols):
        chunk = slots[i:i + n_cols]
        cods = [c for c, _ in chunk if c]
        marcas_p = [{"codigo": c, "fecha": f} for c, f in chunk if c and f]
        pasadas.append({"codigos": cods, "marcas": marcas_p})
    resumen = {
        "success": True,
        "impresas": len(datos),
        "copias": copias,
        "codigos": [d["codigo_barras"] for d in datos],
        "columnas": n_cols,
        "pasadas": pasadas,
    }
    if payload.solo_zpl:
        return {**resumen, "zpl": zpl, "marcas": marcas}
    try:
        envio = etiquetas.enviar_zpl(zpl)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"No se pudo imprimir: {e}")
    marcar_impresas(marcas)
    return {**resumen, **envio}


class MarcaImpresa(BaseModel):
    codigo: str
    fecha: str


class EtiquetasMarcarIn(BaseModel):
    marcas: List[MarcaImpresa] = []


def marcar_impresas(marcas: List[dict]) -> int:
    por_fecha: dict = {}
    for m in marcas:
        if m.get("fecha") and m.get("codigo"):
            por_fecha.setdefault(m["fecha"], []).append(m["codigo"])
    for f, cods in por_fecha.items():
        apps_script_local.marcar_etiquetas_impresas(f, cods)
    return sum(len(c) for c in por_fecha.values())


@app.post("/api/etiquetas/marcar")
def post_etiquetas_marcar(payload: EtiquetasMarcarIn):
    """El navegador avisa que la Zebra local ya imprimió (impresión desde el equipo del usuario)."""
    n = marcar_impresas([m.model_dump() if hasattr(m, "model_dump") else m.dict() for m in payload.marcas])
    return {"success": True, "marcadas": n}


class EtiquetasLimpiarIn(BaseModel):
    fecha: Optional[str] = None
    codigos: List[str] = []


@app.post("/api/etiquetas/limpiar")
def post_etiquetas_limpiar(payload: EtiquetasLimpiarIn):
    """Quita marcas de 'ya impresas' para poder reimprimir (todas del día o solo algunos códigos)."""
    fecha_filtro = payload.fecha or date.today().isoformat()
    res = apps_script_local.limpiar_etiquetas_impresas(fecha_filtro, payload.codigos or None)
    cache_invalidate_fecha(fecha_filtro)
    return res


# ── Etiquetas de despacho por OPL (sin pistolear) ───────────────────────
MAX_ETIQUETAS_LOTE = int(os.getenv("CANALES_MAX_ETIQUETAS_LOTE", "2000"))


def _parsear_lista_json(valor) -> List[str]:
    if isinstance(valor, list):
        lista = valor
    else:
        try:
            import json
            lista = json.loads(valor) if valor else []
        except ValueError:
            lista = [x for x in str(valor or "").split(",")]
    return [str(x or "").strip() for x in (lista or []) if str(x or "").strip()]


def _clave_natural(texto) -> list:
    """'Cava 10 - Riel 2' después de 'Cava 9 - Riel 12' (números como números)."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(texto or "").upper())]


def ubicacion_pieza(r: dict) -> str:
    """Riel tal como viene de SIRT ('Cava 6B - Riel 3'); 'Riel Unico' → 'Cava X - Riel Unico'."""
    cava = str(r.get("cava") or "").strip()
    riel = str(r.get("riel") or "").strip()
    if riel and cava and cava.upper() not in riel.upper() and not riel.upper().startswith("CVIRT"):
        return f"{cava} - {riel}"
    return riel or cava or "Sin ubicación"


def _lado_orden_etiqueta(r: dict) -> int:
    """0 = Media Canal 1 (-1001), 1 = Media Canal 2 (-1002); desconocido al final."""
    try:
        id_tipo = int(r.get("id_tipo") or 0)
    except (TypeError, ValueError):
        id_tipo = 0
    if id_tipo == ID_MC1:
        return 0
    if id_tipo == ID_MC2:
        return 1
    codigo = str(r.get("codigo_completo") or r.get("codigo") or "").upper()
    if codigo.endswith("-1001") or codigo.endswith("-001"):
        return 0
    if codigo.endswith("-1002") or codigo.endswith("-002"):
        return 1
    return 2


def orden_ubicacion(r: dict) -> tuple:
    """Cava → riel; en cada riel lado 1 (-1001) y luego lado 2 (-1002); cavas virtuales al final."""
    cava = str(r.get("cava") or "")
    return (
        1 if "VIRT" in cava.upper() or not cava else 0,
        _clave_natural(cava),
        _clave_natural(ubicacion_pieza(r)),
        _lado_orden_etiqueta(r),
        str(r.get("codigo_completo") or r.get("codigo") or ""),
    )


def grupos_etiquetas_opl(fecha: str, turno: Optional[str], opls: List[str],
                         solo_nuevas: bool = False, excluir: Optional[List[str]] = None) -> List[dict]:
    """
    Medias pendientes de la planilla de puntos agrupadas por OPL → cliente,
    en orden OPL, cliente, zona, puesto, código. `excluir` = claves "OPL|CLIENTE".
    """
    sel = {o.upper() for o in opls}
    todos = not sel or "TODOS" in sel
    excl = {str(x).upper() for x in (excluir or [])}
    impresas = apps_script_local.get_etiquetas_impresas(fecha)
    asignacion = mapa_asignacion_dia(fecha)
    piezas = [
        r for r in obtener_piezas_programadas(fecha, turno)
        if todos or str(r.get("opl") or "").upper() in sel
    ]
    piezas.sort(key=lambda r: (
        str(r.get("opl") or "").upper(),
        str(r.get("propietario") or "").upper(),
        str(r.get("zona") or "").upper(),
        str(r.get("puesto") or ""),
        str(r.get("codigo") or ""),
    ))
    grupos: List[dict] = []
    for r in piezas:
        opl = str(r.get("opl") or "SIN OPL").strip()
        cliente = str(r.get("propietario") or "Sin propietario").strip()
        clave = f"{opl}|{cliente}"
        if not grupos or grupos[-1]["clave"] != clave:
            grupos.append({
                "clave": clave, "opl": opl, "cliente": cliente, "piezas": [],
                "total": 0, "nuevas": 0, "tempranas": 0, "tempranas_nuevas": 0,
                "adicionales": 0, "adicionales_nuevas": 0,
                "puestos": [], "rieles": {},
            })
        g = grupos[-1]
        codigo = str(r.get("codigo_completo") or r.get("codigo") or "").strip().upper()
        ya = codigo in impresas
        es_temp = bool(marcador_destino_temp(r.get("destino_real"), opl))
        info_asig = _info_asignacion(r, asignacion)
        es_adi = es_pieza_adicional_asignacion(r, asignacion)
        es_adi_imp = es_adicional_impresion_separada(r, opl, asignacion)
        r["adicional"] = es_adi
        r["hora_asignacion"] = info_asig.get("hora") or r.get("hora_asignacion") or ""
        g["total"] += 1
        g["nuevas"] += 0 if ya else 1
        if es_temp:
            g["tempranas"] += 1
            g["tempranas_nuevas"] += 0 if ya else 1
        if es_adi_imp:
            g["adicionales"] += 1
            g["adicionales_nuevas"] += 0 if ya else 1
        rl = g["rieles"].setdefault(
            ubicacion_pieza(r),
            {
                "total": 0, "nuevas": 0, "tempranas": 0, "tempranas_nuevas": 0,
                "adicionales": 0, "adicionales_nuevas": 0,
            },
        )
        rl["total"] += 1
        rl["nuevas"] += 0 if ya else 1
        if es_temp:
            rl["tempranas"] += 1
            rl["tempranas_nuevas"] += 0 if ya else 1
        if es_adi_imp:
            rl["adicionales"] += 1
            rl["adicionales_nuevas"] += 0 if ya else 1
        puesto = str(r.get("puesto") or "").strip()
        if puesto and puesto not in g["puestos"]:
            g["puestos"].append(puesto)
        if clave.upper() in excl or (solo_nuevas and ya):
            continue
        g["piezas"].append(r)
    return grupos


@app.get("/api/etiquetas/opl")
def get_etiquetas_opl(
    fecha: Optional[str] = None,
    turno: Optional[str] = None,
    opls: Optional[str] = None,
    refresh: Optional[str] = None,
):
    fecha_filtro = fecha or date.today().isoformat()
    turno = resolver_turno(fecha_filtro, turno)
    if es_refresh(refresh):
        cache_invalidate_fecha(fecha_filtro)
    grupos = grupos_etiquetas_opl(fecha_filtro, turno, _parsear_lista_json(opls))
    por_opl: dict = {}
    for g in grupos:
        o = por_opl.setdefault(g["opl"], {
            "opl": g["opl"], "total": 0, "nuevas": 0,
            "tempranas": 0, "tempranas_nuevas": 0,
            "adicionales": 0, "adicionales_nuevas": 0, "clientes": [],
        })
        o["total"] += g["total"]
        o["nuevas"] += g["nuevas"]
        o["tempranas"] += g.get("tempranas", 0)
        o["tempranas_nuevas"] += g.get("tempranas_nuevas", 0)
        o["adicionales"] += g.get("adicionales", 0)
        o["adicionales_nuevas"] += g.get("adicionales_nuevas", 0)
        o["clientes"].append({
            k: g[k] for k in (
                "clave", "cliente", "total", "nuevas",
                "tempranas", "tempranas_nuevas",
                "adicionales", "adicionales_nuevas", "puestos", "rieles",
            )
        })
    primera = next((g["piezas"][0] for g in grupos if g["piezas"]), None)
    por_ubicacion = sorted((r for g in grupos for r in g["piezas"]), key=orden_ubicacion)
    primera_ubi = por_ubicacion[0] if por_ubicacion else None
    if primera_ubi:
        ubi = ubicacion_pieza(primera_ubi)
        en_riel = [r for r in por_ubicacion if ubicacion_pieza(r) == ubi]
        sep_riel = separador_riel(ubi, en_riel)
    else:
        sep_riel = []
    return {
        "success": True,
        "fecha": fecha_filtro,
        "turno": turno,
        "corteAdicional": get_salida_adicional_corte_label(),
        "opls": list(por_opl.values()),
        "totalEtiquetas": sum(g["total"] for g in grupos),
        "totalNuevas": sum(g["nuevas"] for g in grupos),
        "totalTempranas": sum(g.get("tempranas", 0) for g in grupos),
        "totalTempranasNuevas": sum(g.get("tempranas_nuevas", 0) for g in grupos),
        "totalAdicionales": sum(g.get("adicionales", 0) for g in grupos),
        "totalAdicionalesNuevas": sum(g.get("adicionales_nuevas", 0) for g in grupos),
        "preview": datos_etiqueta_desde_pieza(primera, fecha_filtro) if primera else None,
        "previewSeparador": etiquetas.layout_separador({
            "opl": grupos[0]["opl"], "cliente": grupos[0]["cliente"],
            "total": grupos[0]["total"], "puestos": ", ".join(grupos[0]["puestos"]),
        }) if grupos else [],
        "previewSeparadorRiel": sep_riel,
        "impresora": etiquetas.config_impresora(),
    }


def separador_riel(ubicacion: str, piezas: List[dict]) -> list:
    opls = []
    for r in piezas:
        o = str(r.get("opl") or "").strip()
        if o and o not in opls:
            opls.append(o)
    return etiquetas.layout_separador({
        "titulo": "INICIO RIEL",
        "cliente": ubicacion.upper().replace(" - ", "  ·  "),
        "total": len(piezas),
        "opls": ", ".join(opls),
    })


class EtiquetasOplImprimirIn(BaseModel):
    fecha: Optional[str] = None
    turno: Optional[str] = None
    opls: List[str] = []
    excluir: List[str] = []
    solo_nuevas: bool = True
    separadores: bool = True
    # "ubicacion" = cava → riel (para ir pegando, por defecto); "cliente" = OPL → cliente (despacho)
    orden: str = "ubicacion"
    # None = sin filtro; lista (aunque vacía) = solo esas ubicaciones "Cava X - Riel Y"
    ubicaciones: Optional[List[str]] = None
    # Igual que columna Temprana del Excel: destino TEMP1 / Temp 1 …
    solo_tempranas: bool = False
    # Asignadas desde el corte (15:30): solo con botón Adicionales
    solo_adicionales: bool = False
    solo_zpl: bool = False


@app.post("/api/etiquetas/calibrar")
def post_etiquetas_calibrar(solo_zpl: bool = False):
    """Imprime la regla de calibración en todas las tiras del rollo."""
    if solo_zpl:
        return {"success": True, "zpl": etiquetas.zpl_calibracion()}
    try:
        envio = etiquetas.enviar_zpl(etiquetas.zpl_calibracion())
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"No se pudo imprimir: {e}")
    return {"success": True, "impresora": etiquetas.config_impresora(), **envio}


class EtiquetasRolloIn(BaseModel):
    columnas: int = 4


@app.get("/api/etiquetas/rollo")
def get_etiquetas_rollo():
    """Rollo activo: 2 o 4 manillas por pasada (solo cambia columnas/tiras)."""
    cols = apps_script_local.get_etiquetas_rollo_columnas()
    return {
        "success": True,
        "columnas": cols,
        "opciones": [2, 4],
        "impresora": etiquetas.config_impresora(),
    }


@app.post("/api/etiquetas/rollo")
def post_etiquetas_rollo(payload: EtiquetasRolloIn):
    """Cambia entre rollo de 2 (temporal) y 4 manillas sin tocar el resto del diseño."""
    out = apps_script_local.set_etiquetas_rollo_columnas(payload.columnas)
    if not out.get("success"):
        raise HTTPException(status_code=400, detail=out.get("message") or "Valor inválido")
    return {
        "success": True,
        "columnas": out["columnas"],
        "impresora": etiquetas.config_impresora(),
    }


@app.post("/api/etiquetas/opl/imprimir")
def post_etiquetas_opl_imprimir(payload: EtiquetasOplImprimirIn):
    fecha_filtro = payload.fecha or date.today().isoformat()
    turno = resolver_turno(fecha_filtro, payload.turno)
    opls_req = list(payload.opls or [])
    if payload.solo_tempranas and payload.solo_adicionales:
        raise HTTPException(
            status_code=400,
            detail="Elige Tempranas o Adicionales, no ambos a la vez",
        )
    if payload.solo_tempranas:
        # Solo TEMP1 del OPL Transcarnes (impresión separada)
        opls_req = [opl_tempranas_impresion()]
    grupos = [g for g in grupos_etiquetas_opl(
        fecha_filtro, turno, opls_req, payload.solo_nuevas, payload.excluir,
    ) if g["piezas"]]
    asignacion = mapa_asignacion_dia(fecha_filtro)
    if payload.solo_tempranas:
        for g in grupos:
            g["piezas"] = [
                r for r in g["piezas"]
                if es_temprana_impresion_separada(
                    r.get("destino_real"), g.get("opl") or r.get("opl"),
                )
            ]
        grupos = [g for g in grupos if g["piezas"]]
    elif payload.solo_adicionales:
        for g in grupos:
            g["piezas"] = [
                r for r in g["piezas"]
                if es_adicional_impresion_separada(
                    r, g.get("opl") or r.get("opl"), asignacion,
                )
            ]
        grupos = [g for g in grupos if g["piezas"]]
    else:
        # Lote normal: sin TEMP1 Transcarnes ni adicionales ≥ corte (van por sus botones)
        for g in grupos:
            opl_g = g.get("opl")
            g["piezas"] = [
                r for r in g["piezas"]
                if not es_temprana_impresion_separada(r.get("destino_real"), opl_g or r.get("opl"))
                and not es_adicional_impresion_separada(r, opl_g or r.get("opl"), asignacion)
            ]
        grupos = [g for g in grupos if g["piezas"]]
    if payload.ubicaciones is not None:
        ubic_ok = {str(u).strip().upper() for u in payload.ubicaciones if str(u or "").strip()}
        for g in grupos:
            g["piezas"] = [
                r for r in g["piezas"]
                if ubicacion_pieza(r).strip().upper() in ubic_ok
            ]
        grupos = [g for g in grupos if g["piezas"]]
    total = sum(len(g["piezas"]) for g in grupos)
    if not total:
        raise HTTPException(
            status_code=400,
            detail=(
                "No hay tempranas TEMP1 de TRANSCARNES para imprimir"
                if payload.solo_tempranas
                else (
                    f"No hay adicionales (asignadas desde las {get_salida_adicional_corte_label()}) para imprimir"
                    if payload.solo_adicionales
                    else "No hay etiquetas para imprimir con esa selección o filtro (cava/riel)"
                )
            ),
        )
    if total > MAX_ETIQUETAS_LOTE:
        raise HTTPException(status_code=400, detail=f"Son {total} etiquetas; el máximo por envío es {MAX_ETIQUETAS_LOTE}. Imprime por partes.")
    if (payload.orden or "").lower() == "ubicacion":
        piezas = sorted((r for g in grupos for r in g["piezas"]), key=orden_ubicacion)
        bloques: List[tuple] = []
        for r in piezas:
            ubi = ubicacion_pieza(r)
            if not bloques or bloques[-1][0] != ubi:
                bloques.append((ubi, []))
            bloques[-1][1].append(r)
        secciones = [(separador_riel(ubi, rs), rs) for ubi, rs in bloques]
    else:
        secciones = [(etiquetas.layout_separador({
            "opl": g["opl"], "cliente": g["cliente"],
            "total": len(g["piezas"]), "puestos": ", ".join(g["puestos"]),
        }), g["piezas"]) for g in grupos]
    layouts, codigos, slots = [], [], []
    vistos_codigo: set = set()
    duplicados_omitidos = 0
    for sep, piezas_sec in secciones:
        if payload.separadores:
            layouts.append(sep)
            slots.append(None)  # separadora: ocupa tira, no se marca
        for r in piezas_sec:
            d = datos_etiqueta_desde_pieza(r, fecha_filtro)
            cb = str(d.get("codigo_barras") or "").strip().upper()
            if cb and cb in vistos_codigo:
                # Misma etiqueta completa (mismo código) no debe salir 2–3 veces
                duplicados_omitidos += 1
                continue
            if cb:
                vistos_codigo.add(cb)
            layouts.append(d["layout"])
            codigos.append(d["codigo_barras"])
            slots.append(d["codigo_barras"])
    if duplicados_omitidos:
        print(f"[WARN] etiquetas OPL {fecha_filtro}: se omitieron {duplicados_omitidos} código(s) duplicado(s) en el lote")
    zpl = etiquetas.zpl_lote(layouts)
    pasadas = etiquetas.meta_pasadas(slots, fecha_filtro)
    resumen = {
        "success": True,
        "fecha": fecha_filtro,
        "orden": "ubicacion" if (payload.orden or "").lower() == "ubicacion" else "cliente",
        "impresas": len(codigos),
        "duplicadosOmitidos": duplicados_omitidos,
        "separadores": len(secciones) if payload.separadores else 0,
        "clientes": len(grupos),
        "rieles": len({ubicacion_pieza(r) for g in grupos for r in g["piezas"]}),
        "columnas": etiquetas.config_impresora().get("columnas"),
        "pasadas": pasadas,
    }
    if payload.solo_zpl:
        return {**resumen, "zpl": zpl, "marcas": [{"codigo": c, "fecha": fecha_filtro} for c in codigos]}
    try:
        envio = etiquetas.enviar_zpl(zpl)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"No se pudo imprimir: {e}")
    apps_script_local.marcar_etiquetas_impresas(fecha_filtro, codigos)
    return {**resumen, **envio}


@app.post("/api/apps-script/{function_name}")
def run_apps_script_function(function_name: str, payload: AppsScriptRequest):
    try:
        out = apps_script_local.dispatch(function_name, payload.args)
        if function_name in ("upsertOpl", "eliminarOpl", "guardarProgresoOpl"):
            cache_invalidate_fecha(None)
        return out
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/favicon.ico")
def favicon():
    return FileResponse(
        "static/favicon.png",
        media_type="image/png",
        headers={"Cache-Control": "no-cache, max-age=0, must-revalidate"},
    )


@app.get("/")
def root():
    return FileResponse(
        "static/index.html",
        headers={"Cache-Control": "no-cache, max-age=0, must-revalidate"},
    )


if __name__ == "__main__":
    import uvicorn
    host = os.getenv("APP_HOST", "0.0.0.0")
    port = int(os.getenv("APP_PORT", "8012"))
    uvicorn.run("main:app", host=host, port=port, reload=True)
