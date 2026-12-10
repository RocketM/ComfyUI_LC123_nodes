"""Run with python -m unittest discover -s tests, without starting ComfyUI."""

import importlib
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

package = types.ModuleType('lc_metadata_test')
package.__path__ = [str(Path(__file__).resolve().parents[1])]
sys.modules[package.__name__] = package
folders = types.ModuleType('folder_paths')
pipe = types.ModuleType('lc_metadata_test.lc_pipe_io')
pipe.PIPE_TYPE = 'LC_PIPE'
with patch.dict(sys.modules, {'folder_paths': folders, pipe.__name__: pipe}):
    metadata = importlib.import_module('lc_metadata_test.lc_lora_metadata')
    hashes = importlib.import_module('lc_metadata_test.lc_civitai_hashes')
    save = importlib.import_module('lc_metadata_test.lc_save_image')


def graph(rows, model=True, clip=True):
    inputs = {'lora_rows': json.dumps(rows)}
    if model:
        inputs['model'] = ['0', 0]
    if clip:
        inputs['clip'] = ['0', 1]
    return {
        '1': {'class_type': 'LCLoraLoader', 'inputs': inputs},
        '2': {'class_type': 'ExampleImage', 'inputs': {'model': ['1', 0], 'clip': ['1', 1]}},
        '3': {'class_type': 'LCSaveImage', 'inputs': {'images': ['2', 0]}},
    }


class LCLoraMetadataTests(unittest.TestCase):
    def test_rainsounds_loader_weights_and_optional_connections(self):
        rows = [{'on': True, 'lora': 'shared.safetensors', 'strength': 0.7},
                {'on': True, 'lora': 'split.safetensors', 'strength': -0.3, 'strengthTwo': 0.2},
                {'on': True, 'lora': 'clip.safetensors', 'strength': 0, 'strengthTwo': 0.8},
                {'on': False, 'lora': 'off.safetensors', 'strength': 1},
                {'on': True, 'lora': 'zero.safetensors', 'strength': 0, 'strengthTwo': 0},
                {'lora': 'unset.safetensors', 'strength': 1},
                {'on': True, 'lora': 'default.safetensors'},
                {'on': True, 'lora': 'invalid.safetensors', 'strength': 'bad'}]
        for model, clip in [(True, True), (True, False), (False, True), (False, False)]:
            with self.subTest(model=model, clip=clip):
                prompt = graph(rows, model, clip)
                prompt['1']['class_type'] = 'RainSoundsGroupLoraLoader'
                result = metadata.collect_lora_metadata(prompt, '3')['loras']
                expected = [(0.7, 0.7), (-0.3, 0.2), (0, 0.8), (1, 1), (0, 0), (1, 1), (1, 1), (0, 0)]
                expected = [(m if model else 0, c if clip else 0) for m, c in expected]
                self.assertEqual([(r['strength_model'], r['strength_clip']) for r in result], expected)
                self.assertEqual([r['enabled'] for r in result], [True, True, True, False, True, False, True, True])
                self.assertEqual([r['nonzero_or_unresolved'] for r in result],
                                 [r['enabled'] and (m != 0 or c != 0) for r, (m, c) in zip(result, expected)])
                self.assertTrue(all(r['scope'] == 'image_upstream' for r in result))

    def test_rainsounds_hash_scan_matches_loader_row_defaults(self):
        rows = json.dumps([{'on': True, 'lora': 'clip.safetensors', 'strength': 0, 'strengthTwo': 0.8},
                           {'on': True, 'lora': 'default.safetensors'},
                           {'on': False, 'lora': 'off.safetensors', 'strength': 1},
                           {'lora': 'unset.safetensors', 'strength': 1},
                           {'on': True, 'lora': 'invalid.safetensors', 'strength': 'bad'},
                           {'on': True, 'lora': 'zero.safetensors', 'strength': 0}])
        for kind in ('RainSoundsGroupLoraLoader', 'RainSoundsGroupLoraLoaderStack'):
            for payload in ({'inputs': {'lora_rows': rows}}, {'widgets_values': [rows]},
                            {'widgets_values': {'lora_rows': rows}}):
                with self.subTest(kind=kind, payload=payload):
                    prompt = {'1': {'class_type': kind, **payload}}
                    self.assertEqual(hashes._collect_from_prompt(prompt),
                                     [('clip.safetensors', 'loras'), ('default.safetensors', 'loras')])
                    self.assertEqual(hashes._collect_from_prompt(prompt, {'1'}), [])

    def test_rainsounds_stack_chain_and_unselected_branch(self):
        prompt = graph([{'on': True, 'lora': 'direct.safetensors', 'strength': 0.7}])
        prompt['1']['class_type'] = 'RainSoundsGroupLoraLoader'
        prompt['1']['inputs']['lora_stack'] = ['stack', 0]
        prompt['stack'] = {'class_type': 'RainSoundsGroupLoraLoaderStack', 'inputs': {'lora_rows': json.dumps([
            {'on': True, 'lora': 'stack.safetensors', 'strength': 0.3, 'strengthTwo': 0.8},
            {'on': False, 'lora': 'off.safetensors', 'strength': 1}])}}
        prompt['unused'] = {'class_type': 'RainSoundsGroupLoraLoaderStack', 'inputs': {'lora_rows': json.dumps([
            {'on': True, 'lora': 'unused.safetensors', 'strength': 1}])}}
        prompt['switch'] = {'class_type': 'LCBooleanSwitch', 'inputs': {
            'state': True, 'on_true': ['1', 0], 'on_false': ['unused', 0]}}
        prompt['2']['inputs'] = {'model': ['switch', 0]}
        data = metadata.collect_lora_metadata(prompt, '3')
        self.assertEqual([r['filename'] for r in data['loras']],
                         ['direct.safetensors', 'stack.safetensors', 'off.safetensors', 'unused.safetensors'])
        self.assertEqual((data['loras'][1]['strength_model'], data['loras'][1]['strength_clip']), (0.3, 0.8))
        self.assertEqual(data['loras'][-1]['scope'], 'configured_only')
        with patch.object(hashes, '_resolve', side_effect=lambda name, hint: (name, 'lora')), \
             patch.object(hashes, 'autov2', side_effect=lambda path: path) as digest:
            result = hashes.collect_hashes(prompt, save_node_id='3', lora_metadata=data)
        self.assertEqual([call.args[0] for call in digest.call_args_list], ['direct.safetensors', 'stack.safetensors'])
        self.assertEqual(len(result['lora']), 2)

    def test_rainsounds_png_round_trip_with_resources_and_hashes(self):
        prompt = graph([{'on': True, 'lora': 'known.safetensors', 'strength': 0.7, 'strengthTwo': 0.2},
                        {'on': True, 'lora': 'hashed.safetensors', 'strength': 0.3},
                        {'on': False, 'lora': 'off.safetensors', 'strength': 1}])
        prompt['1']['class_type'] = 'RainSoundsGroupLoraLoader'
        with tempfile.TemporaryDirectory() as tmp:
            known, hashed = Path(tmp) / 'known.safetensors', Path(tmp) / 'hashed.safetensors'
            known.write_bytes(b'known test weights')
            hashed.write_bytes(b'unregistered test weights')
            known.with_suffix('.civitai.info').write_text(json.dumps({
                'id': 200, 'modelId': 100, 'model': {'type': 'LORA'},
                'files': [{'hashes': {'SHA256': hashlib.sha256(known.read_bytes()).hexdigest()}}]}), encoding='utf-8')
            with patch.object(folders, 'get_output_directory', return_value=tmp, create=True), \
                 patch.object(folders, 'get_save_image_path', return_value=(tmp, 'test', 1, '', ''), create=True), \
                 patch.object(hashes, '_resolve', side_effect=lambda name, hint: (str(Path(tmp) / name), 'lora')):
                save.LCSaveImage().save(np.zeros((1, 16, 24, 3), dtype=np.float32),
                                       metadata={'positive': 'test'}, prompt=prompt, unique_id='3')
            with Image.open(next(Path(tmp).glob('*.png'))) as image:
                data = json.loads(image.info['lora_metadata'])
                self.assertEqual((data['loras'][0]['strength_model'], data['loras'][0]['strength_clip']), (0.7, 0.2))
                self.assertEqual([r['filename'] for r in data['loras']], ['known.safetensors', 'hashed.safetensors'])
                self.assertEqual(json.loads(image.info['civitaiResources']),
                                 [{'type': 'lora', 'modelId': 100, 'modelVersionId': 200, 'weight': 0.7}])
                expected_hash = hashlib.sha256(hashed.read_bytes()).hexdigest()[:10].upper()
                self.assertEqual(json.loads(image.info['hashes']), {'lora:hashed': expected_hash})
                self.assertIn('Lora hashes:', image.info['parameters'])
                self.assertNotIn('off:', image.info['parameters'])

    def test_upstream_lora_manager_rows_and_text(self):
        for value in ([{'name': 'character', 'strength': 0, 'clipStrength': 0.8, 'active': True}],
                      {'__value__': [{'name': 'character', 'strength': 0, 'clipStrength': 0.8, 'active': True}]}):
            prompt = graph([])
            prompt['1'] = {'class_type': 'Lora Loader (LoraManager)', 'inputs': {'loras': value, 'text': '<lora:character:0:0.8>'}}
            rows = metadata.collect_lora_metadata(prompt, '3')['loras']
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]['strength_model'], rows[0]['strength_clip']), (0, 0.8))
            self.assertEqual(rows[0]['scope'], 'image_upstream')
        prompt['1']['inputs'] = {'text': '<lora:character:0.7:0.2>'}
        row = metadata.collect_lora_metadata(prompt, '3')['loras'][0]
        self.assertEqual((row['strength_model'], row['strength_clip']), (0.7, 0.2))
        self.assertTrue(hashes._lora_enabled({'strength': 0, 'clipStrength': 0.8}))
        self.assertFalse(hashes._lora_enabled({'active': False, 'strength': 1}))

    def test_stack_and_optimizer_merge_keep_weights_and_scope(self):
        for kind, expected in [('LCLoraLoaderStack', (0, 0)), ('LCGroupLoraLoaderStack', (0, 0.8))]:
            prompt = graph([{'lora': 'character.safetensors', 'on': True, 'strength': 0, 'strengthTwo': 0.8}], model=False, clip=False)
            prompt['1']['class_type'] = kind
            row = metadata.collect_lora_metadata(prompt, '3')['loras'][0]
            self.assertEqual((row['strength_model'], row['strength_clip']), expected)
        prompt['1'] = {'class_type': 'LCOptimizer', 'inputs': {'lora': 'turbo.safetensors'}}
        prompt['9'] = {'class_type': 'LCOptimizer', 'inputs': {'lora': 'unused.safetensors'}}
        rows = metadata.collect_lora_metadata(prompt, '3')['loras']
        self.assertEqual((rows[0]['strength_model'], rows[0]['strength_clip']), (0.5, 0))
        self.assertEqual([r['scope'] for r in rows], ['image_upstream', 'configured_only'])

    def test_single_lora_loader_collects_only_first_model_row(self):
        prompt = graph([{'lora': 'single.safetensors', 'on': True, 'strength': 0.7},
                        {'lora': 'unused.safetensors', 'on': True, 'strength': 1}], clip=False)
        prompt['1']['class_type'] = 'LCLoraLoaderSingle'
        rows = metadata.collect_lora_metadata(prompt, '3')['loras']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['filename'], 'single.safetensors')
        self.assertEqual((rows[0]['strength_model'], rows[0]['strength_clip']), (0.7, 0))
        self.assertEqual(rows[0]['scope'], 'image_upstream')

    def test_multiple_manual_civitai_resources_keep_types_and_deduplicate(self):
        air = 'urn:air:anima:checkpoint:civitai:100@200'
        workflow = 'urn:air:anima:workflows:civitai:101@201'
        result = hashes.civitai_resources_payload(air + ', ' + workflow + '\n' + air)
        self.assertEqual([r['modelVersionId'] for r in result], [200, 201])
        self.assertEqual(result[0]['type'], 'checkpoint')
        self.assertNotEqual(result[1]['type'], 'checkpoint')
        self.assertEqual(hashes.civitai_resources_payload(''), [])

    def test_empty_save_does_not_collect_resources_or_touch_output(self):
        images = np.empty((0, 16, 24, 3), dtype=np.float32)
        with patch.object(save, 'collect_lora_metadata') as collect, patch.object(folders, 'get_output_directory', create=True) as output:
            result = save.LCSaveImage().save(images)
        self.assertEqual(result['ui'], {'images': []})
        self.assertIs(result['result'][0], images)
        self.assertEqual(result['result'][1], '')
        collect.assert_not_called()
        output.assert_not_called()

    def test_size_filename_tokens_keep_original_and_fall_back_together(self):
        for dims, expected in [((1024, 1536), '1024x1536'), ((0, 0), '24x16'), ((1024, 0), '24x16')]:
            with self.subTest(dims=dims), tempfile.TemporaryDirectory() as tmp:
                with patch.object(folders, 'get_output_directory', return_value=tmp, create=True), patch.object(folders, 'get_save_image_path', return_value=(tmp, 'test', 1, '', ''), create=True) as path:
                    save.LCSaveImage().save(np.zeros((1, 16, 24, 3)), metadata={'width': dims[0], 'height': dims[1]}, filename='%width%x%height%', hash_resources=False)
                self.assertEqual(path.call_args.args[0], expected)

    def test_grey_alpha_images_save_to_png_and_jpeg(self):
        for fmt, mode in [('png', 'LA'), ('jpeg', 'RGB')]:
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as tmp:
                with patch.object(folders, 'get_output_directory', return_value=tmp, create=True), patch.object(folders, 'get_save_image_path', return_value=(tmp, 'test', 1, '', ''), create=True):
                    save.LCSaveImage().save(np.ones((1, 16, 24, 2)), format=fmt, hash_resources=False)
                with Image.open(next(Path(tmp).glob('test_*'))) as image:
                    self.assertEqual(image.mode, mode)
                    self.assertEqual(image.size, (24, 16))

    def test_original_size_and_missing_size_fallback(self):
        for sw, sh, expected in [(1024, 1536, '1024x1536'), (0, 0, '24x16'), (24, 0, '24x16')]:
            with self.subTest(source=(sw, sh)), tempfile.TemporaryDirectory() as tmp:
                with patch.object(folders, 'get_output_directory', return_value=tmp, create=True), patch.object(folders, 'get_save_image_path', return_value=(tmp, 'test', 1, '', ''), create=True):
                    save.LCSaveImage().save(np.zeros((1, 16, 24, 3)), metadata={'width': sw, 'height': sh}, hash_resources=False)
                with Image.open(next(Path(tmp).glob('*.png'))) as image:
                    self.assertIn('Size: ' + expected, image.info['parameters'])
                    self.assertNotIn('Source size:', image.info['parameters'])
                    self.assertNotIn('Final size:', image.info['parameters'])
                    self.assertEqual(image.size, (24, 16))

    def test_generic_flat_inputs_ignore_loader_name(self):
        for kind in ['LoraLoader', 'LoraLoaderModelOnly', 'Krea2ControlLoRALoader', 'CustomAdapter']:
            with self.subTest(kind=kind):
                prompt = graph([])
                prompt['1'] = {'class_type': kind, 'inputs': {
                    'lora_name': ['4', 0], 'strength_model': ['5', 0], 'strength_clip': 0.25,
                }}
                prompt['4'] = {'class_type': 'PrimitiveString', 'inputs': {'value': 'generic.safetensors'}}
                prompt['5'] = {'class_type': 'PrimitiveFloat', 'inputs': {'value': -0.6}}
                data = metadata.collect_lora_metadata(prompt, '3')
                self.assertEqual(len(data['loras']), 1)
                self.assertEqual((data['loras'][0]['strength_model'], data['loras'][0]['strength_clip']), (-0.6, 0.25))

    def test_generic_dictionary_slots_ignore_loader_name(self):
        for kind in ['Power Lora Loader (rgthree)', 'Power Lora Loader - WeiLin Panel', 'CustomAdapter']:
            with self.subTest(kind=kind):
                prompt = graph([])
                prompt['1'] = {'class_type': kind, 'inputs': {
                    'clip': ['0', 1],
                    'any_slot': {'lora': 'a.safetensors', 'strength': 0, 'strengthTwo': 0.8},
                    'other_slot': {'lora_name': 'b.safetensors', 'strength': 0.4},
                    'off': {'lora': 'off.safetensors', 'strength': 1, 'on': False},
                    'disabled': {'lora': 'disabled.safetensors', 'strength': 1, 'enabled': False},
                }}
                data = metadata.collect_lora_metadata(prompt, '3')
                rows = data['loras']
                self.assertEqual([(r['strength_model'], r['strength_clip']) for r in rows], [(0, 0.8), (0.4, 0.4), (1, 1), (1, 1)])
                self.assertEqual([r['nonzero_or_unresolved'] for r in rows], [True, True, False, False])
                del prompt['1']['inputs']['clip']
                rows = metadata.collect_lora_metadata(prompt, '3')['loras']
                self.assertEqual([r['strength_clip'] for r in rows], [0, 0, 0, 0])

    def test_generic_ignores_unrecognized_fields(self):
        prompt = {'1': {'class_type': 'CustomLoader', 'inputs': {'name': 'checkpoint.safetensors', 'strength': 1}},
                  '2': {'class_type': 'CustomLoader', 'inputs': {'lora_name': 'a.safetensors'}}}
        self.assertEqual(metadata.collect_lora_metadata(prompt)['loras'], [])

    def test_strengths_and_enabled_rows(self):
        rows = [
            {'on': True, 'lora': 'active.safetensors', 'strength': 0.65},
            {'on': False, 'lora': 'off.safetensors', 'strength': 1},
            {'on': True, 'lora': 'zero.safetensors', 'strength': 0},
            {'on': True, 'lora': 'negative.safetensors', 'strength': -0.4},
            {'on': True, 'lora': 'default.safetensors'},
            {'on': True, 'lora': 'invalid.safetensors', 'strength': 'bad'},
        ]
        prompt = graph(rows)
        data = metadata.collect_lora_metadata(prompt, '3')
        self.assertEqual([r['strength_model'] for r in data['loras']], [0.65, 1, 0, -0.4, 1, 0])
        self.assertEqual([r['nonzero_or_unresolved'] for r in data['loras']], [True, False, False, True, True, False])
        self.assertEqual(hashes._collect_from_prompt(prompt), [('active.safetensors', 'loras'), ('negative.safetensors', 'loras'), ('default.safetensors', 'loras')])
        self.assertEqual(hashes._collect_from_prompt(prompt, {'1'}), [])

    def test_optional_connections(self):
        for model, clip in [(True, False), (False, True), (False, False)]:
            with self.subTest(model=model, clip=clip):
                prompt = graph([{'on': True, 'lora': 'a.safetensors', 'strength': 0.7}], model, clip)
                row = metadata.collect_lora_metadata(prompt, '3')['loras'][0]
                self.assertEqual(row['strength_model'], 0.7 if model else 0)
                self.assertEqual(row['strength_clip'], 0.7 if clip else 0)
                self.assertFalse(row['execution_verified'])

    def test_invalid_serialization(self):
        for value in ['bad', '{}', 'null', '[1, null]', None, ['4', 0]]:
            self.assertEqual(metadata.parse_lc_lora_rows(value), [])

    def test_graph_scope_duplicates_and_primitive_string(self):
        prompt = graph([{'on': True, 'lora': 'a.safetensors', 'strength': 0.5}] * 2)
        prompt['4'] = {'class_type': 'PrimitiveString', 'inputs': {'value': prompt['1']['inputs']['lora_rows']}}
        prompt['1']['inputs']['lora_rows'] = ['4', 0]
        prompt['9'] = graph([{'on': True, 'lora': 'unrelated.safetensors', 'strength': 1}])['1']
        data = metadata.collect_lora_metadata(prompt, '3')
        self.assertEqual(data['loras'][-1]['scope'], 'configured_only')

    def test_workflow_hash_rows(self):
        rows = json.dumps([{'on': True, 'lora': 'a.safetensors', 'strength': 0.5}, {'lora': 'off.safetensors', 'strength': 1}])
        for widgets in [[rows], {'lora_rows': rows}]:
            prompt = {'1': {'class_type': 'LCLoraLoader', 'widgets_values': widgets}}
            self.assertEqual(hashes._collect_from_prompt(prompt), [('a.safetensors', 'loras')])

    def test_png_round_trip_and_existing_loader(self):
        prompt = graph([{'on': True, 'lora': 'lc.safetensors', 'strength': 0.65}], clip=False)
        prompt['0'] = {'class_type': 'LoraLoader', 'inputs': {'lora_name': 'stock.safetensors', 'strength_model': 0.8, 'strength_clip': 0.2}}
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(folders, 'get_output_directory', return_value=tmp, create=True), patch.object(folders, 'get_save_image_path', return_value=(tmp, 'test', 1, '', ''), create=True), patch.object(save, 'collect_hashes', return_value={}), patch.object(save, 'format_hash_fields', return_value=()):
                save.LCSaveImage().save(np.zeros((1, 16, 24, 3), dtype=np.float32), metadata={'positive': 'test', 'width': 832, 'height': 1216}, prompt=prompt, unique_id='3', hash_resources=False)
            with Image.open(next(Path(tmp).glob('*.png'))) as image:
                self.assertEqual(image.size, (24, 16))
                params = image.info['parameters']
                self.assertEqual(params.split('\nNegative prompt:')[0].split('\nSteps:')[0].split('\nSize:')[0], 'test')
                self.assertNotIn('<lora:', params)
                for text in ['Size: 832x1216', 'Version: ComfyUI']:
                    self.assertIn(text, params)
                rows = json.loads(image.info['lora_metadata'])['loras']
                self.assertEqual((rows[0]['strength_model'], rows[0]['strength_clip']), (0.65, 0))


    def test_scoped_hashes_and_primary_agreement(self):
        prompt = graph([])
        prompt['0'] = {'class_type': 'UNETLoader', 'inputs': {'unet_name': 'janima.safetensors'}}
        prompt['9'] = {'class_type': 'CheckpointLoaderSimple', 'inputs': {'ckpt_name': 'other.safetensors'}}
        workflow = {'workflow': {'nodes': [
            {'id': 9, 'type': 'CheckpointLoaderSimple', 'widgets_values': ['other.safetensors']},
            {'id': 10, 'type': 'UNETLoader', 'widgets_values': ['unused.safetensors']},
        ]}}
        calls = []
        def resolve(name, hint):
            calls.append(name)
            return name, 'unet' if name == 'janima.safetensors' else 'model'
        with patch.object(hashes, '_resolve', side_effect=resolve), patch.object(hashes, 'autov2', return_value='E85715BE65'):
            result = hashes.collect_hashes(prompt, workflow, '3')
        self.assertEqual(calls, ['janima.safetensors'])
        self.assertEqual(result['hashes_json']['model'], 'E85715BE65')
        self.assertEqual(hashes.format_hash_fields(result)[0], 'Model hash: E85715BE65')
        result['model'] = [('other', 'BAD')]
        self.assertEqual(hashes.format_hash_fields(result)[0], 'Model hash: E85715BE65')

    def test_boolean_branch_scope(self):
        prompt = graph([])
        prompt['2']['inputs'] = {'image': ['4', 0]}
        prompt['4'] = {'class_type': 'BooleanSwitchNode', 'inputs': {
            'state': ['5', 0], 'on_true': ['1', 0], 'on_false': ['9', 0]}}
        prompt['5'] = {'class_type': 'PrimitiveBoolean', 'inputs': {'value': True}}
        prompt['9'] = {'class_type': 'CheckpointLoaderSimple', 'inputs': {}}
        self.assertIn('1', metadata._image_ancestors(prompt, '3'))
        self.assertNotIn('9', metadata._image_ancestors(prompt, '3'))

    def test_save_keeps_manual_prompt_without_addnet(self):
        prompt = graph([{'on': True, 'lora': 'lc.safetensors', 'strength': 0.65}])
        buckets = {'lora': [('lc', '123456ABCD')], 'hashes_json': {'lora:lc': '123456ABCD'}}
        positive = 'test <lora:manually_written:0.2>'
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(folders, 'get_output_directory', return_value=tmp, create=True), patch.object(folders, 'get_save_image_path', return_value=(tmp, 'test', 1, '', ''), create=True), patch.object(save, 'collect_hashes', return_value=buckets) as collect:
                save.LCSaveImage().save(np.zeros((1, 16, 24, 3), dtype=np.float32), metadata={'positive': positive, 'negative': 'bad', 'civitai_air': '3328902'}, prompt=prompt, unique_id='3')
                self.assertEqual(collect.call_args.args, ({k: v for k, v in prompt.items() if k != '3'}, None))
                self.assertIn('lora_metadata', collect.call_args.kwargs)
            with Image.open(next(Path(tmp).glob('*.png'))) as image:
                params = image.info['parameters']
                self.assertEqual(params.split('\nNegative prompt:')[0], positive)
                self.assertNotIn('<lora:lc:', params)
                self.assertNotIn('AddNet', params)
                self.assertEqual(image.info['civitai_air'], '3328902')

    def test_verified_lora_version_and_stale_sidecar(self):
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'character.safetensors'
            path.write_bytes(b'character weights')
            sidecar = path.with_suffix('.civitai.info')
            info = {'id': 3153756, 'modelId': 2797846, 'model': {'type': 'LORA'},
                    'files': [{'hashes': {'SHA256': hashlib.sha256(path.read_bytes()).hexdigest()}}]}
            sidecar.write_text(json.dumps(info), encoding='utf-8')
            data = metadata.collect_lora_metadata(graph([{'on': True, 'lora': 'character.safetensors', 'strength': 0.8}]), '3')
            with patch.object(hashes, '_resolve', return_value=(str(path), 'lora')):
                expected = [{'type': 'lora', 'modelId': 2797846, 'modelVersionId': 3153756, 'weight': 0.8}]
                self.assertEqual(hashes.lora_resources_payload(data), expected)
                self.assertEqual(hashes.lora_resources_payload(data), expected)
                data['loras'][0]['scope'] = 'configured_only'
                self.assertEqual(hashes.lora_resources_payload(data), [])
                data['loras'][0]['scope'] = 'image_upstream'
                data['loras'][0]['nonzero_or_unresolved'] = False
                self.assertEqual(hashes.lora_resources_payload(data), [])
                data['loras'][0]['nonzero_or_unresolved'] = True
                path.write_bytes(b'changed model weights')
                self.assertEqual(hashes.lora_resources_payload(data), [])
                sidecar.write_text('bad json', encoding='utf-8')
                self.assertEqual(hashes.lora_resources_payload(data), [])

    def test_explicit_lora_resources_in_both_png_fields(self):
        resources = [{'type': 'lora', 'modelId': 2797846, 'modelVersionId': 3153756, 'weight': 0.8}]
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(folders, 'get_output_directory', return_value=tmp, create=True), patch.object(folders, 'get_save_image_path', return_value=(tmp, 'test', 1, '', ''), create=True), patch.object(save, 'collect_hashes', return_value={}), patch.object(save, 'lora_resources_payload', return_value=resources):
                save.LCSaveImage().save(np.zeros((1, 16, 24, 3), dtype=np.float32), metadata={'positive': 'clean', 'civitai_air': '3328902'}, prompt=graph([]), unique_id='3')
            with Image.open(next(Path(tmp).glob('*.png'))) as image:
                records = json.loads(image.info['civitaiResources'])
                self.assertEqual(records[1], resources[0])
                self.assertEqual(records[0]['modelVersionId'], 3328902)
                self.assertIn('"modelVersionId":3153756,"weight":0.8', image.info['parameters'])
                self.assertNotIn('<lora:', image.info['parameters'])


if __name__ == '__main__':
    unittest.main()
