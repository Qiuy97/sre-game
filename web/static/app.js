/* 《值班》ON CALL 网页版前端
 *
 * 依据仓库根目录 DESIGN.md。四个界面：事故队列 -> 简报 -> 处置 -> 复盘公文。
 * 处置界面是核心：左侧给任务与候选动作，右侧是集群现场的实时输出。
 *
 * 三个设计决定：
 * 1. **选错不隐藏输出**。玩家选了一个错误方向，右边照常显示集群此刻的真实状态。
 *    错误方向自己就不成立了——这是排查训练，不是选择题。
 * 2. **输出区只追加不覆盖**。整场排查的过程能回看，复盘公文的时间线就来自这条路径。
 * 3. **时钟只造氛围，永远不进分数**。判定引擎按集群状态计分；
 *    资损累计与 SLA 已用时只做展示，速率解析自关卡 incident.impact 的真实文本。
 *
 * 留存钩子全部在 localStorage（kq-career-v1），不碰服务器与判定引擎。
 */

const state = {
  screen: 'list',
  levels: [],
  acts: [],
  level: null,
  brief: null,
  session: null,
  cluster: null,
  topicTotal: 0,
  filter: 'all',
  career: null,
  actionLog: [],
  playAccum: 0,
  resumeAt: 0,
  loss: 0,
  lossRate: null,
  stopped: false,
  finalLoss: 0,
  finalElapsed: 0,
  lastLevel: '',
  run: null,
  sound: false,
  gloss: true,
  blind: false,
  scaffold: true,
  comms: null,
  introLevel: null,
  failShown: false,
  noStar: false,
  mode: 'camp',
  comboBest: 0,
};

const $ = (id) => document.getElementById(id);

/* ---------------- 工具 ---------------- */

async function api(path, options) {
  const res = await fetch(path, options);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
  return data;
}

function post(path, body) {
  return api(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  });
}

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

function toast(msg, ms) {
  const t = $('toast');
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(t._timer);
  t._timer = setTimeout(() => { t.hidden = true; }, ms || 2600);
}

function pad2(n) { return (n < 10 ? '0' : '') + n; }

function mmss(sec) {
  const s = Math.max(0, Math.floor(sec));
  return pad2(Math.floor(s / 60)) + ':' + pad2(s % 60);
}

function dayKey(d) {
  return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
}

function fmtMoney(n) { return '¥ ' + Math.floor(n).toLocaleString('en-US'); }

/* 把 YAML 里的多行文本转成 HTML 段落（轻量排版）。 */
function richText(text) {
  const box = el('div', 'rich');
  if (!text) return box;
  const blocks = String(text).split(/\n\s*\n/);
  for (const block of blocks) {
    const lines = block.split('\n').map((l) => l.trim());
    if (!lines.length || !lines[0]) continue;
    if (lines.every((l) => l.startsWith('- '))) {
      const ul = el('ul');
      for (const l of lines) {
        const li = el('li');
        li.appendChild(inline(l.slice(2)));
        ul.appendChild(li);
      }
      box.appendChild(ul);
    } else if (lines.length === 1 && /^[#]{2,4}\s/.test(lines[0])) {
      const h = el('h3');
      h.appendChild(inline(lines[0].replace(/^#+\s*/, '')));
      box.appendChild(h);
    } else {
      const p = el('p');
      p.appendChild(inline(lines.join('\n')));
      box.appendChild(p);
    }
  }
  return box;
}

function inline(text) {
  const frag = document.createDocumentFragment();
  const re = /(`[^`]+`|\*\*[^*]+\*\*)/g;
  let last = 0;
  let m;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) frag.appendChild(document.createTextNode(text.slice(last, m.index)));
    const tok = m[0];
    if (tok.startsWith('`')) frag.appendChild(el('code', null, tok.slice(1, -1)));
    else frag.appendChild(el('strong', null, tok.slice(2, -2)));
    last = m.index + tok.length;
  }
  if (last < text.length) frag.appendChild(document.createTextNode(text.slice(last)));
  return frag;
}

/* ---------------- 值班生涯（localStorage） ---------------- */

const RANKS = ['见习值班', '值班工程师', '高级值班', '值班长', '大促总指挥'];
const RANK_XP = [0, 600, 1800, 3600, 6000];
const CAREER_KEY = 'kq-career-v1';

function gradeOf(total, max) {
  const r = max > 0 ? total / max : 0;
  if (r >= 1) return 'S';
  if (r >= 0.8) return 'A';
  if (r >= 0.6) return 'B';
  return 'C';
}

function defaultCareer() {
  return {
    v: 1,
    callsign: '值班人-07',
    xp: 0,
    levels: {},
    streak: { days: 0, lastDay: '', shields: 0 },
    daily: { date: '', levelId: '', done: false },
    inbox: [],
    stats: { recovered: 0, lossStopped: 0, perfect: 0 },
    lastLevel: '',
  };
}

function loadCareer() {
  let c = null;
  try { c = JSON.parse(localStorage.getItem(CAREER_KEY) || 'null'); } catch (e) { c = null; }
  if (!c || c.v !== 1) {
    c = defaultCareer();
    // 一次性迁移旧键：已通关分数与上次停留位置。
    try {
      const done = JSON.parse(localStorage.getItem('k8s-quest-done') || '{}');
      for (const id of Object.keys(done)) {
        c.levels[id] = {
          best: done[id], grade: gradeOf(done[id], 100), attempts: 1,
          firstClearAt: 0, lastAt: 0, loss: 0,
        };
        c.xp += done[id];
      }
    } catch (e) { /* 旧键损坏则从零开始 */ }
    try { c.lastLevel = localStorage.getItem('k8s-quest-last') || ''; } catch (e) { c.lastLevel = ''; }
  }
  state.career = c;
  state.lastLevel = c.lastLevel || '';
  recomputeStats();
}

function saveCareer() {
  try { localStorage.setItem(CAREER_KEY, JSON.stringify(state.career)); } catch (e) { /* 隐私模式忽略 */ }
  // 旧键继续写，保持与旧版本前端/自检脚本的兼容。
  try {
    const done = {};
    for (const id of Object.keys(state.career.levels)) done[id] = state.career.levels[id].best;
    localStorage.setItem('k8s-quest-done', JSON.stringify(done));
    if (state.lastLevel) localStorage.setItem('k8s-quest-last', state.lastLevel);
  } catch (e) { /* 忽略 */ }
}

function recomputeStats() {
  const c = state.career;
  const ids = Object.keys(c.levels);
  c.stats.recovered = ids.length;
  c.stats.perfect = ids.filter((id) => c.levels[id].grade === 'S').length;
  c.stats.lossStopped = ids.reduce((s, id) => s + (c.levels[id].loss || 0), 0);
}

function rankInfo() {
  const xp = state.career.xp;
  let i = 0;
  while (i < RANK_XP.length - 1 && xp >= RANK_XP[i + 1]) i++;
  const lo = RANK_XP[i];
  const hi = i < RANK_XP.length - 1 ? RANK_XP[i + 1] : lo;
  const pct = hi > lo ? Math.min(100, Math.round((xp - lo) * 100 / (hi - lo))) : 100;
  return { name: RANKS[i], pct: pct, next: i < RANKS.length - 1 ? RANKS[i + 1] : '' };
}

function actUnlocked(actNo) {
  if (actNo <= 1) return true;
  const prev = actNo - 1;
  // 第零幕是可选入门观察关，不作为第一幕的前置门。
  if (prev === 0) return true;
  const prevLevels = state.levels.filter((l) => Number(l.act) === prev);
  return prevLevels.some((l) => state.career.levels[l.id]);
}

function pickDaily() {
  const c = state.career;
  const today = dayKey(new Date());
  if (c.daily.date === today && c.daily.levelId) return;
  const pool = state.levels.filter((l) => actUnlocked(Number(l.act)));
  if (!pool.length) { c.daily = { date: today, levelId: '', done: false }; return; }
  // 偏向最久未玩；同日期内用日期种子打散并列项，保证同一天选同一单。
  let seed = 0;
  for (const ch of today) seed = (seed * 31 + ch.charCodeAt(0)) >>> 0;
  pool.sort((a, b) => {
    const la = (c.levels[a.id] || {}).lastAt || 0;
    const lb = (c.levels[b.id] || {}).lastAt || 0;
    if (la !== lb) return la - lb;
    return ((seed + a.id.charCodeAt(1)) % 97) - ((seed + b.id.charCodeAt(1)) % 97);
  });
  c.daily = { date: today, levelId: pool[0].id, done: false };
}

function updateStreak() {
  const c = state.career;
  const today = dayKey(new Date());
  if (c.streak.lastDay === today) return;
  const y = new Date(); y.setDate(y.getDate() - 1);
  const yesterday = dayKey(y);
  if (c.streak.lastDay === yesterday) {
    c.streak.days += 1;
  } else if (c.streak.lastDay && c.streak.shields > 0) {
    // 调休卡：漏一天自动消耗一张保住连值。
    const gap = Math.round((new Date(today) - new Date(c.streak.lastDay)) / 86400000);
    if (gap === 2) { c.streak.shields -= 1; c.streak.days += 1; }
    else c.streak.days = 1;
  } else {
    c.streak.days = 1;
  }
  if (c.streak.days > 0 && c.streak.days % 7 === 0) c.streak.shields += 1;
  c.streak.lastDay = today;
}

function dueInbox() {
  const now = Date.now();
  return state.career.inbox.filter((m) => !m.read && m.deliverAt <= now);
}

/* ---------------- 值班条 ---------------- */

function renderDuty() {
  const c = state.career;
  $('dutyCallsign').textContent = c.callsign;
  const r = rankInfo();
  $('dutyRank').textContent = r.name;
  $('dutyRank').title = r.next ? ('下一档：' + r.next) : '已是最高职级';
  $('dutyRankBar').style.width = r.pct + '%';
  $('dutyStreak').textContent = c.streak.days > 0
    ? ('连续值班 ' + c.streak.days + ' 天' + (c.streak.shields ? ' · 调休卡 ' + c.streak.shields : ''))
    : '尚未开始连值';
  $('inboxDot').hidden = dueInbox().length === 0;
}

function startDutyClock() {
  // 顶栏装饰（时钟/流速 ticker）已按用户要求移除；生涯信息在队列页细线里。
}


/* ---------------- 命令释义：把咒语翻译成人话 ---------------- */

const K8S_VERB = {
  get: ['列表查看', '只读'], describe: ['看单对象详情', '只读'], logs: ['看容器日志', '只读'],
  top: ['看资源用量', '只读'], exec: ['进容器里执行命令', '会改'], apply: ['提交声明式清单', '会改'],
  set: ['改对象局部字段', '会改'], patch: ['给对象打补丁', '会改'], scale: ['改副本数', '会改'],
  rollout: ['推进或回退发布', '会改'], delete: ['删除对象', '会改'], edit: ['打开编辑', '会改'],
};
const K8S_OBJ = {
  pod: 'Pod（最小调度单位）', pods: 'Pod（最小调度单位）',
  deployment: 'Deployment（管副本数与版本）', deploy: 'Deployment（管副本数与版本）',
  service: 'Service（稳定访问入口）', svc: 'Service（稳定访问入口）',
  endpoints: 'endpoints（Service 选中的后端地址）', ep: 'endpoints（Service 选中的后端地址）',
  events: 'events（集群动作记录）', event: 'events（集群动作记录）',
  node: '节点（执行机器）', nodes: '节点（执行机器）',
  configmap: 'ConfigMap（配置对象）', cm: 'ConfigMap（配置对象）',
  secret: 'Secret（敏感配置）', quota: 'ResourceQuota（命名空间配额）',
  resourcequota: 'ResourceQuota（命名空间配额）', pvc: 'PVC（存储声明）',
  ingress: 'Ingress（外部入口）', networkpolicy: 'NetworkPolicy（网络策略）',
  hpa: 'HPA（自动扩缩）', pdb: 'PDB（驱逐预算）', lease: 'Lease（选主租约）',
  rs: 'ReplicaSet（副本集）', replicaset: 'ReplicaSet（副本集）',
  statefulset: 'StatefulSet（有状态副本）', sts: 'StatefulSet（有状态副本）',
  daemonset: 'DaemonSet（每节点一份）', ds: 'DaemonSet（每节点一份）',
  job: 'Job（一次性任务）', cronjob: 'CronJob（定时任务）',
};
const K8S_FLAG = {
  '-n': '指定命名空间（对象住的房间）', '--namespace': '指定命名空间（对象住的房间）',
  '-l': '按标签筛选', '--selector': '按标签筛选', '-o': '指定输出格式',
  '--show-labels': '把标签列显示出来', '--previous': '看上一个已死实例',
  '--tail': '只看最后 N 行', '-A': '所有命名空间', '--all-namespaces': '所有命名空间',
  '--sort-by': '按字段排序', '-w': '持续观察变化', '--no-headers': '不要表头',
};
const ALIYUN_PRODUCT = {
  ecs: '云服务器 ECS', vpc: '专有网络 VPC', slb: '负载均衡 SLB', rds: '云数据库 RDS',
  ess: '弹性伸缩 ESS', oss: '对象存储 OSS', cs: '容器服务 ACK', cdn: '内容分发 CDN',
  bssopenapi: '账单 BSS', bss: '账单 BSS',
};
const LINUX_CMD = {
  top: ['看整体负载与 CPU', '只读'], free: ['看内存水位', '只读'], df: ['看文件系统水位', '只读'],
  du: ['看目录占用', '只读'], vmstat: ['看运行队列与 IO 等待', '只读'], iostat: ['看磁盘 IO 饱和', '只读'],
  mpstat: ['看各核 CPU', '只读'], ss: ['看连接与监听', '只读'], netstat: ['看连接与监听', '只读'],
  ps: ['看进程', '只读'], dmesg: ['看内核记录', '只读'], journalctl: ['看服务日志', '只读'],
  cat: ['看文件内容', '只读'], ls: ['列目录', '只读'], grep: ['搜匹配行', '只读'],
  curl: ['发 HTTP 请求', '只读'], ping: ['测连通与丢包', '只读'], dig: ['查 DNS 解析', '只读'],
  nslookup: ['查 DNS 解析', '只读'], openssl: ['看证书与握手', '只读'], lsof: ['看进程打开的文件', '只读'],
  systemctl: ['服务电源与自启', '会改'], kill: ['杀进程', '会改'], rm: ['删文件', '会改'],
  truncate: ['清空文件', '会改'], sysctl: ['改内核参数', '会改'], ulimit: ['看/改进程上限', '会改'],
};

function explainCommand(cmd) {
  const c = String(cmd || '').trim();
  const parts = c.split(/\s+/);
  const tokens = [];
  let summary = '';
  if (parts[0] === 'kubectl' || parts[0] === 'k') {
    const verb = parts[1] || '';
    const v = K8S_VERB[verb];
    const SUB = { 'set env': '改环境变量', 'set image': '改镜像', 'set resources': '改资源声明',
                  'rollout undo': '回滚到上一版本', 'rollout status': '看发布推进', 'rollout restart': '滚动重启' };
    const subkey = verb + ' ' + (parts[2] || '');
    const obj = SUB[subkey] ? (parts[3] || '') : (parts[2] || '');
    const o = K8S_OBJ[obj.toLowerCase()];
    const name = (parts[3] && !parts[3].startsWith('-')) ? parts[3] : '';
    const ns = (c.match(/-n\s+(\S+)/) || [])[1] || '';
    const flagPhrases = [];
    const sel = (c.match(/(?:-l|--selector)[= ](\S+)/) || [])[1];
    if (sel) flagPhrases.push('按标签 ' + sel + ' 筛选');
    const out = (c.match(/-o[= ](\S+)/) || [])[1];
    if (out === 'wide') flagPhrases.push('加宽列（多看 IP 与所在节点）');
    else if (out === 'yaml') flagPhrases.push('输出完整 YAML（含 spec 与 status）');
    else if (out && out.startsWith('jsonpath')) flagPhrases.push('只取 jsonpath 指定的字段');
    else if (out === 'name') flagPhrases.push('只输出对象名字');
    if (c.includes('--show-labels')) flagPhrases.push('把标签列显示出来');
    if (c.includes('--previous')) flagPhrases.push('看上一个已死实例');
    const tail = (c.match(/--tail[= ](\d+)/) || [])[1];
    if (tail) flagPhrases.push('只看最后 ' + tail + ' 行');
    if (/(^|\s)-A(\s|$)/.test(c) || c.includes('--all-namespaces')) flagPhrases.push('跨所有命名空间');
    if (c.includes('--sort-by')) flagPhrases.push('按指定字段排序');
    if (/(^|\s)-w(\s|$)/.test(c)) flagPhrases.push('持续观察变化');
    if (v) {
      const act = SUB[subkey] || v[0];
      let name2 = name;
      let o2 = o;
      if (SUB[subkey]) {
        const target = parts[3] || '';
        if (target.includes('/')) {
          const kk = target.split('/')[0];
          o2 = K8S_OBJ[kk.toLowerCase()] || kk;
          name2 = target.split('/').slice(1).join('/');
        } else {
          name2 = target;
        }
      }
      const oUse = SUB[subkey] ? o2 : o;
      summary = v[1] + '：' + act + (oUse ? '，对象是 ' + oUse : '') + (name2 ? '「' + name2 + '」' : '') +
        (ns ? '；-n ' + ns + ' 指定命名空间' : '') +
        (flagPhrases.length ? '；' + flagPhrases.join('；') : '');
      tokens.push([parts[0], '客户端命令'], [SUB[subkey] ? subkey : verb, act + '（' + v[1] + '）']);
      if (obj) tokens.push([obj, oUse || '对象类型']);
      if (name2) tokens.push([name2, '对象名字']);
    } else {
      summary = 'kubectl 命令：' + verb + (flagPhrases.length ? '；' + flagPhrases.join('；') : '');
      tokens.push([parts[0], '客户端命令'], [verb, '子命令']);
    }
    if (sel) tokens.push(['-l ' + sel, '按标签筛选（精确匹配）']);
    if (out) tokens.push(['-o ' + out, '输出格式']);
    for (const m of c.matchAll(/(-{1,2}[a-zA-Z-]+)/g)) {
      const f = K8S_FLAG[m[1]];
      if (f && m[1] !== '-l' && m[1] !== '--selector' && m[1] !== '-o') tokens.push([m[1], f]);
    }
  } else if (parts[0] === 'aliyun') {
    const prod = parts[1] || '';
    const action = parts[2] || '';
    const pname = ALIYUN_PRODUCT[prod] || prod;
    let kind = '会改';
    let act = action;
    if (/^Describe/.test(action)) { kind = '只读'; act = '查看'; }
    else if (/^(Create|Run)/.test(action)) { act = '创建（花钱）'; }
    else if (/^(Modify|Set|Associate)/.test(action)) { act = '修改'; }
    else if (/^Authorize/.test(action)) { act = '加放行规则'; }
    else if (/^Revoke/.test(action)) { act = '回收规则'; }
    else if (/^Add/.test(action)) { act = '添加'; }
    else if (/^Remove/.test(action)) { act = '移除'; }
    else if (/^(Start|Stop|Reboot)/.test(action)) { act = '实例电源操作'; }
    const keyParam = (c.match(/--(SecurityGroupId|InstanceId|DBInstanceId|LoadBalancerId|ScalingGroupId|DiskId|DomainName|VSwitchId|NatGatewayId|AllocationId|ClusterId|NodepoolId)[= ](\S+)/) || []);
    summary = kind + '：' + pname + ' 的' + act + '操作（' + action + '）' +
      (keyParam[2] ? '，目标 ' + keyParam[2] : '');
    tokens.push([parts[0], '阿里云 CLI'], [prod, pname], [action, act + '（' + kind + '）']);
    if (keyParam[2]) tokens.push(['--' + keyParam[1], '目标 ' + keyParam[2]]);
    for (const m of c.matchAll(/--([A-Za-z.]+)/g)) tokens.push(['--' + m[1], '参数']);
  } else if (LINUX_CMD[parts[0]]) {
    const v = LINUX_CMD[parts[0]];
    summary = v[1] + '：' + v[0];
    tokens.push([parts[0], v[0] + '（' + v[1] + '）']);
    if (parts[0] === 'systemctl' && parts[1]) tokens.push([parts[1], '服务操作'], [parts[2] || '', '服务名']);
    if (parts[0] === 'df' && c.includes('-i')) tokens.push(['-i', '看 inode 而非块']);
    if (parts[0] === 'du') tokens.push([parts.slice(1).join(' '), '目标路径']);
  } else if (parts[0] === 'mysql') {
    const inner = c.replace(/^mysql\s*(-e\s*)?['"]?/, '').replace(/['"]$/, '');
    const up = inner.toUpperCase();
    if (up.includes('PROCESSLIST')) summary = '只读：看当前连接与事务（Time 列是排队秒数）';
    else if (up.includes('INNODB STATUS')) summary = '只读：看锁等待与事务详情';
    else if (up.includes('GLOBAL STATUS')) summary = '只读：看累计计数器';
    else if (up.includes('VARIABLES')) summary = '只读：看配置项';
    else if (up.startsWith('KILL')) summary = '会改：断开指定连接';
    else if (up.startsWith('EXPLAIN')) summary = '只读：看 SQL 执行计划';
    else summary = 'SQL：' + inner.slice(0, 40);
    tokens.push(['mysql', '数据库客户端'], [inner.slice(0, 30), 'SQL 语句']);
  } else {
    summary = c.slice(0, 60);
    tokens.push([parts[0], '命令']);
  }
  return { summary: summary, tokens: tokens };
}

function glossLine(cmd, cls) {
  const g = explainCommand(cmd);
  const wrap = el('span', cls || 'means');
  const head = el('span', 'means-head', '释义：' + g.summary);
  wrap.appendChild(head);
  const tok = el('span', 'tokens');
  tok.hidden = true;
  for (const [t, m] of g.tokens) {
    if (!t) continue;
    const chip = el('span', 'tok');
    chip.appendChild(el('b', null, t));
    chip.appendChild(document.createTextNode(' ' + m));
    tok.appendChild(chip);
  }
  wrap.appendChild(tok);
  head.addEventListener('click', (e) => {
    e.stopPropagation();
    tok.hidden = !tok.hidden;
  });
  return wrap;
}

/* ---------------- 游戏层：代价与手感（判定引擎之外） ---------------- */

let _audio = null;
function beep(freq, dur, type) {
  if (!state.sound) return;
  try {
    _audio = _audio || new (window.AudioContext || window.webkitAudioContext)();
    const o = _audio.createOscillator();
    const g = _audio.createGain();
    o.type = type || 'sine';
    o.frequency.value = freq;
    g.gain.value = 0.06;
    o.connect(g); g.connect(_audio.destination);
    o.start();
    g.gain.exponentialRampToValueAtTime(0.0001, _audio.currentTime + (dur || 0.12));
    o.stop(_audio.currentTime + (dur || 0.12) + 0.02);
  } catch (e) { /* 无音频环境忽略 */ }
}

function repHit(delta, why) {
  const r = state.run;
  if (!r) return;
  r.rep = Math.max(0, r.rep + delta);
  const chip = $('repChip');
  chip.textContent = String(r.rep);
  chip.classList.remove('hit');
  void chip.offsetWidth;
  chip.classList.add('hit');
  pushEvent(why + '：声誉 ' + delta, true);
  beep(180, 0.16, 'square');
}

function pushEvent(text, bad) {
  const feed = $('eventFeed');
  const line = el('div', 'ev' + (bad ? ' bad' : ''));
  // 事件时间用值班经过时间（T+mm:ss），不混入真实墙钟（审计 A11：
  // 游戏世界是大促夜，真实时刻 16:25 会破坏世界观）
  line.textContent = 'T+' + mmss(elapsedSec()) + ' ' + text;
  feed.appendChild(line);
  while (feed.children.length > 4) feed.removeChild(feed.firstChild);
}

function bumpLoss() {
  const v = $('lossValue');
  v.classList.remove('bump');
  void v.offsetWidth;
  v.classList.add('bump');
}

function runGrade(rep) {
  if (rep >= 90) return 'S';
  if (rep >= 75) return 'A';
  if (rep >= 60) return 'B';
  return 'C';
}

/* ---------------- 屏幕切换 ---------------- */

const SCREENS = ['knowledge', 'case', 'list', 'brief', 'play', 'review'];

function renderNavLevel() {
  const id = (state.session && state.session.level_id) || (state.brief && state.brief.id) || '';
  const n = $('navLevel');
  if (n) {
    n.textContent = id ? ('当前事故 ' + id) : '未认领事故';
    n.classList.toggle('idle', !id);
  }
}

function showScreen(name) {
  if (state.screen === 'play' && name !== 'play') {
    state.playAccum += (Date.now() - state.resumeAt) / 1000;
  }
  if (name === 'play' && state.screen !== 'play') {
    state.resumeAt = Date.now();
  }
  state.screen = name;
  for (const s of SCREENS) $('screen-' + s).hidden = (s !== name);
  const idx = SCREENS.indexOf(name);
  document.querySelectorAll('.nav-step').forEach((n) => {
    const i = SCREENS.indexOf(n.dataset.nav);
    n.classList.toggle('active', i === idx);
    n.classList.toggle('done', i < idx);
  });
  window.scrollTo(0, 0);
  renderNavLevel();
  const br = $('btnRestart'); if (br) br.hidden = name !== 'play';
}

function elapsedSec() {
  return state.playAccum + (state.screen === 'play' ? (Date.now() - state.resumeAt) / 1000 : 0);
}

/* ---------------- 事故队列 ---------------- */

async function loadLevels() {
  const data = await api('/api/levels');
  state.levels = data.levels;
  const [actsData, knowData] = await Promise.all([
    api('/api/acts').catch(() => ({ acts: [] })),
    api('/api/knowledge').catch(() => ({ total: 0 })),
  ]);
  state.acts = actsData.acts || [];
  state.topicTotal = knowData.total || 0;
  const knowTotal = $('knowTotal');
  if (knowTotal) knowTotal.textContent = state.topicTotal + ' 个知识点';
  pickDaily();
  saveCareer();
  renderQueue();
  $('campMap').hidden = false;
  $('dsInbox').hidden = true;
  renderDuty();
  showScreen('list');
}

function sevOf(lv) {
  // 决策关（架构/混沌/机制）没有告警级别，单独标记（审计 GK-15）。
  if (lv && lv.decision) return 'dec';
  // 告警级别以关卡叙事声明为准（incident.severity → API severity 字段），
  // 难度推导只是兜底（审计 A5：L01 叙事 P1→P0，难度 2 却推导出 P2 非核心）。
  const sev = lv && (lv.severity || (lv.incident && lv.incident.severity));
  if (sev === 'p0' || sev === 'p1' || sev === 'p2') return sev;
  const d = Number((lv && lv.difficulty) || 3);
  return d >= 5 ? 'p0' : (d >= 4 ? 'p1' : 'p2');
}

function impactExcerpt(lv) {
  const t = lv.impact || lv.incident_title || '';
  const first = String(t).split(/[；;]/)[0];
  return first.length > 46 ? first.slice(0, 45) + '…' : first;
}

function renderQueue() {
  const c = state.career;
  const doneN = Object.keys(c.levels).length;
  const sN = Object.keys(c.levels).filter((id) => c.levels[id].grade === 'S').length;
  const openN = state.levels.filter((l) => !c.levels[l.id] && actUnlocked(Number(l.act))).length;

  const filters = $('queueFilters');
  filters.innerHTML = '';
  const defs = [
    ['all', '全部', state.levels.length],
    ['open', '待认领', openN],
    ['done', '已复盘', doneN],
    ['S', 'S 级', sN + '/' + state.levels.length],
  ];
  for (const [key, label, cnt] of defs) {
    const b = el('button', state.filter === key ? 'on' : '');
    b.appendChild(document.createTextNode(label));
    b.appendChild(el('span', 'cnt', String(cnt)));
    b.addEventListener('click', () => { state.filter = key; renderQueue(); });
    filters.appendChild(b);
  }

  const wrap = $('queueList');
  wrap.innerHTML = '';
  for (const act of state.acts) {
    const no = Number(act.no);
    let inAct = state.levels.filter((lv) => Number(lv.act) === no);
    if (!inAct.length) continue;
    if (state.filter === 'open') inAct = inAct.filter((lv) => !c.levels[lv.id] && actUnlocked(no));
    if (state.filter === 'done') inAct = inAct.filter((lv) => c.levels[lv.id]);
    if (state.filter === 'S') inAct = inAct.filter((lv) => (c.levels[lv.id] || {}).grade === 'S');
    if (!inAct.length) continue;

    const shift = el('div', 'shift');
    shift.appendChild(el('span', 'no', 'SHIFT ' + pad2(no)));
    shift.appendChild(el('span', 'nm', act.title));
    shift.appendChild(el('span', 'ds', act.desc || ''));
    wrap.appendChild(shift);

    const unlocked = actUnlocked(no);
    for (const lv of inAct) {
      const entry = c.levels[lv.id];
      const row = el('button', 'qrow' + (entry ? ' done' : (unlocked ? ' open ' + sevOf(lv) : ' locked')));
      if (!entry && unlocked) row.appendChild(el('span', 'rail'));
      const sevCell = el('span');
      sevCell.appendChild(el('span', 'sev ' + sevOf(lv), sevOf(lv).toUpperCase()));
      row.appendChild(sevCell);
      const idCell = el('span', 'qid');
      idCell.appendChild(el('b', null, lv.id));
      idCell.appendChild(document.createTextNode('难度 ' + lv.difficulty));
      row.appendChild(idCell);
      const titleCell = el('span');
      titleCell.appendChild(el('span', 'qtitle', lv.title));
      titleCell.appendChild(el('span', 'qimpact', impactExcerpt(lv)));
      row.appendChild(titleCell);
      const metaCell = el('span', 'qmeta');
      metaCell.appendChild(el('b', null, lv.steps + ' 步'));
      if (c.daily.levelId === lv.id && !c.daily.done) {
        metaCell.appendChild(document.createTextNode(' · 今日值班单'));
      }
      row.appendChild(metaCell);
      const stCell = el('span', 'qstatus');
      if (entry) {
        stCell.className = 'qstatus st-done';
        stCell.appendChild(el('span', 'stamp', '已复盘'));
        stCell.appendChild(el('span', 'stamp grade', entry.grade));
      } else if (unlocked) {
        stCell.className = 'qstatus st-open';
        stCell.appendChild(el('span', 'dot'));
        stCell.appendChild(document.createTextNode('待认领'));
        row.appendChild(el('span', 'claim', '认领处置 →'));
      } else {
        stCell.className = 'qstatus st-lock';
        stCell.appendChild(document.createTextNode('未触发'));
      }
      row.appendChild(stCell);
      row.addEventListener('click', () => {
        if (!unlocked && !entry) { toast('先处置上一班次的任意一单，这一班次才会触发。'); return; }
        openLevel(lv.id);
      });
      wrap.appendChild(row);
    }
  }

  const daily = $('btnDaily');
  const note = $('dailyNote');
  if (c.daily.levelId) {
    const lv = state.levels.find((l) => l.id === c.daily.levelId);
    daily.hidden = false;
    daily.textContent = c.daily.done ? '今日值班单已完成' : '今日值班单 · 经验 ×1.5';
    daily.disabled = c.daily.done;
    note.textContent = lv ? ('今日值班单：' + lv.id + ' ' + lv.title.slice(0, 28) + ' · 由日期种子选出，偏向最久未玩') : '';
    daily.onclick = () => openLevel(c.daily.levelId);
  } else {
    daily.hidden = true;
    note.textContent = '';
  }

  const cont = $('btnContinue');
  if (state.lastLevel && state.levels.some((l) => l.id === state.lastLevel)) {
    cont.hidden = false;
    cont.textContent = (c.levels[state.lastLevel] ? '重看 ' : '继续 ') + state.lastLevel;
    cont.onclick = () => openLevel(state.lastLevel);
  } else {
    cont.hidden = true;
  }
  renderInboxPanel();
  renderReviewQueue();
  renderInbox();
  renderMap();
}

function renderInboxPanel() {
  const panel = $('inboxPanel');
  const due = dueInbox();
  if (!panel.hidden) {
    panel.innerHTML = '';
    if (!due.length) panel.appendChild(el('div', 'inbox-item', '没有未读通报。'));
    for (const m of due) {
      const row = el('div', 'inbox-item');
      row.appendChild(el('span', 't', dayKey(new Date(m.deliverAt))));
      row.appendChild(el('span', null, m.text));
      panel.appendChild(row);
    }
  }
}

/* ---------------- 简报 ---------------- */

async function openBrief(levelId) {
  state.brief = await api('/api/level?id=' + encodeURIComponent(levelId));
  const b = state.brief;
  state.lastLevel = levelId;
  state.career.lastLevel = levelId;
  saveCareer();

  try {
    const sess = await post('/api/session', { level_id: levelId });
    state.session = sess;
    state.cluster = await api('/api/cluster?sid=' + encodeURIComponent(sess.sid));
  } catch (e) {
    state.cluster = null;
    console.warn('拉取集群拓扑失败：', e && e.message ? e.message : e);
  }
  renderArchPanel();
  const inc = b.incident || {};

  const card = $('incidentCard');
  card.innerHTML = '';
  card.appendChild(el('span', 'incident-tag', '故障通报'));
  card.appendChild(el('h2', null, inc.title || b.title));
  const meta = el('div', 'incident-meta');
  for (const [k, v] of [
    ['SLA', inc.sla_deadline_minutes + ' 分钟'],
    ['关卡', b.id],
    ['命名空间', 'ecommerce-prod'],
  ]) {
    const s = el('span');
    s.appendChild(document.createTextNode(k + ' '));
    s.appendChild(el('b', null, String(v)));
    meta.appendChild(s);
  }
  card.appendChild(meta);
  if (inc.timeline && inc.timeline.length) {
    const ul = el('ul', 'timeline');
    for (const line of inc.timeline) ul.appendChild(el('li', null, line));
    card.appendChild(ul);
  }
  if (inc.impact) card.appendChild(el('div', 'impact', inc.impact));

  const cl = $('conceptLine');
  cl.innerHTML = '';
  cl.appendChild(el('span', 'concept-tag', b.concept || ''));
  // concepts 可能是字符串或 {name, note} 对象（API 归一化形状），直接渲染对象会变 [object Object]
  for (const c of (b.concepts || [])) cl.appendChild(el('span', 'concept-tag', (c && c.name) ? c.name : c));

  $('theoryText').innerHTML = '';
  $('theoryText').appendChild(richText(b.theory || ''));

  renderPagerPanel(b, inc);
  renderDeepContent(b);

  const tp = $('toolsPanel');
  tp.innerHTML = '';
  tp.appendChild(el('h3', 'side-title', '这一关你会用到的命令'));
  const tl = el('ul', 'tool-list');
  for (const t of (b.tools_intro || [])) tl.appendChild(el('li', null, t));
  tp.appendChild(tl);

  const cp = $('criteriaPanel');
  cp.innerHTML = '';
  cp.appendChild(el('h3', 'side-title', '通关标准'));
  const cl2 = el('ul', 'criteria-list');
  for (const c of (b.success_criteria || [])) cl2.appendChild(el('li', null, c));
  cp.appendChild(cl2);

  const sp = $('symptomPanel');
  sp.innerHTML = '';
  sp.appendChild(el('h3', 'side-title', '这一类故障的排查顺序'));
  const ol = el('ol', 'criteria-list');
  for (const line of [
    '先看 Pod 状态：READY、STATUS、RESTARTS 三列',
    '再看事件流：reason 是分类，message 才是病因',
    '然后看具体对象：describe pod / describe deployment',
    '最后看周边关系：endpoints、quota、nodes、configmap',
    '确认根因后再动手改，改完要验证现象是否消失',
  ]) ol.appendChild(el('li', null, line));
  sp.appendChild(ol);

  showScreen('brief');
}

/* ---------------- 处置 ---------------- */

/* 资损速率解析自关卡 incident.impact 的真实文本，不 invent 数字。
 * 优先金额口径（"30 分钟内直接损失约 24 万元"），退而求笔数口径（"每分钟约 340 笔"）。 */
function parseImpactRate(impact) {
  const t = String(impact || '');
  const wan = t.match(/([\d.]+)\s*万元/);
  const mins = t.match(/(\d+)\s*分钟/);
  if (wan && mins) {
    const perSec = parseFloat(wan[1]) * 10000 / (parseInt(mins[1], 10) * 60);
    return { kind: 'money', perSec: perSec, cal: '模拟口径 · impact 文本 ' + wan[1] + ' 万元/' + mins[1] + ' 分钟折算' };
  }
  const orders = t.match(/每分钟约?\s*([\d.]+)\s*笔/);
  if (orders) {
    return { kind: 'orders', perSec: parseFloat(orders[1]) / 60, cal: '模拟口径 · impact 文本 ' + orders[1] + ' 笔/分' };
  }
  return { kind: 'none', perSec: 0, cal: '本关 impact 未给速率' };
}

function initTension() {
  const inc = (state.brief && state.brief.incident) || {};
  state.lossRate = parseImpactRate(inc.impact);
  state.loss = 0;
  state.stopped = false;
  state.finalLoss = 0;
  state.playAccum = 0;
  state.resumeAt = Date.now();
  state.actionLog = [];
  resetComms(state.brief);
  state.run = { rep: 100, mult: 1, combo: 0, half: false, breached: false, escal: 0 };
  state.comboBest = 0;
  $('repChip').textContent = '100';
  $('comboChip').hidden = true;
  $('eventFeed').innerHTML = '';
  $('stepBar').style.width = '0';
  $('tensionBar').classList.remove('stopped');
  $('vignette').style.opacity = '1';
  $('noticeLine').textContent = '';
  $('reviewEntry').hidden = true;
  $('reviewEntry').classList.remove('show');
  $('slaBox').classList.remove('over');
  $('slaBox').innerHTML = 'SLA ' + (inc.sla_deadline_minutes || 30) + ' 分 · 已用 <b id="slaElapsed">00:00</b>';
  $('lossCal').textContent = state.lossRate.cal;
  renderLoss();
}

function renderLoss() {
  const v = $('lossValue');
  if (!state.lossRate || state.lossRate.kind === 'none') { v.textContent = '--'; return; }
  v.textContent = state.lossRate.kind === 'money' ? fmtMoney(state.loss) : Math.floor(state.loss).toLocaleString('en-US') + ' 笔';
}

function startPlay() {
  const brief = state.brief;
  let data = state.session;
  if (!data || data.level_id !== brief.id) {
    return post('/api/session', { level_id: brief.id }).then((d) => {
      state.session = d;
      enterPlay();
    });
  }
  enterPlay();
  return Promise.resolve();
}

function enterPlay() {
  state.session.brief = state.brief;
  $('termOut').innerHTML = '';
  $('hintBox').hidden = true;
  $('hintBox').textContent = '';
  $('btnHint').disabled = false;
  $('btnRestart').hidden = false;
  $('scoreChip').hidden = true;
  renderInitialObs();
  initTension();
  showScreen('play');
  renderStep();
  refreshCluster();
}

/* 初始现场：会话创建时服务端已预跑第一步观察，点开即有集群现场；
   「看哪里」注解这份输出（state.lastFocus），执行新命令后跟随更新。 */
function renderInitialObs() {
  const io = state.session && state.session.initial_observation;
  if (io) {
    appendTerminal(io.command, io.output || {}, io.focus || '', io.read || '', io.step_id || 'd0');
    state.lastFocus = io.focus || '';
  } else {
    state.lastFocus = '';
  }
}

/* ---------------- 决策时刻推理链：why 卡 / read 卡 / 知识点抽屉 ---------------- */
function renderWhyBox(cur) {
  const box = $('whyBox');
  if (!box) return;
  const why = cur.why || '';
  const chips = cur.knowledge || [];
  if (!why && !chips.length) { box.hidden = true; box.innerHTML = ''; return; }
  box.hidden = false;
  box.classList.remove('collapsed');
  box.dataset.authored = cur.authored ? '1' : '0';
  box.innerHTML = '';
  const head = el('div', 'why-head');
  head.appendChild(el('span', 'why-tag', cur.authored ? '推理链' : '本步判据'));
  const tog = el('button', 'why-toggle');
  tog.textContent = '收起';
  tog.setAttribute('aria-expanded', 'true');
  tog.addEventListener('click', () => {
    const c = box.classList.toggle('collapsed');
    tog.textContent = c ? '展开' : '收起';
    tog.setAttribute('aria-expanded', c ? 'false' : 'true');
  });
  head.appendChild(tog);
  box.appendChild(head);
  const body = el('div', 'why-body');
  for (const seg of why.split('\n')) if (seg.trim()) body.appendChild(el('p', null, seg));
  box.appendChild(body);
  if (chips.length) {
    const row = el('div', 'know-chips');
    for (const k of chips) {
      const chip = el('button', 'know-chip');
      chip.dataset.topic = k.id;
      chip.textContent = k.title || k.id;
      chip.addEventListener('click', () => openKnowDrawer(k.id));
      row.appendChild(chip);
    }
    box.appendChild(row);
  }
}

function renderReadBox(read, command, stepId) {
  const box = $('readBox');
  if (!box) return;
  if (!read) { box.hidden = true; box.innerHTML = ''; return; }
  box.hidden = false;
  box.dataset.step = stepId || '';
  box.innerHTML = '';
  const head = el('div', 'read-head');
  head.appendChild(el('span', 'read-tag', '怎么读'));
  head.appendChild(el('span', 'read-cmd', command || ''));
  box.appendChild(head);
  const body = el('div', 'read-body');
  for (const seg of String(read).split('\n')) if (seg.trim()) body.appendChild(el('p', null, seg));
  box.appendChild(body);
}

async function openKnowDrawer(topicId) {
  const d = $('knowDrawer');
  if (!d) return;
  const t = await api('/api/knowledge/topic?id=' + encodeURIComponent(topicId));
  d.hidden = false;
  d.innerHTML = '';
  d.appendChild(el('h3', 'side-title', t.title || topicId));
  d.appendChild(el('div', 'know-group-name', t.group || ''));
  const sec = (label, text) => {
    if (!text) return;
    d.appendChild(el('div', 'topic-q', label));
    d.appendChild(el('div', 'topic-a', text));
  };
  sec('是什么', t.what);
  sec('为什么这样设计', t.why);
  if ((t.interview || []).length) {
    sec('面试首问', t.interview[0].question);
    sec('答题要点', t.interview[0].answer);
  }
  if ((t.diagnostics || []).length) sec('排查判据', t.diagnostics.join('；'));
  const foot = el('div', 'know-foot');
  const close = el('button', 'know-chip');
  close.textContent = '收起';
  close.addEventListener('click', () => { d.hidden = true; });
  const full = el('button', 'know-chip');
  full.textContent = '在知识库读全文';
  full.addEventListener('click', () => {
    d.hidden = true;
    showScreen('knowledge');
    openTopic(topicId);
  });
  foot.appendChild(close);
  foot.appendChild(full);
  d.appendChild(foot);
}

function renderStep() {
  const s = state.session;
  if (!s) return;
  const cur = s.current;
  renderTermContext();
  if (!cur) { finishPlay(); return; }

  const isFix = cur.kind === 'fix';
  const isDec = cur.kind === 'decision';
  const kinds = s.step_kinds || [];
  const decTotal = kinds.filter((k) => k === 'decision').length;
  const decBefore = kinds.slice(0, s.step_index).filter((k) => k === 'decision').length;
  const diagTotal = (s.has_fix_step ? s.total_steps - 1 : s.total_steps) - decTotal;
  $('stepBadge').textContent = isFix ? '修复'
    : isDec ? ('决策 ' + (decBefore + 1) + ' / ' + decTotal)
    : ('诊断 ' + (s.step_index + 1 - decBefore) + ' / ' + diagTotal);
  $('taskTitle').textContent = cur.title;
  $('taskDesc').textContent = cur.description || '';
  renderWhyBox(cur);

  const fb = $('focusBox');
  // 提示注解「最新一份输出」，不是预览下一步：点开时注解初始现场，
  // 执行后注解刚产出的输出；下一步的指引在任务标题与候选动作里。
  const focusText = state.lastFocus || cur.focus;
  if (focusText) {
    fb.hidden = false;
    fb.innerHTML = '';
    fb.appendChild(el('span', 'focus-tag', '看哪里'));
    fb.appendChild(el('span', 'focus-text', focusText));
  } else {
    fb.hidden = true;
  }

  const box = $('choices');
  box.innerHTML = '';
  for (const c of cur.choices) {
    const btn = el('button', 'choice');
    btn.appendChild(el('span', 'choice-mark'));
    btn.appendChild(el('span', 'choice-cmd', c.label || c.command));
    btn.appendChild(glossLine(c.command));
    btn.addEventListener('click', () => doAction(btn, c.command, cur));
    box.appendChild(btn);
  }
  $('termMeta').textContent = '第 ' + (s.step_index + 1) + ' / ' + s.total_steps + ' 步';
  $('stepsLeft').textContent = '还差 ' + (s.total_steps - s.step_index) + ' 步';
  $('stepBar').style.width = Math.round(s.step_index * 100 / s.total_steps) + '%';
  renderProgress();
  refreshCluster();
}

/* ---------------- 集群总览 ---------------- */

async function refreshCluster() {
  if (!state.session) return;
  let snap;
  try {
    snap = await api('/api/cluster?sid=' + encodeURIComponent(state.session.sid));
  } catch (e) { return; }
  state.cluster = snap;

  const sum = snap.summary || {};
  $('clusterMeta').textContent =
    sum.total + ' 个服务 · ' + sum.healthy + ' 正常 · ' +
    (sum.degraded + sum.failed + sum.no_endpoints) + ' 异常';

  const table = $('clusterTable');
  table.innerHTML = '';
  const head = document.createElement('tr');
  for (const [label, cls] of [['服务', 'svc-name'], ['就绪', ''], ['状态', '']]) {
    const th = document.createElement('th');
    th.textContent = label;
    if (cls) th.className = cls;
    head.appendChild(th);
  }
  table.appendChild(head);

  const HEALTH = {
    healthy: ['ok', '正常'],
    degraded: ['warn', '降级'],
    failed: ['bad', '失败'],
    'no-endpoints': ['warn', '无端点'],
    unknown: ['warn', '未知'],
  };
  for (const svc of snap.services || []) {
    const tr = document.createElement('tr');
    tr.dataset.svc = svc.name;
    if (svc.health === 'degraded' || svc.health === 'failed') tr.className = 'bad';
    else if (svc.health !== 'healthy') tr.className = 'warn';
    const name = document.createElement('td');
    name.className = 'svc-name';
    name.title = svc.role || svc.name;
    const [dotCls, label] = HEALTH[svc.health] || ['warn', svc.health];
    const dot = document.createElement('span');
    dot.className = 'dot ' + dotCls;
    name.appendChild(dot);
    name.appendChild(document.createTextNode(svc.name));
    tr.appendChild(name);
    const ready = document.createElement('td');
    ready.textContent = svc.ready;
    tr.appendChild(ready);
    const st = document.createElement('td');
    st.textContent = label;
    tr.appendChild(st);
    table.appendChild(tr);
  }

  const impact = snap.impact || {};
  const box = $('impactBox');
  if (impact.root_cause) {
    box.hidden = false;
    box.innerHTML = '';
    box.appendChild(el('span', 'impact-tag', '疑似源头'));
    const b = document.createElement('b');
    b.textContent = impact.root_cause;
    box.appendChild(b);
    if ((impact.direct_impact || []).length) {
      box.appendChild(document.createTextNode('　直接依赖它的（受影响）：' + impact.direct_impact.join('、')));
    }
    if ((impact.depends_on || []).length) {
      box.appendChild(document.createTextNode('　它依赖的上游：' + impact.depends_on.join('、')));
    }
    if ((impact.indirect_impact || []).length) {
      box.appendChild(document.createTextNode('　间接受影响：' + impact.indirect_impact.join('、')));
    }
  } else {
    box.hidden = true;
  }
  renderTermContext();
}

function renderProgress() {
  const s = state.session;
  const list = $('progressList');
  list.innerHTML = '';
  const total = s.total_steps;
  const kinds = s.step_kinds || [];
  for (let i = 0; i < total; i++) {
    const li = el('li');
    const kind = kinds[i] || (s.has_fix_step && i === total - 1 ? 'fix' : 'diagnosis');
    const ord = kinds.slice(0, i + 1).filter((k) => k === kind).length;
    const label = kind === 'fix' ? '修复动作' : kind === 'decision' ? ('决策 ' + ord) : ('诊断 ' + ord);
    if (i < s.step_index) { li.className = 'done'; li.textContent = label; }
    else if (i === s.step_index) { li.className = 'current'; li.textContent = label + '（当前）'; }
    else li.textContent = label;
    list.appendChild(li);
  }
}

async function doAction(btn, command, cur) {
  const all = Array.from($('choices').children);
  all.forEach((b) => { b.disabled = true; });

  let res;
  try {
    res = await post('/api/action', { sid: state.session.sid, command });
  } catch (err) {
    all.forEach((b) => { b.disabled = false; });
    toast('动作没能执行：' + err.message);
    return;
  }

  const out = res.output || {};
  // 注解锚定实际执行的命令（审计 A1）：服务端按命令匹配 read/focus，
  // 选错干扰项时不再把期望步的注解套在干扰项输出上。
  appendTerminal(command, out, res.focus || (cur && cur.focus) || '', res.read || '', cur && cur.id);
  state.lastFocus = res.focus || (cur && cur.focus) || '';
  state.actionLog.push({ t: elapsedSec(), command: command, correct: !!res.correct,
                         decision: cur.kind === 'decision' });

  // 决策步：任何选择都推进（服务器已推进），无条件同步 session——
  // 原 wrong 分支不更新 session，决策关选非参考项会卡死在旧步。
  // 权衡不是误判：不做对错脉冲、不扣声誉、不清连击、不罚资损。
  if (cur.kind === 'decision') {
    state.session = res.state;
    toast(res.message || '决策已记录。');
    if (res.finished) {
      state.finalElapsed = (res.state && res.state.elapsed) || elapsedSec();
      runRecoverySequence();
      return;
    }
    setTimeout(() => { renderStep(); }, 300);
    return;
  }

  if (res.correct) {
    btn.classList.add('is-right');
    if (state.run) {
      state.run.combo += 1;
      state.comboBest = Math.max(state.comboBest, state.run.combo);
      if (state.run.combo >= 2) {
        $('comboChip').hidden = false;
        $('comboVal').textContent = String(state.run.combo);
      }
    }
    beep(880, 0.09);
    state.session = res.state;
    if (res.finished) {
      state.finalElapsed = (res.state && res.state.elapsed) || elapsedSec();
      runRecoverySequence();
      return;
    }
    refreshCluster();
    setTimeout(() => { renderStep(); }, 420);
  } else {
    refreshCluster();
    btn.classList.add('is-wrong');
    if (state.run) {
      state.run.combo = 0;
      $('comboChip').hidden = true;
      repHit(-8, '误判方向');
      if (state.lossRate && state.lossRate.perSec > 0) {
        state.loss += state.lossRate.perSec * 30 * state.run.mult;
        renderLoss();
        bumpLoss();
      }
    }
    toast(res.message || '这个方向查下去，现场就是这样。');
    const cb = $('correctionBox');
    if (res.correction) {
      cb.hidden = false;
      cb.textContent = '你的模型哪一步错了：' + res.correction;
    } else {
      cb.hidden = true;
    }
    setTimeout(() => {
      all.forEach((b) => { b.disabled = false; });
      btn.classList.remove('is-wrong');
    }, 700);
  }
}

/* 作者时刻：修复成功 = 界面安静下来。
 * 集群按引擎影响面依赖序（叶子先、根后）逐行转绿 → 资损冻结 → 红晕撤场 →
 * 恢复通报逐字打出 → 复盘入口浮现。不自动跳转，安静本身是奖励。 */
function runRecoverySequence() {
  const impact = (state.cluster && state.cluster.impact) || {};
  const order = (impact.indirect_impact || [])
    .concat(impact.direct_impact || [])
    .concat(impact.root_cause ? [impact.root_cause] : []);
  const table = $('clusterTable');
  const oldBad = Array.from(table.querySelectorAll('tr.bad, tr.warn')).map((tr) => tr.dataset.svc);

  refreshCluster().then(() => {
    const rows = Array.from(table.querySelectorAll('tr[data-svc]'));
    let i = 0;
    for (const name of order) {
      if (oldBad.indexOf(name) < 0) continue;
      const tr = rows.find((r) => r.dataset.svc === name);
      if (!tr) continue;
      tr.classList.add('rec', 'bad');
      tr.lastElementChild.textContent = '降级';
      const delay = 300 + i * 45;
      i++;
      setTimeout(() => {
        tr.classList.remove('bad', 'warn');
        tr.lastElementChild.textContent = '正常';
        const dot = tr.querySelector('.dot');
        if (dot) dot.className = 'dot ok';
      }, delay);
    }
  });

  setTimeout(() => {
    state.stopped = true;
    state.finalLoss = state.loss;
    $('tensionBar').classList.add('stopped');
    renderLoss();
    if (!state.lossRate || state.lossRate.kind === 'none') {
      $('lossValue').textContent = '观察完成';
    } else {
      $('lossValue').textContent += ' · 已止损';
    }
  }, 800);
  setTimeout(() => { $('vignette').style.opacity = '0'; }, 1100);
  setTimeout(() => {
    const d = new Date();
    const stamp = pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds());
    const dec = !!(state.brief && state.brief.decision);
    const obs = !dec && (!state.lossRate || state.lossRate.kind === 'none');
    const msg = dec
      ? '【决策通报】' + stamp + ' 决策链走完，终态按原则验收。'
      : obs
      ? '【观察通报】' + stamp + ' 现场读数已读完整，本关为观察训练，不执行修复。'
      : '【恢复通报】' + stamp + ' ' + (impact.root_cause || state.brief.id) + ' 副本就绪，链路恢复，影响时长 ' +
        mmss(state.finalElapsed).replace(':', ' 分 ') + ' 秒。';
    const n = $('noticeLine');
    let i = 0;
    const t = setInterval(() => {
      i++;
      n.textContent = msg.slice(0, i);
      if (i >= msg.length) clearInterval(t);
    }, 18);
  }, 1400);
  setTimeout(() => {
    const entry = $('reviewEntry');
    entry.hidden = false;
    entry.classList.add('show');
  }, 2200);
}

/* 核心判据字段标红：让提示里说的「看哪里」在输出里一眼可见 */
const HL_RE = /(Replicas:[^\n]*|Exit Code:\s*\d+|Restart Count:\s*\d+|Ready:\s*(?:True|False)|Reason:\s*[A-Za-z]+|State:\s*[A-Za-z]+|Last State:[^\n]*|ERROR[^\n]*|&lt;none&gt;|\b\d+\/\d+\b|\b(?:CrashLoopBackOff|ContainerCreating|ImagePullBackOff|ErrImagePull|NotReady|Running|Pending|Completed|Terminating|Ready|Warning|BackOff|Failed|Unhealthy|FailedScheduling|OOMKilled|NoEndpoints)\b)/g;
/* 焦点驱动标红：当前步「看哪里」点名的字段，连值一起红加粗 */
const FOCUS_KEYS = [
  /Exit Code:\s*\d+/g, /Last State:[^\n]*/g, /Restart Count:\s*\d+/g, /RESTARTS/g,
  /Replicas:[^\n]*/g, /READY/g, /STATUS/g, /Environment:[^\n]*/g, /DATABASE_URL/g,
  /Reason:\s*[A-Za-z]+/g, /Ready:\s*(?:True|False)/g, /ENDPOINTS/g, /&lt;none&gt;/g,
  /State:\s*[A-Za-z]+/g, /LAG/g, /used_memory/g, /connected_clients/g, /Threads_connected/g,
  /IOPS/g, /util/g, /await/g, /FGC/g, / nid=[^\n]*/g, /Allocatable:[^\n]*/g,
  /Selector:[^\n]*/g, /TargetPort/g, /PortRange/g, /Whitelist/g, /SecurityIPList/g,
];
function focusKeysFrom(focus) {
  if (!focus) return [];
  const keys = [];
  const probes = [
    ['Exit Code', /Exit Code:\s*\d+/g], ['Last State', /Last State:[^\n]*/g],
    ['Restart', /Restart Count:\s*\d+/g], ['RESTARTS', /RESTARTS/g],
    ['Replicas', /Replicas:[^\n]*/g], ['READY', /READY/g], ['STATUS', /STATUS/g],
    ['Environment', /Environment:[^\n]*/g], ['DATABASE_URL', /DATABASE_URL/g],
    ['Reason', /Reason:\s*[A-Za-z]+/g], ['Ready', /Ready:\s*(?:True|False)/g],
    ['endpoints', /ENDPOINTS/g], ['none', /&lt;none&gt;/g], ['State', /State:\s*[A-Za-z]+/g],
    ['LAG', /LAG/g], ['used_memory', /used_memory/g], ['connected_clients', /connected_clients/g],
    ['Threads_connected', /Threads_connected/g], ['IOPS', /IOPS/g], ['util', /util/g],
    ['await', /await/g], ['FGC', /FGC/g], ['Allocatable', /Allocatable:[^\n]*/g],
    ['Selector', /Selector:[^\n]*/g], ['TargetPort', /TargetPort/g], ['PortRange', /PortRange/g],
    ['白名单', /SecurityIPList/g],
  ];
  for (const [word, re] of probes) if (focus.includes(word)) keys.push(re);
  return keys;
}
/* 焦点文本里点名的字段名（TimeoutMs/BlastRadius/BackendServerPort 这类）。
   通用提取而不是逐栈维护探针表：新栈加进来不用改这里，
   focus 文案里写了什么字段，输出里含该字段的行就整行加粗。 */
const FOCUS_STOP = new Set(['kubectl', 'aliyun', 'dep', 'app', 'the', 'and', 'for', 'with', 'vs']);
function focusTokens(focus) {
  if (!focus) return [];
  const toks = (focus.match(/[A-Za-z_][A-Za-z0-9_]+/g) || [])
    .filter((t) => !FOCUS_STOP.has(t.toLowerCase()));
  return Array.from(new Set(toks));
}
function lineHasFocus(text, focus) {
  if (!focus) return false;
  for (const re of focusKeysFrom(focus)) if (text.match(re)) return true;
  return focusTokens(focus).some((t) => text.includes(t));
}
function hlLine(text, focus) {
  const esc = text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  let out = esc.replace(HL_RE, '<span class="hl">$1</span>');
  for (const re of focusKeysFrom(focus)) {
    out = out.replace(re, (m) => m.includes('class="hl"') ? m : '<span class="hl-focus">' + m + '</span>');
  }
  // 焦点点名的字段名本身朱红加粗（通用 token，覆盖 dep/cloud 等新栈字段）。
  // 已落在其它 span 里的匹配跳过，避免嵌套重复包裹。
  for (const t of focusTokens(focus)) {
    const re = new RegExp('(?<![A-Za-z0-9_])' + t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '(?![A-Za-z0-9_])', 'g');
    out = out.replace(re, (m, off) => {
      if (out.lastIndexOf('<span', off) > out.lastIndexOf('</span>', off)) return m;
      return '<span class="hl-focus">' + m + '</span>';
    });
  }
  if (lineHasFocus(text, focus)) out = '<span class="hl-focus-line">' + out + '</span>';
  return out;
}

function appendTerminal(command, out, focus, read, stepId) {
  const pre = $('termOut');
  if (focus === undefined) {
    focus = (state.session && state.session.current && state.session.current.focus) || '';
  }
  if (!pre.firstChild) pre.appendChild(el('span', 'empty', '还没有执行任何动作。'));
  const empty = pre.querySelector('.empty');
  if (empty) empty.remove();
  const cmd = el('div', 'cmd-line');
  cmd.textContent = '$ ' + command;
  pre.appendChild(cmd);
  const gm = el('div', 'cmd-means');
  gm.textContent = '└ ' + explainCommand(command).summary;
  pre.appendChild(gm);
  const body = (out.stdout || '') + (out.stderr || '');
  if (!body.trim()) {
    pre.appendChild(el('div', 'empty', '（无输出）'));
    pre.scrollTop = pre.scrollHeight;
    renderReadBox(read, command, stepId);
    return;
  }
  const lines = body.replace(/\n+$/, '').split('\n');
  const nodes = lines.map((line) => {
    const d = el('div', out.stderr && line === out.stderr.trim() ? 'err-line' : null);
    d.innerHTML = hlLine(line, focus);
    d.style.opacity = '0';
    pre.appendChild(d);
    return d;
  });
  const step = Math.max(6, Math.min(18, Math.floor(500 / Math.max(lines.length, 1))));
  nodes.forEach((d, i) => setTimeout(() => {
    d.style.opacity = '1';
    pre.scrollTop = pre.scrollHeight;
  }, i * step));
  renderReadBox(read, command, stepId);
}

async function askHint() {
  try {
    const res = await post('/api/hint', { sid: state.session.sid });
    $('hintBox').hidden = false;
    $('hintBox').textContent = res.hint || '这一关没有更多提示了。';
    $('btnHint').disabled = true;
    repHit(-5, '动用提示');
  } catch (err) {
    toast('提示取不到：' + err.message);
  }
}

/* 处置页常驻 tick：SLA 已用时 + 资损累计。只展示，不进分数。 */
setInterval(() => {
  if (state.screen !== 'play' || !state.session) return;
  const e = elapsedSec();
  const slaEl = $('slaElapsed');
  if (slaEl) slaEl.textContent = mmss(e);
  const inc = (state.brief && state.brief.incident) || {};
  const limit = (inc.sla_deadline_minutes || 30) * 60;
  $('slaBox').classList.toggle('over', e > limit);
  if (!state.stopped && state.lossRate && state.lossRate.perSec > 0) {
    state.loss += state.lossRate.perSec * (state.run ? state.run.mult : 1);
    renderLoss();
  }
  pushDueComms(false);
  const r = state.run;
  if (r && !state.stopped) {
    const limit = (inc.sla_deadline_minutes || 30) * 60;
    if (!r.half && e >= limit * 0.5) {
      r.half = true; r.mult = 1.5; r.escal += 1;
      pushEvent('客服工单涌入，升级压力上升：资损速率 ×1.5', false);
      beep(520, 0.1);
    }
    if (!r.breached && e >= limit) {
      r.breached = true; r.mult = 2; r.escal += 1;
      repHit(-15, 'SLA 超时，升级技术负责人');
      pushEvent('资损速率 ×2', true);
      if (!state.failShown && !state.blind) {
        state.failShown = true;
        $('ovFail').hidden = false;
      }
    }
  }
}, 1000);

/* ---------------- 复盘公文 ---------------- */

function finishPlay() {
  const s = state.session;
  if (!s) return;
  const score = s.score || { total: 0, max: 100, breakdown: [] };
  const review = s.review || {};
  const grade = gradeOf(score.total, score.max);
  const c = state.career;
  const now = Date.now();
  const elapsed = state.finalElapsed || s.elapsed || 0;
  const loss = state.finalLoss || 0;
  const impact = (state.cluster && state.cluster.impact) || {};

  $('docMeta').innerHTML = '';
  $('docMeta').appendChild(document.createTextNode('编号 KQ-' + new Date().getFullYear() + '-' + s.level_id));
  $('docMeta').appendChild(document.createElement('br'));
  $('docMeta').appendChild(document.createTextNode('密级：内部 · 处置人：' + c.callsign));

  const fields = $('reviewFields');
  fields.innerHTML = '';
  const obs = !!(state.brief && state.brief.observation);
  const dec = !!(state.brief && state.brief.decision);
  const sev = sevOf(state.brief || { difficulty: 3 });
  const rows = [
    [dec ? '训练类型' : (obs ? '训练类型' : '故障等级'), dec ? '决策训练（无故障告警）' : (obs ? '观察训练（无故障）' : sev.toUpperCase()),
      (obs || dec) ? '训练用时' : '影响时长', mmss(elapsed)],
    ['影响面', '直接 ' + (impact.direct_impact || []).length + ' 服务 · 间接 ' + (impact.indirect_impact || []).length + ' 服务',
      '资损估算', dec ? '—（决策关）' : (state.lossRate && state.lossRate.kind === 'money' ? fmtMoney(loss) : (state.lossRate && state.lossRate.kind === 'orders' ? Math.floor(loss) + ' 笔' : '—（观察关）'))],
    [obs ? '训练目标' : '根因分类',
      (obs ? (state.brief && state.brief.concept) : (review.root_cause || (state.brief && state.brief.concept))) || '—',
      '处置评级', grade + '（' + score.total + '/' + score.max + '）'],
  ];
  for (const [k1, v1, k2, v2] of rows) {
    const tr = document.createElement('tr');
    tr.appendChild(el('td', 'k', k1));
    tr.appendChild(el('td', 'v', v1));
    tr.appendChild(el('td', 'k', k2));
    const v2cell = el('td', 'v' + (k2 === '资损估算' ? ' money' : ''), v2);
    tr.appendChild(v2cell);
    fields.appendChild(tr);
  }

  const tl = $('reviewTimeline');
  tl.innerHTML = '';
  const first = el('li');
  first.appendChild(el('span', 't', '00:00'));
  first.appendChild(el('span', null, obs ? '开始观察训练，读取简报与观察判据表' : '认领告警，读取事故简报与观察判据表'));
  tl.appendChild(first);
  for (const a of state.actionLog) {
    const li = el('li');
    li.appendChild(el('span', 't', mmss(a.t)));
    const body = el('span', null, a.command);
    if (a.decision) body.appendChild(el('span', 'tradeoff', '权衡'));
    else if (!a.correct) body.appendChild(el('span', 'excluded', '已排除'));
    li.appendChild(body);
    tl.appendChild(li);
  }

  const refHead = $('refDecHead');
  const refBox = $('refDecisions');
  const refs = review.reference_decisions || [];
  if (refHead && refBox) {
    refHead.hidden = !refs.length;
    refBox.hidden = !refs.length;
    refBox.innerHTML = '';
    for (const r of refs) {
      const row = el('div', 'bd-row');
      row.appendChild(el('span', 'bd-label', r.title));
      row.appendChild(el('span', 'bd-note', r.label));
      refBox.appendChild(row);
    }
  }

  $('fixCmd').textContent = review.fix_command || '';
  $('fixCmd').style.display = review.fix_command ? '' : 'none';
  const fixHead = $('fixHead');
  if (fixHead) fixHead.hidden = !review.fix_command;

  const deduct = $('reviewDeduct');
  deduct.innerHTML = '';
  const partial = (score.breakdown || []).filter((i) => i.earned < i.possible);
  if (!partial.length) {
    deduct.appendChild(el('p', null, '无扣分项。'));
  } else {
    for (const item of partial) {
      const row = el('div', 'bd-row');
      const left = el('div');
      left.appendChild(el('div', 'bd-name', item.label || item.key));
      if (item.note) left.appendChild(el('div', 'bd-note', item.note));
      row.appendChild(left);
      row.appendChild(el('div', 'bd-score', item.earned + ' / ' + item.possible));
      deduct.appendChild(row);
    }
  }

  $('lessonBox').textContent = review.lesson || '';

  const rh = $('redHerringList');
  rh.innerHTML = '';
  for (const item of (review.red_herrings || [])) {
    const box = el('div', 'rh-item');
    if (typeof item === 'string') box.appendChild(el('div', 'rh-what', item));
    else {
      box.appendChild(el('div', 'rh-what', item.what || ''));
      if (item.why_wrong) box.appendChild(el('div', 'rh-why', item.why_wrong));
    }
    rh.appendChild(box);
  }

  const run = state.run || { rep: 100, escal: 0 };
  const rg = runGrade(run.rep);
  $('runHead').hidden = false;
  $('runReport').hidden = false;
  $('runReport').textContent = '声誉终值 ' + run.rep + '（误判与提示扣减、SLA 超时升级扣减）；升级事件 ' +
    run.escal + ' 次；诊断连击峰值 ' + state.comboBest + '；值班表现评级 ' + rg +
    '。该评级只反映值班过程代价，与处置评级（引擎按集群状态计分）相互独立。';
  const entry0 = c.levels[s.level_id];
  if (entry0) entry0.rep = Math.max(entry0.rep || 0, run.rep);
  scheduleReview(s.level_id, state.blind, score.total >= score.max);
  showWin(score, s);

  const sign = $('signRow');
  sign.innerHTML = '';
  sign.appendChild(el('span', null, '处置人签字：' + c.callsign));
  sign.appendChild(el('span', null, '归档日期：' + dayKey(new Date())));
  if (elapsed > ((state.brief.incident || {}).sla_deadline_minutes || 30) * 60) {
    sign.appendChild(el('span', null, 'SLA 超时：已用 ' + mmss(elapsed)));
  }

  const seal = $('sealGrade');
  seal.textContent = grade;
  seal.style.animation = 'none';
  void seal.offsetWidth;
  seal.style.animation = '';
  const hints = (s.hints_used || []).length;
  const wrong = s.wrong_count || 0;
  $('sealNote').textContent = (hints === 0 ? '零提示' : '提示 ' + hints) + ' · ' + (wrong === 0 ? '零误判' : '误判 ' + wrong);

  /* ---- 生涯记账 ---- */
  const firstClear = !c.levels[s.level_id];
  const entry = c.levels[s.level_id] || { best: 0, grade: 'C', attempts: 0, firstClearAt: now, lastAt: 0, loss: 0 };
  entry.attempts += 1;
  entry.lastAt = now;
  if (score.total > entry.best) { entry.best = score.total; entry.grade = grade; entry.loss = loss; }
  c.levels[s.level_id] = entry;
  let gained = score.total;
  if (c.daily.levelId === s.level_id && !c.daily.done) {
    gained += Math.round(score.total * 0.5);
    c.daily.done = true;
  }
  c.xp += gained;
  updateStreak();
  if (firstClear) {
    c.inbox.push({
      id: s.level_id + '-followup',
      deliverAt: now + 86400000,
      read: false,
      text: '你昨日处置的 ' + s.level_id + ' 故障：改进项已落地，观察期结束，未复发。' +
        (review.lesson ? '（' + String(review.lesson).slice(0, 40) + '…）' : ''),
    });
  }
  recomputeStats();
  saveCareer();
  renderDuty();

  const chip = $('scoreChip');
  chip.hidden = false;
  chip.textContent = s.level_id + ' ' + score.total + ' / ' + score.max;
  chip.classList.toggle('good', score.total >= score.max);
  state.paperReady = true;

  showScreen('review');
}

/* ---------------- 事件绑定 ---------------- */

document.querySelectorAll('.nav-step').forEach((n) => {
  const nav = n.dataset.nav;
  n.style.cursor = 'pointer';
  n.addEventListener('click', () => {
    if (nav === 'knowledge') { openKnowledge(); return; }
    if (nav === 'case') { openCases(); return; }
    if (nav === 'list') { showScreen('list'); renderQueue(); return; }
    if (nav === 'brief') {
      if (state.brief) { showScreen('brief'); return; }
      toast('简报属于某一单事故：先在队列里认领，或点「继续上一关」。');
      showScreen('list'); renderQueue();
      return;
    }
    if (nav === 'play') {
      if (state.session) { showScreen('play'); renderStep(); return; }
      toast('先在队列里认领一单，才能进入处置。');
      showScreen('list'); renderQueue();
      return;
    }
    if (nav === 'review') {
      if (state.paperReady) { showScreen('review'); return; }
      toast('完成一次处置并查看复盘报告后，这里才能回看。');
      showScreen('list'); renderQueue();
    }
  });
});

$('btnInbox').addEventListener('click', () => {
  const panel = $('inboxPanel');
  panel.hidden = !panel.hidden;
  if (!panel.hidden) {
    for (const m of dueInbox()) m.read = true;
    saveCareer();
    renderDuty();
    renderInboxPanel();
  }
});

try { state.sound = localStorage.getItem('kq-sound') === '1'; } catch (e) { state.sound = false; }
$('btnSound').textContent = state.sound ? '音效 开' : '音效 关';
try { state.gloss = localStorage.getItem('kq-gloss') !== '0'; } catch (e) { state.gloss = true; }
document.body.classList.toggle('no-gloss', !state.gloss);
$('btnGloss').textContent = state.gloss ? '释义 开' : '释义 关';
$('btnGloss').addEventListener('click', () => {
  state.gloss = !state.gloss;
  document.body.classList.toggle('no-gloss', !state.gloss);
  $('btnGloss').textContent = state.gloss ? '释义 开' : '释义 关';
  try { localStorage.setItem('kq-gloss', state.gloss ? '1' : '0'); } catch (e) { /* 忽略 */ }
});

$('btnSound').addEventListener('click', () => {
  state.sound = !state.sound;
  $('btnSound').textContent = state.sound ? '音效 开' : '音效 关';
  try { localStorage.setItem('kq-sound', state.sound ? '1' : '0'); } catch (e) { /* 忽略 */ }
  if (state.sound) beep(660, 0.08);
});

/* ---------------- 闯关游戏循环：地图 / 星级 / 胜负 ---------------- */

function starsOf(entry) {
  if (!entry) return 0;
  return entry.stars || 0;
}
const TIERS = [
  { max: 1, name: '第一阶 · 入门观察' },
  { max: 3, name: '第二阶 · 基础排查' },
  { max: 4, name: '第三阶 · 进阶诊断' },
  { max: 9, name: '第四阶 · 高级判断' },
];
function ladder() {
  // 难度阶内按栈轮转：全链路从早期就交替出现，不被单一栈垄断
  const byDiff = {};
  for (const l of state.levels) (byDiff[l.difficulty] = byDiff[l.difficulty] || []).push(l);
  const out = [];
  for (const diff of Object.keys(byDiff).map(Number).sort((a, b) => a - b)) {
    const groups = {};
    for (const l of byDiff[diff].sort((a, b) => (Number(a.act) - Number(b.act)) || (a.id < b.id ? -1 : 1))) {
      (groups[l.stack || 'k8s'] = groups[l.stack || 'k8s'] || []).push(l);
    }
    const queues = Object.values(groups);
    let i = 0;
    while (queues.some((qq) => qq.length)) {
      const qq = queues[i % queues.length];
      if (qq.length) out.push(qq.shift());
      i++;
    }
  }
  return out;
}
function tierOf(l) {
  for (let i = 0; i < TIERS.length; i++) if (l.difficulty <= TIERS[i].max) return i;
  return TIERS.length - 1;
}
function levelUnlocked(l) {
  const seq = ladder();
  const idx = seq.findIndex((x) => x.id === l.id);
  if (idx <= 0) return true;
  return !!state.career.levels[seq[idx - 1].id];
}
function renderMap() {
  const box = $('campMap');
  if (!box) return;
  box.innerHTML = '';
  const seq = ladder();
  for (let t = 0; t < TIERS.length; t++) {
    const inAct = seq.filter((l) => tierOf(l) === t);
    if (!inAct.length) continue;
    const ch = el('div', 'camp-chapter');
    const head = el('div', 'camp-head');
    head.appendChild(el('span', 'no', 'TIER ' + (t + 1)));
    head.appendChild(el('span', 'nm', TIERS[t].name));
    const done = inAct.filter((l) => state.career.levels[l.id]).length;
    head.appendChild(el('span', 'pg', done + ' / ' + inAct.length));
    ch.appendChild(head);
    const nodes = el('div', 'camp-nodes');
    inAct.forEach((l, i) => {
      const entry = state.career.levels[l.id];
      const unlocked = levelUnlocked(l);
      const prevDone = i === 0 || !!state.career.levels[inAct[i - 1].id];
      const node = el('button', 'camp-node' + (entry ? ' done' : '') + (unlocked ? '' : ' lock') +
        (i === inAct.length - 1 ? ' boss' : '') +
        (!entry && unlocked && prevDone ? ' now' : ''));
      node.appendChild(el('div', 'n', l.id.replace(/^[A-Z]+/, '')));
      const STACK_TAG = { k8s: 'K8S', linux: 'HOST', net: 'NET', mysql: 'DB', redis: 'CACHE',
        kafka: 'MQ', jvm: 'JVM', release: 'CHG', cloud: 'CLOUD', obs: 'SLO', ic: 'IC', res: 'RES',
        dep: 'DEP' };
      const tag = el('span', 'stack-tag st-' + (l.stack || 'k8s'), STACK_TAG[l.stack || 'k8s'] || (l.stack || 'k8s').toUpperCase());
      node.appendChild(tag);
      node.appendChild(el('div', 'st', entry ? (entry.grade || 'C') + ' 级印章' : (unlocked ? '待挑战' : '锁定')));
      node.appendChild(el('div', 'lb', l.title));
      node.title = l.title + '（' + (l.stack || 'k8s') + ' · 难度' + l.difficulty + '）';
      node.addEventListener('click', () => {
        if (!unlocked) { toast('先通过上一关解锁本关。'); return; }
        openLevel(l.id);
      });
      nodes.appendChild(node);
    });
    ch.appendChild(nodes);
    box.appendChild(ch);
  }
}
function openLevel(levelId) {
  const l = state.levels.find((x) => x.id === levelId);
  if (!l) return;
  state.introLevel = levelId;
  state.failShown = false;
  state.noStar = false;
  const act = state.acts.find((a) => Number(a.no) === Number(l.act));
  $('ovKicker').textContent = '第 ' + l.id + ' 关 · ' + TIERS[tierOf(l)].name + (act ? ' · ' + act.title : '');
  $('ovTitle').textContent = l.title;
  $('ovGoal').textContent = impactExcerpt(l) + (l.observation
    ? '。目标：完成全部观察读数，建立判据基线，判定看观察是否完整。'
    : '。目标：让服务恢复，判定看集群状态不看命令。');
  $('ovRules').textContent = '限制：SLA ' + (l.sla_minutes || 30) + ' 分钟（超时：升级技术负责人、声誉与资损加压，挑战仍可继续）· ' + l.steps + ' 步排查 · 可自由敲命令';
  const e = state.career.levels[l.id];
  $('ovStars').textContent = '评级条件：通关 · 零提示 · 零误判（S 级印章）' + (e && e.grade ? '（当前最佳 ' + e.grade + ' 级）' : '');
  $('ovIntro').hidden = false;
}
function showWin(score, s) {
  const hints = (s.hints_used || []).length;
  const wrong = s.wrong_count || 0;
  let stars = 1 + (hints === 0 ? 1 : 0) + (wrong === 0 ? 1 : 0);
  if (state.noStar) stars = 0;
  const e = state.career.levels[s.level_id];
  if (e) e.stars = Math.max(e.stars || 0, stars);
  saveCareer();
  $('winTitle').textContent = s.level_id + ' · ' + (state.brief ? state.brief.title : '');
  $('winStars').textContent = '处置评级 ' + gradeOf(score.total, score.max) + ' 级印章';
  $('winSummary').textContent = '训练分 ' + score.total + '/' + score.max + ' · 用时 ' + mmss(state.finalElapsed || s.elapsed) +
    ' · 提示 ' + hints + ' · 误判 ' + wrong + (state.noStar ? ' · 超时不计星' : '');
  $('ovWin').hidden = false;
  renderMap();
}
function nextLevelId(cur) {
  const seq = ladder();
  const idx = seq.findIndex((x) => x.id === cur);
  for (let i = idx + 1; i < seq.length; i++) if (levelUnlocked(seq[i])) return seq[i].id;
  return null;
}

$('ovStart').addEventListener('click', () => {
  $('ovIntro').hidden = true;
  const id = state.introLevel;
  setBlind();
  openBrief(id).then(() => startPlay()).catch((e) => toast(e.message));
});
$('ovBack').addEventListener('click', () => { $('ovIntro').hidden = true; showScreen('list'); renderMap(); });
$('winNext').addEventListener('click', () => {
  $('ovWin').hidden = true;
  const nxt = nextLevelId(state.session && state.session.level_id);
  if (nxt) openLevel(nxt); else { showScreen('list'); renderMap(); }
});
$('winRetry').addEventListener('click', () => { $('ovWin').hidden = true; resetSession().catch((e) => toast(e.message)); });
$('winMap').addEventListener('click', () => { $('ovWin').hidden = true; showScreen('list'); renderMap(); });
$('failRetry').addEventListener('click', () => { $('ovFail').hidden = true; state.failShown = false; resetSession().catch((e) => toast(e.message)); });
$('failContinue').addEventListener('click', () => { $('ovFail').hidden = true; state.noStar = true; });
$('btnMode').addEventListener('click', () => {
  state.mode = state.mode === 'camp' ? 'inbox' : 'camp';
  $('campMap').hidden = state.mode !== 'camp';
  $('dsInbox').hidden = state.mode !== 'inbox';
  $('btnMode').textContent = state.mode === 'camp' ? '值班视角' : '闯关地图';
  if (state.mode === 'camp') renderMap(); else renderInbox();
});

/* ---------------- 真实值班入口：告警推送 + war-room IM ---------------- */

function buildComms(level) {
  const inc = (level && level.incident) || {};
  const declared = (level && level.comms) || null;
  if (declared && declared.length) return declared.map((m) => ({ ...m }));
  const orders = ((inc.impact || '').match(/每分钟约?\s*([\d.]+)\s*笔/) || [])[1] || '340';
  const title = inc.title || (level && level.title) || '事故';
  return [
    { at: 0, who: '告警平台', sys: true, text: '【' + sevOf(level || {}).toUpperCase() + '】' + title + ' · 已拉群，值班请接手' },
    { at: 25, who: '客服-小满', text: '工单涌入：用户反馈下单失败，已积压 ' + Math.round(orders * 0.6) + ' 张，还在涨' },
    { at: 80, who: '业务-大促PM', text: '进度同步一下？峰值还有 20 分钟，要不要先降级保核心链路？' },
    { at: 160, who: '研发-checkout owner', text: '最近一次变更是今早的发布，配置模板可能被流水线覆盖，要不要先回滚止血？' },
    { at: 260, who: '客服-小满', text: '工单继续涨，开始出现重复扣款投诉，口径给一下' },
    { at: 380, who: '业务-大促PM', text: '管理层问恢复 ETA，给个预计时间' },
  ];
}
function resetComms(level) {
  state.comms = { script: buildComms(level), pushed: 0, msgs: [], lastReply: -1 };
  pushDueComms(true);
}
function pushDueComms(force) {
  const c = state.comms;
  if (!c || !state.session) return;
  const e = elapsedSec();
  while (c.pushed < c.script.length && (force ? c.pushed === 0 : c.script[c.pushed].at <= e)) {
    const m = c.script[c.pushed];
    c.msgs.push({ ...m, t: m.at });
    c.pushed += 1;
    if (force) break;
  }
  renderIm();
}
function renderIm() {
  const c = state.comms;
  const streams = [$('imStream'), $('imDrawerStream')];
  const title = $('imTitle');
  if (title) title.textContent = state.session ? ('war-room · ' + state.session.level_id) : 'war-room · 未接入事故';
  const cnt = $('imCount');
  if (cnt) cnt.textContent = c ? (c.msgs.length + ' 条') : '';
  for (const box of streams) {
    if (!box) continue;
    box.innerHTML = '';
    if (!c) { box.appendChild(el('div', 'ds-msg', '接入一单事故后，群消息会按时间到达。')); continue; }
    for (const m of c.msgs) {
      const row = el('div', 'ds-msg' + (m.me ? ' me' : (m.sys ? ' sys' : '')));
      row.appendChild(el('span', 'av', (m.who || '你').slice(0, 1)));
      const bd = el('div', 'bd');
      const who = el('div', 'who');
      who.appendChild(el('b', null, m.who || '你'));
      who.appendChild(document.createTextNode(' · ' + mmss(m.t || 0)));
      bd.appendChild(who);
      bd.appendChild(el('div', null, m.text));
      row.appendChild(bd);
      box.appendChild(row);
    }
    box.scrollTop = box.scrollHeight;
  }
}
function sendIm() {
  const input = $('imInput');
  const text = (input.value || '').trim();
  if (!text || !state.comms) return;
  input.value = '';
  state.comms.msgs.push({ who: '你', me: true, text, t: elapsedSec() });
  if (/进度|恢复|预计|ETA|口径|通报/.test(text)) state.comms.lastReply = elapsedSec();
  renderIm();
}
function renderInbox() {
  const box = $('dsAlerts');
  if (!box) return;
  box.innerHTML = '';
  const open = state.levels.filter((l) => !state.career.levels[l.id] && actUnlocked(Number(l.act)));
  const focal = state.levels.find((l) => l.id === state.career.daily.levelId) || open[0] || state.levels[0];
  if (focal) {
    const card = el('div', 'ds-focal');
    card.appendChild(el('span', 'sev ' + sevOf(focal), sevOf(focal).toUpperCase()));
    card.appendChild(el('div', 't', focal.title));
    card.appendChild(el('div', 'imp', impactExcerpt(focal)));
    const meta = el('div', 'meta');
    meta.appendChild(el('span', null, 'SLA ' + (focal.sla_minutes || 30) + ' 分'));
    meta.appendChild(el('span', null, '步数 ' + focal.steps));
    meta.appendChild(el('span', null, state.career.levels[focal.id] ? '已通关' : '未掌握'));
    card.appendChild(meta);
    const b = el('button', 'primary-btn', '认领处置 →');
    b.addEventListener('click', () => openLevel(focal.id));
    card.appendChild(b);
    box.appendChild(card);
  }
  for (const l of open.slice(0, 8)) {
    if (focal && l.id === focal.id) continue;
    const row = el('div', 'ds-alert');
    row.appendChild(el('span', 'tm', '23:' + pad2(10 + (Number(l.act) * 7) % 49)));
    row.appendChild(el('span', 'sv ' + sevOf(l), sevOf(l).toUpperCase()));
    row.appendChild(el('span', 'tt', l.title));
    row.appendChild(el('span', 'st', state.career.levels[l.id] ? '已复盘' : '待认领'));
    row.addEventListener('click', () => openLevel(l.id));
    box.appendChild(row);
  }
  const blindN = loadReview().filter((c) => c.blindPass).length;
  const dueN = loadReview().filter((c) => c.due <= Date.now()).length;
  const sb = $('stripBlind'); if (sb) sb.textContent = blindN;
  const ss = $('stripScaff'); if (ss) ss.textContent = Object.keys(state.career.levels).length;
  const sd = $('stripDue'); if (sd) sd.textContent = dueN;
  const sh = $('stripShift'); if (sh) sh.textContent = '大促夜 20:00–02:00 · 第 ' + (Object.keys(state.career.levels).length + 1) + ' 单 / ' + state.levels.length;
}

$('btnImSend').addEventListener('click', sendIm);
$('imInput').addEventListener('keydown', (e) => { if (e.key === 'Enter') sendIm(); });
$('btnAllQueue').addEventListener('click', () => {
  const f = $('queueFrame');
  f.hidden = !f.hidden;
  if (!f.hidden) renderQueue();
});
$('btnIm').addEventListener('click', () => {
  const d = $('imDrawer');
  d.hidden = !d.hidden;
  if (!d.hidden) renderIm();
});

/* ---------------- 实战训练台：自由命令 / 盲诊 / 间隔提取 ---------------- */

const REVIEW_KEY = 'kq-review-v1';

function loadReview() {
  try { return JSON.parse(localStorage.getItem(REVIEW_KEY) || '[]'); } catch (e) { return []; }
}
function saveReview(list) {
  try { localStorage.setItem(REVIEW_KEY, JSON.stringify(list)); } catch (e) { /* 忽略 */ }
}
function scheduleReview(levelId, blind, passed) {
  const list = loadReview();
  let card = list.find((c) => c.id === levelId);
  const now = Date.now();
  if (!card) {
    card = { id: levelId, interval: 1, due: now + 86400000, blindPass: false };
    list.push(card);
  }
  if (blind) {
    if (passed) {
      card.blindPass = true;
      card.interval = Math.min(8, (card.interval || 1) * 2);
    } else {
      card.blindPass = false;
      card.interval = 1;
    }
    card.due = now + card.interval * 86400000;
  }
  saveReview(list);
}
function renderReviewQueue() {
  const box = $('reviewQueue');
  if (!box) return;
  const list = loadReview();
  const now = Date.now();
  const due = list.filter((c) => c.due <= now);
  const blindN = list.filter((c) => c.blindPass).length;
  const scaffN = Object.keys(state.career.levels).length;
  box.innerHTML = '';
  if (due.length) {
    box.appendChild(el('div', 'rq-head', '今日提取（' + due.length + '）——昨天修过的故障，今天盲诊回来'));
    for (const c of due) {
      const row = el('div', 'rq-card');
      row.appendChild(el('span', null, c.id + ' · 间隔 ' + c.interval + ' 天' + (c.blindPass ? ' · 已盲诊掌握' : ' · 未盲诊')));
      const b = el('button', 'ghost-btn', '盲诊');
      b.style.padding = '4px 12px';
      b.addEventListener('click', () => startBlind(c.id));
      row.appendChild(b);
      box.appendChild(row);
    }
  }
  box.appendChild(el('div', 'rq-gap', '能力缺口：盲诊掌握 ' + blindN + ' / 脚手架通关 ' + scaffN +
    '（盲诊=无选项无提示无机制抽屉，自己敲命令诊到恢复；能盲诊才算掌握）'));
}
function startBlind(levelId) {
  state.blind = true;
  document.body.classList.add('blind');
  openBrief(levelId).then(() => startPlay()).catch((e) => toast(e.message));
}
function setBlind(off) {
  state.blind = false;
  document.body.classList.remove('blind');
}
async function freeRun() {
  const input = $('cmdInput');
  const command = (input.value || '').trim();
  if (!command || !state.session) return;
  input.value = '';
  // 先取执行时那一步的 focus：session 更新后 current 已是下一步
  const focus = (state.session.current && state.session.current.focus) || '';
  try {
    const res = await post('/api/run', { sid: state.session.sid, command });
    state.session = res.state;
    appendTerminal(command, res.output || {}, res.focus || focus, res.read || '', res.read_step || 'free');
    state.lastFocus = res.focus || focus;
    refreshCluster();
    // 自由输入命中当前步正确动作时与按钮同口径推进（审计 A9）
    if (res.finished) {
      state.finalElapsed = (res.state && res.state.elapsed) || elapsedSec();
      runRecoverySequence();
    } else if (res.advanced) {
      renderStep();
    }
  } catch (e) { toast(e.message); }
}
async function freeSolve() {
  if (!state.session) return;
  try {
    const res = await post('/api/solve', { sid: state.session.sid });
    state.session = res.state;
    finishPlay();
  } catch (e) { toast(e.message); }
}
function renderMechDrawer() {
  const d = $('mechDrawer');
  const b = state.brief;
  d.innerHTML = '';
  if (!b) { d.appendChild(el('div', 'concept-note', '无简报数据')); return; }
  d.appendChild(el('h3', 'side-title', '机制（按需读，不必先读完再动手）'));
  d.appendChild(richText(b.theory || ''));
  d.appendChild(el('h3', 'side-title', '观察判据表'));
  const rows = b.criteria_table || [];
  if (rows.length) {
    const table = el('table', 'criteria-table');
    const tbody = el('tbody');
    for (const r of rows) {
      const tr = el('tr');
      tr.appendChild(el('td', 'ct-obs', r.observation));
      tr.appendChild(el('td', 'ct-mean', r.meaning || '—'));
      tr.appendChild(el('td', 'ct-next', r.next));
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    d.appendChild(table);
  }
  d.appendChild(el('h3', 'side-title', '误判排除'));
  for (const item of (b.exclusion_table || [])) {
    const box = el('div', 'excl-item');
    box.appendChild(el('div', 'excl-what', item.what));
    if (item.why) box.appendChild(el('div', 'excl-why', item.why));
    d.appendChild(box);
  }
}

$('btnRun').addEventListener('click', freeRun);
$('cmdInput').addEventListener('keydown', (e) => { if (e.key === 'Enter') freeRun(); });
$('btnSolve').addEventListener('click', freeSolve);
$('btnScaffold').addEventListener('click', () => {
  state.scaffold = !state.scaffold;
  $('btnScaffold').textContent = state.scaffold ? '辅助选项 开' : '辅助选项 关';
  $('choices').style.display = state.scaffold ? '' : 'none';
});
const CHEATSHEET = [
  ['看列表', 'kubectl get pods -n <ns>', '实例表格：READY/STATUS/RESTARTS'],
  ['看列表', 'kubectl get deployments -n <ns>', '副本管理者：READY/UP-TO-DATE/AVAILABLE'],
  ['看列表', 'kubectl get svc -n <ns>', '入口：TYPE/CLUSTER-IP/PORT(S)'],
  ['看列表', 'kubectl get endpoints <svc> -n <ns>', 'Service 选中的后端地址'],
  ['看列表', 'kubectl get events -n <ns> --sort-by=.lastTimestamp', '集群动作：REASON+MESSAGE'],
  ['看列表', 'kubectl get nodes', '执行侧 Ready'],
  ['看列表', 'kubectl get rs -n <ns>', '中间层 ReplicaSet'],
  ['看详情', 'kubectl describe pod <pod> -n <ns>', 'State/Last State/Environment/Events'],
  ['看详情', 'kubectl describe deployment <dep> -n <ns>', 'Replicas 行 + Pod Template'],
  ['看详情', 'kubectl describe svc <svc> -n <ns>', 'Selector + 端口'],
  ['看详情', 'kubectl describe node <node>', 'Allocatable + Allocated（requests 账本）'],
  ['看日志', 'kubectl logs <pod> -n <ns> --tail=20', '应用自述（当前实例）'],
  ['看日志', 'kubectl logs <pod> -n <ns> --previous', '上一个已死实例（崩溃死因）'],
  ['看配置', 'kubectl get configmap <name> -n <ns> -o yaml', '展开 data key'],
  ['看配额', 'kubectl get resourcequota -n <ns>', 'USED/HARD'],
  ['修饰符', '-n <ns>', '命名空间（房间）'],
  ['修饰符', '-l app=<x>', '按标签筛选'],
  ['修饰符', '-o wide / yaml / name', '换输出形态'],
  ['改（会动现场）', 'kubectl set env deployment/<dep> -n <ns> K=V', '改环境变量'],
  ['改（会动现场）', 'kubectl set image deployment/<dep> <c>=<img> -n <ns>', '改镜像'],
  ['改（会动现场）', 'kubectl scale deployment/<dep> -n <ns> --replicas=N', '改副本数'],
  ['改（会动现场）', 'kubectl rollout undo deployment/<dep> -n <ns>', '回滚上一版本'],
  ['改（会动现场）', 'kubectl delete pod <pod> -n <ns>', '删 Pod：控制器会重建回期望副本'],
  ['改（会动现场）', 'kubectl delete deployment <dep> -n <ns>', '删 Deployment：级联回收 rs 与 Pod'],
];
function renderCheat() {
  const d = $('cheatDrawer');
  d.innerHTML = '';
  d.appendChild(el('h3', 'side-title', '命令速查（动词 × 对象 × 修饰符）'));
  const table = el('table', 'criteria-table');
  const tbody = el('tbody');
  for (const [g, c, m] of CHEATSHEET) {
    const tr = el('tr');
    tr.appendChild(el('td', 'ct-mean', g));
    tr.appendChild(el('td', 'ct-obs', c));
    tr.appendChild(el('td', 'ct-next', m));
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  d.appendChild(table);
}
$('btnCheat').addEventListener('click', () => {
  const d = $('cheatDrawer');
  d.hidden = !d.hidden;
  if (!d.hidden) renderCheat();
});

$('btnMech').addEventListener('click', () => {
  const d = $('mechDrawer');
  d.hidden = !d.hidden;
  if (!d.hidden) renderMechDrawer();
});

$('btnStart').addEventListener('click', () => {
  startPlay().catch((e) => toast('开始失败：' + e.message));
});
$('btnHint').addEventListener('click', askHint);
$('btnReview').addEventListener('click', () => finishPlay());
$('btnBackToList').addEventListener('click', () => { showScreen('list'); renderQueue(); });
$('btnToList').addEventListener('click', () => { showScreen('list'); renderQueue(); });

async function resetSession() {
  if (!state.session) return;
  state.session = await post('/api/reset', { sid: state.session.sid });
  $('termOut').innerHTML = '';
  $('hintBox').hidden = true;
  $('btnHint').disabled = false;
  const kd = $('knowDrawer'); if (kd) { kd.hidden = true; kd.innerHTML = ''; }
  renderInitialObs();
  initTension();
  showScreen('play');
  renderStep();
}

$('btnReplay').addEventListener('click', () => resetSession().catch((e) => toast('重置失败：' + e.message)));
$('btnRestart').addEventListener('click', () => resetSession().catch((e) => toast('重置失败：' + e.message)));

$('btnNextLevel').addEventListener('click', () => {
  const cur = state.session && state.session.level_id;
  const idx = state.levels.findIndex((l) => l.id === cur);
  for (let i = idx + 1; i < state.levels.length; i++) {
    const lv = state.levels[i];
    if (actUnlocked(Number(lv.act))) { openBrief(lv.id).catch((e) => toast(e.message)); return; }
  }
  showScreen('list');
  renderQueue();
});

/* ---------------- 启动 ---------------- */

(function boot() {
  loadCareer();
  startDutyClock();
  const q = new URLSearchParams(location.search);
  if (q.get('probe')) return;
  loadLevels().catch((e) => toast('关卡列表加载失败：' + e.message));
})();

/* ---------------- 自检模式（给无头浏览器核对用） ---------------- */
(function probeMode() {
  const q = new URLSearchParams(location.search);
  if (!q.get('probe')) return;
  const screen = q.get('probe');
  const levelId = q.get('level') || 'L01';
  (async () => {
    try {
      const brief = await api('/api/level?id=' + encodeURIComponent(levelId));
      state.brief = brief;
      const s = await post('/api/session', { level_id: levelId, probe: true });
      state.session = s;
      if (screen === 'play' || screen === 'review') {
        const io = s.initial_observation;
        if (io) {
          appendTerminal(io.command, io.output || {}, io.focus || '', io.read || '', io.step_id || 'd0');
          state.lastFocus = io.focus || '';
        }
      }
      if (screen === 'knowledge') {
        await openKnowledge();
        await new Promise((r) => setTimeout(r, 700));
      } else if (screen === 'case') {
        await openCases();
        await openCase('A01');
        await new Promise((r) => setTimeout(r, 400));
      } else if (screen === 'brief') {
        await openBrief(levelId);
        await new Promise((r) => setTimeout(r, 500));
      } else if (screen === 'play') {
        let guard = 0;
        while (state.session && state.session.current && guard++ < 15) {
          const cur = state.session.current;
          if (cur.kind === 'fix') break;
          // 观察关没有修复步：停在最后一步观察，保留候选动作供核对。
          if (!state.session.has_fix_step &&
              state.session.step_index >= state.session.total_steps - 1) break;
          const pick = (cur.choices.find((c) => c.correct) || cur.choices[0]).command;
          const r = await post('/api/action', { sid: state.session.sid, command: pick });
          state.session = r.state;
          state.actionLog.push({ t: 0, command: pick, correct: !!r.correct });
          appendTerminal(pick, r.output || {}, cur.focus || '', cur.read || '', cur.id);
          state.lastFocus = cur.focus || '';
          if (r.finished) break;
        }
        initTension();
        renderStep();
        showScreen('play');
        if (q.get('open_know')) {
          const chip = document.querySelector('#whyBox .know-chip');
          if (chip) {
            chip.click();
            await new Promise((r) => setTimeout(r, 500));
          }
        }
      } else if (screen === 'review') {
        let guard = 0;
        while (state.session && state.session.current && guard++ < 15) {
          const cur = state.session.current;
          const pick = (cur.choices.find((c) => c.correct) || cur.choices[0]).command;
          const r = await post('/api/action', { sid: state.session.sid, command: pick });
          state.session = r.state;
          state.actionLog.push({ t: 0, command: pick, correct: !!r.correct });
          if (r.finished) break;
        }
        state.finalElapsed = state.session.elapsed || 0;
        try {
          state.cluster = await api('/api/cluster?sid=' + encodeURIComponent(state.session.sid));
        } catch (e) { state.cluster = null; }
        finishPlay();
      }
      document.body.dataset.probeReady = '1';
    } catch (err) {
      document.body.dataset.probeError = String(err && err.message || err);
    }
  })();
})();

/* ---------------- 深度内容渲染 ---------------- */

function renderDeepContent(b) {
  const cp = $('conceptPanel');
  cp.innerHTML = '';
  cp.appendChild(el('h2', 'panel-title', '这一类故障涉及的概念'));
  const grid = el('div', 'concept-grid');
  for (const c of (b.concepts || [])) {
    const item = el('div', 'concept-item');
    item.appendChild(el('div', 'concept-name', c.name));
    if (c.note) item.appendChild(el('div', 'concept-note', c.note));
    grid.appendChild(item);
  }
  if (!(b.concepts || []).length) grid.appendChild(el('div', 'concept-note', '这一关没有单列概念清单。'));
  cp.appendChild(grid);

  const ctp = $('criteriaTablePanel');
  ctp.innerHTML = '';
  ctp.appendChild(el('h2', 'panel-title', '观察判据表：看到什么，就该往哪查'));
  ctp.appendChild(el('p', 'panel-hint', '这张表是本关的核心。左两列是判据，最后一列是判据指向的下一步动作。'));
  const rows = b.criteria_table || [];
  if (rows.length) {
    const table = el('table', 'criteria-table');
    const thead = el('thead');
    const htr = el('tr');
    for (const label of ['看到什么', '意味着什么', '下一步做什么']) htr.appendChild(el('th', null, label));
    thead.appendChild(htr);
    table.appendChild(thead);
    const tbody = el('tbody');
    for (const r of rows) {
      const tr = el('tr');
      tr.appendChild(el('td', 'ct-obs', r.observation));
      tr.appendChild(el('td', 'ct-mean', r.meaning || '—'));
      tr.appendChild(el('td', 'ct-next', r.next));
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    ctp.appendChild(table);
  } else {
    ctp.appendChild(el('div', 'concept-note', '这一关没有额外的判据表。'));
  }

  const ep = $('exclusionPanel');
  ep.innerHTML = '';
  ep.appendChild(el('h2', 'panel-title', '走错方向会怎样：这些判断为什么是错的'));
  const excl = b.exclusion_table || [];
  if (excl.length) {
    for (const item of excl) {
      const box = el('div', 'excl-item');
      box.appendChild(el('div', 'excl-what', item.what));
      if (item.why) box.appendChild(el('div', 'excl-why', item.why));
      ep.appendChild(box);
    }
  } else {
    ep.appendChild(el('div', 'concept-note', '这一关没有列出误判方向。'));
  }

  const evp = $('evidencePanel');
  evp.innerHTML = '';
  evp.appendChild(el('h2', 'panel-title', '现场配置：故障就写在这些行里'));
  evp.appendChild(el('p', 'panel-hint', '下面是这一关集群里实际生效的清单片段。对照上面的现象，根因就在其中某一行。'));
  for (const ev of (b.evidence || [])) {
    const item = el('div', 'evidence-item');
    const head = el('div', 'ev-head');
    head.appendChild(el('span', 'ev-title', ev.title));
    if (ev.path) head.appendChild(el('span', 'ev-path', ev.path));
    item.appendChild(head);
    if (ev.purpose) item.appendChild(el('div', 'ev-purpose', ev.purpose));
    item.appendChild(el('pre', 'ev-yaml', ev.yaml || ''));
    evp.appendChild(item);
  }

  const ip = $('impactPanel');
  ip.innerHTML = '';
  const ig = b.impact_graph || {};
  if (ig.target) {
    ip.appendChild(el('h3', 'side-title', '影响面'));
    ip.appendChild(el('div', 'impact-root', ig.target));
    const list = el('ul', 'impact-list');
    if (ig.role) {
      const li = el('li');
      li.appendChild(el('span', 'role-tag', '职责'));
      li.appendChild(el('span', null, ig.role));
      list.appendChild(li);
    }
    if ((ig.upstream || []).length) {
      const li = el('li');
      li.appendChild(el('span', 'role-tag', '依赖'));
      li.appendChild(el('span', null, ig.upstream.join('、')));
      list.appendChild(li);
    }
    if ((ig.downstream || []).length) {
      const li = el('li');
      li.appendChild(el('span', 'role-tag', '被依赖'));
      li.appendChild(el('span', null, ig.downstream.join('、')));
      list.appendChild(li);
    }
    ip.appendChild(list);
  }
}

/* ---------------- 终端上下文条 ---------------- */

function renderTermContext() {
  const box = $('termContext');
  box.innerHTML = '';
  const snap = state.cluster;
  const add = (label, value) => {
    const span = el('span', 'ctx-item');
    span.appendChild(el('b', null, label + ' '));
    span.appendChild(document.createTextNode(value));
    box.appendChild(span);
  };
  add('ns', 'ecommerce-prod');
  if (snap && snap.summary) {
    add('服务', snap.summary.total + ' 个');
    add('异常', String((snap.summary.degraded || 0) + (snap.summary.failed || 0) + (snap.summary.no_endpoints || 0)));
  }
  const b = state.brief;
  if (b && b.incident && b.incident.sla_deadline_minutes) add('SLA', b.incident.sla_deadline_minutes + ' 分钟');
  if (state.session) add('已用时', Math.floor(elapsedSec()) + ' 秒');
}

/* ---------------- 告警面板 ---------------- */

function renderPagerPanel(b, inc) {
  const p = $('pagerPanel');
  p.innerHTML = '';
  p.appendChild(el('h2', 'panel-title', b.decision ? '决策训练' : (b.observation ? '训练通知' : '你收到的告警')));
  const lvSummary = state.levels.find((l) => l.id === b.id) || b;
  const sevText = b.decision ? '架构评审 / 混沌演练 / 机制建设（无告警压力）'
    : b.observation ? '观察训练（无故障告警）'
    : ({ p0: 'P0（核心链路不可用）', p1: 'P1（核心链路降级）', p2: 'P2（非核心链路异常）' })[sevOf(lvSummary)];
  const items = [
    [b.decision ? '训练类型' : (b.observation ? '训练类型' : '告警级别'), sevText],
    ['值班角色', '电商 SRE 值班'],
    ['通知渠道', b.decision ? '评审会议 / 演练指挥群' : '企业微信告警群 + 电话'],
    ['处置要求', b.decision ? '按原则完成决策链，终态按 rubric 验收'
      : b.observation
      ? (inc.sla_deadline_minutes || 30) + ' 分钟内完成全部观察读数'
      : (inc.sla_deadline_minutes || 30) + ' 分钟内恢复，否则升级到技术负责人'],
  ];
  const grid = el('div', 'pager-grid');
  for (const [k, v] of items) {
    const cell = el('div', 'pager-cell');
    cell.appendChild(el('div', 'pager-key', k));
    cell.appendChild(el('div', 'pager-val', v));
    grid.appendChild(cell);
  }
  p.appendChild(grid);
  if ((inc.symptoms || []).length) {
    p.appendChild(el('h3', 'panel-title', '告警附带的观测结果'));
    const ul = el('ul', 'symptom-list');
    for (const s of inc.symptoms) ul.appendChild(el('li', null, s));
    p.appendChild(ul);
  }
}

/* ---------------- 集群架构图 ---------------- */

function renderArchPanel() {
  const p = $('archPanel');
  if (!state.cluster) {
    p.innerHTML = '';
    p.appendChild(el('h2', 'panel-title', '集群架构：你在排查的系统长什么样'));
    p.appendChild(el('div', 'concept-note', '正在读取集群拓扑……'));
    return;
  }
  const catalog = state.cluster.catalog || [];
  const impact = state.cluster.impact || {};
  p.innerHTML = '';
  p.appendChild(el('h2', 'panel-title', '集群架构：你在排查的系统长什么样'));
  p.appendChild(el('p', 'panel-hint',
    '这是 ecommerce-prod 命名空间的全部服务。箭头表示调用依赖方向。' +
    '故障服务是红色，依赖它的是黄色——这些是会被连带影响的。'));
  const list = el('div', 'arch-list');
  for (const svc of catalog) {
    const row = el('div', 'arch-row');
    const isRoot = svc.name === impact.root_cause;
    const affected = (impact.direct_impact || []).indexOf(svc.name) >= 0;
    if (isRoot) row.className = 'arch-row root';
    else if (affected) row.className = 'arch-row affected';
    const name = el('div', 'arch-name');
    if (isRoot) name.appendChild(el('span', 'dot bad'));
    else if (affected) name.appendChild(el('span', 'dot warn'));
    name.appendChild(el('span', null, svc.name));
    row.appendChild(name);
    row.appendChild(el('div', 'arch-role', svc.role || ''));
    const dep = el('div', 'arch-dep');
    dep.textContent = (svc.depends || []).length ? ('依赖 ' + svc.depends.join('、')) : '无上游依赖';
    row.appendChild(dep);
    list.appendChild(row);
  }
  p.appendChild(list);
  const legend = el('div', 'arch-legend');
  legend.appendChild(el('span', 'legend-item', '红点 = 本次故障源头'));
  legend.appendChild(el('span', 'legend-item', '黄点 = 会被连带影响'));
  p.appendChild(legend);
}

/* ---------------- 知识库 ---------------- */

/* ---------------- 案例工坊：叙事四件套 + 追问链 + STAR 导出 ---------------- */
async function openCases() {
  showScreen('case');
  const r = await api('/api/case/list');
  $('caseTotal').textContent = r.total + ' 个案例';
  const body = $('caseBody');
  body.innerHTML = '';
  for (const g of r.groups) {
    const grp = el('div', 'know-group');
    const head = el('div', 'know-group-head');
    head.appendChild(el('span', 'know-group-name', g.group));
    head.appendChild(el('span', 'know-group-count', g.count + ' 案例'));
    grp.appendChild(head);
    const grid = el('div', 'know-grid');
    for (const c of g.cases) {
      const card = el('button', 'know-card');
      card.appendChild(el('div', 'know-card-title', c.title));
      card.appendChild(el('div', 'know-card-meta',
        (c.source_kind === 'public' ? '公开复盘' : '脱敏实战') + ' · ' + c.followups + ' 追问'));
      card.addEventListener('click', () => openCase(c.id));
      grid.appendChild(card);
    }
    grp.appendChild(grid);
    body.appendChild(grp);
  }
}

async function openCase(id) {
  const c = await api('/api/case?id=' + encodeURIComponent(id));
  state.case = c;
  state.caseDrill = { idx: 0, results: [] };
  showScreen('case');
  const body = $('caseBody');
  body.innerHTML = '';
  const back = el('button', 'know-back');
  back.textContent = '← 返回案例列表';
  back.addEventListener('click', () => openCases());
  body.appendChild(back);
  const wrap = el('div', 'topic-wrap');
  const left = el('div', 'topic-left');
  const side = el('div', 'topic-side');
  left.appendChild(el('h1', 'topic-title', c.title));
  left.appendChild(el('p', 'topic-src', '出处：' + ((c.source || {}).name || '未标注')));
  left.appendChild(el('h2', null, '背景'));
  left.appendChild(el('p', null, c.background || ''));
  left.appendChild(el('h2', null, '时间线与判断'));
  const tl = el('ul', 'timeline');
  for (const t of c.timeline || []) {
    const li = el('li');
    li.appendChild(el('b', null, t.t + '　'));
    li.appendChild(document.createTextNode(t.event + ' —— ' + (t.judgment || '')));
    tl.appendChild(li);
  }
  left.appendChild(tl);
  left.appendChild(el('h2', null, '判断依据'));
  for (const j of c.judgments || []) {
    left.appendChild(el('div', 'topic-q', j.point));
    left.appendChild(el('div', 'topic-a', '依据：' + j.basis));
  }
  left.appendChild(el('h2', null, '弯路'));
  for (const w of c.wrong_turns || []) {
    left.appendChild(el('div', 'topic-q', w.what));
    left.appendChild(el('div', 'topic-a', w.why_wrong));
  }
  if (!(c.wrong_turns || []).length) left.appendChild(el('p', null, '本案例处置无明显弯路（正面样本）。'));
  left.appendChild(el('h2', null, '机制改进'));
  for (const m of c.mechanisms || []) {
    left.appendChild(el('div', 'topic-q', m.what));
    left.appendChild(el('div', 'topic-a', '效果：' + m.effect));
  }
  left.appendChild(el('h2', null, '可迁移教训'));
  left.appendChild(el('p', null, c.lesson || ''));
  const star = el('div', 'side-panel');
  star.appendChild(el('h3', 'side-title', 'STAR 叙事模板'));
  for (const k of ['situation', 'task', 'action', 'result']) {
    star.appendChild(el('div', 'topic-q', k.toUpperCase()));
    star.appendChild(el('div', 'topic-a', (c.star_template || {})[k] || ''));
  }
  side.appendChild(star);
  const drill = el('div', 'side-panel');
  drill.id = 'caseDrillPanel';
  side.appendChild(drill);
  const exp = el('button', 'btn-export');
  exp.textContent = '导出叙事 markdown';
  exp.addEventListener('click', () => exportCase());
  side.appendChild(exp);
  wrap.appendChild(left);
  wrap.appendChild(side);
  body.appendChild(wrap);
  renderDrill();
}

function renderDrill() {
  const panel = $('caseDrillPanel');
  if (!panel || !state.case) return;
  panel.innerHTML = '';
  panel.appendChild(el('h3', 'side-title', '模拟面试官追问链'));
  const d = state.caseDrill;
  const fus = state.case.followups || [];
  if (d.idx >= fus.length) {
    const ok = d.results.filter((r) => r.correct).length;
    panel.appendChild(el('p', null, '追问完成：' + ok + '/' + fus.length +
      ' 答对。导出 markdown 复盘你的答案骨架，再对着时间线练口述。'));
    return;
  }
  const f = fus[d.idx];
  panel.appendChild(el('div', 'topic-q', '追问 ' + (d.idx + 1) + '/' + fus.length + '：' + f.q));
  const letters = ['A', 'B', 'C', 'D'];
  (f.options || []).forEach((opt, i) => {
    const b = el('button', 'choice');
    b.appendChild(el('span', 'choice-cmd', letters[i] + '. ' + opt));
    b.addEventListener('click', async () => {
      const res = await post('/api/case/answer',
        { case_id: state.case.id, idx: d.idx, choice: letters[i] });
      d.results.push({ q: f.q, choice: letters[i], correct: res.correct,
                       answer: res.answer, explain: res.explain });
      panel.innerHTML = '';
      panel.appendChild(el('h3', 'side-title', '模拟面试官追问链'));
      panel.appendChild(el('div', 'topic-q', f.q));
      panel.appendChild(el('div', res.correct ? 'drill-ok' : 'drill-bad',
        res.correct ? '答对（' + res.answer + '）' : '答错，参考 ' + res.answer));
      panel.appendChild(el('div', 'topic-a', res.explain));
      const nx = el('button', 'choice');
      nx.appendChild(el('span', 'choice-cmd', res.done ? '看追问小结' : '下一问'));
      nx.addEventListener('click', () => {
        d.idx = res.next_idx == null ? fus.length : res.next_idx;
        renderDrill();
      });
      panel.appendChild(nx);
    });
    panel.appendChild(b);
  });
}

function exportCase() {
  const c = state.case;
  if (!c) return;
  const d = state.caseDrill || { results: [] };
  const L = [];
  L.push('# ' + c.title, '', '出处：' + ((c.source || {}).name || ''), '',
    '## 背景', c.background || '', '', '## 时间线');
  for (const t of c.timeline || []) L.push('- ' + t.t + ' ' + t.event + ' —— ' + (t.judgment || ''));
  L.push('', '## 判断依据');
  for (const j of c.judgments || []) L.push('- ' + j.point + '（依据：' + j.basis + '）');
  L.push('', '## 弯路');
  for (const w of c.wrong_turns || []) L.push('- ' + w.what + ' —— ' + w.why_wrong);
  L.push('', '## 机制改进');
  for (const m of c.mechanisms || []) L.push('- ' + m.what + ' → ' + m.effect);
  L.push('', '## STAR');
  const s = c.star_template || {};
  L.push('- S: ' + (s.situation || ''), '- T: ' + (s.task || ''),
    '- A: ' + (s.action || ''), '- R: ' + (s.result || ''));
  L.push('', '## 追问演练记录');
  for (const r of d.results || []) {
    L.push('- ' + r.q + ' 我选 ' + r.choice +
      (r.correct ? '（对）' : '（参考 ' + r.answer + '）'));
    L.push('  ' + r.explain);
  }
  L.push('', '## 可迁移教训', c.lesson || '');
  const blob = new Blob([L.join('\n')], { type: 'text/markdown' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'case-' + c.id + '.md';
  a.click();
  URL.revokeObjectURL(a.href);
}

async function openKnowledge() {
  showScreen('knowledge');
  const body = $('knowBody');
  body.innerHTML = '';
  body.appendChild(el('div', 'know-note', '正在加载知识点……'));
  try {
    const idx = await api('/api/knowledge');
    state.knowledge = idx;
    $('knowCount').textContent = idx.total + ' 个知识点 · ' + idx.groups.length + ' 个分类';
    renderKnowledgeGroups();
  } catch (e) {
    body.innerHTML = '';
    body.appendChild(el('div', 'know-note', '知识点加载失败：' + e.message));
  }
}

function renderKnowledgeGroups() {
  const body = $('knowBody');
  body.innerHTML = '';
  const idx = state.knowledge;
  if (!idx) return;
  for (const g of idx.groups) {
    const sec = el('div', 'know-group');
    const head = el('div', 'know-group-head');
    head.appendChild(el('span', 'know-group-name', g.group));
    head.appendChild(el('span', 'know-group-count', g.count + ' 条'));
    sec.appendChild(head);
    const grid = el('div', 'know-grid');
    for (const t of g.topics) {
      const card = el('button', 'know-card');
      card.appendChild(el('div', 'know-card-title', t.title));
      card.addEventListener('click', () => openTopic(t.id));
      grid.appendChild(card);
    }
    sec.appendChild(grid);
    body.appendChild(sec);
  }
}

async function openTopic(topicId) {
  const body = $('knowBody');
  body.innerHTML = '';
  body.appendChild(el('div', 'know-note', '正在加载……'));
  let t;
  try {
    t = await api('/api/knowledge/topic?id=' + encodeURIComponent(topicId));
  } catch (e) {
    body.innerHTML = '';
    body.appendChild(el('div', 'know-note', '加载失败：' + e.message));
    return;
  }
  body.innerHTML = '';
  const back = el('button', 'ghost-btn', '← 返回知识库');
  back.addEventListener('click', () => renderKnowledgeGroups());
  body.appendChild(back);
  const art = el('article', 'topic');
  art.appendChild(el('div', 'topic-group', t.group || ''));
  art.appendChild(el('h1', 'topic-title', t.title));
  for (const [title, text] of [['是什么', t.what], ['为什么这样设计', t.why]]) {
    const sec = el('section', 'topic-sec');
    sec.appendChild(el('h2', 'topic-sec-title', title));
    sec.appendChild(el('div', 'topic-text', text || ''));
    art.appendChild(sec);
  }
  for (const [title, items] of [['常见故障表现', t.failure_signs], ['排查路径与判据', t.diagnostics]]) {
    if (!items || !items.length) continue;
    const sec = el('section', 'topic-sec');
    sec.appendChild(el('h2', 'topic-sec-title', title));
    const ul = el('ul', 'topic-list');
    for (const it of items) ul.appendChild(el('li', null, it));
    sec.appendChild(ul);
    art.appendChild(sec);
  }
  // 双栏：左栏阅读（舒适行宽），右栏短内容（面试问法/相关关卡），吃满宽屏
  const wrap = el('div', 'topic-wrap');
  const leftPanel = el('div', 'panel topic-left');
  leftPanel.appendChild(art);
  wrap.appendChild(leftPanel);
  const side = el('div', 'topic-side');
  if (t.interview && t.interview.length) {
    const panel = el('div', 'panel side-panel');
    panel.appendChild(el('h3', 'side-title', '面试怎么问'));
    for (const qa of t.interview) {
      const box = el('div', 'topic-qa');
      box.appendChild(el('div', 'topic-q', qa.question || ''));
      if (qa.answer) box.appendChild(el('div', 'topic-a', qa.answer));
      panel.appendChild(box);
    }
    side.appendChild(panel);
  }
  if (t.levels && t.levels.length) {
    const panel = el('div', 'panel side-panel');
    panel.appendChild(el('h3', 'side-title', '相关关卡'));
    const links = el('div', 'topic-levels');
    for (const lid of t.levels) {
      const b = el('button', 'topic-level', lid);
      b.addEventListener('click', () => openBrief(lid));
      links.appendChild(b);
    }
    panel.appendChild(links);
    side.appendChild(panel);
  }
  const diagPanel = el('div', 'panel side-panel');
  diagPanel.appendChild(el('h3', 'side-title', '排查判据速览'));
  const dul = el('ul', 'criteria-list');
  for (const dline of (t.diagnostics || [])) dul.appendChild(el('li', null, dline));
  diagPanel.appendChild(dul);
  side.appendChild(diagPanel);
  wrap.appendChild(side);
  body.appendChild(wrap);
}

$('knowSearch').addEventListener('input', async (ev) => {
  const kw = ev.target.value.trim();
  const body = $('knowBody');
  if (!kw) { renderKnowledgeGroups(); return; }
  let res;
  try {
    res = await api('/api/knowledge/search?q=' + encodeURIComponent(kw));
  } catch (e) { return; }
  body.innerHTML = '';
  const results = res.results || [];
  if (!results.length) {
    body.appendChild(el('div', 'know-note', '没有匹配「' + kw + '」的知识点。'));
    return;
  }
  const grid = el('div', 'know-grid');
  for (const t of results) {
    const card = el('button', 'know-card');
    card.appendChild(el('div', 'know-card-title', t.title));
    card.appendChild(el('div', 'know-card-meta', t.group + (t.levels.length ? ' · ' + t.levels.join(' ') : '')));
    card.addEventListener('click', () => openTopic(t.id));
    grid.appendChild(card);
  }
  body.appendChild(grid);
});