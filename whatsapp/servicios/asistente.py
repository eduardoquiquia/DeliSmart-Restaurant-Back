"""Asistente de pedidos por WhatsApp.

Modo real: un LLM (Gemini con GEMINI_API_KEY, si no OpenAI) con function calling sobre
`Herramientas`, por la API compatible con OpenAI que ofrecen ambos. Recibe la carta y el estado del pedido en el prompt, así entiende lenguaje natural
("pollo", "algo pa' tomar", "un cuarto con papas") y responde con las opciones reales de la carta.

Modo simulado: un intérprete conversacional por reglas que usa las mismas herramientas. Se usa
sin clave de IA o si el LLM falla, para que la demo nunca se quede sin respuesta.
"""

import json
import logging
import re
from decimal import Decimal

import requests
from django.conf import settings

from ..models import Mensaje
from .herramientas import Herramientas, normalizar, soles
from .integraciones import simulado

logger = logging.getLogger('delismart.asistente')

OPENAI_URL = 'https://api.openai.com/v1/chat/completions'
GEMINI_URL = 'https://generativelanguage.googleapis.com/v1beta/openai/chat/completions'
# Errores por los que vale la pena probar el siguiente modelo: saturado, cuota o modelo retirado.
REINTENTABLES = {404, 429, 500, 503}
TIMEOUT_SECONDS = 25
MAX_PASOS = 6
HISTORIAL = 20

NUMEROS = {'un': 1, 'una': 1, 'uno': 1, 'dos': 2, 'tres': 3, 'cuatro': 4, 'cinco': 5, 'seis': 6}
SALUDOS = ('hola', 'buenas', 'buenos dias', 'buenas tardes', 'buenas noches', 'hi', 'alo')

# Palabras que no ayudan a buscar en la carta.
VACIAS = {
    'que', 'quiero', 'quisiera', 'queria', 'tienen', 'tiene', 'tienes', 'hay', 'del', 'los', 'las', 'para',
    'por', 'con', 'sin', 'algo', 'dame', 'deme', 'pedir', 'pido', 'favor', 'porfa', 'porfavor', 'hola',
    'buenas', 'buenos', 'tardes', 'noches', 'dias', 'precio', 'precios', 'cuanto', 'cuesta', 'cuestan',
    'opciones', 'opcion', 'tipo', 'tipos', 'ver', 'sobre', 'puedes', 'podrias', 'mas', 'me', 'nos',
    'una', 'uno', 'unos', 'unas', 'este', 'esta', 'esto', 'como', 'cual', 'cuales', 'vende', 'venden',
    'ofrecen', 'manda', 'mandame', 'enviame', 'traeme', 'quiere', 'gustaria', 'seria', 'cuantos',
    'bien', 'muy', 'rico', 'rica', 'favor', 'tambien', 'ademas', 'solo', 'nada', 'todo', 'todos',
}
# Cómo pide la gente las cosas → palabra que aparece en la carta.
SINONIMOS = {
    'tomar': 'bebida', 'beber': 'bebida', 'refresco': 'bebida', 'gaseosa': 'gaseosa', 'chela': 'bebida',
    'pollito': 'pollo', 'polla': 'pollo', 'brasa': 'pollo', 'broaster': 'pollo',
    'acompanamiento': 'extra', 'acompanamientos': 'extra', 'adicional': 'extra', 'agregado': 'extra',
    'parrilla': 'parrilla', 'carne': 'parrilla', 'compartir': 'combo', 'familia': 'combo', 'promo': 'combo',
    'promocion': 'combo', 'promociones': 'combo', 'ofertas': 'combo', 'oferta': 'combo',
}


# --- Modo simulado ----------------------------------------------------------------------------

def _alias_de(plato):
    alias = [normalizar(plato.nombre), *[normalizar(a) for a in plato.alias.split(',') if a.strip()]]
    return sorted({a for a in alias if a}, key=len, reverse=True)


def interpretar_items(herramientas, texto):
    """Detecta "2 pollo entero", "una inca kola" o "1/4 de pollo" contra la carta disponible."""
    restante = f' {normalizar(texto)} '
    candidatos = [(alias, plato) for plato in herramientas.platos_disponibles() for alias in _alias_de(plato)]
    candidatos.sort(key=lambda par: len(par[0]), reverse=True)
    items = []
    for alias, plato in candidatos:
        patron = re.compile(
            r'(?:(\d+|' + '|'.join(NUMEROS) + r')\s*(?:x\s*)?(?:de\s+)?)?(?<![\w/])' + re.escape(alias) + r'(?![\w/])'
        )
        while True:
            match = patron.search(restante)
            if not match:
                break
            cantidad = match.group(1)
            cantidad = int(cantidad) if cantidad and cantidad.isdigit() else NUMEROS.get(cantidad or '', 1)
            items.append({'plato_id': plato.id, 'cantidad': cantidad})
            restante = restante[:match.start()] + ' ' + restante[match.end():]
    return items


def _raiz(palabra):
    palabra = SINONIMOS.get(palabra, palabra)
    if len(palabra) > 4 and palabra.endswith('es') and not palabra.endswith('ses'):
        palabra = palabra[:-2] if palabra[-3] not in 'aeiou' else palabra[:-1]
    elif len(palabra) > 3 and palabra.endswith('s'):
        palabra = palabra[:-1]
    return SINONIMOS.get(palabra, palabra)


def _palabras(texto):
    return [_raiz(p) for p in re.findall(r'[a-z0-9/]+', normalizar(texto))]


def buscar_en_carta(herramientas, texto):
    """Platos que coinciden con lo que el cliente menciona: (por nombre o categoría, solo por descripción)."""
    claves = [p for p in _palabras(texto) if len(p) >= 3 and p not in VACIAS]
    if not claves:
        return [], [], []
    fuertes, debiles = [], []
    for plato in herramientas.platos_disponibles().order_by('categoria__orden', 'categoria__nombre', 'precio'):
        nombre = set(_palabras(' '.join([plato.nombre, plato.categoria.nombre, plato.alias.replace(',', ' ')])))
        descripcion = set(_palabras(plato.descripcion))
        if any(any(n.startswith(c) for n in nombre) for c in claves):
            fuertes.append(plato)
        elif any(any(d.startswith(c) for d in descripcion) for c in claves):
            debiles.append(plato)
    encontradas = [c for c in claves if any(
        any(w.startswith(c) for w in _palabras(f'{p.nombre} {p.categoria.nombre} {p.alias} {p.descripcion}'))
        for p in fuertes + debiles
    )]
    return fuertes, debiles, encontradas


def _linea_plato(plato):
    detalle = f' _({plato.descripcion.rstrip(".")})_' if plato.descripcion else ''
    return f'• *{plato.nombre}* — {soles(plato.precio)}{detalle}'


def _opciones(herramientas, texto):
    fuertes, debiles, encontradas = buscar_en_carta(herramientas, texto)
    if not fuertes and not debiles:
        return ''
    tema = ' y '.join(dict.fromkeys(encontradas)) or 'eso'
    principales = fuertes or debiles
    lineas = [f'¡Claro! 😊 En *{tema}* tenemos estas opciones:', *[_linea_plato(p) for p in principales[:8]]]
    if fuertes and debiles:
        lineas.append('\nY si es para compartir, también te pueden interesar:')
        lineas.extend(_linea_plato(p) for p in debiles[:4])
    lineas.append('\n¿Cuál te provoca y cuántos te preparo? 🍗' if len(principales) > 1 else '\n¿Cuántos te preparo?')
    return '\n'.join(lineas)


def _recomendacion(herramientas):
    platos = list(herramientas.platos_disponibles().order_by('categoria__orden', '-precio'))
    if not platos:
        return 'Por ahora no tenemos platos disponibles. 🙏'
    combo = next((p for p in platos if 'combo' in normalizar(p.categoria.nombre) or 'combo' in normalizar(p.nombre)), None)
    plato = combo or platos[0]
    detalle = f' ({plato.descripcion.rstrip(".")})' if plato.descripcion else ''
    return (
        f'¡Te recomiendo el *{plato.nombre}*{detalle} a {soles(plato.precio)}! Es el favorito de nuestros clientes 😋 '
        '¿Te lo preparo?'
    )


def _subtotal(herramientas):
    return sum((Decimal(i['precio']) * i['cantidad'] for i in herramientas.borrador['items']), Decimal('0'))


def _categorias(herramientas):
    nombres = list(dict.fromkeys(p.categoria.nombre for p in herramientas.platos_disponibles().order_by('categoria__orden')))
    return ', '.join(f'*{n.lower()}*' for n in nombres[:4])


def responder_simulado(herramientas, texto):
    t = normalizar(texto)
    respuestas = []
    lista_opciones = False

    if any(palabra in t for palabra in ('cancelar pedido', 'empezar de nuevo', 'borrar pedido')):
        herramientas.vaciar()
        return ['Listo, empezamos de nuevo 👍 ' + herramientas.pedir_datos_faltantes()]

    pide_carta = any(palabra in t for palabra in ('carta', 'menu')) or (
        any(palabra in t for palabra in ('que tienen', 'que venden', 'que hay', 'precios'))
        and not any(buscar_en_carta(herramientas, texto)[:2])
    )
    saludo = any(t.startswith(s) for s in SALUDOS)

    items = interpretar_items(herramientas, texto)
    if items:
        resultado = herramientas.agregar_items(items)
        respuestas.append(
            '¡Perfecto! 🙌 Agregué a tu pedido: ' + ', '.join(resultado['agregados'])
            + f'. Llevas {soles(_subtotal(herramientas))}.'
        )

    metodo = next((m for m in ('yape', 'plin', 'transferencia') if m in t), None)
    porcentaje = None
    if re.search(r'\b50\s*%?|mitad|adelanto', t):
        porcentaje = 50
    elif re.search(r'\b100\s*%?|completo|todo|total', t) and not items:
        porcentaje = 100
    if metodo or porcentaje:
        herramientas.registrar_pago(metodo, porcentaje)
        partes = []
        if metodo:
            partes.append(f'pagas con *{metodo.title()}*')
        if porcentaje:
            partes.append(f'adelanto del *{porcentaje}%*')
        respuestas.append('Anotado 👌 ' + ' y '.join(partes).capitalize() + '.')

    direccion = re.search(r'(?:direccion|dir|vivo en|entregar en)\s*(?:es)?\s*[:\-]?\s*(.+)', texto, re.IGNORECASE)
    if direccion is None and re.match(r'\s*(av\.?|avenida|jr\.?|jiron|calle|psje\.?|pasaje|mz\.?)\s', t):
        direccion = re.match(r'(.+)', texto)
    if direccion:
        herramientas.registrar_direccion(direccion.group(1))
        respuestas.append('🏠 Anoté tu dirección.')

    nombre = re.search(r'(?:me llamo|soy|mi nombre es)\s+([a-záéíóúñ]+(?:\s+[a-záéíóúñ]+)?)', texto, re.IGNORECASE)
    if nombre:
        herramientas.registrar_nombre(nombre.group(1).title())
        respuestas.append(f'¡Mucho gusto, {nombre.group(1).split()[0].title()}! 😊')

    if 'resumen' in t:
        return [herramientas.resumen_pedido()]

    if pide_carta or (saludo and not herramientas.borrador['items'] and not items):
        bienvenida = herramientas.restaurante.mensaje_bienvenida or f'¡Hola! 👋 Bienvenido a {herramientas.restaurante.nombre}.'
        if saludo:
            respuestas.append(bienvenida)
        respuestas.append(herramientas.consultar_carta())
    elif not items and not direccion and not nombre and not (metodo or porcentaje):
        if re.search(r'recomi|sugie|que me das|lo mejor|mas pedido|favorito', t):
            respuestas.append(_recomendacion(herramientas))
            lista_opciones = True
        elif re.search(r'delivery|envio|cuanto (cobran|cuesta) (el|la) (envio|delivery)', t):
            r = herramientas.restaurante
            respuestas.append(
                f'🛵 El delivery cuesta {soles(r.costo_delivery)} y llegamos hasta {r.radio_cobertura_km} km. '
                f'La preparación toma unos {r.tiempo_preparacion_min} min.'
            )
        elif re.search(r'demora|tarda|cuanto tiempo|en cuanto', t):
            respuestas.append(f'🕒 Preparamos tu pedido en unos {herramientas.restaurante.tiempo_preparacion_min} min, más el tiempo de traslado.')
        elif re.search(r'^(gracias|muchas gracias|grax|thank)', t):
            respuestas.append('¡Con gusto! 😊 Aquí estoy para lo que necesites.')
        else:
            opciones = _opciones(herramientas, texto)
            if opciones:
                respuestas.append(opciones)
                lista_opciones = True
            elif not re.fullmatch(r'(ok|okay|si|dale|listo|ya|bueno|perfecto|claro)\W*', t):
                respuestas.append(
                    'Mmm, no estoy seguro de haberte entendido 🤔. Puedes preguntarme por '
                    f'{_categorias(herramientas) or "nuestros platos"}, o escribir *carta* para ver todo el menú.'
                )
                if not herramientas.borrador['items']:
                    lista_opciones = True

    siguiente = '' if lista_opciones else herramientas.pedir_datos_faltantes()
    if siguiente:
        respuestas.append(siguiente)
    return ['\n\n'.join(r for r in respuestas if r)] if respuestas else []


# --- Modo LLM (Gemini u OpenAI) ------------------------------------------------------------------------------

TOOLS = [
    {
        'type': 'function',
        'function': {
            'name': 'consultar_carta',
            'description': 'Devuelve la carta con los platos disponibles y sus precios.',
            'parameters': {'type': 'object', 'properties': {}},
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'armar_pedido',
            'description': 'Agrega platos al pedido en curso. Úsala solo cuando el cliente ya eligió plato y cantidad. Usa el nombre exacto de la carta.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'items': {
                        'type': 'array',
                        'items': {
                            'type': 'object',
                            'properties': {
                                'nombre': {'type': 'string'},
                                'cantidad': {'type': 'integer', 'minimum': 1},
                                'notas': {'type': 'string'},
                            },
                            'required': ['nombre', 'cantidad'],
                        },
                    },
                },
                'required': ['items'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'quitar_plato',
            'description': 'Quita un plato del pedido en curso.',
            'parameters': {'type': 'object', 'properties': {'nombre': {'type': 'string'}}, 'required': ['nombre']},
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'registrar_datos',
            'description': 'Guarda datos de entrega y pago que el cliente mencione.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'nombre_cliente': {'type': 'string'},
                    'direccion': {'type': 'string'},
                    'referencia': {'type': 'string'},
                    'metodo_pago': {'type': 'string', 'enum': ['yape', 'plin', 'transferencia']},
                    'porcentaje_adelanto': {'type': 'integer', 'description': '50 o 100'},
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'pedir_datos_faltantes',
            'description': 'Indica qué dato falta para cerrar el pedido y el texto sugerido para pedirlo.',
            'parameters': {'type': 'object', 'properties': {}},
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'resumen_pedido',
            'description': 'Devuelve el resumen con totales, tiempo estimado e instrucciones de pago.',
            'parameters': {'type': 'object', 'properties': {}},
        },
    },
]


def _ejecutar(herramientas, nombre, argumentos):
    if nombre == 'consultar_carta':
        return herramientas.consultar_carta()
    if nombre == 'armar_pedido':
        resultado = herramientas.agregar_items(argumentos.get('items', []))
        return {**resultado, 'subtotal': soles(_subtotal(herramientas)), 'faltan': herramientas.datos_faltantes()}
    if nombre == 'quitar_plato':
        return herramientas.quitar_item(argumentos.get('nombre', ''))
    if nombre == 'registrar_datos':
        if argumentos.get('nombre_cliente'):
            herramientas.registrar_nombre(argumentos['nombre_cliente'])
        if argumentos.get('direccion'):
            herramientas.registrar_direccion(argumentos['direccion'], argumentos.get('referencia', ''))
        return herramientas.registrar_pago(argumentos.get('metodo_pago'), argumentos.get('porcentaje_adelanto'))
    if nombre == 'pedir_datos_faltantes':
        return {'faltan': herramientas.datos_faltantes(), 'sugerencia': herramientas.pedir_datos_faltantes()}
    if nombre == 'resumen_pedido':
        return herramientas.resumen_pedido()
    return {'error': f'Herramienta desconocida: {nombre}'}


def _carta_para_prompt(herramientas):
    lineas, categoria = [], None
    for plato in herramientas.platos_disponibles().order_by('categoria__orden', 'categoria__nombre', 'precio'):
        if plato.categoria.nombre != categoria:
            categoria = plato.categoria.nombre
            lineas.append(f'[{categoria}]')
        detalle = f' — {plato.descripcion}' if plato.descripcion else ''
        lineas.append(f'- {plato.nombre}: {soles(plato.precio)}{detalle}')
    return '\n'.join(lineas) or '(sin platos disponibles por ahora)'


def _estado_para_prompt(herramientas):
    b = herramientas.borrador
    items = ', '.join(f'{i["cantidad"]} x {i["nombre"]}' for i in b['items']) or 'vacío'
    datos = [f'Platos: {items}']
    if b['items']:
        datos.append(f'Subtotal: {soles(_subtotal(herramientas))}')
    if b.get('direccion'):
        datos.append(f'Dirección: {b["direccion"]}')
    if b.get('latitud') is not None:
        datos.append('Ubicación de WhatsApp: recibida' + (' (FUERA de cobertura)' if b.get('fuera_de_cobertura') else ''))
    if b.get('metodo_pago'):
        datos.append(f'Método de pago: {b["metodo_pago"]}')
    if b.get('porcentaje_adelanto'):
        datos.append(f'Adelanto: {b["porcentaje_adelanto"]}%')
    faltan = herramientas.datos_faltantes()
    datos.append('Falta: ' + (', '.join(faltan) if faltan else 'nada'))
    cliente = herramientas.conversacion.cliente
    if cliente and cliente.nombre:
        datos.append(f'Nombre del cliente: {cliente.nombre}')
    return '\n'.join(datos)


def _prompt_sistema(herramientas):
    r = herramientas.restaurante
    return f"""Eres el asistente virtual de pedidos por WhatsApp de la pollería "{r.nombre}" en Perú.

CÓMO HABLAS
- Conversas como una persona real de atención al cliente: cálida, natural y en español peruano.
- Mensajes cortos para WhatsApp (2 a 6 líneas), 1 o 2 emojis como máximo. Negrita con *un asterisco*, viñetas con •.
- Entiende lenguaje natural, errores de ortografía y jerga ("un cuartito", "algo pa' tomar", "una helada").
  Nunca respondas "no te entendí" si puedes deducir la intención; si de verdad no está claro, ofrece 2 o 3 opciones concretas.
- No repitas saludos ni la carta completa en cada mensaje. Una sola pregunta a la vez.

CÓMO VENDES
- Si el cliente menciona un producto o categoría en general (ej. "pollo", "bebidas", "algo para compartir"),
  responde con las opciones de la carta que coincidan, con precio y una descripción corta, y pregunta cuál y cuántos.
  Ejemplo: "¡Claro! En pollo a la brasa tenemos: • *1/4 de pollo* — S/ 18.90 ... ¿Cuál te provoca? 🍗"
- Si el pedido es concreto (plato + cantidad, o claramente uno), llama a armar_pedido y confirma lo agregado con el subtotal.
- Si es ambiguo (ej. "un pollo" puede ser 1/4, 1/2 o entero), pregunta antes de agregar.
- Si piden una recomendación, sugiere 1 o 2 platos reales de la carta (por ejemplo un combo) con su precio.
- Puedes sugerir una bebida o un extra una sola vez, sin insistir.
- Solo vendes lo que está en la CARTA de abajo. Nunca inventes platos, precios, promociones ni horarios.

CÓMO CIERRAS EL PEDIDO (en este orden, guiando con naturalidad hacia lo que falte)
1. Platos.
2. Ubicación: el cliente debe compartir su ubicación de WhatsApp (clip ➜ Ubicación). Si escribe una dirección,
   guárdala con registrar_datos y pídele igual que comparta la ubicación para calcular el delivery.
3. Método de pago: Yape, Plin o transferencia.
4. Adelanto: 50% (el resto al recibir) o 100%.
5. Cuando tengas método y adelanto, llama a resumen_pedido y comparte ese resumen tal cual (incluye los datos para pagar)
   y pide la captura del comprobante. El sistema registra el pedido solo al recibir la captura: tú no lo confirmes.
- Si el cliente cambia algo, usa quitar_plato / armar_pedido. Si quiere empezar de nuevo, quita los platos.
- Si preguntan algo fuera de tema, responde en una línea y vuelve amablemente al pedido.

DATOS DEL LOCAL
- Delivery: {soles(r.costo_delivery)}. Cobertura: {r.radio_cobertura_km} km. Preparación: {r.tiempo_preparacion_min} min aprox.

CARTA (solo lo disponible hoy)
{_carta_para_prompt(herramientas)}

ESTADO ACTUAL DEL PEDIDO
{_estado_para_prompt(herramientas)}"""


def _historial(conversacion):
    mensajes = list(conversacion.mensajes.exclude(texto='').order_by('-creado_en', '-id')[:HISTORIAL])
    return [
        {'role': 'user' if m.direccion == Mensaje.Direccion.ENTRANTE else 'assistant', 'content': m.texto}
        for m in reversed(mensajes)
    ]


def _proveedor():
    """URL, clave y modelos a probar en orden."""
    if settings.GEMINI_API_KEY:
        modelos = [settings.GEMINI_MODEL, *settings.GEMINI_FALLBACK_MODELS]
        return GEMINI_URL, settings.GEMINI_API_KEY, list(dict.fromkeys(modelos))
    return OPENAI_URL, settings.OPENAI_API_KEY, [settings.OPENAI_MODEL]


def _completar(mensajes, estado):
    url, clave, modelos = _proveedor()
    # Una vez que un modelo respondió, se sigue con él durante toda la respuesta.
    modelos = [estado['modelo']] if estado.get('modelo') else modelos
    error = None
    for modelo in modelos:
        response = requests.post(
            url,
            headers={'Authorization': f'Bearer {clave}'},
            json={'model': modelo, 'messages': mensajes, 'tools': TOOLS, 'temperature': 0.5},
            timeout=TIMEOUT_SECONDS,
        )
        if response.status_code in REINTENTABLES:
            logger.info('Modelo %s no disponible (%s), probando el siguiente.', modelo, response.status_code)
            error = requests.HTTPError(f'{modelo}: {response.status_code}', response=response)
            continue
        response.raise_for_status()
        estado['modelo'] = modelo
        return response.json()['choices'][0]['message']
    raise error or requests.RequestException('Sin modelos configurados.')


def responder_llm(herramientas, texto):
    mensajes = [{'role': 'system', 'content': _prompt_sistema(herramientas)}, *_historial(herramientas.conversacion)]
    if not mensajes[-1:] or mensajes[-1].get('content') != texto:
        mensajes.append({'role': 'user', 'content': texto})

    estado = {}
    for _ in range(MAX_PASOS):
        mensaje = _completar(mensajes, estado)
        llamadas = mensaje.get('tool_calls') or []
        if not llamadas:
            contenido = (mensaje.get('content') or '').strip()
            return [contenido or herramientas.pedir_datos_faltantes()]
        # Se devuelve el mensaje completo: Gemini necesita su thought_signature en extra_content.
        mensajes.append(mensaje)
        for llamada in llamadas:
            herramientas.uso_herramientas = True
            argumentos = json.loads(llamada['function'].get('arguments') or '{}')
            resultado = _ejecutar(herramientas, llamada['function']['name'], argumentos)
            mensajes.append({
                'role': 'tool',
                'tool_call_id': llamada['id'],
                'content': resultado if isinstance(resultado, str) else json.dumps(resultado, ensure_ascii=False),
            })
    return [herramientas.pedir_datos_faltantes()]


def responder(conversacion, texto):
    """Devuelve la lista de textos a enviar al cliente."""
    herramientas = Herramientas(conversacion)
    if simulado('ia'):
        return responder_simulado(herramientas, texto)
    try:
        return responder_llm(herramientas, texto)
    except (requests.RequestException, KeyError, IndexError, ValueError) as error:
        logger.warning('El LLM falló, responde el asistente por reglas: %s', error)
        if getattr(herramientas, 'uso_herramientas', False):
            # El pedido ya cambió a medias: no reinterpretar el mensaje para no duplicar platos.
            return ['Listo 👍 ' + (herramientas.pedir_datos_faltantes() or herramientas.resumen_pedido())]
        return responder_simulado(herramientas, texto)
