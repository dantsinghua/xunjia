"""Two independent catalog consumers sharing one simulated collector; no live binding is changed."""
import time

import pytest

from playwright.sync_api import expect


def test_claim_confirmation_and_foreign_holder_visibility(ui):
    page,origin,_,_,_=ui
    owner={'uid':'11', 'status':'claim_pending', 'confirmed':False, 'version':1, 'registered':False, 'defer':False}
    scenario={'consumer':'first','legacy':False,'omit_state':False}
    saves=[]
    def state():
        return None if scenario['legacy'] or scenario['omit_state'] else owner['status']
    def selected():
        if scenario['consumer']!='first' or not owner['registered']:return None
        s={'workbench_id':'desk','account_uid':'11','version':owner['version'],'context_id':'local-context'}
        if state():s['claim_state']=state()
        return s
    def directory(route):
        first=scenario['consumer']=='first'
        records=[]
        for uid in ('11','22'):
            occupancy=('self' if first else 'other') if uid=='11' and owner['registered'] else 'free'
            row={'account_uid':uid,'account_nick':'账号'+uid,'available':True,'updated_at':time.time(),'occupancy':occupancy}
            if uid=='11' and not scenario['legacy']:
                if first and state() and owner['registered']:row['claim_state']=state()
                row['claim']={'state':'occupied' if owner['confirmed'] else 'free'}
            records.append(row)
        route.fulfill(json={'ok':True,'data':{'contract':'its-relay-path-v1','selected':selected(),
            'workbenches':[{'workbench_id':'desk','name':'工作台','updated_at':time.time(),'accounts':records}]}})
    def save(route):
        saves.append(route.request.post_data_json)
        owner['registered']=True
        rec=selected()
        requested=saves[-1]['account_uid']
        assert requested=='11' or (requested=='22' and owner['defer'])
        route.fulfill(json={'ok':True,'data':{'binding':rec,'claim_state':'claim_pending','connected':False,
            'send_ready':False,'contacts':{'workbench_id':'desk','account_uid':requested,'contacts':[{'uin':'999','name':'未获授权的新联系人'}] if requested=='22' else [],
                                          'source':'', 'org':{'departments':[],'members':[]}}}})
    page.route('**/api/im/mq-config',lambda r:r.fulfill(json={'ok':True,'data':{'configured':True,'applied':True}}))
    page.route('**/api/im/catalog',directory)
    page.route('**/api/im/catalog/refresh',directory)
    page.route('**/api/im/binding/select',save)
    page.goto(origin+'/#/link')
    page.get_by_role('button',name='采集账号',exact=True).click()
    account=page.get_by_test_id('collector-account')
    summary=page.get_by_test_id('collector-current')
    page.get_by_test_id('collector-workbench').select_option('desk')
    account.select_option('11')
    page.get_by_test_id('collector-connect').click()
    expect(summary).to_contain_text('采集授权确认中')
    expect(account.locator('option[value="11"]')).not_to_contain_text('本人使用中')
    expect(account).to_have_value('11')
    page.get_by_test_id('collector-connect').click()
    expect(summary).to_contain_text('采集授权确认中')
    assert [s['expected_version'] for s in saves]==[0,1]
    assert all((s['workbench_id'],s['account_uid'])==('desk','11') for s in saves)
    # A legacy-shaped status poll cannot manufacture confirmation for this same binding.
    scenario['omit_state']=True
    page.get_by_test_id('collector-refresh').click()
    expect(summary).to_contain_text('采集授权确认中')
    scenario['omit_state']=False
    owner.update(status='claimed',confirmed=True)
    page.get_by_test_id('collector-refresh').click()
    expect(summary).to_contain_text('采集授权已确认')
    expect(account.locator('option[value="11"]')).to_contain_text('本人使用中')
    # A new binding version cannot inherit a prior grant when its status was omitted.
    owner['version']=2
    scenario['omit_state']=True
    page.get_by_test_id('collector-refresh').click()
    expect(summary).to_contain_text('采集授权确认中')
    scenario['omit_state']=False
    page.get_by_test_id('collector-refresh').click()
    expect(summary).to_contain_text('采集授权已确认')
    # A change request may return the previous binding while the collector handles release.
    owner['defer']=True
    account.select_option('22')
    page.get_by_test_id('collector-connect').click()
    expect(page.get_by_text('正在等待采集端确认换号，当前仍绑定 11。')).to_be_visible()
    expect(summary).to_contain_text('11')
    expect(summary).not_to_contain_text('22')
    expect(page.get_by_text('未获授权的新联系人')).to_have_count(0)
    owner['defer']=False
    owner['status']='conflict'
    page.get_by_test_id('collector-refresh').click()
    expect(summary).to_contain_text('采集授权冲突')
    expect(summary).to_contain_text('11')
    expect(page.get_by_test_id('collector-connect')).to_be_disabled()
    # Simulate a second consumer, including an erroneously returned externally held catalog row.
    scenario['consumer']='second'
    owner['status']='claimed'
    page.get_by_test_id('collector-refresh').click()
    page.get_by_test_id('collector-workbench').select_option('desk')
    expect(account.locator('option[value="11"]')).to_have_count(0)
    expect(account.locator('option[value="22"]')).to_have_count(1)
    assert [s['account_uid'] for s in saves]==['11','11','22']


@pytest.mark.parametrize(('viewer','native_state','include_11','shows_11'),[
    ('holder','occupied',True,True),
    ('other','occupied',False,False),
    ('other','occupied',True,False),
    ('other','legacy',True,False),
    ('holder','legacy',True,True),
    ('other',None,True,True),
])
def test_independent_directory_projection_and_legacy_options(ui, viewer, native_state, include_11, shows_11):
    page,origin,_,_,_=ui
    own=viewer=='holder'
    rows=[dict(account_uid='22',account_nick='空闲号',occupancy='free',available=True,updated_at=time.time())]
    if include_11:
        row=dict(account_uid='11',account_nick='已选号',occupancy='self' if own else 'other',available=True,updated_at=time.time())
        if native_state:row['claim']={'state':native_state}
        rows.insert(0,row)
    selected={'workbench_id':'desk','account_uid':'11','version':1} if own else None
    data={'contract':'its-relay-path-v1','selected':selected,'workbenches':[{
        'workbench_id':'desk','updated_at':time.time(),'accounts':rows}]}
    page.route('**/api/auth/me',lambda route:route.fulfill(json={'ok':True,'data':{
        'user_id':'user-'+viewer,'display_name':'独立消费者','account_uid':'11' if own else None}}))
    page.route('**/api/im/mq-config',lambda r:r.fulfill(json={'ok':True,'data':{'configured':True,'applied':True}}))
    page.route('**/api/im/catalog',lambda r:r.fulfill(json={'ok':True,'data':data}))
    page.goto(origin+'/#/link')
    page.get_by_role('button',name='采集账号',exact=True).click()
    page.get_by_test_id('collector-workbench').select_option('desk')
    acct=page.get_by_test_id('collector-account')
    expect(acct.locator('option[value="22"]')).to_have_count(1)
    ele=acct.locator('option[value="11"]')
    expect(ele).to_have_count(int(shows_11))
    if own:
        assert ele.evaluate('option => option.disabled') is False
        expect(page.get_by_test_id('collector-current')).to_contain_text('11')
    elif shows_11:
        assert ele.evaluate('option => option.disabled') is True
        expect(ele).to_contain_text('其他用户占用')


@pytest.mark.parametrize(('saved','blocked','selectable'),[(False,True,False),(True,True,False),(True,False,True),(False,False,True)])
def test_legacy_collector_uses_authoritative_upgrade_gate(ui,saved,blocked,selectable):
    page,origin,_,_,_=ui
    item=dict(account_uid='11', account_nick='现有账号', occupancy='self' if saved else 'free',
              available=True, updated_at=time.time())
    if blocked:item['select_blocked']='claim_upgrade_required'
    snapshots={'workbenches':[{'workbench_id':'desk','updated_at':time.time(),'accounts':[item]}],
               'contract':'its-relay-path-v1','selected':{'workbench_id':'desk','account_uid':'11','version':1} if saved else None}
    posts=[]
    page.route('**/api/im/mq-config',lambda r:r.fulfill(json={'ok':True,'data':{'configured':True,'applied':True}}))
    page.route('**/api/im/catalog',lambda r:r.fulfill(json={'ok':True,'data':snapshots}))
    page.route('**/api/im/binding/select',lambda r:(posts.append(r.request.post_data_json),r.fulfill(status=409,json={'detail':'isolated'})))
    page.goto(origin+'/#/link')
    page.get_by_role('button',name='采集账号',exact=True).click()
    page.get_by_test_id('collector-workbench').select_option('desk')
    select=page.get_by_test_id('collector-account')
    opt=select.locator('option[value="11"]')
    expect(opt).to_have_count(1)
    assert opt.evaluate('option => !option.disabled') is selectable
    if blocked:
        expect(opt).to_contain_text('采集端升级后可选')
        if saved:
            expect(page.get_by_test_id('collector-current')).to_contain_text('当前绑定已保留')
        # A synthetic change and submit event must not bypass the disabled option.
        select.evaluate("""el => {el.value='11';el.dispatchEvent(new Event('change',{bubbles:true}));}""")
        expect(page.get_by_test_id('collector-connect')).to_be_disabled()
        select.evaluate("el => el.form.requestSubmit()")
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(resolve))')
        assert not posts
    else:
        expect(opt).not_to_contain_text('采集端升级后可选')
        select.select_option('11')
        expect(page.get_by_test_id('collector-connect')).to_be_enabled()


@pytest.mark.parametrize('holder',[False,True])
def test_waiting_for_current_directory_never_offers_stale_accounts(ui,holder):
    page,origin,_,_,_=ui
    sample={'waiting':True,'seen':0}
    def directory(route):
        sample['seen']+=1
        records=[]
        for uid in ('11','22'):
            if not holder and uid=='11' and not sample['waiting']:continue
            records.append({'account_uid':uid,'account_nick':'合成号'+uid,'occupancy':'self' if holder and uid=='11' else 'free',
                            'available':True,'updated_at':time.time()})
        route.fulfill(json={'ok':True,'data':{'contract':'its-relay-path-v1','directory_pending':sample['waiting'],
                'workbenches':[{'workbench_id':'desk','updated_at':time.time(),'accounts':records}],
                'selected':{'workbench_id':'desk','account_uid':'11','version':1,'claim_state':'claimed'} if holder else None}})
    page.route('**/api/im/mq-config',lambda r:r.fulfill(json={'ok':True,'data':{'configured':True,'applied':True}}))
    page.route('**/api/im/catalog',directory)
    page.goto(origin+'/#/link')
    page.get_by_role('button',name='采集账号',exact=True).click()
    info=page.get_by_text('正在读取采集端最新占用',exact=False)
    expect(info).to_be_visible()
    page.get_by_test_id('collector-workbench').select_option('desk')
    selector=page.get_by_test_id('collector-account')
    expect(selector.locator('option[value="11"]')).to_have_count(int(holder))
    expect(selector.locator('option[value="22"]')).to_have_count(0)
    expect(page.get_by_text('采集端尚未上报可用工作台目录',exact=False)).to_have_count(0)
    sample['waiting']=False
    expect(info).to_have_count(0,timeout=8000)
    expect(selector.locator('option[value="22"]')).to_have_count(1)
    expect(selector.locator('option[value="11"]')).to_have_count(int(holder))
    assert sample['seen']>=2
