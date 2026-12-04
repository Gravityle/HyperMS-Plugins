"""Build the trusted, synthetic, no-network v2 auth example."""
import importlib.util
import io
import json
from pathlib import Path
import sys
import zipfile
ROOT=Path(__file__).resolve().parents[4]
sys.path.insert(0,str(ROOT/'backend'))
from hms.plugins.packages import DECLARATION_KEYS


def build_package():
    path=Path(__file__).with_name('plugin.py')
    spec=importlib.util.spec_from_file_location('hms_auth_demo_build',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    cls=module.AuthDemoPlugin;plugin=cls({})
    manifest={'format_version':2,'entrypoint':'plugin.py:AuthDemoPlugin',
              'plugin':{key:getattr(cls,key) for key in DECLARATION_KEYS},'auth':cls.auth,
              'descriptors':{'sources':[],'resource_sources':plugin.resource_sources(),'metadata_sources':[],'default_source':''}}
    output=io.BytesIO()
    with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as archive:
        for name,content in [('manifest.json',json.dumps(manifest,ensure_ascii=False).encode()),('plugin.py',path.read_bytes())]:
            info=zipfile.ZipInfo(name,date_time=(2026,10,23,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED
            archive.writestr(info,content)
    return output.getvalue()


if __name__=='__main__':
    if len(sys.argv)!=2:raise SystemExit('Provide output ZIP path')
    Path(sys.argv[1]).write_bytes(build_package())
