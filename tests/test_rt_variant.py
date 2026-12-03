#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Reject RT kernel/driver/source mixes using synthetic, non-executable inputs."""
import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from rt_variant import validate_rt_bundle, sha, normal_references

ABI='5.10.221-rt113 SMP preempt_rt mod_unload ARMv7 thumb2 p2v8'


class RTInputs(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name);self.bundle=self.base/'media';self.kernel=self.base/'kernel'
        self.bundle.mkdir();self.kernel.mkdir()
        self.write(self.kernel/'.config',b'CONFIG_PREEMPT_RT=y\n')
        self.write(self.bundle/'kernel.config',(self.kernel/'.config').read_bytes())
        self.write(self.kernel/'vmlinux',b'synthetic-kernel')
        self.write(self.kernel/'initramfs.cpio',b'synthetic-private-cpio')
        self.write(self.kernel/'kernel-patches/synthetic.patch',b'synthetic patch')
        self.write(self.kernel/'kernel-patches.SHA256SUMS',(sha(self.kernel/'kernel-patches/synthetic.patch')+'  synthetic.patch\n').encode())
        exports=b'0x00000000 required_symbol vmlinux EXPORT_SYMBOL\n'
        self.write(self.kernel/'vmlinux.symvers',exports);self.write(self.bundle/'vmlinux.symvers',exports)
        self.write(self.bundle/'modules.symvers',b'')
        self.build={'cpio_sha256':sha(self.kernel/'initramfs.cpio'),'release':'5.10.221-rt113','config_sha256':sha(self.kernel/'.config'),'vmlinux_sha256':sha(self.kernel/'vmlinux'),'vmlinux_symvers_sha256':sha(self.bundle/'vmlinux.symvers')}
        self.json(self.kernel/'kernel-build-identity.json',self.build);self.json(self.bundle/'kernel-build-identity.json',self.build)
        records=[]
        for i in range(42):
            name=f'open_fixture{i}'
            path=self.bundle/'modules'/f'{name}.ko'
            self.write(path,b'not-an-executable\0vermagic='+ABI.encode()+b'\0'+bytes([i]))
            records.append({'file':path.name,'path':'modules/'+path.name,'name':name,'depends':[],
                            'sha256':sha(path),'size_bytes':path.stat().st_size,'vermagic':ABI})
        common={'kernel_initramfs_sha256':sha(self.kernel/'initramfs.cpio'),'kernel_release':'5.10.221-rt113','kernel_config_sha256':sha(self.kernel/'.config'),
                'kernel_vmlinux_sha256':sha(self.kernel/'vmlinux'),'kernel_exports_sha256':sha(self.bundle/'vmlinux.symvers'),'modules':records}
        self.deployment={**common,'module_count':42,'module_directory':'modules','source_repository':'https://example.invalid/synthetic','source_commit':'synthetic'}
        self.json(self.bundle/'deployment-manifest.json',self.deployment);self.json(self.bundle/'identity.json',common)
        self.json(self.bundle/'symbol-closure.json',{'strict_modpost':True,'strict_modpost_exit':0,'unresolved_strong_imports':{},'module_count':42,'kernel_exports_sha256':sha(self.bundle/'vmlinux.symvers'),'module_exports_sha256':sha(self.bundle/'modules.symvers')})
        source=b'synthetic corresponding source\n'
        self.json(self.bundle/'source-inputs.sha256.json',{'LICENSE':hashlib.sha256(source).hexdigest()})
        with tarfile.open(self.bundle/'upstream-inputs-private.tar.gz','w:gz') as archive:
            info=tarfile.TarInfo('openhisilicon/LICENSE');info.size=len(source);archive.addfile(info,io.BytesIO(source))
        self.write(self.bundle/'LICENSE',source);self.write(self.bundle/'modpost-strict.log',b'strict_modpost_exit=0\n')
        self.identity={'kernel_release':'5.10.221-rt113','module_vermagic':ABI}

    def write(self,path,data):path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
    def json(self,path,data):self.write(path,(json.dumps(data)+'\n').encode())
    def validate(self,imports=None):
        return validate_rt_bundle(self.bundle,self.kernel,self.identity,
                                  metadata_reader=lambda path,key:path.stem if key=='name' else '',
                                  import_reader=lambda path:{'required_symbol'} if imports is None else imports)
    def test_consistent_bundle_and_source(self):self.assertEqual(self.validate()['module_count'],42)
    def test_normal_fit_rejected(self):
        self.identity['module_vermagic']=ABI.replace('preempt_rt ','')
        with self.assertRaisesRegex(ValueError,'not PREEMPT_RT'):self.validate()
    def test_kernel_config_mix_rejected(self):
        self.write(self.kernel/'.config',b'CONFIG_PREEMPT_RT=y\nCONFIG_DIFFERENT=y\n')
        with self.assertRaisesRegex(ValueError,'configurations differ'):self.validate()
    def test_vmlinux_mix_rejected(self):
        self.write(self.kernel/'vmlinux',b'other kernel')
        with self.assertRaisesRegex(ValueError,'vmlinux differs'):self.validate()
    def test_cpio_mix_rejected(self):
        self.write(self.kernel/'initramfs.cpio',b'other rescue')
        with self.assertRaisesRegex(ValueError,'private initramfs'):self.validate()
    def test_effective_patch_corruption_rejected(self):
        self.write(self.kernel/'kernel-patches/synthetic.patch',b'wrong patch')
        with self.assertRaisesRegex(ValueError,'patches differ'):self.validate()
    def test_module_corruption_rejected(self):
        with (self.bundle/'modules/open_fixture0.ko').open('ab') as stream:stream.write(b'corruption')
        with self.assertRaisesRegex(ValueError,'payload hash'):self.validate()
    def test_unlisted_normal_module_rejected(self):
        self.write(self.bundle/'modules/ot_venc.ko',b'normal')
        with self.assertRaisesRegex(ValueError,'unlisted'):self.validate()
    def test_missing_export_rejected(self):
        with self.assertRaisesRegex(ValueError,'no matching export'):self.validate({'unresolved_real_import'})
    def test_changed_source_inventory_rejected(self):
        self.json(self.bundle/'source-inputs.sha256.json',{'LICENSE':'wrong'})
        with self.assertRaisesRegex(ValueError,'source archive'):self.validate()
    def test_kernel_receipt_mix_rejected(self):
        self.build['cpio_sha256']='other';self.json(self.bundle/'kernel-build-identity.json',self.build)
        with self.assertRaisesRegex(ValueError,'initramfs|different kernel build'):self.validate()
    def test_module_path_escape_rejected(self):
        self.deployment['modules'][0]['path']='../outside.ko';self.json(self.bundle/'deployment-manifest.json',self.deployment)
        with self.assertRaisesRegex(ValueError,'escapes'):self.validate()
    def test_fallback_payload_hash_not_runtime_claim(self):
        normal=self.base/'normal';normal.mkdir();entries={}
        for name in ['kernel-reference.uImage','rootfs.ubifs','rootfs.tar.gz']:
            self.write(normal/name,name.encode());entries[name]={'sha256':sha(normal/name)}
        self.json(normal/'manifest.json',{'git_commit':'normal-source','artifacts':entries})
        self.assertEqual(normal_references(normal)['hardware_validation'],'NOT_ASSERTED_BY_PACKAGER')
        self.write(normal/'rootfs.ubifs',b'changed')
        with self.assertRaisesRegex(ValueError,'rollback artifact changed'):normal_references(normal)


if __name__=='__main__':unittest.main()
