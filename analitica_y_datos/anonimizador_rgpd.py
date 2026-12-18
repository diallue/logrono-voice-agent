import hashlib
import re

_REGEX_IBAN = re.compile(
    r"\bES(?:[\s,\-\.]?\d){22}\b",
    re.IGNORECASE,
)

_REGEX_TARJETA = re.compile(
    r"\b(?:\d{4}[\s\-]){3}\d{4}\b|\b\d{16}\b"
)

_REGEX_DNI_DELETREADO = re.compile(
    r"(?:(?:letra\s+)?[XYZ][,\s]+)?(?:\d[,\s]+){7,8}(?:letra\s+)?[A-Z]\b",
    re.IGNORECASE,
)

_REGEX_DNI_NIE = re.compile(
    r"\b(?:[XYZ][\s\-\.,]{0,3}(?:\d[\s\-\.,]{0,3}){7}|(?:\d[\s\-\.,]{0,3}){8})[A-Z]\b",
    re.IGNORECASE,
)

_TELEFONOS_PUBLICOS_LD = {
    "941277055", "941277001", "941235924", "941490385", "941246182",
    "941253304", "941263092", "941217840", "941511360", "717003717",
    "602260182",
}

_REGEX_TELEFONO = re.compile(
    r"(?:\+34[\s\-\.,]?)?\b([6789]\d{2}(?:[\s\-\.,]+\d{2,3}){2,3}|[6789]\d{8})\b"
)

_DOMINIOS_OFICIALES = (
    "logronodeporte.es",
    "logronodeporte.com",
    "logrono.es",
    "segurosdkv.es",
)

_REGEX_EMAIL = re.compile(r"\b([a-zA-Z0-9_.+-]+@([a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+))\b")


def _reemplazar_telefono(match: re.Match) -> str:
    """Oculta teléfonos personales pero mantiene visibles los teléfonos públicos de Logroño Deporte y ayuda."""
    solo_digitos = re.sub(r"\D", "", match.group(1))
    if len(solo_digitos) != 9 or solo_digitos in _TELEFONOS_PUBLICOS_LD:
        return match.group(0)
    return "[TELEFONO_PROTEGIDO]"


def _reemplazar_email(match: re.Match) -> str:
    """Oculta correos personales pero mantiene visibles los correos oficiales municipales y sus subdominios."""
    dominio = match.group(2).lower()
    if any(dominio == d or dominio.endswith(f".{d}") for d in _DOMINIOS_OFICIALES):
        return match.group(0)
    return "[EMAIL_PROTEGIDO]"


def anonimizar_texto(texto: str) -> str:
    """
    Elimina datos personales identificables (IBAN, tarjeta, DNI, NIE, teléfono personal, email) antes de guardar en BD.
    """
    if not texto:
        return ""

    limpio = _REGEX_IBAN.sub("[IBAN_PROTEGIDO]", texto)
    limpio = _REGEX_TARJETA.sub("[TARJETA_PROTEGIDA]", limpio)
    limpio = _REGEX_DNI_DELETREADO.sub("[DNI_PROTEGIDO]", limpio)
    limpio = _REGEX_DNI_NIE.sub("[DNI_PROTEGIDO]", limpio)
    limpio = _REGEX_TELEFONO.sub(_reemplazar_telefono, limpio)
    limpio = _REGEX_EMAIL.sub(_reemplazar_email, limpio)
    return limpio


def generar_hash_abonado(dni_limpio: str) -> str:
    """Genera un identificador anónimo irreversible (SHA-256 truncado) a partir del DNI."""
    if not dni_limpio:
        return "anonimo"
    digest = hashlib.sha256(dni_limpio.strip().upper().encode("utf-8")).hexdigest()[:10]
    return f"abo_{digest}"
