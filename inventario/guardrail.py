import logging
import re

from django.conf import settings

logger = logging.getLogger(__name__)

MENSAJE_FUERA_DE_ALCANCE = (
    'Tu consulta está fuera de los límites de esta búsqueda. '
    'Puedes buscar equipos por nombre, tipo, marca, código o describiendo lo que necesitas hacer.'
)

PROMPT_CLASIFICADOR = (
    'Eres un clasificador de dominio para el inventario de un laboratorio de telecomunicaciones y electrónica de INACAP.\n'
    'Determina si la consulta busca herramientas, equipos, instrumentos de medición, componentes, redes, informática '
    'o necesidades académicas afines al laboratorio.\n'
    'Responde estrictamente con una sola palabra: DENTRO o FUERA.\n\n'
    'Consulta: <<<{necesidad}>>>'
)

def es_consulta_vacia_o_simbolos(consulta):
    texto = (consulta or '').strip()
    if not texto:
        return True
    # Quitar cualquier carácter que no sea letra o número
    solo_alfanumerico = re.sub(r'[^a-zA-Z0-9áéíóúÁÉÍÓÚñÑ]', '', texto)
    return len(solo_alfanumerico) < 2


def clasificar_alcance(consulta, max_denso=0.0, max_bm25=0.0, tiene_codigo=False):
    """
    Decide en 4 capas si la consulta está dentro o fuera de alcance.
    Retorna: (dentro_de_alcance: bool, motivo: str)
    """
    # Capa 1: Consulta vacía, de solo símbolos o demasiado corta
    if es_consulta_vacia_o_simbolos(consulta):
        return False, 'consulta_vacia_o_simbolos'

    # Si hubo coincidencia de código de inventario, siempre está dentro
    if tiene_codigo:
        return True, 'coincidencia_codigo'

    umbral_bajo = getattr(settings, 'GUARDRAIL_UMBRAL_BAJO', 0.25)
    umbral_alto = getattr(settings, 'GUARDRAIL_UMBRAL_ALTO', 0.35)

    # Si hay una coincidencia léxica con algún equipo del catálogo
    if max_bm25 > 0.0:
        return True, 'coincidencia_lexica'

    # Capa 4: Puntaje denso >= umbral alto -> dentro de alcance sin llamar a Gemini
    if max_denso >= umbral_alto:
        return True, 'denso_alto'

    # Capa 2: Señales locales bajas (sin coincidencia léxica y denso < umbral bajo)
    if max_denso < umbral_bajo:
        return False, 'denso_bajo'

    # Capa 3: Zona gris (umbral bajo <= denso < umbral alto, sin coincidencia léxica)
    from . import rotador
    rot = rotador.obtener_rotador()
    timeout_ms = getattr(settings, 'GUARDRAIL_TIMEOUT_MS', 1200)
    cliente, estado_key = rot.obtener_cliente(timeout_ms=timeout_ms)

    if cliente:
        try:
            from google.genai import types
            config = types.GenerateContentConfig(
                temperature=0.0,
                max_output_tokens=5,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            )
            necesidad = consulta.replace('<', '').replace('>', '')
            respuesta = cliente.models.generate_content(
                model=settings.GEMINI_MODELO,
                contents=PROMPT_CLASIFICADOR.format(necesidad=necesidad),
                config=config,
            )
            palabra = (respuesta.text or '').strip().upper()
            if 'DENTRO' in palabra:
                return True, 'clasificador_gemini_dentro'
            if 'FUERA' in palabra:
                return False, 'clasificador_gemini_fuera'
        except Exception as e:
            rot.reportar_error(estado_key, e)
            logger.warning('Fallo en clasificador de zona gris (%s). Decidiendo con umbral intermedio.', e)

    # Decisión de respaldo con umbral intermedio documentada
    umbral_intermedio = (umbral_bajo + umbral_alto) / 2
    if max_denso >= umbral_intermedio:
        return True, 'zona_gris_umbral_intermedio_dentro'
    return False, 'zona_gris_umbral_intermedio_fuera'
