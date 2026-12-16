"""
Control de acceso: autenticacion y restricciones por rol (servidor, no solo UI).
"""
from inventario.models import Equipo

from .base import LeicaTestCase

URLS_PROTEGIDAS = [
    '/', '/inventario/', '/solicitudes/', '/mantenimiento/', '/reportes/',
    '/busqueda/', '/panel-admin/', '/inventario/exportar/',
]


class AutenticacionTests(LeicaTestCase):

    def test_anonimo_es_redirigido_al_login(self):
        for url in URLS_PROTEGIDAS:
            with self.subTest(url=url):
                r = self.client.get(url)
                self.assertEqual(r.status_code, 302)
                self.assertTrue(r.url.startswith('/login/'), r.url)

    def test_login_con_email_y_password(self):
        r = self.client.post('/login/', {'username': 'estudiante@inacapmail.cl', 'password': 'Leica2026!'})
        self.assertRedirects(r, '/', fetch_redirect_response=False)

    def test_login_con_password_incorrecta(self):
        r = self.client.post('/login/', {'username': 'estudiante@inacapmail.cl', 'password': 'mala'})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_usuario_inactivo_no_puede_entrar(self):
        self.estudiante.is_active = False
        self.estudiante.save()
        self.client.post('/login/', {'username': 'estudiante@inacapmail.cl', 'password': 'Leica2026!'})
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_logout(self):
        self.client.force_login(self.estudiante)
        r = self.client.post('/logout/')
        self.assertEqual(r.status_code, 302)
        self.assertNotIn('_auth_user_id', self.client.session)


class PermisosPorRolTests(LeicaTestCase):

    def assertAcceso(self, usuario, url, permitido):
        self.client.force_login(usuario)
        r = self.client.get(url)
        if permitido:
            self.assertEqual(r.status_code, 200, f'{usuario.rol} deberia acceder a {url}')
        else:
            self.assertIn(r.status_code, (302, 403), f'{usuario.rol} NO deberia acceder a {url}')

    def test_mantenimiento_solo_encargado_y_calidad(self):
        for u, ok in [(self.encargado, True), (self.calidad, True), (self.director, False),
                      (self.docente, False), (self.estudiante, False), (self.comite, False)]:
            with self.subTest(rol=u.rol):
                self.assertAcceso(u, '/mantenimiento/', ok)

    def test_comite_ejecutivo_solo_lectura_sin_solicitudes(self):
        self.assertAcceso(self.comite, '/solicitudes/', False)
        self.assertAcceso(self.comite, '/reportes/', True)
        self.assertAcceso(self.comite, '/inventario/', True)

    def test_estudiante_no_puede_crear_solicitud_directamente(self):
        from datetime import timedelta

        from django.utils import timezone

        from inventario.models import Solicitud

        eq = self.crear_equipo()
        inicio = (timezone.now() + timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M')
        fin = (timezone.now() + timedelta(hours=4)).strftime('%Y-%m-%dT%H:%M')
        self.client.force_login(self.estudiante)
        self.client.post('/solicitudes/', {
            'item[]': [f'equipo:{eq.id}'], 'cantidad[]': ['1'],
            'horario_inicio': inicio, 'horario_fin': fin, 'lugar_uso': 'dentro_sede',
        })
        self.assertFalse(Solicitud.objects.exists())

    def test_director_aprueba_pero_no_entrega_ni_devuelve(self):
        eq = self.crear_equipo()
        s = self.crear_solicitud(self.docente, equipos=[eq])
        self.client.force_login(self.director)
        self.accion_solicitud(s, 'aprobar')
        s.refresh_from_db()
        self.assertEqual(s.estado, 'aprobada')

        # Director no puede entregar físicamente el equipo
        self.accion_solicitud(s, 'entregar')
        s.refresh_from_db()
        self.assertEqual(s.estado, 'aprobada')

        # Encargado sí entrega y recibe devolución
        self.client.force_login(self.encargado)
        self.accion_solicitud(s, 'entregar')
        s.refresh_from_db()
        self.assertEqual(s.estado, 'entregada')

        self.client.force_login(self.director)
        self.accion_solicitud(s, 'devolver')
        s.refresh_from_db()
        self.assertEqual(s.estado, 'entregada')

    def test_dashboard_oculta_botones_sin_permiso_por_rol(self):
        # Comité Ejecutivo: sin enlaces a /solicitudes/, con acceso a /reportes/
        self.client.force_login(self.comite)
        r_comite = self.client.get('/')
        self.assertNotContains(r_comite, 'href="/solicitudes/"')
        self.assertContains(r_comite, 'href="/reportes/"')

        # Estudiante: puede ver Mis Solicitudes (/solicitudes/), pero no "Solicitud de Equipos" ni "Crear Nueva Solicitud"
        self.client.force_login(self.estudiante)
        r_est = self.client.get('/')
        self.assertContains(r_est, 'Mis Solicitudes')
        self.assertNotContains(r_est, 'Solicitud de Equipos')
        self.assertNotContains(r_est, 'Crear Nueva Solicitud')
        self.assertNotContains(r_est, 'href="/reportes/"')

        # Docente: ve Solicitud de Equipos, no ve Reportes & KPIs
        self.client.force_login(self.docente)
        r_doc = self.client.get('/')
        self.assertContains(r_doc, 'Solicitud de Equipos')
        self.assertNotContains(r_doc, 'href="/reportes/"')

    def test_estudiante_y_docente_no_ven_precio_ni_equipos_no_disponibles_o_en_mantencion(self):
        self.crear_equipo('INV-DISP', nombre='Equipo Disp', valor=123456, estado=Equipo.Estado.DISPONIBLE)
        self.crear_equipo('INV-PREST', nombre='Equipo Prest', valor=234567, estado=Equipo.Estado.PRESTADO)
        self.crear_equipo('INV-MANT', nombre='Equipo Mant', valor=345678, estado=Equipo.Estado.EN_MANTENIMIENTO)
        self.crear_equipo('INV-FS', nombre='Equipo Fuera', valor=456789, estado=Equipo.Estado.FUERA_SERVICIO)
        self.crear_equipo('INV-BAJA', nombre='Equipo Baja', valor=567890, estado=Equipo.Estado.PENDIENTE_BAJA)

        for u in (self.estudiante, self.docente):
            with self.subTest(rol=u.rol):
                self.client.force_login(u)
                r = self.client.get('/inventario/')
                self.assertContains(r, 'INV-DISP')
                self.assertContains(r, 'INV-PREST')
                self.assertNotContains(r, 'INV-MANT')
                self.assertNotContains(r, 'INV-FS')
                self.assertNotContains(r, 'INV-BAJA')
                self.assertNotContains(r, '$123456')
                self.assertNotContains(r, 'Mayor Valor ($)')

        for u in (self.encargado, self.calidad, self.director, self.comite):
            with self.subTest(rol=u.rol):
                self.client.force_login(u)
                r = self.client.get('/inventario/')
                self.assertContains(r, 'INV-DISP')
                self.assertContains(r, 'INV-MANT')
                self.assertContains(r, '$123456')

    def test_importacion_csv_ya_no_existe(self):
        self.client.force_login(self.encargado)
        self.assertEqual(self.client.post('/migracion/', {}).status_code, 404)

    def test_importar_excel_solo_para_quienes_editan_inventario(self):
        for u, ok in [(self.encargado, True), (self.calidad, True), (self.director, False),
                      (self.docente, False), (self.estudiante, False)]:
            with self.subTest(rol=u.rol):
                self.assertAcceso(u, '/inventario/importar/', ok)

    def test_reportes_bloqueado_a_estudiantes_y_docentes(self):
        for u, ok in [(self.encargado, True), (self.calidad, True), (self.director, True),
                      (self.comite, True), (self.docente, False), (self.estudiante, False)]:
            with self.subTest(rol=u.rol):
                self.assertAcceso(u, '/reportes/', ok)

    def test_panel_admin_solo_staff(self):
        self.assertAcceso(self.encargado, '/panel-admin/', True)  # is_staff=True
        for u in (self.calidad, self.director, self.docente, self.estudiante):
            with self.subTest(rol=u.rol):
                self.assertAcceso(u, '/panel-admin/', False)

    def test_exportar_solo_encargado_y_calidad(self):
        self.client.force_login(self.estudiante)
        self.assertEqual(self.client.get('/inventario/exportar/').status_code, 403)
        self.client.force_login(self.calidad)
        self.assertEqual(self.client.get('/inventario/exportar/').status_code, 200)

    def test_estudiante_no_puede_crear_equipo_por_post(self):
        self.client.force_login(self.estudiante)
        self.client.post('/inventario/?tab=equipos', {'codigo_inventario': 'HACK-1', 'nombre': 'x'})
        self.assertFalse(Equipo.objects.filter(codigo_inventario='HACK-1').exists())

    def test_estudiante_no_puede_editar_ni_eliminar_equipo(self):
        equipo = self.crear_equipo()
        self.client.force_login(self.estudiante)
        r = self.client.post(f'/inventario/equipo/{equipo.id}/editar/', {'codigo_inventario': 'LTV-001', 'nombre': 'Cambiado'})
        self.assertEqual(r.status_code, 403)
        r = self.client.post(f'/inventario/equipo/{equipo.id}/eliminar/')
        self.assertEqual(r.status_code, 403)
        equipo.refresh_from_db()
        self.assertEqual(equipo.nombre, 'Multimetro')

    def test_docente_sin_staff_no_puede_aprobar(self):
        s = self.crear_solicitud(self.estudiante, equipos=[self.crear_equipo()])
        self.client.force_login(self.docente)
        self.accion_solicitud(s, 'aprobar')
        s.refresh_from_db()
        self.assertEqual(s.estado, 'pendiente')

    def test_estudiante_no_puede_aprobar_su_propia_solicitud(self):
        s = self.crear_solicitud(self.estudiante, equipos=[self.crear_equipo()])
        self.client.force_login(self.estudiante)
        self.accion_solicitud(s, 'aprobar')
        s.refresh_from_db()
        self.assertEqual(s.estado, 'pendiente')

    def test_login_no_muestra_credenciales_fuera_de_debug(self):
        self.client.logout()
        self.assertNotContains(self.client.get('/login/'), 'Leica2026!')
