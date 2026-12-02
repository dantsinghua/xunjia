import test from 'node:test';
import assert from 'node:assert/strict';
import {consumeSsoLocation} from '../../web/src/lib/sso';
import cases from './recovery_sso_cases_20261102.json';
for(const row of cases)test('Existing application SSO contract: '+row.name,()=>{
 const replace=(items:Record<string,string>)=>Object.fromEntries(Object.entries(items).map(([key,value])=>[key,value.replace('$TS','1800000000').replace('$SIGN','a'.repeat(32))]));
 const query=new URLSearchParams({...replace(row.query as any),keep:'1'});
 const hash=new URLSearchParams({...replace(row.hash as any),panel:'logs'});
 let cleaned:any;
 const value=consumeSsoLocation({pathname:'/xunjia/',search:'?'+query,hash:'#/link?'+hash},
   {replaceState(_state:any,_title:string,url?:string|URL|null){cleaned=url}});
 assert.deepEqual(value,{present:true,proof:row.accepted ? {userName:'new-owner',nickName:'新身份用户',ts:'1800000000',sign:'a'.repeat(32)} : null});
 assert.equal(cleaned,'/xunjia/?keep=1#/link?panel=logs');
});
