import json
import logging
import os
import tempfile
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from analitica_y_datos.anonimizador_rgpd import anonimizar_texto

logger = logging.getLogger("analitica.transferencias")

RUTA_DATA = Path(__file__).resolve().parent / "data"
RUTA_TRANSFERENCIAS = RUTA_DATA / "transferencias.json"
_LOCK_TRANSFERENCIAS = threading.Lock()
_TTL_PENDIENTE_SEG = 1800  # 30 minutos
_MAX_HISTORIAL = 30
_ESTADOS_VALIDOS = {"pendiente", "atendida", "finalizada", "descartada", "cancelada", "expirada"}


def _leer_lista_segura() -> list[dict]:
    if not RUTA_TRANSFERENCIAS.exists():
        return []
    try:
        datos = json.loads(RUTA_TRANSFERENCIAS.read_text(encoding="utf-8"))
        return datos if isinstance(datos, list) else []
    except Exception as e:
        logger.warning(f"No se pudo leer transferencias.json ({e}); iniciando cola vacía.")
        return []


def _escribir_lista_atomica(registros: list[dict]) -> None:
    RUTA_DATA.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(RUTA_DATA), prefix=".tmp_tr_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(registros[-_MAX_HISTORIAL:], f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, RUTA_TRANSFERENCIAS)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _expirar_pendientes(registros: list[dict], ahora: datetime) -> bool:
    cambio = False
    limite = ahora - timedelta(seconds=_TTL_PENDIENTE_SEG)
    for item in registros:
        if item.get("estado") != "pendiente":
            continue
        try:
            fecha = datetime.fromisoformat(item.get("fecha_solicitud", ""))
        except ValueError:
            continue
        if fecha < limite:
            item["estado"] = "expirada"
            item["fecha_actualizacion"] = ahora.isoformat(timespec="seconds")
            cambio = True
    return cambio


def _sanitizar_resumen(turnos: list[dict]) -> list[dict]:
    resumen = []
    for t in (turnos or [])[-6:]:
        texto = anonimizar_texto(str(t.get("texto", "")).strip())
        if not texto:
            continue
        resumen.append({
            "rol": "usuario" if t.get("rol") == "usuario" else "agente",
            "texto": texto[:320],
            "hora": str(t.get("hora", ""))[:8],
        })
    return resumen


def crear_solicitud_transferencia(
    sala: str,
    motivo: str,
    resumen_dialogo: list[dict],
    abonado_verificado: bool = False,
) -> dict:
    """Registra (o actualiza si ya está pendiente) una solicitud de operador humano anonimizada."""
    sala_limpia = (sala or "").strip()
    if not sala_limpia:
        raise ValueError("La sala LiveKit es obligatoria para solicitar transferencia.")

    motivo_seguro = anonimizar_texto((motivo or "Solicitud de atención personal").strip())[:240]
    resumen_seguro = _sanitizar_resumen(resumen_dialogo)
    ahora = datetime.now()
    ahora_iso = ahora.isoformat(timespec="seconds")

    with _LOCK_TRANSFERENCIAS:
        registros = _leer_lista_segura()
        _expirar_pendientes(registros, ahora)

        for item in registros:
            if item.get("sala") == sala_limpia and item.get("estado") == "pendiente":
                item["motivo"] = motivo_seguro
                item["resumen_dialogo"] = resumen_seguro
                item["abonado_verificado"] = bool(abonado_verificado)
                item["fecha_actualizacion"] = ahora_iso
                _escribir_lista_atomica(registros)
                return dict(item)

        nuevo = {
            "transfer_id": f"tr_{uuid.uuid4().hex[:8]}",
            "sala": sala_limpia,
            "motivo": motivo_seguro,
            "resumen_dialogo": resumen_seguro,
            "abonado_verificado": bool(abonado_verificado),
            "estado": "pendiente",
            "fecha_solicitud": ahora_iso,
            "fecha_actualizacion": ahora_iso,
            "operador": "",
        }
        registros.append(nuevo)
        _escribir_lista_atomica(registros)
        return dict(nuevo)


def listar_transferencias() -> list[dict]:
    """Devuelve la cola de transferencias priorizando pendientes y atendidas."""
    ahora = datetime.now()
    with _LOCK_TRANSFERENCIAS:
        registros = _leer_lista_segura()
        if _expirar_pendientes(registros, ahora):
            _escribir_lista_atomica(registros)

    prioridad = {"pendiente": 0, "atendida": 1}
    return sorted(
        registros,
        key=lambda x: (prioridad.get(x.get("estado", ""), 2), x.get("fecha_solicitud", "")),
        reverse=False,
    ) if not registros else sorted(
        registros,
        key=lambda x: (
            0 if x.get("estado") == "pendiente" else (1 if x.get("estado") == "atendida" else 2),
            -(datetime.fromisoformat(x["fecha_solicitud"]).timestamp() if x.get("fecha_solicitud") else 0.0),
        ),
    )


def obtener_transferencia(transfer_id: str) -> dict | None:
    with _LOCK_TRANSFERENCIAS:
        for item in _leer_lista_segura():
            if item.get("transfer_id") == transfer_id:
                return dict(item)
    return None


def actualizar_estado_transferencia(
    transfer_id: str,
    nuevo_estado: str,
    operador: str = "",
) -> dict | None:
    """Actualiza el estado de una transferencia validando transiciones seguras."""
    if nuevo_estado not in _ESTADOS_VALIDOS:
        raise ValueError(f"Estado de transferencia no válido: {nuevo_estado}")

    ahora = datetime.now()
    ahora_iso = ahora.isoformat(timespec="seconds")

    with _LOCK_TRANSFERENCIAS:
        registros = _leer_lista_segura()
        _expirar_pendientes(registros, ahora)

        for item in registros:
            if item.get("transfer_id") != transfer_id:
                continue
            estado_actual = item.get("estado", "")
            if nuevo_estado == "atendida" and estado_actual != "pendiente":
                raise ValueError(f"La transferencia ya no está pendiente (estado actual: {estado_actual}).")
            if nuevo_estado == "descartada" and estado_actual != "pendiente":
                raise ValueError(f"Solo se pueden descartar solicitudes pendientes (estado actual: {estado_actual}).")

            item["estado"] = nuevo_estado
            item["fecha_actualizacion"] = ahora_iso
            if operador:
                item["operador"] = operador
            _escribir_lista_atomica(registros)
            return dict(item)
    return None


def cancelar_transferencia_sala(sala: str) -> bool:
    """Marca como cancelada cualquier solicitud pendiente si el ciudadano cuelga antes de ser atendido."""
    sala_limpia = (sala or "").strip()
    if not sala_limpia:
        return False

    ahora_iso = datetime.now().isoformat(timespec="seconds")
    cambio = False
    with _LOCK_TRANSFERENCIAS:
        registros = _leer_lista_segura()
        for item in registros:
            if item.get("sala") == sala_limpia and item.get("estado") == "pendiente":
                item["estado"] = "cancelada"
                item["fecha_actualizacion"] = ahora_iso
                cambio = True
        if cambio:
            _escribir_lista_atomica(registros)
    return cambio
