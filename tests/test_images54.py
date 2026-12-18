"""Synthetic checks for v5.4 image lookup and Markdown destinations."""
import base64
import hashlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
import zipfile
import zlib

import images54
from test_history53 import (SOURCE, event, item_row, make_archive, new_id,
                            session_meta, state_row)


def png(pixel):
    def chunk(tag, body):
        return struct.pack('>I', len(body)) + tag + body + struct.pack('>I', zlib.crc32(tag + body))
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 0, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(bytes((0, pixel))))
            + chunk(b'IEND', b''))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def image_ref(source, raw, name=None):
    return {'source': source, 'ref': raw, 'name': name or images54.basename(raw),
            'sha256': '', 'reason': images54.MISSING}


class ImagesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.bundle = self.root / 'sample.zip'
        self.source = new_id()

    def make_projection(self, message, assets=(), details=(), ignored=()):
        source, turn = self.source, new_id()
        items = [item_row(source, turn, 1, 'user', type='userMessage',
                          content=[{'type': 'text', 'text': '看这组图片'}]),
                 item_row(source, turn, 2, 'agent', type='agentMessage', text=message)]
        items.extend(item_row(source, turn, 3 + index, f'image-{index}', **item)
                     for index, item in enumerate(details))
        make_archive(self.bundle, [state_row(source), *[row for row, _ in ignored]],
                     {'thread_items': items + [item for _, item in ignored]}, {})
        with zipfile.ZipFile(self.bundle, 'a') as archive:
            for key, data in assets:
                archive.writestr(key, data)

    def test_markdown_spans_are_exact_and_skip_code_urls(self):
        text = ('![A](C:\\Work\\part.png)\n'
                '![B](</Users/a/Workbench/part (2).png> "title")\n'
                '![C](sandbox:/mnt/data/part%20GOAL.png)\n'
                "![D](file:///C:/Users/part.png 'caption')\n"
                '![E](/Users/a/part\\(1\\).png)\n'
                '![F](./old project/part_output.png (caption))\n'
                '![G](C:\\(project)\\part.png)\n'
                '`![example](./inline-code.png)`\n'
                '```md\n![example](./fenced.png)\n```\n'
                '> ```md\n> ![example](./quoted-code.png)\n> ```\n'
                '    ![example](indented.png)\n'
                '\\![example](escaped.png)\n'
                '![example](https://example.test/remote.png)\n'
                '![example](file://example.test/remote.png)\n'
                '![example](%2e%2e/private.png)\n')
        hits = list(images54.links(text))
        self.assertEqual([images54.basename(raw) for _, _, raw in hits],
                         ['part.png', 'part (2).png', 'part GOAL.png', 'part.png',
                          'part(1).png', 'part_output.png', 'part.png'])
        for start, end, raw in hits:
            self.assertEqual(text[start:end], raw)

    def test_paginated_package_generated_home_project_and_inline(self):
        source = self.source
        child = new_id()
        raw = '/Users/old/合成项目/final/part.png'
        generated = f'C:/old/.codex/generated_images/{source}/part_output.png'
        pending = f'/Users/old/.codex/generated_images/{source}/home.png'
        data = 'data:image/png;base64,' + base64.b64encode(png(6)).decode()
        wrong_source = f'C:/old/.codex/generated_images/{child}/secret.png'
        home = self.root / '.codex'
        (home / 'generated_images' / source).mkdir(parents=True)
        (home / 'generated_images' / source / 'home.png').write_bytes(png(3))
        self.make_projection(
            f'![结果]({raw})\n![同名](/Users/old/part.png)\n![内联]({data})\n'
            f'![外部]({wrong_source})\n![坏文件](broken.png)',
            [('projects/root-001/final/part.png', png(1)),
             ('projects/root-001/old/part.png', png(4)),
             ('projects/root-001/broken.png', b'\x89PNG\r\n\x1a\n'),
             ('projects/root-001/extras/unrelated.png', png(8)),
             (f'generated-assets/{source}/part_output.png', png(2)),
             (f'generated-assets/{child}/secret.png', png(5))],
            [{'type': 'imageGeneration', 'savedPath': generated, 'inputImages': [{'path': pending}]},
             {'type': 'userMessage', 'content': [{'type': 'image', 'url': data}]}],
            [(state_row(child, thread_source='guardian_review'),
              item_row(child, new_id(), 1, 'ignore', type='imageGeneration', savedPath=wrong_source))],
        )
        refs, blobs = images54.collect(self.bundle, home=home)
        by_raw = {ref['ref']: ref for ref in refs}
        self.assertEqual({raw: by_raw[raw]['sha256'], generated: by_raw[generated]['sha256'],
                          pending: by_raw[pending]['sha256'], '': by_raw['']['sha256']},
                         {raw: digest(png(1)), generated: digest(png(2)),
                          pending: digest(png(3)), '': digest(png(6))})
        self.assertEqual(by_raw['/Users/old/part.png']['reason'], images54.AMBIGUOUS)
        self.assertEqual(by_raw['broken.png']['reason'], images54.INVALID)
        self.assertEqual(by_raw[wrong_source]['sha256'], '')
        self.assertEqual(len(refs), 7)
        self.assertEqual(set(blobs), {digest(png(pixel)) for pixel in (1, 2, 3, 6)})
        self.assertNotIn(data, json.dumps(refs))

    def test_remote_project_fallback_matches_only_safe_unambiguous_refs(self):
        source = self.source
        folder = self.root / 'project'
        (folder / 'a').mkdir(parents=True)
        (folder / 'b').mkdir()
        for name, data in [('a/part.png', png(1)), ('b/part.png', png(2)), ('part_output.png', png(3)),
                           ('a/stray.png', png(4)), ('bad.png', b'not a PNG')]:
            (folder / name).write_bytes(data)
        outside = self.root / 'outside.png'
        outside.write_bytes(png(9))
        symlink = folder / 'link.png'
        try:
            symlink.symlink_to(outside)
        except OSError:
            pass
        refs, data = images54.from_refs(
            [image_ref(source, raw) for raw in ('/Users/old/part.png', r'C:\Old\part_output.png',
                                                'bad.png', 'link.png', '/Users/old/project/b/part.png')], folder)
        self.assertEqual([ref['sha256'] for ref in refs], ['', digest(png(3)), '', '', digest(png(2))])
        self.assertEqual(refs[0]['reason'], images54.AMBIGUOUS)
        self.assertEqual(refs[2]['reason'], images54.INVALID)
        self.assertEqual(refs[1]['ref'], r'C:\Old\part_output.png')
        self.assertEqual(set(data), {digest(png(2)), digest(png(3))})
        self.assertEqual(images54.from_refs([], folder), ([], {}))

    def test_rollout_and_untrusted_inputs(self):
        source = self.source
        rollout = [
            session_meta(source),
            event('event_msg', type='task_started', turn_id='kept'),
            event('event_msg', type='user_message', message='看这里', local_images=['clip.png']),
            event('event_msg', type='task_complete'),
            event('event_msg', type='task_started', turn_id='removed'),
            event('event_msg', type='user_message', message='回退这条', local_images=['rolled.png']),
            event('event_msg', type='task_complete'),
            event('event_msg', type='thread_rolled_back', num_turns=1),
        ]
        make_archive(self.bundle, [state_row(source)], {}, {source: rollout}, mode='cli')
        with zipfile.ZipFile(self.bundle, 'a') as archive:
            archive.writestr('projects/root-001/clip.png', png(1))
            archive.writestr('projects/root-001/rolled.png', png(2))
        refs, blobs = images54.collect(self.bundle)
        self.assertEqual([ref['name'] for ref in refs], ['clip.png'])
        self.assertEqual(set(blobs), {digest(png(1))})
        self.assertEqual(images54.image_ext(png(1)), '.png')
        self.assertEqual(images54.image_ext(png(1)[:-1]), '')
        self.assertEqual(images54.image_ext(png(1) + b'other data'), '')
        self.assertEqual(images54.inline_image('data:image/jpeg;base64,' + base64.b64encode(png(1)).decode()), b'')
        for raw in ('../../clip.png', 'file://remote/clip.png', 'C:/path/CON.png', 'data:image/svg+xml,sample'):
            self.assertFalse(images54.basename(raw))


if __name__ == '__main__':
    unittest.main()
