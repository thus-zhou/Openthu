'use strict';
// stdin/stdout is a private subprocess boundary. Authentication material is
// never returned as plaintext; browser bootstrap is itself DPAPI sealed.
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const crypto = require('node:crypto');
const { once } = require('node:events');
const { createRequire } = require('node:module');
const { validateUrl, assertReadUrl, toTunnel,toHttpTunnel, safeUrl, redact, sanitizeJson } = require('./security');
const { createSecureCrypto, resolveCryptoConfig } = require('./crypto-bridge');
const { signInHop, targetPath } = require('./campus-hosts');
// The complete install ships the Windows helper and the pinned upstream proxy
// inside this package; a source checkout keeps them at the repository root.
// Pick the first location that exists instead of assuming one directory depth.
function firstExisting(candidates){for(const candidate of candidates){try{if(fs.existsSync(candidate))return candidate;}catch{/* keep looking */}}return candidates[candidates.length-1];}
const helperPath = process.env.THU_ACCESS_HELPER || firstExisting([
  path.join(__dirname, '_bundled', 'runtime', 'windows', 'access.js'),
  path.join(__dirname, '../../runtime/windows/access.js'),
]);
const madmodelDir = process.env.THU_MADMODEL_DIR || firstExisting([
  path.join(__dirname, '_bundled', 'vendor', 'madmodel-proxy'),
  path.join(__dirname, '../../vendor/madmodel-proxy'),
]);
const helper = require(helperPath);
const up = createRequire(path.join(madmodelDir, 'package.json'));
const auth = up('./madmodel-auth');
const credentials = up('./platform/credentials');
const locks = up('./platform/process-lock');
const paths = up('./platform/paths');
const { atomicWrite } = up('./platform/file-store');
const {withPidLock,AuthGate,SerialQueue,errorRecord} = require('./scheduler');
const legacyStateDir = process.env.LOCALAPPDATA
  ? path.join(process.env.LOCALAPPDATA, 'TsinghuaAssistant')
  : path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), '.local', 'state'), 'openthu');
const stateDir = process.env.OPENTHU_STATE_DIR || process.env.THU_ASSISTANT_STATE_DIR || legacyStateDir;
const cryptoConfig = resolveCryptoConfig(process.env, stateDir);
const secureCrypto = cryptoConfig.enabled ? createSecureCrypto(cryptoConfig) : null;
const {CampusCookies,allowedUrls,inScope} = require('./cookies');
const {SessionStore} = require('./session-store');
const {authenticationState,shouldRetryModel,browserSync,loginRequired} = require('./session-policy');
const {execFileSync} = require('node:child_process');
const {collectPages,parseCount}=require('./pagination');
const authGate = new AuthGate(locks,paths.AUTH_LOCK);
let activeControl = {}, activeSession = null;
const fail = code => Object.assign(new Error(code), {code});
let secrets = [];
console.warn = () => {}; console.error = () => {}; console.log = () => {};
async function withAuthentication(action) {
  return authGate.run(async()=>{
    const s=activeSession;
    if(s){const rebased=await s.store.rebase(s.base,s.jar,s.apps,activeControl);s.base=rebased.base;s.apps=rebased.apps;}
    const result=await action();
    if(s){s.base=await s.store.commit(s.base,s.jar,s.apps,activeControl);s.jar.replace(s.base.cookies);s.apps=structuredClone(s.base.apps);}
    return result;
  },activeControl);
}
async function sealBrowser(jar,account,serviceOrigin,url,apps,revision){
  const urls=allowedUrls(serviceOrigin,url),origins=apps[serviceOrigin]?.origins||[];
  const sealed=await activeSession.store.sealState({version:2,account:activeSession.store.account,serviceOrigin,url,
    cookies:jar.browserCookies(urls),cookieRecords:jar.export().filter(c=>inScope(c,urls)),
    origins,appOrigins:origins,revision,redactions:[account?.username,account?.fingerPrint].filter(Boolean)});
  return sealed.toString('base64');
}
function importLearning(jar,token){
  const cookies=jar.browserCookies(['https://learn.tsinghua.edu.cn/']);
  const env={...process.env};
  if(activeSession?.store?.account)env.THU_LEARN_ACCOUNT=activeSession.store.account;
  try{return JSON.parse(execFileSync(process.env.THU_PYTHON||'python',[path.join(path.dirname(helperPath),'import-session.py')],
    {input:JSON.stringify({cookies,csrf:token}),encoding:'utf8',windowsHide:true,stdio:['pipe','pipe','pipe'],timeout:45000,env}));}
  catch{throw fail('LEARN_PLUGIN_IMPORT_FAILED');}
}
function learningSessionDir(){
  return process.env.THU_LEARN_SESSION_DIR || process.env.OPENTHU_LEARN_SESSION_DIR ||
    (process.env.LOCALAPPDATA ? path.join(process.env.LOCALAPPDATA,'LearnAssistant') : path.join(stateDir,'LearnAssistant'));
}
function learningSignature(){
  const dir=learningSessionDir();
  for(const name of ['session.secure','session.dpapi']){
    try{return crypto.createHash('sha256').update(fs.readFileSync(path.join(dir,name))).digest('hex');}
    catch{/* Try the compatible file name. */}
  }
  return null;
}
function markLearning(){
  const origin='https://learn.tsinghua.edu.cn';
  activeSession.apps[origin]={...(activeSession.apps[origin]||{}),providerSignature:learningSignature(),authentication_state:'AUTHENTICATED',checkedAt:new Date().toISOString()};
}

function collectSecrets(jar, account) {
  const t = credentials.readToken();
  secrets = [account?.username, account?.password, account?.fingerPrint, t?.token,
    ...Object.values(jar.cookies).flat().map(c => c.value)];
}

function decodeHtml(value) {
  return String(value || '').replace(/&amp;/g,'&').replace(/&quot;/g,'"').replace(/&#39;|&apos;/g,"'")
    .replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&nbsp;?/g,' ')
    .replace(/&#(\d+);/g,(_,n)=>String.fromCodePoint(Number(n)));
}

function textOnly(html) {
  return decodeHtml(html.replace(/<!--[\s\S]*?-->/g,' ').replace(/<(script|style|template)\b[^>]*>[\s\S]*?<\/\1>/gi,' ')
    .replace(/<input\b[^>]*>/gi,' ').replace(/<[^>]*>/g,' ')).replace(/\s+/g,' ').trim();
}

function pageResult(response,options={}) {
  const body = response.body || '';
  let json;
  try { json = JSON.parse(body); } catch { /* HTML or text. */ }
  if (json !== undefined) {
    const data=sanitizeJson(json,secrets);
    if(Buffer.byteLength(JSON.stringify(data))>8*1024*1024)throw fail('RESULT_TOO_LARGE_SELECT_NARROWER_SOURCE');
    return { status:response.statusCode>=200&&response.statusCode<300?'JSON_READ_VERIFIED':'HTTP_ERROR', httpStatus:response.statusCode,
      url:safeUrl(response.finalUrl), data };
  }
  const login = loginRequired(response);
  const links = [];
  for (const m of body.matchAll(/<a\b[^>]*href=["']([^"']+)["'][^>]*>([\s\S]*?)<\/a>/gi)) {
    try {
      const target = new URL(decodeHtml(m[1]), response.finalUrl);
      if (!['https:','http:'].includes(target.protocol)) continue;
      const label = textOnly(m[2]);
      if (label) links.push({label:redact(label,secrets).slice(0,100),url:safeUrl(target.href),
        schoolDomain:target.hostname === 'tsinghua.edu.cn' || target.hostname.endsWith('.tsinghua.edu.cn')});
    } catch { /* Skip non-navigation links. */ }
  }
  const title = textOnly(/<title[^>]*>([\s\S]*?)<\/title>/i.exec(body)?.[1] || '');
  const content = textOnly(body);
  const text=redact(content,secrets),offset=Math.max(0,Number(options.offset)||0),limit=options.snapshot?text.length:Math.min(100000,Math.max(1,Number(options.limit)||24000));
  if(Buffer.byteLength(text)+Buffer.byteLength(JSON.stringify(links))>8*1024*1024)throw fail('RESULT_TOO_LARGE_SELECT_NARROWER_SOURCE');
  const jsOnly = /enable javascript|doesn't work properly without javascript|请开启.*javascript/i.test(content) || content.length < 50 && /<script/i.test(body);
  return { status:login?'AUTH_REQUIRED':response.statusCode>=200&&response.statusCode<300?(jsOnly?'BROWSER_REQUIRED':'PAGE_READ_VERIFIED'):'HTTP_ERROR',
    httpStatus:response.statusCode,url:safeUrl(response.finalUrl),title:redact(title,secrets),
    authenticated:login?false:null,maintenance:response.statusCode===503&&/维护|maintenance/i.test(content),
    text:login?'学校要求登录或再次认证。':text.slice(offset,offset+limit),
    totalCharacters:text.length,offset,nextOffset:offset+limit<text.length?offset+limit:null,links:login?[]:links,
    // Internal adapters (registrar tables) parse markup; MCP callers never set it.
    ...(options.html===true&&!login?{html:redact(body,secrets).slice(0,4*1024*1024)}:{}) };
}

async function downloadFile(client,account,input,destination,maxBytes) {
  if(typeof destination!=='string'||!path.isAbsolute(destination))throw fail('ABSOLUTE_DESTINATION_FILE_REQUIRED');
  const target=path.resolve(destination);
  if(target.split(/[\\/]/).some(p=>/^(?:\.codex|\.madmodel-proxy|LearnAssistant|TsinghuaAssistant|credentials|private)$/i.test(p)))
    throw fail('DOWNLOAD_DESTINATION_IS_CREDENTIAL_STORAGE');
  if(fs.existsSync(target))throw fail('DOWNLOAD_TARGET_ALREADY_EXISTS');
  if(/[:<>"|?*]/.test(path.basename(target)))throw fail('INVALID_DESTINATION_FILENAME');
  const budget=Math.min(1024*1024*1024,Math.max(1024,Number(maxBytes)||256*1024*1024));
  let url=assertReadUrl(input).href,res;
  for(let attempt=0;attempt<2;attempt++) {
    for(let hop=0;hop<16;hop++) {
      assertReadUrl(url);
      res=await fetch(url,{headers:{Cookie:client.jar.headerFor(url)},redirect:'manual',signal:AbortSignal.timeout(120000)});
      client.jar.absorb(url,res.headers.getSetCookie());
      if(res.status>=300&&res.status<400&&res.headers.get('location')) {
        const next=new URL(res.headers.get('location'),url).href;
        await res.body?.cancel();assertReadUrl(next);url=next;res=null;continue;
      }
      break;
    }
    if(!res)throw fail('DOWNLOAD_REDIRECT_LIMIT');
    const type=res.headers.get('content-type')||'';
    if(/text\/html/i.test(type)&&!['.html','.htm'].includes(path.extname(target).toLowerCase())) {
      await res.body?.cancel();
      if(attempt===0){await read(client,input,account,true);url=input;continue;}
      throw fail('DOWNLOAD_RETURNED_HTML_NOT_FILE');
    }
    if(!res.ok){await res.body?.cancel();throw fail('DOWNLOAD_HTTP_ERROR');}
    break;
  }
  fs.mkdirSync(path.dirname(target),{recursive:true});
  const temporary=target+'.'+crypto.randomUUID()+'.part';
  const declared=Number(res.headers.get('content-length'));
  if(declared>budget){await res.body?.cancel();throw fail('DOWNLOAD_BYTE_LIMIT');}
  let bytes=0,htmlHead='';const hash=crypto.createHash('sha256'),stream=fs.createWriteStream(temporary,{flags:'wx'});
  let writeFailure=null;stream.on('error',e=>{writeFailure=e;});
  try {
    const reader=res.body.getReader();
    try {
      for(;;) {
        const item=await reader.read();if(item.done)break;
        bytes+=item.value.length;if(bytes>budget)throw fail('DOWNLOAD_BYTE_LIMIT');
        if(htmlHead.length<32768)htmlHead+=Buffer.from(item.value).toString('utf8').slice(0,32768-htmlHead.length);
        hash.update(item.value);
        if(writeFailure)throw writeFailure;
        if(!stream.write(item.value))await once(stream,'drain');
      }
    }finally{try{await reader.cancel();}catch{}}
    const finished=once(stream,'finish');stream.end();await finished;
    if(!bytes)throw fail('DOWNLOAD_EMPTY');
    if(/sm2publicKey|<input[^>]*type=["']password|<title[^>]*>[^<]*(?:登录|认证)/i.test(htmlHead))throw fail('DOWNLOAD_IS_LOGIN_PAGE');
    const extension=path.extname(target).toLowerCase();
    if(extension==='.pdf'&&!htmlHead.slice(0,1024).includes('%PDF-'))throw fail('DOWNLOAD_FILE_SIGNATURE_MISMATCH');
    if(['.zip','.docx','.xlsx','.pptx'].includes(extension)&&!/^PK[\u0003\u0005\u0007]/.test(htmlHead))throw fail('DOWNLOAD_FILE_SIGNATURE_MISMATCH');
    const digest=hash.digest('hex');
    // EXCL prevents an existing file from being overwritten, even if another
    // process created it while the network transfer was in progress.
    fs.copyFileSync(temporary,target,fs.constants.COPYFILE_EXCL);
    const record={status:'DOWNLOADED_VERIFIED',path:target,bytes,sha256:digest,mimeType:res.headers.get('content-type')||'',
      signatureChecked:['.pdf','.zip','.docx','.xlsx','.pptx'].includes(extension),
      url:safeUrl(url),checkedAt:new Date().toISOString()};
    try{fs.appendFileSync(path.join(path.dirname(target),'.thu-assistant-downloads.jsonl'),JSON.stringify(record)+'\n');}
    catch{record.status='DOWNLOADED_VERIFIED_WITH_AUDIT_WARNING';record.auditStatus='MANIFEST_WRITE_FAILED';}
    return record;
  }finally{
    const closed=stream.closed?null:new Promise(resolve=>stream.once('close',resolve));
    stream.destroy();if(closed)await closed;
    try{fs.unlinkSync(temporary);}catch{}
  }
}

async function read(client, url, account, authenticate = true) {
  assertReadUrl(url);
  let response = await auth.requestWithRedirects({url,timeout:20000,rewriteRedirect:tunnelRedirect},client.jar);
  if (authenticate && new URL(response.finalUrl).hostname === 'id.tsinghua.edu.cn' && /sm2publicKey/.test(response.body)) {
    if (!account) throw fail('ACCOUNT_CREDENTIALS_UNAVAILABLE');
    if(activeControl.identityAttempted)throw fail('AUTH_RECOVERY_EXHAUSTED');
    activeControl.identityAttempted=true;
    const logged = await withAuthentication(()=>client.authenticateIdentity(response.finalUrl,
      'https://id.tsinghua.edu.cn/do/off/ui/auth/login/check',account.username,account.password,account.fingerPrint,
      ()=>{throw fail('TWO_FACTOR_REQUIRED');},response));
    let target = logged.redirectUrl;
    if (new URL(target).protocol === 'http:') target = httpHop(client,target);
    response = await auth.requestWithRedirects({url:target,timeout:20000,rewriteRedirect:tunnelRedirect},client.jar);
  }
  // Some campus CAS callbacks return a 200 page with a scripted/meta redirect.
  for (let n=0;n<3;n++) {
    const callbackPage=['id.tsinghua.edu.cn','oauth.tsinghua.edu.cn'].includes(new URL(response.finalUrl).hostname)
      || response.body.length<8000 && textOnly(response.body).length<200;
    const m=/<meta[^>]*http-equiv=["']?refresh["']?[^>]*content=["'][^"']*?url=([^"']+)/i.exec(response.body)
      || (callbackPage?/location\.(?:href|replace)\s*[=(]\s*["']([^"']+)["']/i.exec(response.body):null);
    if (!m) break;
    let next=new URL(decodeHtml(m[1]),response.finalUrl).href;
    if(new URL(next).protocol==='http:')next=httpHop(client,next);
    assertReadUrl(next);
    response=await auth.requestWithRedirects({url:next,timeout:20000,rewriteRedirect:tunnelRedirect},client.jar);
  }
  collectSecrets(client.jar,account);
  return response;
}

// An http-only campus host is reached through the WebVPN /http/ tunnel (the
// session the portal roam already holds); lbredirect stays only as the
// fallback for a target the tunnel helper refuses.
// Redirect hook for page reads: an http campus Location (the registrar and
// course-selection sites send absolute http URLs) stays inside the tunnel.
function tunnelRedirect(url){
  try{const u=new URL(url);if(u.protocol==='http:')return toHttpTunnel(url);}catch{}
  return url;
}
function httpHop(client,url){
  try{return toHttpTunnel(url);}catch{return client.toLbRedirectUrl(url);}
}

// Campus card: read-only JSON endpoints of card.tsinghua.edu.cn.  Only these
// three paths can be posted to; recharge, loss report, limits and password
// endpoints have no route here.
const CARD_PORTAL_ID='2815F1713C4E71AADC36A84055CE273D';
const CARD_READS={
  user:'https://card.tsinghua.edu.cn/login/getUserInfoFromToken',
  info:'https://card.tsinghua.edu.cn/business/getCardUserinfo',
  trades:'https://card.tsinghua.edu.cn/business/querySelfTradeList',
};
async function cardPost(client,name,payload){
  const url=CARD_READS[name];if(!url)throw fail('CARD_OPERATION_UNKNOWN');
  const r=await auth.requestWithRedirects({url,method:'POST',data:JSON.stringify(payload||{}),
    header:{'Content-Type':'application/json;charset=UTF-8',Accept:'application/json'},timeout:20000},client.jar);
  let parsed;try{parsed=JSON.parse(r.body);}catch{throw fail(/^\s*</.test(r.body||'')?'CARD_LOGIN_REQUIRED':'CARD_RESPONSE_INVALID');}
  if(parsed&&parsed.success===true)return parsed.resultData;
  const data=parsed&&parsed.data;
  if(typeof data!=='string'||data.length<=16)throw fail('CARD_RESPONSE_INVALID');
  let inner;
  try{
    const d=crypto.createDecipheriv('aes-128-ecb',Buffer.from(data.slice(0,16),'utf8'),null);
    inner=JSON.parse(Buffer.concat([d.update(Buffer.from(data.slice(16),'base64')),d.final()]).toString('utf8'));
  }catch{throw fail('CARD_RESPONSE_INVALID');}
  if(!inner||inner.success!==true)throw fail('CARD_REQUEST_REJECTED');
  return inner.resultData;
}
const cardNumber=(v,divisor=1)=>{const n=typeof v==='number'?v:typeof v==='string'&&v.trim()?Number(v):NaN;return Number.isFinite(n)?Math.round(n/divisor*100)/100:null;};
const cardText=v=>v==null?null:String(v).slice(0,200);
async function cardSession(client,account){
  try{const u=await cardPost(client,'user');if(u&&u.loginuser)return String(u.loginuser);}catch(e){if(!['CARD_LOGIN_REQUIRED','CARD_REQUEST_REJECTED','CARD_RESPONSE_INVALID'].includes(e.code))throw e;}
  await ensureInfo(client,account);
  let target=await withAuthentication(()=>client.resolveRoamingTarget(CARD_PORTAL_ID,'campus-service',{...account,twoFactorHandler:()=>{throw fail('TWO_FACTOR_REQUIRED');}}));
  if(new URL(target).protocol==='http:')target=toHttpTunnel(target);
  await read(client,target,account,true);
  const u=await cardPost(client,'user');
  if(!u||!u.loginuser)throw fail('CARD_LOGIN_REQUIRED');
  return String(u.loginuser);
}
async function cardRead(client,account,command){
  if(!account)throw fail('ACCOUNT_CREDENTIALS_UNAVAILABLE');
  const user=await cardSession(client,account);
  if(command.operation==='info'){
    const raw=await cardPost(client,'info',{idserial:user})||{};
    const base=raw.baseAccount||{},card=(Array.isArray(raw.cardInfos)&&raw.cardInfos[0])||{};
    return {status:'CARD_READ_VERIFIED',operation:'info',
      balance_yuan:cardNumber(base.balance,100),card_status:cardText(card.accstatus),
      last_transaction_at:cardText(card.lasttxdate),
      daily_limit_yuan:cardNumber(card.maxconstolamt,100),single_limit_yuan:cardNumber(card.maxconsamt,100),
      department:cardText(raw.departname),valid_until:cardText(raw.validatevalue)};
  }
  if(command.operation==='transactions'){
    const day=/^\d{4}-\d{2}-\d{2}$/;
    if(!day.test(command.start||'')||!day.test(command.end||'')||command.start>command.end)throw fail('CARD_INVALID_RANGE');
    if((Date.parse(command.end)-Date.parse(command.start))/86400000>366)throw fail('CARD_INVALID_RANGE');
    const raw=await cardPost(client,'trades',{idserial:user,starttime:command.start,endtime:command.end,tradetype:'-1',pageSize:10000,pageNumber:0})||{};
    const rows=Array.isArray(raw.rows)?raw.rows:[];
    return {status:'CARD_READ_VERIFIED',operation:'transactions',start:command.start,end:command.end,
      total:typeof raw.total==='number'?raw.total:rows.length,
      items:rows.map(t=>({id:cardText(t&&t.id),time:cardText(t&&t.txdate),amount_yuan:cardNumber(t&&t.txamt,100),
        balance_yuan:cardNumber(t&&t.balance,100),merchant:cardText(t&&t.mername),place:cardText(t&&t.meraddr),
        kind:cardText(t&&t.txname),summary:cardText(t&&t.summary)}))};
  }
  throw fail('CARD_OPERATION_UNKNOWN');
}

// Keepalive: touch each site with the stored cookies so its idle timer
// restarts.  It never submits the password: reads run with authenticate=false,
// so an expired unified-auth session is reported, not recovered.  A still-valid
// id.tsinghua session may reissue a ticket on its own through the redirects.
// Course selection (zhjwxk) is not here: its entry xklogin.do always sends the
// browser to its own unified-auth password form, so it cannot be touched
// without submitting the password.  The WebVPN session it runs inside is kept
// warm by the info read.
const KEEPALIVE_TARGETS=Object.freeze([
  Object.freeze({id:'info',url:'https://info.tsinghua.edu.cn/f/info/gxfw_fg/common/index',webvpn:true}),
]);
function keepaliveState(response){
  if(response.statusCode===503&&/维护|maintenance/i.test(String(response.body||'')))return 'MAINTENANCE';
  const state=authenticationState(response,'https://info.tsinghua.edu.cn').authentication_state;
  return state==='AUTHENTICATED'?'ALIVE':['LOGIN_REQUIRED','EXPIRED'].includes(state)?'LOGIN_REQUIRED':
    response.statusCode>=200&&response.statusCode<300?'TOUCHED_UNVERIFIED':'HTTP_ERROR';
}
async function keepalive(client,account){
  const rows=[];
  for(const target of KEEPALIVE_TARGETS){
    activeControl.signal?.throwIfAborted();
    try{
      const url=target.webvpn?toTunnel(target.url):toHttpTunnel(target.url);
      const response=await read(client,url,account,false);
      rows.push({id:target.id,state:keepaliveState(response),http_status:response.statusCode,
        final_path:targetPath(response.finalUrl).slice(0,120)});
    }catch(error){
      if(error?.name==='AbortError'||activeControl.signal?.aborted)throw error;
      rows.push({id:target.id,state:'ERROR',error:errorRecord(error).code});
    }
  }
  return rows;
}

async function ensureInfo(client,account) {
  if(!account)throw fail('ACCOUNT_CREDENTIALS_UNAVAILABLE');
  await withAuthentication(()=>client.ensureWebVpnSession(account.username,account.password,account.fingerPrint,()=>{throw fail('TWO_FACTOR_REQUIRED');}));
}

// The info portal's /b/ data endpoints only answer inside the WebVPN portal
// session and require its _csrf token (OneTHU info-lib does the same).  The
// token is attached here, never by the caller, and safeUrl/redact strip it.
async function infoPortalUrl(client,account,input,authenticate) {
  if(!authenticate||typeof auth.INFO_PREFIX!=='string')return input;
  let u,prefix;try{u=new URL(input);prefix=new URL(auth.INFO_PREFIX);}catch{return input;}
  const viaPrefix=u.host===prefix.host&&u.pathname.startsWith(prefix.pathname+'/b/');
  const direct=u.hostname==='info.tsinghua.edu.cn'&&u.pathname.startsWith('/b/');
  if(!(viaPrefix||direct))return input;
  await ensureInfo(client,account);
  if(!client.portalCsrf)client.portalCsrf=await withAuthentication(()=>client.readPortalCsrf());
  if(!client.portalCsrf)throw fail('PORTAL_CSRF_UNAVAILABLE');
  u.searchParams.set('_csrf',client.portalCsrf);
  return direct?auth.INFO_PREFIX+u.pathname+u.search:u.href;
}

async function portalPost(client,endpoint,data) {
  if(!['getAppList','getAppSize'].includes(endpoint))throw fail('READ_ENDPOINT_NOT_REGISTERED');
  const r=await auth.requestWithRedirects({url:auth.INFO_PREFIX+'/b/yyfw/vyyfwxx/info/portal_fg/common/'+endpoint+
    '?_csrf='+encodeURIComponent(client.portalCsrf),method:'POST',data:JSON.stringify(data),
    header:{'Content-Type':'application/json;charset=utf-8'},timeout:20000},client.jar);
  if(r.statusCode===429)throw fail('RATE_LIMITED');
  if(r.statusCode===403)throw fail('FORBIDDEN');
  if(r.statusCode===401||loginRequired(r))throw fail('AUTH_REQUIRED');
  if(r.statusCode===503&&/维护|maintenance/i.test(r.body))throw fail('MAINTENANCE');
  let j;try{j=JSON.parse(r.body);}catch{throw fail('PORTAL_NOT_JSON');}
  if(r.statusCode!==200||j.result!=='success'||j.success===false)throw fail('PORTAL_DIRECTORY_FAILED');
  return j.object;
}

async function discover(client,account) {
  await ensureInfo(client,account);
  const total=parseCount(await portalPost(client,'getAppSize',{currentPage:1,ywlbmArray:[]}));
  const apps=new Map();let invalidIds=0;
  const paging=await collectPages(total,async page=>{
    const data=await portalPost(client,'getAppList',{currentPage:page,ywlbmArray:[]});
    if(!Array.isArray(data?.list)||data.list.some(g=>!Array.isArray(g.item)))throw fail('PORTAL_SCHEMA_CHANGED');
    return data.list.flatMap(g=>g.item);
  });
  const rowCount=paging.items.length;
    for(const item of paging.items) {
      const validId=/^[a-f0-9]{32}$/i.test(item.yyfwid||'');
      if(!validId)invalidIds++;
      let entry='';try{const u=new URL(decodeHtml(item.href));if(['https:','http:'].includes(u.protocol))entry=safeUrl(u.href);}catch{}
      const key=validId?item.yyfwid:crypto.createHash('sha256').update(String(item.yyfwmc)+String(item.href)).digest('hex').slice(0,24);
      apps.set(key,{id:(validId?'portal:':'directory:')+key,name:textOnly(item.yyfwmc||''),...(validId?{roaming_id:item.yyfwid}:{}),
        entry_url:entry,category:textOnly(item.ywlbmc||item.fwejlbmc_xs||''),department:textOnly(item.fzbmmc||''),
        description:redact(textOnly(item.yyfwjs||''),secrets).slice(0,700),source:'https://info.tsinghua.edu.cn/f/info/portal_fg/student/yyfwxxindex',
        capability:'DISCOVERED_NOT_BUSINESS_VERIFIED'});
    }
  const warnings=[...paging.warnings];
  if(rowCount!==apps.size)warnings.push('DUPLICATE_DIRECTORY_IDS');
  if(invalidIds)warnings.push('INVALID_ROAMING_IDS');
  return {status:'DIRECTORY_READ_VERIFIED',expected:total,rowCount,count:apps.size,duplicateCount:rowCount-apps.size,
    invalidRoamingIds:invalidIds,complete:paging.complete&&warnings.length===0,warnings,pages:paging.pages,missing_pages:paging.missing_pages,page_errors:paging.page_errors,
    checkedAt:new Date().toISOString(),services:[...apps.values()]};
}

async function modelToken(client,account,rejected){
 const modelOrigin='https://madmodel.cs.tsinghua.edu.cn';
      const tokenHash=t=>crypto.createHash('sha256').update(String(t?.token||'')).digest('hex');
      const valid=t=>t&&t.expiresAt>Date.now()&&activeSession.apps[modelOrigin]?.tokenHash===tokenHash(t);
      async function getToken(rejected){
        const token=credentials.readToken();
        if(!rejected&&valid(token))return token;
        return withAuthentication(async()=>{
          const current=credentials.readToken();
          if(valid(current)&&(!rejected||current.token!==rejected))return current;
          if(!account)throw fail('ACCOUNT_CREDENTIALS_UNAVAILABLE');
          const fresh=await client.getMadModelToken({...account,twoFactorHandler:()=>{throw fail('TWO_FACTOR_REQUIRED');}});
          credentials.writeToken(fresh.token,fresh.expiresAt,fresh.cookie);
          activeSession.apps[modelOrigin]={...(activeSession.apps[modelOrigin]||{}),tokenHash:tokenHash(fresh),authentication_state:'TOKEN_ISSUED',checkedAt:new Date().toISOString()};
          return fresh;
        });
      }

 return getToken(rejected);
}

async function main(command,control={}) {
  const originalFetch=globalThis.fetch;
  activeControl=control;
  globalThis.fetch=(url,options={})=>{
    validateUrl(String(url));control.signal?.throwIfAborted();
    const signal=control.signal?(options.signal?AbortSignal.any([options.signal,control.signal]):control.signal):options.signal;
    return originalFetch(url,{...options,signal});
  };
  try {
    if(command.command==='login'&&command.force)authGate.reset();
    const account=credentials.readAccount();
    const persist=!['action_identity','unseal_browser_state'].includes(command.command)&&
      !(command.command==='read'&&command.authenticate===false);
    const legacyDpapi=(process.platform==='win32'||process.env.THU_SESSION_ALLOW_LEGACY==='1')?helper.dpapi:null;
    const store=new SessionStore({dir:stateDir,account,dpapi:legacyDpapi,legacyDpapi:helper.dpapi,
      crypto:secureCrypto,platform:process.platform,allowLegacy:!!legacyDpapi,locks,atomicWrite,currentAccount:credentials.readAccount});
    const base=await store.load({...control,required:persist}),jar=new CampusCookies(base.cookies),client=new auth.MadmodelAuthClient(jar);
    activeSession={store,base,jar,apps:structuredClone(base.apps)};
    // HTTP-only campus hosts are addressed through the WebVPN /http/ tunnel.
    const httpsInput=value=>value&&/^http:/i.test(String(value))?toHttpTunnel(value):value;
    let serviceOrigin=new URL(command.service_origin||httpsInput(command.landing_url)||httpsInput(command.url)||
      (['model','models'].includes(command.command)?'https://madmodel.cs.tsinghua.edu.cn/':command.command==='login'?'https://learn.tsinghua.edu.cn/':'https://info.tsinghua.edu.cn/')).origin;
    validateUrl(serviceOrigin);
    collectSecrets(jar,account);
    let result;
    if(command.command==='import_browser_state') {
      let data;
      if(command.state&&typeof command.state==='object')data=command.state;
      else data=await store.unsealState(Buffer.from(String(command.sealedState||''),'base64'));
      let bootstrap;
      try{bootstrap=await store.unsealState(Buffer.from(String(data.syncToken||''),'base64'));}
      catch{throw fail('BROWSER_SYNC_TOKEN_INVALID');}
      const synced=browserSync(jar,data,bootstrap,store.account,activeSession.apps);
      serviceOrigin=bootstrap.serviceOrigin;
      result={status:'BROWSER_SESSION_ENCRYPTED',importedCookies:data.cookies.length,
        stateFormat:store.backend,
        syncToken:(await store.sealState({...synced,revision:activeSession.base.revision})).toString('base64')};
    } else if(command.command==='unseal_browser_state') {
      const data=await store.unsealState(Buffer.from(String(command.sealedState||''),'base64'));
      result={state:data,stateFormat:store.backend};
    } else if(command.command==='action_identity') {
      result={account_id:store.account,storage_backend:store.backend};
    } else if(command.command==='ensure_learn_session') {
      const origin='https://learn.tsinghua.edu.cn',signature=learningSignature();
      if(!signature||activeSession.apps[origin]?.providerSignature!==signature){
        if(!account)throw fail('ACCOUNT_CREDENTIALS_UNAVAILABLE');
        const token=await withAuthentication(()=>helper.learnSession(client,account,false));
        importLearning(jar,token);markLearning();
      }
      result={status:'LEARN_PROVIDER_BOUND_TO_ACCOUNT'};
    } else if(command.command==='login') {
      await ensureInfo(client,account);
      const token=await withAuthentication(()=>helper.learnSession(client,account,!!command.force));
      const imported=importLearning(jar,token);
      markLearning();
      result={status:'AUTHENTICATED',info:true,learn:imported.freshProviderAuthenticated,courseCount:imported.courseCount};
    } else if(command.command==='discover') result=await discover(client,account);
    else if(command.command==='download')result=await downloadFile(client,account,command.url,command.destination,command.max_bytes);
    else if(command.command==='models'||command.command==='model'&&process.env.THU_MODEL_READ!=='0') {
      if(process.env.THU_MODEL_READ==='0')throw fail('MODEL_EXTENSION_DISABLED');
      const service=require('./models'),config=up('./config');
      const directory=await service.catalog({cached:activeSession.apps[service.ORIGIN]?.modelCatalog,
        refresh:!!command.refresh,parseModelList:up('./core/model-discovery').parseModelList,signal:control.signal});
      if(directory.freshness!=='STALE')
        activeSession.apps[service.ORIGIN]={...(activeSession.apps[service.ORIGIN]||{}),modelCatalog:directory};
      if(command.command==='models')result=directory;
      else result=await service.generate({command,directory,configuredModel:config.model,
        getToken:async rejected=>{const t=await modelToken(client,account,rejected);collectSecrets(jar,account);return t;},
        createClient:()=>up('./core/upstream-client').createUpstreamClient({...config,
          upstream:auth.MADMODEL_VPN_PREFIX+'/v1/chat/completions',tunnelMode:true,
          upstreamHeaderTimeout:90000,streamIdleTimeout:90000,streamTotalTimeout:180000}),
        applyThinking:up('./core/thinking').applyThinking,signal:control.signal,progress:control.progress,
        redact:value=>redact(value,secrets)});
    }
    else if(command.command==='model') {
      const getToken=rejected=>modelToken(client,account,rejected);
      let t=await getToken(),response,output='',started=false,refreshed=false;
      const config=up('./config'),{createUpstreamClient}=up('./core/upstream-client');
      const signal=control.signal?AbortSignal.any([control.signal,AbortSignal.timeout(180000)]):AbortSignal.timeout(180000);
      for(let attempt=0;attempt<2;attempt++){
        collectSecrets(jar,account);
        response=await createUpstreamClient({...config,upstream:auth.MADMODEL_VPN_PREFIX+'/v1/chat/completions',tunnelMode:true,
          upstreamHeaderTimeout:90000,streamIdleTimeout:90000,streamTotalTimeout:180000}).request({token:t.token,cookie:t.cookie,
          signal,payload:{model:command.model||config.model,
            messages:[{role:'user',content:String(command.prompt||'')}],stream:true,
            max_tokens:Math.min(8192,Math.max(1,Number(command.max_tokens)||1024)),chat_template_kwargs:{thinking:false}},
          onOpen:()=>{started=true;},onChunk:o=>{started=true;output+=o?.choices?.[0]?.delta?.content||'';}});
        if(attempt===0&&shouldRetryModel(response,started)){t=await getToken(t.token);refreshed=true;continue;}
        break;
      }
      if(response.type==='completion')output=response.body?.choices?.[0]?.message?.content||'';
      if(response.type==='upstream-error'&&response.status===401)throw fail('MODEL_AUTH_REJECTED');
      if(response.type==='upstream-error'&&response.status===403)throw fail('MODEL_FORBIDDEN');
      if(!['stream','completion'].includes(response.type)||!output.trim())throw fail('MODEL_'+response.type.toUpperCase().replace(/-/g,'_'));
      result={status:'GENERATION_VERIFIED',model:command.model||config.model,content:redact(output,secrets),usage:response.usage||null,authentication_state:'AUTHENTICATED',refreshed};
    } else if(command.command==='keepalive') {
      result={status:'KEEPALIVE_CHECKED',checked_at:new Date().toISOString(),targets:await keepalive(client,account)};
    } else if(command.command==='card') {
      result=await cardRead(client,account,command);
    } else if(['read','browser_state'].includes(command.command)) {
      let url=httpsInput(command.url);
      if(command.roaming_id) {
        if(command.authenticate===false)throw fail('ROAMING_REQUIRES_AUTHENTICATION');
        if(!/^[a-f0-9]{32}$/i.test(command.roaming_id))throw fail('INVALID_SERVICE_ID');
        await ensureInfo(client,account);
        url=await withAuthentication(()=>client.resolveRoamingTarget(command.roaming_id,'campus-service',{...account,twoFactorHandler:()=>{throw fail('TWO_FACTOR_REQUIRED');}}));
        // HTTP-only targets: stay inside the WebVPN session the roam just used.
        if(new URL(url).protocol==='http:')url=toHttpTunnel(url);
      }
      url=await infoPortalUrl(client,account,url,command.authenticate!==false);
      validateUrl(url);
      if(command.via_webvpn) {if(command.authenticate!==false)await ensureInfo(client,account);url=toTunnel(url);}
      const readClient=command.authenticate===false?new auth.MadmodelAuthClient(new CampusCookies()):client;
      let response=await read(readClient,url,account,command.authenticate!==false);
      let state=authenticationState(response,serviceOrigin);
      if(command.authenticate!==false&&['EXPIRED','LOGIN_REQUIRED'].includes(state.authentication_state)&&!activeControl.identityAttempted){
        activeControl.recoveryAttempted=true;
        if(serviceOrigin==='https://learn.tsinghua.edu.cn'){
          if(!account)throw fail('ACCOUNT_CREDENTIALS_UNAVAILABLE');
          const token=await withAuthentication(()=>helper.learnSession(client,account,true));
          importLearning(jar,token);
          markLearning();
        }else if(command.via_webvpn||command.roaming_id){
          await ensureInfo(client,account);
        }else{
          // Only follow this app's own official entry; never invent a login API.
          await read(client,serviceOrigin+'/',account,true);
        }
        response=await read(client,url,account,false);
      }
      // Registrar / dorm pages keep their own session behind WebVPN.  A known
      // signed-out answer runs that site's sign-in hop once, then re-reads.
      const hop=command.authenticate!==false&&!activeControl.hostSignIn?signInHop(response.finalUrl,response.body):null;
      if(hop){
        activeControl.hostSignIn=true;
        if(hop.kind==='roaming'){
          await ensureInfo(client,account);
          let target=await withAuthentication(()=>client.resolveRoamingTarget(hop.roaming_id,'campus-service',{...account,twoFactorHandler:()=>{throw fail('TWO_FACTOR_REQUIRED');}}));
          if(new URL(target).protocol==='http:')target=toHttpTunnel(target);
          await read(client,target,account,false);
        }else await read(client,hop.url,account,true);
        response=await read(client,url,account,false);
      }
      // A SPA callback may still need its ticket in JS. Do not discard that
      // callback by replacing it with the service's ordinary landing URL.
      if(command.landing_url && !['BROWSER_REQUIRED','AUTH_REQUIRED'].includes(pageResult(response).status)) {
        // Registrar apps (zhjw.cic) are HTTP-only: read them via the WebVPN tunnel.
        let landingInput=String(command.landing_url);
        const httpLanding=new URL(landingInput).protocol==='http:';
        if(httpLanding)landingInput=toHttpTunnel(landingInput);
        const landing=assertReadUrl(landingInput);
        // A registrar entry (j_acegi_login.do) only works with the roam ticket;
        // once the roam has landed on that tunneled host, re-entering without
        // the ticket ends at sso_fail.jsp. Keep the page the roam produced.
        const tunnelHost=x=>{try{const u=new URL(x);return u.host+'/'+u.pathname.split('/').slice(1,3).join('/');}catch{return '';}};
        const roamLanded=httpLanding&&tunnelHost(response.finalUrl)===tunnelHost(landing.href);
        if(!roamLanded&&safeUrl(response.finalUrl)!==safeUrl(landing.href))response=await read(readClient,landing.href,account,command.authenticate!==false);
      }
      result=pageResult(response,command);
      state=authenticationState(response,serviceOrigin);
      Object.assign(result,state,{checked_at:new Date().toISOString(),reason:state.reason,public_read:command.authenticate===false});
      if(state.authentication_state==='AUTHENTICATED')activeSession.apps[serviceOrigin]={...(activeSession.apps[serviceOrigin]||{}),checkedAt:result.checked_at,authentication_state:state.authentication_state};
      if(command.command==='browser_state') {
        result={status:result.status,stateFormat:store.backend,
          sealedState:await sealBrowser(jar,account,serviceOrigin,response.finalUrl,activeSession.apps,activeSession.base.revision)};
      }
    } else throw fail('UNKNOWN_COMMAND');
    try {
      control.signal?.throwIfAborted();
      if(persist) await store.commit(activeSession.base,jar,activeSession.apps,control);
    } catch(error) {
      if(command.command==='model'&&result?.model)error.modelEvidence={...result,automatic_replay:false};
      throw error;
    }
    return result;
  } finally {globalThis.fetch=originalFetch;activeControl={};activeSession=null;secrets=[];}
}

if(require.main===module && process.argv.includes('--stdio')) {
  const queue=new SerialQueue(main,message=>process.stdout.write(JSON.stringify(message)+'\n'));
  const shutdown=()=>{
    if(queue.closed)return;
    const deadline=Date.now()+10000;
    const check=()=>{
      if(!queue.active&&queue.queue.length===0||Date.now()>=deadline){
        queue.close();try{secureCrypto?.close();}catch{}
        return;
      }
      setTimeout(check,20);
    };
    check();
  };
  let buffer='';process.stdin.setEncoding('utf8');
  process.stdin.on('data',part=>{
    buffer+=part;
    for(;;){
      const end=buffer.indexOf('\n');if(end<0)break;
      if(end>2*1024*1024){shutdown();process.exitCode=1;process.stdin.destroy();return;}
      const line=buffer.slice(0,end);buffer=buffer.slice(end+1);
      try{queue.accept(JSON.parse(line));}catch{/* Never echo malformed input. */}
    }
    if(buffer.length>2*1024*1024){shutdown();process.exitCode=1;process.stdin.destroy();}
  });
  process.stdin.on('end',shutdown);
  process.stdin.on('error',shutdown);
  process.stdout.on('error',()=>{shutdown();process.exitCode=1;process.stdin.destroy();});
} else if(require.main===module) {
  let raw='';process.stdin.setEncoding('utf8');
  process.stdin.on('data',part=>{raw+=part;if(raw.length>1024*1024){process.exitCode=1;process.stdin.destroy();}});
  process.stdin.on('end',()=>Promise.resolve().then(()=>main(JSON.parse(raw))).then(result=>{
    process.stdout.write(JSON.stringify({ok:true,result})+'\n');
  }).catch(error=>{const code=typeof error.code==='string'&&/^[A-Z_]+$/.test(error.code)?error.code:
    error.name==='TimeoutError'?'NETWORK_TIMEOUT':'CAMPUS_ACCESS_FAILED';
    process.stdout.write(JSON.stringify({ok:false,error:{code}})+'\n');process.exitCode=1;})
    .finally(()=>{try{secureCrypto?.close();}catch{}}));
}
module.exports={pageResult,downloadFile,main};
