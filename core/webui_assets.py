"""通用 Web 控制台前端：单文件 HTML/CSS/JS，零外部依赖。

主题使用语义 CSS 变量，支持浅色/深色；不内置任何业务系统文案，
动作与结果名称由事件表原样展示，二次开发时可在前端 ACTION_LABEL 中补充。
"""
from __future__ import annotations

LOGIN_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>登录 · AccountFlow</title>
<style>
:root{--bg:#f6f7f9;--surface:#fff;--border:#e3e6eb;--text:#1c2026;--muted:#6b7280;--accent:#2563eb;--ok:#15803d;--err:#dc2626}
@media(prefers-color-scheme:dark){:root{--bg:#111318;--surface:#1a1d24;--border:#2b303a;--text:#e8ebf0;--muted:#9aa3b2;--accent:#60a5fa;--ok:#4ade80;--err:#f87171}}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--text);font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
.card{width:min(360px,92vw);padding:32px;background:var(--surface);border:1px solid var(--border);border-radius:12px;box-shadow:0 8px 28px rgba(0,0,0,.06)}
h1{margin:0 0 6px;font-size:20px}p{margin:0 0 20px;color:var(--muted)}label{display:block;margin:12px 0 4px;font-size:13px;color:var(--muted)}
input{width:100%;padding:9px 11px;border:1px solid var(--border);border-radius:7px;background:var(--bg);color:var(--text);font:inherit}
button{margin-top:18px;width:100%;padding:9px;border:0;border-radius:7px;background:var(--accent);color:#fff;font:inherit;cursor:pointer}
.msg{margin-top:12px;color:var(--err);min-height:18px;font-size:13px}
</style></head><body><form class="card" id="f"><h1>账号自动维护控制台</h1><p>请输入管理员账号登录</p>
<label>账号</label><input name="username" autocomplete="username" required>
<label>密码</label><input name="password" type="password" autocomplete="current-password" required>
<button type="submit">登录</button><div class="msg" id="m"></div></form>
<script>document.getElementById('f').onsubmit=async e=>{e.preventDefault();const d=Object.fromEntries(new FormData(e.target));
const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(d)});
if(r.ok)location.href='/';else document.getElementById('m').textContent=(await r.json()).error||'登录失败';};</script></body></html>"""

APP_HTML = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>__APP_TITLE__</title>
<style>
:root{--bg:#f6f7f9;--surface:#fff;--surface-2:#f0f2f5;--border:#e3e6eb;--text:#1c2026;--muted:#6b7280;
--accent:#2563eb;--ok:#15803d;--err:#dc2626;--warn:#b45309;--info:#0369a1;--shadow:0 2px 10px rgba(0,0,0,.04)}
@media(prefers-color-scheme:dark){:root{--bg:#111318;--surface:#1a1d24;--surface-2:#222630;--border:#2b303a;
--text:#e8ebf0;--muted:#9aa3b2;--accent:#60a5fa;--ok:#4ade80;--err:#f87171;--warn:#fbbf24;--info:#38bdf8;--shadow:none}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:13px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
a{color:var(--accent)}header{display:flex;align-items:center;gap:14px;padding:14px 24px;background:var(--surface);border-bottom:1px solid var(--border)}
header b{font-size:15px}header .sp{flex:1}button,.btn{padding:6px 12px;border:1px solid var(--border);border-radius:6px;background:var(--surface);color:var(--text);font:inherit;cursor:pointer;text-decoration:none}
button:hover,.btn:hover{border-color:var(--accent)}button.primary{background:var(--accent);color:#fff;border-color:var(--accent)}
main{max-width:1320px;margin:0 auto;padding:20px 24px 40px;display:grid;gap:18px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:14px 16px;box-shadow:var(--shadow)}
.card .k{color:var(--muted);font-size:12px}.card .v{font-size:24px;font-weight:650;margin-top:4px;font-variant-numeric:tabular-nums}
section{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:16px;box-shadow:var(--shadow)}
h2{margin:0 0 12px;font-size:14px;font-weight:650;display:flex;align-items:center;gap:8px}
h2 .sub{font-weight:400;color:var(--muted);font-size:12px}
.bar{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px;align-items:center}
input,select{padding:6px 9px;border:1px solid var(--border);border-radius:6px;background:var(--bg);color:var(--text);font:inherit}
table{width:100%;border-collapse:collapse;font-size:12.5px}th,td{padding:8px 10px;border-bottom:1px solid var(--border);text-align:left;vertical-align:top}
th{color:var(--muted);font-weight:500;white-space:nowrap}td{overflow-wrap:anywhere}
.badge{display:inline-block;padding:1px 7px;border-radius:10px;font-size:11px;background:var(--surface-2);color:var(--muted)}
.badge.ok{color:var(--ok)}.badge.failed,.badge.error{color:var(--err)}.badge.waiting{color:var(--warn)}.badge.preview{color:var(--info)}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
#logs{height:280px;overflow:auto;background:var(--bg);border:1px solid var(--border);border-radius:7px;padding:8px;font:12px/1.65 ui-monospace,SFMono-Regular,Menlo,monospace}
#logs div{white-space:pre-wrap;overflow-wrap:anywhere}.lv{display:inline-block;width:62px;color:var(--muted)}
.lv.ERROR,.lv.CRITICAL{color:var(--err)}.lv.WARNING{color:var(--warn)}.lv.DEBUG{color:var(--info)}
.drawer{position:fixed;inset:0;background:rgba(0,0,0,.35);display:none;justify-content:flex-end;z-index:20}
.drawer.open{display:flex}.drawer .panel{width:min(480px,94vw);height:100%;overflow:auto;background:var(--surface);padding:20px;border-left:1px solid var(--border)}
.field{margin:12px 0}.field label{display:block;margin-bottom:4px;color:var(--muted);font-size:12px}.field .hint{color:var(--muted);font-size:11px;margin-top:3px}
.field input,.field select,.field textarea{width:100%}.group{margin:18px 0 8px;font-weight:650;color:var(--accent);font-size:12px}
.tabs{display:flex;gap:6px}.tabs button.active{border-color:var(--accent);color:var(--accent)}
.badge.clickable{cursor:pointer;border:1px solid transparent}.badge.clickable:hover{border-color:var(--accent)}
.badge.dep-ok{color:var(--ok);background:transparent}.badge.dep-expired{color:var(--err);background:transparent}
.badge.dep-refreshing{color:var(--warn);background:transparent}
.dep-item{padding:14px;border:1px solid var(--border);border-radius:8px;margin-bottom:12px;background:var(--bg)}
.dep-item h3{margin:0 0 6px;font-size:14px}.dep-item .msg{color:var(--muted);margin-bottom:8px}
.dep-item .hint{color:var(--muted);font-size:12px}.dep-code{font:600 18px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace;letter-spacing:.08em;color:var(--accent)}
.dep-item a{word-break:break-all}
.dep-banner{display:none;align-items:center;gap:12px;padding:11px 14px;border-radius:8px;
  border:1px solid var(--err);background:var(--surface);color:var(--err)}
.dep-banner.show{display:flex}.dep-banner.warn{border-color:var(--warn);color:var(--warn)}
.dep-banner>span{flex:1;min-width:0}
.watch-box{border:1px solid var(--border);border-radius:8px;margin-bottom:14px;padding:10px 14px}
.watch-head{display:flex;align-items:center;gap:10px;margin-bottom:6px;font-size:12px}
.watch-head .sub{color:var(--muted);font-weight:400}
.watch{list-style:none;margin:0;padding:0}
.watch li{display:flex;align-items:center;gap:8px;padding:5px 0;border-top:1px solid var(--border);font-size:12px;white-space:nowrap;overflow:hidden}
.watch li:first-child{border-top:0}
.watch .wt{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--muted);font-size:11px}
.watch .wn{font-weight:600}
.watch .wa{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;color:var(--muted)}
.watch .wr{padding:1px 7px;border-radius:10px;font-size:11px;background:var(--surface-2);color:var(--muted)}
.watch .wr.failed,.watch .wr.error{color:var(--err)}.watch .wr.waiting{color:var(--warn)}
.watch button{padding:2px 8px;font-size:11px}
</style></head><body>
<header><b>__APP_TITLE__ · 运维控制台</b><span class="sp"></span>
<button class="badge clickable" id="btnDeps" title="外部依赖登录态">登录态检查中</button>
<span class="badge" id="mode"></span><button id="btnSettings">设置</button><button id="btnLogout">退出</button></header>
<main>
<div class="dep-banner" id="depBanner"><span id="depBannerText"></span>
<button class="primary" id="btnDepLogin">立即登录</button><button id="btnDepMore">查看详情</button></div>
<div class="cards" id="cards"></div>
<section><h2>运行概览 <span class="sub" id="trendSub"></span></h2>
<div class="watch-box"><div class="watch-head"><b>需要关注</b><span class="sub" id="watchHint">最近失败 / 等待中</span></div>
<ul class="watch" id="watchList"></ul></div>
<div class="bar">
<button data-tab="events" class="active">事件明细</button><button data-tab="logs">实时日志</button><button data-tab="queue">延迟队列</button>
<span class="sp"></span><a class="btn" id="btnExport" href="/api/export.csv">导出 CSV</a></div>
<div id="tabEvents"><div class="bar">
<input id="fStart" type="date" placeholder="开始日期"><input id="fEnd" type="date" placeholder="结束日期">
<select id="fResult"><option value="">全部结果</option><option value="ok">成功</option><option value="failed">失败</option><option value="skipped">跳过</option><option value="preview">预览</option><option value="waiting">等待中</option></select>
<input id="fAction" placeholder="动作名，如 create"><input id="fQ" placeholder="申请人 / 账号 / 关键字">
<button id="btnQuery">筛选</button><button id="btnReset">重置</button></div>
<div style="overflow:auto"><table><thead><tr><th>时间</th><th>工单</th><th>申请人</th><th>账号</th><th>动作</th><th>结果</th><th>说明</th></tr></thead><tbody id="tbody"></tbody></table></div></div>
<div id="tabLogs" style="display:none"><div class="bar">
<select id="logLevel"><option value="">全部级别</option><option>DEBUG</option><option>INFO</option><option>WARNING</option><option>ERROR</option></select>
<input id="logQ" placeholder="日志关键字"><button id="btnClearLog">清屏</button><span class="badge" id="logState">增量跟随</span></div>
<div id="logs"></div></div>
<div id="tabQueue" style="display:none"><div style="overflow:auto"><table><thead><tr><th>任务</th><th>类型</th><th>员工</th><th>状态</th><th>到期</th><th>创建</th></tr></thead><tbody id="qbody"></tbody></table></div></div>
</section></main>
<div class="drawer" id="drawer"><div class="panel"><h2>运行期设置 <span class="sub">存 SQLite，不改 config.yaml</span></h2>
<div id="settingsBody"></div><div class="bar" style="margin-top:18px"><button class="primary" id="btnSaveSettings">保存</button><button id="btnResetSettings">恢复默认</button></div></div></div>
<div class="drawer" id="depDrawer"><div class="panel"><h2>外部依赖登录态 <span class="sub">过期时在此完成授权</span></h2>
<div id="depsBody"></div></div></div>
<script>
const $=id=>document.getElementById(id), esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const api=(u,o)=>fetch(u,o).then(r=>{if(r.status===401)location.href='/login';return r.json()});
let logOffset=0,logInode=0,logTimer=null,tab='events';
const filters=JSON.parse(localStorage.getItem('accountflow_filters')||'{}');
function persist(){localStorage.setItem('accountflow_filters',JSON.stringify(filters));}
function fillFilters(){$('fStart').value=filters.start||'';$('fEnd').value=filters.end||'';$('fResult').value=filters.result||'';$('fAction').value=filters.action||'';$('fQ').value=filters.q||'';}
function readFilters(){filters.start=$('fStart').value;filters.end=$('fEnd').value;filters.result=$('fResult').value;filters.action=$('fAction').value.trim();filters.q=$('fQ').value.trim();persist();refresh();}
function qs(o){return new URLSearchParams(Object.entries(o).filter(([,v])=>v!==''&&v!=null)).toString();}
let watchView='active';
async function watchAction(url,body){
  const d=await api(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  if(!d.ok){alert(d.error||'操作失败');return;}
  await refreshWatch();
}
async function refreshWatch(){
  const d=await api('/api/watch?limit=6'),items=d.items||[],closed=d.dismissed||[];
  const hint=$('watchHint'),ul=$('watchList');
  hint.innerHTML=watchView==='closed'
    ?`已人工闭环 ${closed.length} 条 · <a href="#" id="watchBack">返回待处理</a>`
    :`最近失败 / 等待中`+(closed.length?` · <a href="#" id="watchClosed">已闭环 ${closed.length}</a>`:'');
  const back=$('watchBack'),cl=$('watchClosed');
  if(back)back.onclick=e=>{e.preventDefault();watchView='active';refreshWatch();};
  if(cl)cl.onclick=e=>{e.preventDefault();watchView='closed';refreshWatch();};
  const list=watchView==='closed'?closed:items;
  ul.innerHTML=list.length?list.map(r=>watchView==='closed'
    ?`<li><span class="wt">${esc((r.dismissed_at||'').slice(5,16))}</span><span class="wn">已闭环</span><span class="wa" title="${esc(r.title||r.key)}">${esc(r.title||r.key)}</span><button data-restore="${esc(r.key)}">恢复</button></li>`
    :`<li><span class="wt">${esc((r.ts||'').slice(5,16).replace('T',' '))}</span><span class="wn">${esc(r.applicant||r.username||'未命名')}</span><span class="wa" title="${esc(r.action+' · '+(r.message||''))}">${esc(r.action)} · ${esc(r.message||'—')}</span><span class="wr ${esc(r.result)}">${esc(r.result)}</span><button data-dismiss="${esc(r.watch_key)}" data-title="${esc((r.applicant||r.username||'未命名')+' · '+r.action)}">闭环</button></li>`
  ).join(''):`<li style="color:var(--muted)">${watchView==='closed'?'暂无人工闭环条目':'当前无待处理的失败或等待事件'}</li>`;
  ul.querySelectorAll('[data-dismiss]').forEach(b=>b.onclick=()=>watchAction('/api/watch/dismiss',{key:b.dataset.dismiss,title:b.dataset.title}));
  ul.querySelectorAll('[data-restore]').forEach(b=>b.onclick=()=>watchAction('/api/watch/restore',{key:b.dataset.restore}));
}
async function refresh(){
  const st=await api('/api/status');$('mode').textContent=st.dry_run?'预览模式':'正式运行';
  const s=await api('/api/stats?'+qs({start:filters.start||'',end:filters.end?filters.end+' 23:59:59':''}));
  const items=[['事件总数',s.events.total,''],['成功',s.events.by_result?.ok||0,'ok'],['失败',s.events.by_result?.failed||0,'err'],
    ['等待中',s.events.by_result?.waiting||0,'warn'],['工单完成',s.processed.done||0,''],['待补审批',s.processed.account_done||0,'']];
  $('cards').innerHTML=items.map(([k,v,c])=>`<div class="card"><div class="k">${k}</div><div class="v" style="color:var(--${c||'text'})">${v}</div></div>`).join('');
  const tr=await api('/api/trend?days=7');$('trendSub').textContent='近 7 天：'+tr.map(x=>`${x.day.slice(5)} ${x.n}`).join(' · ');
  await refreshWatch();
  const ev=await api('/api/events?'+qs({...filters,limit:200}));
  $('tbody').innerHTML=ev.map(r=>`<tr><td class="mono">${esc(r.ts)}</td><td class="mono">${esc(r.instance_id)}</td><td>${esc(r.applicant)}</td>
    <td class="mono">${esc(r.username)}</td><td>${esc(r.action)}</td><td><span class="badge ${esc(r.result)}">${esc(r.result)}</span></td>
    <td>${esc(r.message)}</td></tr>`).join('')||'<tr><td colspan="7" style="color:var(--muted)">暂无事件</td></tr>';
  $('btnExport').href='/api/export.csv?'+qs(filters);
  const q=await api('/api/queue');
  $('qbody').innerHTML=q.items.map(r=>`<tr><td class="mono">${esc(r.task_id)}</td><td>${esc(r.task_type)}</td><td>${esc(r.employee)}</td>
    <td><span class="badge ${esc(r.status)}">${esc(r.status)}</span></td><td>${esc(r.due_date)}</td><td class="mono">${esc(r.created_at)}</td></tr>`).join('')
    ||'<tr><td colspan="6" style="color:var(--muted)">队列为空</td></tr>';
}
async function pollLogs(){
  if(tab!=='logs')return;
  const d=await api('/api/logs?'+qs({offset:logOffset,inode:logInode,limit:300,levels:$('logLevel').value,q:$('logQ').value,tail:logOffset?'0':'1'}));
  if(d.rotated){$('logs').innerHTML='';logOffset=0;}
  logOffset=d.next_offset;logInode=d.inode;
  $('logState').textContent=d.file+' · '+d.size+' B';
  for(const l of d.lines){const div=document.createElement('div');div.innerHTML=`<span class="lv ${esc(l.level)}">${esc(l.level)}</span>${esc(l.ts)} ${esc(l.msg)}`;$('logs').appendChild(div);}
  if($('logs').childElementCount>1200)while($('logs').childElementCount>1000)$('logs').removeChild($('logs').firstChild);
  $('logs').scrollTop=$('logs').scrollHeight;
}
function switchTab(t){tab=t;document.querySelectorAll('[data-tab]').forEach(b=>b.classList.toggle('active',b.dataset.tab===t));
  ['Events','Logs','Queue'].forEach(x=>$('tab'+x).style.display=(x.toLowerCase()===t?'':'none'));
  if(t==='logs'){pollLogs();logTimer=setInterval(pollLogs,2000);}else clearInterval(logTimer);}
let deps={},loginPoll=null,depsSig='';
const DEP_LABEL={ok:'正常',refreshing:'待续期',expired:'已过期',missing:'未登录',error:'异常'};
async function refreshDeps(){
  const d=await api('/api/dependencies');deps=d.items||{};
  const entries=Object.entries(deps);
  const bad=entries.filter(([,v])=>['expired','missing'].includes(v.state));
  const warn=entries.filter(([,v])=>['error','refreshing'].includes(v.state));
  const btn=$('btnDeps'),bn=$('depBanner'),tx=$('depBannerText');
  if(!entries.length){btn.style.display='none';bn.classList.remove('show');return;}
  btn.style.display='';
  btn.textContent=bad.length?'登录已过期 · 点击登录':(warn.length?'登录态需关注 · 点击查看':entries.map(([,v])=>v.state==='ok'?'登录正常':DEP_LABEL[v.state]||v.state).join(' / '));
  btn.className='badge clickable '+(bad.length?'dep-expired':(warn.length||entries.some(([,v])=>v.state!=='ok')?'dep-refreshing':'dep-ok'));
  // 抽屉与设置面板：状态签名变了才重绘，否则 30 秒轮询会刷掉登录中的设备码
  const sig=entries.map(([k,v])=>k+':'+v.state+':'+(v.expires_at||'')+':'+(v.message||'')).join('|');
  if(sig!==depsSig){depsSig=sig;renderDeps();}
  // 异常横幅置顶引导；一切正常时不打扰
  if(bad.length){
    bn.className='dep-banner show';
    tx.innerHTML='<b>'+esc(bad.map(([,v])=>v.label||'').join('、'))+'</b> 登录态已失效：账号开通/停用与审批会全部停摆，请立即重新授权。';
  }else if(warn.length){
    bn.className='dep-banner show warn';
    tx.innerHTML='<b>'+esc(warn.map(([,v])=>v.label||'').join('、'))+'</b> 登录态需要关注：'+esc(deps[warn[0][0]].message||'请检查授权状态');
  }else bn.classList.remove('show');
  if($('depDrawer').classList.contains('open'))renderDeps();
}
function renderDeps(){
  renderDepsInto($('depsBody'));
  if($('setDepsBody'))renderDepsInto($('setDepsBody'));
}
function renderDepsInto(box){
  box.innerHTML=Object.entries(deps).map(([name,d])=>{
    const st=DEP_LABEL[d.state]||esc(d.state||'未知');
    const cls=d.state==='ok'||d.state==='refreshing'?'ok':(d.state==='expired'||d.state==='missing'?'failed':'waiting');
    const expired=['expired','missing'].includes(d.state);
    return `<div class="dep-item" data-dep="${esc(name)}">
      <h3>${esc(d.label||name)} <span class="badge ${cls}">${st}</span></h3>
      <div class="msg">${esc(d.message||'')}</div>
      ${d.user?`<div class="hint">账号：${esc(d.user)}${d.org?' · '+esc(d.org):''}${d.expires_at?' · 到期 '+esc(d.expires_at):''}</div>`:''}
      ${d.login_hint?`<div class="hint" style="margin-top:6px">${esc(d.login_hint)}</div>`:''}
      <div class="bar" style="margin-top:10px"><button class="primary btn-login" data-dep="${esc(name)}">${expired?'在此登录':'重新授权'}</button></div>
      <div class="login-box" data-dep="${esc(name)}" style="display:none"></div>
    </div>`;
  }).join('')||'<div class="hint">当前没有配置外部依赖探测。</div>';
  box.querySelectorAll('.btn-login').forEach(b=>b.onclick=()=>startDepLogin(b.dataset.dep));
}
async function startDepLogin(name){
  const boxes=document.querySelectorAll('.login-box[data-dep="'+name+'"]');
  boxes.forEach(b=>{b.style.display='block';b.innerHTML='<div class="hint">正在申请登录授权…</div>';});
  const r=await api('/api/dependencies/'+encodeURIComponent(name)+'/login',{method:'POST'});
  if(!r.ok){boxes.forEach(b=>b.innerHTML='<div class="badge failed">'+esc(r.message||'发起登录失败')+'</div>');return;}
  showLoginSession(name,r);
  clearInterval(loginPoll);loginPoll=setInterval(async()=>{
    const s=await api('/api/dependencies/'+encodeURIComponent(name)+'/login');
    showLoginSession(name,s);
    if(s.state==='ok'||s.state==='failed'){clearInterval(loginPoll);refreshDeps();}
  },2000);
}
function showLoginSession(name,s){
  const boxes=document.querySelectorAll('.login-box[data-dep="'+name+'"]');
  if(!boxes.length)return;
  let h='<div class="hint">'+esc(s.message||'')+'</div>';
  if(s.user_code)h+='<div style="margin-top:8px">设备码：<span class="dep-code">'+esc(s.user_code)+'</span></div>';
  if(s.verification_url)h+='<div style="margin-top:6px"><a href="'+esc(s.verification_url)+'" target="_blank" rel="noopener">打开验证页 ↗</a></div>';
  boxes.forEach(b=>{b.style.display='block';b.innerHTML=h;});
}
$('btnDeps').onclick=async()=>{await refreshDeps();$('depDrawer').classList.add('open');};
$('btnDepMore').onclick=async()=>{await refreshDeps();$('depDrawer').classList.add('open');};
$('btnDepLogin').onclick=async()=>{
  $('depDrawer').classList.add('open');
  await refreshDeps();
  const bad=Object.entries(deps).filter(([,v])=>['expired','missing'].includes(v.state));
  if(bad.length)startDepLogin(bad[0][0]);
};
$('depDrawer').onclick=e=>{if(e.target===$('depDrawer'))$('depDrawer').classList.remove('open');};
let spec=[];
async function openSettings(){
  const d=await api('/api/settings');spec=d.spec||[];
  const groups={};spec.forEach(s=>(groups[s.group||'通用']??=[]).push(s));
  $('settingsBody').innerHTML='<div class="group">外部依赖登录态</div><div id="setDepsBody"></div>'+Object.entries(groups).map(([g,list])=>`<div class="group">${esc(g)}</div>`+list.map(s=>{
    const val=d.saved[s.key]??d.values[s.key]??'';
    let ctl;
    if(s.type==='bool')ctl=`<select data-key="${esc(s.key)}" data-type="bool"><option value="true"${String(val)==='true'?' selected':''}>开</option><option value="false"${String(val)!=='true'?' selected':''}>关</option></select>`;
    else if(s.type==='select')ctl=`<select data-key="${esc(s.key)}" data-type="select">${(s.options||[]).map(o=>`<option${String(o)===String(val)?' selected':''}>${esc(o)}</option>`).join('')}</select>`;
    else if(s.type==='text'||s.type==='json')ctl=`<textarea rows="3" data-key="${esc(s.key)}" data-type="${esc(s.type)}">${esc(val)}</textarea>`;
    else ctl=`<input data-key="${esc(s.key)}" data-type="${esc(s.type||'str')}" value="${esc(val)}">`;
    return `<div class="field"><label>${esc(s.label||s.key)}</label>${ctl}${s.help?`<div class="hint">${esc(s.help)}</div>`:''}</div>`;
  }).join('')).join('');
  renderDeps();
  $('drawer').classList.add('open');
}
$('drawer').onclick=e=>{if(e.target===$('drawer'))$('drawer').classList.remove('open');};
$('btnSettings').onclick=openSettings;
$('btnLogout').onclick=async()=>{await fetch('/api/logout',{method:'POST'});location.href='/login';};
$('btnQuery').onclick=readFilters;$('fResult').onchange=readFilters;$('btnReset').onclick=()=>{['fStart','fEnd','fResult','fAction','fQ'].forEach(i=>$(i).value='');localStorage.removeItem('accountflow_filters');Object.keys(filters).forEach(k=>delete filters[k]);refresh();};
document.querySelectorAll('[data-tab]').forEach(b=>b.onclick=()=>switchTab(b.dataset.tab));
$('btnClearLog').onclick=()=>{$('logs').innerHTML='';logOffset=0;logInode=0;pollLogs();};
$('logLevel').onchange=$('logQ').onchange=()=>{logOffset=0;logInode=0;$('logs').innerHTML='';pollLogs();};
$('btnSaveSettings').onclick=async()=>{const body={};document.querySelectorAll('#settingsBody [data-key]').forEach(el=>body[el.dataset.key]=el.value);
  const r=await api('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  alert(r.ok?'已保存，下一轮生效':r.error);if(r.ok)$('drawer').classList.remove('open');};
$('btnResetSettings').onclick=async()=>{await api('/api/settings/reset',{method:'POST'});location.reload();};
fillFilters();refresh();refreshDeps();setInterval(refresh,10000);setInterval(refreshDeps,30000);
</script></body></html>"""
