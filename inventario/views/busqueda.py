import logging
import time
import unicodedata
from collections import Counter
from datetime import timedelta

import numpy as np
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .. import busqueda_semantica, codigos, guardrail, rag, rotador
from ..models import BusquedaIA, Equipo

logger = logging.getLogger(__name__)
VENTANA_REFORMULACION = timedelta(minutes=5)


def _sin_tildes(texto):
    return unicodedata.normalize('NFKD', (texto or '').lower()).encode('ascii', 'ignore').decode()


def _cupo_ia_disponible(usuario):
    clave = f'ia_consultas:{usuario.pk}:{timezone.now():%Y%m%d%H}'
    cache.add(clave, 0, 3600)
    return cache.incr(clave) <= settings.IA_CONSULTAS_POR_HORA


def _resultado(equipo, disponibles, busqueda, por_unidad=False, alerta_cantidad=None):
    return {
        'nombre': equipo.nombre,
        'modelo': equipo.modelo or '',
        'codigo_inventario': equipo.codigo_inventario,
        'estado': equipo.get_estado_display(),
        'estado_raw': equipo.estado,
        'disponibles': (1 if equipo.estado == Equipo.Estado.DISPONIBLE else 0) if por_unidad else disponibles,
        'es_unidad': por_unidad,
        'alerta_cantidad': alerta_cantidad,
        'url': f"{reverse('ficha_equipo', args=[equipo.id])}?busqueda={busqueda.id}",
    }


def _agrupar(encontrados, disponibles, busqueda, cantidades=None):
    cantidades_disp = Counter(busqueda_semantica.clave_grupo(e) for e in disponibles)
    grupos = {}
    for equipo in encontrados:
        grupos.setdefault(busqueda_semantica.clave_grupo(equipo), equipo)

    cantidades = cantidades or {}
    resultados = []
    for clave, e in grupos.items():
        disp = cantidades_disp[clave]
        alerta = None
        nombre_norm = _sin_tildes(e.nombre)
        for sust, cant_pedida in cantidades.items():
            if sust in nombre_norm or (e.modelo and sust in _sin_tildes(e.modelo)):
                if disp < cant_pedida:
                    alerta = f'Hay {disp} disponible{"s" if disp != 1 else ""} (pediste {cant_pedida})'
                else:
                    alerta = f'Hay {disp} disponibles (suficiente para {cant_pedida})'
                break
        resultados.append(_resultado(e, disp, busqueda, por_unidad=False, alerta_cantidad=alerta))
    return resultados


def _es_reformulacion(usuario):
    return BusquedaIA.objects.filter(
        usuario=usuario, fecha__gte=timezone.now() - VENTANA_REFORMULACION, equipo_elegido__isnull=True,
    ).exists()


def registrar_eleccion(usuario, busqueda_id, equipo):
    if not str(busqueda_id or '').isdigit():
        return
    BusquedaIA.objects.filter(id=busqueda_id, usuario=usuario, equipo_elegido__isnull=True).update(
        equipo_elegido=equipo, elegida_en=timezone.now(),
    )


@login_required
def busqueda_view(request):
    if request.method == 'GET':
        return render(request, 'inventario/busqueda.html')

    consulta = (request.POST.get('consulta') or '').strip()[:500]
    if not consulta:
        return JsonResponse({'error': 'Falta consulta'}, status=400)

    inicio = time.perf_counter()

    # 1. Búsqueda por código de inventario
    t_cod_ini = time.perf_counter()
    equipos_codigo, texto_restante, es_solo_codigo = codigos.buscar_por_codigo(consulta)
    t_codigo = (time.perf_counter() - t_cod_ini) * 1000

    disponibles = list(Equipo.objects.filter(estado=Equipo.Estado.DISPONIBLE))

    # Si es exclusivamente una búsqueda por código
    if equipos_codigo and es_solo_codigo:
        duracion_ms = round((time.perf_counter() - inicio) * 1000)
        logger.info('busqueda etapas: codigo=%.1fms guardrail=0.0ms embedding=0.0ms carga_vectores=0.0ms bm25=0.0ms fusion=0.0ms total=%.1fms',
                    t_codigo, duracion_ms)
        busqueda = BusquedaIA.objects.create(
            usuario=request.user,
            consulta=consulta,
            fuente=BusquedaIA.Fuente.CODIGO,
            resultados=len(equipos_codigo),
            contexto=[e.id for e in equipos_codigo],
            duracion_ms=duracion_ms,
            reformulacion=_es_reformulacion(request.user),
        )
        return JsonResponse({
            'fuente': BusquedaIA.Fuente.CODIGO,
            'busqueda': busqueda.id,
            'resultados': [_resultado(e, 1, busqueda, por_unidad=True) for e in equipos_codigo],
            'generar': None,
            'calificar': reverse('calificar_busqueda', args=[busqueda.id]),
        })

    # 2. Guardrail de fuera de alcance (si no hubo código exacto)
    if not equipos_codigo:
        if guardrail.es_consulta_vacia_o_simbolos(consulta):
            duracion_ms = round((time.perf_counter() - inicio) * 1000)
            busqueda = BusquedaIA.objects.create(
                usuario=request.user,
                consulta=consulta,
                fuente=BusquedaIA.Fuente.FUERA_DE_ALCANCE,
                fuera_de_alcance=True,
                resultados=0,
                contexto=[],
                duracion_ms=duracion_ms,
                reformulacion=_es_reformulacion(request.user),
            )
            return JsonResponse({
                'fuente': BusquedaIA.Fuente.FUERA_DE_ALCANCE,
                'fuera_de_alcance': True,
                'busqueda': busqueda.id,
                'resultados': [],
                'generar': None,
                'mensaje': guardrail.MENSAJE_FUERA_DE_ALCANCE,
                'calificar': reverse('calificar_busqueda', args=[busqueda.id]),
            })

        # Señales locales para el guardrail
        representantes = rag._representantes(disponibles)
        t_bm25_ini = time.perf_counter()
        puntajes_bm25 = rag.puntajes_bm25(consulta, [busqueda_semantica.texto_equipo(e) for e in representantes])
        max_bm25 = max(puntajes_bm25, default=0.0)
        t_bm25 = (time.perf_counter() - t_bm25_ini) * 1000

        t_vec_ini = time.perf_counter()
        vectores, _ = busqueda_semantica.indexar(representantes)
        matriz = np.stack([vectores[e.id] for e in representantes]) if representantes else None
        t_carga_vec = (time.perf_counter() - t_vec_ini) * 1000

        t_emb_ini = time.perf_counter()
        try:
            v_cons = busqueda_semantica.vectorizar_consulta(consulta)
            sims = matriz @ v_cons if (matriz is not None and len(matriz) > 0 and matriz.shape[1] == len(v_cons)) else []
            max_denso = float(sims.max()) if len(sims) > 0 else 0.0
        except Exception:
            max_denso = 0.0
        t_embed = (time.perf_counter() - t_emb_ini) * 1000

        t_guard_ini = time.perf_counter()
        dentro, motivo = guardrail.clasificar_alcance(consulta, max_denso=max_denso, max_bm25=max_bm25, tiene_codigo=False)
        t_guardrail = (time.perf_counter() - t_guard_ini) * 1000

        if not dentro:
            duracion_ms = round((time.perf_counter() - inicio) * 1000)
            logger.info('busqueda fuera de alcance (%s): codigo=%.1fms guardrail=%.1fms bm25=%.1fms carga_vec=%.1fms embed=%.1fms total=%.1fms',
                        motivo, t_codigo, t_guardrail, t_bm25, t_carga_vec, t_embed, duracion_ms)
            busqueda = BusquedaIA.objects.create(
                usuario=request.user,
                consulta=consulta,
                fuente=BusquedaIA.Fuente.FUERA_DE_ALCANCE,
                fuera_de_alcance=True,
                resultados=0,
                contexto=[],
                duracion_ms=duracion_ms,
                reformulacion=_es_reformulacion(request.user),
            )
            return JsonResponse({
                'fuente': BusquedaIA.Fuente.FUERA_DE_ALCANCE,
                'fuera_de_alcance': True,
                'busqueda': busqueda.id,
                'resultados': [],
                'generar': None,
                'mensaje': guardrail.MENSAJE_FUERA_DE_ALCANCE,
                'calificar': reverse('calificar_busqueda', args=[busqueda.id]),
            })

    # 3. Recuperación dentro de alcance
    cantidades = rag.detectar_cantidades(consulta)
    consulta_desc = texto_restante if equipos_codigo else consulta

    t_fus_ini = time.perf_counter()
    contexto_desc, fuente_desc = rag.recuperar(consulta_desc, disponibles)
    t_fusion = (time.perf_counter() - t_fus_ini) * 1000

    if equipos_codigo:
        ids_codigo = {e.id for e in equipos_codigo}
        contexto = equipos_codigo + [e for e in contexto_desc if e.id not in ids_codigo]
        resultados_cod = [_resultado(e, 1, None, por_unidad=True) for e in equipos_codigo]
        resultados_desc = _agrupar([e for e in contexto_desc if e.id not in ids_codigo], disponibles, None, cantidades=cantidades)
        fuente = BusquedaIA.Fuente.CODIGO if not contexto_desc else fuente_desc
    else:
        contexto = contexto_desc
        fuente = fuente_desc

    duracion_ms = round((time.perf_counter() - inicio) * 1000)
    logger.info('busqueda etapas: codigo=%.1fms fusion=%.1fms total=%.1fms', t_codigo, t_fusion, duracion_ms)

    busqueda = BusquedaIA.objects.create(
        usuario=request.user,
        consulta=consulta,
        fuente=fuente,
        resultados=len(contexto),
        contexto=[e.id for e in contexto],
        duracion_ms=duracion_ms,
        reformulacion=_es_reformulacion(request.user),
    )

    if equipos_codigo:
        for r in resultados_cod:
            r['url'] = f"{reverse('ficha_equipo', args=[r['codigo_inventario']])}?busqueda={busqueda.id}" if False else r['url']
        resultados_finales = [_resultado(e, 1, busqueda, por_unidad=True) for e in equipos_codigo] + \
                             _agrupar([e for e in contexto_desc if e.id not in ids_codigo], disponibles, busqueda, cantidades=cantidades)
    else:
        resultados_finales = _agrupar(contexto, disponibles, busqueda, cantidades=cantidades)

    tiene_ia = rotador.tiene_gemini_disponible() or bool(getattr(settings, 'GEMINI_API_KEY', ''))
    permitir_generar = reverse('generar_respuesta', args=[busqueda.id]) if (contexto and tiene_ia and not (equipos_codigo and es_solo_codigo)) else None

    return JsonResponse({
        'fuente': fuente,
        'busqueda': busqueda.id,
        'resultados': resultados_finales,
        'generar': permitir_generar,
        'calificar': reverse('calificar_busqueda', args=[busqueda.id]),
    })


def _respuesta_visible(busqueda):
    visible = busqueda.generacion == BusquedaIA.Generacion.GENERADA
    return JsonResponse({
        'respuesta': busqueda.respuesta if visible else '',
        'citas': busqueda.citas if visible else [],
    })


@login_required
@require_POST
def generar_respuesta(request, id):
    busqueda = get_object_or_404(BusquedaIA, id=id, usuario=request.user)
    if busqueda.generacion != BusquedaIA.Generacion.SIN_GENERACION:
        return _respuesta_visible(busqueda)

    tiene_ia = rotador.tiene_gemini_disponible() or bool(getattr(settings, 'GEMINI_API_KEY', ''))
    if not busqueda.contexto or not tiene_ia or not _cupo_ia_disponible(request.user):
        return _respuesta_visible(busqueda)

    disponibles = list(Equipo.objects.filter(estado=Equipo.Estado.DISPONIBLE))
    por_id = {e.id: e for e in Equipo.objects.filter(id__in=busqueda.contexto)}
    contexto = [por_id[i] for i in busqueda.contexto if i in por_id]

    inicio = time.perf_counter()
    generacion = rag.generar(busqueda.consulta, contexto, disponibles)
    duracion = round((time.perf_counter() - inicio) * 1000)
    logger.info('generacion gemini: duracion=%.1fms estado=%s', duracion, generacion.estado)

    busqueda.generacion = generacion.estado
    busqueda.respuesta = generacion.respuesta
    busqueda.citas = generacion.citas
    busqueda.duracion_generacion_ms = duracion
    busqueda.save(update_fields=['generacion', 'respuesta', 'citas', 'duracion_generacion_ms'])
    return _respuesta_visible(busqueda)


@login_required
@require_POST
def calificar_busqueda(request, id):
    busqueda = get_object_or_404(BusquedaIA, id=id, usuario=request.user)
    valor = request.POST.get('util')
    if valor not in ('1', '0'):
        return JsonResponse({'error': 'Calificación no válida'}, status=400)
    busqueda.util = valor == '1'
    busqueda.calificada_en = timezone.now()
    busqueda.save(update_fields=['util', 'calificada_en'])
    return JsonResponse({'util': busqueda.util})
