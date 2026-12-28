#!/usr/bin/env python3
"""Unified local CLI for gemini-desktop-mcp: setup, doctor, install, config, resume, and shortcuts."""
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
SKILL_DIR = ROOT / 'skills' / 'gemini-desktop'
RUNTIME_DIR = Path.home() / 'Library' / 'Application Support' / 'GeminiDesktopMCP'
RUNTIME_FILES = ('server.py', 'ledger.py', 'Bridge.swift', 'resume.py', 'client.py')


def _mcp_snippet(use_source=False):
    target = (SKILL_DIR if use_source else RUNTIME_DIR) / 'server.py'
    return {
        'mcpServers': {
            'gemini-desktop-mcp': {
                'command': '/usr/bin/python3',
                'args': ['-I', '-B', str(target)],
                'disabled': False,
            }
        }
    }


def _run_client(client_args):
    return subprocess.run(
        ['/usr/bin/python3', '-I', '-B', str(SKILL_DIR / 'client.py')] + client_args,
        cwd=SKILL_DIR,
    ).returncode


def cmd_config(args):
    print(json.dumps(_mcp_snippet(use_source=args.source), ensure_ascii=False, indent=2))
    return 0


def cmd_install(args):
    os.umask(0o077)
    if args.dry_run:
        print('[dry-run] Target runtime dir:', RUNTIME_DIR)
        for name in RUNTIME_FILES:
            print('[dry-run] Copy {} -> {}'.format(SKILL_DIR / name, RUNTIME_DIR / name))
        print('\nMCP 配置片段（可粘贴到 mcp_config.json）：')
        print(json.dumps(_mcp_snippet(use_source=False), ensure_ascii=False, indent=2))
        return 0

    RUNTIME_DIR.parent.mkdir(parents=True, exist_ok=True)
    RUNTIME_DIR.mkdir(mode=0o700, exist_ok=True)
    if RUNTIME_DIR.is_symlink() or RUNTIME_DIR.stat().st_uid != os.getuid():
        raise SystemExit('Unsafe runtime directory: {}'.format(RUNTIME_DIR))
    os.chmod(RUNTIME_DIR, 0o700)

    for name in RUNTIME_FILES:
        src = SKILL_DIR / name
        dst = RUNTIME_DIR / name
        if dst.is_symlink():
            raise SystemExit('Refusing to overwrite symlink: {}'.format(dst))
        if dst.exists() and src.resolve() == dst.resolve():
            continue
        tmp = RUNTIME_DIR / ('.' + name + '.tmp')
        shutil.copyfile(src, tmp)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)

    print('已同步运行时文件到：{}'.format(RUNTIME_DIR))
    print('已保留原有账本数据（ledger.sqlite3 / ledger.lock 未改动）。')
    print('\nMCP 配置片段（粘贴到 Antigravity / Cursor 等宿主的 mcp_config.json）：')
    print(json.dumps(_mcp_snippet(use_source=False), ensure_ascii=False, indent=2))
    return 0


def cmd_doctor(_args):
    checks = [
        ('macOS', platform.system() == 'Darwin', platform.platform()),
        ('System Python', os.access('/usr/bin/python3', os.X_OK), '/usr/bin/python3'),
        ('Swift Runtime', os.access('/usr/bin/swift', os.X_OK), '/usr/bin/swift'),
        ('Runtime Synced', (RUNTIME_DIR / 'server.py').exists(), str(RUNTIME_DIR)),
    ]

    print('=== gemini-desktop-mcp 环境自检 ===')
    for label, ok, detail in checks:
        print('[{}] {}: {}'.format('OK' if ok else 'WARN', label, detail))

    print('\n=== 实时连通性与预算（只读，不发消息）===')
    proc = subprocess.run(
        ['/usr/bin/python3', '-I', '-B', str(SKILL_DIR / 'client.py'), 'doctor', '--pretty'],
        cwd=SKILL_DIR,
        capture_output=True,
        text=True,
    )
    if proc.stdout.strip():
        print(proc.stdout.strip())
        try:
            data = json.loads(proc.stdout)
            health = data.get('health', {})
            budget = data.get('budget', {})
            if data.get('ready_to_send'):
                print('\n状态正常：现在可以直接发送任务。')
            else:
                notes = []
                if not health.get('ax'):
                    notes.append('请在系统设置 → 隐私与安全性 → 辅助功能中为宿主开启权限')
                if not health.get('running'):
                    notes.append('请打开并登录官方 Gemini Mac App')
                if health.get('reason') == 'unsafe_composer':
                    notes.append('请清空 Gemini 输入框里的未发送草稿或附件')
                if budget.get('blocked'):
                    notes.append('当前处于熔断暂停（{}），处理完界面后请运行 python3 manage.py resume 输入 RESUME 解除'.format(budget.get('block_reason')))
                elif budget.get('retry_after_seconds'):
                    notes.append('当前处于冷却或窗口限流，请等待 {} 秒'.format(budget.get('retry_after_seconds')))
                if notes:
                    print('\n下一步建议：' + '；'.join(notes) + '。')
        except ValueError:
            pass
    if proc.stderr.strip():
        print(proc.stderr.strip(), file=sys.stderr)
    return proc.returncode


def cmd_setup(args):
    rc = cmd_install(args)
    if rc != 0:
        return rc
    print('')
    return cmd_doctor(args)


def cmd_resume(_args):
    os.execv('/usr/bin/python3', ['/usr/bin/python3', '-I', '-B', str(SKILL_DIR / 'resume.py')])


def cmd_ask(args):
    cli = ['gemini_ask', '--send', '--pretty']
    if args.task_id:
        cli += ['--task-id', args.task_id]
    if args.request_id:
        cli += ['--request-id', args.request_id]
    if args.file:
        cli += ['--prompt-file', args.file]
    else:
        cli += ['--prompt', args.prompt]
    return _run_client(cli)


def cmd_continue(args):
    cli = ['gemini_continue', '--send', '--pretty', '--task-id', args.task_id]
    if args.request_id:
        cli += ['--request-id', args.request_id]
    if args.file:
        cli += ['--prompt-file', args.file]
    else:
        cli += ['--prompt', args.prompt]
    return _run_client(cli)


def cmd_status(args):
    return _run_client(['gemini_status', '--task-id', args.task_id, '--pretty'])


def cmd_result(args):
    return _run_client(['gemini_result', '--task-id', args.task_id, '--pretty'])


def main():
    parser = argparse.ArgumentParser(description='gemini-desktop-mcp unified management & CLI tool')
    sub = parser.add_subparsers(dest='command', required=True)

    p_setup = sub.add_parser('setup', help='One-step install + print MCP config + run read-only doctor')
    p_setup.add_argument('--dry-run', action='store_true', help='Preview install without writing files')

    sub.add_parser('doctor', help='Run read-only environment, health, and budget checks')

    p_install = sub.add_parser('install', help='Sync runtime scripts to ~/Library/Application Support/GeminiDesktopMCP')
    p_install.add_argument('--dry-run', action='store_true', help='Preview actions without writing files')

    p_config = sub.add_parser('config', help='Print ready-to-paste stdio MCP config JSON')
    p_config.add_argument('--source', action='store_true', help='Point directly at this repo skills/gemini-desktop/server.py')

    sub.add_parser('resume', help='Run interactive local circuit-breaker recovery (resume.py)')

    p_ask = sub.add_parser('ask', help='Shortcut to send one authorized task via gemini_ask')
    p_ask.add_argument('--send', action='store_true', required=True, help='Explicit authorization to send')
    p_ask.add_argument('--task-id', dest='task_id', help='Optional opaque task ID')
    p_ask.add_argument('--request-id', dest='request_id', help='Optional opaque request ID')
    g_ask = p_ask.add_mutually_exclusive_group(required=True)
    g_ask.add_argument('prompt', nargs='?', help='Prompt text to send')
    g_ask.add_argument('--file', help='Read prompt text from UTF-8 file (or - for stdin)')

    p_cont = sub.add_parser('continue', help='Shortcut for one authorized follow-up via gemini_continue')
    p_cont.add_argument('--send', action='store_true', required=True, help='Explicit authorization to send')
    p_cont.add_argument('task_id', help='Original task_id returned by ask')
    p_cont.add_argument('--request-id', dest='request_id', help='Optional opaque request ID')
    g_cont = p_cont.add_mutually_exclusive_group(required=True)
    g_cont.add_argument('prompt', nargs='?', help='Follow-up prompt text')
    g_cont.add_argument('--file', help='Read follow-up prompt from UTF-8 file (or - for stdin)')

    p_status = sub.add_parser('status', help='Read local submission status for a task_id')
    p_status.add_argument('task_id')

    p_result = sub.add_parser('result', help='Read latest reply from the open Gemini window (never sends)')
    p_result.add_argument('task_id')

    args = parser.parse_args()
    handlers = {
        'setup': cmd_setup,
        'doctor': cmd_doctor,
        'install': cmd_install,
        'config': cmd_config,
        'resume': cmd_resume,
        'ask': cmd_ask,
        'continue': cmd_continue,
        'status': cmd_status,
        'result': cmd_result,
    }
    return handlers[args.command](args)


if __name__ == '__main__':
    sys.exit(main())
