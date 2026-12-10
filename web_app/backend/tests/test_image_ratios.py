import base64
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from flask import Flask, request
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import web_config
from app.services import image_client
from app.services.config_service import get_public_config
from app.services.gpt_image import build_size
from app.services.request_parsers import parse_generation_settings


class ImageRatioTests(unittest.TestCase):
    def test_registry_has_channel_specific_capabilities(self):
        models = web_config.IMAGE_MODELS
        for label in ('nano banana2', 'API易 Nano Banana 2.1', 'kuai稳定banana2'):
            self.assertEqual(len(models[label]['allowed_ratios']), 14)
            self.assertIn('1:8', models[label]['allowed_ratios'])
        for label in ('gemini2', 'gemini pro', '企业t3nano banana2', '企业t3nano banana pro', 'nano banana pro', 'kuai稳定banana pro'):
            self.assertEqual(len(models[label]['allowed_ratios']), 10)
            self.assertIn('4:5', models[label]['allowed_ratios'])
        self.assertEqual(len(models['gemini-nano-banana-2.1']['allowed_ratios']), 11)
        self.assertNotIn('1:8', models['gemini-nano-banana-2.1']['allowed_ratios'])
        for label in ('API易 gpt-image-2.6-all', 'meinianda gpt-image-2.6-flare'):
            self.assertEqual(len(models[label]['allowed_ratios']), 15)
            self.assertEqual(models[label]['custom_ratio_max'], 3)

    def test_public_config_exposes_custom_limits_and_new_presets(self):
        with patch('core.data_manager.load_json_data', return_value={
                'image_model': 'meinianda gpt-image-2.6-flare', 'ratio': '7:5'}):
            config = get_public_config()
        self.assertEqual(config['defaults']['ratio'], '7:5')
        self.assertTrue({'1:2', '2:1', '1:3', '3:1', '9:21'} <= {option['value'] for option in config['ratio_options']})
        flare = next(model for model in config['models'] if model['label'] == 'meinianda gpt-image-2.6-flare')
        self.assertEqual(flare['custom_ratio_max'], 3)

    def test_banana3_web_models_use_their_own_keys_and_save_the_final_image(self):
        labels = ('API易 Nano Banana 3', 'meinianda Nano Banana 3')
        public = {item['label']: item for item in get_public_config()['models']}
        for label in labels:
            self.assertEqual(public[label]['allowed_resolutions'], ['1K', '2K', '4K', '8K'])
            self.assertEqual(len(public[label]['allowed_ratios']), 14)
            self.assertTrue(public[label]['supports_text_only_generation'])

        buffer = io.BytesIO()
        Image.new('RGB', (16, 16), 'red').save(buffer, format='JPEG')
        final_jpeg = buffer.getvalue()
        response = Mock(status_code=200)
        response.json.return_value = {'candidates': [{'content': {'parts': [
            {'inlineData': {'mimeType': 'image/png', 'data': 'intermediate'}},
            {'text': 'final image follows'},
            {'inlineData': {'mimeType': 'image/jpeg', 'data': base64.b64encode(final_jpeg).decode()}},
        ]}}]}
        app = Flask(__name__)
        env = {
            'WEB_APIYI_KEY': 'web-apiyi',
            'WEB_MEINIANDA_KEY': 'web-meinianda',
            'APIYI_API_KEY': 'desktop-only',
        }
        with tempfile.TemporaryDirectory() as folder, patch.dict('os.environ', env):
            ref = Path(folder) / 'ref.png'
            Image.new('RGB', (16, 16), 'blue').save(ref)
            for label, host, header, value, refs, size, ratio, timeout in (
                (labels[0], 'api.apiyi.com', 'Authorization', 'Bearer web-apiyi', [], '1K', '4:5', 360),
                (labels[1], 'meinianda.top', 'x-goog-api-key', 'web-meinianda', [str(ref)], '8K', '1:8', 900),
            ):
                with self.subTest(label=label), app.test_request_context(method='POST', data={
                    'image_model': label, 'ratio_label': ratio, 'image_resolution': size,
                }), patch.object(image_client, '_post', return_value=response) as post:
                    settings = parse_generation_settings(request)
                    output = Path(image_client.generate_image(
                        'test', settings.effective_image_key, settings.ratio_value, refs,
                        folder, image_size=settings.image_resolution, model_config=settings.model_config,
                    ))
                    self.assertEqual(output.suffix, '.jpg')
                    self.assertEqual(output.read_bytes(), final_jpeg)
                    post.assert_called_once()
                    url = post.call_args.args[0]
                    args = post.call_args.kwargs
                    self.assertEqual(url, f'https://{host}/v1beta/models/gemini-nano-banana-3:generateContent')
                    self.assertEqual(args['headers'], {'Content-Type': 'application/json', header: value})
                    self.assertEqual(args['timeout'], timeout)
                    self.assertEqual(args['total_timeout'], timeout)
                    self.assertEqual(args['json']['generationConfig']['imageConfig'], {
                        'imageSize': size, 'aspectRatio': ratio,
                    })
                    self.assertEqual(len(args['json']['contents'][0]['parts']), 1 + len(refs))

    def test_parser_preserves_valid_custom_ratio_and_rejects_unsupported_ratio(self):
        app = Flask(__name__)
        with patch('core.data_manager.load_json_data', return_value={}):
            for label, raw, expected in (
                ('meinianda gpt-image-2.6-flare', '7：5', '7:5'),
                ('API易 gpt-image-2.6-all', '3:1', '3:1'),
                ('gemini2', '4:5', '4:5'),
            ):
                with app.test_request_context(method='POST', data={'image_model': label, 'ratio_label': raw}):
                    settings = parse_generation_settings(request)
                    self.assertEqual(settings.ratio_value, expected)
            for label, ratio in (
                ('gemini2', '1:8'), ('gemini-nano-banana-2.1', '8:1'),
                ('meinianda gpt-image-2.6-flare', '4:1'),
                ('meinianda gpt-image-2.6-flare', '0:1'),
                ('meinianda gpt-image-2.6-flare', 'invalid'),
            ):
                with app.test_request_context(method='POST', data={'image_model': label, 'ratio_label': ratio}):
                    with self.assertRaisesRegex(ValueError, '比例'):
                        parse_generation_settings(request)

    def test_custom_flare_ratio_reaches_upstream_payload(self):
        buffer = io.BytesIO()
        Image.new('RGB', (16, 16), 'blue').save(buffer, format='PNG')
        response = Mock(status_code=200)
        response.raw._connection = None
        response.raw._fp = None
        response.raw.read1.return_value = b''
        response.json.return_value = {'data': [{'b64_json': base64.b64encode(buffer.getvalue()).decode()}]}
        with tempfile.TemporaryDirectory() as folder, patch.object(image_client.requests, 'post', return_value=response) as post:
            image_client.generate_image('circle', 'fake-key', '7:5', [], folder,
                                        model_config=web_config.IMAGE_MODELS['meinianda gpt-image-2.6-flare'])
        self.assertEqual(post.call_args.kwargs['json']['size'], '1008x720')

    def test_apiyi_boundary_sizes_stay_inside_three_to_one(self):
        for ratio in ('1:3', '3:1'):
            for resolution in ('1K', '2K', '4K'):
                width, height = map(int, build_size(ratio, resolution, 'apiyi_26').split('x'))
                self.assertEqual(max(width, height), 3 * min(width, height))


if __name__ == '__main__':
    unittest.main()
