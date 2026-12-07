'use strict';
const $ = id => document.getElementById(id);
let settings = null, scripts = {}, samples = [], currentPage = 'overview', status = null, clockOffset = 0;
const escape = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const when = ts => ts ? new Date(ts * 1000).toLocaleString('zh-CN', {hour12:false}) : '—';
const badge = (text, cls='') => `<span class="badge ${cls}">${escape(text)}</span>`;
const serverNow = () => Date.now()/1000 + clockOffset;
const span = sec => sec >= 60 && sec % 60 === 0 ? `${sec/60} 分钟` : sec >= 60 ? `${Math.floor(sec/60)} 分 ${sec%60} 秒` : `${sec} 秒`;
const selfText = st => { const label = selfStates[st?.status] || '—'; return st?.detail && st.detail !== label ? `${label} · ${st.detail}` : label; };
const mmss = sec => { sec=Math.max(0,Math.ceil(sec)); return `${String(Math.floor(sec/60)).padStart(2,'0')}:${String(sec%60).padStart(2,'0')}`; };
const deviceStates = {pending:['等待开始',''],checking:['检测中',''],sending:['正在下发关机命令','warn'],sent:['命令已下发 · 等待关机','warn'],failed:['发送失败 · 重试中','bad'],confirming:['确认离线中','warn'],offline:['已关机',''],timeout:['超时未关机','bad'],'dry-run':['演练 · 未执行','']};
const jobStates = {pending:'等待执行',running:'执行中',done:'成功',failed:'失败','dry-run':'演练 · 未执行',skipped:'已跳过',unknown:'中断 · 结果未知',handed_off:'已交给系统关机（数据库已断开）'};
const selfStates = {waiting:'等待其他设备关机',notifying:'发送通知',before_shutdown:'执行 before_shutdown.sh',shutting_down:'断开数据库 · 关闭本机',done:'已完成',failed:'失败'};
const monitorAction = value=>value === 'keep_running' ? '保持运行' : '关闭监控机';
async function api(path, options = {}) {
  const response = await fetch('/api/'+path,{cache:'no-store', ...options});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || '请求失败');
  return result;
}
function definition(id, pairs) { $(id).innerHTML = pairs.map(([k,v])=>`<div><dt>${escape(k)}</dt><dd>${escape(v)}</dd></div>`).join(''); }

function renderPlan() {
  if (!status) return;
  const p = status.plan, cur = p.current, n = p.devices.filter(d=>d.enabled).length;
  const banner = $('plan-banner');
  $('plan-mode').textContent = p.error ? '配置错误 · 按演练处理' : p.mode==='live' ? '实际执行' : '演练模式';
  $('plan-mode').className = 'badge ' + (p.error ? 'bad' : p.mode==='live' ? 'warn' : '');
  if (cur.state === 'countdown') {
    banner.className = 'plan-banner countdown';
    $('plan-state').textContent = '断电倒计时中';
    $('plan-timer').textContent = mmss(cur.deadline - serverNow());
    $('plan-detail').textContent = `市电断开于 ${when(cur.started)}。倒计时内恢复供电将自动取消；结束后进入安全关机（${n} 台设备）。`;
  } else if (cur.state === 'shutdown') {
    const devs = Object.values(cur.devices || {}), done = devs.filter(d=>['offline','dry-run'].includes(d.status)).length;
    banner.className = 'plan-banner shutdown';
    $('plan-state').textContent = cur.finished && cur.dry_run ? '安全关机演练已完成' : cur.finished && cur.keep_monitor ? '节点关机流程已结束 · 监控机继续运行' : '安全关机进行中' + (cur.dry_run ? '（演练）' : '');
    $('plan-timer').textContent = `${done} / ${devs.length} 台已关机`;
    $('plan-detail').textContent = `${cur.reason}，开始于 ${when(cur.started)}。恢复供电不会中止此流程。当前：${selfText(cur.self)}`;
  } else {
    banner.className = 'plan-banner idle';
    $('plan-state').textContent = '无任务计划';
    $('plan-timer').textContent = '';
    $('plan-detail').textContent = p.error ? '安全关机配置有误：' + p.error : `市电断开后开始 ${span(p.countdown_seconds)}倒计时；倒计时结束后向 ${n} 台设备发出关机请求，监控机按节点处理结果执行策略。`;
  }
  const show = cur.state === 'shutdown';
  $('plan-progress').classList.toggle('hidden', !show);
  if (show) {
    $('progress-body').innerHTML = Object.entries(cur.devices||{}).map(([name,d])=>{const [t,c]=deviceStates[d.status]||[d.status,''];return `<tr><td>${escape(name)}</td><td>${escape(d.ip)}</td><td>${badge(t,c)}</td><td>${escape(d.detail)}</td><td>${escape(when(d.ts))}</td></tr>`;}).join('') || '<tr><td colspan="5">没有启用的节点，按监控机策略处理。</td></tr>';
    const left = cur.wait_deadline - serverNow();
    $('plan-progress-note').textContent = cur.finished ? '节点处理阶段已结束。' : `最多再等待 ${mmss(left)}。超时仍未关机的设备将被记录，${cur.dry_run ? '演练模式' : '监控机将'+monitorAction(p.monitor_policy?.effective.monitor_on_timeout)}。`;
    definition('self-step', [['本机步骤', selfText(cur.self)]]);
  }
}
function renderDeviceRow(device) {
  const probe = device.probe;
  const online = !device.enabled ? badge('已停用') : !probe ? badge('检测中') :
    probe.online ? badge('在线') : badge('离线','warn');
  const ping = probe ? (probe.ping === null ? '无 ping' : probe.ping ? '通' : '不通') : '—';
  const ssh = probe ? (probe.ssh_port ? '开放' : '不通') : '—';
  const script = device.script_path === 'system' ? '系统关机命令' : device.script_path || device.bat || '路径待确认';
  const hint = device.script_path_default && device.script_path ? '<br><small>默认位置 · 用 SSH 检查确认</small>' :
    device.legacy_ssh ? '<br><small>兼容模式 · SSH BAT</small>' : '';
  const check = device.check;
  const connection = !check ? badge('待检查') : badge(check.ok ? '通过' : '失败', check.ok ? '' : 'warn') +
    '<br><small>'+escape(when(check.ts))+(check.version ? ' · v'+escape(check.version) : '')+'</small>';
  return '<tr><td>'+escape(device.name)+'</td><td>'+escape(device.ip)+':'+device.port+
    '</td><td>'+online+'</td><td>'+ping+' / '+ssh+'</td><td><code>'+escape(device.user)+
    ' · '+escape(script)+'</code>'+hint+'</td><td>'+connection+'</td></tr>';
}
function renderStatus(s) {
  status = s; clockOffset = s.now - Date.now()/1000;
  const latest=s.latest, valid=latest?.valid, age=latest ? s.now-latest.ts : Infinity;
  const fresh=valid && age<Math.max(15,(settings?.poll_seconds||2)*3);
  const v=latest?.values || {};
  $('connection').textContent=fresh?'采集正常':latest?'采样异常 / 过期':'等待采样';
  $('connection').className='badge'+(fresh?'':' warn');
  const mode=s.machine.mode;
  $('power-title').textContent=!fresh?'UPS 采样暂不可用':mode==='OB'?'UPS 正在电池供电':mode==='OL'?'市电供电正常':'正在确认供电状态';
  $('power-description').textContent=!fresh?(latest?.error||'后台正在等待有效读数；不会将通信中断当作断电。'):mode==='OB'?`断电检测于 ${when(s.machine.since)} · 已持续 ${Math.max(0,Math.round(s.now-s.machine.since))} 秒`:`最近采样 ${when(latest.ts)} · 状态 ${v['ups.status']||'—'}`;
  for (const [id,key] of [['input-voltage','input.voltage'],['output-voltage','output.voltage'],['load','ups.load'],['charge','battery.charge']]) $(id).textContent=fresh?(v[key]??'—'):'—';
  $('devices-body').innerHTML = s.plan.devices.length ? s.plan.devices.map(renderDeviceRow).join('') :
    '<tr><td colspan="6">尚未配置设备。详见数据目录 shutdown/README.md。</td></tr>';
  const threadText=Object.entries(s.threads).filter(([k])=>!k.startsWith('device-')).map(([k,v])=>`${k}: ${v?'运行':'停止'}`).join(' / ');
  definition('health',[['NUT 目标',settings?.ups_enabled===false?'采集已暂停':settings?.ups||'—'],['执行模式',s.mode==='live'?'实际执行':'演练 · 不执行 bat 和关机'],['后台任务',threadText],['低电量标志',s.machine.low?'LB':'未触发'],['笔记本节电',s.laptop_power?.power_saver?'节电中':s.laptop_power?.enabled?'待命':'—']]);
  const counts=Object.fromEntries(s.mail.map(r=>[r.status,r.count]));
  const mx=s.matrix||{};
  definition('mail-health',[['Matrix 通知',mx.error?'配置错误：'+mx.error:mx.enabled?'已启用 · '+mx.room:'未配置 / 未启用'],['邮件通知',settings?.smtp.enabled?'已启用':'未配置 / 未启用'],['投递记录',`已发送 ${counts.sent||0} · 等待 / 重试 ${counts.pending||0}`]]);
  $('data-path').textContent=s.data_dir; $('package-path').textContent=s.package_dir; document.querySelectorAll('.data-dir').forEach(e=>e.textContent=s.data_dir); $('version').textContent='PORTABLE / v'+s.version;
  syncNodeControls();
  renderPlan();
}
// ---- 折线图：按容器实际像素宽度绘制（手机上文字不会被缩小），鼠标悬停 / 手指滑动显示该时间点数值 ----
const METRICS={'input.voltage':['输入电压','V'],'output.voltage':['输出电压','V'],'battery.voltage':['电池电压','V'],'battery.charge':['电池电量','%'],'ups.load':['负载','%']};
const NS='http://www.w3.org/2000/svg';
let chart=null, hoverTs=null, tipPinned=false;
const fullTime=ts=>new Date(ts*1000).toLocaleString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
const fmtNum=v=>Math.abs(v)>=100?v.toFixed(0):Math.abs(v)>=10?v.toFixed(1).replace(/\.0$/,''):v.toFixed(2).replace(/\.?0+$/,'');
function renderChart() {
  const svg=$('chart'), wrap=$('chart-wrap'), metric=$('metric').value, [label,unit]=METRICS[metric];
  const W=Math.max(280,Math.round(wrap.clientWidth||1000)), small=W<560, H=small?192:224;
  svg.setAttribute('viewBox',`0 0 ${W} ${H}`); svg.style.height=H+'px';
  const pts=[];
  for(const s of samples){ const v=s.valid?Number(s.values[metric]):NaN; pts.push(Number.isFinite(v)?{ts:s.ts,v,raw:s.values[metric],status:s.values['ups.status'],count:s.count}:{ts:s.ts,gap:true}); }
  const valid=pts.filter(p=>!p.gap);
  if(!valid.length){ chart=null; hideTip(); svg.innerHTML=`<text class="c-empty" x="${W/2}" y="${H/2}" text-anchor="middle">该时间范围内尚无有效采样</text>`; $('chart-info').textContent='服务运行后会持续累积历史数据。'; return; }
  let min=Math.min(...valid.map(p=>p.v)), max=Math.max(...valid.map(p=>p.v)); const pad=Math.max((max-min)*.2,1);
  min=Math.max(0,min-pad); max=max+pad; if(unit==='%') max=Math.min(Math.max(max,min+1),105);
  const left=small?42:58, right=small?12:22, top=24, bottom=small?30:34, pw=W-left-right, ph=H-top-bottom;
  const first=samples[0].ts, last=samples.at(-1).ts, span_=Math.max(last-first,1);
  const x=t=>left+(t-first)/span_*pw, y=v=>top+ph-(v-min)/(max-min)*ph;
  let g=`<defs><linearGradient id="c-grad" x1="0" x2="0" y1="0" y2="1"><stop class="c-stop-a" offset="0"/><stop class="c-stop-b" offset="1"/></linearGradient></defs>`;
  const rows=small?4:5;
  for(let i=0;i<rows;i++){ const n=min+(max-min)*i/(rows-1), yy=y(n).toFixed(1); g+=`<line class="c-grid" x1="${left}" y1="${yy}" x2="${W-right}" y2="${yy}"/><text class="c-text" x="${left-8}" y="${+yy+4}" text-anchor="end">${fmtNum(n)}</text>`; }
  g+=`<text class="c-text" x="${left}" y="${top-10}" text-anchor="start">${escape(label)}（${unit}）</text>`;
  const ticks=small?3:6, longRange=span_>36*3600;
  for(let i=0;i<ticks;i++){ const p=i/(ticks-1), t=first+span_*p, d=new Date(t*1000);
    const text=longRange?d.toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}):d.toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',hour12:false});
    g+=`<text class="c-text" x="${(left+pw*p).toFixed(1)}" y="${H-8}" text-anchor="${i===0?'start':i===ticks-1?'end':'middle'}">${escape(text)}</text>`; }
  let line='', area='', seg=[];
  const flush=()=>{ if(!seg.length)return; line+=seg.map((p,i)=>`${i?'L':'M'}${x(p.ts).toFixed(1)},${y(p.v).toFixed(1)}`).join(''); if(seg.length>1) area+=`M${x(seg[0].ts).toFixed(1)},${top+ph}`+seg.map(p=>`L${x(p.ts).toFixed(1)},${y(p.v).toFixed(1)}`).join('')+`L${x(seg.at(-1).ts).toFixed(1)},${top+ph}Z`; seg=[]; };
  for(const p of pts){ if(p.gap) flush(); else seg.push(p); } flush();
  g+=`<path class="c-area" d="${area}"/><path class="c-line" d="${line}"/>`;
  g+=`<g class="c-cross" visibility="hidden"><line x1="0" x2="0" y1="${top}" y2="${top+ph}"/><circle r="5" cx="0" cy="0"/></g>`;
  g+=`<rect class="c-hit" x="${left}" y="${top}" width="${pw}" height="${ph}"/>`;
  svg.innerHTML=g;
  chart={valid,x,y,left,pw,W,label,unit,first,span_};
  $('chart-info').textContent=`此视图包含 ${samples.reduce((s,r)=>s+r.count,0).toLocaleString()} 条原始采样，按 ${samples.length} 个时间段显示；${matchMedia('(hover:hover)').matches?'鼠标悬停':'手指点按或左右滑动'}查看该时间点数值。`;
  if(hoverTs!==null) showTip(nearest(hoverTs)); else hideTip();
}
function nearest(ts){ const a=chart.valid; let lo=0, hi=a.length-1; while(hi-lo>1){ const m=(lo+hi)>>1; if(a[m].ts<ts) lo=m; else hi=m; } return Math.abs(a[lo].ts-ts)<=Math.abs(a[hi].ts-ts)?a[lo]:a[hi]; }
function showTip(p){
  if(!chart||!p) return hideTip();
  const svg=$('chart'), cross=svg.querySelector('.c-cross'), tip=$('chart-tip'), cx=chart.x(p.ts), cy=chart.y(p.v);
  cross.setAttribute('visibility','visible'); cross.querySelector('line').setAttribute('x1',cx); cross.querySelector('line').setAttribute('x2',cx);
  const c=cross.querySelector('circle'); c.setAttribute('cx',cx); c.setAttribute('cy',cy);
  tip.innerHTML=`<b>${escape(chart.label)} ${escape(p.raw)}${escape(chart.unit)}</b><span>时间 ${escape(fullTime(p.ts))}</span><span>UPS 状态 ${escape(p.status||'—')}${p.count>1?` · 该时段 ${p.count} 条采样`:''}</span>`;
  tip.classList.remove('hidden');
  const scale=svg.getBoundingClientRect().width/chart.W, px=cx*scale, half=tip.offsetWidth/2, wrapW=$('chart-wrap').clientWidth;
  tip.style.left=Math.min(Math.max(px,half+2),wrapW-half-2)+'px';
  tip.style.top=(cy*scale>110?6:Math.min(cy*scale+16,$('chart-wrap').clientHeight-tip.offsetHeight-4))+'px';
}
function hideTip(){ hoverTs=null; tipPinned=false; $('chart-tip').classList.add('hidden'); const c=$('chart').querySelector('.c-cross'); if(c) c.setAttribute('visibility','hidden'); }
function pointAt(ev){ if(!chart) return null; const r=$('chart').getBoundingClientRect(); const sx=(ev.clientX-r.left)*chart.W/r.width; const t=chart.first+(Math.min(Math.max(sx,chart.left),chart.left+chart.pw)-chart.left)/chart.pw*chart.span_; return nearest(t); }
function track(ev){ const p=pointAt(ev); if(!p) return; hoverTs=p.ts; showTip(p); }
$('chart').addEventListener('pointermove',track);
$('chart').addEventListener('pointerdown',ev=>{ tipPinned=ev.pointerType!=='mouse'; track(ev); });
$('chart').addEventListener('pointerleave',ev=>{ if(ev.pointerType==='mouse'&&!tipPinned) hideTip(); });
document.addEventListener('pointerdown',ev=>{ if(tipPinned&&!$('chart-wrap').contains(ev.target)) hideTip(); });
$('chart').addEventListener('keydown',ev=>{ if(!chart||!['ArrowLeft','ArrowRight'].includes(ev.key)) return; ev.preventDefault(); const a=chart.valid; let i=hoverTs===null?a.length-1:a.indexOf(nearest(hoverTs)); i=Math.min(a.length-1,Math.max(0,i+(ev.key==='ArrowLeft'?-1:1))); hoverTs=a[i].ts; showTip(a[i]); });
$('chart').addEventListener('blur',()=>{ if(!tipPinned) hideTip(); });
let resizeFrame=0;
const onResize=()=>{ cancelAnimationFrame(resizeFrame); resizeFrame=requestAnimationFrame(()=>{ if(currentPage==='overview') renderChart(); }); };
if(window.ResizeObserver) new ResizeObserver(onResize).observe($('chart-wrap')); else window.addEventListener('resize',onResize);
async function loadSamples(){ samples=await api('samples?hours='+$('hours').value); $('export').href='/api/export.csv?hours='+$('hours').value; renderChart(); }

// ---- 主题：默认白 / 默认黑 / 甜酷日间 / 甜酷夜间，保存在本浏览器 ----
function applyTheme(theme){
  document.documentElement.setAttribute('data-theme',theme);
  try{ localStorage.setItem('ups-theme',theme); }catch(e){}
  document.querySelectorAll('.theme-switch button').forEach(b=>b.setAttribute('aria-checked',String(b.dataset.theme===theme)));
  const meta=document.querySelector('meta[name=theme-color]'); if(meta) meta.setAttribute('content',getComputedStyle(document.documentElement).getPropertyValue('--bg').trim()||'#f4f7f4');
}
document.querySelectorAll('.theme-switch button').forEach(b=>b.onclick=()=>applyTheme(b.dataset.theme));
applyTheme(document.documentElement.getAttribute('data-theme')||'light');
let eventRecords = [];
const eventSource = source=>({monitor:'监控机','legacy-import':'旧版导入'})[source] || source;
function renderEvents() {
  const type = $('event-type').value;
  const kind = $('event-kind').value;
  const query = $('event-query').value.trim().toLowerCase();
  const filtered = eventRecords.filter(e=>{
    const imported = e.source === 'legacy-import';
    const matchesKind = !kind || (kind === 'test' && e.is_test) || (kind === 'imported' && imported) ||
      (kind === 'live' && !e.is_test && !imported);
    return (!type || e.type === type) && matchesKind && (!query || e.searchText.includes(query));
  });
  $('events-body').innerHTML = filtered.length ? filtered.map(e=>
    `<tr><td>${escape(when(e.ts))}</td><td>${escape(e.label)} ${e.is_test?badge('测试','warn'):''}</td><td>${badge(eventSource(e.source))}</td><td><details><summary>详情 · #${escape(e.id)}</summary><pre tabindex="0" aria-label="事件详情">${escape(JSON.stringify(e.payload,null,2))}</pre></details></td></tr>`
  ).join('') : `<tr><td colspan="4">${eventRecords.length?'没有符合条件的事件':'暂无事件'}</td></tr>`;
  $('events-scroll').scrollTop = 0;
  $('event-count').textContent = `显示 ${filtered.length} / ${eventRecords.length} 条 · 最近 300 条内筛选`;
}
async function loadEvents(){
  const [events,deliveries]=await Promise.all([api('events'),api('deliveries')]);
  eventRecords = events.map(e=>({...e,searchText:[`#${e.id}`,e.type,e.label,e.source,eventSource(e.source),
    JSON.stringify(e.payload)].join(' ').toLowerCase()}));
  const type = $('event-type');
  const selected = type.value;
  const types = new Map(events.map(e=>[e.type,e.label]));
  if (selected && !types.has(selected)) types.set(selected,type.selectedOptions[0].textContent);
  const options = [...types].sort((a,b)=>a[1].localeCompare(b[1],'zh-CN')).map(([value,label])=>new Option(label,value));
  type.replaceChildren(new Option('全部事件',''),...options);
  type.value = selected;
  renderEvents();
  $('deliveries-body').innerHTML=deliveries.length?deliveries.map(d=>`<tr><td>#${escape(d.event_id)}</td><td>${escape(d.recipient)}</td><td>${badge(d.status==='sent'?(d.recipient.startsWith('matrix:')?'Matrix 已发送':'SMTP 已接收'):'等待 / 重试',d.status==='sent'?'':'warn')}</td><td>${escape(d.attempts)}</td><td>${d.last_error?`<details><summary>查看错误</summary><pre tabindex="0" aria-label="投递错误">${escape(d.last_error)}</pre></details>`:escape(when(d.sent_at))}</td></tr>`).join(''):'<tr><td colspan="5">尚无通知任务。</td></tr>';
}
$('event-type').addEventListener('change', renderEvents);
$('event-kind').addEventListener('change', renderEvents);
$('event-query').addEventListener('input', renderEvents);
function populateScriptNodes(devices) {
  if (location.protocol !== 'https:') return;
  $('device-script-panel').classList.toggle('hidden', devices.length === 0);
  const select = $('device-script-node');
  const previous = select.value;
  select.replaceChildren(new Option('选择节点', ''), ...devices.map(d=>new Option(d.name, d.name)));
  if (devices.some(d=>d.name === previous)) select.value = previous;
  if (previous && !select.value) loadDeviceScript();
  syncNodeControls();
}
const selectedDevice = ()=>status?.plan.devices.find(d=>d.name === $('device-script-node').value);
const scriptButtons = ['device-script-test','device-script-preview','device-script-save','device-script-open'];
let nodeBusy = false;
let nodePathLoading = false;
function syncNodeControls() {
  const device = selectedDevice();
  const managed = device && !device.legacy_ssh;
  const disabled = nodeBusy || nodePathLoading || !managed;
  $('device-script-node').disabled = nodeBusy;
  $('device-check').disabled = nodeBusy || !device;
  $('device-update').disabled = nodeBusy || !managed;
  $('device-bundle').disabled = nodeBusy || !managed;
  $('device-script-path').disabled = disabled;
  scriptButtons.forEach(id=>{$(id).disabled=disabled;});
  editorButtons();
}
function setNodeBusy(busy) {
  nodeBusy = busy;
  syncNodeControls();
}
function clearDevicePreview() {
  const preview = $('device-script-content');
  preview.textContent = '';
  preview.classList.add('hidden');
}
let scriptLoad = 0;
let editing = null;
let editorBusy = false;
const editorText = $('device-editor-input');
const editorDialog = $('device-editor');
const dirtyScript = ()=>editing && editorText.value !== editing.initial;
function editorButtons() {
  const device = selectedDevice();
  $('device-editor-save').disabled = nodeBusy || editorBusy || !dirtyScript() || !device || device.legacy_ssh ||
    editing.name !== device.name || editing.path !== $('device-script-path').value;
}
function closeEditor() {
  editing = null;
  editorText.value = '';
  $('device-editor-highlight').textContent = '';
  $('device-editor-result').textContent = '';
  if (editorDialog.open) {
    editorDialog.close();
    $('device-script-open').focus();
  }
  editorButtons();
}
function requestEditorClose() {
  if (!editorBusy && (!dirtyScript() || confirm('放弃尚未保存的脚本修改？'))) closeEditor();
}
function syncEditorScroll() {
  $('device-editor-highlight').scrollTop = editorText.scrollTop;
  $('device-editor-highlight').scrollLeft = editorText.scrollLeft;
  $('device-editor-lines').scrollTop = editorText.scrollTop;
}
function highlightScript(text, windows) {
  const words = windows ? /"[^"\n]*"|%[^%\n]+%|![A-Za-z_][\w]*!|\b(?:echo|set|setlocal|endlocal|if|else|for|in|do|goto|call|exit|shift|pause|start)\b/gi :
    /"(?:\\.|[^"\\\n])*"|'[^'\n]*'|\$\{[^}\n]+\}|\$[A-Za-z_][\w]*|(?:^|[\s;|&])#.*|\b(?:if|then|elif|else|fi|case|esac|for|while|until|in|do|done|function|return|export|local|exec|exit)\b/g;
  return text.split('\n').map(line=>{
    if (windows && /^\s*@?(?:rem(?:\s|$)|::)/i.test(line)) return `<span class="script-comment">${escape(line)}</span>`;
    let end = 0;
    let rendered = '';
    for (const match of line.matchAll(words)) {
      const token = match[0];
      const cls = !windows && /^[\s;|&]*#/.test(token) ? 'comment' : /^["']/.test(token) ? 'string' : /^[%$!]/.test(token) ? 'variable' : 'keyword';
      rendered += escape(line.slice(end,match.index))+`<span class="script-${cls}">${escape(token)}</span>`;
      end = match.index+token.length;
    }
    return rendered+escape(line.slice(end));
  }).join('\n');
}
function renderEditor() {
  $('device-editor-highlight').innerHTML = highlightScript(editorText.value, editing.windows)+'\n';
  $('device-editor-lines').textContent = editorText.value.split('\n').map((_,i)=>i+1).join('\n')+'\n';
  syncEditorScroll();
  editorButtons();
}
function openEditor(name, path, result) {
  editorText.value = result.content;
  editing = {name,path,revision:result.revision,initial:editorText.value,windows:/\.(bat|cmd)$/i.test(result.tested),target:result.tested};
  $('device-editor-meta').textContent = `${result.tested} · ${result.encoding}`;
  $('device-editor-result').textContent = '';
  editorDialog.showModal();
  renderEditor();
  editorText.focus();
}
editorText.addEventListener('input', renderEditor);
editorText.addEventListener('scroll', syncEditorScroll);
$('device-editor-close').addEventListener('click', requestEditorClose);
editorDialog.addEventListener('cancel', event=>{event.preventDefault();requestEditorClose();});
window.addEventListener('beforeunload',event=>{if (dirtyScript()) {event.preventDefault();event.returnValue='';}});
$('device-editor-save').addEventListener('click',async()=>{
  if ($('device-editor-save').disabled) return;
  if (!confirm(`保存「${editing.name}」上的 ${editing.target}？节点会备份旧脚本。`)) return;
  const selected = editing;
  const content = editorText.value;
  const field = $('device-editor-result');
  editorBusy = true;
  editorText.readOnly = true;
  $('device-editor-close').disabled = true;
  setNodeBusy(true);
  field.textContent = '正在校验并保存到节点…';
  try {
    const result = await api('device-script',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({device:selected.name,path:selected.path,revision:selected.revision,content,operation:'write'})});
    selected.revision = result.revision;
    selected.initial = content;
    field.textContent = result.backup ? '已保存。节点备份 · '+result.backup : '文件内容一致。';
  } catch (error) {
    field.textContent = error.message;
  } finally {
    editorBusy = false;
    editorText.readOnly = false;
    $('device-editor-close').disabled = false;
    setNodeBusy(false);
  }
});
async function loadDeviceScript() {
  const select = $('device-script-node');
  const device = selectedDevice();
  const name = device?.name;
  const input = $('device-script-path');
  const message = $('device-script-result');
  const loading = ++scriptLoad;
  nodePathLoading = Boolean(device && !device.legacy_ssh);
  syncNodeControls();
  clearDevicePreview();
  input.value = '';
  input.placeholder = '';
  message.textContent = name ? '正在读取节点配置…' : '';
  if (!name) return;
  if (device?.legacy_ssh) {
    input.value = device.bat;
    message.textContent = '此 Windows 节点使用 SSH/BAT。安装并激活节点包后可管理路径和推送更新。';
    return;
  }
  try {
    const result = await api('device-script?device='+encodeURIComponent(name));
    if (loading !== scriptLoad) return;
    input.value = result.path;
    input.placeholder = result.default;
    message.textContent = '当前路径：'+(result.path || result.default);
  } catch (error) {
    if (loading === scriptLoad) {
      input.placeholder = device?.platform === 'win' ? 'C:\\UPS-Node\\safe_shutdown.bat' : '/opt/ups-node/safe_shutdown.sh';
      message.textContent = '读取当前配置失败：'+error.message;
    }
  } finally {
    if (loading === scriptLoad && select.value === name) {
      nodePathLoading = false;
      syncNodeControls();
    }
  }
}
async function downloadSelectedBundle() {
  const device = selectedDevice();
  const message = $('device-management-result');
  if (nodeBusy || !device || device.legacy_ssh) return;
  setNodeBusy(true);
  message.textContent = '正在生成节点部署包…';
  try {
    const response = await fetch('/api/device-bundle',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({device:device.name})});
    if (!response.ok) throw new Error((await response.json()).error || '无法生成节点部署包');
    const file = URL.createObjectURL(await response.blob());
    const link = document.createElement('a');
    link.href = file;
    link.download = response.headers.get('Content-Disposition')?.match(/filename="([^"\r\n]+)"/)?.[1] || 'UPS-Node.zip';
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(()=>URL.revokeObjectURL(file),60000);
    message.textContent = '部署包已生成。请解压到节点的管理员目录并执行安装。';
  } catch(error) {
    message.textContent = error.message;
  } finally {
    setNodeBusy(false);
  }
}
async function checkSelected(name) {
  const result = await api('device-check?device='+encodeURIComponent(name));
  renderStatus(await api('status'));
  return (result.ok?'SSH 与脚本检查通过 · ':'SSH 或脚本检查失败 · ')+result.detail;
}
async function manageSelected(update) {
  const device = selectedDevice();
  if (nodeBusy || !device || (update && device.legacy_ssh)) return;
  if (update && !window.confirm('向「'+device.name+'」推送签名执行器更新？')) return;
  const message = $('device-management-result');
  setNodeBusy(true);
  message.textContent = update ? '正在向节点推送签名更新…' : '正在验证 SSH 登录与脚本…';
  try {
    if (update) {
      const result = await api('device-update', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({device:device.name})});
      message.textContent = (result.updated?'节点已更新至 v':'节点已运行 v')+result.version+(result.acl?' · '+result.acl:'');
      const outcome = await checkSelected(device.name).catch(error=>'刷新检查结果失败 · '+error.message);
      message.textContent += ' · '+outcome;
      await loadDeviceScript();
    } else {
      message.textContent = await checkSelected(device.name);
    }
  } catch (error) {
    message.textContent = error.message;
  } finally {
    setNodeBusy(false);
  }
}
$('device-check').addEventListener('click', ()=>manageSelected(false));
$('device-update').addEventListener('click', ()=>manageSelected(true));
$('device-bundle').addEventListener('click', downloadSelectedBundle);
$('device-script-node').addEventListener('change', ()=>{
  if (dirtyScript() && !confirm('放弃尚未保存的脚本修改并切换节点？')) {
    $('device-script-node').value = editing.name;
    return;
  }
  closeEditor();
  $('device-management-result').textContent = '';
  loadDeviceScript();
});
$('device-script-path').addEventListener('input', ()=>{clearDevicePreview();editorButtons();});
$('device-script-form').addEventListener('submit', async event => {
  event.preventDefault();
  const input = $('device-script-path');
  const message = $('device-script-result');
  const device = selectedDevice();
  if (!device || input.disabled) return;
  const operation = event.submitter?.value || 'test';
  if (operation === 'read' && dirtyScript() && !confirm('放弃当前草稿并重新打开脚本？')) return;
  const request = {device: device.name, path: input.value, operation};
  setNodeBusy(true);
  clearDevicePreview();
  message.textContent = '正在联系节点…';
  try {
    const result = await api('device-script', {method:'POST', headers:{'Content-Type':'application/json'},
                                              body:JSON.stringify(request)});
    if (operation === 'set') {
      message.textContent = '已保存：'+(result.path || result.default);
      renderStatus(await api('status'));
    } else if (operation === 'test') {
      message.textContent = (selectedDevice()?.platform === 'win' ? 'BAT/CMD 路径和权限检查通过：' : '路径、权限和 Bash 语法检查通过：')+result.tested;
    } else if (operation === 'read') {
      openEditor(request.device,request.path,result);
      message.textContent = '已打开 · '+result.tested;
    } else {
      const preview = $('device-script-content');
      preview.textContent = result.preview;
      preview.classList.remove('hidden');
      message.textContent = '正在预览：'+result.tested+(result.truncated?'（仅显示前 8 KiB）':'');
    }
  } catch (error) {
    message.textContent = error.message;
  } finally {
    setNodeBusy(false);
  }
});
function renderPlanSettings(p) {
  const policy = p.monitor_policy;
  definition('plan-config', [['执行模式', p.error ? '配置错误（按演练处理）：' + p.error : p.mode==='live' ? '实际执行' : '演练：走完流程但不执行 bat、不关机'],
    ['配置文件', p.configured ? 'shutdown/shutdown.json' : '未配置（使用默认值，无设备）'], ['断电倒计时', p.countdown_seconds + ' 秒'],
    ['倒计时中 UPS 低电量', p.low_battery_immediate ? '立即进入安全关机' : '继续倒计时'], ['等待其他设备关机上限', p.device_wait_seconds + ' 秒'],
    ['全部节点关机后', monitorAction(policy.effective.monitor_on_success)], ['等待超时后', monitorAction(policy.effective.monitor_on_timeout)],
    ['设备数量', `${p.devices.filter(d=>d.enabled).length} 台启用 / 共 ${p.devices.length} 台`]]);
  $('monitor-policy-form').classList.toggle('hidden',location.protocol !== 'https:' || Boolean(p.error));
  $('monitor-on-success').value = policy.selected.monitor_on_success;
  $('monitor-on-timeout').value = policy.selected.monitor_on_timeout;
}
$('monitor-policy-form').addEventListener('submit', async event=>{
  event.preventDefault();
  const submit = $('monitor-policy-save');
  const success = $('monitor-on-success');
  const timeout = $('monitor-on-timeout');
  const note = $('monitor-policy-result');
  const change = {monitor_on_success:success.value, monitor_on_timeout:timeout.value};
  if (Object.values(change).includes('shutdown') && !confirm('保存后，监控机会在所选条件下执行本机关机。继续保存？')) return;
  submit.disabled = success.disabled = timeout.disabled = true;
  try {
    const policy = await api('monitor-policy',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(change)});
    status.plan.monitor_policy = policy;
    status.plan.configured = true;
    renderPlanSettings(status.plan);
    renderPlan();
    note.textContent = '已保存，下次安全关机按此策略执行。';
  } catch(error) {
    note.textContent = error.message;
  } finally {
    submit.disabled = success.disabled = timeout.disabled = false;
  }
});
async function loadPlan(){
  const [jobs, sc] = await Promise.all([api('jobs'), api('scripts')]); scripts = sc;
  $('script-view').textContent = scripts[$('script-name').value] || '';
  const p = status.plan;
  populateScriptNodes(p.devices);
  renderPlanSettings(p);
  $('jobs-body').innerHTML=jobs.length?jobs.map(j=>`<tr><td>${escape(when(j.created))}</td><td>${escape(j.name)} / #${j.event_id}</td><td>${badge(j.mode,j.mode==='live'?'warn':'')}</td><td>${escape(jobStates[j.status]||j.status)}<details><summary>执行详情</summary><pre>${escape(j.result||'等待执行')}</pre></details></td></tr>`).join(''):'<tr><td colspan="4">暂无执行记录</td></tr>';
}
function loadSettings(){
  const c = settings;
  definition('settings-monitor', [['主机名称', c.hostname ?? '—'], ['NUT 目标', c.ups], ['采样间隔', c.poll_seconds + ' 秒'], ['连续确认次数', c.confirm_samples], ['通信失败确认次数', c.communication_failures], ['原始采样保留', c.retention_days + ' 天']]);
  const m = c.matrix;
  definition('settings-matrix', m.error ? [['状态', '配置错误：' + m.error]] : m.enabled ? [['状态', '已启用'], ['服务器', m.homeserver], ['账号', m.user], ['聊天室', m.room], ['只读查询', m.commands_enabled?'已启用':'未启用'], ['推送事件', m.events.join(', ')]] : [['状态', '未配置 / 未启用（botconfig/matrix.json）']]);
  const s = c.smtp;
  definition('settings-smtp', [['状态', s.enabled ? '已启用' : '未启用'], ['SMTP 主机', s.host ? `${s.host}:${s.port} (${s.security})` : '—'], ['发件邮箱', s.sender || '—'], ['收件人', s.recipients.map(r=>r.email).join(', ') || '—']]);
}
async function loadMigration(){ const [report,audit]=await Promise.all([api('migration'),api('audit')]); $('migration-report').textContent=JSON.stringify(report,null,2); $('audit-body').innerHTML=audit.map(a=>`<tr><td>${escape(when(a.ts))}</td><td>${escape(a.action)}</td><td>${escape(a.detail)}</td></tr>`).join(''); }
async function activate(page){
  currentPage=page;
  const titles={overview:'运行概览',events:'事件与通知',plan:'安全关机',settings:'配置查看',migration:'迁移与审计'};
  document.querySelectorAll('.page').forEach(e=>e.classList.toggle('hidden',e.id!=='page-'+page));
  document.querySelectorAll('nav button').forEach(e=>e.classList.toggle('active',e.dataset.page===page));
  $('page-title').textContent=titles[page];
  await refresh();
}
async function refresh(){
  renderStatus(await api('status'));
  if(currentPage==='overview')await loadSamples();
  if(currentPage==='events')await loadEvents();
  if(currentPage==='plan')await loadPlan();
  if(currentPage==='settings'){settings=await api('settings');loadSettings();}
  if(currentPage==='migration')await loadMigration();
}
function fail(){ $('connection').textContent='连接异常'; $('connection').className='badge bad'; }
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>activate(b.dataset.page).catch(fail));
$('metric').onchange=()=>{ hideTip(); renderChart(); }; $('hours').onchange=()=>loadSamples().catch(fail);
$('refresh-events').onclick=()=>loadEvents().catch(fail);
$('script-name').onchange=()=>{ $('script-view').textContent=scripts[$('script-name').value]||''; };
setInterval(()=>{ $('now').textContent=new Date().toLocaleString('zh-CN',{hour12:false}); renderPlan(); },1000);
setInterval(()=>{ api('status').then(renderStatus).catch(fail); },3000);
setInterval(()=>{ if(currentPage==='overview') loadSamples().catch(fail); },30000);
(async()=>{ settings=await api('settings'); await activate('overview'); })().catch(fail);
