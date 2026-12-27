#!/usr/bin/env python3
"""Describe built images without implicitly selecting peripheral updates."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import image_identity


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(chunk)
    return result.hexdigest()


def bmc_source(package, override=None):
    if override:
        return bmc_builder(package).override_identity(Path(override))
    makefile = (package / 'epass-bmc-firmware.mk').read_text()
    revision = re.search(r'^EPASS_BMC_FIRMWARE_VERSION = (origin/master|[0-9a-f]{40})$', makefile, re.MULTILINE)
    site = re.search(r'^EPASS_BMC_FIRMWARE_SITE = (\S+)$', makefile, re.MULTILINE)
    if not revision or not site:
        raise ValueError('BMC package must specify a Git repository and source revision')
    version = 'br-' + revision[1].removeprefix('origin/')[:12]
    return {'source_revision': revision[1], 'source_url': site[1], 'version': version}


def bmc_builder(package):
    spec = importlib.util.spec_from_file_location('bmc_build', package / 'build.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def generate(images, config, bmc_override=None):
    enabled = 'BR2_PACKAGE_CH32_TOUCH_FIRMWARE=y' in config.splitlines()
    result = {'schema_version': 1, 'board': 'epass-next', 'artifacts': {},
              'default_ota_targets': ['boot', 'rootfs'], 'optional_ota_targets': ['opensbi']}
    for name, target in (('srgnboot.bin', None), ('opensbi.itb', 'opensbi'),
                         ('boot.itb', 'boot'), ('rootfs.ubi', 'rootfs')):
        path = images / name
        if name in image_identity.IMAGES:
            sha256 = image_identity.fingerprint(path)
        elif path.is_file():
            sha256 = digest(path)
        else:
            continue
        result['artifacts'][name] = {'bytes': path.stat().st_size,
                                      'sha256': sha256, 'ota_target': target}
    logo = images / 'boot-logo.c8.gz'
    result['artifacts'][logo.name] = {'bytes': logo.stat().st_size, 'sha256': digest(logo),
                                      'usb_target': 'boot_logo', 'ota_target': None}
    if enabled:
        package = Path(__file__).resolve().parents[4] / 'package/ch32-touch-firmware'
        spec = importlib.util.spec_from_file_location('touch_manifest', package / 'manifest.py')
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
        wire = checker.protocol(Path(__file__).resolve().parents[1] / 'src/touch_protocol.h')
        touch = json.loads((images / 'ch32-touch.json').read_text())
        if any(touch.get(key) != value for key, value in checker.package_source(package).items()):
            raise ValueError('stale or incompatible touch Git provenance; rebuild ch32-touch-firmware')
        binary = images / 'ch32-touch.bin'
        if (touch['file'] != binary.name or touch['bytes'] != binary.stat().st_size or
                touch['sha256'] != digest(binary) or touch['ota_target'] is not None or
                touch['parent'] != 'bmc' or touch['protocol_version'] != wire['TOUCH_PROTOCOL_VERSION'] or
                touch.get('frame_size') != wire['TOUCH_FRAME_SIZE'] or
                touch.get('i2c_address') != wire['TOUCH_I2C_ADDRESS'] or
                touch.get('protocol_definitions') != wire or
                not 0 < touch['bytes'] <= 63488 or touch['bytes'] % 4):
            raise ValueError('stale or incompatible touch image; rebuild ch32-touch-firmware')
        result['touch_firmware'] = touch
    if 'BR2_PACKAGE_EPASS_BMC_FIRMWARE=y' in config.splitlines():
        package = Path(__file__).resolve().parents[4] / 'package/epass-bmc-firmware'
        esp = json.loads((images / 'esp/manifest.json').read_text())
        expected = bmc_source(package, bmc_override)
        if any(key not in esp or esp[key] != value for key, value in expected.items()):
            raise ValueError('stale or incompatible ESP Git provenance; rebuild epass-bmc-firmware')
        if enabled and esp.get('touch_sha256') != touch['sha256']:
            raise ValueError('BMC contains stale touch firmware')
        required_esp = {'epass_bmc.bin', 'bootloader.bin', 'partition-table.bin',
                        'ota_data_initial.bin', 'flash_args.json'}
        if set(esp['artifacts']) != required_esp:
            raise ValueError('incomplete ESP artifact manifest')
        if (esp['ota_target'] != 'bmc' or esp['wire_target'] != 7 or
                esp['ota_file'] != 'epass_bmc.bin' or esp.get('srgnboot_sha256') != digest(images / 'srgnboot.bin') or
                esp['sdk_lock_sha256'] != digest(package.parent / 'esp-idf/esp-idf.hash')):
            raise ValueError('stale or incompatible ESP firmware; rebuild epass-bmc-firmware')
        for name, artifact in esp['artifacts'].items():
            if Path(name).name != name:
                raise ValueError('invalid ESP artifact path')
            path = images / 'esp' / name
            if artifact['bytes'] != path.stat().st_size or artifact['sha256'] != digest(path):
                raise ValueError(f'stale ESP artifact: {name}')
            result['artifacts'][f'esp/{name}'] = dict(artifact, requires_explicit_selection=True,
                                                    ota_target='bmc' if name == esp['ota_file'] else None)
        builder = bmc_builder(package)
        app = builder.validate_app(images / 'esp/epass_bmc.bin', esp['version'], esp.get('app_elf_sha256'))
        fields = builder.layout_fields(images / 'esp', app)
        declared = {k: esp[k] for k in ('bmc_layout', 'bmc_bytes') if k in esp}
        if fields != declared or any(type(v) is not int for v in declared.values()):
            raise ValueError('stale BMC layout or application size; rebuild epass-bmc-firmware')
        recovery = {k: esp[k] for k in ('recovery_spl_sha256', 'recovery_bridge_sha256') if k in esp}
        if recovery != builder.recovery_fields(images, app):
            raise ValueError('stale recovery SPL manifest; rebuild epass-bmc-firmware')
        result['esp_firmware'] = esp
        result['optional_ota_targets'].append('bmc')
    for name, key in (('linux_version', 'BR2_LINUX_KERNEL_CUSTOM_VERSION_VALUE'),):
        match = re.search(rf'^{key}="([^"]+)"$', config, re.MULTILINE)
        if match:
            result[name] = match[1]
    packages = images / 'packages'
    if "BR2_PACKAGE_EPASS_PACKAGES=y" in config.splitlines():
        identity = image_identity.verify(images, result['artifacts'])
        for name in image_identity.IMAGES:
            result['artifacts'][name]['rootfs_id'] = identity
        catalog = json.loads((packages / 'packages.json').read_text())
        if catalog.get('schema') != 3 or catalog.get('platform') != 'srgncity' or catalog.get('arch') != 'riscv64':
            raise ValueError('wrong package catalog for srgncity')
        result['platform'] = catalog['platform']
        for item in [catalog['platform_package'], *catalog['items']]:
            if (Path(item['file']).name != item['file'] or not item['file'].endswith('.eppk') or
                    digest(packages / item['file']) != item['sha256']):
                raise ValueError('stale EPPK payload')
        result['packages'] = {'catalog': 'packages/packages.json', 'sha256': digest(packages / 'packages.json'),
                              'abi': catalog['abi'], 'rootfs_id': identity}
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--images', type=Path, required=True)
    parser.add_argument('--config', type=Path, required=True)
    args = parser.parse_args()
    manifest = generate(args.images, args.config.read_text(), os.environ.get('EPASS_BMC_FIRMWARE_OVERRIDE_SRCDIR'))
    (args.images / 'release-manifest.json').write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n')
