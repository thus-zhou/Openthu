'use strict';
const test=require('node:test');const assert=require('node:assert/strict');
const {targetHost,targetPath,signInHop}=require('../src/thu_assistant/campus-hosts');
const {toHttpTunnel,toTunnel}=require('../src/thu_assistant/security');

const zhjw=path=>toHttpTunnel('http://zhjw.cic.tsinghua.edu.cn'+path);
const myhome=path=>toHttpTunnel('http://myhome.tsinghua.edu.cn'+path);

test('tunnel URLs resolve to their campus host and page path',()=>{
  assert.equal(targetHost(zhjw('/cj.cjCjbAll.do?m=x')),'zhjw.cic.tsinghua.edu.cn');
  assert.equal(targetPath(zhjw('/cj.cjCjbAll.do?m=x')),'/cj.cjCjbAll.do');
  assert.equal(targetHost(toTunnel('https://seat.lib.tsinghua.edu.cn/home')),'seat.lib.tsinghua.edu.cn');
  assert.equal(targetHost('https://learn.tsinghua.edu.cn/f/x'),'learn.tsinghua.edu.cn');
  assert.equal(targetHost('https://webvpn.tsinghua.edu.cn/http/zz/x'),'');
  assert.equal(targetHost('not a url'),'');
});

test('registrar signed-out answers ask for the portal roaming hop',()=>{
  const hop=signInHop(zhjw('/sso_fail.jsp'),'漫游失败，请重新登录');
  assert.equal(hop.kind,'roaming');assert.match(hop.roaming_id,/^[0-9A-F]{32}$/);
  assert.ok(signInHop(zhjw('/jxmh_out.do?m=bks_jxrl_all'),'<html>请登录</html>'));
  assert.ok(signInHop(zhjw('/x.do'),'<form action="j_acegi_security_check">'));
});

test('signed-in registrar pages, JSONP data and other hosts are left alone',()=>{
  assert.equal(signInHop(zhjw('/jxmh_out.do?m=bks_jxrl_all'),'m([{"nr":"synthetic"}])'),null);
  assert.equal(signInHop(zhjw('/cj.cjCjbAll.do'),'<table>synthetic grades</table>'),null);
  assert.equal(signInHop('https://learn.tsinghua.edu.cn/sso_fail.jsp','j_password'),null);
  assert.equal(signInHop(toTunnel('https://seat.lib.tsinghua.edu.cn/sso_fail.jsp'),''),null);
});

test('dorm site login form asks for its identity-form hop',()=>{
  const hop=signInHop(myhome('/Netweb_List/Netweb_Home_electricity_Detail.aspx'),'<input id="net_Default_LoginCtrl1_txtUserName">');
  assert.equal(hop.kind,'id_form');assert.match(hop.url,/^https:\/\/id\.tsinghua\.edu\.cn\//);
  assert.equal(signInHop(myhome('/Netweb_List/Netweb_Home_electricity_Detail.aspx'),'剩余电量： 1.00 度'),null);
});
