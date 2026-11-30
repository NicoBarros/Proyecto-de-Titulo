"""
Tests para las mejoras de búsqueda de inventario LEICA:
- Búsqueda por código de inventario (exacto, prefijo, contiene, en frases, todos los estados, señales de invalidación).
- Guardrail multicapa de fuera de alcance (vacío/símbolos, umbrales locales, zona gris clasificada por LLM / fallback).
- Exclusión de búsquedas fuera de alcance en KPIs (brechas y escaladas).
- Rotador thread-safe de API keys con round-robin, cooldown 429 y desactivación 401/403.
- Tolerancia a errores de tipeo y detección de cantidades en RAG.
"""
from unittest.mock import MagicMock, patch

from django.test import override_settings
from django.urls import reverse

from inventario import codigos, guardrail, kpi, rag, rotador
from inventario.models import BusquedaIA, Equipo

from .base import LeicaTestCase


class CodigosInventarioTests(LeicaTestCase):

    def setUp(self):
        super().setUp()
        self.client.force_login(self.estudiante)
        self.eq1 = Equipo.objects.create(
            codigo_inventario='LTV-001',
            nombre='Osciloscopio Digital',
            modelo='TBS1052B',
            categoria=Equipo.Categoria.ELECTRONICA,
            estado=Equipo.Estado.DISPONIBLE,
        )
        self.eq2 = Equipo.objects.create(
            codigo_inventario='LTV-002',
            nombre='Osciloscopio Digital',
            modelo='TBS1052B',
            categoria=Equipo.Categoria.ELECTRONICA,
            estado=Equipo.Estado.PRESTADO,
        )
        self.eq3 = Equipo.objects.create(
            codigo_inventario='TEL-100',
            nombre='Router Cisco',
            modelo='2901',
            categoria=Equipo.Categoria.REDES,
            estado=Equipo.Estado.EN_MANTENIMIENTO,
        )
        codigos.invalidar_indice()

    def tearDown(self):
        codigos.invalidar_indice()

    def test_coincidencia_exacta_codigo(self):
        equipos, texto, solo_codigo = codigos.buscar_por_codigo('LTV-001')
        self.assertTrue(solo_codigo)
        self.assertEqual(len(equipos), 1)
        self.assertEqual(equipos[0].id, self.eq1.id)

    def test_coincidencia_exacta_normalizada(self):
        # minúsculas, sin guión, con espacios
        equipos, texto, solo_codigo = codigos.buscar_por_codigo('ltv001')
        self.assertTrue(solo_codigo)
        self.assertEqual(equipos[0].id, self.eq1.id)

    def test_coincidencia_prefijo_codigo(self):
        equipos, texto, solo_codigo = codigos.buscar_por_codigo('ltv')
        self.assertTrue(solo_codigo)
        cods = [e.codigo_inventario for e in equipos]
        self.assertIn('LTV-001', cods)
        self.assertIn('LTV-002', cods)

    def test_coincidencia_contiene_codigo(self):
        equipos, texto, solo_codigo = codigos.buscar_por_codigo('100')
        self.assertTrue(solo_codigo)
        self.assertEqual(len(equipos), 1)
        self.assertEqual(equipos[0].codigo_inventario, 'TEL-100')

    def test_codigo_dentro_de_frase(self):
        equipos, texto, solo_codigo = codigos.buscar_por_codigo('necesito el LTV-001 para la clase de mañana')
        self.assertTrue(solo_codigo)  # Frase contiene palabras vacías, es solo consulta de código
        self.assertEqual(len(equipos), 1)
        self.assertEqual(equipos[0].id, self.eq1.id)

    def test_invalida_indice_al_guardar_o_borrar(self):
        eq_nuevo = Equipo.objects.create(
            codigo_inventario='NEW-999',
            nombre='Generador RF',
            categoria=Equipo.Categoria.ELECTRONICA,
        )
        equipos, _, _ = codigos.buscar_por_codigo('NEW-999')
        self.assertEqual(len(equipos), 1)
        self.assertEqual(equipos[0].id, eq_nuevo.id)

        eq_nuevo.delete()
        equipos, _, _ = codigos.buscar_por_codigo('NEW-999')
        self.assertEqual(len(equipos), 0)

    def test_busqueda_vista_por_codigo_retorna_todos_los_estados(self):
        # LTV-002 está PRESTADO, debe aparecer con su estado
        res = self.client.post(reverse('busqueda'), {'consulta': 'LTV-002'})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['fuente'], 'codigo')
        self.assertEqual(len(data['resultados']), 1)
        self.assertEqual(data['resultados'][0]['codigo_inventario'], 'LTV-002')
        self.assertEqual(data['resultados'][0]['estado'], Equipo.Estado.PRESTADO)
        self.assertEqual(data['resultados'][0]['estado_label'], 'Prestado')

    def test_busqueda_mixta_codigo_y_descripcion(self):
        res = self.client.post(reverse('busqueda'), {'consulta': 'LTV-001 y un router cisco'})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        # Debe incluir LTV-001 primero por unidad
        self.assertTrue(len(data['resultados']) >= 1)
        self.assertEqual(data['resultados'][0]['codigo_inventario'], 'LTV-001')


class GuardrailTests(LeicaTestCase):

    def test_consulta_vacia_o_solo_simbolos(self):
        self.assertTrue(guardrail.es_consulta_vacia_o_simbolos(''))
        self.assertTrue(guardrail.es_consulta_vacia_o_simbolos('   '))
        self.assertTrue(guardrail.es_consulta_vacia_o_simbolos('???!!'))
        self.assertTrue(guardrail.es_consulta_vacia_o_simbolos('...'))
        self.assertFalse(guardrail.es_consulta_vacia_o_simbolos('osciloscopio'))

    def test_capa_1_vacia_en_clasificar(self):
        dentro, motivo = guardrail.clasificar_alcance('???')
        self.assertFalse(dentro)
        self.assertEqual(motivo, 'consulta_vacia_o_simbolos')

    def test_capa_codigo_siempre_dentro(self):
        dentro, motivo = guardrail.clasificar_alcance('LTV-001', tiene_codigo=True)
        self.assertTrue(dentro)
        self.assertEqual(motivo, 'coincidencia_codigo')

    def test_capa_bm25_dentro(self):
        dentro, motivo = guardrail.clasificar_alcance('osciloscopio', max_bm25=5.2)
        self.assertTrue(dentro)
        self.assertEqual(motivo, 'coincidencia_lexica')

    def test_capa_denso_alto_dentro(self):
        dentro, motivo = guardrail.clasificar_alcance('medir voltaje alterno', max_denso=0.55, max_bm25=0.0)
        self.assertTrue(dentro)
        self.assertEqual(motivo, 'denso_alto')

    def test_capa_denso_bajo_fuera(self):
        dentro, motivo = guardrail.clasificar_alcance('cómo matar al profesor', max_denso=0.12, max_bm25=0.0)
        self.assertFalse(dentro)
        self.assertEqual(motivo, 'denso_bajo')

    @patch('inventario.rotador.RotadorKeys.obtener_cliente')
    def test_zona_gris_clasificador_gemini_dentro(self, mock_obtener):
        mock_cliente = MagicMock()
        mock_respuesta = MagicMock()
        mock_respuesta.text = 'DENTRO'
        mock_cliente.models.generate_content.return_value = mock_respuesta
        mock_obtener.return_value = (mock_cliente, MagicMock())

        dentro, motivo = guardrail.clasificar_alcance('necesito algo para laboratorio', max_denso=0.30, max_bm25=0.0)
        self.assertTrue(dentro)
        self.assertEqual(motivo, 'clasificador_gemini_dentro')

    @patch('inventario.rotador.RotadorKeys.obtener_cliente')
    def test_zona_gris_clasificador_gemini_fuera(self, mock_obtener):
        mock_cliente = MagicMock()
        mock_respuesta = MagicMock()
        mock_respuesta.text = 'FUERA'
        mock_cliente.models.generate_content.return_value = mock_respuesta
        mock_obtener.return_value = (mock_cliente, MagicMock())

        dentro, motivo = guardrail.clasificar_alcance('receta de tallarines', max_denso=0.28, max_bm25=0.0)
        self.assertFalse(dentro)
        self.assertEqual(motivo, 'clasificador_gemini_fuera')

    @patch('inventario.rotador.RotadorKeys.obtener_cliente')
    def test_zona_gris_fallback_si_gemini_falla(self, mock_obtener):
        mock_obtener.return_value = (None, None)
        # Con umbral intermedio (0.25 + 0.35) / 2 = 0.30
        dentro, motivo = guardrail.clasificar_alcance('zona gris alta', max_denso=0.32, max_bm25=0.0)
        self.assertTrue(dentro)
        self.assertEqual(motivo, 'zona_gris_umbral_intermedio_dentro')

        dentro_bajo, motivo_bajo = guardrail.clasificar_alcance('zona gris baja', max_denso=0.27, max_bm25=0.0)
        self.assertFalse(dentro_bajo)
        self.assertEqual(motivo_bajo, 'zona_gris_umbral_intermedio_fuera')

    def test_vista_fuera_de_alcance_no_infla_kpi_brechas(self):
        self.client.force_login(self.estudiante)
        res = self.client.post(reverse('busqueda'), {'consulta': '???!!!'})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data.get('fuera_de_alcance'))
        self.assertEqual(data['fuente'], 'fuera_de_alcance')
        self.assertEqual(data['resultados'], [])
        self.assertIn('mensaje', data)

        # Verificar que BusquedaIA se registró con fuera_de_alcance=True
        busqueda = BusquedaIA.objects.get(id=data['busqueda'])
        self.assertTrue(busqueda.fuera_de_alcance)
        self.assertEqual(busqueda.fuente, BusquedaIA.Fuente.FUERA_DE_ALCANCE)

        # kpi.brechas_busqueda y escaladas NO deben incluir esta búsqueda
        brechas = kpi.brechas_busqueda(dias=1)
        self.assertNotIn('???!!!', [b['consulta'] for b in brechas])

        kpis = kpi.calcular_kpis_proyecto()
        self.assertEqual(kpis['busqueda']['escaladas'], 0)


class RotadorKeysTests(LeicaTestCase):

    def test_enmascarar_claves(self):
        self.assertEqual(rotador.enmascarar(''), '...')
        self.assertEqual(rotador.enmascarar('123'), '...')
        self.assertEqual(rotador.enmascarar('AIzaSyAbc1234'), '...1234')

    def test_round_robin_claves(self):
        rot = rotador.RotadorKeys(keys=['KEY_A111', 'KEY_B222', 'KEY_C333'])
        k1 = rot.proxima_clave()
        k2 = rot.proxima_clave()
        k3 = rot.proxima_clave()
        k4 = rot.proxima_clave()
        self.assertEqual(k1.key, 'KEY_A111')
        self.assertEqual(k2.key, 'KEY_B222')
        self.assertEqual(k3.key, 'KEY_C333')
        self.assertEqual(k4.key, 'KEY_A111')

    def test_cooldown_429(self):
        rot = rotador.RotadorKeys(keys=['KEY_A111', 'KEY_B222'])
        k1 = rot.proxima_clave()
        self.assertEqual(k1.key, 'KEY_A111')

        # Simular error 429
        class Dummy429(Exception):
            code = 429

        rot.reportar_error(k1, Dummy429('Resource exhausted'))
        self.assertGreater(k1.cooldown_hasta, 0.0)

        # Próxima clave debe saltarse KEY_A111 y entregar KEY_B222
        k2 = rot.proxima_clave()
        self.assertEqual(k2.key, 'KEY_B222')
        # Siguiente llamado vuelve a KEY_B222 porque A sigue en cooldown
        k3 = rot.proxima_clave()
        self.assertEqual(k3.key, 'KEY_B222')

    def test_desactivar_401_403(self):
        rot = rotador.RotadorKeys(keys=['KEY_BAD1', 'KEY_GOOD'])
        k_bad = rot.proxima_clave()
        self.assertEqual(k_bad.key, 'KEY_BAD1')

        class Dummy403(Exception):
            code = 403

        rot.reportar_error(k_bad, Dummy403('API_KEY_INVALID'))
        self.assertTrue(k_bad.deshabilitada)

        # Debe entregar únicamente la clave válida
        k_good = rot.proxima_clave()
        self.assertEqual(k_good.key, 'KEY_GOOD')
        k_next = rot.proxima_clave()
        self.assertEqual(k_next.key, 'KEY_GOOD')

    @override_settings(GEMINI_API_KEYS=['K1111', 'K2222'], GEMINI_API_KEY='')
    def test_sincroniza_con_settings(self):
        rot = rotador.RotadorKeys()
        self.assertTrue(rot.hay_claves_configuradas())
        k = rot.proxima_clave()
        self.assertEqual(k.key, 'K1111')


class MejorasRAGTests(LeicaTestCase):

    def test_coincide_con_tolerancia_a_tipeo(self):
        # Término con error de tipeo menor
        self.assertTrue(rag._coincide('roter', 'router'))
        self.assertTrue(rag._coincide('multimtro', 'multimetro'))
        self.assertFalse(rag._coincide('auto', 'osciloscopio'))

    def test_detectar_cantidades(self):
        cants = rag.detectar_cantidades('necesito 3 routers y 2 osciloscopios para el laboratorio')
        self.assertEqual(cants.get('routers'), 3)
        self.assertEqual(cants.get('osciloscopios'), 2)
