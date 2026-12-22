#!/usr/bin/env python3
"""Scan release-owned text without printing credentials or installed vendor examples."""
import argparse
import collections
import json
import os
from pathlib import Path
import re
import subprocess

GENERATED={'.git','.superpowers','node_modules','.venv','.next','standalone','output','__pycache__','.pytest_cache'}
LOCAL_ENV={'.env','.env.local','.env.development.local','.env.production.local','.env.test.local'}
# A key starts a token, so words that merely contain the prefix (task-notification) are not keys.
PATTERNS=[('api_key',re.compile(r'(?<![A-Za-z0-9])(?:sk-|gsk_)[A-Za-z0-9]{12,}')),
    ('cloud_key',re.compile(r'AKIA[0-9A-Z]{16}')),
    ('private_key',re.compile(r'BEGIN (?:RSA|OPENSSH|EC) PRIVATE KEY')),
    ('personal_name',re.compile('\u5218\u4e2d\u6d0b')),
    # Vendor-prefixed keys that carry hyphens or underscores after the prefix (the plain sk- rule above stops at the first hyphen,
    # so sk-ant-api03-... and sk-or-v1-... slipped through), and other common token shapes.
    ('api_key_vendor',re.compile(r'(?<![A-Za-z0-9])sk-(?:ant|or|proj|svcacct)-[A-Za-z0-9_-]{16,}')),
    ('github_token',re.compile(r'(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})')),
    ('slack_token',re.compile(r'(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{10,}')),
    ('google_key',re.compile(r'(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35}')),
    ('aliyun_key',re.compile(r'(?<![A-Za-z0-9])LTAI[A-Za-z0-9]{12,}'))]
# The maintainer's own personal-data patterns, kept in the same local file release-parity.py reads (never committed), apply here too.
def _local_personal_patterns():
    path=Path(os.environ.get('EP_RELEASE_PARITY_CONFIG') or Path.home()/'.evolving-profile'/'config'/'release-parity.json')
    try:
        values=json.loads(path.read_text(encoding='utf-8')).get('personal_patterns') or []
    except (OSError,ValueError,AttributeError):
        return []
    out=[]
    for value in values:
        # Only identity-shaped patterns: e-mail/host fragments, home paths and long lowercase names. The parity file also lists
        # place names and product ids that exist only to recognise sanitised lines; they are legitimate in test data.
        if not ('@' in value or '/Users' in value or re.fullmatch(r'[a-z]{8,}',value)):continue
        try:out.append(('local_personal_pattern',re.compile(value)))
        except re.error:continue
    return out
def _private_names():
    """Names of the owner's family and contacts, one per line in <state root>/config/private-names.txt. Kept off the
    repository: a hard-coded list would itself publish them."""
    root=Path(os.environ.get('EVOLVING_PROFILE_STATE_ROOT') or Path.home()/'.evolving-profile')
    try:
        lines=(root/'config'/'private-names.txt').read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    return [('private_name',re.compile(re.escape(n.strip()))) for n in lines if len(n.strip())>=2 and not n.startswith('#')]


PATTERNS+=_private_names()
# Private project directory names: a path into the maintainer's private working directory must never ship
# (use an environment variable or a required argument instead). The built-in name is written in two halves so this
# file does not flag itself; EP_SCAN_PRIVATE_DIRS adds more names (comma separated).
_PRIVATE_DIRS=['EP'+' Memory']
_PRIVATE_DIRS+=[n.strip() for n in os.environ.get('EP_SCAN_PRIVATE_DIRS','').split(',') if n.strip()]
for _name in _PRIVATE_DIRS:
    # "Projects/<name>", "Projects", "<name>" (path pieces in code), or "<name>/" followed by a path
    PATTERNS.append(('private_project_dir',re.compile(r'Projects["\'\s,/\\]*'+re.escape(_name)+'|'+re.escape(_name)+r'["\']?\s*[,/\\]\s*["\']?(?:backups|tools|log|briefs|logs)\b')))
# Operator-specific bank names are never stored in the repository. The bank to look for is
# EP_SCAN_PERSONAL_BANK when set; otherwise it is read the same way the host adapter resolves it
# (EVOLVING_PROFILE_BANK_ID, then <state root>/guidance-v1/guidance-v1.json bank_id). When neither
# is available the result says personal_bank_check=not_checked and release-check reports a warning.
# Whatever the local configuration, bank ids shaped like "<name>-memory[-...]-YYYYMMDD" are flagged.
PATTERNS.append(('bank_id_pattern',re.compile(r'(?<![A-Za-z0-9])[a-z]{4,}-memory(?:-[a-z0-9]+)*-20[0-9]{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])(?![0-9])')))


def _local_bank_id():
    lib=Path(__file__).resolve().parents[1]/'host-adapter'
    if not (lib/'lib'/'exhaustive_query.py').is_file():return ''
    import sys
    if str(lib) not in sys.path:sys.path.insert(0,str(lib))
    try:
        from lib.exhaustive_query import resolve_bank_id
        return resolve_bank_id(required=False)
    except Exception:
        return ''


PERSONAL_BANK=os.environ.get('EP_SCAN_PERSONAL_BANK') or _local_bank_id()
PERSONAL_BANK_SOURCE='env' if os.environ.get('EP_SCAN_PERSONAL_BANK') else ('state_root' if PERSONAL_BANK else None)
if PERSONAL_BANK:
    PATTERNS.append(('personal_bank',re.compile(re.escape(PERSONAL_BANK))))
    # The owner segment in front of "-memory" (a personal name in practice) must not ship either,
    # e.g. as a prefix of mental-model ids.
    _owner=re.match(r'([a-z]{5,})-memory',PERSONAL_BANK)
    if _owner:
        PATTERNS.append(('personal_bank_owner',re.compile(r'(?<![A-Za-z])'+re.escape(_owner.group(1))+r'(?![A-Za-z])',re.I)))
if len(Path.home().parts)>1:
    PATTERNS.append(('local_home_path',re.compile(re.escape(str(Path.home())))))

TOKEN_KINDS={'api_key_vendor','github_token','slack_token','google_key','aliyun_key'}
PATTERNS+=_local_personal_patterns()


def display_path(path):
    value=str(path)
    for _,pattern in PATTERNS:value=pattern.sub('[redacted]',value)
    return value


def generated(part):
    return part in GENERATED or part.startswith('node_modules.')


def scan(root):
    findings=[];scanned=0;local_env=[];skipped=collections.Counter();TEXTLIKE={'.py','.md','.json','.jsonl','.ts','.tsx','.js','.mjs','.cjs','.zsh','.sh','.plist','.yml','.yaml','.toml','.txt','.env','.example','.sql','.css','.html','.cfg','.ini'}
    git=subprocess.run(['git','-C',str(root),'rev-parse','--show-toplevel'],capture_output=True,text=True)
    tracked=set()
    if git.returncode==0 and Path(git.stdout.strip()).resolve()==root:
        listing=subprocess.run(['git','-C',str(root),'ls-files','-z'],capture_output=True,check=True)
        tracked={Path(p.decode()) for p in listing.stdout.split(b'\0') if p}
        for rel in tracked:
            if rel.name in LOCAL_ENV:findings.append({'path':display_path(rel),'reason':'tracked_local_environment'})
            elif any(generated(part) for part in rel.parts):findings.append({'path':display_path(rel),'reason':'tracked_runtime_artifact'})
    for directory,dirs,names in os.walk(root,followlinks=False):
        source_dirs=[]
        for name in dirs:
            if generated(name):continue
            p=Path(directory)/name
            if p.is_symlink():
                findings.append({'path':display_path(p.relative_to(root)),'reason':'unverified_source_symlink'})
            else:source_dirs.append(name)
        dirs[:]=source_dirs
        for name in names:
            p=Path(directory)/name;rel=p.relative_to(root)
            if generated(name):continue
            if name in LOCAL_ENV and rel not in tracked:
                local_env.append(display_path(rel));continue
            if p.is_symlink():
                findings.append({'path':display_path(rel),'reason':'unverified_source_symlink'});continue
            try:
                if p.stat().st_size>32*1024*1024:
                    findings.append({'path':display_path(rel),'reason':'source_scan_size_limit'});continue
                raw=p.read_bytes()
                textlike=p.suffix.lower() in TEXTLIKE
                if b'\0' in raw:
                    if not textlike:skipped['binary']+=1;continue
                    raw=raw.replace(b'\0',b' ');skipped['text_with_nul_scanned_anyway']+=1
                try:text=raw.decode('utf-8')
                except UnicodeDecodeError:
                    # Binary assets need separate visual checks, but a source/config file that is not UTF-8 is not an asset: scan it lossy.
                    if not textlike:skipped['not_utf8']+=1;continue
                    text=raw.decode('utf-8','replace');skipped['text_not_utf8_scanned_anyway']+=1
            except UnicodeDecodeError:
                continue
            except OSError:
                findings.append({'path':display_path(rel),'reason':'source_unreadable'});continue
            scanned+=1
            for number,line in enumerate(text.splitlines(),1):
                for kind,pattern in PATTERNS:
                    hit=pattern.search(line)
                    # A vendor-shaped token with a run of one repeated character (AAAABBBB...) is a documentation or test placeholder.
                    if hit and kind in TOKEN_KINDS and re.search(r'(.)\1{3}',hit.group(0)):continue
                    if hit:findings.append({'path':display_path(rel),'line':number,'reason':kind})
    return {'status':'failed' if findings else 'passed','scanned_text_files':scanned,
        'personal_bank_check':'checked' if PERSONAL_BANK else 'not_checked','personal_bank_source':PERSONAL_BANK_SOURCE,
        'excluded_local_environment':local_env,'unscanned_or_lossy_files':dict(skipped),'findings':findings,
        'boundary':'release text source only; local env/dependencies/builds excluded; binary files (see unscanned_or_lossy_files) and git history/commit metadata are not scanned; not a dependency vulnerability audit'}


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--root',type=Path,required=True)
    value=scan(parser.parse_args().root.resolve());print(json.dumps(value,ensure_ascii=False))
    if not PERSONAL_BANK:
        print('未检查个人库编号：没有 EP_SCAN_PERSONAL_BANK，也读不到 EVOLVING_PROFILE_BANK_ID 或状态目录 guidance-v1.json 的 bank_id')
    print('secret and personal-data scan passed' if value['status']=='passed' else 'secret or personal-data scan failed')
    return 0 if value['status']=='passed' else 1


if __name__=='__main__':raise SystemExit(main())
