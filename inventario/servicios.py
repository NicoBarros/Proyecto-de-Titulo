from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from . import auditoria, notificaciones
from .models import (
    Bloqueo,
    ConflictoReserva,
    Equipo,
    HistorialEquipo,
    Insumo,
    Mantenimiento,
    Movimiento,
    Solicitud,
    SolicitudItem,
    Usuario,
)


class ConflictoReservaError(ValueError):
    def __init__(self, mensaje, equipo, solicitud=None):
        super().__init__(mensaje)
        self.equipo = equipo
        self.solicitud = solicitud


DIAS_SANCION = 7
UMBRAL_BAJA = Decimal('0.70')
DETALLE_VIDA_UTIL = f'Supera {Equipo.AÑOS_VIDA_UTIL} años de antigüedad'

TRANSICIONES_SOLICITUD = {
    'aprobar': [Solicitud.EstadoSolicitud.PENDIENTE],
    'rechazar': [Solicitud.EstadoSolicitud.PENDIENTE, Solicitud.EstadoSolicitud.APROBADA],
    'entregar': [Solicitud.EstadoSolicitud.APROBADA],
    'devolver': Solicitud.ESTADOS_EN_PRESTAMO,
    'cancelar': [Solicitud.EstadoSolicitud.PENDIENTE, Solicitud.EstadoSolicitud.APROBADA],
}

PARTICIPIOS_ACCION = {
    'aprobar': 'aprobada',
    'rechazar': 'rechazada',
    'entregar': 'entregada',
    'devolver': 'devuelta',
    'cancelar': 'cancelada',
}

ESTADOS_DEVOLUCION = SolicitudItem.EstadoDevolucion.values

ACCIONES_MANTENIMIENTO = {
    'completar_reparacion': (Mantenimiento.Decision.COMPLETADO, Equipo.Estado.DISPONIBLE, 'reparación completada'),
    'completado': (Mantenimiento.Decision.COMPLETADO, Equipo.Estado.DISPONIBLE, 'reparación completada'),
    'dar_baja': (Mantenimiento.Decision.DAR_BAJA, Equipo.Estado.FUERA_SERVICIO, 'dado de baja'),
    'reparar': (Mantenimiento.Decision.REPARAR, Equipo.Estado.EN_MANTENIMIENTO, 'en reparación'),
}

ESTADOS_DIAGNOSTICABLES = [Equipo.Estado.DISPONIBLE, Equipo.Estado.EN_MANTENIMIENTO]


def cambiar_estado_equipo(equipo, usuario, estado, detalle):
    por_antiguedad = estado == Equipo.Estado.DISPONIBLE and equipo.supera_vida_util()
    if por_antiguedad:
        estado, detalle = Equipo.Estado.PENDIENTE_BAJA, f'{detalle}. {DETALLE_VIDA_UTIL}'
    if equipo.estado == estado:
        return
    antes = auditoria.foto(equipo)
    equipo.estado = estado
    equipo.version += 1
    equipo.save(update_fields=['estado', 'version', 'updated_at'])
    auditoria.registrar(equipo, usuario, HistorialEquipo.Accion.ESTADO, antes, detalle)
    if por_antiguedad:
        notificaciones.notificar_pendientes_baja([equipo])


def aplicar_vida_util(equipo, usuario, notificar=True):
    if equipo.estado == Equipo.Estado.DISPONIBLE and equipo.supera_vida_util():
        cambiar_estado_equipo(equipo, usuario, Equipo.Estado.PENDIENTE_BAJA, DETALLE_VIDA_UTIL)
        if notificar:
            notificaciones.notificar_pendientes_baja([equipo])
        return True
    if equipo.estado == Equipo.Estado.PENDIENTE_BAJA and not equipo.supera_vida_util():
        cambiar_estado_equipo(equipo, usuario, Equipo.Estado.DISPONIBLE, 'Fecha de adquisición corregida')
    return False


@transaction.atomic
def marcar_pendientes_baja():
    equipos = list(Equipo.objects.select_for_update().filter(
        estado=Equipo.Estado.DISPONIBLE, fecha_adquisicion__lt=Equipo.limite_vida_util(),
    ))
    for equipo in equipos:
        cambiar_estado_equipo(equipo, None, Equipo.Estado.PENDIENTE_BAJA, DETALLE_VIDA_UTIL)
    if equipos:
        notificaciones.notificar_pendientes_baja(equipos)
    return len(equipos)


def _fecha_texto(fecha):
    return timezone.localtime(fecha).strftime('%d-%m-%Y %H:%M')


def _nombre(usuario):
    return usuario.get_full_name() or usuario.email


def bloqueo_de_seccion(usuario):
    if usuario.rol != Usuario.Rol.ESTUDIANTE or not usuario.seccion:
        return None
    return Bloqueo.objects.filter(seccion=usuario.seccion, fecha_fin__gt=timezone.now()).order_by('-fecha_fin').first()


def _validar_puede_solicitar(usuario, representado):
    if usuario.esta_bloqueado():
        raise ValueError(f'Tu cuenta está bloqueada para solicitar préstamos hasta el {_fecha_texto(usuario.bloqueado_hasta)}.')
    if representado and representado.esta_bloqueado():
        raise ValueError(f'{_nombre(representado)} está bloqueado para préstamos hasta el {_fecha_texto(representado.bloqueado_hasta)}.')
    bloqueo = bloqueo_de_seccion(representado or usuario)
    if bloqueo:
        raise ValueError(f'La sección {bloqueo.seccion} está bloqueada para préstamos hasta el {_fecha_texto(bloqueo.fecha_fin)}.')
    if (representado or usuario).tiene_atrasos():
        if representado:
            raise ValueError(f'{_nombre(representado)} tiene préstamos atrasados sin devolver.')
        raise ValueError('Tienes préstamos atrasados sin devolver. Devuélvelos antes de crear una nueva solicitud.')


def _representado(usuario, representado_id):
    representado_id = (representado_id or '').strip()
    if not representado_id:
        return None
    if usuario.rol not in Usuario.ROLES_REPRESENTANTES:
        raise ValueError('Tu rol no permite solicitar en representación de un estudiante.')
    representado = Usuario.objects.filter(
        id=representado_id if representado_id.isdigit() else None,
        rol=Usuario.Rol.ESTUDIANTE, is_active=True,
    ).first()
    if representado is None:
        raise ValueError('El estudiante seleccionado no es válido.')
    return representado


def _items_pedidos(items, cantidades):
    equipos_ids, insumos_cant = [], {}
    for i, valor in enumerate(items):
        tipo, _, item_id = valor.partition(':')
        try:
            item_id = int(item_id)
            cantidad = int(cantidades[i]) if i < len(cantidades) else 1
        except ValueError:
            raise ValueError('Ítem o cantidad no válidos.')
        if cantidad < 1:
            raise ValueError('La cantidad debe ser al menos 1.')
        if tipo == 'equipo':
            if item_id in equipos_ids:
                raise ValueError('No puedes repetir el mismo equipo en una solicitud.')
            equipos_ids.append(item_id)
        elif tipo == 'insumo':
            insumos_cant[item_id] = insumos_cant.get(item_id, 0) + cantidad
        else:
            raise ValueError('Ítem no válido.')
    if not equipos_ids and not insumos_cant:
        raise ValueError('La solicitud debe tener al menos un ítem.')
    return equipos_ids, insumos_cant


@transaction.atomic
def crear_solicitud(usuario, items, cantidades, inicio, fin, lugar_uso, justificacion, representado_id=None):
    if usuario.rol not in Usuario.ROLES_SOLICITANTES and not usuario.is_superuser:
        if usuario.rol == Usuario.Rol.ESTUDIANTE:
            raise ValueError('Los estudiantes deben solicitar equipos a través de un docente o Director de Carrera.')
        raise ValueError('Tu rol de solo lectura no permite crear solicitudes.')
    representado = _representado(usuario, representado_id)
    _validar_puede_solicitar(usuario, representado)
    if inicio is None or fin is None:
        raise ValueError('Debes indicar un horario de inicio y de fin válidos.')
    if fin <= inicio:
        raise ValueError('El horario de fin debe ser posterior al de inicio.')
    lugar_uso = lugar_uso or Solicitud.LugarUso.DENTRO_SEDE
    if lugar_uso not in Solicitud.LugarUso.values:
        raise ValueError('Lugar de uso no válido.')
    equipos_ids, insumos_cant = _items_pedidos(items, cantidades)

    solicitud = Solicitud.objects.create(
        solicitante=usuario, en_representacion_de=representado, lugar_uso=lugar_uso,
        justificacion=justificacion, horario_inicio=inicio, horario_fin=fin,
    )
    equipos = Equipo.objects.in_bulk(equipos_ids)
    for item_id in equipos_ids:
        equipo = equipos.get(item_id)
        if equipo is None:
            raise ValueError('Uno de los equipos seleccionados no existe.')
        if equipo.estado != Equipo.Estado.DISPONIBLE:
            raise ConflictoReservaError(f'El equipo {equipo.nombre} no se encuentra disponible actualmente.', equipo)
        SolicitudItem.objects.create(solicitud=solicitud, equipo=equipo, cantidad=1)
    insumos = Insumo.objects.in_bulk(insumos_cant)
    for item_id, cantidad in insumos_cant.items():
        insumo = insumos.get(item_id)
        if insumo is None:
            raise ValueError('Uno de los insumos seleccionados no existe.')
        if insumo.cantidad_disponible < cantidad:
            raise ValueError(f'No hay stock suficiente para {insumo.nombre}. Disponible: {insumo.cantidad_disponible}.')
        SolicitudItem.objects.create(solicitud=solicitud, insumo=insumo, cantidad=cantidad)
    return solicitud


def _aprobar(solicitud, equipos, usuario):
    for equipo in equipos:
        if equipo.estado in (Equipo.Estado.EN_MANTENIMIENTO, Equipo.Estado.FUERA_SERVICIO, Equipo.Estado.PENDIENTE_BAJA):
            raise ConflictoReservaError(f'El equipo {equipo.nombre} está {equipo.get_estado_display().lower()}.', equipo, solicitud)
        choque = SolicitudItem.objects.filter(
            equipo=equipo,
            solicitud__estado__in=[Solicitud.EstadoSolicitud.APROBADA, *Solicitud.ESTADOS_EN_PRESTAMO],
            solicitud__horario_inicio__lt=solicitud.horario_fin,
            solicitud__horario_fin__gt=solicitud.horario_inicio,
        ).exclude(solicitud=solicitud).exists()
        if choque:
            raise ConflictoReservaError(f'El equipo {equipo} ya está reservado en ese horario.', equipo, solicitud)
    solicitud.estado = Solicitud.EstadoSolicitud.APROBADA
    solicitud.aprobado_por = usuario
    solicitud.fecha_aprobacion = timezone.now()
    solicitud.revisada_en = solicitud.revisada_en or solicitud.fecha_aprobacion
    solicitud.save()
    notificaciones.notificar('aprobada', solicitud)


def _entregar(solicitud, equipos, items, usuario):
    for equipo in equipos:
        if equipo.estado != Equipo.Estado.DISPONIBLE:
            raise ValueError(f'El equipo {equipo.nombre} no está disponible para entregar.')
        cambiar_estado_equipo(equipo, usuario, Equipo.Estado.PRESTADO, f'Entrega de la solicitud #{solicitud.id}')
    for item in items:
        if item.insumo_id:
            actualizados = Insumo.objects.filter(
                id=item.insumo_id, cantidad_disponible__gte=item.cantidad,
            ).update(cantidad_disponible=F('cantidad_disponible') - item.cantidad, version=F('version') + 1)
            if not actualizados:
                raise ValueError(f'Stock insuficiente para {item.insumo.nombre}.')
    solicitud.estado = Solicitud.EstadoSolicitud.ENTREGADA
    solicitud.save()
    Movimiento.objects.create(solicitud=solicitud, tipo=Movimiento.TipoMovimiento.ENTREGA, responsable=usuario)


def registrar_conflicto(usuario, error):
    return ConflictoReserva.objects.create(
        usuario=usuario, equipo=error.equipo, solicitud=error.solicitud, motivo=str(error)[:255],
    )


def sancionar(usuario, solicitud):
    hasta = timezone.now() + timedelta(days=DIAS_SANCION)
    if not usuario.bloqueado_hasta or usuario.bloqueado_hasta < hasta:
        usuario.bloqueado_hasta = hasta
        usuario.save(update_fields=['bloqueado_hasta'])
    Bloqueo.objects.create(
        usuario=usuario, seccion=usuario.seccion if usuario.rol == Usuario.Rol.ESTUDIANTE else None, solicitud=solicitud,
        fecha_fin=hasta, motivo='Devolucion atrasada',
    )


def _devolver(solicitud, equipos, items, usuario, datos):
    estado_general = datos.get('estado_equipo') or SolicitudItem.EstadoDevolucion.BUENO
    if estado_general not in ESTADOS_DEVOLUCION:
        raise ValueError('Estado de devolución no válido.')
    atrasada = timezone.now() > solicitud.horario_fin

    estados = {}
    for item in items:
        if item.equipo_id:
            estado = datos.get(f'estado_item_{item.id}') or estado_general
            if estado not in ESTADOS_DEVOLUCION:
                raise ValueError('Estado de devolución no válido.')
            item.estado_devolucion = estado
            item.save(update_fields=['estado_devolucion'])
            estados[item.equipo_id] = estado

    for equipo in equipos:
        if equipo.estado == Equipo.Estado.PRESTADO:
            estado = estados[equipo.id]
            destino = (Equipo.Estado.EN_MANTENIMIENTO if estado in SolicitudItem.ESTADOS_CON_FALLA
                       else Equipo.Estado.DISPONIBLE)
            cambiar_estado_equipo(equipo, usuario, destino, f'Devolución de la solicitud #{solicitud.id} (estado: {estado})')
            if estado in SolicitudItem.ESTADOS_CON_FALLA:
                Mantenimiento.objects.create(
                    equipo=equipo,
                    falla_descrita=f'Devuelto en estado {estado} en la solicitud #{solicitud.id}. Pendiente de revisión técnica.',
                    decision=Mantenimiento.Decision.PENDIENTE,
                    reportado_por=usuario,
                )
    for item in items:
        if item.insumo_id and item.insumo.tipo == Insumo.Tipo.RENOVABLE:
            Insumo.objects.filter(id=item.insumo_id).update(
                cantidad_disponible=F('cantidad_disponible') + item.cantidad, version=F('version') + 1,
            )

    solicitud.estado = Solicitud.EstadoSolicitud.DEVUELTA_ATRASO if atrasada else Solicitud.EstadoSolicitud.DEVUELTA
    solicitud.save()
    Movimiento.objects.create(
        solicitud=solicitud,
        tipo=Movimiento.TipoMovimiento.DEVOLUCION,
        responsable=usuario,
        estado_equipo=max(estados.values(), key=ESTADOS_DEVOLUCION.index, default=estado_general),
    )
    if atrasada:
        sancionar(solicitud.beneficiario, solicitud)


@transaction.atomic
def aplicar_accion_solicitud(usuario, solicitud_id, accion, datos=None):
    datos = datos or {}
    if accion not in TRANSICIONES_SOLICITUD:
        raise ValueError('Acción no válida.')
    solicitud = Solicitud.objects.select_for_update().filter(
        id=solicitud_id if str(solicitud_id or '').isdigit() else None,
    ).first()
    if solicitud is None:
        raise ValueError('La solicitud no existe.')
    if accion == 'cancelar' and solicitud.solicitante_id != usuario.id:
        raise ValueError('Solo quien creó la solicitud puede cancelarla.')
    if accion in ('aprobar', 'rechazar') and usuario.rol not in Usuario.ROLES_APROBADORES and not usuario.is_superuser:
        raise ValueError('No tienes permiso para aprobar o rechazar solicitudes.')
    if accion in ('entregar', 'devolver') and usuario.rol not in Usuario.ROLES_ENTREGAS and not usuario.is_superuser:
        raise ValueError('Solo el Encargado de Laboratorio o Control de Calidad pueden entregar o recibir equipos.')
    if solicitud.estado not in TRANSICIONES_SOLICITUD[accion]:
        raise ValueError(
            f'No se puede {accion} la solicitud #{solicitud.id} porque está '
            f'{solicitud.get_estado_display().lower()}.'
        )

    items = list(solicitud.items.select_related('insumo'))
    equipos = Equipo.objects.select_for_update().filter(
        id__in=[i.equipo_id for i in items if i.equipo_id]
    ).order_by('id')

    if accion == 'aprobar':
        _aprobar(solicitud, equipos, usuario)
    elif accion == 'entregar':
        _entregar(solicitud, equipos, items, usuario)
    elif accion == 'devolver':
        _devolver(solicitud, equipos, items, usuario, datos)
    elif accion == 'rechazar':
        motivo = (datos.get('motivo_rechazo') or '').strip()
        if not motivo:
            raise ValueError('Indica el motivo del rechazo.')
        solicitud.estado = Solicitud.EstadoSolicitud.RECHAZADA
        solicitud.motivo_rechazo = motivo[:500]
        solicitud.revisada_en = solicitud.revisada_en or timezone.now()
        solicitud.save()
        notificaciones.notificar('rechazada', solicitud)
    elif accion == 'cancelar':
        solicitud.estado = Solicitud.EstadoSolicitud.CANCELADA
        solicitud.save()
    return solicitud


def equipos_diagnosticables():
    return Equipo.objects.filter(estado__in=ESTADOS_DIAGNOSTICABLES).exclude(
        id__in=Mantenimiento.objects.filter(fecha_resolucion__isnull=True).values('equipo_id'),
    )


def sugerir_decision(costo, valor_adquisicion):
    if not valor_adquisicion:
        return Mantenimiento.Decision.REPARAR, None
    proporcion = Decimal(costo) / Decimal(valor_adquisicion)
    sugerencia = Mantenimiento.Decision.DAR_BAJA if proporcion >= UMBRAL_BAJA else Mantenimiento.Decision.REPARAR
    return sugerencia, proporcion.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)


@transaction.atomic
def diagnosticar(usuario, equipo_id, falla, costo):
    equipo = Equipo.objects.select_for_update().filter(id=equipo_id).first()
    if equipo is None:
        raise ValueError('El equipo no existe.')
    if equipo.estado not in ESTADOS_DIAGNOSTICABLES:
        raise ValueError(f'El equipo {equipo.nombre} está {equipo.get_estado_display().lower()} y no se puede diagnosticar.')
    if equipo.mantenimientos.filter(fecha_resolucion__isnull=True).exists():
        raise ValueError(f'El equipo {equipo.nombre} ya tiene un mantenimiento abierto.')

    sugerencia, porcentaje = sugerir_decision(costo, equipo.valor_adquisicion)
    mantenimiento = Mantenimiento.objects.create(
        equipo=equipo, falla_descrita=falla, costo_cotizado=Decimal(costo),
        porcentaje_costo=porcentaje, decision=sugerencia, reportado_por=usuario,
    )
    cambiar_estado_equipo(equipo, usuario, Equipo.Estado.EN_MANTENIMIENTO, f'Diagnóstico de mantenimiento #{mantenimiento.id}')
    return mantenimiento


@transaction.atomic
def resolver_mantenimiento(usuario, mant_id, accion):
    if accion not in ACCIONES_MANTENIMIENTO:
        raise ValueError('Acción no válida.')
    mant = Mantenimiento.objects.select_for_update().filter(
        id=mant_id if str(mant_id or '').isdigit() else None,
    ).first()
    if mant is None:
        raise ValueError('El mantenimiento no existe.')
    equipo = Equipo.objects.select_for_update().get(id=mant.equipo_id)
    if mant.fecha_resolucion is not None:
        raise ValueError(f'El mantenimiento #{mant.id} ya fue resuelto.')
    if accion == 'reparar' and mant.decision == Mantenimiento.Decision.REPARAR:
        raise ValueError(f'El mantenimiento #{mant.id} ya está en reparación.')
    if equipo.estado != Equipo.Estado.EN_MANTENIMIENTO:
        raise ValueError(f'El equipo {equipo.nombre} no está en mantenimiento.')

    decision, estado, detalle = ACCIONES_MANTENIMIENTO[accion]
    mant.decision = decision
    if accion != 'reparar':
        mant.fecha_resolucion = timezone.now()
    mant.save()
    cambiar_estado_equipo(equipo, usuario, estado, f'Mantenimiento #{mant.id}: {detalle}')
    mant.equipo = equipo
    return mant


def cambiar_estado_manual(equipo, usuario, nuevo_estado, detalle):
    if nuevo_estado not in Equipo.Estado.values:
        raise ValueError('Estado de equipo no válido.')
    if Equipo.Estado.PRESTADO in (equipo.estado, nuevo_estado):
        raise ValueError('El estado "Prestado" solo cambia mediante la entrega y devolución de solicitudes.')
    if nuevo_estado == Equipo.Estado.DISPONIBLE and equipo.supera_vida_util():
        raise ValueError(
            f'El equipo supera {Equipo.AÑOS_VIDA_UTIL} años de antigüedad: corrige su fecha de adquisición o dalo de baja.'
        )
    cambiar_estado_equipo(equipo, usuario, nuevo_estado, detalle)


def unidades_entregadas(insumo):
    return insumo.cantidad_total - insumo.cantidad_disponible


def aplicar_total_insumo(insumo, entregadas):
    if insumo.cantidad_total < entregadas:
        raise ValueError(f'Hay {entregadas} unidades entregadas; el total no puede ser menor.')
    insumo.cantidad_disponible = insumo.cantidad_total - entregadas
    insumo.version += 1
    insumo.save()
