/* k8s-quest 网页版前端
 *
 * 三个界面：选关 -> 原理 -> 排查 -> 复盘。
 * 排查界面是核心：左侧给任务与候选动作，右侧是集群现场的实时输出。
 *
 * 两个设计决定：
 * 1. **选错不隐藏输出**。玩家选了一个错误方向，右边照常显示集群此刻的真实状态。
 *    错误方向自己就不成立了——这是排查训练，不是选择题。
 * 2. **输出区只追加不覆盖**。整场排查的过程能回看，玩家能看到
 *    "我先看了 Pod、然后看了事件、最后才动手改"这条路径本身。
 */

const state = {
  screen: 'list',
  levels: [],
  acts: [],         // 幕的分组定义，由 /api/acts 给
  level: null,       // 当前关卡摘要
  brief: null,       // 原理页数据
  session: null,     // 后端会话
  levelsDone: {},    // 已通关的关卡 id -> 分数
  topicTotal: 0,     // 知识点总数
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

/* 把 YAML 里的多行文本转成 HTML 段落。
 * 关卡里的原理是纯文本（可能有缩进列表），这里做轻量排版：
 * 空行分段、以 "- " 开头的成列表、以 "**" 包裹的加粗。 */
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
      // inline() 返回 DocumentFragment，不能当 textContent 传，
      // 否则会被转成字符串 "[object DocumentFragment]"。
      const p = el('p');
      p.appendChild(inline(lines.join('\n')));
      box.appendChild(p);
    }
  }
  return box;
}

/* 行内标记：``` `code` ``` 与 **粗体** */
function inline(text) {
  const frag = document.createDocumentFragment();
  const re = /(`[^`]+`|\*\*[^*]+\*\*)/g;
  let last = 0;
  let m;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) {
      frag.appendChild(document.createTextNode(text.slice(last, m.index)));
    }
    const tok = m[0];
    if (tok.startsWith('`')) {
      frag.appendChild(el('code', null, tok.slice(1, -1)));
    } else {
      const strong = el('strong', null, tok.slice(2, -2));
      frag.appendChild(strong);
    }
    last = m.index + tok.length;
  }
  if (last < text.length) {
    frag.appendChild(document.createTextNode(text.slice(last)));
  }
  return frag;
}

/* ---------------- 屏幕切换 ---------------- */

document.querySelectorAll('.path-card').forEach((b) => {
  b.addEventListener('click', () => {
    if (b.dataset.path === 'knowledge') {
      openKnowledge();
    } else {
      document.getElementById('actList').scrollIntoView({ behavior: 'smooth' });
    }
  });
});

document.querySelectorAll('.nav-step').forEach((n) => {
  if (n.dataset.nav === 'knowledge') {
    n.style.cursor = 'pointer';
    n.addEventListener('click', () => openKnowledge());
  }
});

const SCREENS = ['knowledge', 'list', 'brief', 'play', 'review'];

function showScreen(name) {
  state.screen = name;
  for (const s of SCREENS) {
    $('screen-' + s).hidden = (s !== name);
  }
  const idx = SCREENS.indexOf(name);
  document.querySelectorAll('.nav-step').forEach((n) => {
    const i = SCREENS.indexOf(n.dataset.nav);
    n.classList.toggle('active', i === idx);
    n.classList.toggle('done', i < idx);
  });
  window.scrollTo(0, 0);
}

/* ---------------- 关卡列表 ---------------- */

async function loadLevels() {
  const data = await api('/api/levels');
  state.levels = data.levels;
  // 幕的分组定义与知识点总数都从服务端取，不在前端写死。
  // 写死的话新增技术栈的关卡在页面上就分组错乱，而且不报错。
  const [actsData, knowData] = await Promise.all([
    api('/api/acts').catch(() => ({ acts: [] })),
    api('/api/knowledge').catch(() => ({ total: 0 })),
  ]);
  state.acts = actsData.acts || [];
  state.topicTotal = knowData.total || 0;
  // 首页两处文案里的数字也从接口取，不写死。
  const knowTotal = $('knowTotal');
  if (knowTotal) knowTotal.textContent = state.topicTotal + ' 个知识点';
  const levelsDesc = $('levelsPathDesc');
  if (levelsDesc && state.acts.length) {
    levelsDesc.textContent = state.levels.length + ' 关按 ' +
      state.acts.length + ' 幕推进，从基础观察到全技术栈的可靠性与恢复';
  }
  const knowDesc = $('knowPathDesc');
  if (knowDesc) {
    knowDesc.textContent = state.topicTotal +
      ' 个知识点，每个四层：是什么 / 为什么这样设计 / 故障表现 / 排查判据';
  }
  renderLevels();
  showScreen('list');
}

function renderLevels() {
  const done = Object.keys(state.levelsDone).length;

  // 「继续上一关」：记住上次停在哪，关掉页面再回来能接着玩
  const last = state.lastLevel;
  const btn = $('btnContinue');
  const note = $('continueNote');
  if (last && state.levels.some((l) => l.id === last)) {
    btn.hidden = false;
    const lv = state.levels.find((l) => l.id === last);
    const solved = state.levelsDone[last] !== undefined;
    btn.textContent = solved ? ('重看 ' + last) : ('继续 ' + last);
    note.textContent = solved ? '这一关已通关，可以重看' : (lv ? lv.title.slice(0, 24) : '');
    btn.onclick = () => openBrief(last);
  } else {
    btn.hidden = true;
    note.textContent = '';
  }

  $('heroStats').innerHTML = '';
  const stats = [
    ['关卡', state.levels.length],
    ['已通关', done],
    ['知识点', state.topicTotal || 0],
    ['模式', '离线模拟环境'],
  ];
  for (const [k, v] of stats) {
    const sp = el('span');
    sp.appendChild(el('b', null, String(v)));
    sp.appendChild(document.createTextNode(' ' + k));
    $('heroStats').appendChild(sp);
  }

  const wrap = $('actList');
  wrap.innerHTML = '';
  // 幕的定义由 /api/acts 给，不写死在这里——
  // 写死的话新加一幕，页面上就会少一组关卡，而且不报错。
  for (const act of state.acts) {
    const no = Number(act.no);
    const inAct = state.levels.filter((lv) => Number(lv.act) === no);
    if (!inAct.length) continue;
    const block = el('div', 'act-block');
    const head = el('div', 'act-head');
    head.appendChild(el('span', 'act-title', act.title));
    head.appendChild(el('span', 'act-desc', act.desc));
    block.appendChild(head);

    const grid = el('div', 'level-grid');
    for (const lv of inAct) {
      const card = el('button', 'level-card');
      const top = el('div', 'level-card-top');
      top.appendChild(el('span', 'level-id', lv.id));
      top.appendChild(el('span', 'level-diff', '难度 ' + lv.difficulty));
      top.appendChild(el('span', 'level-steps', lv.steps + ' 步排查'));
      if (state.levelsDone[lv.id] !== undefined) {
        top.appendChild(el('span', 'level-done', state.levelsDone[lv.id] + ' 分'));
      }
      card.appendChild(top);

      card.appendChild(el('h3', null, lv.title));

      const incident = el('div', 'level-incident');
      incident.appendChild(el('span', 'level-incident-tag', '告警'));
      incident.appendChild(el('span', 'level-incident-text',
                              lv.incident_title || lv.concept || ''));
      card.appendChild(incident);

      if (lv.concept) {
        card.appendChild(el('p', 'level-concept', lv.concept));
      }

      if ((lv.tags || []).length) {
        const tags = el('div', 'level-tags');
        for (const t of lv.tags.slice(0, 4)) {
          if (t && t.indexOf('act') !== 0) tags.appendChild(el('span', 'level-tag', t));
        }
        if (tags.children.length) card.appendChild(tags);
      }

      card.addEventListener('click', () => openBrief(lv.id));
      grid.appendChild(card);
    }
    block.appendChild(grid);
    wrap.appendChild(block);
  }
}

/* ---------------- 原理页 ---------------- */

async function openBrief(levelId) {
  state.brief = await api('/api/level?id=' + encodeURIComponent(levelId));
  const b = state.brief;
  state.lastLevel = levelId;
  try {
    localStorage.setItem('k8s-quest-last', levelId);
  } catch (e) { /* 隐私模式下忽略 */ }

  // 架构图要用到集群实时数据，所以这里先建一个会话把集群拉起来。
  // 玩家随后点"开始排查"时会复用同一个会话，不会重置现场。
  try {
    const sess = await post('/api/session', { level_id: levelId });
    state.session = sess;
    // 会话对象里字段名是 sid（不是 id）——用错字段名会拼出 sid=undefined。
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
  const metaBits = [
    ['SLA', inc.sla_deadline_minutes + ' 分钟'],
    ['关卡', b.id],
    ['命名空间', 'ecommerce-prod'],
  ];
  for (const [k, v] of metaBits) {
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
  if (inc.impact) {
    card.appendChild(el('div', 'impact', inc.impact));
  }

  const cl = $('conceptLine');
  cl.innerHTML = '';
  cl.appendChild(el('span', 'concept-tag', b.concept || ''));
  for (const c of (b.concepts || [])) {
    cl.appendChild(el('span', 'concept-tag', c));
  }

  $('theoryText').innerHTML = '';
  $('theoryText').appendChild(richText(b.theory || ''));

  renderPagerPanel(b, inc);
  renderDeepContent(b);

  const tp = $('toolsPanel');
  tp.innerHTML = '';
  tp.appendChild(el('h2', 'panel-title', '这一关你会用到的命令'));
  const tl = el('ul', 'tool-list');
  for (const t of (b.tools_intro || [])) tl.appendChild(el('li', null, t));
  tp.appendChild(tl);

  const cp = $('criteriaPanel');
  cp.innerHTML = '';
  cp.appendChild(el('h3', 'side-title', '通关标准'));
  const cl2 = el('ul', 'criteria-list');
  for (const c of (b.success_criteria || [])) cl2.appendChild(el('li', null, c));
  cp.appendChild(cl2);

  // 现场现象已经在告警面板里列过了，侧栏这里换成通关标准，
  // 避免同一段内容出现两次。
  const sp = $('symptomPanel');
  sp.innerHTML = '';
  sp.appendChild(el('h3', 'side-title', '这一类故障的排查顺序'));
  const ol = el('ol', 'criteria-list');
  const order = [
    '先看 Pod 状态：READY、STATUS、RESTARTS 三列',
    '再看事件流：reason 是分类，message 才是病因',
    '然后看具体对象：describe pod / describe deployment',
    '最后看周边关系：endpoints、quota、nodes、configmap',
    '确认根因后再动手改，改完要验证现象是否消失',
  ];
  for (const line of order) ol.appendChild(el('li', null, line));
  sp.appendChild(ol);

  showScreen('brief');
}

/* ---------------- 排查页 ---------------- */

async function startPlay() {
  const brief = state.brief;
  // 原理页已经建过会话了，直接复用——否则会把刚才的现场重置一遍，
  // 玩家在原理页看过的集群状态和排查页对不上。
  let data = state.session;
  if (!data || data.level_id !== brief.id) {
    data = await post('/api/session', { level_id: brief.id });
  }
  state.session = data;
  state.session.brief = brief;
  $('termOut').innerHTML = '';
  $('hintBox').hidden = true;
  $('hintBox').textContent = '';
  $('btnHint').disabled = false;
  $('btnRestart').hidden = false;
  $('scoreChip').hidden = true;
  showScreen('play');
  renderStep();
  refreshCluster();
}

function renderStep() {
  const s = state.session;
  if (!s) return;
  const cur = s.current;
  renderTermContext();
  if (!cur) {
    finishPlay();
    return;
  }

  const isFix = cur.kind === 'fix';
  $('stepBadge').textContent = isFix
    ? '修复'
    : ('诊断 ' + (s.step_index + 1) + ' / ' + (s.total_steps - 1));
  $('taskTitle').textContent = cur.title;
  $('taskDesc').textContent = cur.description || '';

  const fb = $('focusBox');
  if (cur.focus) {
    fb.hidden = false;
    fb.innerHTML = '';
    const tag = el('span', 'focus-tag', '看哪里');
    fb.appendChild(tag);
    fb.appendChild(el('span', 'focus-text', cur.focus));
  } else {
    fb.hidden = true;
  }

  const box = $('choices');
  box.innerHTML = '';
  for (const c of cur.choices) {
    const btn = el('button', 'choice');
    btn.appendChild(el('span', 'choice-mark'));
    btn.appendChild(el('span', 'choice-cmd', c.label || c.command));
    btn.addEventListener('click', () => doAction(btn, c.command, cur));
    box.appendChild(btn);
  }

  $('termMeta').textContent = '第 ' + (s.step_index + 1) + ' / ' + s.total_steps + ' 步';
  renderProgress();
  refreshCluster();
}

/* ---------------- 集群总览 ---------------- */

async function refreshCluster() {
  if (!state.session) return;
  let snap;
  try {
    snap = await api('/api/cluster?sid=' + encodeURIComponent(state.session.sid));
  } catch (e) {
    return;
  }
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

  // 影响面
  const impact = snap.impact || {};
  const box = $('impactBox');
  if (impact.root_cause) {
    box.hidden = false;
    box.innerHTML = '';
    const tag = document.createElement('span');
    tag.className = 'impact-tag';
    tag.textContent = '疑似源头';
    box.appendChild(tag);
    const b = document.createElement('b');
    b.textContent = impact.root_cause;
    box.appendChild(b);
    if ((impact.direct_impact || []).length) {
      box.appendChild(document.createTextNode(
        '　直接依赖它的：' + impact.direct_impact.join('、')));
    }
    if ((impact.indirect_impact || []).length) {
      box.appendChild(document.createTextNode(
        '　间接受影响：' + impact.indirect_impact.join('、')));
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
  const brief = state.brief;
  const total = s.total_steps;
  for (let i = 0; i < total; i++) {
    const li = el('li');
    if (i < s.step_index) {
      li.className = 'done';
      li.textContent = i === total - 1 ? '修复动作' : ('诊断 ' + (i + 1));
    } else if (i === s.step_index) {
      li.className = 'current';
      li.textContent = (i === total - 1 ? '修复动作' : ('诊断 ' + (i + 1))) + '（当前）';
    } else {
      li.textContent = i === total - 1 ? '修复动作' : ('诊断 ' + (i + 1));
    }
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
  appendTerminal(command, out);
  refreshCluster();

  if (res.correct) {
    btn.classList.add('is-right');
    state.session = res.state;
    if (res.finished) {
      toast(res.message || '修复完成');
      setTimeout(() => finishPlay(), 500);
      return;
    }
    setTimeout(() => { renderStep(); }, 420);
  } else {
    btn.classList.add('is-wrong');
    toast(res.message || '这个方向查下去，现场就是这样。');
    setTimeout(() => {
      all.forEach((b) => { b.disabled = false; });
      btn.classList.remove('is-wrong');
    }, 700);
  }
}

function appendTerminal(command, out) {
  const pre = $('termOut');
  if (!pre.firstChild) {
    pre.appendChild(el('span', 'empty', '还没有执行任何动作。'));
  }
  const empty = pre.querySelector('.empty');
  if (empty) empty.remove();

  const cmd = el('div', 'cmd-line');
  cmd.textContent = '$ ' + command;
  pre.appendChild(cmd);

  const body = (out.stdout || '') + (out.stderr || '');
  if (!body.trim()) {
    pre.appendChild(el('div', 'empty', '（无输出）'));
  } else {
    for (const line of body.replace(/\n+$/, '').split('\n')) {
      const d = el('div', out.stderr && line === out.stderr.trim() ? 'err-line' : null);
      d.textContent = line;
      pre.appendChild(d);
    }
  }
  pre.scrollTop = pre.scrollHeight;
}

async function askHint() {
  try {
    const res = await post('/api/hint', { sid: state.session.sid });
    $('hintBox').hidden = false;
    $('hintBox').textContent = res.hint || '这一关没有更多提示了。';
    $('btnHint').disabled = true;
  } catch (err) {
    toast('提示取不到：' + err.message);
  }
}

/* ---------------- 复盘页 ---------------- */

function finishPlay() {
  const s = state.session;
  if (!s) return;
  const score = s.score || { total: 0, max: 100, breakdown: [] };
  const review = s.review || {};

  const hero = $('scoreHero');
  hero.innerHTML = '';
  const big = el('div', 'score-big' + (score.total >= score.max ? '' : ' bad'),
                score.total + ' / ' + score.max);
  hero.appendChild(big);
  const meta = el('div', 'score-meta');
  meta.appendChild(el('h2', null, score.total >= score.max ? '本关达成' : '本关未完全达成'));
  meta.appendChild(el('p', null,
    '用时 ' + s.elapsed + ' 秒 · 提示 ' + (s.hints_used || []).length + ' 次 · 走错 ' +
    (s.wrong_count || 0) + ' 次'));

  const bd = el('div', 'breakdown');
  for (const item of (score.breakdown || [])) {
    const row = el('div', 'bd-row');
    const left = el('div');
    left.appendChild(el('div', 'bd-name', item.label || item.key));
    if (item.note) left.appendChild(el('div', 'bd-note', item.note));
    row.appendChild(left);
    const full = item.earned >= item.possible;
    row.appendChild(el('div', 'bd-score ' + (full ? 'full' : 'partial'),
                      item.earned + ' / ' + item.possible));
    bd.appendChild(row);
  }
  hero.appendChild(bd);

  $('fixCmd').textContent = review.fix_command || '';
  $('fixCmd').style.display = review.fix_command ? '' : 'none';

  const rt = $('reviewText');
  rt.innerHTML = '';
  rt.appendChild(richText(review.explanation || ''));

  $('lessonBox').textContent = review.lesson || '';

  const rh = $('redHerringList');
  rh.innerHTML = '';
  for (const item of (review.red_herrings || [])) {
    const box = el('div', 'rh-item');
    if (typeof item === 'string') {
      box.appendChild(el('div', 'rh-what', item));
    } else {
      box.appendChild(el('div', 'rh-what', item.what || ''));
      if (item.why_wrong) box.appendChild(el('div', 'rh-why', item.why_wrong));
    }
    rh.appendChild(box);
  }

  if (score.total >= score.max) {
    state.levelsDone[s.level_id] = score.total;
    try {
      localStorage.setItem('k8s-quest-done', JSON.stringify(state.levelsDone));
    } catch (e) { /* 隐私模式下忽略 */ }
  }

  const chip = $('scoreChip');
  chip.hidden = false;
  chip.textContent = s.level_id + ' ' + score.total + ' / ' + score.max;
  chip.classList.toggle('good', score.total >= score.max);

  showScreen('review');
}

/* ---------------- 事件绑定 ---------------- */

$('btnStart').addEventListener('click', () => {
  startPlay().catch((e) => toast('开始失败：' + e.message));
});

$('btnHint').addEventListener('click', askHint);

$('btnBackToList').addEventListener('click', () => {
  showScreen('list');
  renderLevels();
});

$('btnToList').addEventListener('click', () => {
  showScreen('list');
  renderLevels();
});

$('btnReplay').addEventListener('click', async () => {
  if (!state.session) return;
  try {
    state.session = await post('/api/reset', { sid: state.session.sid });
    $('termOut').innerHTML = '';
    $('hintBox').hidden = true;
    $('btnHint').disabled = false;
    showScreen('play');
    renderStep();
  } catch (e) {
    toast('重置失败：' + e.message);
  }
});

$('btnRestart').addEventListener('click', async () => {
  if (!state.session) return;
  try {
    state.session = await post('/api/reset', { sid: state.session.sid });
    $('termOut').innerHTML = '';
    $('hintBox').hidden = true;
    $('btnHint').disabled = false;
    showScreen('play');
    renderStep();
  } catch (e) {
    toast('重置失败：' + e.message);
  }
});

$('btnNextLevel').addEventListener('click', () => {
  showScreen('list');
  renderLevels();
});

/* ---------------- 启动 ---------------- */

(function boot() {
  try {
    state.levelsDone = JSON.parse(localStorage.getItem('k8s-quest-done') || '{}');
  } catch (e) {
    state.levelsDone = {};
  }
  try {
    state.lastLevel = localStorage.getItem('k8s-quest-last') || '';
  } catch (e) {
    state.lastLevel = '';
  }
  // 自检模式：probe 自己控制流程，不让 boot 的列表加载去抢屏
  const q = new URLSearchParams(location.search);
  if (q.get('probe')) return;
  loadLevels().catch((e) => toast('关卡列表加载失败：' + e.message));
})();

/* ---------------- 自检模式（给无头浏览器核对用） ----------------
 *
 * 用 ?probe=<screen>&level=<id> 可以直接进入指定界面并自动走一遍，
 * 这样无头浏览器 --dump-dom 一次就能拿到渲染后的结果，
 * 不用写 websocket 客户端去驱动真实点击。
 */
(function probeMode() {
  const q = new URLSearchParams(location.search);
  if (!q.get('probe')) return;
  const screen = q.get('probe');
  const levelId = q.get('level') || 'L01';

  (async () => {
    try {
      const brief = await api('/api/level?id=' + encodeURIComponent(levelId));
      state.brief = brief;
      const s = await post('/api/session', { level_id: levelId });
      state.session = s;
      if (screen === 'knowledge') {
        await openKnowledge();
        await new Promise((r) => setTimeout(r, 700));
      } else if (screen === 'brief') {
        // openBrief 是异步的（要拉集群数据），必须 await，
        // 否则渲染发生在数据到达之前，架构图会是空的。
        await openBrief(levelId);
        await new Promise((r) => setTimeout(r, 500));
      } else if (screen === 'play') {
        // 走完所有**诊断**步骤，停在修复步骤之前，
        // 这样能看到真实的候选动作列表与终端输出。
        let guard = 0;
        while (state.session && state.session.current && guard++ < 15) {
          const cur = state.session.current;
          if (cur.kind === 'fix') break;
          const r = await post('/api/action', {
            sid: state.session.sid, command: cur.choices[0].command,
          });
          state.session = r.state;
          $('termOut').innerHTML = '';
          appendTerminal(cur.choices[0].command, r.output || {});
          if (r.finished) break;
        }
        renderStep();
        showScreen('play');
      } else if (screen === 'review') {
        let guard = 0;
        while (state.session && state.session.current && guard++ < 15) {
          const cur = state.session.current;
          const r = await post('/api/action', {
            sid: state.session.sid, command: cur.choices[0].command,
          });
          state.session = r.state;
          if (r.finished) break;
        }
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
  // 概念清单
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
  if (!(b.concepts || []).length) {
    grid.appendChild(el('div', 'concept-note', '这一关没有单列概念清单。'));
  }
  cp.appendChild(grid);

  // 观察判据表
  const ctp = $('criteriaTablePanel');
  ctp.innerHTML = '';
  ctp.appendChild(el('h2', 'panel-title', '观察判据表：看到什么，就该往哪查'));
  ctp.appendChild(el('p', 'panel-hint',
    '这张表是本关的核心。左两列是判据，最后一列是判据指向的下一步动作。'));
  const rows = b.criteria_table || [];
  if (rows.length) {
    const table = el('table', 'criteria-table');
    const thead = el('thead');
    const htr = el('tr');
    for (const label of ['看到什么', '意味着什么', '下一步做什么']) {
      htr.appendChild(el('th', null, label));
    }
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

  // 误判排除表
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

  // 证据层
  const evp = $('evidencePanel');
  evp.innerHTML = '';
  evp.appendChild(el('h2', 'panel-title', '现场配置：故障就写在这些行里'));
  evp.appendChild(el('p', 'panel-hint',
    '下面是这一关集群里实际生效的清单片段。对照上面的现象，根因就在其中某一行。'));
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

  // 影响面（侧栏）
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
  const items = [];

  const add = (label, value) => {
    const span = el('span', 'ctx-item');
    span.appendChild(el('b', null, label + ' '));
    span.appendChild(document.createTextNode(value));
    box.appendChild(span);
  };

  add('ns', 'ecommerce-prod');
  if (snap && snap.summary) {
    add('服务', snap.summary.total + ' 个');
    add('异常', String((snap.summary.degraded || 0) + (snap.summary.failed || 0) +
                        (snap.summary.no_endpoints || 0)));
  }
  const b = state.brief;
  if (b && b.incident && b.incident.sla_deadline_minutes) {
    add('SLA', b.incident.sla_deadline_minutes + ' 分钟');
  }
  if (state.session) {
    add('已用时', state.session.elapsed + ' 秒');
  }
}


/* ---------------- 告警面板 ---------------- */

function renderPagerPanel(b, inc) {
  const p = $('pagerPanel');
  p.innerHTML = '';
  p.appendChild(el('h2', 'panel-title', '你收到的告警'));

  const items = [
    ['告警级别', 'P1（核心链路不可用）'],
    ['值班角色', '电商 SRE 值班'],
    ['通知渠道', '企业微信告警群 + 电话'],
    ['处置要求', (inc.sla_deadline_minutes || 30) + ' 分钟内恢复，否则升级到技术负责人'],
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
    // 集群数据还没到（原理页是异步的）。先占位，
    // 数据到了之后 renderArchPanel 会再调一次把它填上。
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
    if (isRoot) {
      const dot = el('span', 'dot bad');
      name.appendChild(dot);
    } else if (affected) {
      const dot = el('span', 'dot warn');
      name.appendChild(dot);
    }
    name.appendChild(el('span', null, svc.name));
    row.appendChild(name);

    const role = el('div', 'arch-role', svc.role || '');
    row.appendChild(role);

    const dep = el('div', 'arch-dep');
    if ((svc.depends || []).length) {
      dep.textContent = '依赖 ' + svc.depends.join('、');
    } else {
      dep.textContent = '无上游依赖';
    }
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

  const sections = [
    ['是什么', t.what],
    ['为什么这样设计', t.why],
  ];
  for (const [title, text] of sections) {
    const sec = el('section', 'topic-sec');
    sec.appendChild(el('h2', 'topic-sec-title', title));
    sec.appendChild(el('div', 'topic-text', text || ''));
    art.appendChild(sec);
  }

  const listSecs = [
    ['常见故障表现', t.failure_signs],
    ['排查路径与判据', t.diagnostics],
  ];
  for (const [title, items] of listSecs) {
    if (!items || !items.length) continue;
    const sec = el('section', 'topic-sec');
    sec.appendChild(el('h2', 'topic-sec-title', title));
    const ul = el('ul', 'topic-list');
    for (const it of items) ul.appendChild(el('li', null, it));
    sec.appendChild(ul);
    art.appendChild(sec);
  }

  if (t.interview && t.interview.length) {
    const sec = el('section', 'topic-sec');
    sec.appendChild(el('h2', 'topic-sec-title', '面试怎么问'));
    for (const qa of t.interview) {
      const box = el('div', 'topic-qa');
      box.appendChild(el('div', 'topic-q', qa.question || ''));
      if (qa.answer) box.appendChild(el('div', 'topic-a', qa.answer));
      sec.appendChild(box);
    }
    art.appendChild(sec);
  }

  if (t.levels && t.levels.length) {
    const sec = el('section', 'topic-sec');
    sec.appendChild(el('h2', 'topic-sec-title', '相关关卡'));
    const links = el('div', 'topic-levels');
    for (const lid of t.levels) {
      const b = el('button', 'topic-level', lid);
      b.addEventListener('click', () => openBrief(lid));
      links.appendChild(b);
    }
    sec.appendChild(links);
    art.appendChild(sec);
  }

  body.appendChild(art);
}

/* 搜索 */
$('knowSearch').addEventListener('input', async (ev) => {
  const kw = ev.target.value.trim();
  const body = $('knowBody');
  if (!kw) {
    renderKnowledgeGroups();
    return;
  }
  let res;
  try {
    res = await api('/api/knowledge/search?q=' + encodeURIComponent(kw));
  } catch (e) {
    return;
  }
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
