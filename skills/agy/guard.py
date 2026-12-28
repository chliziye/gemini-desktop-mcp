"""Single-use subscription-only Antigravity CLI dispatcher. No persisted settings."""
import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

MODELS = {'hydrogen': 'gemini-4-hydrogen', 'helium': 'gemini-helium',
          'neon': 'gemini-4-neon', 'carbon': 'gemini-4-carbon',
          'opus': 'claude-opus-5-5', 'sonnet': 'claude-sonnet-5-5'}
ALIASES = {name+'-'+level: slug+'-'+level for name, slug in MODELS.items()
           for level in ('low', 'medium', 'high', 'xhigh')}
SETTINGS = ['--no-server', '--settings', '{"useG1Credits":false}', '--output-format', 'json']


class Stop(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Stop(reason)


def emit(**data):
    print(json.dumps(data, ensure_ascii=False, allow_nan=False), flush=True)


def number(x):
    return type(x) in (int, float) and math.isfinite(x)


class Client:
    def __init__(self, model):
        self.exe = str(Path.home() / '.local' / 'bin' / 'agy')
        require(os.access(self.exe, os.X_OK), '官方 CLI 不在预期位置；未调用')
        self.model = model
        self.cwd = tempfile.mkdtemp(prefix='agy-once-')
        # Do not inherit provider credentials, billing projects or endpoint overrides.
        self.env = {k: os.environ[k] for k in ('HOME','USER','LOGNAME','TMPDIR','LANG','LC_ALL','__CF_USER_TEXT_ENCODING') if k in os.environ}
        self.env['PATH'] = '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin'
        self.args = SETTINGS + (['--model', model] if model else [])

    def call(self, args, label, timeout=25):
        try:
            p = subprocess.run([self.exe]+args, cwd=self.cwd, env=self.env,
                               stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, encoding='utf-8', timeout=timeout)
        except (OSError, UnicodeError, subprocess.TimeoutExpired):
            raise Stop(label+'未取得有效回执，禁止自动重试') from None
        require(p.returncode == 0, label+'失败，禁止自动重试')
        require(not re.search(r'(?i)unknown (flag|setting)|ignored setting|pay.as.you.go|using (a |your )?(gemini )?api key|fallback to', p.stderr), label+'发现计费或配置异常')
        return p.stdout

    def query(self, name):
        j = json.loads(self.call(self.args+['-p','/'+name], name))
        require(j['status']=='SUCCESS' and j['num_turns']==0 and j['usage']['total_tokens']==0
                and j['command']['name']==name, name+'不是已知的零推理查询')
        return j

    def account(self):
        s = self.call(['login','--status'], '登录检查').strip()
        require(re.fullmatch(r'Signed in as [^\s@]+@(gmail|googlemail)\.com \(Google OAuth\)\.?', s), '无法确认是个人 Google OAuth 登录')
        return s

    def check(self):
        account = self.account()
        cfg = self.query('config')['response']
        for key, expected in [('modelProvider',''), ('useG1Credits','false')]:
            values = [row.split('\t',1)[1].strip() for row in cfg.splitlines() if row.startswith(key+'\t')]
            require(values==[expected], '未确认默认订阅通道或未能关闭额外积分')
        for row in cfg.splitlines():
            k, _, value = row.partition('\t')
            if re.search(r'(?i)gcp|cloudproject|vertex|billing|apikey|gateway|pay.as.you.go', k):
                require(value.strip().lower() in ('','false','null','{}'), '存在其他计费配置，停止')
        listing = self.call(['models'], '模型列表')
        available = {line.split()[0] for line in listing.splitlines() if line.strip()}
        models = sorted(key for key, slug in ALIASES.items() if slug in available)
        require(models and (not self.model or self.model in available), '指定模型不可用，不切换其他模型')
        return account, models

    def credits(self):
        x = self.query('credits')['command']['data']['remaining_credits']
        require(number(x) and x>=0, '无法确认个人 AI Credits 余额')
        return x

    def quotas(self):
        out = {}
        for group in self.query('usage')['command']['data']['groups']:
            for b in group['buckets']:
                key = b['id']
                if key not in ('gemini-5h','gemini-weekly','3p-5h','3p-weekly'):
                    continue
                f = b['remaining_fraction']
                require(key not in out and number(f) and 0<=f<=1, '额度数据无效')
                out[key] = {'remaining_pct': f*100, 'reset': b.get('reset_time'),
                            'disabled': b.get('disabled',False)}
        require('gemini-5h' in out and 'gemini-weekly' in out, '无法确认个人订阅双窗口')
        return out

    def infer(self, task):
        prompt = '仅根据下面的文本直接作答。禁止工具调用、命令、文件访问、联网、委派或付费操作。需要本地改动时仅给出建议或补丁文本。\n任务：'+task
        j = json.loads(self.call(self.args+['--sandbox','--disable-slash-commands',
            '--print-timeout','300s','-p',prompt], '推理', 325))
        require(j['status']=='SUCCESS' and j['num_turns']==1 and j.get('response')
                and not j.get('error') and not j.get('finished_reason'), '推理未完整成功')
        return {'answer':j['response'], 'duration_seconds':j.get('duration_seconds'),
                'tokens':j.get('usage'), 'turns':j['num_turns']}


def changes(before, after):
    result = {}
    for key, b in before.items():
        a = after.get(key)
        if not a or a['disabled'] or b['disabled'] or a['reset']!=b['reset'] or a['remaining_pct']>b['remaining_pct']:
            result[key] = None
        else:
            result[key] = round(b['remaining_pct']-a['remaining_pct'], 8)
    return result


ERRORS = (Stop, ValueError, KeyError, TypeError, AttributeError, OSError)


def reason(exc):
    return str(exc) if isinstance(exc, Stop) else 'CLI 数据结构或运行环境异常，无法核实'


def dispatch(client, operation, task):
    account, models = client.check()
    credits = client.credits()
    before = client.quotas()
    if client.model:
        family = 'gemini' if client.model.startswith('gemini-') else '3p'
        for window in ('5h','weekly'):
            item = before.get(family+'-'+window)
            require(item and item['disabled'] is False and item['remaining_pct']>0, '目标配额不足或不明，停止')
    emit(stage='before', time=datetime.now(timezone.utc).isoformat(), selected=client.model,
         models=models, quota=before, credits=credits, overages=False, route='personal-subscription')
    if operation != 'run':
        return 0
    require(client.account()==account, '登录账号发生变化，停止')
    issues = []
    result = {}
    after, balance = {}, None
    try:
        result = client.infer(task)
    except ERRORS as exc:
        issues.append(reason(exc))
    finally:
        try:
            after = client.quotas()
        except ERRORS as exc:
            issues.append('额度后测：'+reason(exc))
        try:
            balance = client.credits()
        except ERRORS as exc:
            issues.append('积分后测：'+reason(exc))
        try:
            require(client.account()==account, '账号变化')
        except ERRORS:
            after, balance = {}, None
            issues.append('不能确认同一账号，后测不可比')
        if balance is not None and balance!=credits:
            issues.append('积分余额出现变化，请核对账单，暂停后续调用')
        delta = changes(before, after)
        if None in delta.values():
            issues.append('部分额度不可比，请勿推断用量')
        emit(stage='after', time=datetime.now(timezone.utc).isoformat(), quota=after,
             credits=balance, observed_decrease_pp=delta, issues=issues, **result)
    return 2 if issues else 0


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    subs = parser.add_subparsers(dest='operation', required=True)
    subs.add_parser('status')
    for op in ('check','run'):
        cmd = subs.add_parser(op, allow_abbrev=False)
        cmd.add_argument('model',choices=sorted(ALIASES))
        if op=='run':
            cmd.add_argument('--explicit',action='store_true',required=True)
            cmd.add_argument('task')
    opt = parser.parse_args()
    task = getattr(opt,'task','')
    if opt.operation=='run':
        task = sys.stdin.read() if task=='-' else task
        require(task.strip() and '\x00' not in task and len(task.encode())<=96000, '请提供非空、已授权的简短文本')
    return dispatch(Client(ALIASES.get(getattr(opt,'model',None))), opt.operation, task)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except ERRORS as exc:
        emit(stage='blocked', reason=reason(exc))
        sys.exit(2)
