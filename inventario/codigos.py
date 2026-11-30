import re
import threading
import unicodedata

from django.db.models.signals import post_delete, post_save

PALABRAS_VACIAS_CODIGO = {
    'a', 'al', 'algo', 'con', 'de', 'del', 'el', 'en', 'es', 'la', 'las', 'le', 'lo', 'los',
    'me', 'mi', 'necesito', 'para', 'por', 'que', 'quiero', 'se', 'su', 'un', 'una', 'unos', 'y',
    'equipo', 'equipos', 'manana', 'hoy', 'clase', 'taller', 'laboratorio', 'favor',
}

_candado = threading.Lock()
_indice = None


def sin_tildes(texto):
    return unicodedata.normalize('NFKD', texto or '').encode('ascii', 'ignore').decode().lower()


def normalizar_codigo(texto):
    """Normaliza un código o fragmento: minúsculas, sin tildes, sin espacios, guiones ni puntuación."""
    return re.sub(r'[^a-z0-9]', '', sin_tildes(texto))


def invalidar_indice(*args, **kwargs):
    global _indice
    with _candado:
        _indice = None


class IndiceCodigos:

    def __init__(self, equipos):
        self.equipos = list(equipos)
        self.por_codigo_norm = {}
        self.lista_norm = []
        for eq in self.equipos:
            cnorm = normalizar_codigo(eq.codigo_inventario)
            if cnorm:
                self.por_codigo_norm.setdefault(cnorm, []).append(eq)
                self.lista_norm.append((cnorm, eq))

    def buscar(self, consulta):
        """
        Busca equipos por código dentro de la consulta.
        Retorna:
            coincidencias (list[Equipo]): equipos ordenados (exacto, prefijo, contiene)
            texto_restante (str): texto de la consulta retirando los códigos detectados
            es_solo_codigo (bool): True si la consulta era exclusivamente de código
        """
        consulta_limpia = (consulta or '').strip()
        if not consulta_limpia:
            return [], '', False

        norm_total = normalizar_codigo(consulta_limpia)

        # 1. Coincidencia exacta con la consulta completa
        if norm_total in self.por_codigo_norm:
            return list(self.por_codigo_norm[norm_total]), '', True

        # Extraer tokens y buscar códigos dentro de la frase
        tokens_originales = re.findall(r'\S+', consulta_limpia)
        tokens_norm = [normalizar_codigo(t) for t in tokens_originales]

        coincidencias_exactas = []
        tokens_usados = set()

        # Probar tokens individuales exactos
        for idx, (_t_orig, t_norm) in enumerate(zip(tokens_originales, tokens_norm, strict=True)):
            if len(t_norm) >= 2 and t_norm in self.por_codigo_norm:
                for eq in self.por_codigo_norm[t_norm]:
                    if eq not in coincidencias_exactas:
                        coincidencias_exactas.append(eq)
                tokens_usados.add(idx)

        # Probar pares consecutivos (ej: "LTV" "001" -> "ltv001", "EQ" "42" -> "eq42")
        for idx in range(len(tokens_originales) - 1):
            if idx in tokens_usados or (idx + 1) in tokens_usados:
                continue
            par_norm = tokens_norm[idx] + tokens_norm[idx + 1]
            if len(par_norm) >= 3 and par_norm in self.por_codigo_norm:
                for eq in self.por_codigo_norm[par_norm]:
                    if eq not in coincidencias_exactas:
                        coincidencias_exactas.append(eq)
                tokens_usados.add(idx)
                tokens_usados.add(idx + 1)

        # Si encontramos coincidencias exactas dentro de la frase
        if coincidencias_exactas:
            restantes = [t for i, t in enumerate(tokens_originales) if i not in tokens_usados]
            texto_restante = ' '.join(restantes)
            tokens_utiles = [
                t for t in restantes
                if len(normalizar_codigo(t)) > 2 and normalizar_codigo(t) not in PALABRAS_VACIAS_CODIGO
            ]
            es_solo_codigo = len(tokens_utiles) == 0
            return coincidencias_exactas, texto_restante, es_solo_codigo

        # 2. Búsqueda por prefijo y contiene (para consultas cortas o directas)
        # Solo si la consulta no es una palabra vacía y tiene longitud >= 2
        prefijos = []
        contiene = []
        if len(norm_total) >= 2 and norm_total not in PALABRAS_VACIAS_CODIGO:
            vistos = set()
            for cnorm, eq in self.lista_norm:
                if eq.id in vistos:
                    continue
                if cnorm.startswith(norm_total):
                    prefijos.append(eq)
                    vistos.add(eq.id)
                elif norm_total in cnorm:
                    contiene.append(eq)
                    vistos.add(eq.id)

        # Si hubo prefijo o contiene
        resultados = prefijos + contiene
        if resultados:
            # Si solo se ingresó un término de código (ej: "LTV", "001", "EQ")
            es_solo_codigo = len(tokens_originales) <= 2
            return resultados, '', es_solo_codigo

        return [], consulta_limpia, False


def obtener_indice():
    global _indice
    if _indice is not None:
        return _indice
    with _candado:
        if _indice is not None:
            return _indice
        from .models import Equipo
        equipos = list(Equipo.objects.all().order_by('codigo_inventario'))
        _indice = IndiceCodigos(equipos)
        return _indice


def buscar_por_codigo(consulta):
    return obtener_indice().buscar(consulta)


def conectar_senales():
    from .models import Equipo
    post_save.connect(invalidar_indice, sender=Equipo, dispatch_uid='inventario_codigo_post_save')
    post_delete.connect(invalidar_indice, sender=Equipo, dispatch_uid='inventario_codigo_post_delete')
