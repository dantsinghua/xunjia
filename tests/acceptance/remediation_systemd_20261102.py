"""Explicit privileged probe of one newly created, exact installer unit only.
Run with sudo -n <venv-python> this-file <owned-empty-directory>.
Never enumerates, stops or changes pre-existing units.
"""
import json
from pathlib import Path
import subprocess
import sys
import time
import uuid

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from deploy.upgrade_supervisor import unit_status,stop_installer,unit_quiescent,validate_unit


def main(folder):
    folder=Path(folder).absolute()
    assert folder.resolve()==folder and folder.is_dir()
    job=uuid.uuid4().hex;unit='xunjia-upgrade-apply-'+job+'.service'
    initial=unit_status(unit)
    assert initial.get('Id')==unit and initial.get('LoadState')=='not-found'
    prefix=folder/'site';prefix.mkdir()
    script=prefix/'upgrade_subprocess.py'
    script.write_text("import subprocess,time,pathlib\np=subprocess.Popen(['/usr/bin/sleep','120'])\npathlib.Path(__file__).with_suffix('.child').write_text(str(p.pid))\ntime.sleep(120)\n")
    resource={'unit':unit,'job':job,'prefix':str(prefix),'script':str(script)}
    (folder/'resource.json').write_text(json.dumps(resource,indent=2))
    launched=False
    try:
        subprocess.run(['/usr/bin/systemd-run','--unit='+unit,'--property=Type=simple',
            '--property=KillMode=control-group','--property=TimeoutStopSec=10','--property=UMask=0077',
            sys.executable,'-I','-B',str(script),'--prefix',str(prefix),'--job',job],check=True,capture_output=True,timeout=20)
        launched=True;deadline=time.monotonic()+15
        while not script.with_suffix('.child').exists():
            if time.monotonic()>deadline:raise AssertionError('OWNED_UNIT_DID_NOT_START')
            time.sleep(.1)
        active=unit_status(unit);validate_unit(unit,active,prefix)
        child=int(script.with_suffix('.child').read_text())
        assert active['ActiveState']=='active' and int(active['MainPID'])>0
        assert Path('/proc',str(child)).exists() and not unit_quiescent(unit,active)
        stop_installer(unit,prefix)
        stopped=unit_status(unit)
        assert unit_quiescent(unit,stopped)
        assert not Path('/proc',str(child)).exists(),'Installer grandchild survived exact cgroup stop'
        result={**resource,'active':active,'stopped':stopped,'child_removed':True,'result':'passed'}
    finally:
        if launched:
            if unit_status(unit).get('LoadState')!='not-found':
                subprocess.run(['/usr/bin/systemctl','stop',unit],check=True,capture_output=True,timeout=20)
            subprocess.run(['/usr/bin/systemctl','reset-failed',unit],capture_output=True,timeout=10)
            assert unit_status(unit).get('ActiveState') in ('inactive','failed')
    (folder/'result.json').write_text(json.dumps(result,indent=2))
    print(json.dumps({'unit':unit,'result':'passed','child_removed':True,'cleanup':'verified'}))


if __name__=='__main__':main(sys.argv[1])
