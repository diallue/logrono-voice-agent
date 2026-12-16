import asyncio
import logging
import os
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from google.genai import types
from livekit import agents, rtc
from livekit.agents import Agent, AgentServer, AgentSession, RoomInputOptions
from livekit.plugins import deepgram, google, noise_cancellation, silero

from analitica_y_datos.database import guardar_sesion_llamada_db
from prompts import GREETING_MESSAGE, obtener_instrucciones_con_fecha
from tools import LogronoDeporteTools

load_dotenv(dotenv_path=Path(__file__).parent / ".env", override=True)

logger = logging.getLogger("logrono-voice-agent")
logger.setLevel(logging.INFO)

_KEYTERMS_LOGRONO = [
    "Logroño Deporte", "Lobete", "C.D.M.", "CDM", "La Ribera", "Las Gaunas",
    "Gaunas", "Las Norias", "Pradoviejo", "Varea", "El Cortijo", "La Grajera",
    "Chiribitas", "Titín III", "El Revellín", "Valdegastea", "Murrieta",
    "Espartero", "Gonzalo de Berceo", "Vélez de Guevara", "pista de hielo",
    "piscina", "natación", "hidrotermal", "musculación", "localizador",
    "monoparental", "anular", "cancelar", "SEPA",
]


def _parsear_velocidad_tts(valor_raw: str | None) -> float:
    """Convierte GOOGLE_TTS_SPEED de forma segura (acepta coma decimal y acota entre 0.5 y 1.5)."""
    texto = (valor_raw or "").strip().replace(",", ".")
    if not texto:
        return 1.0
    try:
        velocidad = float(texto)
    except ValueError:
        logger.warning(f"GOOGLE_TTS_SPEED inválido ('{valor_raw}'); usando 1.0.")
        return 1.0
    return max(0.5, min(1.5, velocidad))


def _resolver_credenciales_google_tts() -> str | None:
    """Localiza google-tts-key.json tanto en local (Windows) como en Docker."""
    ruta_env = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    if ruta_env and Path(ruta_env).is_file():
        return ruta_env
    ruta_local = Path(__file__).resolve().parent / "google-tts-key.json"
    if ruta_local.is_file():
        return str(ruta_local)
    return None


def _crear_motor_tts():
    """Usa Google Cloud Chirp 3: HD si hay credenciales; si no, cae a Deepgram Aura-2."""
    creds_google = _resolver_credenciales_google_tts()
    if creds_google:
        voz = os.getenv("GOOGLE_TTS_VOICE", "es-ES-Chirp3-HD-Leda").strip() or "es-ES-Chirp3-HD-Leda"
        velocidad = _parsear_velocidad_tts(os.getenv("GOOGLE_TTS_SPEED"))
        kwargs: dict = {
            "language": "es-ES",
            "voice_name": voz,
            "credentials_file": creds_google,
        }
        if velocidad != 1.0:
            kwargs["speaking_rate"] = velocidad
        return google.TTS(**kwargs), f"Google {voz}"

    tts_model = os.getenv("DEEPGRAM_TTS_MODEL", "aura-2-carina-es").strip() or "aura-2-carina-es"
    logger.warning("No se encontró google-tts-key.json; usando Deepgram Aura-2 como respaldo.")
    return deepgram.TTS(model=tts_model), f"Deepgram {tts_model} (respaldo)"


def _extraer_turnos_ordenados(session: AgentSession, respaldo: list[dict]) -> list[dict]:
    """Reconstruye el diálogo en orden cronológico real desde session.history.items."""
    items = getattr(getattr(session, "history", None), "items", None) or []
    ordenados: list[tuple[float, dict]] = []

    for idx, item in enumerate(items):
        rol_raw = getattr(item, "role", "")
        if rol_raw not in ("user", "assistant"):
            continue
        texto = (getattr(item, "text_content", None) or "").strip()
        if not texto or texto == "Hola, acabo de llamar.":
            continue

        creado = getattr(item, "created_at", None)
        ts = float(creado) if isinstance(creado, (int, float)) else float(idx)
        hora_txt = (
            datetime.fromtimestamp(ts).strftime("%H:%M:%S")
            if isinstance(creado, (int, float)) and ts > 1_000_000
            else datetime.now().strftime("%H:%M:%S")
        )
        ordenados.append((
            ts,
            {
                "rol": "usuario" if rol_raw == "user" else "agente",
                "texto": texto,
                "hora": hora_txt,
            },
        ))

    if ordenados:
        ordenados.sort(key=lambda x: x[0])
        return [turno for _, turno in ordenados]
    return respaldo


def _crear_sesion_voz(modo: str, instrucciones: str) -> AgentSession:
    """Construye la sesión de voz en modo 'modular' (por defecto) o 'realtime'."""
    if modo == "realtime":
        logger.info("[MODO] MULTIMODAL REALTIME (gemini-3.8-live)")
        return AgentSession(
            llm=google.realtime.RealtimeModel(
                model="gemini-3.8-live",
                api_version="v1alpha",
                api_key=os.getenv("GOOGLE_API_KEY", "").strip(),
                voice="Puck",
                language="es-ES",
                temperature=0.2,
                instructions=instrucciones,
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

    llm_model = os.getenv("GEMINI_LLM_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    tts_engine, tts_label = _crear_motor_tts()
    logger.info(f"[MODO] MODULAR STREAMING (BVC + Silero VAD + Nova-3 + {llm_model} + {tts_label})")
    return AgentSession(
        vad=silero.VAD.load(min_silence_duration=0.45),
        stt=deepgram.STT(
            model="nova-3",
            language="es",
            smart_format=True,
            punctuate=True,
            keyterm=_KEYTERMS_LOGRONO,
        ),
        llm=google.LLM(
            model=llm_model,
            api_key=os.getenv("GOOGLE_API_KEY", "").strip(),
            temperature=0.2,
        ),
        tts=tts_engine,
        min_endpointing_delay=0.45,
        max_endpointing_delay=1.5,
        min_interruption_duration=0.4,
        min_interruption_words=1,
        resume_false_interruption=False,
    )


class Assistant(Agent, LogronoDeporteTools):
    def __init__(self, modo: str = "modular") -> None:
        super().__init__(instructions=obtener_instrucciones_con_fecha())
        LogronoDeporteTools.__init__(self)
        self._modo_pipeline = modo

    async def on_enter(self) -> None:
        logger.info("Agente conectado a la sala. Emitiendo saludo inicial...")
        await asyncio.sleep(0.3)
        if self._modo_pipeline == "realtime":
            await self.session.generate_reply(
                user_input="Hola, acabo de llamar.",
                instructions=f"Saluda al usuario diciendo exactamente: '{GREETING_MESSAGE}'",
            )
        else:
            await self.session.say(GREETING_MESSAGE, allow_interruptions=True)


server = AgentServer(num_idle_processes=1)


@server.rtc_session()
async def my_agent(ctx: agents.JobContext):
    logger.info(f"Nueva solicitud de sala recibida: {ctx.room.name}")

    modo = os.getenv("VOICE_PIPELINE_MODE", "modular").strip().lower()
    inicio_timestamp = time.time()
    inicio_iso = datetime.now().isoformat(timespec="seconds")
    turnos_respaldo: list[dict] = []
    herramientas_usadas: list[str] = []

    asistente = Assistant(modo=modo)
    session = _crear_sesion_voz(modo, obtener_instrucciones_con_fecha())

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
        turnos_finales = _extraer_turnos_ordenados(session, turnos_respaldo)
        if not turnos_finales:
            logger.info(f"[SESION] Sala '{ctx.room.name}' cerrada sin turnos. No se guarda en BD.")
            return

        duracion = time.time() - inicio_timestamp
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
            logger.info(f"[DTMF] Tecla pulsada: '{dtmf.digit}'")
            asyncio.create_task(
                session.generate_reply(
                    user_input=f"He pulsado la opción {dtmf.digit} del menú.",
                    instructions=f"Atiende al usuario según la opción {dtmf.digit} del menú inicial.",
                )
            )

    await session.start(
        room=ctx.room,
        agent=asistente,
        room_input_options=RoomInputOptions(
            noise_cancellation=noise_cancellation.BVC(),
        ),
    )


if __name__ == "__main__":
    agents.cli.run_app(server)
