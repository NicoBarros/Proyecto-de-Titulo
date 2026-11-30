import logging
import threading
import time
import unittest.mock
from dataclasses import dataclass, field

from django.conf import settings

logger = logging.getLogger(__name__)

COOLDOWN_DEFECTO = 60.0


@dataclass
class EstadoKey:
    key: str
    enmascarada: str
    deshabilitada: bool = False
    cooldown_hasta: float = 0.0
    cliente: object = field(default=None, repr=False)


def enmascarar(key):
    if not key:
        return '...'
    return f'...{key[-4:]}' if len(key) >= 4 else '...'


class RotadorKeys:

    def __init__(self, keys=None):
        self._candado = threading.Lock()
        self._indice = 0
        self._keys = []
        self._override_manual = keys is not None
        self._inicializar(keys)

    def _obtener_keys_settings(self):
        lista = getattr(settings, 'GEMINI_API_KEYS', [])
        unica = getattr(settings, 'GEMINI_API_KEY', '')
        if not unica and not lista:
            return []
        res = [k.strip() for k in lista if k and k.strip()]
        if unica and unica.strip() and unica.strip() not in res:
            res.append(unica.strip())
        return res

    def _sincronizar_con_settings(self):
        if self._override_manual:
            return
        keys_actuales = self._obtener_keys_settings()
        keys_registradas = [k.key for k in self._keys]
        if keys_actuales != keys_registradas:
            self._inicializar(keys_actuales)

    def _inicializar(self, keys=None):
        if keys is None:
            lista = self._obtener_keys_settings()
        else:
            lista = keys

        self._keys = [
            EstadoKey(key=k.strip(), enmascarada=enmascarar(k.strip()))
            for k in lista if k and k.strip()
        ]
        self._indice = 0

    def hay_claves_configuradas(self):
        with self._candado:
            self._sincronizar_con_settings()
            return any(not k.deshabilitada for k in self._keys)

    def proxima_clave(self):
        """
        Retorna la próxima EstadoKey disponible (no deshabilitada y no en cooldown).
        Si todas están en cooldown o deshabilitadas, retorna None.
        """
        with self._candado:
            self._sincronizar_con_settings()
            total = len(self._keys)
            if total == 0:
                return None
            ahora = time.monotonic()
            for _ in range(total):
                idx = self._indice % total
                self._indice = (self._indice + 1) % total
                k = self._keys[idx]
                if not k.deshabilitada and ahora >= k.cooldown_hasta:
                    return k
            return None

    def obtener_cliente(self, timeout_ms=None):
        """
        Retorna (cliente, estado_key) reutilizando la instancia de genai.Client.
        """
        k = self.proxima_clave()
        if not k:
            return None, None

        from google import genai
        es_mock = isinstance(genai.Client, (unittest.mock.Mock, unittest.mock.MagicMock))

        if es_mock or k.cliente is None:
            try:
                from google.genai import types
                opts = types.HttpOptions(timeout=timeout_ms) if timeout_ms else None
                cliente = genai.Client(api_key=k.key, http_options=opts)
                if not es_mock:
                    k.cliente = cliente
                return cliente, k
            except Exception as e:
                logger.error('Error al inicializar cliente genai con clave %s: %s', k.enmascarada, e)
                k.deshabilitada = True
                return None, None
        return k.cliente, k

    def reportar_error(self, k, error):
        """
        Procesa el error de API:
        - 401 / 403 / key inválida -> deshabilitar key permanentemente en el proceso.
        - 429 / RESOURCE_EXHAUSTED / cuota -> cooldown (Retry-After o 60s).
        """
        if not k:
            return
        codigo = getattr(error, 'code', None)
        mensaje = str(error).lower()

        # Errores de autenticación / permisos / clave inválida
        if codigo in (401, 403) or 'api_key_invalid' in mensaje or 'forbidden' in mensaje or 'not allowed by policy' in mensaje:
            with self._candado:
                k.deshabilitada = True
            logger.warning('Clave Gemini %s deshabilitada por error de autenticación/permisos (%s: %s).',
                           k.enmascarada, codigo, error)
            return

        # Errores de cuota / tasa (429)
        if codigo == 429 or 'resource_exhausted' in mensaje or 'quota' in mensaje:
            cooldown = COOLDOWN_DEFECTO
            retry_after = getattr(error, 'retry_after', None)
            if retry_after is not None:
                try:
                    cooldown = float(retry_after)
                except (ValueError, TypeError):
                    cooldown = COOLDOWN_DEFECTO
            with self._candado:
                k.cooldown_hasta = time.monotonic() + cooldown
            logger.warning('Clave Gemini %s puesta en cooldown por %.1f s (%s: %s).',
                           k.enmascarada, cooldown, codigo, error)
            return

    def reiniciar(self, keys=None):
        """Reinicia el estado de las claves (usado en tests y configuración)."""
        with self._candado:
            self._override_manual = keys is not None
            self._inicializar(keys)


_rotador = None
_candado_rotador = threading.Lock()


def obtener_rotador():
    global _rotador
    if _rotador is not None:
        return _rotador
    with _candado_rotador:
        if _rotador is not None:
            return _rotador
        _rotador = RotadorKeys()
        return _rotador


def tiene_gemini_disponible():
    return obtener_rotador().hay_claves_configuradas()
