import asyncio
import logging
import os

import requests
import urllib3
from livekit.agents import function_tool

from analitica_y_datos.anonimizador_rgpd import anonimizar_texto
from analitica_y_datos.database import guardar_valoracion_db

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger("tools.valoraciones")


def _post_valoracion(
    base_url: str,
    puntuacion: int,
    comentario: str,
    instalacion: str = "",
    actividad: str = "",
    dni: str = "",
) -> bool:
    """Envía la petición POST al servidor de valoraciones con el contexto disponible."""
    url = f"{base_url.rstrip('/')}/api/valoraciones"
    payload: dict[str, str | int] = {
        "puntuacion": puntuacion,
        "comentario": comentario,
    }
    if instalacion:
        payload["instalacion"] = instalacion
    if actividad:
        payload["actividad"] = actividad
    if dni:
        payload["dni"] = dni

    response = requests.post(url, json=payload, timeout=4, verify=False)
    return response.status_code in (200, 201)


class ToolValoraciones:
    @function_tool(
        description=(
            "Registra en el sistema una valoración, puntuación u opinión del usuario "
            "sobre las instalaciones, monitores, cursos o servicios de Logroño Deporte."
        )
    )
    async def registrar_valoracion(
        self,
        puntuacion: int,
        comentario: str,
        instalacion: str = "",
        actividad: str = "",
    ) -> str:
        """
        Args:
            puntuacion: Nota numérica del 1 al 5 otorgada por el usuario.
            comentario: Opinión o motivo de la valoración explicado por el usuario.
            instalacion: Instalación deportiva valorada si la menciona (ej: C.D.M. Lobete, La Ribera).
            actividad: Curso o actividad valorada si la menciona (ej: Pilates, Ciclo Indoor).
        """
        try:
            nota = int(puntuacion)
        except (TypeError, ValueError):
            nota = 0

        if not (1 <= nota <= 5):
            return (
                "PUNTUACIÓN FUERA DE RANGO: la valoración debe ser un número entero del 1 al 5. "
                "No se ha guardado nada; pregunta al usuario qué nota del 1 al 5 desea dar."
            )

        comentario_limpio = (comentario or "").strip()
        if not comentario_limpio:
            return (
                "FALTA EL MOTIVO DE LA VALORACIÓN: no se ha guardado nada todavía. "
                "Pregunta brevemente al usuario qué comentario o motivo quiere añadir a su puntuación."
            )

        sesion = getattr(self, "sesion_abonado", {})
        dni_sesion = str(sesion.get("dni", "")) if sesion.get("verificado") else ""

        etiquetas: list[str] = []
        if instalacion:
            etiquetas.append(f"Instalación: {instalacion}")
        if actividad:
            etiquetas.append(f"Actividad: {actividad}")
        if dni_sesion:
            etiquetas.append(f"DNI: {dni_sesion}")

        comentario_enriquecido = (
            f"{comentario_limpio} [{' | '.join(etiquetas)}]" if etiquetas else comentario_limpio
        )

        logger.info(
            f"[TOOL] registrar_valoracion -> nota={nota}/5 | inst='{instalacion}' | act='{actividad}' | "
            f"dni_verificado={bool(dni_sesion)} | comentario='{anonimizar_texto(comentario_limpio)}'"
        )
        valoracion_url = os.getenv("VALORACION_API_URL", "https://valoracion-api.logronodeporte.es")

        exito = False
        try:
            exito = await asyncio.to_thread(
                _post_valoracion,
                valoracion_url,
                nota,
                comentario_enriquecido,
                instalacion,
                actividad,
                dni_sesion,
            )
        except Exception as e:
            logger.warning(f"No se pudo conectar con API Valoraciones ({e}). Confirmando en modo local.")

        await guardar_valoracion_db(
            puntuacion=nota,
            comentario=comentario_limpio,
            instalacion=instalacion,
            actividad=actividad,
            dni=dni_sesion,
            enviada_api_oficial=exito,
        )

        contexto = f" para {actividad} en {instalacion}".strip() if (actividad and instalacion) else (
            f" sobre {instalacion or actividad}" if (instalacion or actividad) else ""
        )

        if exito:
            logger.info("Valoración guardada en el servidor correctamente.")
            return f"Valoración de {nota} sobre 5 registrada con éxito{contexto}. Agradece al usuario su opinión."

        return (
            f"Valoración de {nota} sobre 5 registrada correctamente{contexto}. "
            "Confirma al usuario que su opinión ha quedado guardada y dale las gracias."
        )
