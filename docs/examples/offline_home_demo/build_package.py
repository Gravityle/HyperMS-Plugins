"""Build the repository's trusted offline demo in the real HMS import format.

This developer command executes only the adjacent reviewed example. The HMS
upload endpoint itself never executes a package while importing it.
"""
import importlib.util
import io
import json
from pathlib import Path
import sys
import zipfile

from hms.plugins.packages import DECLARATION_KEYS, parse_package


def build_package() -> bytes:
    path = Path(__file__).with_name('plugin.py')
    spec = importlib.util.spec_from_file_location('hms_offline_demo_builder', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    cls = module.OfflineHomeDemoPlugin
    plugin = cls({})
    manifest = {'format_version': 1, 'entrypoint': 'plugin.py:OfflineHomeDemoPlugin',
        'plugin': {key: getattr(cls, key) for key in sorted(DECLARATION_KEYS)},
        'descriptors': {'sources': plugin.sources(), 'resource_sources': [],
            'metadata_sources': plugin.metadata_sources(), 'default_source': plugin.default_source}}
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in [('manifest.json', (json.dumps(manifest, ensure_ascii=False, indent=2)+'\n').encode()),
                           ('plugin.py', path.read_bytes())]:
            info = zipfile.ZipInfo(name, date_time=(2026, 10, 23, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    result = output.getvalue()
    parse_package(result)
    return result


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    with args.output.open('xb') as stream:
        stream.write(build_package())
    print('Created validated HMS import package: ' + str(args.output))
