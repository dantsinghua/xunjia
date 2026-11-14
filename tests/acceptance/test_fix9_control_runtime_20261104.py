"""Prepared independent recovery runtime must import credential recovery itself."""
from pathlib import Path
import subprocess

from deploy import install_upgrade_control as installer
from tests.acceptance.test_upgrade_control_remediation_20261102 import control_bundle,BUILD
from tests.acceptance.test_remote_upgrade_20261030 import signing
from tests.release.test_deployment_contract import manifest


def test_actual_prepared_control_runtime_contains_trusted_credential_recovery(control_bundle,tmp_path):
    root=Path(__file__).resolve().parents[2]
    case=control_bundle
    for name in ('quote_credentials.py','quote_deployment.py'):
        source=root/'server'/name
        if source.exists(): (case.source/'app/server'/name).write_bytes(source.read_bytes())
    manifest(case.source)
    control,runtime=installer.prepare_runtime(case.source,case.prefix,BUILD)
    script=tmp_path/'check-independent-import.py'
    script.write_text('''import importlib.abc,sys
from pathlib import Path
runtime=Path(sys.argv[1]).resolve();sys.path.insert(0,str(runtime))
class BlockBusiness(importlib.abc.MetaPathFinder):
 def find_spec(self,fullname,*args):
  if fullname in ('server.app','server.db','server.negotiation'):raise AssertionError('BUSINESS_IMPORT_FORBIDDEN')
sys.meta_path.insert(0,BlockBusiness())
from server import quote_credentials,quote_deployment
assert callable(quote_credentials.recover_for_deployment)
for module in (quote_credentials,quote_deployment):
 assert Path(module.__file__).resolve().is_relative_to(runtime)
print('INDEPENDENT_CREDENTIAL_RECOVERY_IMPORT_OK')
''')
    result=subprocess.run([str(control/'venv/bin/python'),'-I','-B',str(script),str(runtime)],
                          capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stdout+result.stderr
    assert 'INDEPENDENT_CREDENTIAL_RECOVERY_IMPORT_OK' in result.stdout
    assert not (runtime/'server/app.py').exists()
