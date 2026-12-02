"""Direct typed Git operations, supporting authorized linked worktrees."""
import os
from pathlib import Path
import re
import subprocess
from .core import Denied, run_fixed as _run_fixed

def run_fixed(argv, timeout, cap):
    return _run_fixed(argv,timeout,cap,allowed={"/usr/bin/git"})

class Git:
    def __init__(self, policy, files, jobs): self.policy,self.files,self.jobs=policy,files,jobs

    def run(self, root, operation, ref='HEAD', path=None, limit=20, staged=False, cwd='.', paths=None, message=None, branch=None):
        directory=self.policy.target(root,cwd)
        gitdir=directory/'.git'
        self.policy.target(root,str(gitdir))
        if gitdir.is_file():
            pointer=gitdir.read_text().strip()
            if not pointer.startswith('gitdir: '): raise Denied('GIT_METADATA_INVALID')
            target=(directory/pointer[8:]).resolve(); self.policy.target(root,str(target))
            common=target/'commondir'
            if common.exists(): self.policy.target(root,str((target/common.read_text().strip()).resolve()))
        elif not gitdir.is_dir(): raise Denied('GIT_ROOT_REQUIRED','Select the repository/worktree top level using cwd.')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./~^@{}-]{0,199}',ref): raise Denied('INVALID_REF')
        if path: self.policy.target(root,str(directory/path))
        base=['/usr/bin/git','-C',str(directory),'-c','core.hooksPath=/dev/null','-c','core.fsmonitor=false',
              '-c','diff.external=','-c','core.pager=cat','-c','protocol.allow=never','-c','commit.gpgsign=false',
              '-c','core.untrackedCache=false','-c','submodule.recurse=false']
        if operation=='status': args=['status','--porcelain=v1','--branch','--untracked-files=normal','--ignore-submodules=all']
        elif operation=='diff': args=['diff','--no-ext-diff','--no-textconv','--ignore-submodules=all']+(['--cached'] if staged else [])
        elif operation=='log': args=['log','--no-show-signature','--format=%H%x09%an%x09%ad%x09%s','--date=iso-strict','-n',str(limit),ref]
        elif operation=='show': args=['show','--no-show-signature','--no-ext-diff','--no-textconv','--ignore-submodules=all','--format=fuller',ref]
        elif operation=='branches': args=['branch','--no-color','--list']
        elif operation in ('stage','commit','create_branch'):
            self.policy.writable(root)
            if operation=='stage':
                if not paths: raise Denied('INVALID_ARGUMENT','Provide explicit relative file paths to stage.')
                for item in paths:
                    self.policy.target(root,str(directory/item),write=True)
                    if not (directory/item).is_file() and (directory/item).exists(): raise Denied('FILE_REQUIRED','Stage explicit files, not entire directories.')
                # Git add can execute clean filters from attributes. Detect configured filters.
                probe=run_fixed(base+['config','--get-regexp',r'^filter\..*\.(clean|process)$'],5,4096)
                attributes=run_fixed(base+['--literal-pathspecs','check-attr','-z','filter','--',*paths],5,12000)
                filters=attributes['stdout'].split('\0')[2::3]
                if probe['stdout'] and any(value not in ('unspecified','unset','') for value in filters):
                    raise Denied('USER_ACTION_REQUIRED','Selected files use clean/process filters that execute code. Stage through an explicitly authorized native task or host Git client.')
                args=['--literal-pathspecs','add','--',*paths]
            elif operation=='commit':
                if not message: raise Denied('INVALID_ARGUMENT','Provide a commit message; this commits the existing index.')
                args=['commit','--no-gpg-sign','-m',message]
            else:
                if not branch or branch.startswith('-'): raise Denied('INVALID_ARGUMENT','Provide a new branch name.')
                check=run_fixed(base+['check-ref-format','--branch',branch],5,4096)
                if check['exit_code']!=0: raise Denied('INVALID_REF')
                args=['branch',branch,ref]
        else: raise Denied('USER_ACTION_REQUIRED','Reset, force checkout, publication and hooks require a separately authorized workflow.')
        if operation in ('status','diff','log','show'):
            args+=['--', ':(literal)'+path if path else '.']
            for pattern in self.policy.exclusions:
                args += [':(exclude,glob)'+pattern,':(exclude,glob)**/'+pattern,
                         ':(exclude,glob)'+pattern+'/**',':(exclude,glob)**/'+pattern+'/**']
        result=run_fixed(base+args,20,24000)
        return {'operation':operation,'cwd':str(directory),'hooks':'disabled','publishes':False,**result}
