"""Debian-only, exact native APT transactions. No repository or arbitrary argv tools."""
import hashlib
import os
import sys
import re
from urllib.parse import urlparse
from pathlib import Path
from .core import Denied, PACKAGE, validate

def libraries():
    # python-apt is an OS-managed CPython extension, recorded separately in the SBOM.
    if '/usr/lib/python3/dist-packages' not in sys.path: sys.path.append('/usr/lib/python3/dist-packages')
    import apt, apt_pkg
    return apt,apt_pkg

def resolve(policy,name):
    validate(name,PACKAGE)
    if name not in policy.data['packages'] or name in policy.data['protected_packages']: raise Denied('PACKAGE_DENIED')
    apt,apt_pkg=libraries()
    apt_pkg.config.set('APT::Install-Recommends','false')
    apt_pkg.config.set('APT::Get::AllowUnauthenticated','false')
    apt_pkg.config.set('Acquire::AllowInsecureRepositories','false')
    cache=apt.Cache()
    if cache.broken_count or cache.dpkg_journal_dirty: raise Denied('PACKAGE_STATE_DIRTY')
    if name not in cache or not cache[name].candidate: raise Denied('PACKAGE_NOT_FOUND')
    cache[name].mark_install(auto_fix=False,auto_inst=True,from_user=True)
    if cache.broken_count: raise Denied('DEPENDENCIES_UNRESOLVED')
    changes=[]
    for pkg in sorted(cache.get_changes(),key=lambda p:p.name):
        if pkg.name not in policy.data['packages'] or pkg.name in policy.data['protected_packages'] or pkg.name.startswith(('linux-','grub','shim-','fwupd','firmware-')): raise Denied('DEPENDENCY_DENIED','Operator must explicitly allow every changed dependency; protected packages remain unavailable.')
        v=pkg.candidate
        if pkg.marked_delete or pkg.marked_downgrade or pkg.essential or pkg._pkg.selected_state==apt_pkg.SELSTATE_HOLD: raise Denied('UNSAFE_TRANSACTION')
        if not v or not v.origins or not all(o.trusted for o in v.origins): raise Denied('UNTRUSTED_REPOSITORY')
        sha=v.record.get('SHA256','')
        if len(sha)!=64: raise Denied('PACKAGE_HASH_MISSING')
        uris=list(v.uris)
        if not uris or any(not u.startswith(('http://','https://')) or urlparse(u).username is not None or urlparse(u).password is not None for u in uris): raise Denied('PACKAGE_SOURCE_DENIED')
        changes.append({'name':pkg.name,'architecture':v.architecture,'old_version':pkg.installed.version if pkg.installed else None,'version':v.version,'sha256':sha,'download_bytes':v.size,'installed_bytes':v.installed_size,'repositories':[{'origin':o.origin,'archive':o.archive,'site':o.site,'trusted':o.trusted} for o in v.origins],'uris':uris})
    if not changes: raise Denied('NO_CHANGES','The candidate version is already installed.')
    source_files=[]
    for path in sorted([Path('/etc/apt/sources.list'),*Path('/etc/apt/sources.list.d').glob('*')]):
        if path.is_file():
            raw=path.read_bytes()
            if re.search(rb'(?:trusted|allow-insecure)\s*=\s*yes|Trusted\s*:\s*yes|Allow-Insecure\s*:\s*yes',raw,re.I): raise Denied('INSECURE_REPOSITORY_CONFIGURATION')
            source_files.append([str(path),hashlib.sha256(raw).hexdigest()])
    transaction={'changes':changes,'download_bytes':sum(c['download_bytes'] for c in changes),'disk_delta_bytes':cache.required_space,'repository_configuration':source_files,'signature_policy':'APT authenticated repositories required; allow_unauthenticated=False','service_restarts':'Package maintainer scripts may restart services; exact restart set is not statically determined.','reboot':'May be required; no reboot is authorized.'}
    return cache,transaction

def execute(policy,name,expected):
    if policy.data['profile']=='production' and os.geteuid()!=0: raise Denied('PRIVILEGED_HELPER_REQUIRED')
    apt,apt_pkg=libraries()
    # APT's system lock is reentrant; keeping it across resolution and commit prevents
    # another package manager from changing the installed state between them.
    with apt_pkg.SystemLock():
        cache,transaction=resolve(policy,name)
        if transaction!=expected: raise Denied('TRANSACTION_CHANGED','Request a fresh package plan.')
        if not cache.commit(allow_unauthenticated=False): raise Denied('PACKAGE_COMMIT_FAILED')
    return {'transaction':transaction,'recovery':'APT transactions are not atomic; inspect dpkg state after interruption. No automatic destructive retry.'}
