from pathlib import Path
import pytest
from app.runtime_policy import GO_CONFIG_HOME,execution_environment,verify_go_telemetry_config
from app.editor_protocol import config


def mode_file(root,value):
    path=root/'go'/'telemetry'/'mode';path.parent.mkdir(parents=True);path.write_text(value,encoding='ascii');path.chmod(0o644);return path


def test_go_uses_only_the_pinned_readonly_config_home():
    assert execution_environment('go','/job')['XDG_CONFIG_HOME']==GO_CONFIG_HOME
    assert 'XDG_CONFIG_HOME' not in execution_environment('python313','/job')


@pytest.mark.parametrize('value',['off','off 2026-12-05'])
def test_official_off_file_is_required(value,tmp_path):
    mode_file(tmp_path,value);verify_go_telemetry_config(tmp_path)


@pytest.mark.parametrize('value',['on','local','OFF','off but-not-an-official-date'])
def test_other_modes_fail_closed(value,tmp_path):
    mode_file(tmp_path,value)
    with pytest.raises(RuntimeError,match='officially off'):verify_go_telemetry_config(tmp_path)


def test_missing_or_linked_mode_file_is_not_attested(tmp_path):
    with pytest.raises(RuntimeError):verify_go_telemetry_config(tmp_path)
    outside=tmp_path/'outside';outside.write_text('off')
    path=tmp_path/'go'/'telemetry'/'mode';path.parent.mkdir(parents=True);path.symlink_to(outside)
    with pytest.raises(RuntimeError):verify_go_telemetry_config(tmp_path)


def test_execution_wire_accepts_official_xdg_setting_without_changing_command():
    value={'command':['/usr/bin/true'],'cpu_ms':1000,'memory_mb':128,'output_bytes':1024,
        'wall_seconds':5,'output_file':'stdout','compile_language':None,'export_files':[],
        'environment':{'XDG_CONFIG_HOME':GO_CONFIG_HOME}}
    assert config(value)['command']==['/usr/bin/true']
