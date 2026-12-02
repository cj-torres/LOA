import json
from pathlib import Path
import pytest
from loa.core import Policy

@pytest.fixture
def policy(tmp_path):
    data=json.loads((Path(__file__).parents[1]/'deploy/policy.json').read_text())
    root=tmp_path/'root'; root.mkdir()
    (root/'hello.txt').write_text('hello world\nsecond line\n')
    data.update(profile='test',roots={'docs':str(root)},edit_files=[str(root/'hello.txt')],quarantine_files=[str(root/'hello.txt')])
    path=tmp_path/'policy.json'; path.write_text(json.dumps(data))
    return Policy(path)

@pytest.fixture
def broker(policy,tmp_path):
    from loa.broker import Broker
    b=Broker(policy,tmp_path/'state')
    yield b
    b.close()
