"""Linux launcher behavior under fake service commands; never touches the host service."""
import hashlib
import os
from pathlib import Path
import shlex
import subprocess

import pytest

pytestmark=pytest.mark.skipif(os.name!='posix',reason='Bash behavior is exercised on Linux/WSL')
SCRIPT=Path(__file__).resolve().parents[2]/'deploy/rice-reborn.sh'


def shell(code,workdir,input=None):
    return subprocess.run(['bash','-c','source '+shlex.quote(str(SCRIPT))+'\n'+code],cwd=workdir,text=True,capture_output=True,timeout=10,input=input)


def test_launcher_syntax_and_simple_menu_operations(tmp_path):
    result=subprocess.run(['bash','-n',str(SCRIPT)],capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    result=shell('for number in 1 2 3 4; do menu_action "$number"; done',tmp_path)
    assert result.stdout.splitlines()==['open','update','overview','maintenance']


@pytest.mark.parametrize('installed',[True,False])
def test_open_installs_once_and_only_starts_existing_app(tmp_path,installed):
    result=shell(f'''
require_root() {{ :; }}
app_installed() {{ return {0 if installed else 1}; }}
install_or_clone() {{ echo INSTALL; }}
service_command() {{ echo "SERVICE $1"; }}
open_app
''',tmp_path)
    assert result.returncode==0,result.stderr
    assert ('INSTALL' in result.stdout)==(not installed)
    assert ('SERVICE start' in result.stdout)==installed


def test_menu_navigation_password_and_exit_never_stop_backend(tmp_path):
    result=shell('''
require_root() { :; }
app_installed() { return 1; }
run_menu_action() {
  if [[ "$1" == maintenance ]]; then maintenance_menu
  else printf 'ACTION=%s\\n' "$1"; fi
}
menu
''',tmp_path,input='4\n3\n0\n0\n')
    assert result.returncode==0,result.stderr
    assert 'ACTION=password' in result.stdout and 'ACTION=stop' not in result.stdout
    assert 'Chưa cài đặt' in result.stdout and 'Rice vẫn chạy' in result.stdout


def test_failed_action_reports_failure_and_keeps_menu_available(tmp_path):
    result=shell('''
require_root() { :; }
app_installed() { return 1; }
run_menu_action() { return 77; }
menu
''',tmp_path,input='1\n0\n')
    assert result.returncode==0,result.stderr
    assert 'Chưa hoàn tất.' in result.stdout and 'Hoàn tất.' not in result.stdout


def test_status_before_install_does_not_query_or_change_service(tmp_path):
    result=shell('''
require_root() { :; }
app_installed() { return 1; }
systemctl() { exit 93; }
journalctl() { exit 94; }
quick_status
''',tmp_path)
    assert result.returncode==0 and 'Chưa cài Rice.' in result.stdout


@pytest.mark.parametrize('choice,mode',[('1','ssh'),('2','direct'),('3','https')])
def test_network_menu_changes_only_selected_access_mode(tmp_path,choice,mode):
    result=shell('''
show_access() { :; }
with_stopped() { printf 'ACCESS=%s\\n' "$*"; }
network_menu
''',tmp_path,input=choice+'\n')
    assert result.returncode==0,result.stderr
    assert f'ACCESS=access-set --mode {mode} --allow-ips' in result.stdout


def test_readonly_check_never_starts_service_or_installs(tmp_path):
    result=shell("""
require_root() { :; }
runtime() { printf 'runtime %s\\n' "$*"; }
apt-get() { exit 91; }
dnf() { exit 92; }
systemctl() { exit 93; }
timedatectl() { printf 'yes\\n'; }
check_environment
""",tmp_path)
    assert result.returncode==0,result.stderr
    assert 'maintenance check' in result.stdout and 'pip check' in result.stdout


def make_release(app,name):
    path=app/'venvs'/name
    (path/'bin').mkdir(parents=True)
    executable=path/'bin/python'
    executable.write_text('#!/bin/sh\nexit 0\n')
    executable.chmod(0o755)
    return path


@pytest.mark.parametrize('failure',[None,'risk','backup','daemon-reload','enable','restart','health','interrupt','control'])
def test_activation_recovers_previous_release_and_service_state(tmp_path,failure):
    app=tmp_path/'app'; app.mkdir()
    old=app/'.venv'; (old/'bin').mkdir(parents=True)
    (old/'bin/python').write_text('OLD'); (old/'bin/python').chmod(0o755)
    candidate=make_release(app,'candidate')
    if failure=='backup': (candidate/'bin/python').write_text('#!/bin/sh\nexit 1\n')
    (app/'data/v1').mkdir(parents=True); sentinel=app/'data/v1/financial-sentinel'
    sentinel.write_text('KEEP')
    unit=tmp_path/'rice-reborn.service'; unit.write_text('OLD UNIT')
    control=tmp_path/'rice-rebornctl'; control.write_text('OLD CONTROL')
    source=app/'.source-path'; source.write_text('OLD SOURCE')
    staged_control=candidate/'control'; staged_control.write_text('NEW CONTROL')
    staged_source=candidate/'source'; staged_source.write_text('NEW SOURCE')
    calls=tmp_path/'calls'
    code=f'''
APP_DIR={shlex.quote(str(app))}
UNIT_PATH={shlex.quote(str(unit))}
CONTROL_PATH={shlex.quote(str(control))}
SOURCE_RECORD={shlex.quote(str(source))}
candidate_path={shlex.quote(str(candidate))}
failure={shlex.quote(failure or '')}
active=1
service_active() {{ ((active)); }}
systemctl() {{
  printf '%s\\n' "$*" >> {shlex.quote(str(calls))}
  if [[ "$1" == is-enabled ]]; then echo disabled; return 1; fi
  if [[ "$1" == "$failure" && ! -e failed ]]; then touch failed; return 1; fi
  if [[ "$failure" == interrupt && "$1" == restart ]]; then kill -s TERM "$BASHPID"; fi
  case "$1" in
    stop) active=0 ;;
    start|restart) active=1 ;;
  esac
}}
wait_healthy() {{ [[ "$failure" != health || "$(realpath "$APP_DIR/.venv")" != "$candidate_path" ]]; }}
runuser() {{ [[ "$failure" != risk ]]; }}
install() {{
  if [[ "$failure" == control && "$*" == *"$candidate_path/control"* ]]; then return 1; fi
  command install "$@"
}}
render_unit > "$candidate_path/unit"
if activate_environment "$candidate_path" "$candidate_path/unit" "$candidate_path/control" "$candidate_path/source" "$candidate_path/bin/python"; then
  echo RESULT=OK
else
  echo RESULT=FAILED
fi
'''
    result=shell(code,tmp_path)
    assert result.returncode==0,result.stderr
    assert sentinel.read_text()=='KEEP'
    if not failure:
        assert (app/'.venv').resolve()==candidate
        assert 'ProtectSystem=strict' in unit.read_text()
        assert f'ReadWritePaths={app}/data' in unit.read_text()
        assert f'EnvironmentFile=-{app}/.venv/release.env' in unit.read_text()
        assert control.read_text()=='NEW CONTROL' and source.read_text()=='NEW SOURCE'
        assert 'RESULT=OK' in result.stdout
    else:
        assert ((app/'.venv')/'bin/python').read_text()=='OLD'
        assert unit.read_text()=='OLD UNIT'
        assert control.read_text()=='OLD CONTROL' and source.read_text()=='OLD SOURCE'
        assert 'RESULT=FAILED' in result.stdout and '[ROLLBACK]' in result.stderr
        assert 'start rice-reborn.service' in calls.read_text().splitlines()
    assert calls.read_text().splitlines()[1]=='stop rice-reborn.service'


def test_operator_rollback_uses_retained_release_without_restoring_data(tmp_path):
    app=tmp_path/'app'; app.mkdir()
    previous=make_release(app,'previous')
    candidate=make_release(app,'candidate')
    (app/'.venv').symlink_to(previous,target_is_directory=True)
    unit=tmp_path/'rice-reborn.service'; unit.write_text('PREVIOUS UNIT')
    control=tmp_path/'rice-rebornctl'; control.write_text('PREVIOUS CONTROL')
    source=app/'.source-path'; source.write_text('PREVIOUS SOURCE')
    (candidate/'unit').write_text('CANDIDATE UNIT')
    (candidate/'control').write_text('CANDIDATE CONTROL')
    (candidate/'source').write_text('CANDIDATE SOURCE')
    data=app/'data/v1'; data.mkdir(parents=True)
    (data/'ledger').write_text('KEEP')
    result=shell(f'''
APP_DIR={shlex.quote(str(app))}
UNIT_PATH={shlex.quote(str(unit))}
CONTROL_PATH={shlex.quote(str(control))}
SOURCE_RECORD={shlex.quote(str(source))}
candidate_path={shlex.quote(str(candidate))}
service_active() {{ return 0; }}
systemctl() {{ :; }}
wait_healthy() {{ :; }}
runuser() {{ :; }}
activate_environment "$candidate_path" "$candidate_path/unit" "$candidate_path/control" "$candidate_path/source"
rollback_app
''',tmp_path)
    assert result.returncode==0,result.stderr
    assert (app/'.venv').resolve()==previous
    assert unit.read_text()=='PREVIOUS UNIT'
    assert control.read_text()=='PREVIOUS CONTROL' and source.read_text()=='PREVIOUS SOURCE'
    assert (data/'ledger').read_text()=='KEEP'


def test_deploy_lock_rejects_other_process_but_passes_to_installer(tmp_path):
    result=shell(f'''
APP_DIR={shlex.quote(str(tmp_path))}
require_root() {{ :; }}
exec {{other_fd}}>> "$APP_DIR/.deploy.lock"
flock -n "$other_fd"
if with_deploy_lock echo SHOULD_NOT_RUN; then exit 91; fi
exec {{other_fd}}>&-
child='source "$1"; APP_DIR="$2"; require_root() {{ :; }}; with_deploy_lock echo CHILD_RAN'
with_deploy_lock bash -c "$child" bash {shlex.quote(str(SCRIPT))} "$APP_DIR"
''',tmp_path)
    assert result.returncode==0,result.stderr
    assert result.stdout.strip()=='CHILD_RAN'


@pytest.mark.parametrize('problem',[None,'hash','name','symlink','wheel-count'])
def test_release_bundle_requires_exact_verified_payload(tmp_path,problem):
    artifact=tmp_path/'artifacts'; artifact.mkdir()
    staged=tmp_path/'staged'; staged.mkdir()
    wheel='rice_reborn-1.0.0-py3-none-any.whl'
    payload={'BUILD_SHA':b'f'*40+b'\n','requirements.lock':b'wat==2\n',wheel:b'wheel-data'}
    for name,content in payload.items(): (artifact/name).write_bytes(content)
    checksums=''.join(f'{hashlib.sha256(content).hexdigest()}  {name}\n' for name,content in payload.items())
    if problem=='hash': (artifact/wheel).write_bytes(b'tampered')
    if problem=='name': checksums=checksums.replace('requirements.lock','../requirements.lock')
    if problem=='symlink':
        (artifact/wheel).rename(tmp_path/wheel)
        (artifact/wheel).symlink_to(tmp_path/wheel)
    if problem=='wheel-count': (artifact/'rice_reborn-2.0.0-py3-none-any.whl').touch()
    (artifact/'SHA256SUMS').write_text(checksums)
    result=shell(f'stage_release_bundle {shlex.quote(str(artifact))} {shlex.quote(str(staged))}',tmp_path)
    if problem is None:
        assert result.returncode==0,result.stderr
        assert Path(result.stdout.strip()).read_bytes()==payload[wheel]
    else:
        assert result.returncode!=0


def test_candidate_outside_app_rejected_before_service_stop(tmp_path):
    outside=make_release(tmp_path/'outside','candidate')
    result=shell(f'''
APP_DIR={shlex.quote(str(tmp_path/'app'))}
service_active() {{ echo SHOULD_NOT_RUN; return 0; }}
if activate_environment {shlex.quote(str(outside))}; then exit 99; fi
''',tmp_path)
    assert result.returncode==0 and 'SHOULD_NOT_RUN' not in result.stdout


def test_dirty_checkout_never_pulls_or_installs(tmp_path):
    result=shell("""
require_root() { :; }
resolve_source() { pwd; }
ensure_git() { :; }
git() {
  case "$*" in
    *rev-parse*) pwd ;;
    *status*) printf ' M changed.py\\n' ;;
    *pull*) echo SHOULD_NOT_PULL; exit 95 ;;
  esac
}
if update_app; then exit 99; fi
""",tmp_path)
    assert result.returncode==0,result.stderr
    assert 'SHOULD_NOT_PULL' not in result.stdout

def test_zip_clone_failure_keeps_current_source_and_service(tmp_path):
    app=tmp_path/'app'; app.mkdir()
    sentinel=app/'keep'; sentinel.write_text('KEEP')
    result=shell(f'''
APP_DIR={shlex.quote(str(app))}
require_root() {{ :; }}
resolve_source() {{ pwd; }}
ensure_git() {{ :; }}
systemctl() {{ exit 94; }}
git() {{ case "$*" in *rev-parse*) return 1 ;; clone*) return 77 ;; esac; }}
update_app
''',tmp_path,input='https://example.invalid/source.git\n')
    assert result.returncode==77 and sentinel.read_text()=='KEEP'

def test_repository_url_does_not_accept_embedded_credentials(tmp_path):
    result=shell('read_repo_url',tmp_path,input='https://name:secret@example.invalid/repo.git\n')
    assert result.returncode!=0 and 'secret' not in result.stdout
