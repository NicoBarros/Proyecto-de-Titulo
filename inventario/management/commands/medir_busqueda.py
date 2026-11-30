import statistics
import time

from django.conf import settings
from django.core.management.base import BaseCommand

from inventario import busqueda_semantica, evaluacion_busqueda, rag
from inventario.models import Equipo


class Command(BaseCommand):
    help = 'Mide latencia por etapa de la búsqueda híbrida y RAG (en frío y en caliente).'

    def add_arguments(self, parser):
        parser.add_argument('--con-gemini', action='store_true', help='Incluye llamada real a Gemini.')
        parser.add_argument('--limite', type=int, default=10, help='Cantidad de consultas de referencia a medir.')

    def _medir_una(self, consulta, disponibles, con_gemini=False):
        t = {}

        t0 = time.perf_counter()
        representantes = rag._representantes(disponibles)
        lexicos = rag.ranking_lexico(consulta, representantes)
        t['bm25_ms'] = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        busqueda_semantica._cargar_modelo()
        t['carga_modelo_ms'] = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        vectores, pendientes = busqueda_semantica.indexar(representantes)
        import numpy as np
        matriz = np.stack([vectores[e.id] for e in representantes])
        t['vectores_bd_ms'] = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        partes = busqueda_semantica.partes_consulta(consulta)
        vecs_consulta = [busqueda_semantica.vectorizar_consulta(p) for p in partes]
        t['embed_consulta_ms'] = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        if len(partes) == 1:
            elegidos = busqueda_semantica._mejores(matriz @ vecs_consulta[0], busqueda_semantica.MARGEN, rag.MAX_RESULTADOS)
        else:
            from itertools import zip_longest
            por_parte = [
                busqueda_semantica._mejores(matriz @ v, busqueda_semantica.MARGEN_POR_PARTE, busqueda_semantica.RESULTADOS_POR_PARTE)
                for v in vecs_consulta
            ]
            elegidos = list(dict.fromkeys(i for ronda in zip_longest(*por_parte) for i in ronda if i is not None))[:rag.MAX_RESULTADOS]
        densos = [representantes[i] for i in elegidos]
        contexto, _ = rag.recuperar(consulta, disponibles) if False else (densos or lexicos, 'hibrida_local')
        t['fusion_ms'] = (time.perf_counter() - t0) * 1000

        if con_gemini and contexto and settings.GEMINI_API_KEY:
            t0 = time.perf_counter()
            rag.generar(consulta, contexto[:rag.MAX_RESULTADOS], disponibles)
            t['gemini_ms'] = (time.perf_counter() - t0) * 1000
        else:
            t['gemini_ms'] = 0.0

        t['local_total_ms'] = t['bm25_ms'] + t['carga_modelo_ms'] + t['vectores_bd_ms'] + t['embed_consulta_ms'] + t['fusion_ms']
        t['total_ms'] = t['local_total_ms'] + t['gemini_ms']
        t['partes'] = len(partes)
        return t

    def handle(self, *args, **options):
        consultas = evaluacion_busqueda.cargar_consultas()[:options['limite']]
        con_gemini = options['con_gemini']

        t0 = time.perf_counter()
        disponibles = list(Equipo.objects.filter(estado=Equipo.Estado.DISPONIBLE))
        bd_eq_ms = (time.perf_counter() - t0) * 1000
        self.stdout.write(f'Equipos disponibles cargados: {len(disponibles)} en {bd_eq_ms:.1f} ms\n')

        # 1. Primera consulta EN FRÍO
        frio = self._medir_una(consultas[0]['consulta'], disponibles, con_gemini=con_gemini)
        self.stdout.write('=== EN FRÍO (1ra consulta tras arranque) ===')
        for k, v in frio.items():
            self.stdout.write(f'  {k}: {v:.1f}' if isinstance(v, float) else f'  {k}: {v}')

        # 2. Resto de consultas EN CALIENTE
        calientes = [self._medir_una(c['consulta'], disponibles, con_gemini=con_gemini) for c in consultas]
        self.stdout.write(f'\n=== EN CALIENTE ({len(calientes)} consultas) ===')
        metricas = ['bm25_ms', 'carga_modelo_ms', 'vectores_bd_ms', 'embed_consulta_ms', 'fusion_ms', 'local_total_ms', 'gemini_ms', 'total_ms']
        for m in metricas:
            valores = sorted(r[m] for r in calientes)
            p50 = statistics.median(valores)
            p95 = valores[min(len(valores) - 1, int(len(valores) * 0.95))]
            self.stdout.write(f'  {m:20s} -> p50: {p50:7.1f} ms | p95: {p95:7.1f} ms | max: {max(valores):7.1f} ms')
