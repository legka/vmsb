"""Exercise disk state transitions with real qemu-img and stub only systemd state."""
import argparse
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader('vmsb', str(Path(__file__).resolve().parents[1]/'bin/vmsb'))
spec = importlib.util.spec_from_loader(loader.name, loader)
v = importlib.util.module_from_spec(spec)
loader.exec_module(v)


@unittest.skipUnless(shutil.which('qemu-img'), 'qemu-utils required')
class StateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)/'data'
        self.patch = patch.object(v, 'DATA', self.data)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        v.init_dirs()
        self.source = Path(self.temp.name)/'source.qcow2'
        v.call(['qemu-img', 'create', '-f', 'qcow2', self.source, '16M'], capture=True)

    def publish(self, replace=False):
        v.publish_image('ubuntu', self.source, replace=replace)
        return v.image('ubuntu')

    def test_publish_never_overwrites_backing(self):
        first = self.publish()
        before = Path(first['path']).read_bytes()
        second = self.publish(replace=True)
        self.assertNotEqual(first['path'], second['path'])
        self.assertEqual(Path(first['path']).read_bytes(), before)
        self.assertEqual(Path(second['path']).stat().st_mode & 0o222, 0)
        with self.assertRaises(v.Error):
            self.publish()

    def test_flatten_import_has_no_backing_dependency(self):
        overlay = Path(self.temp.name)/'overlay.qcow2'
        v.call(['qemu-img', 'create', '-f', 'qcow2', '-F', 'qcow2', '-b', self.source, overlay], capture=True)
        v.publish_image('ubuntu', overlay)
        img = v.image('ubuntu')
        info = json.loads(v.call(['qemu-img', 'info', '--output=json', img['path']], capture=True).stdout)
        self.assertNotIn('backing-filename', info)
        v.call(['qemu-img', 'compare', overlay, img['path']], capture=True)

    def test_failed_conversion_preserves_current_image(self):
        before = self.publish()
        with patch.object(v, 'call', side_effect=v.Error('conversion failed')):
            with self.assertRaises(v.Error):
                self.publish(replace=True)
        self.assertEqual(v.image('ubuntu'), before)
        self.assertEqual(len(list((self.data/'images').glob('*.qcow2'))), 1)

    def test_prune_retains_old_backing_until_last_vm_removed(self):
        first = self.publish()
        self.publish(replace=True)
        d = self.data/'vms/old'
        d.mkdir()
        v.save(d/'config.json', {'image_path': first['path']})
        v.image_prune(argparse.Namespace(delete=True))
        self.assertTrue(Path(first['path']).exists())
        shutil.rmtree(d)
        v.image_prune(argparse.Namespace(delete=False))
        self.assertTrue(Path(first['path']).exists())
        v.image_prune(argparse.Namespace(delete=True))
        self.assertFalse(Path(first['path']).exists())

    def make_vm(self):
        first = self.publish()
        d = self.data/'vms/dev'
        d.mkdir()
        cfg = {'name': 'dev', 'image': 'ubuntu', 'image_path': first['path'], 'disk_size': '1G'}
        v.save(d/'config.json', cfg)
        (d/'disk.qcow2').write_bytes(b'original-disk')
        (d/'id_ed25519').write_text('test-key')
        (d/'id_ed25519.pub').write_text('test-public-key')
        return d

    def test_reset_requires_stopped_vm_and_discard_flag(self):
        d = self.make_vm()
        args = argparse.Namespace(name='dev', image=None, discard=True)
        with patch.object(v, 'active', return_value=True):
            with self.assertRaises(v.Error):
                v.reset(args)
        args.discard = False
        with patch.object(v, 'active', return_value=False):
            with self.assertRaises(v.Error):
                v.reset(args)
        self.assertEqual((d/'disk.qcow2').read_bytes(), b'original-disk')

    def test_failed_reset_preparation_keeps_original_disk_and_metadata(self):
        d = self.make_vm()
        before = (d/'config.json').read_bytes()
        args = argparse.Namespace(name='dev', image=None, discard=True)
        with patch.object(v, 'active', return_value=False), patch.object(v, 'write_seed', side_effect=v.Error('seed failed')):
            with self.assertRaises(v.Error):
                v.reset(args)
        self.assertEqual((d/'disk.qcow2').read_bytes(), b'original-disk')
        self.assertEqual((d/'config.json').read_bytes(), before)
        self.assertFalse((d/'reset.new').exists())

    def test_reset_rolls_back_when_replacing_seed_fails(self):
        d = self.make_vm()
        for f in ['seed.img', 'user-data', 'meta-data', 'network-config', 'ssh.config', 'known_hosts']:
            (d/f).write_text('original-'+f)
        before = {f.name: f.read_bytes() for f in d.iterdir()}
        args = argparse.Namespace(name='dev', image=None, discard=True)
        real_replace = Path.replace

        def fail_seed(path, target):
            if path.parent.name == 'reset.new' and path.name == 'seed.img':
                raise OSError('injected replacement failure')
            return real_replace(path, target)

        def seed(cfg, directory):
            for f in ['seed.img', 'user-data', 'meta-data', 'network-config', 'ssh.config']:
                (directory/f).write_text('new-'+f)

        with patch.object(v, 'active', return_value=False), patch.object(v, 'write_seed', side_effect=seed), patch.object(Path, 'replace', new=fail_seed):
            with self.assertRaises(OSError):
                v.reset(args)
        self.assertEqual({f.name: f.read_bytes() for f in d.iterdir()}, before)

    def test_interrupted_reset_retains_backup_reference_for_prune(self):
        d = self.make_vm()
        old = v.image('ubuntu')['path']
        self.publish(replace=True)
        backup = d/'reset.old'
        backup.mkdir()
        (d/'config.json').rename(backup/'config.json')
        with self.assertRaises(v.Error):
            v.config('dev')
        v.image_prune(argparse.Namespace(delete=True))
        self.assertTrue(Path(old).exists())

    def test_set_workspace_cache_updates_config_only_with_workspace(self):
        d = self.make_vm()
        args = argparse.Namespace(name='dev', workspace_cache='auto')
        with patch.object(v, 'active', return_value=False):
            with self.assertRaises(v.Error):
                v.set_vm(args)
            cfg = v.load(d/'config.json')
            cfg['workspace'] = '/tmp/workspace'
            v.save(d/'config.json', cfg)
            v.set_vm(args)
            self.assertEqual(v.config('dev')['workspace_cache'], 'auto')
            with self.assertRaises(v.Error):
                v.set_vm(argparse.Namespace(name='dev', workspace_cache=None))

    def test_seed_mount_is_optional_and_cloud_init_data_is_per_clone(self):
        if not shutil.which('cloud-localds'):
            self.skipTest('cloud-image-utils required')
        d = Path(self.temp.name)/'seed'
        d.mkdir()
        (d/'id_ed25519.pub').write_text('ssh-ed25519 TEST test')
        cfg = {'name': 'dev', 'user': 'bench', 'instance_id': 'unique-id',
               'mac': '02:00:00:00:00:01', 'ssh_port': 22222, 'workspace': None}
        v.write_seed(cfg, d)
        data = json.loads((d/'user-data').read_text().split('\n', 1)[1])
        self.assertNotIn('mounts', data)
        self.assertEqual(json.loads((d/'meta-data').read_text())['instance-id'], 'unique-id')
        (d/'seed.img').unlink()
        cfg.update(workspace='/tmp/workspace', workspace_readonly=True)
        v.write_seed(cfg, d)
        data = json.loads((d/'user-data').read_text().split('\n', 1)[1])
        self.assertIn('ro', data['mounts'][0][3])
        self.assertEqual(data['mounts'][0][0:3], ['workspace', '/workspace', 'virtiofs'])


class InputTests(unittest.TestCase):
    def test_names_cannot_escape_state_directory(self):
        for invalid in ('../x', '/tmp/x', '', 'X', 'a/b', 'a\nb', '-x'):
            with self.subTest(invalid=invalid), self.assertRaises(argparse.ArgumentTypeError):
                v.name(invalid)

    def test_device_paths_reject_hypervisor_delimiters(self):
        for invalid in ('/tmp/a,b', '/tmp/a\nb', '/tmp/a"b'):
            with self.assertRaises(v.Error):
                v.safe_path(invalid)

    def test_cache_mode_detection_reads_only_the_cache_option(self):
        old = ('Options:\n      --cache <cache>  The caching policy (auto, always, never) [default: auto]\n'
               '      --allow-mmap  Use with --cache={metadata, never}\n')
        new = ('Options:\n      --cache <CACHE>\n          The caching policy (auto, always, never, metadata)\n'
               '          \n          [default: auto]\n\n      --allow-mmap\n')
        for mode in ('never', 'auto', 'always'):
            self.assertTrue(v.cache_supported(old, mode))
        self.assertFalse(v.cache_supported(old, 'metadata'))
        self.assertTrue(v.cache_supported(new, 'metadata'))
        self.assertFalse(v.cache_supported('Options:\n      --readonly\n', 'auto'))

    def test_workspace_cache_choices(self):
        args = v.parser().parse_args(['create', 'dev', '--workspace', '/tmp', '--workspace-cache', 'auto'])
        self.assertEqual(args.workspace_cache, 'auto')
        self.assertIsNone(v.parser().parse_args(['create', 'dev']).workspace_cache)
        with self.assertRaises(SystemExit), patch('sys.stderr'):
            v.parser().parse_args(['create', 'dev', '--workspace-cache', 'sometimes'])

    def test_port_validation(self):
        self.assertEqual(v.parse_publish('8080:80'), {'host': 8080, 'guest': 80, 'proto': 'tcp'})
        self.assertEqual(v.parse_publish('5353:53/udp')['proto'], 'udp')
        for invalid in ('80:80', '70000:80', '8080:0', '8080:80/sctp', '1.2.3.4:8080:80'):
            with self.assertRaises(argparse.ArgumentTypeError):
                v.parse_publish(invalid)


if __name__ == '__main__':
    unittest.main()
