"""Full-install orchestration, separate from Manager's release transaction.

Incremental capsules already prepare control before Manager.install(). Full
installers must provide the same persistent recovery surface explicitly.
"""
from pathlib import Path


def prepare_full_control(manager):
    from install_upgrade_control import install
    from common import DeployError
    if not (Path(manager.bundle) / 'deploy/install_upgrade_control.py').is_file():
        raise DeployError('FULL_INSTALL_CONTROL_REQUIRED')
    return install(manager.bundle, manager.prefix, mode='full', business_service=manager.service.name)


def install_full(manager, *, control_installer=None):
    manager.preflight()
    control = (control_installer or prepare_full_control)(manager)
    installed = manager.install()
    return {**installed, 'upgrade_control': control}
