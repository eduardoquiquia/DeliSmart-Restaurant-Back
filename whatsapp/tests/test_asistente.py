import json
from unittest import mock

from django.test import TestCase, override_settings

from core.testing import crear_carta, crear_cliente, crear_restaurante
from whatsapp.models import Conversacion
from whatsapp.servicios import asistente
from whatsapp.servicios.integraciones import simulado


def conversacion_nueva():
    restaurante = crear_restaurante()
    crear_carta(restaurante)
    cliente = crear_cliente(restaurante)
    return Conversacion.objects.create(restaurante=restaurante, telefono=cliente.telefono, cliente=cliente)


def respuesta_http(status, cuerpo=None):
    response = mock.Mock(status_code=status)
    response.json.return_value = cuerpo or {}
    response.raise_for_status.return_value = None
    return response


def mensaje_llm(contenido=None, tool_calls=None):
    return {'choices': [{'message': {'role': 'assistant', 'content': contenido, 'tool_calls': tool_calls}}]}


@override_settings(IA_MOCK=True)
class AsistenteSimuladoTests(TestCase):
    def setUp(self):
        self.conversacion = conversacion_nueva()

    def responder(self, texto):
        self.conversacion.refresh_from_db()
        return '\n'.join(asistente.responder(self.conversacion, texto))

    def test_una_palabra_lista_las_opciones_de_la_carta(self):
        texto = self.responder('pollo')
        self.assertIn('¡Claro!', texto)
        self.assertIn('Pollo a la brasa entero', texto)
        self.assertIn('1/4 de pollo a la brasa', texto)
        self.assertIn('S/ 60.00', texto)
        self.assertNotIn('Inca Kola', texto)
        self.assertNotIn('No te entendí', texto)

    def test_sinonimos_y_plurales(self):
        self.assertIn('Inca Kola 1.5L', self.responder('algo para tomar'))
        self.assertIn('Inca Kola 1.5L', self.responder('¿qué bebidas tienen?'))

    def test_agrega_platos_y_guia_al_siguiente_paso(self):
        texto = self.responder('quiero 2 pollo entero')
        self.assertIn('2 x Pollo a la brasa entero', texto)
        self.assertIn('S/ 120.00', texto)
        self.assertIn('ubicación', texto)

    def test_una_sola_burbuja_por_respuesta(self):
        self.assertEqual(len(asistente.responder(self.conversacion, 'hola')), 1)


@override_settings(IA_MOCK=False, GEMINI_API_KEY='clave-de-prueba', GEMINI_MODEL='modelo-a',
                   GEMINI_FALLBACK_MODELS=['modelo-b'], INTEGRATIONS_MOCK=True)
class AsistenteLLMTests(TestCase):
    def setUp(self):
        self.conversacion = conversacion_nueva()

    def test_usa_gemini_aunque_integraciones_esten_simuladas(self):
        self.assertFalse(simulado('ia'))
        self.assertTrue(simulado('whatsapp'))

    def test_function_calling_arma_el_pedido_con_la_carta_en_el_prompt(self):
        llamada = {'id': 'c1', 'type': 'function', 'function': {
            'name': 'armar_pedido', 'arguments': json.dumps({'items': [{'nombre': 'Inca Kola 1.5L', 'cantidad': 2}]}),
        }}
        respuestas = [
            respuesta_http(200, mensaje_llm(tool_calls=[llamada])),
            respuesta_http(200, mensaje_llm('¡Listo! Agregué 2 Inca Kola 🥤')),
        ]
        with mock.patch('whatsapp.servicios.asistente.requests.post', side_effect=respuestas) as post:
            textos = asistente.responder(self.conversacion, 'dos inca kolas')
        self.assertEqual(textos, ['¡Listo! Agregué 2 Inca Kola 🥤'])
        primera = post.call_args_list[0]
        self.assertIn('generativelanguage.googleapis.com', primera.args[0])
        self.assertIn('Pollo a la brasa entero: S/ 60.00', primera.kwargs['json']['messages'][0]['content'])
        resultado_tool = json.loads(post.call_args_list[1].kwargs['json']['messages'][-1]['content'])
        self.assertEqual(resultado_tool['subtotal'], 'S/ 20.00')
        self.conversacion.refresh_from_db()
        self.assertEqual(self.conversacion.borrador['items'][0]['cantidad'], 2)

    def test_modelo_saturado_prueba_el_siguiente(self):
        respuestas = [respuesta_http(503), respuesta_http(200, mensaje_llm('¡Hola! 🍗'))]
        with mock.patch('whatsapp.servicios.asistente.requests.post', side_effect=respuestas) as post:
            self.assertEqual(asistente.responder(self.conversacion, 'hola'), ['¡Hola! 🍗'])
        self.assertEqual([c.kwargs['json']['model'] for c in post.call_args_list], ['modelo-a', 'modelo-b'])

    def test_si_el_llm_falla_responde_el_asistente_por_reglas(self):
        with mock.patch('whatsapp.servicios.asistente.requests.post', return_value=respuesta_http(503)):
            texto = '\n'.join(asistente.responder(self.conversacion, 'pollo'))
        self.assertIn('Pollo a la brasa entero', texto)
