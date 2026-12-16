import re
from datetime import date
from zipfile import BadZipFile

from django.db import transaction
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from . import auditoria, notificaciones, servicios
from .forms import EquipoForm, InsumoForm
from .models import Equipo, HistorialEquipo, Insumo, Migracion

COLUMNAS_EQUIPOS = {
    'código': 'codigo_inventario',
    'nombre': 'nombre',
    'modelo': 'modelo',
    'especificaciones': 'especificaciones',
    'ubicación': 'ubicacion',
    'estado': 'estado',
    'valor de adquisición': 'valor_adquisicion',
    'fecha de adquisición': 'fecha_adquisicion',
}
COLUMNAS_INSUMOS = {
    'nombre': 'nombre',
    'categoría': 'categoria',
    'tipo': 'tipo',
    'total': 'cantidad_total',
    'umbral mínimo': 'umbral_minimo',
}
NOMBRES_COLUMNAS = {
    'código': 'Código',
    'nombre': 'Nombre',
    'modelo': 'Modelo',
    'especificaciones': 'Especificaciones',
    'ubicación': 'Ubicación',
    'estado': 'Estado',
    'valor de adquisición': 'Valor de adquisición',
    'fecha de adquisición': 'Fecha de adquisición',
    'categoría': 'Categoría',
    'tipo': 'Tipo',
    'total': 'Total',
    'umbral mínimo': 'Umbral mínimo',
}
ESTADOS_VALIDOS = {
    clave: valor
    for valor, etiqueta in Equipo.Estado.choices
    for clave in (valor, etiqueta.lower())
}
ESTADOS_IMPORTABLES = {
    clave: valor
    for valor, etiqueta in Equipo.Estado.choices if valor != Equipo.Estado.PRESTADO
    for clave in (valor, etiqueta.lower())
}
TIPOS_INSUMO = {clave: valor for valor, etiqueta in Insumo.Tipo.choices for clave in (valor, etiqueta.lower())}
DETALLE = 'Importación desde Excel'


def _texto(valor):
    if valor is None:
        return ''
    if isinstance(valor, date):
        return valor.strftime('%d/%m/%Y')
    if isinstance(valor, float) and valor.is_integer():
        valor = int(valor)
    return str(valor).strip()


def _monto(texto):
    texto = texto.replace('$', '').replace(' ', '')
    if ',' in texto:
        return texto.replace('.', '').replace(',', '.')
    if re.fullmatch(r'\d{1,3}(\.\d{3})+', texto):
        return texto.replace('.', '')
    return texto


def _encabezado(ws, columnas, clave):
    for numero, fila in enumerate(ws.iter_rows(max_row=15, values_only=True), start=1):
        nombres = [_texto(celda).lower() for celda in fila]
        if clave in nombres:
            faltantes = [NOMBRES_COLUMNAS.get(col, col) for col in columnas if col not in nombres]
            if faltantes:
                raise ValueError(
                    f'La hoja "{ws.title}" no cumple con el formato de exportación. '
                    f'Faltan columnas: {", ".join(faltantes)}.'
                )
            return numero, {columnas[nombre]: i for i, nombre in enumerate(nombres) if nombre in columnas}
    raise ValueError(f'La hoja "{ws.title}" no tiene una fila de encabezados reconocible.')


def _filas(ws, columnas, clave):
    encabezado, indices = _encabezado(ws, columnas, clave)
    for numero, fila in enumerate(ws.iter_rows(min_row=encabezado + 1, values_only=True), start=encabezado + 1):
        datos = {campo: _texto(fila[i]) if i < len(fila) else '' for campo, i in indices.items()}
        if any(datos.values()):
            yield numero, datos


def _errores_form(form):
    return '; '.join(f"{form.fields[c].label if c in form.fields else c}: {' '.join(m)}" for c, m in form.errors.items())


def _validar_form_completo(form):
    """Exige que todos los campos del formulario estén presentes y no vacíos."""
    for campo in form.fields.values():
        campo.required = True
    return form.is_valid()


def _importar_equipo(datos, usuario):
    estado_raw = datos.pop('estado', '').strip()
    estado = estado_raw.lower()
    if 'valor_adquisicion' in datos:
        datos['valor_adquisicion'] = _monto(datos['valor_adquisicion'])
    if 'fecha_adquisicion' in datos:
        datos['fecha_adquisicion'] = re.sub(r'^(\d{1,2})[-.](\d{1,2})[-.](\d{4})$', r'\1/\2/\3', datos['fecha_adquisicion'])
    existente = Equipo.objects.select_for_update().filter(codigo_inventario=datos.get('codigo_inventario', '')).first()
    antes = auditoria.foto(existente) if existente else None
    form = EquipoForm(datos, instance=existente)

    errores = []
    if not _validar_form_completo(form):
        errores.append(_errores_form(form))
    if not estado:
        errores.append('Estado: Este campo es obligatorio.')
    elif estado not in ESTADOS_VALIDOS:
        errores.append(f'Estado: "{estado_raw}" no es válido.')
    elif not existente and estado not in ESTADOS_IMPORTABLES:
        errores.append(f'Estado: "{estado_raw}" no es válido para un equipo nuevo.')
    if errores:
        raise ValueError('; '.join(errores))

    if existente:
        if form.has_changed():
            equipo = form.save(commit=False)
            equipo.version += 1
            equipo.save()
            auditoria.registrar(equipo, usuario, HistorialEquipo.Accion.EDITADO, antes, DETALLE)
            return equipo if servicios.aplicar_vida_util(equipo, usuario, notificar=False) else None
        return None

    equipo = form.save(commit=False)
    equipo.estado = ESTADOS_IMPORTABLES[estado]
    equipo.save()
    auditoria.registrar(equipo, usuario, HistorialEquipo.Accion.IMPORTADO, detalle=DETALLE)
    return equipo if servicios.aplicar_vida_util(equipo, usuario, notificar=False) else None


def _importar_insumo(datos, usuario):
    if 'tipo' in datos and datos['tipo']:
        tipo = TIPOS_INSUMO.get(datos['tipo'].lower())
        if tipo is None:
            raise ValueError(f'Tipo: "{datos["tipo"]}" no es válido (Renovable o Perecible).')
        datos['tipo'] = tipo
    existente = Insumo.objects.select_for_update().filter(nombre=datos.get('nombre', '')).first()
    en_uso = servicios.unidades_entregadas(existente) if existente else 0
    form = InsumoForm(datos, instance=existente)
    if not _validar_form_completo(form):
        raise ValueError(_errores_form(form))

    if existente:
        insumo = form.save(commit=False)
        if insumo.cantidad_total < en_uso:
            raise ValueError(f'Total: hay {en_uso} unidades entregadas; el total no puede ser menor.')
        if form.has_changed():
            servicios.aplicar_total_insumo(insumo, en_uso)
        return

    insumo = form.save(commit=False)
    insumo.cantidad_disponible = insumo.cantidad_total
    insumo.save()


HOJAS = (
    ('equipos', COLUMNAS_EQUIPOS, 'código', _importar_equipo),
    ('insumos', COLUMNAS_INSUMOS, 'nombre', _importar_insumo),
)


def _abrir_libro(archivo):
    try:
        return load_workbook(archivo, read_only=True, data_only=True)
    except (BadZipFile, InvalidFileException, KeyError, OSError):
        raise ValueError('El archivo no es un Excel (.xlsx) válido.')


def _procesar_libro(libro, usuario, guardar=True):
    hojas = {ws.title.strip().lower(): ws for ws in libro.worksheets}
    encontradas = [h for h in HOJAS if h[0] in hojas]
    if not encontradas:
        raise ValueError('El archivo debe tener una hoja llamada "Equipos" o "Insumos".')

    totales = importadas = 0
    errores = []
    validas = []
    pendientes_baja = []
    with transaction.atomic():
        for nombre, columnas, clave, importar_fila in encontradas:
            for numero, datos in _filas(hojas[nombre], columnas, clave):
                totales += 1
                identificador = datos.get('codigo_inventario') or datos.get('nombre') or f'Fila {numero}'
                detalle_nombre = datos.get('nombre') or datos.get('categoria') or ''
                try:
                    with transaction.atomic():
                        pendiente = importar_fila(dict(datos), usuario)
                    importadas += 1
                    validas.append({
                        'hoja': nombre.capitalize(),
                        'fila': numero,
                        'identificador': identificador,
                        'nombre': detalle_nombre,
                    })
                    if pendiente:
                        pendientes_baja.append(pendiente)
                except ValueError as e:
                    errores.append(f'{nombre.capitalize()}, fila {numero}: {e}')

        if not guardar:
            transaction.set_rollback(True)
            return {
                'totales': totales,
                'validas': validas,
                'errores': errores,
                'total_validas': importadas,
                'total_errores': len(errores),
            }

        if pendientes_baja:
            notificaciones.notificar_pendientes_baja(pendientes_baja)
        return Migracion.objects.create(
            archivo_origen='',
            filas_totales=totales,
            filas_importadas=importadas,
            filas_con_error=len(errores),
            detalle_errores='\n'.join(errores),
            ejecutado_por=usuario,
        )


def previsualizar_inventario(archivo, usuario):
    """Valida el archivo Excel sin persistir cambios y retorna el resumen de filas válidas y errores."""
    libro = _abrir_libro(archivo)
    try:
        resultado = _procesar_libro(libro, usuario, guardar=False)
        resultado['archivo'] = archivo.name[:255]
        return resultado
    finally:
        libro.close()


def importar_inventario(archivo, usuario):
    libro = _abrir_libro(archivo)
    try:
        migracion = _procesar_libro(libro, usuario, guardar=True)
        migracion.archivo_origen = archivo.name[:255]
        migracion.save(update_fields=['archivo_origen'])
        return migracion
    finally:
        libro.close()
