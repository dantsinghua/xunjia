"""Independent Dify Workflow intent routing with capability-scoped read-only facts.

The workflow never authorizes inquiry sending. Its output only selects a cached
receipt; public answers are rendered from facts produced by this application.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime
import hashlib
import hmac
from html import escape
import json
import logging
import math
import os
from pathlib import Path
import secrets
import stat
import threading
import time
from deploy.dify_config import can_manage, check_target, paired_key, service_url as _url, target_permitted
from .db import sqlite_rows
from .qa_conditions import bond_keyword, broker_matches, parse_conditions
from .qa_quote_selection import CLEARING, requested_clearings, select_quotes
from .upgrade_config_io import atomic_stream, config_write_lock, read_private_json
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo


TOOL_PATH = '/api/agent/tools/qa_market/query'
ACTIONS = {'smalltalk', 'search', 'latest', 'best', 'inquiry'}
ZONE = ZoneInfo('Asia/Shanghai')
CAPABILITY_TTL = 180
# One tool call reads at most this many distinct bonds' quote history, and at
# most two tool calls read market data at once; the rest wait briefly or fail.
MAX_DETAIL_LOOKUPS = 40
_MARKET_READERS = threading.BoundedSemaphore(2)


class WorkflowError(RuntimeError):
    pass


def default_config_path():
    prefix = os.environ.get('XUNJIA_PREFIX', '')
    metadata = Path(__file__).resolve().parents[1] / '.deployment.json'
    if not prefix and metadata.is_file():
        prefix = json.loads(metadata.read_text())['prefix']
    if not prefix:
        state = Path(os.environ.get('XUNJIA_STATE_DIR', ''))
        if state.is_absolute() and state.name == 'state':prefix = str(state.parent)
    path = Path(prefix) if prefix else None
    return path / 'config/qa-workflow.json' if path and path.is_absolute() and path.resolve() == path else None


def _finite(value):
    if value is None or isinstance(value, bool) or value == '':return None
    try:result = float(value)
    except (ValueError, TypeError, OverflowError):return None
    return result if math.isfinite(result) else None


def _text(value):
    return escape(str(value)).replace('|', '\\|').replace('\n', ' ')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):return None


class QAWorkflow:
    def __init__(self, market, *, config_path=None, opener=None, clock=time.time):
        self.market = market
        self.path = Path(config_path) if config_path is not None else default_config_path()
        self.opener = opener or urllib.request.build_opener(_NoRedirect())
        self.clock = clock

    def _load(self):
        base = os.environ.get('XUNJIA_DIFY_URL', '').rstrip('/')
        if base:
            try:base = _url(base, api=True)
            except ValueError:base = ''
        defaults = {'enabled': False, 'base_url': base,
                    'tool_base_url': '', 'app_key': '', 'revision': ''}
        if self.path is None or not self.path.exists():return defaults
        value = read_private_json(self.path, limit=65536, unsafe=WorkflowError('QA_CONFIG_UNSAFE'))
        if not isinstance(value, dict):raise WorkflowError('QA_CONFIG_INVALID')
        result = {**defaults, **value}
        if type(result['enabled']) is not bool or not isinstance(result['app_key'], str):raise WorkflowError('QA_CONFIG_INVALID')
        if result['base_url']:result['base_url'] = _url(result['base_url'], api=True)
        if result['tool_base_url']:result['tool_base_url'] = _url(result['tool_base_url'])
        if result['enabled'] and (not result.get('capability_secret') or not result['app_key']):raise WorkflowError('QA_CONFIG_INVALID')
        return result

    @staticmethod
    def _targets_permitted(config):
        return (target_permitted(config['base_url'],os.environ) and
                target_permitted(config['tool_base_url'],os.environ,api=False))

    def status(self):
        try:config = self._load()
        except (ValueError, OSError, WorkflowError):
            return {'available': self.path is not None, 'enabled': False, 'configured': False,
                    'app_key_set': False, 'base_url': '', 'tool_base_url': '', 'revision': '',
                    'tool_path': TOOL_PATH, 'hint': '工作流配置无法安全读取，请检查配置文件权限。'}
        configured = bool(config['app_key'] and self._targets_permitted(config))
        return {'available': self.path is not None, 'enabled': bool(config['enabled'] and configured),
                'configured': configured, 'app_key_set': bool(config['app_key']),
                'base_url': config['base_url'], 'tool_base_url': config['tool_base_url'],
                'revision': config['revision'], 'tool_path': TOOL_PATH,
                'hint': '工作流已启用；实际连通性以问答执行结果为准。' if config['enabled'] and configured
                        else '智能问答工作流未启用，当前保留原有只读查券和本人会话查询。'}

    def save(self, body, *, actor=None):
        if self.path is None:raise ValueError('未确定受管安装目录，请先配置 XUNJIA_PREFIX')
        if self.path.parent.resolve() != self.path.parent.absolute():raise WorkflowError('QA_CONFIG_UNSAFE')
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with config_write_lock(self.path.parent / '.qa-workflow.lock'):
            if actor is not None and not can_manage(actor, os.environ):
                raise PermissionError('仅配置维护者可以保存工作流')
            return self._save(body, actor=actor)

    def _save(self, body, *, actor=None):
        if not isinstance(body, dict) or set(body) - {'enabled', 'base_url', 'tool_base_url', 'app_key', 'expected_revision'}:
            raise ValueError('工作流配置字段无效')
        old = self._load()
        if body.get('expected_revision') != old['revision']:raise ValueError('工作流配置已变化，请重新读取后保存')
        if type(body.get('enabled')) is not bool:raise ValueError('须明确是否启用工作流')
        base = _url(body.get('base_url', old['base_url']), api=True)
        tool = _url(body.get('tool_base_url', old['tool_base_url']))
        if actor is not None:
            check_target(base,old['base_url'],os.environ)
            check_target(tool,old['tool_base_url'],os.environ,api=False)
        key = paired_key(base,old['base_url'],body.get('app_key',''),old['app_key'])
        if body['enabled'] and not key:raise ValueError('启用前请填写新工作流的 App API Key')
        value = {'enabled': body['enabled'], 'base_url': base, 'tool_base_url': tool, 'app_key': key,
                 'revision': secrets.token_hex(16),
                 'capability_secret': old.get('capability_secret') or secrets.token_hex(32)}
        if self.path.parent.resolve() != self.path.parent.absolute() or self.path.is_symlink():
            raise WorkflowError('QA_CONFIG_UNSAFE')
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with atomic_stream(self.path, prefix='.qa-workflow-', mode=None, stream_mode='w', encoding='utf8', sync_parent=True) as stream:
            json.dump(value, stream, ensure_ascii=False)
        if actor is not None:
            logging.getLogger(__name__).info('QA workflow saved actor=%r target=%r callback=%r revision=%s',actor,base,tool,value['revision'])
        return self.status()

    @contextmanager
    def _db(self):
        if self.path is None:raise WorkflowError('QA_CONFIG_MISSING')
        root = self.path.parent.parent / 'state'
        if root.resolve() != root.absolute():raise WorkflowError('QA_STATE_UNSAFE')
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = root / 'qa-workflow.sqlite3'
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:raise WorkflowError('QA_STATE_UNSAFE')
        finally:os.close(fd)
        with sqlite_rows(path, timeout=10) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS qa_run(
                    nonce TEXT PRIMARY KEY, owner TEXT NOT NULL, expires REAL NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0, closed INTEGER NOT NULL DEFAULT 0,
                    receipt TEXT NOT NULL DEFAULT '', facts TEXT NOT NULL DEFAULT '{}')''')
            db.execute('CREATE TABLE IF NOT EXISTS qa_run_settlement(nonce TEXT PRIMARY KEY, question TEXT NOT NULL)')
            db.execute('''CREATE TABLE IF NOT EXISTS qa_run_archive(
                    nonce TEXT PRIMARY KEY, owner TEXT NOT NULL, expires REAL NOT NULL,
                    used INTEGER NOT NULL, closed INTEGER NOT NULL,
                    receipt TEXT NOT NULL, facts TEXT NOT NULL)''')
            db.execute('CREATE INDEX IF NOT EXISTS qa_run_expiry ON qa_run(expires,nonce)')
            for table in ('qa_run', 'qa_run_archive'):
                db.execute(f'CREATE INDEX IF NOT EXISTS {table}_owner_expiry ON {table}(owner,expires,nonce)')
            db.execute('''CREATE TABLE IF NOT EXISTS qa_restore_cursor(
                    owner TEXT NOT NULL, destination TEXT NOT NULL, source_table TEXT NOT NULL,
                    expires REAL NOT NULL, nonce TEXT NOT NULL,
                    PRIMARY KEY(owner,destination,source_table))''')
            yield db


    @staticmethod
    def _sign(payload, secret):
        return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()

    def _capability(self, owner, config, question=''):
        nonce = secrets.token_hex(24)
        expires = int(self.clock()) + CAPABILITY_TTL
        payload = base64.urlsafe_b64encode(json.dumps({'nonce': nonce, 'exp': expires,
            'owner': hashlib.sha256(owner.encode()).hexdigest(), 'revision':config['revision']}, separators=(',', ':')).encode()).decode().rstrip('=')
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            # Move the complete raw row atomically before retiring its expired
            # authority. A missing receipt does not imply missing query facts.
            rows = db.execute('SELECT * FROM qa_run WHERE expires<? ORDER BY expires,nonce LIMIT 100',
                              (self.clock(),)).fetchall()
            for row in rows:
                if row['receipt'] or row['facts'] not in ('', '{}'):
                    prior = db.execute('SELECT * FROM qa_run_archive WHERE nonce=?',(row['nonce'],)).fetchone()
                    if prior is not None and dict(prior) != dict(row):
                        raise WorkflowError('QA_ARCHIVE_CONFLICT')
                    if prior is None:
                        db.execute('INSERT INTO qa_run_archive(nonce,owner,expires,used,closed,receipt,facts) VALUES(?,?,?,?,?,?,?)',tuple(row))
                db.execute('DELETE FROM qa_run_settlement WHERE nonce=?',(row['nonce'],))
                db.execute('DELETE FROM qa_run WHERE nonce=?',(row['nonce'],))
            db.execute('INSERT INTO qa_run(nonce,owner,expires) VALUES(?,?,?)', (nonce, owner, expires))
            if CLEARING.search(question) or parse_conditions(question).active:
                db.execute('INSERT INTO qa_run_settlement(nonce,question) VALUES(?,?)',(nonce,question))
        return nonce, payload + '.' + self._sign(payload, config['capability_secret'])

    def _verify(self, token):
        if not isinstance(token, str) or len(token) > 2048:raise WorkflowError('QA_CAPABILITY_INVALID')
        try:
            payload, signature = token.split('.')
            config = self._load()
            # The grant is bound to the exact saved workflow configuration.
            for field,setting,api in (('base_url','XUNJIA_DIFY_ALLOWED_BASES',True),
                                      ('tool_base_url','XUNJIA_QA_ALLOWED_TOOL_BASES',False)):
                if os.environ.get(setting) and not target_permitted(config.get(field),os.environ,api=api):
                    raise ValueError
            if not config['enabled'] or not hmac.compare_digest(signature, self._sign(payload, config['capability_secret'])):
                raise ValueError
            value = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
            if value['exp'] <= self.clock() or value['revision']!=config['revision']:raise ValueError
            with self._db() as db:
                run = db.execute('SELECT r.*,COALESCE(s.question,\'\') AS settlement_question FROM qa_run r '
                                 'LEFT JOIN qa_run_settlement s USING(nonce) WHERE r.nonce=?', (value['nonce'],)).fetchone()
            if run is None or run['closed'] or run['expires'] != value['exp'] or value['owner'] != hashlib.sha256(run['owner'].encode()).hexdigest():
                raise ValueError
            return dict(run)
        except (ValueError, KeyError, TypeError, OSError):
            raise WorkflowError('QA_CAPABILITY_INVALID') from None

    def read_market(self, token, body):
        run = self._verify(token)
        if not isinstance(body, dict) or set(body) != {'action', 'queries'} or not isinstance(body.get('action'), str) or body['action'] not in ACTIONS:
            raise ValueError('只读工具仅接受已声明的查询动作')
        action, queries = body['action'], body['queries']
        if not isinstance(queries, list) or len(queries) > 10 or any(not isinstance(q, str) or not 1 <= len(q.strip()) <= 80 for q in queries):
            raise ValueError('每次最多查询10个明确债券关键词')
        question = run['settlement_question']
        conditions = parse_conditions(question)
        if action != 'smalltalk' and not queries and not conditions.active:
            raise ValueError('行情查询须提供债券关键词')
        if action == 'smalltalk' and queries:raise ValueError('闲聊不能附带行情查询')
        if conditions.active:
            # Older published intent workflows can classify an instrument-free
            # market filter as smalltalk. The user's signed query defines its scope.
            subject = bond_keyword(question)
            keywords = [bond_keyword(q) for q in queries]
            queries = list(dict.fromkeys(k for k in keywords if k and k.casefold() in subject.casefold())) or [subject]
            if action == 'smalltalk':
                action = 'latest' if '最新' in question else 'best'
        cost = max(1, len(queries))
        with self._db() as db:
            updated = db.execute('UPDATE qa_run SET used=used+? WHERE nonce=? AND used+?<=10 AND closed=0 AND expires>?',
                                 (cost, run['nonce'], cost, self.clock()))
            if updated.rowcount != 1:raise WorkflowError('QA_QUERY_BUDGET_EXHAUSTED')
        facts = self.market_facts(run['owner'], queries, action, question)
        receipt = secrets.token_hex(24)
        with self._db() as db:
            updated = db.execute('UPDATE qa_run SET receipt=?,facts=? WHERE nonce=? AND closed=0 AND expires>?',
                (receipt, json.dumps(facts, ensure_ascii=False, allow_nan=False), run['nonce'], self.clock()))
            if updated.rowcount != 1:raise WorkflowError('QA_CAPABILITY_EXPIRED')
        return {'ok': True, 'receipt_id': receipt, 'data': facts}

    def market_facts(self, owner, queries, action, question):
        now = self.clock()
        if not _MARKET_READERS.acquire(timeout=10):
            raise WorkflowError('QA_MARKET_BUSY')
        try:
            groups = self._market_groups(owner, queries, action, now, question)
        finally:
            _MARKET_READERS.release()
        return {'action': action, 'as_of': datetime.fromtimestamp(now, ZONE).isoformat(), 'groups': groups}

    def _market_groups(self, owner, queries, action, now, question=''):
        groups = []
        quote_cache = {}
        conditions = parse_conditions(question)
        if conditions.active:
            return self._filtered_groups(owner, queries, action, now, question, conditions)
        for query in queries:
            # The model may retain a settlement in its bond keyword. Keep its filter outside the code lookup.
            keyword = CLEARING.sub('',query).strip(' /、,，')
            if not keyword:raise ValueError('行情查询须提供债券关键词')
            try:page = self.market.page(owner, filter_spec={'keyword': keyword, 'channel': 'best'}, limit=500)
            except Exception:raise WorkflowError('QA_MARKET_UNAVAILABLE') from None
            rows = sorted(page['data'], key=lambda r: _finite(r.get('issueTime')) or 0, reverse=True)
            candidates = []
            truncated = bool(page.get('hasMore') or len(rows) > 20)
            bond_names = {str(r['name']) for r in rows} if question else set()
            for row in rows[:20]:
                code = str(row['code'])
                if code not in quote_cache:
                    if len(quote_cache) >= MAX_DETAIL_LOOKUPS:
                        truncated = True
                        break
                    quote_cache[code] = self._quotes(owner, code, now)
                allowed = requested_clearings(question, (str(row['name']), code, code.split('.')[0]),
                                              keyword=keyword, other_names=bond_names - {str(row['name'])})
                candidates.append(select_quotes(row, quote_cache[code], action, allowed))
            groups.append({'query': keyword, 'candidates': candidates,
                           'truncated': truncated, 'notice': page.get('emptyReason') or ''})
        return groups

    def _filtered_groups(self, owner, queries, action, now, question, conditions):
        from .qa_market_candidates import MAX_RECORDS, iter_candidate_quotes
        from .qa_rankings import ranked_groups
        label = ' / '.join(queries)

        def records():
            seen = set()
            compared = 0
            for keyword in queries:
                source = iter_candidate_quotes(self.market, owner, keyword, conditions, now,
                                               question=question, ranking_keyword=label)
                for row, quotes in source:
                    code = row['code']
                    if code not in seen:
                        seen.add(code)
                        compared += len(quotes)
                        if compared > MAX_RECORDS:
                            raise WorkflowError('QA_QUOTE_CAPACITY_EXCEEDED')
                        yield row, quotes

        return ranked_groups(records(), question, label, conditions, action)

    @staticmethod
    def _current(stamp, now):
        stamp = _finite(stamp)
        if stamp is None or stamp > now:return False
        try:return datetime.fromtimestamp(stamp, ZONE).date() == datetime.fromtimestamp(now, ZONE).date()
        except (ValueError, OverflowError, OSError):return False

    def _quotes(self, owner, code, now):
        """Use each original record's time, never a merged row's latest update.

        The existing QB detail adapter exposes validated yield-only broker records.
        QT detail projection already fences owner, expiry, price kind and settlement.
        Missing adapters yield no prices; a public snapshot is not a dated receipt.
        """
        result = []
        provider = getattr(self.market, 'detail_provider', None)
        try:detail = provider(code) if provider else None
        except Exception:raise WorkflowError('QA_MARKET_UNAVAILABLE') from None
        for item in (detail or {}).get('quotes', []):
            if not self._current(item.get('updated_at'), now):continue
            channel = str(item.get('channel') or 'QB')
            suffix = ' · ' + str(item.get('clearing') or '清算未知')
            result.append({'at': float(item['updated_at']), 'source': channel.removesuffix(suffix),
                'clearing': item.get('clearing'), 'bid': _finite(item.get('best_bid')),
                'ofr': _finite(item.get('best_ofr')), 'bid_volume_wan': _finite(item.get('best_bid_vol')),
                'ofr_volume_wan': _finite(item.get('best_ofr_vol'))})
        if getattr(self.market, 'qt_provider', None) is not None:
            try:page = self.market.page(owner, filter_spec={'keyword': code, 'channel': 'qt'}, limit=500)
            except Exception:raise WorkflowError('QA_MARKET_UNAVAILABLE') from None
            # Never label a partial quote book's winner as the market's best.
            if page.get('hasMore'):raise WorkflowError('QA_QUOTE_CAPACITY_EXCEEDED')
            for item in page['data']:
                at = _finite(item.get('issueTime'))
                if item.get('code') != code or at is None or not self._current(at / 1000, now):continue
                for side, price, volume in (('bid', 'ob', 'obv'), ('ofr', 'oo', 'oov')):
                    reason = item.get('qt_compare_reasons', {}).get(side, 'UNVERIFIED')
                    if reason and not (reason == 'SETTLEMENT_UNCONFIRMED' and item.get('qt_status') == 'ACTIVE'):
                        continue
                    result.append({'at': at / 1000, 'source': 'QT', 'broker': item.get('qt_broker_name'),
                        'clearing': item.get('qt_settlement', {}).get(side), side: _finite(item.get(price)),
                        side + '_volume_wan': _finite(item.get(volume))})
        return result

    def answer(self, owner, question):
        config = self._load()
        if not config['enabled']:raise WorkflowError('QA_WORKFLOW_DISABLED')
        if not self._targets_permitted(config):raise WorkflowError('QA_WORKFLOW_TARGET_UNAPPROVED')
        nonce, capability = self._capability(owner, config, question)
        body = {'inputs': {'question': question, 'tool_url': _url(config['tool_base_url']) + TOOL_PATH,
                           'capability': capability}, 'response_mode': 'blocking',
                'user': 'qa-' + hashlib.sha256(owner.encode()).hexdigest()}
        request = urllib.request.Request(_url(config['base_url'], api=True) + '/workflows/run',
            data=json.dumps(body, ensure_ascii=False).encode(), method='POST',
            headers={'Authorization': 'Bearer ' + config['app_key'], 'Content-Type': 'application/json'})
        try:
            try:
                with self.opener.open(request, timeout=120) as response:
                    raw = response.read(2 * 1024 * 1024 + 1)
                    if response.status != 200 or len(raw) > 2 * 1024 * 1024:raise WorkflowError('QA_DIFY_RESPONSE_INVALID')
            except urllib.error.HTTPError as exc:
                exc.close()
                raise WorkflowError('QA_DIFY_HTTP_ERROR') from None
            except (OSError, urllib.error.URLError):raise WorkflowError('QA_DIFY_UNAVAILABLE') from None
            try:
                result = json.loads(raw)['data']
                receipt = result['outputs']['receipt_id']
                if result.get('status') != 'succeeded' or not isinstance(receipt, str):raise ValueError
            except (ValueError, KeyError, TypeError):raise WorkflowError('QA_DIFY_OUTPUT_INVALID') from None
            with self._db() as db:
                row = db.execute('SELECT * FROM qa_run WHERE nonce=? AND owner=? AND receipt=? AND expires>?',
                                 (nonce, owner, receipt, self.clock())).fetchone()
            if row is None or not row['receipt']:raise WorkflowError('QA_UNVERIFIED_FACTS')
            return self.render(json.loads(row['facts']))
        finally:
            with self._db() as db:
                db.execute('UPDATE qa_run SET closed=1 WHERE nonce=?', (nonce,))
                db.execute('DELETE FROM qa_run_settlement WHERE nonce=?', (nonce,))

    @staticmethod
    def render(facts):
        action = facts['action']; candidates = {}; lines = []
        if action == 'smalltalk':
            lines = ['你好，我可以帮你查找债券、查看今天已采集的最新或最优报价。需要询价时，我会列出候选债券，由你设置策略、选择对手并确认。']
        else:
            mode = '各方向最新有效' if action == 'latest' else '各方向最优有效'
            lines = ['查询时点：' + _text(facts['as_of']) + '（Asia/Shanghai）。' + mode + '收益率；仅使用本服务已采集的当日行情，不代表成交价。']
            for group in facts['groups']:
                side = group.get('ranking_side')
                direction = {'bid':'最优 Bid 从高到低', 'ofr':'最优 Ofr 从低到高'}.get(side)
                title = _text(group['query']) + (' · ' + direction if direction else '')
                lines.append('**' + title + '**')
                if not group['candidates']:lines.append('未找到匹配债券或当日行情，不生成报价。')
                for row in group['candidates']:
                    candidates[row['code']] = {'code': row['code'], 'name': row['name'], 'current_day': row['current_day']}
                    label = _text(row['code']) + ' ' + _text(row['name'])
                    if not row['current_day']:
                        lines.append('- ' + label + '：暂无可核验的当日报价。')
                        continue
                    values = []
                    for side, name in (('bid', 'Bid'), ('ofr', 'Ofr')):
                        if group.get('ranking_side') and side != group['ranking_side']:
                            continue
                        price = row.get(side)
                        if price is None:
                            values.append(name + ' 未接入或缺失')
                            continue
                        speed = row.get(side + '_clearing', row.get('clearing'))
                        values.append(f'{name} {price:g}% · ' + _text(row[side + '_source']) + ' · '
                                      + _text(row[side + '_at']) + ' · ' + ('清算 ' + _text(speed) if speed else '清算未知'))
                    if group.get('ranking_side') and action == 'latest' and row['ranking_yield'] != row[group['ranking_side']]:
                        values.append(f"排序用最优收益率 {row['ranking_yield']:g}%")
                    lines.append('- ' + label + '：' + '；'.join(values) + '。')
                if group['truncated']:
                    lines.append(f"该方向共 {group['total']} 只券有匹配报价，展示前 20 只。" if direction
                                 else '匹配较多，仅列最多20个候选，请补充完整代码。')
            if action == 'inquiry':lines.append('请明确选择债券，再在本页设置询价策略、选择对手并确认。尚未发送任何询价。')
        return {'answer': '\n\n'.join(lines), 'workflow_enabled': True, 'action': action,
                'candidates': list(candidates.values()), 'requires_selection': action == 'inquiry',
                'as_of': facts['as_of'], 'notice': '答案价格来自服务端核验的行情快照，模型没有发送权限。'}
