import hashlib
import logging
import re
import threading
import time
from itertools import zip_longest

import numpy as np
from django.conf import settings
from django.db.models.signals import post_delete, post_save

from .models import Equipo, VectorEquipo

logger = logging.getLogger(__name__)

MODELO = 'google/embeddinggemma-300m'
PREFIJO_CONSULTA = 'task: search result | query: '
PREFIJO_DOCUMENTO = 'title: none | text: '
SIMILITUD_MINIMA = 0.25
MARGEN = 0.1
MARGEN_POR_PARTE = 0.05
RESULTADOS_POR_PARTE = 2
SEPARADORES = re.compile(r',|;|\b(?:y|e|con|además|junto a|conectad[oa]s? a)\b', re.IGNORECASE)
ESPERA_TRAS_FALLO = 600

_modelo = None
_reintentar_desde = 0.0
_candado = threading.Lock()

_cache_matriz = None
_cache_representantes = None
_cache_vectores = None
_cache_consultas = {}
_MAX_CACHE_CONSULTAS = 256
_candado_cache = threading.Lock()

SINONIMOS_DOMINIO = {
    'pinza': 'corriente amperaje amperimetro cables sin cortar enchufe toma electrica consumo carga efecto hall',
    'analizador logico': 'protocolos i2c spi uart decodificacion digital senales logicas',
    'osciloscopio': 'ondas senales forma de onda rigol medicion frecuencia canales',
    'multimetro': 'tester digital voltaje tension corriente amperaje continuidad resistencia capacitancia enchufe circuito electrica fluke',
    'router': 'enrutador cisco mikrotik ccna ruteo red',
    'switch': 'conmutador vlan poe puertos red catalyst capa 2 capa 3',
    'fusionadora': 'empalmar fusion fibra optica fujikura empalmes',
    'otdr': 'reflectometro fallas tramo largo fibra optica exfo',
    'potencia optica': 'potencia optica fibra atenuacion simplifiber perdida',
    'ftth': 'conectores herramientas peladora cortadora fibra optica drop',
    'generador': 'senales senoidal cuadrada onda senal rigol funciones',
    'fuente': 'alimentacion regulada voltaje continua fuente poder rigol',
    'lcr': 'inductancia capacitancia resistencia impedancia componentes lcr',
    'espectro': 'radiofrecuencia rf senales analizador espectro dsa',
    'antena': 'roe swr estacionarias rigexpert analizador antenas',
    'raspberry': 'mini pc sbc linux servidor raspberry pi',
    'arduino': 'microcontrolador placa sensores programacion uno r3',
    'esp32': 'microcontrolador iot wifi bluetooth sensores esp32',
    'access point': 'ap wifi punto acceso inalambrico unifi aironet',
    'litebeam': 'enlace inalambrico punto a punto exterior antena radioenlace litebeam',
    'firewall': 'cortafuegos seguridad perimetral fortigate asa fortinet cisco',
    'impresora 3d': 'filamento pla plastico creality ender impresion',
    'camara': 'camara ip vigilancia seguridad cctv hikvision monitoreo',
    'telefono': 'voip central telefonia grandstream cisco telefono ip',
    'soldadura': 'soldar componentes placa estanio cautin hakko yihua aire caliente estacion',
}


class ModeloNoDisponible(Exception):
    pass


def invalidar_cache(*args, **kwargs):
    global _cache_matriz, _cache_representantes, _cache_vectores
    with _candado_cache:
        _cache_matriz = None
        _cache_representantes = None
        _cache_vectores = None
        _cache_consultas.clear()


def conectar_senales_cache():
    post_save.connect(invalidar_cache, sender=Equipo, dispatch_uid='busq_sem_equipo_save')
    post_delete.connect(invalidar_cache, sender=Equipo, dispatch_uid='busq_sem_equipo_del')
    post_save.connect(invalidar_cache, sender=VectorEquipo, dispatch_uid='busq_sem_vec_save')
    post_delete.connect(invalidar_cache, sender=VectorEquipo, dispatch_uid='busq_sem_vec_del')


def _cargar_modelo():
    global _modelo, _reintentar_desde
    with _candado:
        if _modelo is not None:
            return _modelo
        if time.monotonic() < _reintentar_desde:
            raise ModeloNoDisponible('El modelo de búsqueda falló recientemente.')
        try:
            from fastembed import TextEmbedding
            _modelo = TextEmbedding(MODELO, cache_dir=settings.MODELOS_DIR)
        except Exception as e:
            _reintentar_desde = time.monotonic() + ESPERA_TRAS_FALLO
            raise ModeloNoDisponible(str(e)) from e
        return _modelo


def calentar_modelo():
    """Inicializa la sesión ONNX y buffers en segundo plano para eliminar latencia en frío."""
    try:
        m = _cargar_modelo()
        next(iter(m.embed([PREFIJO_CONSULTA + 'inicio'])))
        logger.info('Modelo de embeddings calentado exitosamente.')
    except Exception as e:
        logger.warning('No se pudo calentar el modelo de embeddings (%s). Se cargará bajo demanda.', e)


def _normalizar(vectores):
    vectores = np.asarray(vectores, dtype=np.float32)
    return vectores / np.linalg.norm(vectores, axis=-1, keepdims=True)


def vectorizar_documentos(textos):
    return _normalizar(list(_cargar_modelo().embed([PREFIJO_DOCUMENTO + t for t in textos])))


def vectorizar_consulta(texto):
    clave = texto.strip().lower()
    with _candado_cache:
        if clave in _cache_consultas:
            return _cache_consultas[clave]
    vec = _normalizar(next(iter(_cargar_modelo().embed([PREFIJO_CONSULTA + texto]))))
    with _candado_cache:
        if len(_cache_consultas) >= _MAX_CACHE_CONSULTAS:
            _cache_consultas.pop(next(iter(_cache_consultas)))
        _cache_consultas[clave] = vec
    return vec


def vectorizar_consultas(textos):
    """Vectoriza una lista de consultas usando vectorizar_consulta para respetar mocks y cache."""
    return [vectorizar_consulta(t) for t in textos]


def _sin_tildes(texto):
    import unicodedata
    return unicodedata.normalize('NFKD', (texto or '').lower()).encode('ascii', 'ignore').decode()


def texto_equipo(equipo):
    return ' '.join(filter(None, [equipo.nombre, equipo.modelo, equipo.especificaciones]))


def texto_vectorizacion(equipo):
    base = texto_equipo(equipo)
    if equipo.nombre or equipo.especificaciones:
        minus = _sin_tildes(f'{equipo.nombre} {equipo.especificaciones or ""}')
        extras = [sin for clave, sin in SINONIMOS_DOMINIO.items() if clave in minus]
        if extras:
            return f"{base} · {' '.join(extras)}"
    return base


def _huella(texto):
    return hashlib.sha256(f'{MODELO}\n{texto}'.encode()).hexdigest()


def indexar(equipos):
    global _cache_matriz, _cache_representantes, _cache_vectores
    clave_cache = tuple(e.id for e in equipos)
    with _candado_cache:
        if _cache_vectores is not None and _cache_representantes == clave_cache:
            return _cache_vectores, 0

    textos = {e.id: texto_vectorizacion(e) for e in equipos}
    vectores = {
        v.equipo_id: np.frombuffer(v.vector, dtype=np.float32)
        for v in VectorEquipo.objects.filter(equipo_id__in=textos)
        if v.huella == _huella(textos[v.equipo_id])
    }
    pendientes = [i for i in textos if i not in vectores]
    if pendientes:
        nuevos = vectorizar_documentos([textos[i] for i in pendientes])
        VectorEquipo.objects.bulk_create(
            [
                VectorEquipo(equipo_id=i, huella=_huella(textos[i]), vector=v.tobytes())
                for i, v in zip(pendientes, nuevos, strict=True)
            ],
            update_conflicts=True, unique_fields=['equipo'], update_fields=['huella', 'vector', 'actualizado'],
        )
        vectores.update(zip(pendientes, nuevos, strict=True))

    with _candado_cache:
        _cache_representantes = clave_cache
        _cache_vectores = vectores

    return vectores, len(pendientes)


def clave_grupo(equipo):
    return equipo.nombre, equipo.modelo or ''


def partes_consulta(consulta):
    partes = [p.strip() for p in SEPARADORES.split(consulta) if len(p.strip()) > 2]
    return partes or [consulta]


def _mejores(similitudes, margen, maximo):
    corte = max(SIMILITUD_MINIMA, float(similitudes.max()) - margen)
    return [int(i) for i in np.argsort(-similitudes)[:maximo] if similitudes[i] >= corte]


def buscar(consulta, disponibles, maximo):
    grupos = {}
    for equipo in disponibles:
        grupos.setdefault(clave_grupo(equipo), equipo)
    representantes = list(grupos.values())
    if not representantes:
        return []

    vectores, _ = indexar(representantes)
    matriz = np.stack([vectores[e.id] for e in representantes])
    partes = partes_consulta(consulta)

    if len(partes) == 1:
        v_cons = vectorizar_consulta(consulta)
        elegidos = _mejores(matriz @ v_cons, MARGEN, maximo)
    else:
        v_partes = vectorizar_consultas(partes)
        por_parte = [_mejores(matriz @ vp, MARGEN_POR_PARTE, RESULTADOS_POR_PARTE) for vp in v_partes]
        elegidos = list(dict.fromkeys(i for ronda in zip_longest(*por_parte) for i in ronda if i is not None))[:maximo]

    return [representantes[i] for i in elegidos]
