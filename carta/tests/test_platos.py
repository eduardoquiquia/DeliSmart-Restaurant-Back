import io
import shutil
import tempfile

from django.test import TestCase, override_settings
from PIL import Image

from carta.models import Categoria, Plato
from core.testing import cliente_api, crear_restaurante, crear_usuario

MEDIA = tempfile.mkdtemp()


def imagen_png():
    buffer = io.BytesIO()
    Image.new('RGB', (4, 4), '#c8102e').save(buffer, 'PNG')
    buffer.name = 'pollo.png'
    buffer.seek(0)
    return buffer


@override_settings(MEDIA_ROOT=MEDIA)
class ImagenPlatoTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        restaurante = crear_restaurante()
        self.api = cliente_api(crear_usuario(restaurante))
        self.categoria = Categoria.objects.create(restaurante=restaurante, nombre='Pollos')

    def datos(self, **extra):
        return {'nombre': 'Pollo entero', 'categoria': self.categoria.id, 'precio': '62.00', **extra}

    def test_crea_plato_con_url_de_imagen(self):
        url = 'https://images.example.com/pollo.jpg'
        response = self.api.post('/api/v1/platos/', self.datos(image_url=url), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['image_url'], url)
        self.assertFalse(response.data['imagen'])

    def test_rechaza_url_invalida(self):
        response = self.api.post('/api/v1/platos/', self.datos(image_url='no-es-url'), format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('image_url', response.data)

    def test_url_reemplaza_el_archivo_subido(self):
        response = self.api.post('/api/v1/platos/', self.datos(imagen=imagen_png()), format='multipart')
        self.assertEqual(response.status_code, 201, response.data)
        plato = Plato.objects.get(pk=response.data['id'])
        self.assertTrue(plato.imagen)

        response = self.api.patch(
            f'/api/v1/platos/{plato.id}/', {'image_url': 'https://images.example.com/pollo.jpg'}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        plato.refresh_from_db()
        self.assertFalse(plato.imagen)
        self.assertEqual(plato.image_url, 'https://images.example.com/pollo.jpg')
