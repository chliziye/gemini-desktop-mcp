"""One local MCP call. Supports JSON on stdin (strict mode) or ergonomic CLI flags."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import subprocess
import sys

BASE = Path(__file__).resolve().parent
SEND = {'gemini_ask', 'gemini_continue'}
READ = {'gemini_health', 'gemini_budget', 'gemini_status', 'gemini_result'}
EXTRA = {'doctor'}


def _auto_id(prefix):
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
    return '{}_{}_{}'.format(prefix, stamp, secrets.token_hex(3))


def _dump(data, pretty):
    if pretty:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(data, ensure_ascii=False))


def _build_args(parser, cmd):
    if cmd.tool in ('gemini_health', 'gemini_budget', 'doctor'):
        return {}
    using_flags = any(x is not None for x in (cmd.task_id, cmd.request_id, cmd.prompt, cmd.prompt_file))
    if not using_flags:
        if sys.stdin.isatty():
            parser.error('Supply a JSON object on stdin, or pass --task-id / --prompt flags')
        args = json.load(sys.stdin.buffer)
        if not isinstance(args, dict):
            parser.error('Expected a JSON object on stdin')
        return args
    if cmd.tool in ('gemini_status', 'gemini_result'):
        if not cmd.task_id:
            parser.error('{} requires --task-id'.format(cmd.tool))
        return {'task_id': cmd.task_id}
    if cmd.prompt is not None and cmd.prompt_file is not None:
        parser.error('Use either --prompt or --prompt-file, not both')
    if cmd.prompt_file is not None:
        if cmd.prompt_file == '-':
            prompt_text = sys.stdin.read()
        else:
            try:
                prompt_text = Path(cmd.prompt_file).read_text(encoding='utf-8')
            except (OSError, UnicodeError) as exc:
                parser.error('Failed to read --prompt-file: {}'.format(exc))
    elif cmd.prompt is not None:
        prompt_text = cmd.prompt
    else:
        parser.error('{} requires --prompt or --prompt-file when using CLI flags'.format(cmd.tool))
    if cmd.tool == 'gemini_continue' and not cmd.task_id:
        parser.error('gemini_continue requires --task-id from the original task')
    return {
        'task_id': cmd.task_id or _auto_id('task'),
        'request_id': cmd.request_id or _auto_id('req'),
        'prompt': prompt_text,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('tool', choices=sorted(READ | SEND | EXTRA))
    parser.add_argument('--send', action='store_true', help='Explicit authorization for one text submission')
    parser.add_argument('--task-id', dest='task_id', help='Opaque task ID (auto-generated for gemini_ask with --prompt)')
    parser.add_argument('--request-id', dest='request_id', help='Opaque request ID (auto-generated when omitted with --prompt)')
    parser.add_argument('--prompt', help='Prompt text to send (alternative to JSON on stdin)')
    parser.add_argument('--prompt-file', dest='prompt_file', help='Read prompt text from UTF-8 file (or - for stdin)')
    parser.add_argument('--pretty', action='store_true', help='Pretty-print JSON output')
    cmd = parser.parse_args()
    if cmd.send != (cmd.tool in SEND):
        parser.error('Only gemini_ask and gemini_continue require --send')
    args = _build_args(parser, cmd)
    with subprocess.Popen(['/usr/bin/python3','-I','-B',str(BASE/'server.py')], cwd=BASE,
                          stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as proc:
        def rpc(method, params, ident=None):
            obj = {'jsonrpc':'2.0','method':method,'params':params}
            if ident is not None:
                obj['id'] = ident
            proc.stdin.write(json.dumps(obj).encode('ascii') + b'\n')
            proc.stdin.flush()
            if ident is None:
                return
            reply = json.loads(proc.stdout.readline())
            if reply.get('id') != ident or 'result' not in reply:
                raise ValueError('unconfirmed')
            return reply['result']
        def call(name, arguments, ident, strict=True):
            response = rpc('tools/call', {'name':name,'arguments':arguments}, ident)
            data = json.loads(response['content'][0]['text'])
            if strict and (response.get('isError') or not data.get('ok')):
                _dump(data, cmd.pretty)
                raise SystemExit(2)
            return data
        version = '2025-06-18'
        init = rpc('initialize',{'protocolVersion':version,'capabilities':{},'clientInfo':{'name':'gemini-desktop-skill','version':'1.2.0'}},1)
        if init['protocolVersion'] != version or init['serverInfo']['name'] != 'gemini-desktop-mcp':
            raise ValueError('unexpected service')
        rpc('notifications/initialized',{})
        if {t['name'] for t in rpc('tools/list',{},2)['tools']} != READ | SEND:
            raise ValueError('unexpected tools')
        if cmd.tool == 'doctor':
            budget = call('gemini_budget', {}, 3, strict=False)
            health = call('gemini_health', {}, 4, strict=False)
            ready_to_send = bool(
                health.get('ok') and health.get('ax') and health.get('running') and health.get('ready')
                and not budget.get('blocked', True)
                and budget.get('retry_after_seconds', 1) == 0
                and budget.get('hourly_remaining', 0) > 0
                and budget.get('daily_remaining', 0) > 0
            )
            _dump({'ok': True, 'ready_to_send': ready_to_send, 'health': health, 'budget': budget}, cmd.pretty)
            return 0 if ready_to_send else 2
        if cmd.send:
            budget = call('gemini_budget',{},3)
            if (budget.get('blocked', True) or budget['retry_after_seconds'] or
                    not budget['hourly_remaining'] or not budget['daily_remaining']):
                _dump({'ok':False,'submitted':False,'budget':budget}, cmd.pretty)
                return 2
            # The server checks the UI while holding the shared lock, before reserving a turn.
        _dump(call(cmd.tool,args,5), cmd.pretty)
        return 0

if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError,ValueError,KeyError,IndexError,TypeError):
        sys.exit('Invalid input or unconfirmed MCP response. Check status; do not resubmit.')
