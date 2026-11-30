import threading

from django.apps import AppConfig
from django.conf import settings


class InventarioConfig(AppConfig):
    name = 'inventario'

    def ready(self):
        from . import busqueda_semantica, codigos
        codigos.conectar_senales()
        busqueda_semantica.conectar_senales_cache()

        # Calentar el modelo de embeddings en segundo plano si está activada la búsqueda semántica
        if getattr(settings, 'BUSQUEDA_SEMANTICA', False):
            threading.Thread(target=busqueda_semantica.calentar_modelo, daemon=True, name='leica-warm-embedding').start()
