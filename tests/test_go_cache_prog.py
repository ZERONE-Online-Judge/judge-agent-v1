import base64
import hashlib
import io
import json
from pathlib import Path

import pytest

from app.go_cache_prog import serve
from app.judge_catalog import TOOLS
from app.runtime_policy import execution_environment


def encoded(data):
    return base64.b64encode(data).decode()


def wire(*messages):
    return io.BytesIO(('\n\n'.join(json.dumps(item) for item in messages)+'\n').encode())


def test_private_cache_retains_exact_bytes_without_shared_locks(tmp_path):
    content=b'\x00Go compiler object\xff'
    action=encoded(hashlib.sha256(b'action').digest());output=encoded(hashlib.sha256(content).digest())
    requests=wire({'ID':1,'Command':'get','ActionID':action},
                  {'ID':2,'Command':'put','ActionID':action,'OutputID':output,'BodySize':len(content)},encoded(content),
                  {'ID':3,'Command':'get','ActionID':action},{'ID':4,'Command':'close'})
    response=io.StringIO();serve(requests,response,tmp_path)
    rows=[json.loads(line) for line in response.getvalue().splitlines()]
    assert rows[0]['KnownCommands']==['get','put','close'] and rows[1]['Miss']
    assert Path(rows[2]['DiskPath']).read_bytes()==content
    assert Path(rows[2]['DiskPath']).parent.parent==tmp_path
    assert rows[3]['DiskPath']==rows[2]['DiskPath'] and rows[3]['OutputID']==output
    assert rows[3]['Size']==len(content) and rows[4]=={'ID':4}
    second=io.StringIO();serve(wire({'ID':1,'Command':'get','ActionID':action},{'ID':2,'Command':'close'}),second,tmp_path)
    assert json.loads(second.getvalue().splitlines()[1])['Miss']


@pytest.mark.parametrize('bad', ['not-base64', encoded(b'short')])
def test_invalid_cache_identity_never_becomes_a_path(tmp_path,bad):
    response=io.StringIO();serve(wire({'ID':1,'Command':'get','ActionID':bad},{'ID':2,'Command':'close'}),response,tmp_path)
    assert 'Err' in json.loads(response.getvalue().splitlines()[1])
    assert not list(tmp_path.rglob('*.tmp'))


def test_corrupt_cache_body_is_never_published(tmp_path):
    action=encoded(b'a'*32);output=encoded(b'b'*32)
    response=io.StringIO();serve(wire({'ID':1,'Command':'put','ActionID':action,'OutputID':output,'BodySize':3},encoded(b'bad'),{'ID':2,'Command':'close'}),response,tmp_path)
    assert 'checksum' in json.loads(response.getvalue().splitlines()[1])['Err']
    assert not [p for p in tmp_path.rglob('*') if p.is_file()]


def test_runtime_environment_preserves_compiler_commands_and_isolation(tmp_path):
    go=execution_environment('go',tmp_path)
    assert go['GOCACHE']==str(tmp_path/'.go-cache')
    assert go['GOCACHEPROG']==TOOLS['python311']+' /usr/local/lib/zoj-go-cache-prog.py'
    dotnet=execution_environment('csharp',tmp_path)
    assert dotnet['UseSharedCompilation']=='false' and dotnet['DOTNET_HOST_PATH']==TOOLS['dotnet']
    assert dotnet['DOTNET_EnableDiagnostics']=='0'


def test_installed_cache_helper_must_match_and_be_readable_by_sandbox_uid(tmp_path):
    from app import runtime_policy, go_cache_prog
    target=tmp_path/'helper.py'
    with pytest.raises(RuntimeError,match='does not match'):
        runtime_policy.verify_go_cache_helper(target)
    target.write_bytes(Path(go_cache_prog.__file__).read_bytes());target.chmod(0o644)
    runtime_policy.verify_go_cache_helper(target)
    target.chmod(0o600)
    with pytest.raises(RuntimeError,match='does not match'):
        runtime_policy.verify_go_cache_helper(target)
    target.chmod(0o644);target.write_text('incorrect helper version')
    with pytest.raises(RuntimeError,match='does not match'):
        runtime_policy.verify_go_cache_helper(target)
