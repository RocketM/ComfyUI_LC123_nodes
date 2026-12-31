"""Metadata regressions independent of GPU generation and model downloads."""

import copy
from io import BytesIO
import json
from pathlib import Path
import tempfile
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from test_lc_lora_metadata import metadata, hashes, save, folders, graph


class CachedExecution:
    def __init__(self, values, local_only=False):
        self.entries = {key: SimpleNamespace(outputs=[value]) for key, value in values.items()}
        self.local_only = local_only
        self.output_cache = SimpleNamespace(get_local=self.entries.get)

    def get_cache(self, source, consumer):
        return None if self.local_only else self.entries.get(source)


def switch_graph(kind):
    return {
        'a': {'class_type': 'UNETLoader', 'inputs': {'unet_name': 'selected.safetensors'}},
        'b': {'class_type': 'UNETLoader', 'inputs': {'unet_name': 'unused.safetensors'}},
        's': {'class_type': kind, 'inputs': {'any_01': ['a', 0], 'any_02': ['b', 0]}},
        'out': {'class_type': 'LCSaveImage', 'inputs': {'images': ['s', 0]}},
    }


def trailing_text_types(png):
    chunks = []
    offset = 8
    while offset < len(png):
        length = int.from_bytes(png[offset:offset + 4], 'big')
        kind = png[offset + 4:offset + 8]
        if kind[2:3].islower():
            raise AssertionError(f'Invalid PNG chunk type {kind!r}')
        chunks.append((kind, png[offset + 8:offset + 8 + length]))
        offset += length + 12
    last_idat = max(i for i, (kind, _) in enumerate(chunks) if kind == b'IDAT')
    return {data.split(b'\0', 1)[0]: kind for kind, data in chunks[last_idat + 1:]
            if kind in (b'tEXt', b'iTXt')}


class MetadataContractTests(unittest.TestCase):
    def test_cached_random_seed_is_written_to_png_without_changing_execution_inputs(self):
        actual = 2**52 + 123
        prompt = graph([])
        prompt['seed'] = {'class_type': 'LCSeed', 'inputs': {'base_seed': -1}, 'is_changed': [123.0]}
        prompt['unused'] = {'class_type': 'LCSeed', 'inputs': {'base_seed': -1}}
        prompt['fixed'] = {'class_type': 'LCSeed', 'inputs': {'base_seed': 42}}
        prompt['2']['inputs']['seed'] = ['seed', 0]
        workflow = {'nodes': [
            {'id': 'seed', 'type': 'LCSeed', 'widgets_values': [-1], 'widgets_values_named': {'base_seed': -1}},
            {'id': 'unused', 'type': 'LCSeed', 'widgets_values': [-1]},
            {'id': 'fixed', 'type': 'LCSeed', 'widgets_values': [42]},
        ]}
        extra = {'workflow': workflow}
        snapshot = copy.deepcopy((prompt, extra))
        execution = CachedExecution({'seed': [actual], 'fixed': [99]}, local_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(folders, 'get_output_directory', return_value=tmp, create=True), patch.object(folders, 'get_save_image_path', return_value=(tmp, 'continued', 1, '', ''), create=True):
                save.LCSaveImage().save(np.zeros((1, 16, 24, 3)), prompt=prompt, extra_pnginfo=extra, unique_id='3', execution_list=execution, hash_resources=False)
            with Image.open(next(Path(tmp).glob('*.png'))) as image:
                saved_prompt = json.loads(image.info['prompt'])
                saved_workflow = json.loads(image.info['workflow'])
        self.assertEqual(saved_prompt['seed']['inputs']['base_seed'], actual)
        self.assertEqual(saved_workflow['nodes'][0]['widgets_values'], [actual])
        self.assertEqual(saved_workflow['nodes'][0]['widgets_values_named']['base_seed'], actual)
        self.assertEqual(saved_prompt['unused'], prompt['unused'])
        self.assertEqual(saved_prompt['fixed'], prompt['fixed'])
        self.assertEqual(saved_workflow['nodes'][1:], workflow['nodes'][1:])
        self.assertEqual((prompt, extra), snapshot, 'Metadata must not change cache signatures or the queued workflow')

    def test_sampler_display_names_preserve_scheduler_and_source_metadata(self):
        for native, display in [('euler', 'Euler'), ('EULER', 'Euler'),
                                ('euler_ancestral', 'Euler a'),
                                ('dpmpp_2m_sde_gpu', 'DPM++ 2M SDE'),
                                ('dpmpp_3m_sde', 'DPM++ 3M SDE'),
                                ('DPM++ 2M', 'DPM++ 2M'), ('er_sde', 'er_sde')]:
            with self.subTest(sampler=native):
                meta = {'sampler': native, 'scheduler': 'beta', 'steps': 12}
                params = save._build_parameters(meta, 1024, 1536)
                self.assertIn(f'Sampler: {display}, Schedule type: beta', params)
                self.assertEqual(meta['sampler'], native)

    def test_parameter_text_values_are_json_quoted(self):
        name = 'JANIMA, "custom"\nvariant'
        params = save._build_parameters({'steps': 12, 'models': name}, 1024, 1536)
        self.assertIn('Model: ' + json.dumps(name, ensure_ascii=False), params)
        self.assertEqual(len(params.splitlines()), 1)

    def test_optimizer_metadata_respects_saved_image_scope(self):
        prompt = graph([])
        prompt['0'] = {'class_type': 'LCOptimizerImage', 'inputs': {'base_model': 'Anima'}}
        prompt['9'] = {'class_type': 'LCOptimizerImage', 'inputs': {'base_model': 'Unused'}}
        calls = []
        def loaded_files(inputs):
            calls.append(inputs['base_model'])
            return [('janima.safetensors', 'diffusion_models')]
        engine = SimpleNamespace(loaded_files=loaded_files)
        with patch.object(sys.modules['lc_metadata_test'], 'lc_optimizer_engine', engine, create=True), patch.object(hashes, '_resolve', return_value=('janima.safetensors', 'unet')), patch.object(hashes, 'autov2', return_value='ABC'):
            result = hashes.collect_hashes(prompt, save_node_id='3')
        self.assertEqual(calls, ['Anima'])
        self.assertEqual(result['primary_model'], 'janima')
        self.assertEqual(result['hashes_json'], {'model': 'ABC'})

    def test_same_basename_verified_file_does_not_hide_unverified_file(self):
        prompt = graph([{'on': True, 'lora': 'known/character.safetensors', 'strength': .8},
                        {'on': True, 'lora': 'unknown/character.safetensors', 'strength': .3}])
        data = metadata.collect_lora_metadata(prompt, '3')
        excluded = set()
        identity = {'type': 'lora', 'modelId': 1, 'modelVersionId': 2}
        with patch.object(hashes, '_resolve', side_effect=lambda name, hint: (name, 'lora')), patch.object(hashes, '_lora_version', side_effect=lambda path: identity if path.startswith('known/') else None), patch.object(hashes, 'autov2', return_value='UNKNOWN') as digest:
            self.assertEqual(hashes.lora_resources_payload(data, excluded), [{**identity, 'weight': .8}])
            result = hashes.collect_hashes(prompt, lora_metadata=data, excluded_lora_paths=excluded)
            digest.assert_called_once_with('unknown/character.safetensors')
        self.assertEqual(result['hashes_json'], {'lora:character': 'UNKNOWN'})

    def test_prompt_mentions_and_disabled_loras_are_not_resources(self):
        prompt = graph([{'on': False, 'lora': 'disabled.safetensors', 'strength': 1}])
        prompt['2']['inputs']['positive'] = ['text', 0]
        prompt['text'] = {'class_type': 'CLIPTextEncode', 'inputs': {'text': '<lora:imaginary:1> checkpoint.safetensors'}}
        data = metadata.collect_lora_metadata(prompt, '3')
        with patch.object(hashes, '_resolve', return_value=('unwanted', 'model')) as resolve:
            result = hashes.collect_hashes(prompt, lora_metadata=data)
        resolve.assert_not_called()
        self.assertEqual(result['hashes_json'], {})

    def test_dynamic_lora_strengths_use_execution_values(self):
        prompt = graph([])
        prompt['1'] = {'class_type': 'LoraLoader', 'inputs': {
            'lora_name': 'character.safetensors', 'strength_model': ['weight', 0], 'strength_clip': ['clipweight', 0]}}
        execution = CachedExecution({'weight': [.8], 'clipweight': [.2]})
        row = metadata.collect_lora_metadata(prompt, '3', execution)['loras'][0]
        self.assertEqual((row['strength_model'], row['strength_clip']), (.8, .2))

    def test_unknown_weight_preserves_verified_identity(self):
        data = metadata.collect_lora_metadata(graph([{'on': True, 'lora': 'a.safetensors', 'strength': .8}]), '3')
        data['loras'][0]['strength_model'] = None
        identity = {'type': 'lora', 'modelId': 1, 'modelVersionId': 2}
        with patch.object(hashes, '_resolve', return_value=('file', 'lora')), patch.object(hashes, '_lora_version', return_value=identity):
            self.assertEqual(hashes.lora_resources_payload(data), [identity])

    def test_any_switch_selected_identity_even_when_both_inputs_cached(self):
        a, b = np.zeros((1, 2, 2, 3)), np.ones((1, 2, 2, 3))
        for kind in ('LCAnySwitch', 'Any Switch (rgthree)'):
            for local_only in (False, True):
                with self.subTest(kind=kind, local_only=local_only):
                    execution = CachedExecution({'a': [a], 'b': [b], 's': [a]}, local_only)
                    warnings = []
                    scope = metadata._image_ancestors(switch_graph(kind), 'out', execution, warnings)
                    self.assertEqual(scope, {'s', 'a'})
                    self.assertEqual(warnings, [])

    def test_lazy_unexecuted_input_and_none_fallthrough(self):
        value = object()
        for values, selected in [({'a': [value], 's': [value]}, 'a'),
                                 ({'a': [None], 'b': [value], 's': [value]}, 'b')]:
            execution = CachedExecution(values)
            self.assertEqual(metadata._image_ancestors(switch_graph('LCAnySwitch'), 'out', execution), {'s', selected})

    def test_unknown_selection_omits_candidates_and_reports(self):
        warnings = []
        self.assertEqual(metadata._image_ancestors(switch_graph('LCAnySwitch'), 'out', None, warnings), {'s'})
        self.assertEqual(warnings, ['s'])

    def test_lc_switch_ignores_inputs_outside_inputcount(self):
        prompt = switch_graph('LCAnySwitch')
        del prompt['s']['inputs']['any_02']
        prompt['s']['inputs']['any_03'] = ['b', 0]
        self.assertEqual(metadata._image_ancestors(prompt, 'out'), {'s', 'a'})

    def test_boolean_runtime_selection_and_mapped_outputs(self):
        prompt = switch_graph('LCBooleanSwitch')
        prompt['s']['inputs'] = {'state': ['bool', 0], 'on_true': ['a', 0], 'on_false': ['b', 0]}
        execution = CachedExecution({'bool': [False]})
        self.assertEqual(metadata._image_ancestors(prompt, 'out', execution), {'s', 'b'})
        a, b = object(), object()
        execution = CachedExecution({'a': [a], 'b': [b], 's': [a, b]})
        self.assertEqual(metadata._image_ancestors(switch_graph('LCAnySwitch'), 'out', execution), {'s', 'a', 'b'})

    def test_repeated_versions_deduplicate_without_inventing_combined_weight(self):
        data = metadata.collect_lora_metadata(graph([
            {'on': True, 'lora': 'a.safetensors', 'strength': .7},
            {'on': True, 'lora': 'a.safetensors', 'strength': .7},
        ]), '3')
        identity = {'type': 'lora', 'modelId': 10, 'modelVersionId': 20}
        with patch.object(hashes, '_resolve', return_value=('file', 'lora')), patch.object(hashes, '_lora_version', return_value=identity):
            self.assertEqual(hashes.lora_resources_payload(data), [{**identity, 'weight': .7}])
            data['loras'][1]['strength_model'] = .3
            self.assertEqual(hashes.lora_resources_payload(data), [identity])
            self.assertEqual([r['strength_model'] for r in data['loras']], [.7, .3])

    def test_hashes_have_no_primary_alias_duplicates(self):
        prompt = {'1': {'class_type': 'UNETLoader', 'inputs': {'unet_name': 'janima.safetensors'}},
                  '2': {'class_type': 'VAELoader', 'inputs': {'vae_name': 'vae.safetensors'}}}
        def resolve(name, hint):
            return name, 'unet' if name.startswith('janima') else 'vae'
        with patch.object(hashes, '_resolve', side_effect=resolve), patch.object(hashes, 'autov2', side_effect=['MODEL', 'VAE']):
            result = hashes.collect_hashes(prompt)
        self.assertEqual(result['primary_model'], 'janima')
        self.assertEqual(result['hashes_json'], {'model': 'MODEL', 'vae': 'VAE'})

    def test_unverified_lora_keeps_hash_fallback_and_exact_strength_details(self):
        prompt = graph([{'on': True, 'lora': 'unknown.safetensors', 'strength': -.4}])
        buckets = {'lora': [('unknown', 'ABC')], 'hashes_json': {'lora:unknown': 'ABC'}}
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(folders, 'get_output_directory', return_value=tmp, create=True), patch.object(folders, 'get_save_image_path', return_value=(tmp, 'test', 1, '', ''), create=True), patch.object(save, 'collect_hashes', return_value=buckets), patch.object(hashes, '_resolve', return_value=('file', 'lora')), patch.object(hashes, '_lora_version', return_value=None):
                save.LCSaveImage().save(np.zeros((1, 16, 24, 3)), prompt=prompt, unique_id='3')
            with Image.open(next(Path(tmp).glob('*.png'))) as image:
                self.assertEqual(json.loads(image.info['hashes']), {'lora:unknown': 'ABC'})
                self.assertNotIn('civitaiResources', image.info)
                self.assertNotIn('AddNet', image.info['parameters'])
                self.assertEqual(json.loads(image.info['lora_metadata'])['loras'][0]['strength_model'], -.4)

    def test_krea2_box_loras_only_when_enabled(self):
        prompt = graph([{'on': True, 'lora': 'box.safetensors', 'strength': .7},
                        {'on': False, 'lora': 'off.safetensors', 'strength': .5}])
        prompt['1']['class_type'] = 'LCKrea2BoxPrompt'
        for enabled in (False, True):
            prompt['1']['inputs']['lora_per_box'] = enabled
            rows = metadata.collect_lora_metadata(prompt, '3')['loras']
            self.assertEqual([r['nonzero_or_unresolved'] for r in rows], [enabled, False])
            self.assertEqual((rows[0]['strength_model'], rows[0]['strength_clip']), (.7, 0.0))

    def test_metadata_info_is_available_without_embedding(self):
        images = np.zeros((1, 16, 24, 3))
        prompt = graph([{'on': True, 'lora': 'box.safetensors', 'strength': .7}])
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(folders, 'get_output_directory', return_value=tmp, create=True), \
                    patch.object(folders, 'get_save_image_path', return_value=(tmp, 'test', 1, '', ''), create=True):
                result = save.LCSaveImage().save(images, prompt=prompt, unique_id='3',
                                                 embed_civitai=False, hash_resources=False)['result']
            self.assertIn('Lora weights: "box: 0.7"', result[2])
            self.assertNotIn('Lora hashes:', result[2])
            with Image.open(Path(tmp, result[1])) as image:
                self.assertNotIn('parameters', image.info)
        self.assertEqual(save.LCSaveImage().save(images[:0])['result'][1:], ('', ''))

    def test_png_contract_preserves_workflow_prompts_resources_scheduler(self):
        prompt = graph([{'on': True, 'lora': 'character.safetensors', 'strength': .8},
                        {'on': False, 'lora': 'disabled.safetensors', 'strength': 1}])
        prompt['9'] = graph([{'on': True, 'lora': 'unrelated.safetensors', 'strength': 1}])['1']
        workflow = {'nodes': [{'id': 9, 'widgets_values': ['stale.safetensors']}]}
        air = 'urn:air:anima:unknown:civitai:2382239@3328902'
        meta = {'positive': 'clean positive', 'negative': 'clean negative', 'width': 1024, 'height': 1536,
                'sampler': 'er_sde', 'scheduler': 'beta', 'steps': 20, 'cfg': 1, 'seed': 123,
                'civitai_air': air, 'models': 'incorrect manual model'}
        buckets = {'primary_model': 'JANIMA', 'hashes_json': {'model': 'ABC'}}
        identity = {'type': 'lora', 'modelId': 2797846, 'modelVersionId': 3153756}
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(folders, 'get_output_directory', return_value=tmp, create=True), patch.object(folders, 'get_save_image_path', return_value=(tmp, 'test', 1, '', ''), create=True), patch.object(save, 'collect_hashes', return_value=buckets), patch.object(hashes, '_resolve', return_value=('file', 'lora')), patch.object(hashes, '_lora_version', return_value=identity):
                result = save.LCSaveImage().save(np.zeros((1, 32, 48, 3)), metadata=meta, prompt=prompt, extra_pnginfo={'workflow': workflow, 'parameters': 'AddNet Enabled: True', 'hashes': {'lora:stale': 'BAD'}}, unique_id='3')
            with Image.open(next(Path(tmp).glob('*.png'))) as image:
                params = image.info['parameters']
                self.assertIn('Lora weights: "character: 0.8"', result['result'][2])
                self.assertNotIn('Lora weights:', params)
                self.assertTrue(params.startswith('clean positive\nNegative prompt: clean negative\nSteps: 20'))
                for expected in ['Sampler: er_sde, Schedule type: beta', 'Size: 1024x1536', 'Model: JANIMA', 'Model hash: ABC', 'Version: ComfyUI']:
                    self.assertIn(expected, params)
                for unwanted in ['AddNet', '<lora:', 'Source size', 'Final size', 'incorrect manual model', 'disabled', 'unrelated']:
                    self.assertNotIn(unwanted, params)
                self.assertEqual(json.loads(image.info['prompt']), prompt)
                self.assertEqual(json.loads(image.info['workflow']), workflow)
                resources = json.loads(image.info['civitaiResources'])
                self.assertEqual(resources[0]['air'], air)
                self.assertEqual(resources[1], {**identity, 'weight': .8})
                self.assertEqual(len(json.loads(image.info['lora_metadata'])['loras']), 1)
                self.assertNotIn('lora:character', json.loads(image.info['hashes']))
                self.assertEqual(json.loads(image.info['hashes']), {'model': 'ABC'})

    def test_small_preserialized_canvas_uses_utf8_for_accented_titles(self):
        workflow = json.dumps({'nodes': [{'id': 2, 'title': 'café'}]}, ensure_ascii=False)
        with BytesIO() as png:
            info, tail = save._workflow_pnginfo(graph([]), {'workflow': workflow}, True)
            self.assertFalse(tail)
            Image.new('RGB', (8, 8)).save(png, 'PNG', pnginfo=info)
            self.assertIn(b'iTXtworkflow\0\0\0\0\0' + workflow.encode('utf-8'), png.getvalue())

    def test_large_canvas_is_stored_after_pixels_only_in_civitai_mode(self):
        prompt = graph([])
        # The first canvas trips upstream's threshold. The second trips the upload byte limit.
        for title in ('x' * 900_000, '光' * 350_000):
            workflow = {'nodes': [{'id': 2, 'title': title}]}
            extra = {'workflow': json.dumps(workflow, ensure_ascii=False)}
            for for_civitai in (False, True):
                with self.subTest(character=title[0], for_civitai=for_civitai), tempfile.TemporaryDirectory() as tmp:
                    info, tail = save._workflow_pnginfo(prompt, extra, for_civitai)
                    png = Path(tmp, 'canvas.png')
                    canvas = Image.new('RGB', (8, 8))
                    if tail:
                        save._save_png_with_tail(canvas, str(png), info, tail)
                    else:
                        canvas.save(png, 'PNG', pnginfo=info)
                    expected = {b'workflow': b'tEXt' if title.isascii() else b'iTXt'} if for_civitai else {}
                    self.assertEqual(trailing_text_types(png.read_bytes()), expected)
                    with Image.open(png) as image:
                        self.assertEqual(json.loads(image.info['prompt']), prompt)
                        if for_civitai:
                            self.assertNotIn('workflow', image.info)
                        image.load()
                        self.assertEqual(json.loads(image.info['workflow']), workflow)

    def test_civitai_falls_back_when_json_escaping_pushes_prompt_over_the_limit(self):
        prompt = graph([])
        prompt['2']['inputs']['text'] = '"' * 300_000
        self.assertLess(len(json.dumps(prompt)), 1024 * 1024)
        workflow = {'nodes': [{'id': 2, 'title': '光と影'}]}
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(folders, 'get_output_directory', return_value=tmp, create=True), patch.object(folders, 'get_save_image_path', return_value=(tmp, 'batch', 1, '', ''), create=True):
                save.LCSaveImage().save(np.zeros((2, 8, 8, 3)), prompt=prompt, unique_id='3',
                                        metadata={'positive': 'test', 'steps': 10}, hash_resources=False,
                                        extra_pnginfo={'workflow': json.dumps(workflow, ensure_ascii=False), 'custom': 42})
            files = list(Path(tmp).glob('*.png'))
            self.assertEqual(len(files), 2)
            for path in files:
                self.assertEqual(trailing_text_types(path.read_bytes()), {b'prompt': b'tEXt', b'workflow': b'iTXt'})
                with Image.open(path) as image:
                    self.assertNotIn('workflow', image.info)
                    self.assertNotIn('prompt', image.info)
                    self.assertIn('Steps: 10', image.info['parameters'])
                    self.assertEqual(image.info['custom'], '42')
                    image.load()
                    self.assertEqual(json.loads(image.info['prompt']), prompt)
                    self.assertEqual(json.loads(image.info['workflow']), workflow)


if __name__ == '__main__':
    unittest.main()
