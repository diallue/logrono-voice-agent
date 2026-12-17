import asyncio
import logging
from datetime import datetime

from livekit.agents import function_tool

from analitica_y_datos.transferencias import crear_solicitud_transferencia
from tools.tool_abonados_dni import ToolAbonadosDNI
from tools.tool_conocimiento_web import ToolConocimientoWeb
from tools.tool_instalaciones import ToolInstalaciones
from tools.tool_valoraciones import ToolValoraciones

logger = logging.getLogger("tools.sesion")


async def _cerrar_tras_despedida(agente: object) -> None:
    """Espera brevemente a que el asistente pronuncie la despedida y cierra la sesión."""
    await asyncio.sleep(3.5)
    sesion = getattr(agente, "session", None)
    if sesion is not None:
        logger.info("[SESION] Cerrando sesión de voz tras la despedida del usuario.")
        sesion.shutdown(drain=True)


def _recoger_resumen_turnos(agente: object) -> list[dict]:
    """Extrae los últimos turnos de la sesión para contextualizar al operador humano."""
    sesion = getattr(agente, "session", None)
    items = getattr(getattr(sesion, "history", None), "items", None) or []
    turnos: list[dict] = []
    for item in items:
        rol_raw = getattr(item, "role", "")
        if rol_raw not in ("user", "assistant"):
            continue
        texto = (getattr(item, "text_content", None) or "").strip()
        if not texto or texto == "Hola, acabo de llamar.":
            continue
        creado = getattr(item, "created_at", None)
        hora = (
            datetime.fromtimestamp(float(creado)).strftime("%H:%M:%S")
            if isinstance(creado, (int, float)) and creado > 1_000_000
            else datetime.now().strftime("%H:%M:%S")
        )
        turnos.append({
            "rol": "usuario" if rol_raw == "user" else "agente",
            "texto": texto,
            "hora": hora,
        })

    if turnos:
        return turnos[-6:]
    respaldo = getattr(agente, "_turnos_respaldo", None) or []
    return list(respaldo)[-6:]


class LogronoDeporteTools(
    ToolInstalaciones,
    ToolAbonadosDNI,
    ToolValoraciones,
    ToolConocimientoWeb,
):
    """Agrupa las herramientas modulares y mantiene la memoria del abonado durante la llamada."""

    def __init__(self) -> None:
        self.sesion_abonado: dict[str, str | bool] = {
            "verificado": False,
            "dni": "",
            "dni_voz": "",
            "cursos": "",
        }
        self._cierre_programado = False
        self._sala_actual = ""
        self._turnos_respaldo: list[dict] = []
        self._transferencia_solicitada = False

    @function_tool(
        description=(
            "Transfiere la llamada en curso a un operador humano de Logroño Deporte (transferencia asistida). "
            "Úsala cuando el ciudadano pida hablar con una persona, un agente o un operador humano, "
            "o cuando necesite gestionar una incidencia o trámite que requiera atención personal."
        )
    )
    async def solicitar_operador_humano(
        self,
        motivo: str = "Solicitud de atención con operador humano",
    ) -> str:
        """Publica la sala actual y el resumen anonimizado en la cola en vivo del panel para que un operador entre."""
        sala = (self._sala_actual or "").strip()
        logger.info(f"[TOOL] solicitar_operador_humano -> sala='{sala}', motivo='{motivo}'")

        if not sala or sala == "consola-local":
            return (
                "En este modo de consola local no hay operadores conectados. "
                "Indica al ciudadano que puede llamar a las oficinas de Logroño Deporte en el 941, 27, 70, 55 "
                "o al 010 para hablar con una persona."
            )

        resumen = _recoger_resumen_turnos(self)
        verificado = bool(self.sesion_abonado.get("verificado"))
        solicitud = await asyncio.to_thread(
            crear_solicitud_transferencia,
            sala,
            motivo,
            resumen,
            verificado,
        )
        self._transferencia_solicitada = True
        return (
            f"Transferencia asistida registrada ({solicitud['transfer_id']}). "
            "Informa al ciudadano en una sola frase breve y amable de que acabas de pasar su llamada "
            "y el resumen de su consulta a un operador de Logroño Deporte, y pídele que permanezca en la línea un instante. "
            "NO llames a finalizar_llamada."
        )

    @function_tool(
        description=(
            "Finaliza y cuelga la llamada telefónica de forma limpia. "
            "Úsala ÚNICAMENTE cuando el usuario se despida claramente (ej: 'adiós', 'hasta luego', "
            "'nada más, muchas gracias por todo') indicando que ya ha terminado todas sus consultas."
        )
    )
    async def finalizar_llamada(self) -> str:
        """Cierra la sesión de voz tras permitir que el agente pronuncie la despedida final."""
        logger.info("[TOOL] finalizar_llamada -> Solicitud de fin de llamada recibida.")
        if getattr(self, "session", None) is not None and not self._cierre_programado:
            self._cierre_programado = True
            asyncio.create_task(_cerrar_tras_despedida(self))
        return (
            "Llamada programada para finalizar. "
            "Despídete ahora del usuario con una sola frase breve y amable en nombre de Logroño Deporte."
        )


__all__ = ["LogronoDeporteTools"]
