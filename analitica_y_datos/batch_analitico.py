import json
import logging
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

_MODELOS_BATCH = ("gemini-3.8-flash", "gemini-3.8-flash", "gemini-3.5-flash-lite")


RUTA_RAIZ = Path(__file__).resolve().parent.parent
if str(RUTA_RAIZ) not in sys.path:
    sys.path.insert(0, str(RUTA_RAIZ))

from analitica_y_datos.database import (
    actualizar_analitica_sesion_db,
    obtener_sesiones_guardadas,
)

load_dotenv(RUTA_RAIZ / ".env", override=True)
logger = logging.getLogger("analitica_nocturna")


class ResultadoAnaliticaIA(BaseModel):
    categoria_principal: str = Field(
        description=(
            "Una de estas 7 categorías exactas: 'Tarifas y Abonos', 'Reservas y Localizador', "
            "'Actividades e Inscripciones', 'Instalaciones y Aforos', 'Trámites y Oficinas', "
            "'Cursos por DNI y Valoraciones', 'Derivación a Operador Humano'."
        )
    )
    intencion: str = Field(description="Resumen en una frase breve de qué quería consultar el usuario.")
    resuelta: bool = Field(description="True si el agente respondió con el dato concreto o transfirió correctamente a un operador humano; False si no disponía del dato o remitió al teléfono.")
    friccion_detectada: bool = Field(description="True si hubo errores de transcripción por voz, negaciones ('no, no') o fallos al dictar el DNI.")
    tags: list[str] = Field(description="Entre 1 y 4 palabras clave en minúsculas sobre los temas tratados.")


def _analizar_por_reglas_locales(sesion: dict) -> dict:
    texto_completo = " ".join(t.get("texto", "").lower() for t in sesion.get("dialogo", []))
    texto_usuario = " ".join(
        t.get("texto", "").lower() for t in sesion.get("dialogo", []) if t.get("rol") == "usuario"
    )
    herramientas = sesion.get("herramientas_usadas", [])

    if "solicitar_operador_humano" in herramientas:
        return {
            "procesado": True,
            "categoria_principal": "Derivación a Operador Humano",
            "intencion": "Solicitud de transferencia a un operador humano",
            "resuelta": True,
            "friccion_detectada": False,
            "tags": ["operador", "transferencia"],
        }

    if "consultar_cursos_abonado" in herramientas or "registrar_valoracion" in herramientas or "dni" in texto_completo:
        categoria = "Cursos por DNI y Valoraciones"
    elif "consultar_ocupacion_gimnasios" in herramientas or "obtener_info_instalacion" in herramientas or "obtener_ubicacion_instalacion" in herramientas or any(p in texto_usuario for p in ("lobete", "ribera", "gaunas", "norias", "gimnasio", "aforo", "hielo", "hidrotermal")):
        categoria = "Instalaciones y Aforos"
    elif "buscar_actividad_deportiva" in herramientas or any(p in texto_usuario for p in ("pilates", "zumba", "natacion", "carta", "inscri")):
        categoria = "Actividades e Inscripciones"
    elif any(p in texto_usuario for p in ("localizador", "reserva", "anular", "cancelar")):
        categoria = "Reservas y Localizador"
    elif any(p in texto_usuario for p in ("oficina", "chiribitas", "cuenta", "banco", "sepa", "tramite")):
        categoria = "Trámites y Oficinas"
    else:
        categoria = "Tarifas y Abonos"

    resuelta = not any(
        frase in texto_completo
        for frase in ("no dispongo", "no se ha encontrado", "problema técnico")
    )
    friccion = any(
        frase in texto_completo
        for frase in ("no, no", "fallo", "incompleto", "no me aparecen cursos")
    )

    return {
        "procesado": True,
        "categoria_principal": categoria,
        "intencion": f"Consulta telefónica sobre {categoria.lower()}",
        "resuelta": resuelta,
        "friccion_detectada": friccion,
        "tags": [categoria.split()[0].lower()],
    }


def _crear_cliente_genai(api_key: str) -> genai.Client:
    """Crea el cliente de Gemini con timeout HTTP de 15 s (compatible con mocks de pytest)."""
    try:
        return genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=15_000),
        )
    except TypeError:
        return genai.Client(api_key=api_key)


def _analizar_con_gemini(sesion: dict, cliente: genai.Client | None) -> dict:
    turnos = sesion.get("dialogo", [])
    turnos_usuario = [
        t for t in turnos
        if t.get("rol") == "usuario" and str(t.get("texto", "")).strip()
    ]
    if len(turnos) <= 1 or not turnos_usuario:
        return {
            "procesado": True,
            "categoria_principal": "Llamada sin consulta",
            "intencion": "El usuario colgó durante el saludo inicial.",
            "resuelta": False,
            "friccion_detectada": False,
            "tags": ["abandono_inicial"],
        }

    if cliente is None:
        return _analizar_por_reglas_locales(sesion)

    transcripcion = "\n".join(f"{t.get('rol', '').upper()}: {t.get('texto', '')}" for t in turnos)
    prompt = (
        "Analiza la siguiente transcripción anonimizada de una llamada a Logroño Deporte.\n"
        f"Herramientas invocadas: {sesion.get('herramientas_usadas', [])}\n\n"
        f"TRANSCRIPCIÓN:\n{transcripcion}"
    )

    for intento, modelo in enumerate(_MODELOS_BATCH):
        try:
            respuesta = cliente.models.generate_content(
                model=modelo,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=ResultadoAnaliticaIA,
                    temperature=0.0,
                ),
            )
            datos_crudos = json.loads(respuesta.text or "{}")
            validado = ResultadoAnaliticaIA.model_validate(datos_crudos).model_dump()
            if "solicitar_operador_humano" in sesion.get("herramientas_usadas", []):
                validado["categoria_principal"] = "Derivación a Operador Humano"
                validado["resuelta"] = True
            validado["procesado"] = True
            time.sleep(0.5)
            return validado
        except Exception as e:
            err = str(e).lower()
            es_temporal = any(k in err for k in ("503", "429", "timeout", "timed out", "deadline", "unavailable"))
            if es_temporal and intento < len(_MODELOS_BATCH) - 1:
                espera = 2 ** intento
                logger.warning(f"API ocupada en {sesion.get('session_id')} ({modelo}), reintentando en {espera}s...")
                time.sleep(espera)
                continue
            logger.warning(f"Usando análisis por reglas locales para {sesion.get('session_id')} ({e})")
            break

    return _analizar_por_reglas_locales(sesion)


def ejecutar_batch_nocturno(forzar_reprocesado: bool = False) -> int:
    sesiones = obtener_sesiones_guardadas()
    if not sesiones:
        logger.info("No hay sesiones registradas todavía.")
        return 0

    api_key = os.getenv("GOOGLE_API_KEY", "").strip()
    cliente = _crear_cliente_genai(api_key) if api_key else None

    procesadas_ahora = 0
    for sesion in sesiones:
        ya_procesada = sesion.get("analitica_ia", {}).get("procesado", False)
        if ya_procesada and not forzar_reprocesado:
            continue

        resultado = _analizar_con_gemini(sesion, cliente)
        actualizar_analitica_sesion_db(sesion["session_id"], resultado)
        procesadas_ahora += 1
        logger.info(
            f"[BATCH OK] {sesion.get('session_id')} -> Categoría: '{resultado['categoria_principal']}' | "
            f"Intención: '{resultado['intencion']}' | Resuelta: {resultado['resuelta']} | "
            f"Fricción: {resultado['friccion_detectada']}"
        )

    return procesadas_ahora
