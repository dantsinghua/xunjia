import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import vm from 'node:vm'
import { consumeSsoLocation } from '../src/lib/sso.ts'

const page = readFileSync(new URL('../../deploy/upgrade-recovery.html', import.meta.url), 'utf8')
const parser = page.slice(page.indexOf('function consumeSsoLocation()'), page.indexOf('function lockControls()'))
for (const endpoint of ['business', 'recovery']) {
  test(`${endpoint} accepts only a complete, canonical portal proof and scrubs its URL`, () => {
    const valid = 'userName=uid&nickName=visible&ts=123&sign=example'
    for (const [search, hash, ok] of [
      ['?'+valid+'&tab=keep', '#/quote', true],
      ['?tab=keep', '#/quote?'+valid, true],
      ['?userId=uid&userName=visible&ts=123&sign=example&tab=keep', '#/quote', false],
      ['?userName=uid&nickName=visible&ts=123&tab=keep', '#/quote?sign=example', false],
      ['?'+valid+'&userName=second&tab=keep', '#/quote', false],
    ] as const) {
      let cleaned = ''
      const location = { pathname:'/xunjia/', search, hash }
      const history = { replaceState(_v:unknown, _title:string, url?:string|URL|null) { cleaned=String(url) } }
      const result=endpoint==='business' ? consumeSsoLocation(location,history) :
        vm.runInNewContext(parser+'\nconsumeSsoLocation()', {
          URLSearchParams, location, history, localStorage:{removeItem(){}}, tokenKey:'test',
        })
      assert.equal(result.present,true)
      if (ok) assert.deepEqual(JSON.parse(JSON.stringify(result.proof)),{userName:'uid',nickName:'visible',ts:'123',sign:'example'})
      else assert.equal(result.proof,null)
      assert.equal(cleaned,'/xunjia/?tab=keep#/quote')
    }
  })
}
