import pytest
from loa.core import Denied
from loa.packages import resolve

def test_native_apt_preview_is_read_only(policy):
    policy.data['packages']=['jq','libjq1','libonig5']
    cache,transaction=resolve(policy,'jq')
    assert transaction['changes']
    assert all(len(c['sha256'])==64 for c in transaction['changes'])
    assert all(o['trusted'] for c in transaction['changes'] for o in c['repositories'])
    assert not cache.delete_count
    assert not cache['jq'].is_installed

def test_protected_package_deny_precedes_allow(policy):
    policy.data['packages']=['sudo']
    with pytest.raises(Denied):resolve(policy,'sudo')

def test_dependency_requires_explicit_allow(policy):
    policy.data['packages']=['jq']
    with pytest.raises(Denied):resolve(policy,'jq')

def test_inventory_pagination(policy):
    from loa.diagnostics import Diagnostics
    d=Diagnostics(policy)
    first=d.call('package_inventory',{'limit':2})
    second=d.call('package_inventory',{'limit':2,'offset':first['next_offset']})
    assert len(first['packages'])==len(second['packages'])==2
    assert not {x['name'] for x in first['packages']} & {x['name'] for x in second['packages']}
