(() => {
  const shapes = {
    dashboard: '<rect x="3" y="3" width="7" height="7" rx="2"/><rect x="14" y="3" width="7" height="11" rx="2"/><rect x="3" y="14" width="7" height="7" rx="2"/><rect x="14" y="18" width="7" height="3" rx="1.5"/>',
    plan: '<rect x="4" y="3" width="16" height="18" rx="3"/><path d="M8 8h8M8 12h5M8 16h6"/>',
    courses: '<path d="M3 5c3-1 6-1 9 1 3-2 6-2 9-1v15c-3-1-6-1-9 1-3-2-6-2-9-1Z"/><path d="M12 6v15"/>',
    practice: '<rect x="5" y="3" width="15" height="17" rx="3"/><path d="M2 7v13a3 3 0 0 0 3 3M9 11l2 2 5-5"/>',
    cards: '<rect x="3" y="7" width="14" height="14" rx="2.5"/><path d="M7 4a2.5 2.5 0 0 1 2-1h9.5A2.5 2.5 0 0 1 21 5.5V15a2.5 2.5 0 0 1-1 2M7 12h6m-6 4h4"/>',
    files: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8Z"/><path d="M14 2v6h6M8 13h8M8 17h5"/>',
    settings: '<path d="M4 7h16M4 17h16"/><circle cx="9" cy="7" r="3" fill="currentColor"/><circle cx="15" cy="17" r="3" fill="currentColor"/>',
    arrow: '<path d="M5 12h14m-5-5 5 5-5 5"/>',
    'arrow-left': '<path d="M19 12H5m5-5-5 5 5 5"/>',
    'chevron-down': '<path d="m6 9 6 6 6-6"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    check: '<path d="m5 12 4 4L19 6"/>',
    close: '<path d="m6 6 12 12M6 18 18 6"/>',
    menu: '<path d="M4 6h16M4 12h16M4 18h16"/>',
    link: '<path d="m10 13 4-4m-6 6-2 2a4 4 0 0 1-6-6l4-4a4 4 0 0 1 6 0m4 2 2-2a4 4 0 0 1 6 6l-4 4a4 4 0 0 1-6 0" transform="translate(2 0) scale(.85)"/>',
    search: '<circle cx="10" cy="10" r="6"/><path d="m15 15 5 5"/>',
    bookmark: '<path d="M6 3h12v18l-6-4-6 4Z"/>',
    logout: '<path d="M9 4H4v16h5M12 12h9m-4-4 4 4-4 4"/>',
    calendar: '<rect x="3" y="5" width="18" height="16" rx="3"/><path d="M7 2v6M17 2v6M3 11h18"/>',
  };
let refreshPromise = null;
function extensionCall(type, extra = {}, timeoutMs = 1500) {
 try {
  if (typeof window !== 'undefined' && window.parent && window.parent !== window && window.parent.location?.origin === location.origin && window.parent.UI?.extensionCall) {
   return window.parent.UI.extensionCall(type, extra, timeoutMs);
  }
 } catch {}
 return new Promise(resolve => {
  if (typeof window === 'undefined' || !window.postMessage) { resolve(null); return; }
  const id = (crypto?.randomUUID ? crypto.randomUUID() : String(Date.now() + Math.random()));
  let settled = false;
  const finish = value => { if (settled) return; settled = true; clearTimeout(timer); window.removeEventListener('message', onMessage); resolve(value); };
  const onMessage = event => {
   if (event.source !== window || event.origin !== location.origin || event.data?.source !== 'hustle-extension' || event.data.id !== id) return;
   finish(event.data);
  };
  const timer = setTimeout(() => finish(null), timeoutMs);
  window.addEventListener('message', onMessage);
  window.postMessage({ source: 'hustle-page', type, id, ...extra }, location.origin);
 });
}
function refreshViaExtension(moodleOrigin) {
 return extensionCall('REFRESH_SESSION', { moodleOrigin }, 1500).then(data => Boolean(data?.success && data?.paired));
}
window.UI = {
escape(value) { return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); },
icon(name) { return `<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${shapes[name] || shapes.plan}</svg>`; },
extensionCall,
refreshSession(moodleOrigin) {
 if (refreshPromise) return refreshPromise;
 refreshPromise = (async () => {
  try {
   if (await refreshViaExtension(moodleOrigin)) return true;
   const res = await fetch('/api/auth/refresh', { method: 'POST', credentials: 'same-origin' });
   if (!res.ok) return false;
   const data = await res.json().catch(() => null);
   return Boolean(data?.moodle_paired || data?.refreshed);
  } catch { return false; }
  finally { refreshPromise = null; }
 })();
 return refreshPromise;
},
async fallbackViaExtension(path) {
 const raw = String(path || '');
 if (raw.startsWith('/api/assignments/submission-status')) return { statuses: {} };
 const hasFallback =
  raw.startsWith('/api/assignments') ||
  (raw.startsWith('/api/grades') && !raw.startsWith('/api/grades/from-browser')) ||
  /^\/api\/workspace\/courses\/(\d+)\/check-updates/.test(raw);
 if (!hasFallback) return null;

 const ping = await extensionCall('PING', {}, 1200).catch(() => null);
 if (!ping?.success) {
  const err = new Error('Сервер не зміг звернутися до Moodle (Cloudflare 403). Встанови або онови розширення Hustle, щоб завантажувати дані напряму з браузера.');
  err.extensionMissing = true;
  throw err;
 }

 if (raw.startsWith('/api/assignments')) {
  const q = raw.includes('?') ? new URLSearchParams(raw.split('?')[1]) : null;
  const courseId = q?.get('course_id') ? Number(q.get('course_id')) : null;
  const res = await extensionCall('MOODLE_ASSIGNMENTS', { courseId }, 30000);
  if (res?.success) return { total: res.total ?? res.assignments?.length ?? 0, assignments: res.assignments || [] };
  if (res?.needsLogin) throw new Error(res.error || 'Сесія Moodle завершилася. Увійди в Moodle у браузері та натисни «Повторити».');
  if (res?.error) throw new Error(res.error);
 }
 if (raw.startsWith('/api/grades') && !raw.startsWith('/api/grades/from-browser')) {
  const q = raw.includes('?') ? new URLSearchParams(raw.split('?')[1]) : null;
  const courseId = q?.get('course_id') ? Number(q.get('course_id')) : null;
  const res = await extensionCall('MOODLE_GRADES', { courseId }, 30000);
  if (res?.success) return { courses: res.courses || [] };
  if (res?.needsLogin) throw new Error(res.error || 'Сесія Moodle завершилася. Увійди в Moodle у браузері та натисни «Повторити».');
  if (res?.error) throw new Error(res.error);
 }
 const checkMatch = raw.match(/^\/api\/workspace\/courses\/(\d+)\/check-updates/);
 if (checkMatch) {
  const res = await extensionCall('MOODLE_CHECK_UPDATES', { courseId: Number(checkMatch[1]), force: true }, 15000);
  if (res?.success && res.data) return res.data;
  if (res?.needsLogin) throw new Error(res.error || 'Сесія Moodle завершилася. Увійди в Moodle у браузері.');
 }
 return null;
},
async api(path, options = {}) {
 const { _retried, _progressLabel, _silent, ...fetchOptions } = options;
 const finishTrack = _silent ? undefined : window.HustleProgress?.trackRequest(path, _progressLabel);
 try {
  let response = await fetch(path, {credentials:'same-origin', ...fetchOptions});
  if (response.status === 401 && !_retried && !String(path).startsWith('/api/auth/')) {
   if (await this.refreshSession()) {
    response = await fetch(path, {credentials:'same-origin', ...fetchOptions});
   }
  }
  if (response.status === 502) {
   const extData = await this.fallbackViaExtension(path);
   if (extData !== null) return extData;
  }
  const data = await response.json().catch(() => null);
  if (!response.ok) {
   const detail = data?.detail;
   const err = new Error(response.status === 503 ? 'Сервіс ще не налаштований. Спробуй гостьовий простір.' : response.status === 401 ? 'Сесія завершилася. Увійди ще раз.' : typeof detail === 'string' ? detail : 'Не вдалося виконати дію. Спробуй ще раз.');
   err.status = response.status;
   throw err;
  }
  return data;
 } finally {
  finishTrack?.();
 }
},
markdown(value) {
 const source = window.HustleMath ? HustleMath.protectMarkdown(String(value || '')) : String(value || '');
 if(window.HustleRich) return HustleRich.markdown(source);

 const inline = text => this.escape(text).replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>').replace(/`([^`]+)`/g, '<code>$1</code>');
 const out = []; let list = false, paragraph = [], code = null;
 const flush = () => { if(paragraph.length) {out.push(`<p>${paragraph.join('<br>')}</p>`);paragraph=[];} if(list) {out.push('</ul>');list=false;} };
 for(const line of source.split('\n')) {
  if(line.startsWith('```')) { flush(); if(code!==null) {out.push(`<pre><code>${this.escape(code.join('\n'))}</code></pre>`);code=null;} else code=[]; continue; }
  if(code!==null) {code.push(line);continue;}
  if(!line.trim()) {flush();continue;}
  const heading=line.match(/^#{1,6}\s+(.+)$/), bullet=line.match(/^[-*]\s+(.+)$/), quote=line.match(/^>\s?(.*)$/);
  if(heading) {flush();out.push(`<h3>${inline(heading[1])}</h3>`);}
  else if(bullet) {if(paragraph.length)flush();if(!list){out.push('<ul>');list=true;}out.push(`<li>${inline(bullet[1])}</li>`);}
  else if(quote) {flush();out.push(`<blockquote>${inline(quote[1])}</blockquote>`);}
  else {if(list)flush();paragraph.push(inline(line));}
 }
 flush(); if(code!==null)out.push(`<pre><code>${this.escape(code.join('\n'))}</code></pre>`);
 return out.join('');
},
inlineMath(value) { return window.HustleMath ? HustleMath.inlineHtml(value) : this.escape(value); },
route() {
 const [path,query='']=location.hash.slice(1).split('?');const parts=path.split('/');const params=new URLSearchParams(query);
 const section=parts[2]==='practice'&&params.get('mode')==='quiz'?'quizzes':parts[2]||'overview';
 return {view:parts[0]||'dashboard',courseId:parts[0]==='course'&&/^\d+$/.test(parts[1]||'')?parts[1]:null,section,topic:parts[3],module:params.get('module')||null,from:['materials','practice'].includes(params.get('from'))?params.get('from'):null};
},
courseLink(id,section='overview',topic) {const from=this.route().from;return `#course/${encodeURIComponent(id)}/${section}${topic!==undefined?'/'+encodeURIComponent(topic):''}${from?'?from='+from:''}`;},
safeLink(value) {if(!value)return null;try {const url=new URL(value,location.origin);return ['https:','http:'].includes(url.protocol)&&!url.username&&!url.password?url.href:null;}catch{return null;}},
plain(value) {const doc=new DOMParser().parseFromString(String(value||''),'text/html');return doc.body.textContent||'';},
courseName(value) {
 let text = String(value ?? '');
 if (text.includes('&')) {
  const decoder = document.createElement('textarea');
  // Decode entity tokens only. Literal angle brackets in course titles remain text.
  for (let pass = 0; pass < 2; pass++) {
   const decoded = text.replace(/&(?:#(?:\d+|x[0-9a-f]+)|[a-z][a-z0-9]*);/gi, entity => {
    decoder.innerHTML = entity;
    return decoder.value;
   });
   if (text === decoded) break;
   text = decoded;
  }
 }
 return text.normalize('NFC').replace(/\s+/g, ' ').trim();
},
countLabel(value,one,few,many) {const rule=new Intl.PluralRules('uk-UA').select(Number(value));return `${value} ${{one,few,many,other:many}[rule]}`;},
date(value,withTime=false) {if(!value)return '';const d=new Date(typeof value==='number'?value*1000:value);return Number.isNaN(d.getTime())?'':new Intl.DateTimeFormat('uk-UA',{day:'numeric',month:'short',...(withTime?{hour:'2-digit',minute:'2-digit'}:{})}).format(d);},
toast(message) {const el=document.querySelector('.toast');if(!el)return;clearTimeout(this.toastTimer);el.textContent=message;el.hidden=false;this.toastTimer=setTimeout(()=>el.hidden=true,5000);},
async enhance(root) {await Promise.all([window.HustleRich?.enhance(root), window.HustleMath?.enhance(root)]);},
post(path, data) { return this.api(path, {method:'POST', headers:{'Content-Type':'application/json'},body:JSON.stringify(data)}); }
}; })();
