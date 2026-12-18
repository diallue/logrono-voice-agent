import asyncio
import ipaddress
import os
import secrets
import sys
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

RUTA_RAIZ = Path(__file__).resolve().parent.parent
if str(RUTA_RAIZ) not in sys.path:
    sys.path.insert(0, str(RUTA_RAIZ))

from analitica_y_datos.batch_analitico import ejecutar_batch_nocturno
from analitica_y_datos.database import (
    obtener_sesiones_guardadas,
    obtener_valoraciones_guardadas,
)
from analitica_y_datos.transferencias import (
    actualizar_estado_transferencia,
    listar_transferencias,
    obtener_transferencia,
)
from datos_web.sincronizar_web import RUTA_CONOCIMIENTO, sincronizar_conocimiento

RUTA_TEMPLATES = Path(__file__).resolve().parent / "templates"
_SECURITY = HTTPBasic(auto_error=False)
_RATE_LIMIT_VENTANA_SEG = 3600
_RATE_LIMIT_MAX_LLAMADAS = 15
_HISTORIAL_TOKENS_IP: dict[str, list[float]] = defaultdict(list)

app = FastAPI(
    title="Panel de Administración — Agente de Voz Logroño Deporte",
    version="1.2.0",
)


class ContenidoMarkdown(BaseModel):
    contenido: str


_REDES_PROXY_CONFIABLE = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
)


def _es_proxy_confiable(host: str) -> bool:
    """Confía en cabeceras reenviadas solo si la conexión llega desde loopback, red Docker o TestClient."""
    if not host or host in ("localhost", "testclient"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return any(ip in red for red in _REDES_PROXY_CONFIABLE)
    except ValueError:
        return False


def _obtener_ip_cliente(request: Request) -> str:
    peer = request.client.host if request.client else ""
    if _es_proxy_confiable(peer):
        for cabecera in ("cf-connecting-ip", "x-forwarded-for"):
            valor = (request.headers.get(cabecera) or "").split(",")[0].strip()
            if valor:
                return valor
    return peer or "desconocida"


def _purgar_rate_limit_expirado(ahora: float) -> None:
    """Elimina entradas antiguas para evitar crecimiento indefinido en memoria."""
    if len(_HISTORIAL_TOKENS_IP) < 100:
        return
    expiradas = [
        ip for ip, marcas in _HISTORIAL_TOKENS_IP.items()
        if not any(ahora - t < _RATE_LIMIT_VENTANA_SEG for t in marcas)
    ]
    for ip in expiradas:
        _HISTORIAL_TOKENS_IP.pop(ip, None)


_DEP_SEGURIDAD = Depends(_SECURITY)


def _verificar_admin(credenciales: HTTPBasicCredentials | None = _DEP_SEGURIDAD) -> str:
    """Protege el panel si PANEL_PASSWORD está definido en .env; en local sin contraseña permite acceso."""
    clave_esperada = os.getenv("PANEL_PASSWORD", "").strip()
    if not clave_esperada:
        return "local"

    usuario_esperado = os.getenv("PANEL_USER", "admin").strip() or "admin"
    if credenciales is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticación requerida para acceder al panel.",
            headers={"WWW-Authenticate": 'Basic realm="Panel Logrono Deporte"'},
        )

    user_ok = secrets.compare_digest(credenciales.username.encode("utf-8"), usuario_esperado.encode("utf-8"))
    pass_ok = secrets.compare_digest(credenciales.password.encode("utf-8"), clave_esperada.encode("utf-8"))
    if not (user_ok and pass_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciales incorrectas.",
            headers={"WWW-Authenticate": 'Basic realm="Panel Logrono Deporte"'},
        )
    return credenciales.username


def _resolver_archivo_md(nombre_archivo: str) -> Path:
    """Valida que el archivo sea un .md dentro de datos_web/conocimiento/ (evita path traversal)."""
    if "/" in nombre_archivo or "\\" in nombre_archivo or not nombre_archivo.endswith(".md"):
        raise HTTPException(status_code=400, detail="Nombre de archivo Markdown no válido.")

    ruta = (RUTA_CONOCIMIENTO / nombre_archivo).resolve()
    if ruta.parent != RUTA_CONOCIMIENTO.resolve() or not ruta.exists():
        raise HTTPException(status_code=404, detail=f"Archivo '{nombre_archivo}' no encontrado.")
    return ruta


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(_verificar_admin)])
async def servir_dashboard():
    index_html = RUTA_TEMPLATES / "index.html"
    if index_html.exists():
        return FileResponse(index_html)
    return HTMLResponse(
        "<h2>Backend del Panel de Administración activo</h2>"
        "<p>La vista <code>templates/index.html</code> aún no está creada. "
        "Puedes probar toda la API desde <a href='/docs'>/docs</a>.</p>"
    )


@app.get("/api/resumen", dependencies=[Depends(_verificar_admin)])
async def obtener_resumen():
    sesiones, valoraciones = await asyncio.gather(
        asyncio.to_thread(obtener_sesiones_guardadas),
        asyncio.to_thread(obtener_valoraciones_guardadas),
    )

    total_llamadas = len(sesiones)
    duraciones = [float(s.get("duracion_seg", 0)) for s in sesiones]
    duracion_media = round(sum(duraciones) / total_llamadas, 1) if total_llamadas else 0.0

    pendientes = 0
    con_friccion = 0
    abandonos_iniciales = 0
    analizadas_con_consulta = 0
    resueltas_con_consulta = 0

    contador_categorias: Counter = Counter()
    contador_herramientas: Counter = Counter()

    for s in sesiones:
        analitica = s.get("analitica_ia", {})
        categoria = analitica.get("categoria_principal", "Pendiente de análisis nocturno")
        procesado = bool(analitica.get("procesado", False))

        contador_categorias[categoria] += 1

        if not procesado:
            pendientes += 1
        elif categoria == "Llamada sin consulta":
            abandonos_iniciales += 1
        else:
            analizadas_con_consulta += 1
            if analitica.get("resuelta", False):
                resueltas_con_consulta += 1

        if analitica.get("friccion_detectada", False):
            con_friccion += 1

        for herramienta in s.get("herramientas_usadas", []):
            contador_herramientas[herramienta] += 1

    tasa_resolucion = (
        round((resueltas_con_consulta / analizadas_con_consulta) * 100, 1)
        if analizadas_con_consulta
        else 0.0
    )

    total_valoraciones = len(valoraciones)
    notas = [int(v.get("puntuacion", 0)) for v in valoraciones if v.get("puntuacion")]
    nota_media = round(sum(notas) / len(notas), 2) if notas else 0.0

    notas_por_instalacion: dict[str, list[int]] = defaultdict(list)
    for v in valoraciones:
        inst = v.get("instalacion") or "General"
        if v.get("puntuacion"):
            notas_por_instalacion[inst].append(int(v["puntuacion"]))

    satisfaccion_instalaciones = sorted(
        [
            {
                "instalacion": inst,
                "media": round(sum(lista) / len(lista), 2),
                "total": len(lista),
            }
            for inst, lista in notas_por_instalacion.items()
        ],
        key=lambda x: x["total"],
        reverse=True,
    )

    return {
        "kpis": {
            "total_llamadas": total_llamadas,
            "llamadas_con_consulta": analizadas_con_consulta,
            "abandonos_iniciales": abandonos_iniciales,
            "tasa_resolucion": tasa_resolucion,
            "duracion_media_seg": duracion_media,
            "llamadas_con_friccion": con_friccion,
            "pendientes_analisis": pendientes,
            "nota_media": nota_media,
            "total_valoraciones": total_valoraciones,
        },
        "por_categoria": [
            {"categoria": cat, "total": cnt}
            for cat, cnt in contador_categorias.most_common()
        ],
        "herramientas_mas_usadas": [
            {"herramienta": h, "usos": cnt}
            for h, cnt in contador_herramientas.most_common()
        ],
        "satisfaccion_instalaciones": satisfaccion_instalaciones,
    }


@app.get("/api/sesiones", dependencies=[Depends(_verificar_admin)])
async def listar_sesiones(
    categoria: str | None = Query(default=None),
    solo_friccion: bool = Query(default=False),
    solo_no_resueltas: bool = Query(default=False),
):
    sesiones = await asyncio.to_thread(obtener_sesiones_guardadas)
    resultado = []

    for s in sesiones:
        analitica = s.get("analitica_ia", {})
        if categoria and analitica.get("categoria_principal") != categoria:
            continue
        if solo_friccion and not analitica.get("friccion_detectada", False):
            continue
        if solo_no_resueltas and analitica.get("resuelta", True):
            continue
        resultado.append(s)

    resultado.sort(key=lambda x: x.get("fecha_inicio", ""), reverse=True)
    return resultado


@app.get("/api/valoraciones", dependencies=[Depends(_verificar_admin)])
async def listar_valoraciones():
    valoraciones = await asyncio.to_thread(obtener_valoraciones_guardadas)
    valoraciones.sort(key=lambda x: x.get("fecha", ""), reverse=True)
    return valoraciones


@app.post("/api/analitica/ejecutar", dependencies=[Depends(_verificar_admin)])
async def lanzar_batch_analitico(forzar: bool = Query(default=False)):
    procesadas = await asyncio.to_thread(ejecutar_batch_nocturno, forzar)
    return {
        "ok": True,
        "procesadas": procesadas,
        "mensaje": f"Análisis completado: {procesadas} sesiones procesadas.",
    }


@app.get("/api/conocimiento", dependencies=[Depends(_verificar_admin)])
async def listar_archivos_conocimiento():
    if not RUTA_CONOCIMIENTO.exists():
        return []

    archivos = []
    for ruta in sorted(RUTA_CONOCIMIENTO.glob("*.md")):
        stat = ruta.stat()
        archivos.append({
            "nombre": ruta.name,
            "tamano_kb": round(stat.st_size / 1024, 1),
            "ultima_modificacion": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
        })
    return archivos


@app.get("/api/conocimiento/{nombre_archivo}", dependencies=[Depends(_verificar_admin)])
async def leer_archivo_conocimiento(nombre_archivo: str):
    ruta = _resolver_archivo_md(nombre_archivo)
    contenido = await asyncio.to_thread(ruta.read_text, "utf-8")
    return {
        "nombre": ruta.name,
        "contenido": contenido,
    }


@app.put("/api/conocimiento/{nombre_archivo}", dependencies=[Depends(_verificar_admin)])
async def guardar_archivo_conocimiento(nombre_archivo: str, body: ContenidoMarkdown):
    ruta = _resolver_archivo_md(nombre_archivo)
    await asyncio.to_thread(ruta.write_text, body.contenido, "utf-8")
    return {
        "ok": True,
        "nombre": ruta.name,
        "tamano_kb": round(ruta.stat().st_size / 1024, 1),
        "mensaje": f"Archivo '{ruta.name}' guardado correctamente.",
    }


@app.post("/api/conocimiento/sincronizar", dependencies=[Depends(_verificar_admin)])
async def lanzar_sincronizacion_web():
    await asyncio.to_thread(sincronizar_conocimiento)
    total_md = len(list(RUTA_CONOCIMIENTO.glob("*.md")))
    return {
        "ok": True,
        "archivos_generados": total_md,
        "mensaje": f"Sincronización completada ({total_md} archivos Markdown actualizados).",
    }


# --- RUTAS PÚBLICAS (/health, /llamar, /api/livekit-token) ---

@app.get("/health")
async def healthcheck():
    return {"status": "ok"}


@app.get("/llamar", response_class=HTMLResponse)
async def servir_pagina_llamada():
    llamar_html = RUTA_TEMPLATES / "llamar.html"
    if not llamar_html.exists():
        raise HTTPException(status_code=404, detail="Falta templates/llamar.html")
    return FileResponse(llamar_html)


@app.get("/api/livekit-token")
async def generar_token_llamada(request: Request):
    from livekit.api import AccessToken, VideoGrants

    ip_cliente = _obtener_ip_cliente(request)
    ahora = time.time()
    _purgar_rate_limit_expirado(ahora)

    marcas = [t for t in _HISTORIAL_TOKENS_IP[ip_cliente] if ahora - t < _RATE_LIMIT_VENTANA_SEG]
    if len(marcas) >= _RATE_LIMIT_MAX_LLAMADAS:
        raise HTTPException(status_code=429, detail="Límite temporal de llamadas alcanzado. Inténtalo más tarde.")
    marcas.append(ahora)
    _HISTORIAL_TOKENS_IP[ip_cliente] = marcas

    load_dotenv(RUTA_RAIZ / ".env")
    url = os.getenv("LIVEKIT_URL")
    api_key = os.getenv("LIVEKIT_API_KEY")
    api_secret = os.getenv("LIVEKIT_API_SECRET")
    if not all([url, api_key, api_secret]):
        raise HTTPException(status_code=500, detail="Faltan credenciales de LiveKit en .env")

    sala = f"web-demo-{uuid.uuid4().hex[:8]}"
    identidad = f"ciudadano-{uuid.uuid4().hex[:6]}"
    token = (
        AccessToken(api_key, api_secret)
        .with_identity(identidad)
        .with_name("Ciudadano")
        .with_grants(VideoGrants(room_join=True, room=sala))
        .to_jwt()
    )
    return {"url": url, "token": token, "room": sala}


# --- TRANSFERENCIA A OPERADOR HUMANO (WARM HANDOFF WEBRTC) ---

@app.get("/api/transferencias", dependencies=[Depends(_verificar_admin)])
async def obtener_cola_transferencias():
    lista = await asyncio.to_thread(listar_transferencias)
    pendientes = sum(1 for item in lista if item.get("estado") == "pendiente")
    return {"pendientes": pendientes, "transferencias": lista}


@app.post("/api/transferencias/{transfer_id}/atender")
async def atender_transferencia(
    transfer_id: str,
    usuario: str = Depends(_verificar_admin),
):
    from livekit.api import AccessToken, VideoGrants

    solicitud = await asyncio.to_thread(obtener_transferencia, transfer_id)
    if solicitud is None:
        raise HTTPException(status_code=404, detail="Solicitud de transferencia no encontrada.")
    if solicitud.get("estado") != "pendiente":
        raise HTTPException(
            status_code=409,
            detail=f"La solicitud ya no está pendiente (estado: {solicitud.get('estado')}).",
        )

    load_dotenv(RUTA_RAIZ / ".env")
    url = os.getenv("LIVEKIT_URL")
    api_key = os.getenv("LIVEKIT_API_KEY")
    api_secret = os.getenv("LIVEKIT_API_SECRET")
    if not all([url, api_key, api_secret]):
        raise HTTPException(status_code=500, detail="Faltan credenciales de LiveKit en .env")

    try:
        actualizada = await asyncio.to_thread(
            actualizar_estado_transferencia,
            transfer_id,
            "atendida",
            usuario,
        )
    except ValueError as err:
        raise HTTPException(status_code=409, detail=str(err)) from err

    sala = solicitud["sala"]
    identidad = f"operador-{uuid.uuid4().hex[:6]}"
    token = (
        AccessToken(api_key, api_secret)
        .with_identity(identidad)
        .with_name("Operador Logroño Deporte")
        .with_grants(VideoGrants(room_join=True, room=sala))
        .to_jwt()
    )
    return {
        "url": url,
        "token": token,
        "room": sala,
        "identity": identidad,
        "transferencia": actualizada,
    }


@app.post("/api/transferencias/{transfer_id}/finalizar")
async def finalizar_transferencia(
    transfer_id: str,
    usuario: str = Depends(_verificar_admin),
):
    actualizada = await asyncio.to_thread(
        actualizar_estado_transferencia,
        transfer_id,
        "finalizada",
        usuario,
    )
    if actualizada is None:
        raise HTTPException(status_code=404, detail="Solicitud de transferencia no encontrada.")
    return {"ok": True, "transferencia": actualizada}


@app.post("/api/transferencias/{transfer_id}/descartar")
async def descartar_transferencia(
    transfer_id: str,
    usuario: str = Depends(_verificar_admin),
):
    try:
        actualizada = await asyncio.to_thread(
            actualizar_estado_transferencia,
            transfer_id,
            "descartada",
            usuario,
        )
    except ValueError as err:
        raise HTTPException(status_code=409, detail=str(err)) from err
    if actualizada is None:
        raise HTTPException(status_code=404, detail="Solicitud de transferencia no encontrada.")
    return {"ok": True, "transferencia": actualizada}
