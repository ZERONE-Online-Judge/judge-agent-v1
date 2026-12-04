import struct
import pytest
from app import editor_protocol


def test_archive_metadata_entry_count_is_checked_before_zipfile_allocation(monkeypatch):
    content = struct.pack('<4s4H2LH', b'PK\x05\x06', 0,0,2002,2002,0,0,0)
    monkeypatch.setattr(editor_protocol.zipfile,'ZipFile',lambda *_:pytest.fail('ZipFile allocated before bounded metadata preflight'))
    with pytest.raises(editor_protocol.zipfile.BadZipFile):
        editor_protocol.unpack(content)
