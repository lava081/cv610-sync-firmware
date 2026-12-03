#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Current settings import must preserve factory data and use the real parser."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from runtime_data_preserve import preserve_runtime


class RuntimeImport(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name);self.data=self.base/'current-data';self.stage=self.base/'stage'
        (self.data/'config').mkdir(parents=True)
        (self.data/'config/camera.conf').write_bytes((ROOT/'board/hi3516cv610/overlay/etc/camera/camera.conf').read_bytes())
        deploy=json.loads((ROOT/'deploy.json').read_text());deploy['network']['ip']='192.168.50.22'
        (self.data/'config/deploy.json').write_text(json.dumps(deploy))
        (self.data/'factory').mkdir();(self.data/'factory/old-private').write_text('old factory namespace')
        (self.data/'execute.sh').write_text('#!/bin/sh\nnever execute\n');(self.data/'execute.sh').chmod(0o755)
        (self.stage/'data/factory').mkdir(parents=True);(self.stage/'data/factory/preserved').write_text('original factory')

    def validate(self,conf,deploy):
        subprocess.run([str(ROOT/'build/host/camera_service'),'-c',str(conf),'--deploy',str(deploy),'--check-config'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    def apply(self):return preserve_runtime(self.data,self.stage,self.validate)
    def validate_diagnostics(self, path):
        subprocess.run([str(ROOT/'build/host/camera_diagnostics'),'--check-config',str(path)],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    def test_optional_diagnostics_config_uses_candidate_parser(self):
        source=self.data/'config/diagnostics.conf'
        source.write_bytes((ROOT/'board/hi3516cv610/overlay/etc/camera/diagnostics.conf').read_bytes())
        report=preserve_runtime(self.data,self.stage,self.validate,validate_diagnostics=self.validate_diagnostics)
        self.assertEqual(source.read_bytes(),(self.stage/'data/config/diagnostics.conf').read_bytes())
        self.assertIn('config/diagnostics.conf',report['active_files'])
        self.assertNotIn('config/diagnostics.conf',report['omitted_paths'])
    def test_diagnostics_config_without_validator_rejected(self):
        (self.data/'config/diagnostics.conf').write_text('enabled=1\n')
        with self.assertRaisesRegex(ValueError,'exact candidate parser'):self.apply()
        self.assertFalse((self.stage/'data/config').exists())
    def test_invalid_diagnostics_budget_rejected_before_copy(self):
        (self.data/'config/diagnostics.conf').write_text('budget_kib=4097\n')
        with self.assertRaises(subprocess.CalledProcessError):
            preserve_runtime(self.data,self.stage,self.validate,validate_diagnostics=self.validate_diagnostics)
        self.assertFalse((self.stage/'data/config').exists())
    def test_settings_migrated_only_without_factory_override(self):
        report=self.apply()
        self.assertEqual(report['deployment_ip'],'192.168.50.22')
        for rel in ['camera.conf','deploy.json']:
            copied=self.stage/'data/config'/rel
            self.assertEqual(copied.read_bytes(),(self.data/'config'/rel).read_bytes())
            self.assertEqual(copied.stat().st_mode&0o777,0o600)
        self.assertEqual((self.stage/'data/factory/preserved').read_text(),'original factory')
        self.assertFalse((self.stage/'data/factory/old-private').exists())
        self.assertFalse((self.stage/'data/execute.sh').exists())
        self.assertIn('execute.sh',report['omitted_paths'])
    def test_invalid_app_setting_rejected_before_copy(self):
        with (self.data/'config/camera.conf').open('a') as stream:stream.write('unknown_setting=1\n')
        with self.assertRaises(subprocess.CalledProcessError):self.apply()
        self.assertFalse((self.stage/'data/config').exists())
    def test_unknown_deploy_schema_rejected_before_copy(self):
        path=self.data/'config/deploy.json';deploy=json.loads(path.read_text());deploy['unexpected']={};path.write_text(json.dumps(deploy))
        with self.assertRaises(subprocess.CalledProcessError):self.apply()
        self.assertFalse((self.stage/'data/config').exists())
    def test_duplicate_deploy_key_rejected(self):
        path=self.data/'config/deploy.json';path.write_text(path.read_text().replace('"ip": "192.168.50.22"','"ip": "192.168.50.21", "ip": "192.168.50.22"'))
        with self.assertRaises(subprocess.CalledProcessError):self.apply()
    def test_symlink_config_rejected(self):
        path=self.data/'config/camera.conf';original=self.data/'other.conf';path.rename(original);path.symlink_to('../other.conf')
        with self.assertRaisesRegex(ValueError,'symlinks'):self.apply()
    def test_explicit_missing_config_rejected(self):
        (self.data/'config/deploy.json').unlink()
        with self.assertRaisesRegex(ValueError,'missing'):self.apply()
    def test_omitted_data_still_affects_provenance(self):
        before=self.apply()['source_inventory_sha256'];(self.data/'execute.sh').write_text('changed but never migrated')
        self.assertNotEqual(before,self.apply()['source_inventory_sha256'])


if __name__=='__main__':unittest.main()
