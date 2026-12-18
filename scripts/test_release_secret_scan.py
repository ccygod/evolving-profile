"""Release-source scan boundaries; fixtures never contain real credentials."""
from pathlib import Path
import shutil
import subprocess

ROOT=Path(__file__).resolve().parents[1]


def setup(tmp_path):
    root=tmp_path/'package';(root/'scripts').mkdir(parents=True)
    for name in ('check-no-secrets.sh','scan-release-secrets.py'):
        if (ROOT/'scripts'/name).exists():shutil.copy2(ROOT/'scripts'/name,root/'scripts'/name)
    (root/'README.md').write_text('# Test source\n')
    (root/'.env.example').write_text('EP_BANK_ID=personal-memory\n')
    return root


def scan(root):
    return subprocess.run(['bash',str(root/'scripts/check-no-secrets.sh')],cwd=root,text=True,capture_output=True,timeout=15)


def test_installed_dependency_example_does_not_break_repeat_install(tmp_path):
    root=setup(tmp_path);p=root/'api/.venv/lib/vendor';p.mkdir(parents=True)
    (p/'example.txt').write_text('example '+ 'AKIA'+'A'*16)
    result=scan(root)
    assert result.returncode==0,result.stdout+result.stderr


def test_untracked_local_env_is_not_release_source_but_template_is_scanned(tmp_path):
    root=setup(tmp_path);key='sk-'+'a'*32
    (root/'.env').write_text('LOCAL_KEY='+key)
    assert scan(root).returncode==0
    (root/'.env.example').write_text('EXAMPLE_KEY='+key)
    result=scan(root)
    assert result.returncode!=0 and key not in result.stdout+result.stderr


def test_real_source_secret_is_rejected_without_echoing_its_value(tmp_path):
    root=setup(tmp_path);key='sk-'+'b'*32
    (root/'config.py').write_text('key='+key)
    result=scan(root)
    assert result.returncode!=0
    assert 'config.py' in result.stdout+result.stderr
    assert key not in result.stdout+result.stderr


def test_tracked_local_environment_cannot_be_hidden_by_local_env_exclusion(tmp_path):
    root=setup(tmp_path)
    subprocess.run(['git','init','-q'],cwd=root,check=True)
    (root/'.env').write_text('EP_BANK_ID=test-only\n')
    subprocess.run(['git','add','.env'],cwd=root,check=True)
    result=scan(root)
    assert result.returncode!=0 and 'tracked_local_environment' in result.stdout+result.stderr


def test_directory_source_symlinks_are_rejected_without_following_private_target(tmp_path):
    root=setup(tmp_path);outside=tmp_path/'outside';outside.mkdir()
    (outside/'config.py').write_text('synthetic='+ 'sk-'+'z'*32)
    (root/'source-linked-dir').symlink_to(outside,target_is_directory=True)
    for tracked in (False,True):
        if tracked:
            subprocess.run(['git','init','-q'],cwd=root,check=True)
            subprocess.run(['git','add','source-linked-dir'],cwd=root,check=True)
        result=scan(root)
        assert result.returncode!=0 and 'unverified_source_symlink' in result.stdout


def test_tracked_prefixed_vendor_directory_cannot_bypass_release_payload_guard(tmp_path):
    root=setup(tmp_path);subprocess.run(['git','init','-q'],cwd=root,check=True)
    p=root/'node_modules.custom';p.mkdir();(p/'source.py').write_text('synthetic='+ 'sk-'+'y'*32)
    subprocess.run(['git','add','node_modules.custom/source.py'],cwd=root,check=True)
    result=scan(root)
    assert result.returncode!=0 and 'tracked_runtime_artifact' in result.stdout


def test_author_home_path_cannot_ship_in_release_source(tmp_path):
    root=setup(tmp_path);private_home=str(Path.home())
    (root/'config.py').write_text('author_path='+repr(private_home+'/Documents/private-project'))
    result=scan(root)
    assert result.returncode!=0 and 'local_home_path' in result.stdout
    assert private_home not in result.stdout+result.stderr


def test_worktree_metadata_pointer_is_not_release_text_source(tmp_path):
    root=setup(tmp_path)
    (root/'.git').write_text('gitdir: '+str(Path.home()/'private-fixture-gitdir'))
    assert scan(root).returncode==0


def test_untracked_task_workspace_is_excluded_but_tracked_task_files_are_rejected(tmp_path):
    root=setup(tmp_path);folder=root/'.superpowers';folder.mkdir()
    (folder/'private-ledger.md').write_text(str(Path.home()/'private-audit'))
    assert scan(root).returncode==0
    subprocess.run(['git','init','-q'],cwd=root,check=True)
    subprocess.run(['git','add','-f','.superpowers/private-ledger.md'],cwd=root,check=True)
    result=scan(root)
    assert result.returncode!=0 and 'tracked_runtime_artifact' in result.stdout


def test_words_containing_sk_dash_are_not_keys_but_quoted_keys_still_are(tmp_path):
    root=setup(tmp_path)
    (root/'notice.py').write_text("event='<task-notification><task-id>b1</task-id></task-notification>'\n")
    assert scan(root).returncode==0
    key='sk-'+'c'*32
    (root/'config.py').write_text('key="'+key+'"')
    result=scan(root)
    assert result.returncode!=0 and 'config.py' in result.stdout+result.stderr and key not in result.stdout+result.stderr


def test_private_project_directory_names_are_rejected_but_product_names_are_not(tmp_path):
    name='EP'+' Memory'
    root=setup(tmp_path)
    (root/'ok.py').write_text('DEFAULT_DB="evolving_profile"\nLABEL="'+name+'"\n')   # 产品默认库名与展示名不是私有目录
    assert scan(root).returncode==0
    (root/'a.py').write_text('P = Path.home() / "Projects" / "'+name+'" / "backups"\n')
    (root/'b.md').write_text('python3 "$HOME/Projects/'+name+'/tools/x.py"\n')
    (root/'c.py').write_text('os.path.join(base, "..", "Projects", "'+name+'", "log")\n')
    result=scan(root)
    out=result.stdout+result.stderr
    assert result.returncode!=0
    for f in ('a.py','b.md','c.py'):assert f in out
    assert 'private_project_dir' in out


def test_extra_private_dir_names_come_from_the_environment(tmp_path,monkeypatch):
    root=setup(tmp_path);monkeypatch.setenv('EP_SCAN_PRIVATE_DIRS','Secret'+'Lab, Other')
    (root/'x.py').write_text('p="/home/me/Projects/'+'Secret'+'Lab/data"\n')
    assert scan(root).returncode!=0


# ---- 复审 A1：个人库编号自动从状态目录读取；库编号样式不依赖本机配置也要报 ----

def _scan_py(root, state, extra=None):
    import json, os, sys
    env={k:v for k,v in os.environ.items() if k not in ('EP_SCAN_PERSONAL_BANK','EVOLVING_PROFILE_BANK_ID','EVOLVING_PROFILE_GUIDANCE_CONFIG')}
    env['EVOLVING_PROFILE_STATE_ROOT']=str(state);env.update(extra or {})
    done=subprocess.run([sys.executable,str(root/'scripts/scan-release-secrets.py'),'--root',str(root)],env=env,text=True,capture_output=True,timeout=30)
    return json.loads(done.stdout.splitlines()[0]),done


def _with_resolver(tmp_path):
    root=setup(tmp_path);lib=root/'host-adapter/lib';lib.mkdir(parents=True)
    for name in ('exhaustive_query.py','ep_paths.py','__init__.py'):
        src=ROOT/'host-adapter/lib'/name
        if src.exists():shutil.copy2(src,lib/name)
    return root


def test_personal_bank_is_read_from_state_root_when_not_given(tmp_path):
    import json
    root=_with_resolver(tmp_path);state=tmp_path/'state';(state/'guidance-v1').mkdir(parents=True)
    bank='fictionalowner'+'-memory-core-sample'
    (state/'guidance-v1/guidance-v1.json').write_text(json.dumps({'bank_id':bank}))
    (root/'adapter.py').write_text('BANK = '+repr(bank)+'\n')
    (root/'models.py').write_text('MODEL = "'+'fictionalowner'+'-cognition-learning"\n')
    value,done=_scan_py(root,state)
    assert value['personal_bank_check']=='checked' and value['personal_bank_source']=='state_root'
    reasons={(f['path'],f['reason']) for f in value['findings']}
    assert ('adapter.py','personal_bank') in reasons and ('models.py','personal_bank_owner') in reasons
    assert bank not in done.stdout and 'fictionalowner' not in done.stdout


def test_unconfigured_personal_bank_is_reported_as_not_checked(tmp_path):
    root=_with_resolver(tmp_path);state=tmp_path/'empty-state';state.mkdir()
    value,done=_scan_py(root,state)
    assert value['status']=='passed' and value['personal_bank_check']=='not_checked'
    assert '未检查个人库编号' in done.stdout


def test_bank_id_shape_is_flagged_without_local_configuration(tmp_path):
    root=_with_resolver(tmp_path);state=tmp_path/'empty-state';state.mkdir()
    shaped='zhangsanfeng'+'-memory-core-v2-shadow-'+'2026'+'0811'
    (root/'adapter.py').write_text('BANK = "'+shaped+'"\n')
    (root/'ok.py').write_text('BANK = "personal-memory"\nDOC = "personal-memory_codex-batch-f45492d5abe8176901512734"\n')
    value,done=_scan_py(root,state)
    assert [(f['path'],f['reason']) for f in value['findings']]==[('adapter.py','bank_id_pattern')]
    assert shaped not in done.stdout


def test_hyphenated_vendor_keys_and_other_token_shapes_are_rejected(tmp_path):
    import random
    rng=random.Random(7);alphabet='abcdefghijklmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ0123456789'
    def rand(n):
        out=''
        while len(out)<n:
            ch=rng.choice(alphabet)
            if out[-1:]!=ch:out+=ch   # never a repeated run: placeholders (AAAA...) are deliberately ignored
        return out
    for kind,key in (('anthropic','sk-'+'ant-api03-'+rand(40)),('github','gh'+'p_'+rand(36)),('slack','xo'+'xb-'+rand(24)),('google','AI'+'za'+rand(35))):
        root=setup(tmp_path/kind);(root/'config.py').write_text('key='+key)
        result=scan(root)
        assert result.returncode!=0 and key not in result.stdout+result.stderr,kind


def test_placeholder_vendor_key_with_repeated_characters_is_allowed(tmp_path):
    root=setup(tmp_path);(root/'doc.md').write_text('example: '+'sk-'+'ant-api03-'+'A'*30+'\n')
    assert scan(root).returncode==0


def test_non_utf8_source_file_is_still_scanned_and_reported(tmp_path):
    root=setup(tmp_path);key='sk-'+'c'*32
    (root/'legacy.py').write_bytes(('# \xe9\xe9 '+key).encode('latin-1'))
    result=scan(root)
    assert result.returncode!=0 and key not in result.stdout+result.stderr
