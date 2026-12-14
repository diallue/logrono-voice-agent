import asyncio
import base64

import pytest
from fastapi.testclient import TestClient

from analitica_y_datos.anonimizador_rgpd import anonimizar_texto
from analitica_y_datos.batch_analitico import (
    _analizar_con_gemini,
    _analizar_por_reglas_locales,
)
from datos_web import ubicaciones as mod_ubi
from panel_administracion import app as mod_app
from tools import LogronoDeporteTools
from tools.tool_conocimiento_web import _resolver_consulta

# --- 1. INTEGRIDAD Y DESAMBIGUACIÓN DE LAS 35 INSTALACIONES ---

def test_catalogo_35_instalaciones_integro_y_sin_abreviaturas():
    mod_ubi.limpiar_cache_ubicaciones()
    catalogo = mod_ubi.cargar_ubicaciones()
    assert len(catalogo) == 35

    for item in catalogo:
        assert item.get("nombre", "").strip()
        assert item.get("direccion", "").strip()
        paradas = item.get("paradas_bus") or []
        assert len(paradas) >= 1, f"{item['nombre']} no tiene paradas_bus"
        for p in paradas:
            assert "Prov." not in (p.get("parada") or ""), (
                f"Abreviatura 'Prov.' sin corregir en {item['nombre']}"
            )


def test_buscar_ubicacion_resuelve_todas_las_35_por_nombre_exacto():
    for item in mod_ubi.cargar_ubicaciones():
        encontrada = mod_ubi.buscar_ubicacion(item["nombre"])
        assert encontrada is not None
        assert encontrada["nombre"] == item["nombre"]


@pytest.mark.parametrize(
    "consulta,esperado",
    [
        ("Estadio Las Gaunas", "Estadio M. Las Gaunas"),
        ("Estadio Municipal Las Gaunas", "Estadio M. Las Gaunas"),
        ("C.D.M. Las Gaunas", "C.D.M. Las Gaunas"),
        ("Las Gaunas", "C.D.M. Las Gaunas"),
        ("Piscinas de Varea", "Piscinas M. Varea JL Eguizábal"),
        ("Polideportivo de Varea", "P. M. de Varea"),
        ("Campo de fútbol de Varea", "Campo de fútbol de Varea"),
        ("Campo de Golf", "Campo de Golf de Logroño"),
        ("Vélez de Guevara", "P. M. Vélez de Guevara"),
        ("Frontón El Revellín", "Frontón M. El Revellín"),
    ],
)
def test_buscar_ubicacion_desambiguacion_critica(consulta, esperado):
    res = mod_ubi.buscar_ubicacion(consulta)
    assert res is not None
    assert res["nombre"] == esperado


@pytest.mark.parametrize(
    "consulta_ajena",
    [
        "Estadio Inventado",
        "Estadio de Logroño",
        "Frontón Adarraga",
        "Palacio de los Deportes",
        "Polideportivo Universitario",
        "",
    ],
)
def test_buscar_ubicacion_rechaza_centros_inexistentes_o_ajenos(consulta_ajena):
    assert mod_ubi.buscar_ubicacion(consulta_ajena) is None


def test_formatear_ubicacion_voz_sin_urbano_y_tool_ubicacion():
    golf = mod_ubi.buscar_ubicacion("Campo de Golf")
    texto_golf = mod_ubi.formatear_ubicacion_voz(golf)
    assert "En autobús, te dejan cerca:" in texto_golf
    assert "autobús urbano" not in texto_golf

    gaunas = mod_ubi.buscar_ubicacion("C.D.M. Las Gaunas")
    texto_gaunas = mod_ubi.formatear_ubicacion_voz(gaunas)
    assert "parada provisional" in texto_gaunas

    herramientas = LogronoDeporteTools()
    res_ok = asyncio.run(herramientas.obtener_ubicacion_instalacion("Lobete"))
    assert "Lobete" in res_ok and "En autobús, te dejan cerca:" in res_ok

    res_ko = asyncio.run(herramientas.obtener_ubicacion_instalacion("Frontón Adarraga"))
    assert "No figura ninguna instalación municipal" in res_ko
    assert "941 27 70 55" in res_ko


# --- 2. SINÓNIMOS, RGPD (IBAN + 717003717) Y ANALÍTICA BATCH ---

def test_conocimiento_web_expande_sinonimos_gimnasio_y_sauna():
    res_gym = _resolver_consulta("cuanto vale el gimnasio")
    assert "14,50" in res_gym or "MUSCULACION" in res_gym.upper()

    res_sauna = _resolver_consulta("precio de la sauna")
    assert "HIDROTERMAL" in res_sauna.upper()


def test_rgpd_enmascara_iban_y_respeta_telefonos_publicos_ampliados():
    texto = (
        "Mi cuenta es ES91 2100 0418 4502 0005 1332 y la otra ES7620770024003102575766. "
        "Mi móvil es 654 123 456. Llama al 717 003 717, al 941 26 30 92, al 941 21 78 40 o al 941 51 13 60."
    )
    limpio = anonimizar_texto(texto)
    assert limpio.count("[IBAN_PROTEGIDO]") == 2
    assert "ES91" not in limpio and "ES76" not in limpio
    assert "[TELEFONO_PROTEGIDO]" in limpio
    assert "654 123 456" not in limpio
    for tel_publico in ("717 003 717", "941 26 30 92", "941 21 78 40", "941 51 13 60"):
        assert tel_publico in limpio


def test_batch_detecta_abandono_sin_usuario_y_ubicaciones_locales():
    sesion_doble_saludo = {
        "session_id": "ses_test_abandono",
        "dialogo": [
            {"rol": "agente", "texto": "Hola, bienvenido a Logroño Deporte."},
            {"rol": "agente", "texto": "Hola, dime en qué te puedo ayudar."},
        ],
        "herramientas_usadas": [],
    }
    res_ab = _analizar_con_gemini(sesion_doble_saludo, cliente=None)
    assert res_ab["categoria_principal"] == "Llamada sin consulta"
    assert res_ab["resuelta"] is False

    sesion_bus = {
        "dialogo": [{"rol": "usuario", "texto": "¿Qué parada de autobús deja cerca?"}],
        "herramientas_usadas": ["obtener_ubicacion_instalacion"],
    }
    res_bus = _analizar_por_reglas_locales(sesion_bus)
    assert res_bus["categoria_principal"] == "Instalaciones y Aforos"


# --- 3. SEGURIDAD DEL PANEL (/health, HTTPBasic Y RATE LIMIT) ---

def _header_basic(usuario: str, clave: str) -> dict[str, str]:
    token = base64.b64encode(f"{usuario}:{clave}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def test_panel_health_y_llamar_publicos_con_auth_activa(monkeypatch):
    monkeypatch.setenv("PANEL_USER", "admin_tfg")
    monkeypatch.setenv("PANEL_PASSWORD", "clave_super_segura")
    client = TestClient(mod_app.app)

    assert client.get("/health").status_code == 200
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/llamar").status_code == 200

    assert client.get("/").status_code == 401
    assert client.get("/api/resumen").status_code == 401
    assert client.get("/api/resumen", headers=_header_basic("admin_tfg", "incorrecta")).status_code == 401

    resp_ok = client.get("/api/conocimiento", headers=_header_basic("admin_tfg", "clave_super_segura"))
    assert resp_ok.status_code == 200


def test_api_livekit_token_aplica_rate_limit_por_ip(monkeypatch):
    monkeypatch.setenv("LIVEKIT_URL", "wss://demo.livekit.cloud")
    monkeypatch.setenv("LIVEKIT_API_KEY", "APIkeyTest123456")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "SecretMuyLargoParaFirmarJWTLiveKit123456")
    mod_app._HISTORIAL_TOKENS_IP.clear()

    client = TestClient(mod_app.app)
    headers = {"x-forwarded-for": "198.51.100.42"}

    try:
        for _ in range(mod_app._RATE_LIMIT_MAX_LLAMADAS):
            r = client.get("/api/livekit-token", headers=headers)
            assert r.status_code == 200
            datos = r.json()
            assert datos["url"] == "wss://demo.livekit.cloud"
            assert datos["token"]
            assert datos["room"].startswith("web-demo-")

        r_bloqueada = client.get("/api/livekit-token", headers=headers)
        assert r_bloqueada.status_code == 429
    finally:
        mod_app._HISTORIAL_TOKENS_IP.clear()