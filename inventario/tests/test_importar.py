from datetime import date
from decimal import Decimal
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook, load_workbook

from inventario.models import Equipo, HistorialEquipo, Insumo, Migracion

from .base import LeicaTestCase


def libro(equipos=None, insumos=None):
    wb = Workbook()
    wb.active.title = 'Notas'
    if equipos is not None:
        ws = wb.create_sheet('Equipos')
        ws.append([
            'Código', 'Nombre', 'Modelo', 'Especificaciones',
            'Ubicación', 'Estado', 'Valor de adquisición', 'Fecha de adquisición',
        ])
        for fila in equipos:
            ws.append(fila)
    if insumos is not None:
        ws = wb.create_sheet('Insumos')
        ws.append(['Nombre', 'Categoría', 'Tipo', 'Total', 'Umbral mínimo'])
        for fila in insumos:
            ws.append(fila)
    salida = BytesIO()
    wb.save(salida)
    return salida.getvalue()


class ImportarInventarioTests(LeicaTestCase):

    def setUp(self):
        self.client.force_login(self.encargado)

    def subir(self, contenido, nombre='inventario.xlsx'):
        return self.client.post('/inventario/importar/', {'archivo': SimpleUploadedFile(nombre, contenido)})

    def test_crea_equipos_e_insumos(self):
        self.subir(libro(
            equipos=[
                ['E-1', 'Osciloscopio', 'TBS1052B', '50 MHz', 'Sala 1', 'Disponible', 450000, '10/03/2024'],
                ['E-2', 'Multímetro', 'UT61E', 'True RMS', 'Bodega', 'Fuera de servicio', '$35.990', '15/05/2023'],
            ],
            insumos=[['Protoboard', 'Componentes', 'Renovable', 15, 3]],
        ))
        e1, e2 = Equipo.objects.order_by('codigo_inventario')
        self.assertEqual((e1.nombre, e1.valor_adquisicion, e1.estado), ('Osciloscopio', Decimal('450000.00'), 'disponible'))
        self.assertEqual((e2.estado, e2.valor_adquisicion, e2.ubicacion), ('fuera_servicio', Decimal('35990.00'), 'Bodega'))
        insumo = Insumo.objects.get()
        self.assertEqual((insumo.tipo, insumo.cantidad_total, insumo.cantidad_disponible), ('renovable', 15, 15))
        self.assertEqual(HistorialEquipo.objects.filter(accion=HistorialEquipo.Accion.IMPORTADO).count(), 2)
        m = Migracion.objects.get()
        self.assertEqual((m.filas_totales, m.filas_importadas, m.filas_con_error, m.ejecutado_por),
                         (3, 3, 0, self.encargado))

    def test_actualiza_existentes_con_formato_completo(self):
        e = self.crear_equipo(
            'E-1', nombre='Viejo', modelo='M1', especificaciones='50 MHz',
            ubicacion='Bodega', fecha_adquisicion=date(2024, 1, 10),
        )
        self.subir(libro(equipos=[
            ['E-1', 'Nuevo nombre', 'M1', '50 MHz', 'Sala 2', 'Disponible', 1000, '10/01/2024'],
        ]))
        e.refresh_from_db()
        self.assertEqual((e.nombre, e.modelo, e.ubicacion, e.version), ('Nuevo nombre', 'M1', 'Sala 2', 2))
        self.assertTrue(e.historial.filter(accion=HistorialEquipo.Accion.EDITADO).exists())

    def test_no_cambia_el_estado_de_equipos_existentes(self):
        e = self.crear_equipo(
            'E-1', modelo='M1', especificaciones='Specs', ubicacion='Sala 1',
            fecha_adquisicion=date(2024, 1, 10), estado=Equipo.Estado.PRESTADO,
        )
        self.subir(libro(equipos=[
            ['E-1', 'Multimetro', 'M1', 'Specs', 'Sala 1', 'Disponible', 1000, '10/01/2024'],
        ]))
        e.refresh_from_db()
        self.assertEqual(e.estado, Equipo.Estado.PRESTADO)

    def test_filas_incompletas_o_invalidas_se_rechazan_y_las_validas_se_importan(self):
        r = self.subir(libro(equipos=[
            ['E-1', 'Válido', 'M1', '50 MHz', 'Sala 1', 'Disponible', 10000, '10/01/2024'],
            ['E-2', 'Sin ubicación', 'M2', 'Specs', None, 'Disponible', 10000, '10/01/2024'],
            ['E-3', 'Prestado', 'M3', 'Specs', 'Sala 1', 'Prestado', 10000, '10/01/2024'],
            ['E-4', 'Negativo', 'M4', 'Specs', 'Sala 1', 'Disponible', -5, '10/01/2024'],
            ['E-5', 'Sin fecha', 'M5', 'Specs', 'Sala 1', 'Disponible', 10000, None],
        ]))
        self.assertEqual(list(Equipo.objects.values_list('codigo_inventario', flat=True)), ['E-1'])
        m = Migracion.objects.get()
        self.assertEqual((m.filas_importadas, m.filas_con_error), (1, 4))
        self.assertIn('Equipos, fila 3', m.detalle_errores)
        self.assertIn('Ubicación', m.detalle_errores)
        self.assertIn('Equipos, fila 4', m.detalle_errores)
        self.assertIn('Equipos, fila 6', m.detalle_errores)
        self.assertRedirects(r, f'/inventario/importar/?detalle={m.id}')
        self.assertContains(self.client.get(r.url), 'Equipos, fila 5')

    def test_rechaza_equipo_si_falta_cualquier_detalle(self):
        r = self.subir(libro(equipos=[
            ['E-1', 'Sin modelo', None, 'Specs', 'Sala 1', 'Disponible', 10000, '10/01/2024'],
            ['E-2', 'Sin specs', 'M2', None, 'Sala 1', 'Disponible', 10000, '10/01/2024'],
            ['E-3', 'Sin estado', 'M3', 'Specs', 'Sala 1', None, 10000, '10/01/2024'],
            ['E-4', 'Sin valor', 'M4', 'Specs', 'Sala 1', 'Disponible', None, '10/01/2024'],
        ]))
        self.assertFalse(Equipo.objects.exists())
        m = Migracion.objects.get()
        self.assertEqual((m.filas_importadas, m.filas_con_error), (0, 4))
        self.assertRedirects(r, f'/inventario/importar/?detalle={m.id}')

    def test_rechaza_hoja_si_faltan_columnas_del_formato(self):
        wb = Workbook()
        ws = wb.active
        ws.title = 'Equipos'
        ws.append(['Código', 'Nombre', 'Modelo', 'Especificaciones', 'Estado', 'Valor de adquisición', 'Fecha de adquisición'])
        ws.append(['E-1', 'Osciloscopio', 'M1', '50 MHz', 'Disponible', 10000, '10/01/2024'])
        salida = BytesIO()
        wb.save(salida)

        r = self.client.post(
            '/inventario/importar/',
            {'archivo': SimpleUploadedFile('sin_ubicacion.xlsx', salida.getvalue())},
            follow=True,
        )
        self.assertFalse(Equipo.objects.exists())
        self.assertFalse(Migracion.objects.exists())
        self.assertContains(r, 'Ubicación')

    def test_insumo_existente_ajusta_disponible_y_valida_campos_completos(self):
        i = self.crear_insumo('Protoboard', categoria='Componentes', cantidad=10)
        Insumo.objects.filter(id=i.id).update(cantidad_disponible=6)
        self.subir(libro(insumos=[
            ['Protoboard', 'Componentes', 'Renovable', 20, 2],
            ['Otro', 'Cables', 'Raro', 5, 1],
            ['Sin categoría', None, 'Renovable', 5, 1],
        ]))
        i.refresh_from_db()
        self.assertEqual((i.cantidad_total, i.cantidad_disponible), (20, 16))
        m = Migracion.objects.get()
        self.assertEqual((m.filas_importadas, m.filas_con_error), (1, 2))
        self.assertIn('Tipo', m.detalle_errores)
        self.assertIn('Categoría', m.detalle_errores)

    def test_reimporta_el_archivo_exportado(self):
        self.crear_equipo(
            'E-1', nombre='Osciloscopio', modelo='TBS1052B', especificaciones='50 MHz',
            ubicacion='Sala 1', fecha_adquisicion=date(2024, 3, 10),
        )
        self.crear_insumo('Protoboard', categoria='Componentes')
        exportado = self.client.get('/inventario/exportar/').content
        self.subir(exportado)
        m = Migracion.objects.get()
        self.assertEqual((m.filas_totales, m.filas_con_error), (2, 0))
        self.assertEqual(Equipo.objects.count(), 1)

    def test_plantilla_tiene_las_hojas_esperadas(self):
        r = self.client.get('/inventario/importar/plantilla/')
        wb = load_workbook(BytesIO(r.content))
        self.assertEqual(wb.sheetnames, ['Equipos', 'Insumos'])
        self.subir(r.content)
        self.assertEqual(Migracion.objects.get().filas_totales, 0)

    def test_rechaza_archivos_que_no_son_excel(self):
        self.subir(b'no es un excel')
        self.subir(b'x', nombre='datos.csv')
        self.subir(libro())
        self.assertFalse(Migracion.objects.exists())

    def test_solo_encargado_y_calidad(self):
        self.client.force_login(self.director)
        self.subir(libro(equipos=[['E-1', 'X', 'M1', 'Specs', 'Sala 1', 'Disponible', 1000, '10/01/2024']]))
        self.assertFalse(Equipo.objects.exists())

    def test_vista_previa_no_guarda_hasta_confirmar(self):
        contenido = libro(equipos=[
            ['E-1', 'Osciloscopio', 'TBS1052B', '50 MHz', 'Sala 1', 'Disponible', 450000, '10/03/2024'],
            ['E-2', 'Sin ubicacion', 'M2', 'Specs', None, 'Disponible', 10000, '10/03/2024'],
        ])
        r = self.client.post('/inventario/importar/', {
            'modo': 'vista_previa',
            'archivo': SimpleUploadedFile('previa.xlsx', contenido),
        })
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Equipo.objects.exists())
        self.assertFalse(Migracion.objects.exists())
        self.assertContains(r, 'Vista previa: previa.xlsx')
        self.assertContains(r, 'E-1')
        self.assertContains(r, 'Ubicación')
        token = r.context['token']

        # Confirmar la importación usando el token
        r2 = self.client.post('/inventario/importar/', {'modo': 'confirmar', 'token': token}, follow=True)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(Equipo.objects.count(), 1)
        self.assertTrue(Equipo.objects.filter(codigo_inventario='E-1').exists())
        self.assertEqual(Migracion.objects.count(), 1)

    def test_historial_renderiza_modal_y_detalle(self):
        m_ok = Migracion.objects.create(
            archivo_origen='limpio.xlsx',
            filas_totales=2,
            filas_importadas=2,
            filas_con_error=0,
            ejecutado_por=self.encargado,
        )
        m_err = Migracion.objects.create(
            archivo_origen='con_errores.xlsx',
            filas_totales=2,
            filas_importadas=1,
            filas_con_error=1,
            detalle_errores='Equipos, fila 3: falta Ubicación.',
            ejecutado_por=self.encargado,
        )

        r = self.client.get(f'/inventario/importar/?detalle={m_ok.id}')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, f'data-bs-target="#modalDetalle{m_ok.id}"')
        self.assertContains(r, f'id="modalDetalle{m_err.id}"')
        self.assertContains(r, 'Equipos, fila 3: falta Ubicación.')
        self.assertContains(r, 'Importación completada sin errores.')
