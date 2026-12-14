import asyncio
import logging
import os
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from google.genai import types
from livekit import agents, rtc
from livekit.agents import Agent, AgentServer, AgentSession
from livekit.plugins import google

from analitica_y_datos.database import guardar_sesion_llamada_db
from prompts import GREETING_MESSAGE, obtener_instrucciones_con_fecha
from tools import LogronoDeporteTools

load_dotenv(dotenv_path=Path(__file__).parent / ".env", override=True)

logger = logging.getLogger("logrono-voice-agent")
logger.setLevel(logging.INFO)


def _extraer_turnos_ordenados(session: AgentSession, respaldo: list[dict]) -> list[dict]:
    """Extrae el diálogo desde el historial real de LiveKit respetando el orden cronológico."""
    items = getattr(getattr(session, "history", None), "items", None) or []
    turnos: list[dict] = []

    for item in items:
        rol_raw = getattr(item, "role", "")
        if rol_raw not in ("user", "assistant"):
            continue
        texto = (getattr(item, "text_content", None) or "").strip()
        if not texto or texto == "Hola, acabo de llamar.":
            continue
        ts = getattr(item, "created_at", None)
        hora = (
            datetime.fromtimestamp(ts).strftime("%H:%M:%S")
            if isinstance(ts, (int, float)) and ts > 0
            else datetime.now().strftime("%H:%M:%S")
        )
        turnos.append({
            "rol": "usuario" if rol_raw == "user" else "agente",
            "texto": texto,
            "hora": hora,
        })

    return turnos if turnos else respaldo


class Assistant(Agent, LogronoDeporteTools):
    def __init__(self) -> None:
        super().__init__(instructions=obtener_instrucciones_con_fecha())
        LogronoDeporteTools.__init__(self)

    async def on_enter(self) -> None:
        logger.info("Agente conectado a la sala. Generando saludo y menú inicial...")
        await asyncio.sleep(0.5)
        await self.session.generate_reply(
            user_input="Hola, acabo de llamar.",
            instructions=f"Saluda al usuario inmediatamente diciendo exactamente este mensaje completo: '{GREETING_MESSAGE}'",
        )


server = AgentServer()


@server.rtc_session()
async def my_agent(ctx: agents.JobContext):
    logger.info(f"Nueva solicitud de sala recibida: {ctx.room.name}")

    inicio_timestamp = time.time()
    inicio_iso = datetime.now().isoformat(timespec="seconds")
    turnos_respaldo: list[dict] = []
    herramientas_usadas: list[str] = []

    asistente = Assistant()
    instrucciones_actuales = obtener_instrucciones_con_fecha()

    session = AgentSession(
        llm=google.realtime.RealtimeModel(
            model="gemini-3.8-live",
            api_version="v1alpha",
            api_key=os.getenv("GOOGLE_API_KEY", "").strip(),
            voice="Puck",
            language="es-ES",
            temperature=0.2,
            instructions=instrucciones_actuales,
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_LOW,
                    end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_LOW,
                    prefix_padding_ms=250,
                    silence_duration_ms=900,
                )
            ),
        ),
    )

    @session.on("conversation_item_added")
    def on_conversation_item(event):
        texto = getattr(event.item, "text_content", None)
        if not texto or texto.strip() == "Hola, acabo de llamar.":
            return
        rol = "usuario" if getattr(event.item, "role", "") == "user" else "agente"
        turnos_respaldo.append({
            "rol": rol,
            "texto": texto.strip(),
            "hora": datetime.now().strftime("%H:%M:%S"),
        })

    @session.on("function_tools_executed")
    def on_tools_executed(event):
        for fc in event.function_calls:
            if fc.name not in herramientas_usadas:
                herramientas_usadas.append(fc.name)

    async def guardar_al_finalizar() -> None:
        duracion = time.time() - inicio_timestamp
        turnos_finales = _extraer_turnos_ordenados(session, turnos_respaldo)
        if not turnos_finales:
            logger.info(f"[DB] Sesión vacía en {ctx.room.name} ({duracion:.1f}s) descartada.")
            return

        dni_actual = (
            str(asistente.sesion_abonado.get("dni", ""))
            if asistente.sesion_abonado.get("verificado")
            else ""
        )

        await guardar_sesion_llamada_db(
            sala=ctx.room.name or "consola-local",
            inicio_iso=inicio_iso,
            duracion_seg=duracion,
            turnos_dialogo=turnos_finales,
            herramientas_usadas=herramientas_usadas,
            dni_verificado=dni_actual,
        )

    ctx.add_shutdown_callback(guardar_al_finalizar)

    @ctx.room.on("sip_dtmf_received")
    def on_dtmf_received(dtmf: rtc.SipDTMF):
        if dtmf.digit:
            logger.info(f"[DTMF] Tecla pulsada por el usuario: '{dtmf.digit}'")
            asyncio.create_task(
                session.generate_reply(
                    user_input=f"He pulsado la tecla {dtmf.digit} del menú.",
                    instructions=f"El usuario acaba de pulsar la opción {dtmf.digit} del menú inicial. Atiéndele según esa opción.",
                )
            )

    await session.start(
        room=ctx.room,
        agent=asistente,
    )


if __name__ == "__main__":
    agents.cli.run_app(server)