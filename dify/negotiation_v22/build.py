"""Render one common A/B contract using nodes supported by Dify 0.15.3 and 1.17.1."""
from pathlib import Path
import ast
import inspect
from dify.negotiation_v22 import prompts, node_code


SERVER_SOURCES = ('text_roles.py', 'slots.py', 'reply_render.py', 'model_feedback.py')
NODE_SOURCES = ('slot_wire.py', 'analysis_references.py', 'context_projection.py',
                'result_validation.py', 'output_repair.py', 'node_code.py')


def contract_sources(root):
    """按独立节点的装载顺序枚举源码，支持仓库和离线包两种布局。"""
    runtime = root / 'server/negotiation'
    if not runtime.is_dir():
        runtime = root / 'app/server/negotiation'  # Uninstalled offline bundle layout.
    directory = root / 'dify/negotiation_v22'
    return [*(runtime / name for name in SERVER_SOURCES), *(directory / name for name in NODE_SOURCES)]


def _inline(path, available, imports, *, fragment=False):
    """内联已经装载的项目依赖。新常量、装饰器和首次出现的标准库导入随源码保留。"""
    source = path.read_text(encoding='utf8')
    lines = source.splitlines(keepends=True)
    statements = ast.parse(source).body
    namespaces = ('server.negotiation.', 'dify.negotiation_v22.')
    for i, node in enumerate(statements):
        binding = ''
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            package = (node.module or '') if isinstance(node, ast.ImportFrom) else ''
            if isinstance(node, ast.Import) and any(n.name.startswith(namespaces) for n in node.names):
                raise ValueError(f'{path.name}: use from-imports for embedded project modules')
            local = isinstance(node, ast.ImportFrom) and (node.level or package.startswith(namespaces))
            if local:
                if package.split('.')[-1] not in available:
                    raise ValueError(f'{path.name}: dependency {package} must be inlined first')
                if any(n.name == '*' for n in node.names):
                    raise ValueError(f'{path.name}: explicit imports are required for embedding')
                binding = ''.join(f'{n.asname} = {n.name}\n' for n in node.names if n.asname)
            signature = ast.dump(node)
            omit = local or (fragment and signature in imports)
            imports.add(signature)
        else:
            omit = (fragment and i == 0 and isinstance(node, ast.Expr)
                    and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str))
        if omit:
            lines[node.lineno - 1:node.end_lineno] = [binding] + [''] * (node.end_lineno - node.lineno)
    available.add(path.stem)
    output = ''.join(lines)
    return output.lstrip('\n') if fragment else output


def _top_level_names(node):
    if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.Assign):
        return [target.id for target in node.targets if isinstance(target, ast.Name)]
    if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
        return [node.target.id]
    return []


def _closure_source(module, root, provided):
    """模块内 root 传递依赖的顶层函数与常量，按源码顺序；provided 中的名字由节点另行给出。"""
    source = inspect.getsource(module)
    lines = source.splitlines(keepends=True)
    statements = ast.parse(source).body
    defined = {}
    for node in statements:
        for name in _top_level_names(node):
            defined.setdefault(name, []).append(node)
    needed, pending = set(), [root]
    while pending:
        name = pending.pop()
        if name in needed or name in provided or name not in defined:
            continue
        needed.add(name)
        pending.extend(n.id for node in defined[name] for n in ast.walk(node) if isinstance(n, ast.Name))
    chosen = [node for node in statements if needed & set(_top_level_names(node))]
    return '\n\n'.join(''.join(lines[min([node.lineno, *(d.lineno for d in getattr(node, 'decorator_list', ()))]) - 1:node.end_lineno])
                       for node in chosen)


def _require_unique_definitions(code, label):
    """拼接后的节点共享一个命名空间，后定义的同名函数或常量会静默覆盖前者。"""
    seen = set()
    for node in ast.parse(code).body:
        names = [] if isinstance(node, ast.AugAssign) else _top_level_names(node)
        duplicate = seen.intersection(names)
        if duplicate:
            raise ValueError(f'{label}: duplicate top-level definition {sorted(duplicate)}')
        seen.update(names)
    return code


def build(stage, *, version, provider, model):
    if stage not in ('analysis', 'reply') or version not in ('0.15.3', '1.17.1'):
        raise ValueError('Unsupported stage/version')
    if not provider or not model:
        raise ValueError('Choose an existing configured model/provider')
    root = Path(__file__).resolve().parents[2]
    paths = contract_sources(root)
    available, imports = set(), set()
    shared = ''.join(_inline(path, available, imports) + '\n' for path in paths[:len(SERVER_SOURCES)])
    wire, references, *fragments = paths[len(SERVER_SOURCES):]
    source = shared + _inline(wire, available, imports) + '\n' + _inline(references, available, imports)
    source += ''.join('\n\n' + _inline(path, available, imports, fragment=True) for path in fragments)
    source += '\n\ndef main(text: str, context_json: str) -> dict:\n'
    source += f"    result = decode_model_output(parse_object(text), parse_object(context_json), {stage!r})\n"
    source += "    return {'result': json.dumps(result, ensure_ascii=False, separators=(',', ':'))}\n"
    from dify.negotiation_v22 import context_projection, analysis_references
    projection = shared + '\nimport json\n'
    projection += _closure_source(analysis_references, 'analysis_reference_metadata', set()) + '\n\n'
    # analysis_reference_maps is pulled in by the closure of analysis_reference_metadata when needed;
    # keep an explicit include so both names remain available to compact_context callers.
    if 'def analysis_reference_maps' not in projection:
        projection += inspect.getsource(analysis_references.analysis_reference_maps) + '\n\n'
    projection += _closure_source(context_projection, 'compact_context',
                                  {'reply_requirements', 'public_information', 'collect_candidates',
                                   'literal_member_hints', 'window_reference_gaps',
                                   'validate_analysis_association_feedback',
                                   'validate_output_contract_feedback',
                                   'analysis_reference_metadata'})
    projection += '\n_SYSTEMS = '+repr({stage: prompts._SYSTEMS[stage]})+'\n'
    projection += '\n'+_closure_source(prompts, 'select_system_prompt', {'_SYSTEMS'})+'\n'
    projection += '\n\ndef main(context_json: str) -> dict:\n'
    projection += "    context = json.loads(context_json)\n"
    projection += f"    system = select_system_prompt(context, {stage!r})\n"
    projection += "    return {'context': json.dumps(compact_context(context), ensure_ascii=False, separators=(',', ':')), 'system_prompt': system}\n"
    user_prompt='本轮完整业务context_json（仅省数据库机械字段，原文/证据未裁剪）：\n{{#context.context#}}'
    if stage=='reply':
        user_prompt+=('\n应用固定输出提醒：继续按system指定的当前模式和可信修复协议输出，不改变动作或JSON形状。'
                      'text是未展开的自然文字模板，必须逐字保留花括号事实槽位，不能先替换成数字。'
                      '可不提量。仅在本轮system与来源允许时才用{peer_volume}；QUESTION、撤回等未实报状态不引用对方价量；数量未知或缺少数量来源权限时省略{peer_volume}，已获来源许可的对方价格仍可用{peer_quote}，不因原文有数字就当作可引用事实。'
                      '仅我方REPLY可在当前直接询问量来源获准时用{requested_volume}报自己的价和原询问整量，不表示对方实报或已确认；没有该来源就省量，不取本方目标量。'
                      '需要报价才用{own_quote}，其他模式不强塞价格；券号、资料和结算用本轮允许的绑定槽位。'
                      '公开text不得抄message_id等技术ID，不得裸写价格、数量或其他裸数字。'
                      '只讨论和确认报价，不问或承诺成交、锁量、执行。')
    specs = [
        ('start', {'type':'start','variables':[{'variable':'context_json','label':'context_json','type':'paragraph','required':True,'default':'','max_length':1000000}]}),
        ('context', {'type':'code','code_language':'python3','code':_require_unique_definitions(projection,'context'),
                     'variables':[{'variable':'context_json','value_selector':['start','context_json']}],
                     'outputs':{'context':{'type':'string','children':None},'system_prompt':{'type':'string','children':None}}}),
        ('model', {'type':'llm','model':{'provider':provider,'name':model,'mode':'chat','completion_params':{'temperature':0}},
                   'context':{'enabled':False,'variable_selector':[]},'vision':{'enabled':False},'variables':[],
                   'prompt_template':[{'role':'system','text':'{{#context.system_prompt#}}'},
                                      {'role':'user','text':user_prompt}]}),
        ('contract', {'type':'code','code_language':'python3','code':_require_unique_definitions(source,'contract'),
                      'variables':[{'variable':'text','value_selector':['model','text']},{'variable':'context_json','value_selector':['start','context_json']}],
                      'outputs':{'result':{'type':'string','children':None}}}),
        ('answer', {'type':'answer','answer':'{{#contract.result#}}','variables':[],'outputs':{}}),
    ]
    nodes = [{'id':key,'type':'custom','position':{'x':i*340,'y':240},'sourcePosition':'right','targetPosition':'left',
              'data':{'title':key,'desc':'','selected':False,**data}} for i,(key,data) in enumerate(specs)]
    edges = [{'id':a+'-'+b,'type':'custom','source':a,'target':b,'sourceHandle':'source','targetHandle':'target',
              'data':{'sourceType':specs[i][1]['type'],'targetType':specs[i+1][1]['type'],'isInIteration':False}}
             for i,(a,b) in enumerate(zip([s[0] for s in specs],[s[0] for s in specs][1:]))]
    features = {'file_upload':{'enabled':False},'opening_statement':'','suggested_questions':[],
                **{key:{'enabled':False} for key in ('suggested_questions_after_answer','speech_to_text','text_to_speech','retriever_resource','sensitive_word_avoidance')}}
    document = {'version':'0.1.5' if version=='0.15.3' else '0.7.0','kind':'app',
                'app':{'name':'Xunjia V2.2 '+('A analysis' if stage=='analysis' else 'B reply'),
                       'mode':'advanced-chat','description':'Versioned facts and independent negotiation; application validates and controls all sending.',
                       'icon':'🤖','icon_background':'#E4FBCC','use_icon_as_answer_icon':False},
                'workflow':{'conversation_variables':[],'environment_variables':[],'features':features,
                            'graph':{'nodes':nodes,'edges':edges,'viewport':{'x':0,'y':0,'zoom':0.8}}}}
    if version=='1.17.1':
        document['dependencies']=[]  # Existing configured provider; no Agent/plugin installation required.
    return document


PLACEHOLDER = {'provider': 'CONFIGURE_MODEL_PROVIDER', 'model': 'CONFIGURE_MODEL_NAME'}
EXPORT_FOLDERS = (('0.15.3', 'chatflow_0153'), ('1.17.1', 'chatflow_1171'))


def exports():
    """Every checked-in A/B DSL rendered from this one contract: {relative path: YAML text}."""
    import yaml
    from dify.site_workflows.build import build as site_build
    result = {}
    for stage in ('analysis', 'reply'):
        for version, folder in EXPORT_FOLDERS:
            result[f'dify/{folder}/v22-{stage}.yml'] = build(stage, version=version, **PLACEHOLDER)
        result[f'dify/site_workflows/{stage}.yml'] = site_build(stage)
    return {path: yaml.safe_dump(doc, allow_unicode=True, sort_keys=False) for path, doc in result.items()}


if __name__ == '__main__':
    root = Path(__file__).resolve().parents[2]
    for relative, text in exports().items():
        (root / relative).write_text(text, encoding='utf8')
        print('WROTE', relative)
