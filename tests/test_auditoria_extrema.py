import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import analitica_y_datos.batch_analitico as mod_batch
import analitica_y_datos.database as mod_db
import datos_web.buscador_web as mod_bweb
import datos_web.procesador_archivos as mod_proc
import tools.tool_conocimiento_web as mod_web
import tools.tool_instalaciones as mod_inst
import tools.tool_valoraciones as mod_val
from analitica_y_datos.anonimizador_rgpd import anonimizar_texto
from datos_web.buscador_local import buscar_en_md_locales
from datos_web.ubicaciones import buscar_ubicacion
from tools import LogronoDeporteTools


def test_cache_aforo_gimnasios_sirve_segunda_llamada_sin_fallback(monkeypatch):
    html_simulado = (
        "<div>Sala de musculación - Lobete<br>Miércoles<br>"
        "11:00 12 plazas ocupadas de 50 totales</div>"
    )
    llamadas = {"n": 0}

    def fake_get(*args, **kwargs):
        llamadas["n"] += 1
        return MagicMock(status_code=200, text=html_simulado)

    monkeypatch.setattr(mod_inst.requests, "get", fake_get)
    mod_inst._CACHE_AFORO.update({"ts": 0.0, "fn": None, "coincidencias": []})

    r1 = mod_inst._obtener_ocupacion_gimnasios_vivo("Lobete")
    r2 = mod_inst._obtener_ocupacion_gimnasios_vivo("Lobete")

    assert "12 plazas ocupadas de 50" in r1
    assert "38 plazas libres" in r2
    assert "no está disponible" not in r2
    assert llamadas["n"] == 1


def test_cache_gateway_evita_peticiones_duplicadas_y_desambigua_homonimos(monkeypatch):
    llamadas = []

    def fake_get(url, params=None, **kwargs):
        llamadas.append((url, params))
        if url.endswith("/instalacion/search"):
            data = [
                {"codigo": 3, "nombre": "C.D.M. Las Gaunas"},
                {"codigo": 41, "nombre": "Estadio M. Las Gaunas"},
                {"codigo": 4, "nombre": "C.D.M. Lobete"},
            ]
            return MagicMock(status_code=200, text=json.dumps(data), json=lambda: data)
        cursos = [
            {
                "descripcion_actividad": "Natación",
                "descripcion_instalacion": "C.D.M. Lobete",
                "lunes": True,
                "hora_inicio": "10:00",
                "hora_fin": "11:00",
            }
        ]
        return MagicMock(status_code=200, text=json.dumps(cursos), json=lambda: cursos)

    monkeypatch.setattr(mod_inst.requests, "get", fake_get)
    mod_inst._CACHE_GATEWAY.clear()

    r1 = mod_inst._consultar_instalacion_gateway("https://gw.test", "Lobete")
    assert "C.D.M. Lobete" in r1
    assert len(llamadas) == 2

    r2 = mod_inst._consultar_instalacion_gateway("https://gw.test", "Lobete")
    assert "C.D.M. Lobete" in r2
    assert len(llamadas) == 2

    r_ambig = mod_inst._consultar_instalacion_gateway("https://gw.test", "Las Gaunas")
    assert "varias instalaciones" in r_ambig
    assert "C.D.M. Las Gaunas" in r_ambig
    assert "Estadio M. Las Gaunas" in r_ambig


def test_cumple_filtros_franja_manana_con_ene():
    curso_tarde = {
        "descripcion_instalacion": "C.D.M. Lobete",
        "lunes": True,
        "hora_inicio": "19:00",
        "hora_fin": "20:00",
    }
    curso_manana = {
        "descripcion_instalacion": "C.D.M. Lobete",
        "lunes": True,
        "hora_inicio": "09:15",
        "hora_fin": "10:15",
    }

    assert mod_inst._cumple_filtros(curso_tarde, franja="mañana") is False
    assert mod_inst._cumple_filtros(curso_manana, franja="mañana") is True
    assert mod_inst._cumple_filtros(curso_tarde, franja="tarde") is True
    assert mod_inst._cumple_filtros(curso_manana, franja="tarde") is False


def test_buscador_local_no_regala_bonus_sin_coincidencias_y_activa_nivel_2(monkeypatch):
    pts, bloques = buscar_en_md_locales(["HELICOPTEROS", "ZZZZZZ"], ["HELICO", "ZZZZZZ"])
    assert pts == 0
    assert bloques == []

    vivo_llamado = []
    monkeypatch.setattr(mod_bweb, "buscar_en_web_en_vivo", lambda q, p: vivo_llamado.append(q) or [])
    monkeypatch.setattr(mod_web, "buscar_en_web_en_vivo", lambda q, p: vivo_llamado.append(q) or [])

    res = mod_web._resolver_consulta("teletransporte cuantico marciano")
    assert len(vivo_llamado) == 1
    assert "AVISO OFICIAL" in res


@pytest.mark.parametrize(
    "consulta_invalida",
    [
        "Pista de esquí",
        "gimnasio",
        "c/ albia de castro",
        "calle mayor 10",
        "piscina",
    ],
)
def test_ubicaciones_rechaza_falsos_positivos_por_subcadena_o_ruido(consulta_invalida):
    assert buscar_ubicacion(consulta_invalida) is None


def test_ubicaciones_mantiene_pista_de_hielo_en_lobete():
    res = buscar_ubicacion("donde esta la pista de hielo")
    assert res is not None
    assert res["nombre"] == "C.D.M. Lobete"


def test_rgpd_casos_extremos_voz_y_whitelist_whatsapp():
    texto = (
        "DNI deletreado 1, 6, 6, 0, 7, 7, 6, 4, Q. "
        "Móvil con comas 612, 34, 56, 78 y fijo Rioja 841 12 34 56. "
        "IBAN espaciado ES 91 2100 0418 4502 0005 1332 y tarjeta 4532 1234 5678 9012. "
        "WhatsApp oficial 602 260 182, oficinas 941, 27, 70, 55 y correo info@sub.logronodeporte.es."
    )
    limpio = anonimizar_texto(texto)

    assert "[DNI_PROTEGIDO]" in limpio
    assert "612" not in limpio
    assert "841" not in limpio
    assert limpio.count("[TELEFONO_PROTEGIDO]") == 2
    assert "[IBAN_PROTEGIDO]" in limpio
    assert "[TARJETA_PROTEGIDA]" in limpio
    assert "4532" not in limpio
    assert "602 260 182" in limpio
    assert "941, 27, 70, 55" in limpio
    assert "info@sub.logronodeporte.es" in limpio


def test_database_concurrencia_sin_perdidas_y_respaldo_si_corrupto(monkeypatch, tmp_path):
    monkeypatch.setattr(mod_db, "RUTA_DATOS_LOCALES", tmp_path)
    monkeypatch.setattr(mod_db, "ARCHIVO_SESIONES", tmp_path / "sesiones.json")
    monkeypatch.setattr(mod_db, "_obtener_coleccion_mongo_sync", lambda _: None)

    async def lanzar_15():
        tareas = [
            mod_db.guardar_sesion_llamada_db(
                sala=f"sala-{i}",
                inicio_iso="2026-12-16T10:00:00",
                duracion_seg=12.0,
                turnos_dialogo=[{"rol": "usuario", "texto": f"Consulta {i}", "hora": "10:00:01"}],
                herramientas_usadas=[],
            )
            for i in range(15)
        ]
        await asyncio.gather(*tareas)

    asyncio.run(lanzar_15())
    guardadas = json.loads((tmp_path / "sesiones.json").read_text(encoding="utf-8"))
    assert len(guardadas) == 15

    (tmp_path / "sesiones.json").write_text('[{"session_id":"roto" CORRUPTO', encoding="utf-8")
    asyncio.run(
        mod_db.guardar_sesion_llamada_db(
            sala="sala-nueva",
            inicio_iso="2026-12-16T10:05:00",
            duracion_seg=5.0,
            turnos_dialogo=[{"rol": "usuario", "texto": "Hola", "hora": "10:05:01"}],
            herramientas_usadas=[],
        )
    )
    backups = list(tmp_path.glob("sesiones.corrupt.*.bak"))
    assert len(backups) == 1


def test_valoraciones_valida_rango_comentario_y_no_expone_dni(monkeypatch):
    guardadas = []

    async def fake_guardar(**kwargs):
        guardadas.append(kwargs)
        return {"valoracion_id": "val_x"}

    monkeypatch.setattr(mod_val, "_post_valoracion", lambda *a, **kw: False)
    monkeypatch.setattr(mod_val, "guardar_valoracion_db", fake_guardar)

    tools = LogronoDeporteTools()
    tools.sesion_abonado = {"verificado": True, "dni": "16607764Q", "dni_voz": "", "cursos": ""}

    for nota_mala in (0, -3, 6, 99):
        res = asyncio.run(tools.registrar_valoracion(nota_mala, "Motivo"))
        assert "FUERA DE RANGO" in res

    res_vacio = asyncio.run(tools.registrar_valoracion(4, "   "))
    assert "FALTA EL MOTIVO" in res_vacio
    assert len(guardadas) == 0

    res_ok = asyncio.run(tools.registrar_valoracion(5, "Todo perfecto", "C.D.M. Lobete", "Natación"))
    assert "16607764Q" not in res_ok
    assert len(guardadas) == 1


def test_batch_analitico_valida_json_incompleto_de_gemini(monkeypatch):
    class _FakeBadModels:
        def generate_content(self, **kwargs):
            return SimpleNamespace(text="{}")

    fake_cli = SimpleNamespace(models=_FakeBadModels())
    sesion = {
        "session_id": "ses_incompleta",
        "dialogo": [
            {"rol": "agente", "texto": "Hola"},
            {"rol": "usuario", "texto": "¿Cuánto cuesta el abono anual?"},
        ],
        "herramientas_usadas": [],
    }
    res = mod_batch._analizar_con_gemini(sesion, fake_cli)
    assert res["procesado"] is True
    assert "categoria_principal" in res
    assert "intencion" in res
    assert "resuelta" in res
    assert "friccion_detectada" in res


def test_procesador_csv_delimitador_espanol_punto_y_coma():
    csv_es = b"Centro;Precio\nLobete;4,90\n"
    md = mod_proc.extraer_markdown_de_csv(csv_es, "tarifas.csv")
    assert "| Centro | Precio |" in md
    assert "| Lobete | 4,90 |" in md
