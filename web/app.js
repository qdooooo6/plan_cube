/* 品牌配置（2026-11-26）：产品名与 logo 不再写死在前端，
   页面加载时从 /v1/public/brand 取，改配置后刷新页面就变。 */
/* UI 设计系统 V1.2：默认操作墨黑、品牌强调朱红；两者与错误红 --red 完全分开。
   旧版本出厂默认值（墨蓝主色 #17202E / 旧朱红 #C8382F / 冷色系统字体栈）在
   applyBrand 里只作兼容识别，不覆盖 V1.2 默认；企业真实改过的自定义值原样保留。 */
var V12_BRAND_DEFAULTS = {
  color_primary: '#292827',
  color_accent: '#DA392A',
  font_sans: '"Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif'
};
var LEGACY_BRAND_DEFAULTS = {
  color_primary: '#17202E',
  color_accent: '#C8382F',
  font_sans: "system-ui, -apple-system, 'Segoe UI', 'Microsoft YaHei', sans-serif"
};
var BRAND = {
  product_name: '计划魔方社区版',
  logo_url: './community-logo.svg',
  logo_white_url: './community-logo-white.svg',
  color_primary: V12_BRAND_DEFAULTS.color_primary,
  color_accent: V12_BRAND_DEFAULTS.color_accent,
  font_sans: V12_BRAND_DEFAULTS.font_sans
};

/** 界面文案（2026-11-27）：**不在代码里写死**，从 /v1/public/brand 读。
 *  这里只是服务端读不到时的兜底，措辞与服务端 FALLBACK 一致。
 *  改说法改配置就行，不用发版；换企业也能各自一套话。 */
var UITEXT = {
  'ui.text.plan.review': '一份新计划，等你定能不能开工',
  'ui.text.plan.review_action': '去审核',
  'ui.text.change.review': '改了这些要求，等你定能不能改',
  'ui.text.authorize.missing': '还没',
  'ui.text.authorize.ready': '手续齐了',
  'ui.text.authorize.action': '去确认',
  'ui.text.apply': '审核过了，等你点头才能生效',
  'ui.text.apply_action': '去应用',
  'ui.text.waiting': '已经交出去了，等对方看',
  'ui.text.view_action': '去看',
};

/** 取一句界面文案，读不到就用兜底，绝不给空字符串（空字符串会显示成空白行）。 */
function uiText(key) {
  var v = UITEXT[key];
  return (typeof v === 'string' && v) ? v : '';
}

/** 读当前主题：优先这台电脑记住的（用户自己切过），否则用服务端配的。
 *  2026-11-28：加了手动切换后，「服务端配置」不再是唯一事实源 ——
 *  用户在本机切了色，就该一直是他切的那个，不该下次刷新又被配置覆盖回去。
 *  手动切换存在 localStorage 的 plan_cube_theme_manual 里；没有这个键＝用户没手动切过，
 *  那就听服务端的。
 */
function currentTheme(serverTheme) {
  var cfg = (serverTheme === 'dark') ? 'dark' : 'light';
  try {
    var manual = localStorage.getItem('plan_cube_theme_manual');
    if (manual === 'dark' || manual === 'light') return manual;
  } catch (e) { /* 隐私模式忽略 */ }
  return cfg;
}

/** 把品牌色写进 CSS 变量（浅色才写）。
 *
 *  为什么「深色要先清掉内联变量」：
 *    品牌主色是给浅色底用的深墨色（#17202E），用 setProperty 写成**内联变量**。
 *    内联变量的优先级高于任何 CSS 规则 ⇒ 深色主题 class 里的
 *    --brand:#a9c0ff 会被压住，深色下导航选中文字/轨道被画成深墨色 → 看不见
 *    （老大 11-27 实测过）。
 *
 *  所以切到深色必须**把内联变量摘掉**，让 theme-dark.css 的值说话；
 *  切回浅色再重新算一遍写上。
 *  服务端配置与手动切换共用这一套，不会各写一遍各错一遍。
 */
function _sameColor(a, b) {
  return String(a || '').trim().toUpperCase() === String(b || '').trim().toUpperCase();
}

/** 把品牌配置写进 CSS 变量（浅色写入；深色摘掉内联值，让深色语义色说话）。
 *
 *  V1.2 的三组色各司其职：
 *    · 操作色 --brand：默认墨黑 #292827；企业配置了不同于 V1.2 默认的 color_primary 时保留其自定义主色；
 *    · 品牌强调 --brand-accent：默认朱红 #DA392A；企业 color_accent 只写这里，**绝不写 --red**；
 *    · 业务状态 --red / --orange / --green：只服务受阻、等待、通过，不接受品牌配置覆盖。
 *  旧出厂默认值视为“未自定义”，升级后呈现 V1.2 默认；真实自定义值与用户浅/深选择不被覆盖。
 */
function applyBrandColors(isDark) {
  var root = document.documentElement;
  var actionProps = ['--brand', '--brand-dark', '--brand-soft', '--brand-soft2', '--brand-line', '--brand-glow'];
  var accentProps = ['--brand-accent', '--brand-accent-soft', '--brand-accent-line'];
  if (isDark) {
    actionProps.concat(accentProps).forEach(function (p) { root.style.removeProperty(p); });
    return;
  }
  var primary = BRAND.color_primary;
  if (primary && !_sameColor(primary, V12_BRAND_DEFAULTS.color_primary)) {
    // 保留企业真实自定义主色（衍生色一起算，保证悬停/浅底/描边同步）
    root.style.setProperty('--brand', primary);
    root.style.setProperty('--brand-dark', shade(primary, -0.15));
    root.style.setProperty('--brand-soft', tint(primary, 0.92));
    root.style.setProperty('--brand-soft2', tint(primary, 0.96));
    root.style.setProperty('--brand-line', tint(primary, 0.75));
    var rgb = hexToRgb(primary);
    if (rgb) root.style.setProperty('--brand-glow', 'rgba(' + rgb.r + ', ' + rgb.g + ', ' + rgb.b + ', .10)');
  } else {
    actionProps.forEach(function (p) { root.style.removeProperty(p); });
  }
  var accent = BRAND.color_accent;
  if (accent && !_sameColor(accent, V12_BRAND_DEFAULTS.color_accent)) {
    root.style.setProperty('--brand-accent', accent);
    root.style.setProperty('--brand-accent-soft', tint(accent, 0.92));
    root.style.setProperty('--brand-accent-line', tint(accent, 0.72));
  } else {
    accentProps.forEach(function (p) { root.style.removeProperty(p); });
  }
}

/** 按当前主题选企业标志：浅色用主标志，深色用反白版（仍走企业配置的 logo_url / logo_white_url）。 */
function applyBrandLogoSrc(isDark) {
  var url = isDark ? (BRAND.logo_white_url || BRAND.logo_url) : BRAND.logo_url;
  document.querySelectorAll('[data-brand-logo], .brand .logo, .login-brand img, #brandLogo, .brand-logo')
    .forEach(function (el) {
      el.src = url;
      el.removeAttribute('srcset');
    });
}

/** 把主题落到页面上：改 html 属性、切深色样式表的加载、改浏览器地址栏颜色、同步品牌色。
 *  服务端配置与手动切换共用这一套，避免两处各写一遍各错一遍。
 *  persist=true 时把「用户手动选的」记下来（下次刷新以用户为准）；
 *  persist=false 时只更新首帧缓存（不覆盖用户的手动选择）。
 */
function applyTheme(theme, persist) {
  var root = document.documentElement;
  var isDark = (theme === 'dark');
  root.classList.toggle('theme-dark', isDark);
  root.setAttribute('data-theme', isDark ? 'dark' : 'light');
  // 缓存主题：页面最开头的内联脚本靠它决定首帧配色，避免「先白后暗」闪烁。
  try {
    localStorage.setItem('plan_cube_theme', isDark ? 'dark' : 'light');
    if (persist) localStorage.setItem('plan_cube_theme_manual', isDark ? 'dark' : 'light');
  } catch (e) { /* 隐私模式忽略 */ }
  var meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', isDark ? '#171614' : '#F6F4F0');
  // 深色样式做成独立文件，light 时不加载、dark 时才加载。
  var link = document.getElementById('theme-dark-css');
  if (isDark && !link) {
    link = document.createElement('link');
    link.id = 'theme-dark-css';
    link.rel = 'stylesheet';
    link.href = './theme-dark.css';   // 相对路径，部署在 /cube/ 子路径下也命中
    document.head.appendChild(link);
  } else if (!isDark && link) {
    link.remove();
  }
  // 品牌色跟着主题走：深色要清掉浅色的内联值，浅色要重新算上。
  applyBrandColors(isDark);
  // 三色标准字标在深底用官方反白彩色版，避免墨黑字落在深色背景上看不见。
  applyBrandLogoSrc(isDark);
  // 按钮的提示文案跟着主题走（点了会发生什么，要说清楚）。
  var btn = document.getElementById('theme-toggle');
  if (btn) {
    var label = isDark ? '切换到浅色模式' : '切换到深色模式';
    btn.setAttribute('aria-label', label);
    btn.setAttribute('title', label);
    btn.setAttribute('aria-pressed', isDark ? 'true' : 'false');
  }
}

/** 切换按钮的点击处理：当前主题取反，立刻生效（不刷新页面）。 */
function toggleTheme() {
  var now = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
  applyTheme(now, true);
}

function applyBrand(b) {
  if (!b) return;
  if (b['brand.product_name']) BRAND.product_name = b['brand.product_name'];
  if (b['brand.logo_url']) BRAND.logo_url = b['brand.logo_url'];
  if (b['brand.logo_white_url']) BRAND.logo_white_url = b['brand.logo_white_url'];
  if (b['brand.color_primary']) {
    BRAND.color_primary = _sameColor(b['brand.color_primary'], LEGACY_BRAND_DEFAULTS.color_primary)
      ? V12_BRAND_DEFAULTS.color_primary : b['brand.color_primary'];
  }
  if (b['brand.color_accent']) {
    BRAND.color_accent = _sameColor(b['brand.color_accent'], LEGACY_BRAND_DEFAULTS.color_accent)
      ? V12_BRAND_DEFAULTS.color_accent : b['brand.color_accent'];
  }
  if (b['brand.font_sans']) {
    BRAND.font_sans = (String(b['brand.font_sans']).trim() === LEGACY_BRAND_DEFAULTS.font_sans)
      ? V12_BRAND_DEFAULTS.font_sans : b['brand.font_sans'];
  }
  // 界面文案：服务端给了就覆盖兜底（键名以 ui.text. 开头）。
  Object.keys(UITEXT).forEach(function (k) {
    if (typeof b[k] === 'string' && b[k]) UITEXT[k] = b[k];
  });

  var root = document.documentElement;

  // 界面主题（2026-11-27）：深色驾驶舱 / 浅色。走配置、不写死。
  // **必须先于品牌色覆盖**：品牌主色是给浅色底用的深墨色（#17202E），
  // 一旦用 setProperty 写成内联变量，就会压过深色主题的 class，
  // 深色下导航选中文字/轨道被画成深墨色 → 看不见（老大 11-27 实测）。
  // 2026-11-28：用户手动切过就以用户为准（currentTheme 内部判断）。
  var theme = currentTheme(b['ui.theme']);
  var isDark = theme === 'dark';
  applyTheme(theme, false);

  // 颜色与字体：写进 CSS 变量，改配置后刷新页面即可看到效果。
  // **深色主题下不覆盖主色/强调色/光晕**：深色有自己配套的浅亮配色
  // （theme-dark.css 里的 --brand:#a9c0ff 等），用品牌深墨色覆盖会毁掉整套对比。
  // 品牌名、logo、字体这些非颜色的项照常生效。
  // 2026-11-28：品牌色的写入/清理由 applyBrandColors 统一做，
  // 手动切换主题时也要走它（否则切到深色后浅色的内联变量还压着深色配色）。
  applyBrandColors(isDark);
  if (BRAND.font_sans) {
    root.style.setProperty('--font-sans', BRAND.font_sans);
    root.style.setProperty('--sans', BRAND.font_sans);
    // 样式表里如果没引用 --font-sans，body 这一句兜住
    document.body.style.fontFamily = BRAND.font_sans;
  }
  // 页签
  var base = document.title.split('\uff5c')[0];
  var cur = base && base !== '计划魔方社区版' ? base : '';
  document.title = cur ? (cur + '\uff5c' + BRAND.product_name) : BRAND.product_name;
  // 品牌名：侧边栏、登录页品牌行、登录页标题，三处都要覆盖。
  // 用 [data-brand-name] 做稳定标识，不再靠 id 拼凑——id 只能有一个，
  // 页面里同一个品牌名出现三次，靠 id 必然漏。
  document.querySelectorAll('[data-brand-name], .login-brand-name, #brandName, #brandName2, .brand-name')
    .forEach(function (el) { el.textContent = BRAND.product_name; });
  // 登录页标题是「登录」+ 品牌名，别把「登录」两字覆盖掉（那是独立节点，天然安全）
  // logo：侧边栏（.brand .logo）与登录页（.login-brand img）都要覆盖；深色自动用反白彩色版
  applyBrandLogoSrc(isDark);
}


// 颜色计算：主色改了，衍生色要跟着算，不然按钮按下态/浅底/描边会不匹配。
// ratio > 0 变亮（往白走），ratio < 0 变暗（往黑走）。
function _mix(hex, target, ratio) {
  var h = String(hex || '').replace('#', '');
  if (h.length === 3) h = h[0]+h[0]+h[1]+h[1]+h[2]+h[2];
  if (h.length !== 6) return hex;
  var r = parseInt(h.slice(0,2), 16), g = parseInt(h.slice(2,4), 16), b = parseInt(h.slice(4,6), 16);
  if (isNaN(r) || isNaN(g) || isNaN(b)) return hex;
  r = Math.round(r + (target - r) * ratio);
  g = Math.round(g + (target - g) * ratio);
  b = Math.round(b + (target - b) * ratio);
  return '#' + [r, g, b].map(function (v) {
    var x = Math.max(0, Math.min(255, v)).toString(16);
    return x.length === 1 ? '0' + x : x;
  }).join('');
}
function tint(hex, ratio) { return _mix(hex, 255, ratio); }

// 把 #rrggbb 拆成 {r,g,b}，给 rgba() 用
function hexToRgb(hex) {
  var h = String(hex || '').replace('#', '');
  if (h.length === 3) h = h[0]+h[0]+h[1]+h[1]+h[2]+h[2];
  if (h.length !== 6) return null;
  var r = parseInt(h.slice(0,2), 16), g = parseInt(h.slice(2,4), 16), b = parseInt(h.slice(4,6), 16);
  if (isNaN(r) || isNaN(g) || isNaN(b)) return null;
  return { r: r, g: g, b: b };
}
function shade(hex, ratio) { return _mix(hex, 0, Math.abs(ratio)); }

window.loadBrand = loadBrand;

function loadBrand() {
  // 必须走 api_path：服务部署在子路径（/cube/），写死 '/v1/...' 会打到站点根 404，
  // 那样 applyBrand 永远不执行，改配置看起来毫无效果。
  fetch(api_path('/v1/public/brand'), { credentials: 'same-origin' })
    .then(function (r) { return r.ok ? r.json() : null; })
    .then(function (d) { if (d && d.ok) applyBrand(d); })
    .catch(function () { /* 取不到就用内置默认值，不影响页面 */ });
}

/* 计划魔方社区版看板前端。
 *
 * 原则：
 * - 只显示服务端返回的真实数据。没有数据就写「暂无」，不做演示、不造进度、不造成果。
 * - 页面不提供「新建项目 / 派单」表单——项目安排由外部 AI 秘书对话完成。
 * - 状态文字用人话，不暴露内部枚举名。
 */

const TOKEN_KEY = 'plan_cube_token';
const $ = (s) => document.querySelector(s);
const view = $('#view');

// 部署在子路径（如 https://cube.example.invalid/cube/）时，页面自身资源用相对路径，
// 接口要带上同样的前缀，否则会打到别人的服务上。
const BASE = location.pathname.startsWith('/cube') ? '/cube' : '';
const api_path = (p) => `${BASE}${p}`;

const state = {
  view: 'home',
  projects: [],
  tasks: [],
  pending: null,
  identity: null,
  // 统一待办：要判断「这条我能不能领」必须拿它，不能只看任务状态
  worklist: null,
  // 待我答复的问题（2026-11-11 新增）：此前没有这个入口，
  // 负责人不逐条翻任务就不知道有人问了问题——曾有 4 个提问挂了 5~9 天。
  pendingQuestions: [],
  projectCache: {},
  // 项目详情里程碑上下文：选中节点、展开的任务、滚动位置（返回/刷新后恢复）。
  projMilestoneCtx: null,
  // 记住"上一屏在哪"，让详情页的返回能回到原上下文而不是一律回列表。
  origin: '',
  // 从员工详情返回时还原名单上下文用（UX04）：展开状态、筛选、滚动、焦点。
  empReturnCtx: null,
  // v1.2 §10.9.3-6：网页会话（HttpOnly Cookie）优先。
  // state.authed 表示已经通过 /v1/auth/me 确认身份，null 表示还没试过。
  authed: null,
  me: null,
  isAdmin: false,
  // v1.0.7 公司初始化向导
  setup: null,        // 最近一次 /v1/setup/state
  setupStep: null,    // 当前走到哪一步
  setupDraft: {},     // 各模板在向导里改过的内容
  setupEmpKeys: {},   // 员工登记的幂等操作编号：一次提交一个，失败时保留供重试
  setupPendingKey: null, // 当前这次登记提交的操作编号（失败时保留、成功后清空）
  notice: null,       // 站得住的提示（如「你还在用初始密码」），切页时不能被清掉
  navTok: 0,          // 当前这次导航的序号（竞态闸门用，见 commitView）
  taskProjOptions: [], // 任务页项目下拉的当前选项（按 project_id，供空结果文案用）
  // 项目列表是否带上已归档项目。默认**不带**（看板只显示还在进行中的项目），
  // 与 HTTP /v1/projects?include_archived= 同名同默认。
  includeArchived: false,
  // 任务列表是否带上**已归档项目**的任务。默认**不带**：
  // 归档 = 这件事不再作为「在办」，它的任务混在默认列表里会让人以为还有活没干完。
  // 与 HTTP /v1/tasks?include_archived= 同名同默认。
  includeArchivedTasks: false,
  // 真人知识浏览（P3-1）：公司已确认的知识在这里搜、读正文、看来源与版本。
  // 只读，不改任何条目；服务端已按身份过滤（别人的私人条目、未确认与已撤回的不出现）。
  kb: { q: '', hits: null, error: null, item: null, versions: null, versionsError: null, titles: null, openId: null, searched: false, collapsed: false },
  // 模板页（2026-12-03）：列表按模板键归并，一个模板一行。
  templates: [],
  tplOpenId: null,        // 当前展开的是哪一条
  tplDetail: {},          // template_id -> { ok, data|msg }，展开才读
  tplShowDisabled: false, // 管理员是否勾了「显示已停用」。默认不显示（停用的不再用来干活）
  // /health 回读的构建身份：产品版本 + 线上跑的是哪一版（commit / 树指纹 / 文件数 / 上线时间）。
  build: null,
  buildLoading: false,
  // 首页驾驶舱的展开状态（2026-11-27 改版）：记在 state 里，
  // 来回切页后还在原位，不丢上下文。
  dockOpen: null,      // 'todo' | 'wait' | null
  inboxExpanded: false,
};

const STATUS_TEXT = {
  ready: '待领取',
  in_progress: '进行中',
  review: '待审核',
  accepted: '已完成',
  blocked: '受阻',
  cancelled: '已取消',
};
const statusText = (s) => STATUS_TEXT[s] || s;

/**
 * 任务状态文案：**把「责任」这一维算进去**，否则 ready 会被一律说成「待领取」。
 *
 * - ready + 没人负责 → 待领取（真等人来领）
 * - ready + 有责任人 + 没被退回过 → 待开工（轮到他开始）
 * - ready + 有责任人 + 被退回过 → 待返工（按审核记录里的意见改）
 *
 * 2026-11-11 修：此前一律显示「待领取」，于是 Owner 以为在等领取、
 * 员工以为这活没人做——其实是退回等返工。与 11-02「点名 vs 责任」同一类毛病。
 */
function taskStatusText(t) {
  if (!t || t.status !== 'ready') return statusText(t && t.status);
  const hasOwner = !!(t.responsible || t.responsible_actor_id || t.responsible_name);
  if (!hasOwner) return '待领取';
  return (t.rework_count || 0) > 0 ? '待返工' : '待开工';
}

// 登录方式。优先网页会话；老部署里手工贴过的令牌仍作为兼容回退，
// 但不再弹长令牌输入框（§10.9.3-6）。
function token() {
  return localStorage.getItem(TOKEN_KEY);
}

// Cookie 是同源凭据，必须显式带上，否则 fetch 默认不带。
function authHeaders(extra) {
  const h = Object.assign({}, extra || {});
  const t = token();
  if (!state.authed && t) h.Authorization = `Bearer ${t}`;
  return h;
}

// UX-02/03：会话失效统一处理。只在 boot 已确立业务身份之后才把 401 当作失效；
// 未登录态只显示登录页：业务顶栏、手机底部导航与身份区在登录前一律隐藏。
function setChromeVisible(on) {
  document.body.classList.toggle('auth-gate', !on);
  document.documentElement.classList.toggle('pre-auth', !on); // 首帧门禁：鉴权后解除
}

// boot 阶段 /v1/auth/me 的 401 是启动探测（随后走 Bearer 回退），绝不能在这里触发登出。
let sessionLive = false;
let sessionExpiring = false;
function handleSessionExpired() {
  if (sessionExpiring || !sessionLive) return;
  sessionExpiring = true;
  sessionLive = false;
  localStorage.removeItem(TOKEN_KEY);
  state.authed = false; state.me = null; state.identity = null;
  applyOrgIdentity('');
  // 整页重载走 boot 路径：已被独立复核证明无企业名残留，且天然收敛并发 401。
  location.reload();
}

/* 读接口的短期缓存（2026-11-27）。
 *
 * 为什么加：老大实测切页与刷新都慢。实测服务端不慢（各接口 6-40ms），
 * 慢在前端每次切页都把这些数据全量重拉一遍——任务页 146KB、
 * 首页 5 个接口、我的页 6 个串行 await，加起来就是明显的白屏。
 *
 * 做法：GET 结果缓存 4 秒。切来切去（首页→项目→任务→首页）时大部分命中缓存，
 * 只有真的改过数据才重拉。
 *
 * 为什么是 4 秒而不是更长：这是"人操作一屏"的量级，不是缓存策略。
 * 再长就会让人看到过期数据；再短就起不到作用。
 * **写操作一律清空缓存**（见 apiSend），保证改完立刻看到结果。
 */
const API_CACHE = new Map();
const API_CACHE_TTL_MS = 4000;

function apiCacheClear(prefix) {
  if (!prefix) { API_CACHE.clear(); return; }
  for (const k of Array.from(API_CACHE.keys())) {
    if (k.startsWith(prefix)) API_CACHE.delete(k);
  }
}

async function api(path) {
  // 只有"读当前状态"这类接口值得缓存；带一次性令牌/回执的接口不缓存。
  const cacheable = !/\/v1\/(receipts|evidence|help\/guide|my\/personal-space|private-notes)/.test(path);
  if (cacheable) {
    const hit = API_CACHE.get(path);
    if (hit && (Date.now() - hit.at) < API_CACHE_TTL_MS) return hit.body;
  }
  const res = await fetch(api_path(path), {
    headers: authHeaders(),
    credentials: 'same-origin',
  });
  let body;
  try { body = await res.json(); } catch { body = {}; }
  if (!res.ok || body.ok === false) {
    if (res.status === 401) handleSessionExpired();
    const msg = body.message || body.detail || `HTTP ${res.status}`;
    const err = new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
    err.code = body.error;
    err.status = res.status;
    throw err;
  }
  if (cacheable) API_CACHE.set(path, { at: Date.now(), body });
  return body;
}

function banner(msg, kind = 'err') {
  const b = $('#banner');
  if (!msg) { b.hidden = true; b.textContent = ''; return; }
  b.hidden = false;
  b.className = `banner ${kind}`;
  b.textContent = msg;
}

/** 站得住的提示：切页也留着，不被 route() 开头的 banner('') 抹掉。
 *  用于「你还在用初始密码，先改密」这类**条件仍然成立**的提示——
 *  一次性的成功/失败提示仍然用 banner()。 */
function setNotice(msg, kind = 'info') {
  state.notice = msg ? { msg, kind } : null;
  banner(msg, kind);
}

const esc = (s) =>
  String(s ?? '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

/* ---------------------------------------------------------------- 原因确认
 *
 * 作废与归档这类动作**必须写明原因**（合同：原因必填）。
 * 用原生 dialog：Esc 能关、点遮罩能关、背景锁滚，和任务详情弹窗同一套交互。
 * 返回 Promise：确认给原因字符串，取消给 null。
 * 危险动作**不常驻**在阅读页上——只有点进详情、点了这个入口，才会问原因。
 */

let reasonDialog = null;

function ensureReasonDialog() {
  if (reasonDialog && document.body.contains(reasonDialog)) return reasonDialog;
  const dlg = document.createElement('dialog');
  dlg.className = 'sheet reason-sheet';
  dlg.innerHTML = `
    <div class="sheet-head">
      <h2 id="rs-title">确认</h2>
      <button class="sheet-close" type="button" aria-label="关闭">×</button>
    </div>
    <div class="sheet-body">
      <div class="meta" id="rs-hint" style="margin-bottom:var(--sp-3)"></div>
      <label class="field">
        <span id="rs-label">原因（必填）</span>
        <textarea id="rs-text" rows="3" placeholder="写明为什么做这个动作"></textarea>
      </label>
      <div class="note-line err" id="rs-err" hidden></div>
      <div class="row" style="gap:var(--sp-2);justify-content:flex-end;margin-top:var(--sp-3)">
        <button class="btn-ghost" type="button" id="rs-cancel">取消</button>
        <button class="btn-primary" type="button" id="rs-ok">确认</button>
      </div>
    </div>`;
  document.body.appendChild(dlg);
  dlg.querySelector('.sheet-close').onclick = () => { if (dlg.open) dlg.close('cancel'); };
  dlg.addEventListener('close', () => { document.body.classList.remove('sheet-open'); });
  dlg.addEventListener('click', (ev) => { if (ev.target === dlg && dlg.open) dlg.close('cancel'); });
  reasonDialog = dlg;
  return dlg;
}

function askReason(title, hint, label, placeholder) {
  return new Promise((resolve) => {
    const dlg = ensureReasonDialog();
    dlg.querySelector('#rs-title').textContent = title;
    dlg.querySelector('#rs-hint').textContent = hint || '';
    dlg.querySelector('#rs-label').textContent = label || '原因（必填）';
    const ta = dlg.querySelector('#rs-text');
    const err = dlg.querySelector('#rs-err');
    const ok = dlg.querySelector('#rs-ok');
    const cancel = dlg.querySelector('#rs-cancel');
    ta.value = '';
    ta.placeholder = placeholder || '写明为什么做这个动作';
    err.hidden = true;
    err.textContent = '';
    let settled = false;
    const finish = (v) => {
      if (settled) return;
      settled = true;
      ok.onclick = null; cancel.onclick = null; dlg.onclose = null;
      resolve(v);
    };
    ok.onclick = () => {
      const v = ta.value.trim();
      if (!v) {
        err.hidden = false;
        err.textContent = '必须写明原因。';
        ta.focus();
        return;
      }
      finish(v);
      if (dlg.open) dlg.close('ok');
    };
    cancel.onclick = () => { finish(null); if (dlg.open) dlg.close('cancel'); };
    dlg.onclose = () => { finish(null); };
    if (!dlg.open) { dlg.showModal(); document.body.classList.add('sheet-open'); }
    setTimeout(() => ta.focus(), 0);
  });
}

/** 作废／归档／恢复的**唯一调用口**：统一走 HTTP，与 MCP 同一套后端实现。 */
async function postAction(path, body, okMsg) {
  try {
    const res = await fetch(api_path(path), {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      credentials: 'same-origin',
      body: JSON.stringify(body || {}),
    });
    let out = {};
    try { out = await res.json(); } catch { out = {}; }
    if (res.status === 401) handleSessionExpired();
    if (!res.ok || out.ok === false) {
      banner(out.message || out.detail || `HTTP ${res.status}`, 'err');
      return null;
    }
    banner(okMsg, 'ok');
    return out;
  } catch (e) {
    banner((e && e.message) || '连接失败', 'err');
    return null;
  }
}

function tag(status, t) {
  const label = t ? taskStatusText(t) : statusText(status);
  return `<span class="tag ${esc(status)}">${esc(label)}</span>`;
}

/* ============================================================
   v1.0.11 视觉实施：共享图标 + 头像字

   图标集中在这里，笔触统一（1.7 线性描边），与手机底部导航同一套。
   页面里不再散写 svg，图标、颜色、状态都走同一份来源。
   ============================================================ */
const ICON = {
  folder: '<path d="M3.4 7.3A1.8 1.8 0 0 1 5.2 5.5h4.1l2 2.4h7.5a1.8 1.8 0 0 1 1.8 1.8v8.5a1.8 1.8 0 0 1-1.8 1.8H5.2a1.8 1.8 0 0 1-1.8-1.8V7.3Z"/>',
  doc: '<path d="M6.2 3.4h7.2l4.4 4.4v12.8H6.2V3.4Z"/><path d="M13.4 3.4v4.4h4.4"/><path d="M9 12.4h6M9 16h4.2"/>',
  layers: '<path d="M12 3.2 21 8l-9 4.8L3 8l9-4.8Z"/><path d="M3 12.2 12 17l9-4.8"/><path d="M3 16.2 12 21l9-4.8"/>',
  person: '<circle cx="12" cy="7.8" r="3.4"/><path d="M5 20.1c.9-3.7 3.7-5.7 7-5.7s6.1 2 7 5.7"/>',
  users: '<circle cx="9.4" cy="8.4" r="3"/><path d="M3.4 19.6c.7-3.1 3.1-4.8 6-4.8s5.3 1.7 6 4.8"/><path d="M15.6 5.8a3 3 0 0 1 0 5.6"/><path d="M17 14.9c2.1.5 3.4 2 3.8 4.7"/>',
  flag: '<path d="M5.4 20.4V4.2"/><path d="M5.4 5.2h11.8l-1.8 3.4 1.8 3.4H5.4"/>',
  check: '<path d="M5 12.4 9.8 17 19 7.4"/>',
  chevron: '<path d="M9.4 5.6 15.8 12l-6.4 6.4"/>',
  search: '<circle cx="11" cy="11" r="6.4"/><path d="M15.6 15.6 20.4 20.4"/>',
  bell: '<path d="M12 3.6a5.6 5.6 0 0 0-5.6 5.6c0 4.6-1.6 6.2-1.6 6.2h14.4s-1.6-1.6-1.6-6.2A5.6 5.6 0 0 0 12 3.6Z"/><path d="M10.2 19a2 2 0 0 0 3.6 0"/>',
  chart: '<path d="M4.4 19.6h15.2"/><path d="M7.4 19.6V11"/><path d="M12 19.6V5.6"/><path d="M16.6 19.6v-5.6"/>',
  user: '<circle cx="12" cy="8.2" r="3.2"/><path d="M5.6 19.8c.8-3.3 3.3-5.1 6.4-5.1s5.6 1.8 6.4 5.1"/>',
  clipboard: '<path d="M9.2 3.6h5.6v2.6H9.2z"/><path d="M15 5h2.4a1.7 1.7 0 0 1 1.7 1.7v12.6a1.7 1.7 0 0 1-1.7 1.7H6.6a1.7 1.7 0 0 1-1.7-1.7V6.7A1.7 1.7 0 0 1 6.6 5H9"/><path d="M8.8 13.3l2.2 2.2 4.3-4.5"/>',
  cube: '<path d="M12 3.4 19.8 7.8v8.4L12 20.6 4.2 16.2V7.8L12 3.4Z"/><path d="M4.2 7.8 12 12.2l7.8-4.4"/><path d="M12 12.2v8.4"/>',
  file: '<path d="M6.6 3.4h7l4 4v13.2H6.6V3.4Z"/><path d="M13.6 3.4v4h4"/><path d="M9.4 12.4h5.2M9.4 16h5.2"/>',
  lock: '<rect x="5.2" y="10.4" width="13.6" height="9.4" rx="1.8"/><path d="M8.2 10.4V7.8a3.8 3.8 0 0 1 7.6 0v2.6"/>',
  plug: '<path d="M9.2 3.4v5.2M14.8 3.4v5.2"/><path d="M6.4 8.6h11.2v3.6a5.6 5.6 0 0 1-11.2 0V8.6Z"/><path d="M12 17.8v3"/>',
  building: '<path d="M4.6 20.6V6.4l7-3v17.2"/><path d="M11.6 20.6h7.8V10.4l-7.8-2.4"/><path d="M7.4 9.4h1.6M7.4 13h1.6M14.4 13.4h1.6M14.4 16.6h1.6"/>',
  laptop: '<rect x="4.4" y="5.4" width="15.2" height="10.2" rx="1.6"/><path d="M2.6 18.6h18.8"/>',
  clock: '<circle cx="12" cy="12" r="8.4"/><path d="M12 7.2V12l3.2 2"/>',
  warning: '<circle cx="12" cy="12" r="8.4"/><path d="M12 7.8v4.8"/><path d="M12 16.1h.01"/>',
  back: '<path d="M14.6 5.4 8 12l6.6 6.6"/>',
  calendar: '<rect x="4.2" y="5.6" width="15.6" height="14" rx="1.8"/><path d="M4.2 9.8h15.6"/><path d="M8.4 3.6v3.6"/><path d="M15.6 3.6v3.6"/>',
};

function icon(name, cls) {
  const p = ICON[name];
  if (!p) return '';
  return `<svg class="${cls || 'ico'}" viewBox="0 0 24 24" fill="none" stroke="currentColor" `
    + `stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${p}</svg>`;
}

/** 头像里的字。中文名取「名」的第一个字：示例负责人 → 林，张宁 → 宁。 */
function avatarChar(name) {
  const s = String(name || '').trim();
  if (!s) return '·';
  const tail = s.slice(-2);
  if (/[A-Za-z]/.test(tail)) {
    const ascii = tail.replace(/[^A-Za-z]/g, '');
    if (ascii) return ascii.charAt(0).toUpperCase();
  }
  if (s.length >= 3) return s.slice(-2).charAt(0);
  if (s.length === 2) return s.charAt(1);
  return s.charAt(0);
}

/** 按名字算一个稳定色号（0-7）：同一个人永远同一色，不同人有区分度。
 *  为什么不用上传头像：数据库没有任何头像/图片字段，
 *  上传要加字段、写接口、定存储与权限，是独立一件事。
 *  先用「首字 + 固定配色」保证辨识度，等身份与账户那块一起做。
 *  算法：名字字符码累加取模——纯前端、不联网、结果稳定。
 *  ★ 2026-11-28：头像上传做完了（见 profile.py）。上面这段是**回落方案**：
 *   没有头像的人继续用首字+色号，有头像的用图片。 */
function avatarTone(name) {
  const s = String(name || '').trim();
  if (!s) return 0;
  let h = 0;
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) % 100000;
  return h % 8;
}

/** 头像的图片地址（浏览器 <img> 直接指过去；404 时回落首字+色号）。
 *  ★ 为什么用 <img> 的 onerror 回落，而不是先查「谁有头像」再决定：
 *    那样要 N 个请求（N 个同事）；<img> 由浏览器自己缓存，失败就回落。
 *  ★ 服务端判定：同企业可见，跨企业 403（见 api.py 的 /v1/avatars/{actor_id}）。 */
function avatarImgUrl(actorId) {
  if (!actorId) return '';
  return api_path(`/v1/avatars/${encodeURIComponent(actorId)}`);
}

/** 头像的 HTML：有 actorId 时先给图片（失败自动回落首字），否则直接首字+色号。
 *  @param actorId 有人有头像就传；没有就传空（走首字+色号）
 *  ★ 深浅两套色值由 CSS 按 data-tone 给（用属性不用内联 style），
 *    图片本身不受主题影响，但外圈仍保留色号圈，主题切换不跳。 */
function avatarHtml(name, cls, actorId) {
  const rawName = String(name == null ? '' : name).trim();
  // 「待指派 / 待领取 / 未指定」是状态不是人：不拿状态首字冒充头像。
  if (!actorId && (!rawName || rawName === '—' || /^待(指派|领取|认领)/.test(rawName) || rawName.indexOf('未指定') === 0)) {
    return `<span class="avatar${cls ? ' ' + cls : ''} is-empty" aria-hidden="true"></span>`;
  }
  const ch = esc(avatarChar(name));
  const tone = avatarTone(name);
  const base = `class="avatar${cls ? ' ' + cls : ''}" data-tone="${tone}"`;
  const url = avatarImgUrl(actorId);
  if (!url) {
    return `<span ${base} aria-hidden="true">${ch}</span>`;
  }
  // ★ onerror 回落：图片取不到（没头像 / 跨企业 / 文件已清理）就把 img 换成首字。
  return `<span ${base} aria-hidden="true"><img class="avatar-img" src="${esc(url)}" alt="" `
    + `onerror="this.remove();this.parentNode.textContent='${ch}'"></span>`;
}

/** 改按钮文字。按钮里有图标时只改文字节点，别把图标一起抹掉。 */
function setBtnLabel(btn, text) {
  const label = btn.querySelector('.b-label');
  if (label) label.textContent = text;
  else btn.textContent = text;
}

// 工作标准、说明这类长文本常带 Markdown 记号。原样塞进正文，
// 用户看到的就是一堆 # 和 **，不是内容。这里只做去记号，不做富文本渲染。
function plainText(x) {
  return String(x ?? '')
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/`([^`]*)`/g, '$1')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/^\s{0,3}#{1,6}\s*/gm, '')
    .replace(/^\s{0,3}>\s?/gm, '')
    .replace(/^\s*[-*+]\s+/gm, '· ')
    .replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
    .trim();
}

// ============================================================ Markdown 安全渲染（UX05）
//
// 指南与成果里的 Markdown 原样当正文显示，人得自己解码。这里做**结构化排版**：
// 先整体转义，再按行还原标题/列表/表格/引用/代码——所以成果里的 HTML 与脚本
// **不可能被执行**（转义发生在最前，后面只往里加我们自己写的标签）。
// 表格放进可横向滚动的容器，不撑破整页。
function mdInline(t) {
  return esc(t)
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
      '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
}

function mdRender(src) {
  const lines = String(src == null ? '' : src).replace(/\r\n?/g, '\n').split('\n');
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const raw = lines[i];
    const t = raw.trim();
    if (!t) { i++; continue; }
    // 代码块
    if (t.startsWith('```')) {
      const buf = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith('```')) { buf.push(lines[i]); i++; }
      i++;
      out.push(`<pre><code>${esc(buf.join('\n'))}</code></pre>`);
      continue;
    }
    // 表格：表头 + 分隔行 + 数据行
    if (t.startsWith('|') && lines[i + 1] && /^[\s|:-]+$/.test(lines[i + 1].trim())) {
      const head = t.slice(1, -1).split('|').map((x) => x.trim());
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        rows.push(lines[i].trim().slice(1, -1).split('|').map((x) => x.trim()));
        i++;
      }
      out.push(`<div class="md-table-wrap"><table><thead><tr>${
        head.map((h) => `<th>${mdInline(h)}</th>`).join('')}</tr></thead><tbody>${
        rows.map((r) => `<tr>${r.map((c) => `<td>${mdInline(c)}</td>`).join('')}</tr>`).join('')
      }</tbody></table></div>`);
      continue;
    }
    // 标题
    const hm = t.match(/^(#{1,6})\s+(.*)$/);
    if (hm) {
      const lvl = Math.min(4, hm[1].length);
      out.push(`<h${lvl}>${mdInline(hm[2])}</h${lvl}>`);
      i++;
      continue;
    }
    // 引用
    if (t.startsWith('> ')) { out.push(`<blockquote>${mdInline(t.slice(2))}</blockquote>`); i++; continue; }
    // 分隔线
    if (/^(-{3,}|\*{3,})$/.test(t)) { out.push('<hr>'); i++; continue; }
    // 有序列表
    if (/^\d+\.\s+/.test(t)) {
      const items = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^\d+\.\s+/, ''));
        i++;
      }
      out.push(`<ol>${items.map((x) => `<li>${mdInline(x)}</li>`).join('')}</ol>`);
      continue;
    }
    // 无序列表
    if (/^[-*+]\s+/.test(t)) {
      const items = [];
      while (i < lines.length && /^[-*+]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^[-*+]\s+/, ''));
        i++;
      }
      out.push(`<ul>${items.map((x) => `<li>${mdInline(x)}</li>`).join('')}</ul>`);
      continue;
    }
    // 段落（连续非空行合并成一段）
    const buf = [t];
    i++;
    while (i < lines.length && lines[i].trim()
           && !/^#{1,6}\s/.test(lines[i].trim())
           && !/^[-*+]\s+/.test(lines[i].trim())
           && !/^\d+\.\s+/.test(lines[i].trim())
           && !lines[i].trim().startsWith('> ')
           && !lines[i].trim().startsWith('```')
           && !lines[i].trim().startsWith('|')) {
      buf.push(lines[i].trim());
      i++;
    }
    out.push(`<p>${mdInline(buf.join(' '))}</p>`);
  }
  return `<div class="md">${out.join('')}</div>`;
}

function empty(text) {
  return `<div class="empty">${esc(text)}</div>`;
}

// 项目/分工角色说人话，别把 owner/member 原样甩给人看。
function roleText(r) {
  return ({ owner: '负责人', manager: '管理', member: '成员', viewer: '只看' })[r] || r || '';
}

// 返回条：真的能跳，并记住从哪来。
// 原实现是 <button class="back" data-go="tasks">，但公共点击处理只读 href，
// 没有 href 就没有跳转分支——按钮点了没反应。从项目进任务还会被扔回任务列表，
// 丢掉了原来的项目/里程碑上下文。
/* ---------------------------------------------------------------- 项目日志弹窗
 *
 * 2026-11-30 Owner 定：日志是**按钮 + 弹窗**，不占项目页面。
 * 为什么不做成整页：日志是流水，越积越长；铺在项目页上，
 * 进度、里程碑、任务全被挤到下面。弹窗关掉，页面还是原来那一屏。
 *
 * 弹窗里两层：先看列表，点某一条看详情，再点「返回列表」回列表。
 * 点某一条**不发请求** —— 列表接口已经把整条数据给全了，就地展开即可。
 */

let projectLogSheet = null;
let projectLogOpener = null;
let projectLogData = { logs: [], total: 0, projectId: '', openId: '' };

function ensureProjectLogSheet() {
  if (projectLogSheet && document.body.contains(projectLogSheet)) return projectLogSheet;
  const dlg = document.createElement('dialog');
  dlg.className = 'sheet project-log-sheet';
  dlg.innerHTML = `
    <div class="sheet-head">
      <h2>项目日志</h2>
      <button class="sheet-close" type="button" aria-label="关闭">×</button>
    </div>
    <div class="sheet-body"></div>`;
  document.body.appendChild(dlg);
  dlg.querySelector('.sheet-close').onclick = () => dlg.close();
  // 点遮罩关闭：点在弹窗外的遮罩上（点在弹窗内不算）。
  dlg.addEventListener('click', (ev) => { if (ev.target === dlg && dlg.open) dlg.close(); });
  dlg.addEventListener('close', () => {
    document.body.classList.remove('sheet-open');
    // 焦点还给刚才那个按钮，别把人丢回页面开头。
    if (projectLogOpener && document.body.contains(projectLogOpener)) {
      try { projectLogOpener.focus(); } catch { /* 忽略 */ }
    }
    projectLogOpener = null;
    projectLogData = { logs: [], total: 0, projectId: '', openId: '' };
  });
  projectLogSheet = dlg;
  return dlg;
}

/** 画弹窗正文：列表或详情。 */
function paintProjectLogSheet() {
  const dlg = projectLogSheet;
  if (!dlg) return;
  const body = dlg.querySelector('.sheet-body');
  const { logs, total, openId } = projectLogData;
  body.innerHTML = projectLogSheetHtml(logs, total, openId);
  body.scrollTop = 0;

  // 点某一条 → 看详情（不重新取数）。
  body.querySelectorAll('[data-plog-open]').forEach((el) => {
    el.onclick = () => {
      projectLogData.openId = el.dataset.plogOpen;
      paintProjectLogSheet();
    };
  });
  // 返回列表。
  const back = body.querySelector('[data-plog-back]');
  if (back) {
    back.onclick = () => {
      projectLogData.openId = '';
      paintProjectLogSheet();
    };
  }
}

/** 打开项目日志弹窗。点开才去读日志 —— 页面加载时不为一堆日志多跑一趟接口。 */
async function openProjectLogSheet(projectId, openId) {
  const dlg = ensureProjectLogSheet();
  const body = dlg.querySelector('.sheet-body');
  if (!dlg.open) {
    dlg.showModal();
    document.body.classList.add('sheet-open');
  }
  if (!projectLogData.projectId || projectLogData.projectId !== projectId) {
    projectLogData = { logs: [], total: 0, projectId, openId: openId || '' };
    body.innerHTML = '<div class="small muted">读取中…</div>';
    try {
      const r = await api(`/v1/projects/${encodeURIComponent(projectId)}/logs?limit=200`);
      projectLogData.logs = r.logs || [];
      projectLogData.total = Number(r.total || projectLogData.logs.length || 0);
    } catch (e) {
      body.innerHTML = '<div class="note-line err">项目日志读取失败，这不代表没有日志。'
        + '<button class="retry" type="button" data-plog-reload>重试</button></div>';
      const r = body.querySelector('[data-plog-reload]');
      if (r) {
        r.onclick = () => {
          projectLogData.projectId = '';
          openProjectLogSheet(projectId, openId);
        };
      }
      return;
    }
  }
  if (openId) projectLogData.openId = openId;
  paintProjectLogSheet();
}

function backBar(target, label) {
  return `<button class="back" type="button" data-back="${esc(target)}">`
    + `${icon('back', 'ico')}<span>${esc(label)}</span></button>`;
}

// ---------------------------------------------------------------- 项目事实字段
//
// 项目类型、预计结束时间、创建时间都是**真实登记过的**事实，
// 不是界面临时编的说明。旧项目当年没登记 → 显示「未设置」，
// 不在这里替它回填一个看起来像真的日期。
const PROJECT_KIND_TEXT = {
  one_off: '一次性项目',
  recurring: '周期性项目',
};

function projectKindText(k) {
  return PROJECT_KIND_TEXT[k] || '未设置';
}

/** 预计结束时间。周期性项目没写日期 = 周期不限，如实说「不限」。 */
function projectEndText(p) {
  if (p.project_kind === 'recurring') {
    return p.expected_end_date ? String(p.expected_end_date).slice(0, 10) : '不限';
  }
  if (!p.expected_end_date) return '未设置';
  return String(p.expected_end_date).slice(0, 10);
}

/** 创建时间只到天：项目卡上要的是「什么时候起的」，不是精确到秒。 */
function projectCreatedText(p) {
  const raw = p.created_at ? String(p.created_at) : '';
  if (!raw) return '未记录';
  const d = new Date(raw);
  if (Number.isNaN(d.getTime())) return raw.slice(0, 10);
  return d.toLocaleDateString('zh-CN', { year: 'numeric', month: 'numeric', day: 'numeric' });
}

/** 项目卡与项目详情共用的三行事实。文案一致，避免两处说法不同。 */
/** 本项目当初套的模板（2026-12-03）。
 *
 *  为什么必须有这一行：模板只能停用、不能删，唯一理由就是「套用过它的项目
 *  还要能查出当初用的是哪一版」。而在此之前这个信息**任何页面都读不到**——
 *  模板一停用，「当初用的哪一版」就永远查不到了，那条规矩等于白守。
 *
 *  三条显示纪律：
 *    · 标题用**固化那一刻**的，不是模板现在的（这个项目当初套的就是那份）；
 *    · 模板**现在停了**也要显示，但必须标明「已停用」——否则人会以为还能照原样再用一次；
 *    · 没用模板的项目不显示这一行，不写「未使用模板」这种没信息的话。 */
function projectTemplateUsedHtml(p) {
  const u = p && p.template_used;
  if (!u) return '';
  const dead = u.status === 'disabled';
  const gone = u.status === 'unknown';
  const tagText = dead ? '已停用' : (gone ? '模板已不存在' : '在用');
  const cls = dead || gone ? 'tag cancelled' : 'tag accepted';
  const ver = u.version_seq ? ' · 第 ' + u.version_seq + ' 版' : '';
  const when = u.selected_at ? ' · ' + esc(fmtTime(u.selected_at)) + ' 起草时选的' : '';
  const who = u.selected_by_name ? '（' + esc(u.selected_by_name) + '）' : '';
  return `<div class="proj-tpl-used">
    <span class="ptu-k">本项目来自模板</span>
    <span class="ptu-title">${esc(u.title || '（模板标题未记录）')}${ver}</span>
    <span class="${cls}">${esc(tagText)}</span>
    ${dead ? '<span class="meta">这套模板现在已停用：直接影响是**新项目不能再套它**；本项目已生成的任务不受影响，照原样继续做。</span>' : ''}
    <span class="meta">${when}${who}</span>
  </div>`;
}

function projectFactsHtml(p) {
  // 实际结束时间：只有项目真的做完了才有（最后一个任务验收的时刻）。
  // 没做完就显示「预计结束」，让人知道这是期望不是事实。
  const actualEnd = p && p.actual_end_at;
  const endItem = actualEnd
    ? `<span class="pf-item">${icon('check')} 结束 ${esc(projectDateOnly(actualEnd))}</span>`
    : `<span class="pf-item">${icon('calendar')} 预计结束 ${esc(projectEndText(p))}</span>`;
  const n = Number((p && p.member_count) || 0);
  const memberItem = n
    ? `<span class="pf-item">${icon('users')} ${esc(projectMembersText(p))}</span>`
    : '';
  return `
    <span class="proj-facts">
      <span class="pf-item">${icon('clock')} 建于 ${esc(projectCreatedText(p))}</span>
      <span class="pf-item">${icon('layers')} ${esc(projectKindText(p.project_kind))}</span>
      ${endItem}
      ${memberItem}
    </span>`;
}

/** ISO/日期串 → M/D，给详情事实行用。 */
function projectDateOnly(v) {
  if (!v) return '';
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(v));
  return m ? (Number(m[2]) + '/' + Number(m[3])) : String(v);
}

/** 成员说人话：前三个名字 + 「等 N 人」。 */
function projectMembersText(p) {
  const n = Number((p && p.member_count) || 0);
  const names = String((p && p.member_names) || '').split('、').filter(Boolean);
  if (!n) return '';
  const shown = names.slice(0, 3).join('、');
  const rest = n - names.slice(0, 3).length;
  return rest > 0 ? (shown + ' 等 ' + n + ' 人') : (shown || (n + ' 人'));
}

// 记住"我刚才在哪"，返回时回到原处而不是一律回列表。
function rememberOrigin() {
  try { sessionStorage.setItem('cube:origin', location.hash); } catch { /* 忽略 */ }
}
function takeOrigin(fallback) {
  try {
    const o = sessionStorage.getItem('cube:origin');
    // 只接受列表/详情类路由；登录页、审核面板之类跳回去没意义。
    if (o && /^#\/(home|projects|tasks)(\/|$)/.test(o)) return o;
  } catch { /* 忽略 */ }
  return fallback;
}

// ---------------------------------------------------------------- 位置记忆
//
// 两件事必须分开，不能一律滚顶：
// ① 一级切页（首页↔项目↔任务↔我的）要落在**合理首屏**，不能继承上一页的滚动；
// ② 从详情返回列表要**回到原来的位置**，否则用户得重新找一遍刚才看的东西。
// 位置按路由记在 sessionStorage，刷新后返回也能回到原处。
const SCROLL_KEY = (h) => `cube:scroll:${h}`;

function saveScrollFor(hash) {
  try { sessionStorage.setItem(SCROLL_KEY(hash), String(window.scrollY || 0)); } catch { /* 忽略 */ }
}
function takeScrollFor(hash) {
  try {
    const v = sessionStorage.getItem(SCROLL_KEY(hash));
    if (v == null) return null;
    // 读走即弃：这次回原位用掉这份记录，下次离开时再存一次新的。
    sessionStorage.removeItem(SCROLL_KEY(hash));
    return Number(v) || 0;
  } catch { return null; }
}
function scrollToTopNow() {
  try { window.scrollTo(0, 0); } catch { /* 忽略 */ }
}

// 滚动有两种意图，不能混成一件事：
// 「top」    = 一级切页进新页面 → 落在一级页面的合理首屏，不能继承上一页的滚动；
// 「restore」= 从详情退回列表 → 回到刚才那一屏，不能一律滚顶。
let scrollIntent = null;
function setScrollIntent(kind) { scrollIntent = kind; }
function applyScroll() {
  const intent = scrollIntent;
  scrollIntent = null;
  // 首页「待我确认」跨页跳「我的」：renderMe 已排好定位任务时，
  // 通用滚动回顶会盖掉它 → 这里不滚顶，让定位生效。
  if (kpPendingLocate) return;
  if (intent === 'restore') {
    const y = takeScrollFor(location.hash);
    if (y != null) { try { window.scrollTo(0, y); } catch { /* 忽略 */ } return; }
  }
  scrollToTopNow();
}

// ---------------------------------------------------------------- 导航竞态闸门
//
// 切页时，旧页面的异步渲染可能**晚于**新页面完成，把新页面盖回旧页面。
// 实测：页面刚加载完约 1 秒内进「公司配置」，正文却还是首页内容；
// 之后导航正常（因为那时没有并发的旧渲染了）。
//
// 修法是**导航序号**：每次 route() 领一个递增号；
// 异步渲染回来时，只有号还是最新的那个才允许碰 DOM。
//
// 关键：闸门必须落在**实际提交处**——DOM 写入、错误提示、滚动落位。
// 只在 await 之后检查没有用：那时旧渲染已经把 DOM 写坏了。
let navSeq = 0;

/** 这次导航是否仍然有效（没有更新的导航顶上来）。 */
function navCurrent(tok) { return tok === navSeq; }

/** 唯一的 DOM 提交闸门：过期渲染**什么都不做**（不写 DOM、不改 className）。 */
function commitView(tok, html, cls) {
  if (tok !== navSeq) return false;
  if (cls != null) view.className = cls;
  // 旧正文里的原件预览地址随旧区域一起回收（不无界持有 blob URL）。
  releaseEvidenceIn(view);
  view.innerHTML = html;
  return true;
}

/** 只归位 className 的闸门（切页开头用，不写正文）。 */
function commitViewClass(tok, cls) {
  if (tok !== navSeq) return false;
  view.className = cls;
  return true;
}

/** 页面加载骨架（2026-11-27 加）。
 *
 *  为什么要有：之前好几个页面是「等接口回来才画页面」——
 *  点了导航，屏幕上还是旧页面，几百毫秒后才整体换掉，
 *  看起来像"卡住了"。通常做法是先切过去、再填内容。
 *
 *  做法：切页瞬间先画标题栏 + 几行灰条占位，数据回来再填真内容。
 *  这样人立刻看到"页面变了"，感知等待从"卡顿"变成"正在加载"。
 *
 *  参数 title 给标题栏用（与目标页面文字一致，不是"加载中"）；
 *  rows 是占位行数，按各页大致内容量给，不追求精确。 */
function skeleton(title, rows) {
  const n = rows || 4;
  const bars = Array.from({ length: n }, (_, i) => {
    // 宽度交错，看起来像真内容的排布，不是整齐的色块
    const w = [92, 78, 86, 64, 88][i % 5];
    return `<div class="skel-bar" style="width:${w}%"></div>`;
  }).join('');
  return `
    <div class="page-head"><h1>${esc(title)}</h1></div>
    <div class="skel-card" aria-busy="true" aria-live="polite">
      <span class="sr-only">正在读取</span>
      ${bars}
    </div>`;
}

// 详情页路由：用来判断这次是不是「从详情里退出来」。
const DETAIL_HASH_RE = /^#\/(tasks|projects|employees)\/[^/]+/;
const isDetailHash = (h) => DETAIL_HASH_RE.test(String(h || ''));
function hashFromUrl(u) {
  try { return new URL(u, location.href).hash; } catch { return ''; }
}

// ---------------------------------------------------------------- 局部失败
//
// 可选模块读失败时，不能把整页换成「读取失败」——首页的知识候选挂了，
// 项目和任务本来还是能看的。局部提示 + 对应重试，其余部分照常。
function moduleFail(text, retryKey) {
  return `<div class="note-line err">${esc(text)}` +
    (retryKey ? ` <button class="retry" data-retry="${esc(retryKey)}">重试</button>` : '') +
    `</div>`;
}

// 责任口径：能看 ≠ 轮到我做。界面按这三态说话，不要把别人的活说成我的。
const RELATION_TEXT = {
  responsible: '我执行',
  reviewer: '我审核',
  submitter: '我提交，等人审',
  // 下面两个是服务端 my_relation 的枚举，原来漏了 → 全被兜底成「仅可见」，
  // 点名给我的执行人自己都看不出「这条是给我的」。
  named_executor: '任务点名给我',
  observer: '仅可见',
  visible: '仅可见',
};
const RELATION_CLASS = {
  responsible: 'responsible',
  reviewer: 'reviewer',
  submitter: 'submitter',
  visible: 'visible',
};

// 内部枚举说人话。「权限」栏不该显示 credential_issuer 这种实现术语。
const ACCESS_ROLE_TEXT = {
  credential_issuer: '可签发工具连接',
  project_publisher: '可发布项目',
  knowledge_confirmer: '可确认知识',
  manager: '可管理',
  member: '公司成员',
};
const accessRoleText = (r) => ACCESS_ROLE_TEXT[r] || r || '';

// 工具连接状态说人话（本人连接清单用；初始化页另有一套汇总口径）。
const SELF_CONN_STATUS_TEXT = {
  verified: '已验证',
  issued_unverified: '已签发，未验证',
  revoked: '已撤销',
  expired: '已过期',
  // 员工详情里的连接状态用 active（还有效）。原来前端不认识这个值，
  // 直接把英文 active 原样显示在中文界面上。
  active: '有效',
};
const selfConnStatusText = (s) => SELF_CONN_STATUS_TEXT[s] || s || '';

// 一把连接**现在还算不算数**：有效 / 已验证 / 已签发未验证都算；
// 已过期、已撤销是历史，只能折叠起来看，不能算当前连接。
//
// 「员工详情」和「我的连接」用**同一个**判定。
// 原来两边各写各的：员工详情那套只认 verified / issued_unverified，
// 而员工详情接口返回的是 active（还有效）——于是所有有效连接都被当成
// 「不是当前连接」，历史跟当前混在一起、也没法折叠。
const isLiveConn = (c) => !!c && (
  c.status === 'active' || c.status === 'verified' || c.status === 'issued_unverified');

// 连接条目的视觉分级：当前有效 / 历史。
const connTagClass = (c) => {
  if (c.status === 'verified' || c.status === 'active') return 'accepted';
  if (c.status === 'issued_unverified') return 'in_progress';
  if (c.status === 'expired') return 'cancelled';
  return 'blocked';
};

// 连接按**有效期先后**排，不按服务端返回顺序：
// 有效连接里先到期的排前面；没有到期时间（一直有效）排最后；
// 已过期、已撤销是历史，统一沉到最后。
// 原来按返回顺序排，管理员看不出哪把快到期了。
function sortConnections(list) {
  const rank = (c) => {
    if (c.status === 'revoked') return 2;
    if (c.status === 'expired') return 1;
    return 0;
  };
  const expMs = (c) => {
    const t = c.expires_at ? Date.parse(c.expires_at) : NaN;
    return Number.isNaN(t) ? null : t;
  };
  return [...(list || [])].sort((a, b) => {
    const ra = rank(a), rb = rank(b);
    if (ra !== rb) return ra - rb;
    const ea = expMs(a), eb = expMs(b);
    if (ea === null && eb === null) return 0;
    if (ea === null) return 1;   // 一直有效的排在有到期时间的后面
    if (eb === null) return -1;
    return ea - eb;
  });
}

/** 员工详情里「AI 工具连接」那一区的连接列表。
 *
 *  UX16：与「我的连接」区**同一套**表达与折叠。
 *  - 有效的连接排在前面，逐条列出；
 *  - 已过期 / 已撤销是**历史**，默认折叠成一条计数，点开才展开；
 *  - 原记录一条不删（折叠只是不占版面）。
 *  原来这里是「按到期日排序后全部平铺」：沉底不等于折叠，
 *  一把撤销过的旧连接照样占着一整块，管理员分不清当前用的是哪几把。
 */
function connListHtml(emp, actorId) {
  const conns = (emp && emp.connections) || [];
  if (!conns.length) return '<div class="meta">还没有签发过连接。</div>';
  const list = sortConnections(conns);
  const live = list.filter(isLiveConn);
  const history = list.filter((c) => !isLiveConn(c));
  const owner = esc(actorId || (emp.actor_id || ''));
  // 一行结构（2026-11-27 改）：左边名称与状态，中间编号与读取次数，
  // 右边撤销按钮**固定贴右**。原来撤销按钮跟在内容下面换行，
  // 每张卡高矮不一、按钮位置也不齐。
  const one = (c) => `
      <li class="conn-row">
        <div class="conn-main">
          <div class="conn-name">${esc(c.connection_name || '未命名连接')}
            <span class="tag ${connTagClass(c)}">${esc(selfConnStatusText(c.status))}</span>
            ${c.expires_at ? `<span class="conn-exp">到期 ${esc(String(c.expires_at).slice(0, 10))}</span>` : ''}</div>
          <div class="meta conn-meta">
            <span class="conn-id">编号 <code>${esc(c.credential_id)}</code></span>
            ${c.last_used_at ? `<span class="conn-used">读取 ${esc(fmtTime(c.last_used_at))}</span>` : ''}
          </div>
        </div>
        ${isLiveConn(c)
          ? `<button class="btn-ghost conn-revoke" type="button" data-conn-revoke="${esc(c.credential_id)}"
               data-conn-owner="${owner}">撤销</button>` : ''}
      </li>`;
  return `
    <div class="meta">当前有效 ${live.length} 条${history.length ? `；历史 ${history.length} 条（已过期或已撤销）` : ''}。</div>
    ${live.length ? `<ul class="list">${live.map(one).join('')}</ul>`
      : '<div class="meta" style="margin-top:6px">当前没有有效连接。</div>'}
    ${history.length ? `<details class="fold" style="margin-top:8px">
      <summary>历史连接（${history.length} 条，已过期或已撤销）</summary>
      <div class="fold-body"><ul class="list">${history.map(one).join('')}</ul></div>
    </details>` : ''}`;
}

/**
 * 绑定「撤销这把连接」。签发后连接列表会就地重画，重画完要再绑一次。
 */
function bindConnRevoke(scope, setMsg) {
  scope.querySelectorAll('[data-conn-revoke]').forEach((b) => {
    b.onclick = async () => {
      b.disabled = true;
      const owner = b.dataset.connOwner;
      try {
        await apiSend('POST',
          `/v1/employees/${owner}/connections/${b.dataset.connRevoke}/revoke`);
        banner('已撤销这把连接；本人网页登录和其他连接不受影响。', 'ok');
        if (setMsg) setMsg('conn', '<span class="ok-text">已撤销这把连接；本人网页登录和其他连接不受影响。</span>');
        await loadEmployees();
        // 撤销后这一区的列表要**就地重画**：原来只刷新了员工名单，
        // 详情页里的连接清单还是撤销前的样子（状态写着「有效」，实际已经撤销）。
        const fresh = (state.employees || []).find((x) => x.actor_id === owner);
        if (fresh) {
          scope.innerHTML = connListHtml(fresh, owner);
          bindConnRevoke(scope, setMsg);
        }
      } catch (e) {
        const msg = (e && e.message) || '撤销失败';
        if (setMsg) setMsg('conn', `<span class="err-text">撤销失败：${esc(msg)}</span>`);
        banner(msg, 'err');
        b.disabled = false;
      }
    };
  });
}

// ---------------------------------------------------------------- 首页

// ============================================================ 首页看板
//
// 布局按 Owner 选定稿：左 2/3 是重点阅读区（当前重点项目 + 里程碑阶梯轨迹），
// 右 1/3 是待关注与最新动态，下方是其他项目。
//
// 数据纪律：全部来自真实授权接口。产品在合同里没有「重点项目」这个字段，
// 就沿既有排序取第一个有任务的项目；不新造置顶/优先级平台。
// 项目说明用该里程碑第一条任务的真实目标，不编、不写教学文字。

const ACTIVITY_ICON = { doc: '文', task: '事', chat: '问' };

// 动态栏只显示时刻。日期在别的位置已经出现过，不必重复。
function fmtClock(iso) {
  if (!iso) return '';
  try {
    const d = new Date(iso);
    const hm = d.toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' });
    // 只给 HH:MM 会把昨天的动态看成今天的。跨日就带日期。
    const today = new Date();
    const sameDay = d.getFullYear() === today.getFullYear()
      && d.getMonth() === today.getMonth()
      && d.getDate() === today.getDate();
    if (sameDay) return hm;
    const yd = new Date(today.getTime() - 86400000);
    const isYesterday = d.getFullYear() === yd.getFullYear()
      && d.getMonth() === yd.getMonth()
      && d.getDate() === yd.getDate();
    if (isYesterday) return '昨天 ' + hm;
    return d.toLocaleDateString('zh-CN', { month: 'numeric', day: 'numeric' }) + ' ' + hm;
  } catch {
    return '';
  }
}

function projectStatusOf(p) {
  if (!p) return { label: '暂无项目', cls: 'idle' };
  if ((p.blocked || 0) > 0) return { label: '有受阻', cls: 'idle' };
  if ((p.pending_review || 0) > 0) return { label: '待审核', cls: '' };
  if ((p.in_progress || 0) > 0) return { label: '进行中', cls: '' };
  if ((p.total || 0) > 0 && p.accepted === p.total) return { label: '已完成', cls: 'idle' };
  return { label: '待启动', cls: 'idle' };
}

function milestoneState(m) {
  const total = m.total || 0;
  if (total > 0 && (m.accepted || 0) === total) return 'done';
  if ((m.in_progress || 0) > 0 || (m.pending_review || 0) > 0) return 'now';
  return 'todo';
}

const MILESTONE_STATE_TEXT = { done: '已完成', now: '进行中', todo: '待开始' };

/** 里程碑里的第一条真实目标，用来给这一段一句说明。读不到就留空。 */
async function milestoneTasksOf(projectId, milestoneId) {
  try {
    const t = await api(`/v1/projects/${encodeURIComponent(projectId)}/milestones/${encodeURIComponent(milestoneId)}`);
    return t.tasks || [];
  } catch {
    return [];
  }
}

async function projectMilestonesWithTasks(projectId) {
  try {
    const st = await api(`/v1/projects/${encodeURIComponent(projectId)}`);
    const ms = st.milestones || [];
    for (const m of ms) {
      m._tasks = await milestoneTasksOf(projectId, m.milestone_id);
    }
    return ms;
  } catch {
    return [];
  }
}

function projectOneLiner(projectId, milestones) {
  // 项目本身没有描述字段。用第一个里程碑里第一条任务的真实目标顶一句，
  // 取不到就留空——宁可空着，也不编一段说明。
  for (const m of milestones) {
    const obj = (m._tasks || []).map((t) => t.objective).filter(Boolean)[0];
    if (obj) return obj;
  }
  return '';
}

/* ============================================================
   我的工作：按**本人真实工作关系**组织，不按角色三选一切换。
   一个人兼任总控+执行+评审时，这里是**一份**合并后的清单，
   每件事标清楚「要执行 / 要审核 / 要确认 / 等别人审」，不重复、不丢。
   数据全部来自 /v1/my/worklist 与 /v1/knowledge/candidates，
   前端只组织，不另造一份事实。

   计数口径：**一份**。首页「待关注」的数字与「我的工作」的数字来自
   同一份 buckets，绝不用「成果待审」那一项冒充全部待办。
   ============================================================ */
function myWorkBuckets(worklist, pendingKnowledge) {
  const wl = worklist || {};

  // 任务类条目：链接到任务详情。
  const taskItem = (t, tag) => ({
    kind: 'task',
    page: 'task',
    title: t.title || t.objective || '未命名任务',
    tag,
    href: t.task_id ? `#/tasks/${t.task_id}` : '#/tasks',
    project_id: t.project_id || null,
    open: null,
  });

  // 草案/变更类条目：**按对象类型开详情**，不能拼成任务链接。
  // 原来 source_id 被拼成 `#/tasks/{source_id}`，点进去只会 404。
  const objItem = (t, kind, mode, tag) => ({
    kind,
    page: 'project',
    title: t.project_name
      ? (kind === 'task_change' ? `${t.project_name} 的要求变更` : t.project_name)
      : (kind === 'task_change' ? '未填写项目名的要求变更' : '未填写项目名的计划草案'),
    tag,
    href: '#/projects',
    project_id: t.project_id || null,
    open: { kind, id: t.source_id, mode },
  });

  const todo = [];
  for (const t of (wl.in_progress || [])) { const it = taskItem(t, '在办'); it.group = 'doing'; todo.push(it); }
  for (const t of (wl.returned || [])) { const it = taskItem(t, '要返工'); it.group = 'doing'; todo.push(it); }
  for (const t of (wl.claimable || [])) { const it = taskItem(t, '可领取'); it.group = 'claimable'; todo.push(it); }
  // 「等待他人」桶：暂不能领取、我派出去还没交、我起草还在等审的都进这里。
  const track = [];
  // 暂不能领取：不进「待我处理」，放进「等待其他/前置」，直接写清在等什么、谁能解除。
  for (const t of (wl.blocked || [])) {
    const b = t.claim_blocker || {};
    const it = taskItem(t, b.code === 'TASK_DEPENDENCY_UNMET' ? '等前置' : '待满足条件');
    const waits = (b.blocking_tasks || []).map((x) => x.title).filter(Boolean);
    it.wait_for = waits.length ? waits.join('、') : ((b.unblock && b.unblock.who) || '任务负责人/管理员');
    it.wait_desc = b.reason || t.blocked_reason || '当前还不能领取';
    track.push(it);
  }
  // 「已审待发布」（P1-2）：独立审核已过、两道门禁也走完了，就差授权方按发布。
  // 这是**我要动手**的事，不是「等别人」，所以进待办桶，不进等待桶。
  for (const t of (wl.drafts_ready_to_publish || [])) {
    const it = objItem(t, 'project_draft', 'publish', '待发布'); it.group = 'decide'; todo.push(it);
  }

  // 评审承接：待领取的评审进「待我决定」，领取后由本人作结；已作结历史不占用首页。
  const reviewState = (t) => ({
    state: t.review_state || '', stateLabel: t.review_state_label || '待领取',
    canClaim: !!t.can_claim, claimedByMe: !!t.claimed_by_me,
    claimedByName: t.claimed_by_name || '', version: t.current_version || t.version || 1,
  });
  const review = [];
  for (const t of (wl.review_pending || [])) {
    const it = taskItem(t, '待审成果'); it.group = 'decide';
    it.review = Object.assign({ type: 'submission', id: t.submission_id }, reviewState(t));
    review.push(it);
  }
  for (const t of (wl.plan_reviews_pending || [])) {
    const it = objItem(t, 'project_draft', 'review', '待审计划'); it.group = 'decide';
    it.review = Object.assign({ type: 'project_draft', id: t.source_id }, reviewState(t));
    review.push(it);
  }
  for (const t of (wl.change_reviews_pending || [])) {
    const it = objItem(t, 'task_change', 'review', '待审变更'); it.group = 'decide';
    it.review = Object.assign({ type: 'task_change', id: t.source_id }, reviewState(t));
    review.push(it);
  }

  // 我起草的，还在等别人审：只跟踪，不是「我要审的东西」。
  // 我派出去、还没交回来的活（审核人视角，2026-11-27 服务端新增 awaiting_submit 组）。
  //
  // **为什么原来没有**：待审只算「已经交上来的成果等我审」。
  // 执行方领了活一直不交，审核人完全看不到 —— 首页「等待他人」说 0 项，
  // 实际有几件正卡在别人手里。**那是在说假话。**
  // 这一组进「等待他人」桶，不进「待我处理」桶：它不是我要动手的事。
  for (const t of (wl.awaiting_submit || [])) {
    const it = taskItem(t, t.overdue ? '超时未交' : '等提交');
    it.wait_for = t.executor_name || '执行人';
    it.wait_desc = t.overdue
      ? `等 ${it.wait_for} 交，已超时 ${t.waited_days || 0} 天`
      : `等 ${it.wait_for} 交`;
    track.push(it);
  }
  // 等待项要显示**实际在等谁**，否则又是一句没有指向的「等你处理」。
  for (const t of (wl.my_plans_waiting_review || [])) {
    const it = objItem(t, 'project_draft', 'track', '等待审核');
    it.wait_for = actorLabel(t.reviewer_actor_id);
    track.push(it);
  }
  for (const t of (wl.my_changes_waiting_review || [])) {
    const it = objItem(t, 'task_change', 'track', '等待审核');
    it.wait_for = actorLabel(t.reviewer_actor_id);
    track.push(it);
  }

  // 等我授权：计划/变更的两道门禁里，「立项授权 + 分工确认」那一道在我手上。
  // 这是**我要动手**的事，归项目页的「计划与审核」处理，不该漏在计数外。
  // 授权方只处理独立评审已通过的草案；仍在等评审的不是负责人的决定项。
  const planAuth = [];
  for (const t of (wl.my_plans_waiting_authorization || [])) {
    if (!t.already_accepted) continue;
    const it = objItem(t, 'project_draft', 'authorize', '等我授权'); it.group = 'decide'; planAuth.push(it);
  }
  for (const t of (wl.my_changes_waiting_authorization || [])) {
    const it = objItem(t, 'task_change', 'authorize', '等我授权'); it.group = 'decide'; planAuth.push(it);
  }

  const decide = [];
  for (const k of (pendingKnowledge || [])) {
    // 与后端 list_pending / confirm_candidate 同源：自己（或同一代理链）提的
    // 候选不能自确认，不该算进「待我确认」的行动数。卡片仍会列出它并写明原因。
    if (k.can_confirm === false) continue;
    decide.push({
      kind: 'knowledge',
      page: 'knowledge',
      title: k.title || '一条经验候选',
      tag: '待确认',
      href: '#/knowledge?scope=pending',
      project_id: null,
      open: null,
      kp_jump: true,
      group: 'decide',
      candidate_version_id: k.version_id || '',
    });
  }

  // 去重：同一个任务可能同时出现在多组（兼任时确实是同一件事）。
  const seen = new Set();
  const dedup = (arr) => arr.filter((x) => {
    // 同一草案可能既是「待我审核」又是「等我授权」——动作不同，必须算两条。
    // 去重键带 open.kind/mode/id；只按 kind|href|title 会合并成一条漏算。
    const o = x.open ? (x.open.kind + '|' + x.open.mode + '|' + x.open.id) : '';
    const k = x.kind + '|' + x.href + '|' + x.title + '|' + o;
    if (seen.has(k)) return false;
    seen.add(k);
    return true;
  });
  return {
    todo: dedup(todo),
    review: dedup(review),
    track: dedup(track),
    decide: dedup(decide),
    planAuth: dedup(planAuth),
  };
}

/** **待我处理**的条数：真正要我自己动手的。
 *  「等待他人处理」（我起草的、正在等别人审的）**不进这个数**——
 *  它是跟踪项，不是行动项。混在一起会让人以为有活要干却找不到。
 *  首页「待关注」与「我的」的「N 项待你处理」都用这一个口径。 */
function todoTotal(buckets, pendingQuestions) {
  if (!buckets) return 0;
  // 与「我的」三个磁贴同口径：todo + review + decide + planAuth + 待答复。
  // 上一轮只算前三组，首页徽标比磁贴合计少「等我授权」和「待答复」。
  return (buckets.todo || []).length + (buckets.review || []).length
    + (buckets.decide || []).length + (buckets.planAuth || []).length
    + (pendingQuestions || []).length;
}

/** 按**归属页**分桶计数：数字必须和点进去能做的事一致。
 *  计划/变更审核与授权 → 项目页；任务执行、成果审核、待答复 → 任务页；
 *  知识候选 → 「我的」知识区。合并成一个数再跳任务页就是骗人。 */
function countsByPage(buckets, pendingQuestions, queueMine, queueAuth) {
  const b = buckets || {};
  const all = [].concat(b.todo || [], b.review || [], b.decide || [], b.planAuth || []);
  // 计划与审核用**队列同源**的数：那里显示几项，这里就显示几项，
  // 不能用另一份接口的数（两边口径不一致就会虚高或漏计）。
  const publishReady = (b.todo || []).filter((x) => x.tag === '待发布').length;
  const project = (queueMine || 0) + (queueAuth || 0) + publishReady;
  const knowledge = all.filter((x) => x.page === 'knowledge').length;
  const task = all.filter((x) => x.page === 'task').length + (pendingQuestions || []).length;
  return { project, task, knowledge };
}

/** **等待他人处理**的条数：只跟踪，不是行动项。 */
function trackTotal(buckets) {
  if (!buckets) return 0;
  return (buckets.track || []).length;
}

/** 待关注清单：直接由 buckets 生成，和「我的工作」同源、同数。 */
function attnList(buckets, pendingQuestions) {
  const out = [];
  const push = (i, desc) => out.push({
    title: i.title,
    desc,
    tag: i.tag,
    href: i.href,
    open: i.open,
    group: i.group || '',
    review: i.review || null,
    candidate_version_id: i.candidate_version_id || '',
    project_id: i.project_id || null,
    // 2026-11-15 生产实测缺陷：原来漏了 kp_jump，首页「待我确认」被渲染成
    // 普通 data-go="#/me"，点进去只到「我的」页顶部、不展开候选卡片。
    kp_jump: i.kp_jump,
  });
  for (const i of (buckets?.review || [])) {
    push(i, i.kind === 'task' ? '待审核' : '指定你审核');
  }
  for (const i of (buckets?.todo || [])) {
    const desc = i.tag === '要返工' ? '待返工'
      : (i.tag === '可领取' ? '可领取'
        : (i.tag === '待发布' ? '待发布' : '执行中'));
    push(i, desc);
  }
  // 等我授权：用**队列同源**的原始条数（reviewQueueItems 不去重），
  // 与徽标和「我的」磁贴逐项一致；不能用去重后的 buckets.planAuth。
  for (const x of (buckets?.planAuth || [])) {
    push(x, '等我授权');
  }
  for (const i of (buckets?.decide || [])) push(i, '待确认');
  // 待答复和授权同理：它算进「我的」任务磁贴，就得能在首页清单里找到。
  for (const q of (pendingQuestions || [])) {
    out.push({
      // 标题用**任务名**，不是整段提问正文 —— 提问正文可以很长，
      // 放进清单会把版式撑爆，点阵旁那行也读不出是什么事。
      title: q.task_title || q.title || '一条待答复提问',
      desc: q.asked_by_name ? ('等 ' + q.asked_by_name + ' 的提问，等我答') : '待答复',
      tag: '待答复',
      // 直接跳到那条任务。原来写死 '#/tasks'，点了只到任务列表，
      // 还得自己找是哪一条 —— 首页点阵上尤其说不清。
      href: q.task_id ? ('#/tasks/' + q.task_id) : '#/tasks',
      open: null,
      kp_jump: false,
      task_id: q.task_id || null,
      group: 'decide',
    });
  }
  // 等待他人处理的**不进待关注**（那是行动清单），它在「等待他人处理」那一栏里。
  return out;
}

/* ============================================================
   首页驾驶舱 cockpit（2026-11-27 按 UI 替换交接包迁移）

   交接包明确口径：
   - 待我处理 = 审核、退回反馈、答复、授权、发布、应用变更、经验确认。
     **普通在办与 AI 工具领取的活不算**（那些留在任务页）。
   - 等待他人 = 跟踪，显示在等谁。
   - 待我处理清单最多 4 条，点数字展开全部。
   数据源沿用现役 5 个接口，不新增接口。深/浅色由 ui.theme 决定。
   ============================================================ */
const homeGroupTitles = { pending: '待我处理', waiting: '等待他人', projects: '进行中项目' };
let homeSnapshot = null;
let homeListDialog = null;
let homeListKind = null;
let homeListOrigin = null;
let homeTaskOrigin = null;
let homeTaskEntry = null;
let homeMutationPending = false;

function homeKey(item) {
  return item.questionId ? 'question:' + item.questionId
    : item.open ? item.open.kind + ':' + item.open.id
    : item.kp_jump ? 'knowledge:' + (item.candidate_version_id || '')
    : item.href || item.title;
}

function homeDedup(items) {
  return [...new Map(items.map((i) => [homeKey(i), i])).values()];
}

function homePriority(item) {
  if (item.tag === '待审成果') return 0;
  if (item.tag === '要返工') return 1;
  if (item.tag === '待确认') return 2;
  if (item.tag === '待答复') return 2.5;
  if (['待审计划', '待审变更', '待立项确认', '待确认分工', '待应用变更', '待发布', '等我授权'].includes(item.tag)) return 3;
  return 4;
}
const HOME_GROUP_RANK = { decide: 0, claimable: 1, doing: 2 };

/** 一行：标题 + 「项目名 · 状态」副行 + 右侧动作。
 *  跳转分三种：草案/变更开审核面板、任务开详情弹窗、知识跳候选。
 *  每种都带 data-home-* 供全局点击处理器识别。 */
function homeRow(item) {
  let action = '', attrs = '';
  const rw = item.review;
  // 后端 can_claim 还表示“有资格”；已由本人领取（reviewing + claimedByMe）不再显示领取按钮。
  const canClaimReview = !!(rw && rw.canClaim && !rw.claimedByMe && rw.state !== 'reviewing');
  if (canClaimReview) {
    // 评审要先领取再作结：首页这一步做「领取」，领取后在待办里继续评审。
    attrs = `data-home-claim-review="${esc(rw.type + '|' + rw.id + '|' + rw.version)}"`;
    action = '领取评审';
  } else if (item.open) {
    const { kind, id, mode } = item.open;
    attrs = `data-q-open="${esc(id)}" data-q-kind="${esc(kind)}" data-q-mode="${esc(mode)}"`;
    action = mode === 'review' ? (rw && rw.state === 'reviewing' ? '继续评审 ›' : '查看审核 ›') : mode === 'authorize' ? '查看授权 ›'
      : mode === 'publish' ? '查看待发布 ›' : '查看进度 ›';
  } else if (item.kp_jump) {
    attrs = `data-home-knowledge="${esc(item.candidate_version_id || '')}"`;
    action = '查看经验 ›';
  } else if (item.href && item.href.startsWith('#/tasks/')) {
    attrs = `data-home-task="${esc(item.href.slice(8))}"`;
    attrs += ` data-home-focus="${item.tag === '待审成果' ? 'review' : item.tag === '要返工' ? 'feedback' : item.questionId ? 'question' : 'task'}"`;
    if (item.questionId) attrs += ` data-home-question="${esc(item.questionId)}"`;
    action = (item.tag === '待审成果' || item.tag === '待审计划') ? (rw && rw.state === 'reviewing' ? '继续评审 ›' : '查看成果 ›')
      : item.tag === '要返工' ? '查看反馈 ›'
      : item.tag === '可领取' ? '查看任务 ›'
      : item.questionId ? '查看提问 ›' : '查看任务 ›';
  } else {
    attrs = `data-go="${esc(item.href || '#/projects')}"`;
    action = '查看项目 ›';
  }
  let meta = item.statusLabel || item.desc || item.tag || '';
  if (rw) meta = canClaimReview ? '待领取评审' : (rw.state === 'reviewing' ? (rw.claimedByMe ? '你已领取 · 评审中' : '评审中') : rw.stateLabel || meta);
  else if (item.tag === '可领取') meta = '可领取';
  else if (item.tag === '在办') meta = '执行中';
  else if (item.tag === '要返工') meta = '待返工';
  else if (item.tag === '待审成果') meta = '待审核';
  else if (item.tag === '等我授权') meta = '评审已通过 · 等你确认';
  else if (item.tag === '待确认') meta = '待确认';
  if (item.wait_for) meta = '等 ' + item.wait_for + ' 审核';
  const label = [item.projectName, meta].filter(Boolean).join(' · ');
  return `<button type="button" class="cockpit-row" data-home-item="${esc(homeKey(item))}" ${attrs}>`
    + `<span class="cockpit-row-text"><strong>${esc(item.title)}</strong>`
    + (label ? `<small>${esc(label)}</small>` : '') + '</span>'
    + `<span class="cockpit-row-action${canClaimReview ? ' is-claim' : ''}">${action}</span></button>`;
}

function homeContent(kind, paging) {
  const snapshot = homeSnapshot || { pending: [], waiting: [], projects: [], errors: {} };
  const list = snapshot[kind] || [];
  const visible = paging ? list : list.slice(0, 4);
  const rows = visible.map(homeRow).join('');
  const empty = { pending: '暂无待处理事项。', waiting: '暂无等待他人的事项。', projects: '暂无进行中项目。' };
  const error = snapshot.errors && snapshot.errors[kind]
    ? '<div class="cockpit-empty has-error" role="status">部分数据读取失败。'
      + '<button type="button" class="btn-link" data-home-retry>重试</button></div>' : '';
  let body = '';
  if (rows && kind === 'pending') {
    // 按职责与下一步分组：待我决定 / 可领取 / 我的执行；组内按紧急程度排序。
    const defs = [
      { key: 'decide', label: '待我决定' },
      { key: 'claimable', label: '可领取' },
      { key: 'doing', label: '我的执行' },
    ];
    body = defs.map((d) => {
      const items = visible.filter((i) => (i.group || 'decide') === d.key);
      if (!items.length) return '';
      return '<section class="home-subgroup" data-home-subgroup="' + d.key + '">'
        + '<div class="home-subgroup-head">' + d.label + '<span>' + items.length + ' 项</span></div>'
        + items.map(homeRow).join('') + '</section>';
    }).join('');
  } else if (rows) {
    body = rows;
  }
  return error + body + (!body && !error ? '<div class="cockpit-empty">' + empty[kind] + '</div>' : '');
}

/** 顶部驾驶舱：两条轨道（待我处理/等待他人）+ 进行中项目。
 *  轨道长度按两者最大值归一化；读取失败显示「—」而不是 0（不说假话）。 */
function homeMetrics(snapshot) {
  // UI V1.2 整改：首页只显示真实数量、中文标签与可点击清单入口。
  // 旧版把「待我处理/等待他人」互相按最大值归一化画成横线比例，容易被误认成进度；
  // 这里彻底移除比例轨道，不计算比例，也不新增任何统计口径。
  const stat = (key, unit, extraCls) => {
    const missing = !!(snapshot.errors && snapshot.errors[key]);
    const total = (snapshot[key] || []).length;
    const label = homeGroupTitles[key];
    const value = missing ? '—' : String(total);
    const aria = missing ? (label + '：读取失败，点击查看清单')
      : (label + '：' + value + ' ' + unit + '，点击查看清单');
    return `<button type="button" class="home-stat${extraCls ? ' ' + extraCls : ''}" data-home-group="${key}" aria-label="${aria}">`
      + `<span class="home-stat-label">${label}</span>`
      + `<span class="home-stat-count"><strong class="home-stat-number">${value}</strong>`
      + `<span class="home-stat-unit">${unit}</span><span class="home-stat-arrow" aria-hidden="true">›</span></span></button>`;
  };
  return '<section class="home-summary" aria-label="工作概况">'
    + stat('pending', '项', 'is-pending')
    + stat('waiting', '项', 'is-waiting')
    + stat('projects', '个', 'is-projects')
    + '</section>';
}

/** 点顶栏数字/「全部 N 项」→ 弹窗显示全部清单。
 *  关窗后把焦点还给原来的入口（不丢上下文）。 */
/** 建一个带类名的元素并塞入 HTML（原型 element() 的等价实现）。 */
function element(tag, cls, html) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (html != null) el.innerHTML = html;
  return el;
}

function showHomeList(kind, origin) {
  if (!homeListDialog) {
    homeListDialog = element('dialog', 'home-list-sheet',
      '<div class="sheet-head"><div class="sl-head-main"><h2 id="home-list-title"></h2>'
      + '<p class="cockpit-list-count"></p></div>'
      + '<button class="sheet-close" type="button" aria-label="关闭" data-home-close>×</button></div>'
      + '<div class="sheet-body cockpit-list-scroll"></div>');
    homeListDialog.id = 'home-list-sheet';
    homeListDialog.setAttribute('aria-labelledby', 'home-list-title');
    document.body.appendChild(homeListDialog);
    homeListDialog.addEventListener('close', () => {
      if (homeListOrigin && homeListOrigin.isConnected) homeListOrigin.focus({ preventScroll: true });
      else view.querySelector('[data-home-group="' + homeListKind + '"]')?.focus({ preventScroll: true });
    });
    homeListDialog.addEventListener('click', (e) => {
      const r = homeListDialog.getBoundingClientRect();
      if (e.target === homeListDialog && (e.clientX < r.left || e.clientY < r.top)) homeListDialog.close();
    });
  }
  homeListKind = kind;
  homeListOrigin = origin;
  paintHomeList();
  if (!homeListDialog.open) homeListDialog.showModal();
}

function paintHomeList() {
  const dlg = homeListDialog;
  if (!dlg || !homeListKind || !homeSnapshot) return;
  const scroller = dlg.querySelector('.cockpit-list-scroll');
  const saved = scroller.scrollTop;
  dlg.querySelector('#home-list-title').textContent = homeGroupTitles[homeListKind];
  dlg.querySelector('.cockpit-list-count').textContent = homeSnapshot.errors && homeSnapshot.errors[homeListKind]
    ? '' : homeSnapshot[homeListKind].length + (homeListKind === 'projects' ? ' 个' : ' 项');
  scroller.innerHTML = homeContent(homeListKind, true);
  scroller.scrollTop = saved;
}

function closeHomeList() {
  if (homeListDialog && homeListDialog.open) homeListDialog.close();
}

/** 写操作发生后标记：等弹窗关掉再刷新首页，避免用户正在操作时数字跳变。 */
function markHomeMutation(url) {
  if (parseHash().name === 'home' && /^\/v1\/(submissions|drafts|changes|questions)\//.test(url)) {
    homeMutationPending = true;
  }
}

function feedHtml(activity, limit) {
  if (!activity.length) {
    return '<div class="empty" style="padding:14px 0">还没有动态</div>';
  }
  // UX09：动态只展示少量并提供展开，不让侧栏被它撑高。
  const cap = limit || activity.length;
  const rest = Math.max(0, activity.length - cap);
  // 层级照 Owner 选定稿：首行「对象 · 动作」+ 右侧时间，次行人名，再一行上下文。
  return `<ul class="feeds">${activity.map((a, idx) => {
    const head = a.task_title ? `${a.task_title} · ${a.text}` : a.text;
    return `
    <li class="feeds-item${idx >= cap ? ' is-folded' : ''}">
      <span class="feed-ico ${esc(a.kind || 'task')}">${esc(ACTIVITY_ICON[a.kind] || '事')}</span>
      <span class="feed-body">
        <span class="feed-line1">
          <b class="feed-t">${esc(head)}</b>
          <span class="feed-time">${esc(fmtClock(a.at))}</span>
        </span>
        <span class="feed-d">${esc(a.actor_name || a.actor_id || '有人')}</span>
        ${a.project_name ? `<span class="feed-d">${esc(a.project_name)}</span>` : ''}
      </span>
    </li>`;
  }).join('')}</ul>
  ${rest > 0 ? `<div class="feed-more"><button class="btn-link" type="button" data-feed-more>展开其余 ${rest} 条动态</button></div>` : ''}`;
}

function trajectoryHtml(milestones, projectId) {
  if (!milestones.length) {
    return '<div class="empty" style="padding:14px 0">这个项目还没有里程碑</div>';
  }
  // 横向轨迹：已完成的节点实心，当前阶段用蓝环待办，连接线随状态变深。
  // 只画真实存在的里程碑，不补节点。
  // UX10：多阶段时手机默认只显示当前阶段，其余点开再看。
  const multi = milestones.length > 1;
  const steps = milestones.map((m, i) => {
    const st = milestoneState(m);
    const desc = (m._tasks || []).map((t) => t.objective).filter(Boolean)[0] || '';
    const cnt = m.total ? `${m.accepted || 0}/${m.total}` : '';
    return `<div class="traj-step ${st}${i > 0 ? ' has-prev' : ''}">
      <div class="traj-mark"><span class="traj-dot"></span></div>
      <div class="traj-body">
        <div class="traj-name"><button class="link-h traj-link" type="button"
          data-go="/projects/${esc(projectId || '')}">${esc(m.name)}</button></div>
        <div class="traj-st"><span class="${st === 'todo' ? 'off' : 'on'}">${esc(MILESTONE_STATE_TEXT[st])}</span>${cnt ? ` <span class="off">${esc(cnt)}</span>` : ''}</div>
        ${desc ? `<div class="traj-desc">${esc(desc)}</div>` : ''}
      </div>
    </div>`;
  }).join('');
  return `<div class="traj${multi ? ' is-folded' : ''}" data-traj>${steps}
    ${multi ? `<button class="btn-link traj-more" type="button" data-traj-toggle>展开全部阶段（${milestones.length}）</button>` : ''}
  </div>`;
}

/** 首页共用的两处纯前端折叠：阶段「展开全部」、动态「展开其余 N 条」。
 *
 *  这两个按钮只出现在首页（trajectoryHtml / feedHtml 只被 renderHome 用），
 *  但绑定原来写在 renderMe 里 —— 于是首页上点了完全没反应（2026-11-01 起）。
 *  绑定挪到这里，两个页面都调用，谁渲染这批 HTML 谁就得把它接上。 */
function bindViewToggles(scope) {
  const root = scope || view;
  if (!root) return;
  root.querySelectorAll('[data-traj-toggle]').forEach((b) => {
    b.onclick = () => {
      const traj = b.closest('[data-traj]');
      if (!traj) return;
      traj.classList.add('is-open');
      b.remove();
    };
  });
  root.querySelectorAll('[data-feed-more]').forEach((b) => {
    b.onclick = () => {
      const block = b.closest('.feed-block');
      const list = block ? block.querySelector('.feeds') : null;
      if (!list) return;
      list.querySelectorAll('.feeds-item.is-folded').forEach((li) => li.classList.remove('is-folded'));
      b.remove();
    };
  });
}

/** 项目日期：创建 / 预计结束 / 实际结束（2026-11-27）。
 *  实际结束时间按「最后一个任务验收通过的时刻」推算——库里没这个字段，
 *  还有未完成任务时为 NULL，前端就不显示，**不编一个日期**。
 *  周期性项目没有截止日期，写「周期不限」。 */
function projectDateMarkup(p) {
  const fmt = (v) => {
    if (!v) return '';
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(v));
    return m ? (Number(m[2]) + '/' + Number(m[3])) : String(v);
  };
  const created = fmt(p && p.created_at);
  const end = fmt(p && p.expected_end_date);
  const actual = fmt(p && p.actual_end_at);
  const endText = end
    ? end
    : ((p && p.project_kind === 'recurring') ? '周期不限' : '未设置');
  const parts = [];
  if (created) parts.push(`<span class="pdate-k">创建</span> ${esc(created)}`);
  if (actual) parts.push(`<span class="pdate-k">结束</span> ${esc(actual)}`);
  else parts.push(`<span class="pdate-k">预计结束</span> ${esc(endText)}`);
  return parts.join('<span class="pdate-sep">·</span>');
}

/** 项目参与人员（2026-11-27）：只显示人，不做头像墙。
 *  人多时显示前几个 + 「+N」，点进详情看全部。 */
function projectMembersMarkup(p) {
  const n = Number((p && p.member_count) || 0);
  if (!n) return '';
  const names = String((p && p.member_names) || '').split('、').filter(Boolean);
  const shown = names.slice(0, 3).join('、');
  const rest = n - names.slice(0, 3).length;
  const text = rest > 0 ? (shown + ' 等 ' + n + ' 人') : (shown || (n + ' 人'));
  return `<span class="pm-people-k">${icon('users')}</span>${esc(text)}`;
}

function projectRowHtml(p, oneLiner) {
  const pct = p.progress_percent || 0;
  const pending = Number(p.pending_review || 0);
  const stTag = p.pending_review > 0 ? 'review'
    : (p.total && p.accepted === p.total ? 'accepted'
      : (p.in_progress > 0 ? 'in_progress' : 'ready'));
  return `<button class="proj-row" data-go="/projects/${esc(p.project_id)}">
    <span class="proj-ico">${icon('folder')}</span>
    <span class="proj-body">
      <span class="proj-head">
        <span class="proj-name">${esc(p.name)}</span>
        ${tag(stTag)}
      </span>
      ${oneLiner ? `<span class="proj-desc">${esc(oneLiner)}</span>` : ''}
      <span class="proj-dates">${projectDateMarkup(p)}<span class="pdate-sep">·</span>${projectMembersMarkup(p)}</span>
    </span>
    <span class="proj-right">
      <span class="pr-top"><span>已验收 ${p.accepted || 0}/${p.total || 0}</span><span class="pr-pct">${pct}%</span></span>
      <span class="pbar"><i style="width:${pct}%"></i></span>
      ${pending ? `<span class="proj-warn">${icon('warning')} ${pending} 项待审核</span>` : ''}
    </span>
    <span class="caret">${icon('chevron')}</span>
  </button>`;
}

/* 近期成果：真实提交过东西的任务，按最近一次提交时间排。
 * 状态标签用任务的**当前**状态——提交过不等于已验收，
 * 被退回的显示「进行中」，不粉饰成完成。 */
function resultHtml(activity, tasks, activityErr) {
  const byId = new Map((tasks || []).map((t) => [t.task_id, t]));
  const seen = new Set();
  const rows = [];
  for (const a of (activity || [])) {
    // 只认**真的交了成果**这个动作。
    // 原来用 kind==='doc' 过滤，但 kind 把「审核了成果」「审核了计划」也算 doc，
    // 而且 submit_result 的 task_id 一度取不到（审计 target 是提交记录号），
    // 结果首页明明有成果却说「还没有提交过的成果」。
    if (a.action !== 'submit_result' || !a.task_id) continue;
    if (seen.has(a.task_id)) continue;
    seen.add(a.task_id);
    const t = byId.get(a.task_id);
    rows.push({
      title: (t && t.title) || a.task_title || '（未命名）',
      task_id: a.task_id,
      status: t ? t.status : '',
      text: a.text,
      at: a.at,
    });
    if (rows.length >= 4) break;
  }
  if (!rows.length) {
    // 三件事**分开说**，不能混成一句「没有成果」：
    // 1) 动态读取失败 → 是读不到，不是没有；
    // 2) 动态读到了但这段采样里没命中成果提交 → 只说明**这段采样**没看到，
    //    不能推断「从未提交过」（早期成果可能被采样窗口挤出）；
    // 3) 当前范围确实一条动态都没有 → 那才是真的没有成果记录。
    if (activityErr) {
      return `<div class="note-line err">近期成果读取失败：${esc(activityErr.message || '连接失败')}</div>`;
    }
    const n = (activity || []).length;
    if (!n) return '<div class="empty" style="padding:14px 0">当前范围暂无成果</div>';
    return `<div class="empty" style="padding:14px 0">最近 ${n} 条动态里没有成果提交记录（不等于从未提交过）</div>`;
  }
  return `<ul class="feeds">${rows.map((r) => `
    <li>
      <span class="feed-ico">${icon('doc')}</span>
      <span class="feed-body">
        <span class="feed-line1">
          <b class="feed-t">${esc(r.title)}</b>
          <span class="feed-time">${esc(fmtClock(r.at))}</span>
        </span>
        <span class="feed-d">${esc(r.text || '交过成果')}${r.status ? ' · ' + esc(statusText(r.status)) : ''}</span>
      </span>
      ${r.status ? tag(r.status) : ''}
      <button class="btn-mini" data-go="/tasks/${esc(r.task_id)}">查看</button>
    </li>`).join('')}</ul>`;
}


async function renderHome(tok = state.navTok) {
  // 首屏显示驾驶舱和待我处理清单。
  // 5 个接口各自成败独立：某块读失败只那块显示「—」+重试，其余照常用。
  const errs = {};
  const parts = await Promise.all([
    api('/v1/my/worklist?limit=500').catch((e) => { errs.worklist = e; return null; }),
    api('/v1/projects').catch((e) => { errs.projects = e; return null; }),
    api('/v1/knowledge/candidates').catch((e) => { errs.knowledge = e; return null; }),
    api('/v1/tasks').catch((e) => { errs.tasks = e; return null; }),
    api('/v1/my/pending-questions').catch((e) => { errs.questions = e; return null; }),
    api('/v1/review-work?scope=mine&limit=50').catch((e) => { errs.reviewWork = e; return null; }),
  ]);
  if (!navCurrent(tok) || parseHash().name !== 'home') return;
  const [worklist, projectsBody, pendingK, tasksBody, pqBody, reviewWorkBody] = parts;
  state.reviewWorkItems = (reviewWorkBody && reviewWorkBody.items) || [];

  state.worklist = worklist;
  state.projects = (projectsBody && projectsBody.projects) || [];
  state.pendingKnowledge = (pendingK && pendingK.pending) || [];
  state.pendingQuestions = (pqBody && pqBody.pending_questions) || [];
  const taskList = (tasksBody && tasksBody.tasks) || [];
  const byTaskId = new Map(taskList.map((t) => [t.task_id, t]));
  const byProjectId = new Map(state.projects.map((p) => [p.project_id, p.name]));
  const display = (i) => {
    const task = byTaskId.get(i.href && i.href.startsWith('#/tasks/') ? i.href.slice(8) : '');
    return Object.assign({}, i, { projectName: task && task.project_name ? task.project_name : byProjectId.get(i.project_id) });
  };

  const buckets = myWorkBuckets(worklist, state.pendingKnowledge);
  // 待我处理：审核 / 返工 / 确认 / 授权 / 发布 / 应用变更 / 待答复。
  // **排除「在办」和「可领取」**——交接包明确：普通在办与 AI 工具领取的活留在任务页。
  // attnList 现役还带了授权队列与待答复，这里按 tag 过滤掉在办/可领取即可。
  const attnRaw = attnList(buckets, state.pendingQuestions);
  const inquiry = (state.pendingQuestions || []).map((q) => ({
    title: q.task_title || q.question || '一条待答复提问',
    tag: '待答复',
    href: q.task_id ? '#/tasks/' + q.task_id : '#/tasks',
    project_id: q.project_id,
    questionId: q.question_id,
    projectName: q.project_name,
  }));
  // 待我处理 = 真正轮到我动手的事：待决定/审核/确认 + 可领取 + 我的执行（含要返工）。
  // 等待审核/等待他人只跟踪，放「等待他人」，不混进来。
  const pending = homeDedup(attnRaw.concat(inquiry)).map(display)
    .sort((a, b) => ((HOME_GROUP_RANK[a.group] ?? 9) - (HOME_GROUP_RANK[b.group] ?? 9)) || (homePriority(a) - homePriority(b)));

  // 等待他人：我起草的等别人审 + 我提交的成果等审核。显示在等谁。
  const actionKeys = new Set(pending.filter((i) => !i.questionId).map(homeKey));
  const submittedWaiting = taskList
    .filter((t) => t.status === 'review' && !(t.is_mine_reviewer || t.relation === 'reviewer')
      && (t.is_mine_submitter || t.relation === 'submitter' || t.is_mine_responsible || t.relation === 'responsible'))
    .map((t) => ({
      kind: 'task', title: t.title, href: '#/tasks/' + t.task_id, tag: '等待审核',
      wait_for: t.reviewer_name || t.reviewer || '', projectName: t.project_name,
    }));
  const waiting = homeDedup((buckets.track || []).map(display).concat(submittedWaiting))
    .filter((i) => !actionKeys.has(homeKey(i)));

  // 进行中项目：未验收完的项目。口径与项目页一致。
  const projects = state.projects.filter((p) =>
    !p.archived && !p.archived_at
    && (p.total > 0 ? (p.accepted || 0) < p.total : (p.in_progress || 0) > 0 || p.status === 'in_progress')
  ).map((p) => ({ title: p.name, href: '#/projects/' + p.project_id, statusLabel: projectStatusOf(p).label }));

  homeSnapshot = {
    pending, waiting, projects,
    errors: {
      pending: !!(errs.worklist || errs.knowledge || errs.questions),
      waiting: !!(errs.worklist || errs.tasks),
      projects: !!errs.projects,
    },
  };

  if (!navCurrent(tok) || parseHash().name !== 'home') return;

  // 评审承接已并入待我处理分组：待领取的评审显示「领取评审」，领取后显示「继续评审」；
  // 已作结的评审历史不再堆在首页，口径与「待我处理」的计数一致。
  const html = '<div class="page-head"><h1>工作台</h1></div>'
    + homeMetrics(homeSnapshot)
    + appSectionHtml();
  if (!commitView(tok, html, 'view cockpit-home')) return;
  if (homeListDialog && homeListDialog.open) paintHomeList();
  bindViewToggles(view);
  if (document.getElementById('knowledge-pending')) bindKnowledgePending();
  bindReviewWork(() => renderHome(state.navTok));
}

function reviewWorkCard() {
  const items = state.reviewWorkItems || [];
  if (!items.length) return '';
  const labels = { submission: '成果评审', project_draft: '计划草案评审', task_change: '要求变更评审', knowledge_candidate: '知识候选评审' };
  return `<div class="card" id="review-work-card">
    <h2>评审承接（${items.length}）</h2>
    <div class="small muted" style="margin-bottom:8px">待领取的评审要点「领取评审」才开始计时，记录真实承接人；只读或标已读不算领取。最终通过/退回/不采纳仍到对应条目里正式作结。</div>
    <ul class="list">
      ${items.map((it) => `<li>
        <div class="t">${esc(labels[it.review_type] || '评审')}：${esc(it.title || '（未命名）')}</div>
        <div class="meta">
          <span class="tag">${esc(it.review_state_label || '待领取')}</span>
          当前第 ${esc(it.current_version)} 版
          ${it.claimed_by_name ? ' ｜ 承接人：' + esc(it.claimed_by_name) : ''}
          ${it.claimed_at ? ' ｜ 领取时间：' + esc(fmtTime(it.claimed_at)) : ''}
          ${it.completed_at ? ' ｜ 完成时间：' + esc(fmtTime(it.completed_at)) : ''}
          ${it.result_label ? ' ｜ 结果：' + esc(it.result_label) : ''}
          ${it.legacy_completion ? ' ｜ 旧历史（未记录开始时间）' : ''}
        </div>
        ${it.can_claim ? `<div class="wp-row" style="margin-top:6px">
          <button class="btn-primary" data-rw-claim="${esc(it.review_type)}"
            data-rw-id="${esc(it.subject_id)}" data-rw-v="${esc(it.current_version)}">领取评审</button>
        </div>` : ''}
      </li>`).join('')}
    </ul>
    <div id="rw-msg" class="small"></div>
  </div>`;
}

function bindReviewWork(onDone) {
  const msg = document.getElementById('rw-msg');
  view.querySelectorAll('[data-rw-claim]').forEach((b) => {
    b.onclick = async () => {
      b.disabled = true;
      if (msg) msg.textContent = '领取中…';
      try {
        await apiSend('POST', '/v1/review-work/claim', {
          review_type: b.dataset.rwClaim, subject_id: b.dataset.rwId,
          subject_version: Number(b.dataset.rwV),
          idempotency_key: 'rw-web-' + Date.now() + '-' + Math.random().toString(36).slice(2),
        });
        if (typeof onDone === 'function') await onDone();
      } catch (e) {
        if (msg) msg.innerHTML = '<span style="color:var(--danger)">领取失败：' + esc(e.message) + '</span>';
        b.disabled = false;
      }
    };
  });
}

// 从首页/看板的「待我确认」条目跳进来时，跨页导航完成后要展开并滚到卡片。
let kpJumpPending = false;
// 首页知识卡跨页定位接管滚动时，applyScroll() 不滚顶。
let kpPendingLocate = false;

// 待我确认的知识候选。
// 此前 AI 员工提上来的候选在看板上完全看不见，只能由别人调接口代老板确认，
// 「经合法确认后」这一步在产品上是断的。
function knowledgePendingCard() {
  const list = state.pendingKnowledge || [];
  if (!list.length) return '';
  return `
    <div class="card" id="kp-card">
      <h2>待你确认的经验（${list.length}）</h2>
      <div class="small muted" style="margin-bottom:8px">
        这是同事从实际工作中沉淀的做法。确认后成为公司可信知识，之后同事可以检索和引用；退回补充或不采纳时请写清原因。</div>
      <ul class="list">
        ${list.map((k) => `
          <li>
            <div class="t">${esc(k.title)}</div>
            <div class="meta">${esc(k.proposed_by_name || actorLabel(k.proposed_by, '同事'))} 于 ${esc(fmtTime(k.created_at))} 提出
              ${k.space_name ? ' ｜ 归属：' + esc(k.space_name) : ''}</div>
            <div class="body">${esc(kbShort(k.body, 160))}</div>
            <div class="meta">提出依据／来源：${esc(kbSourceLabel(k.source))}</div>
            <div class="meta">评审状态：<span class="tag">${esc(k.review_state_label || '待领取')}</span>
              ${k.claimed_by_name ? ' ｜ 承接人：' + esc(k.claimed_by_name) : ''}
              ${k.claimed_at ? ' ｜ 领取时间：' + esc(fmtTime(k.claimed_at)) : ''}
              ｜ 第 ${esc(k.version_no)} 版</div>
            ${(k.can_claim && !k.claimed_by_me && k.review_state !== 'reviewing') ? `<div class="wp-row" style="margin-top:6px">
              <button class="btn-ghost" data-rw-claim="knowledge_candidate" data-rw-id="${esc(k.version_id)}"
                data-rw-v="${esc(k.version_no)}">先领取评审</button></div>` : ''}
            <details class="fold" style="margin-top:8px">
              <summary>展开完整提案</summary>
              <div class="fold-body">${mdRender(k.body || '')}</div>
            </details>
            ${k.can_confirm ? `
              <div class="wp-row" style="margin-top:8px">
                <input class="wp-input" style="flex:1;min-width:200px;margin:0"
                       data-k-reason="${esc(k.version_id)}"
                       placeholder="处理结论（采纳可留空；退回补充或不采纳请写明原因与缺项）" />
                <button class="btn-primary" data-k-act="confirm" data-k-v="${esc(k.version_id)}">确认</button>
                <button class="btn-ghost" data-k-act="supplement" data-k-v="${esc(k.version_id)}">退回补充</button>
                <button class="btn-ghost" data-k-act="reject" data-k-v="${esc(k.version_id)}">不采纳</button>
              </div>` : `
              <div class="wp-row" style="margin-top:8px">
                <span class="meta" style="color:var(--warn)">${esc(k.blocked_reason || '你没有确认权')}</span>
              </div>`}
          </li>`).join('')}
      </ul>
      <div id="kp-msg" class="small"></div>
    </div>`;
}

// ── 真人知识浏览（P3-1）────────────────────────────────────────────────
// 此前工作台只有「待我确认的经验候选」，公司**已经确认过的知识没有任何入口**：
// 员工搜不到、看不到正文与来源，只能去问人。
// 这里只做**读**：当前有效（已确认）的正文、来源、版本，以及合法可见的原件入口。
// 未确认、已撤回、别人的私人条目一律不显示——过滤在服务端，这里只是呈现。

/** 知识来源：把内部证据引用换成用户看得懂的名称；原始 source 仍由服务端保存。 */
function kbSourceLabel(source) {
  const raw = String(source || '').trim();
  if (!raw) return '未填写';
  if (raw.indexOf('evidence:') === 0) {
    const hash = raw.indexOf('#');
    const section = hash >= 0 ? raw.slice(hash + 1).trim() : '';
    return section ? ('成果原件 · ' + section) : '来自成果原件';
  }
  return raw;
}

/** 知识版本状态与审核结论：内部英文枚举只用于数据，不直接给用户看。 */
function kbStatusLabel(status) {
  return ({ confirmed: '已确认', pending: '待确认', candidate: '待确认', revoked: '已撤回', superseded: '已被新版替代', archived: '已归档' })[status] || '状态更新中';
}
function kbDecisionLabel(decision, resolution) {
  if (!decision) return '';
  if (decision === 'confirm' || decision === 'accept') return '已确认通过';
  if (resolution === 'supplement') return '退回补充';
  if (decision === 'reject') return resolution === 'supplement' ? '退回补充' : '不采纳';
  return '已处理';
}

function kbShort(text, n) {
  const t = plainText(text || '');
  const lim = n || 140;
  return t.length > lim ? t.slice(0, lim) + '…' : t;
}

// 从来源里取原件 id：来源形如 evidence:ev-xxxx#章节名
function kbEvidenceId(source) {
  const m = /^evidence:([^#\s]+)/.exec(String(source || ''));
  return m ? m[1] : '';
}

/** 知识类别（封闭四类，与服务端同一套口径）。**顺序就是主次**：
 *  决策是「定了什么」，最该被看见；模板、能力次之；知识是背景资料，量最大。 */
const KB_KIND_ORDER = [
  { kind: 'decision', label: '决策' },
  { kind: 'template', label: '模板' },
  { kind: 'capability', label: '能力' },
  { kind: 'knowledge', label: '知识' },
];

/** 一条知识在列表里的样子：**标题是主，版本与日期是次**。
 *  原来第二行放的是「来源」——一长串自由文本（如"政采助手 M1-3 真 U 盘交付验证实测…"），
 *  截断后像标题又不像，跟真标题抢注意力，每行还长得一模一样，看不出主次。
 *  来源是详情页的事，列表里只留版本号和改动日期。 */
function kbHitHtml(h) {
  const open = state.kb.openId === h.item_id;
  const d = kbDate(h.updated_at || h.created_at);
  const meta = '第 ' + h.version_no + ' 版' + (d ? ' · ' + d : '');
  return `
  <div class="kb-hit">
    <button type="button" class="kb-hit-btn${open ? ' is-open' : ''}"
            aria-expanded="${open ? 'true' : 'false'}"
            data-kb-open="${esc(h.item_id)}">
      <span class="kb-hit-t">${esc(h.title)}</span>
      <span class="kb-hit-s">${esc(meta)}</span>
      <span class="kb-hit-caret">${icon('chevron')}</span>
    </button>
    ${open ? `<div class="kb-hit-body" id="kb-detail">${kbDetailHtml()}</div>` : ''}
  </div>`;
}

/** 知识列表：按类别分组，组内按「最近改动」倒序。
 *  分组就是主次——130 条知识和 12 条决策不再长得一样，
 *  一眼能看出"哪些是定了的事，哪些是背景资料"。 */
function kbResultsHtml() {
  const kb = state.kb || {};
  if (kb.hits === null) return '';
  if (kb.error) {
    return '<div class="note-line err">搜索失败：' + esc(kb.error) + '</div>';
  }
  if (!kb.hits.length) {
    const titles = kb.titles && kb.titles.length
      ? '<div class="meta" style="margin-top:8px">你当前有权检索到的条目标题：'
        + kb.titles.map(esc).join('、') + '</div>'
      : '';
    return '<div class="empty">没有搜到。换个说法再搜，或用下面标题里的关键词。</div>' + titles;
  }
  const byTime = (a, b) => String(b.updated_at || b.created_at || '')
    .localeCompare(String(a.updated_at || a.created_at || ''));
  const groups = KB_KIND_ORDER.map((g) => ({
    label: g.label,
    items: kb.hits.filter((h) => (h.kind || 'knowledge') === g.kind).slice().sort(byTime),
  })).filter((g) => g.items.length);
  // 兜底：真出现没归类的（老数据 kind 为空），单开一组，不让它悄悄消失。
  const known = KB_KIND_ORDER.map((g) => g.kind);
  const rest = kb.hits.filter((h) => known.indexOf(h.kind || 'knowledge') < 0);
  if (rest.length) groups.push({ label: '其他', items: rest.slice().sort(byTime) });

  const collapsed = !!state.kb.collapsed;
  // 条数诚实：取满了上限就说明库里还有更多，不能让人以为就这些。
  const capped = kb.hits.length >= (kb.limit || 200);
  const countText = kb.hits.length + ' 条' + (capped ? '（还有更多，先搜一搜）' : '');
  const title = kb.searched ? '搜索结果' : (kb.scope === 'project' ? '项目知识' : '公司知识');
  return `<div class="kb-block">
    <div class="kb-list-head">
      <h2>${esc(title)}</h2>
      <span class="kb-list-tools">
        <span class="meta">${esc(countText)}</span>
        <button class="btn-mini" type="button" data-kb-collapse>${collapsed ? '展开' : '收起'}</button>
      </span>
    </div>
    <div class="kb-hits"${collapsed ? ' hidden' : ''}>
      ${groups.map((g) => `
        <section class="kb-group">
          <div class="kb-group-head">
            <span class="kb-group-name">${esc(g.label)}</span>
            <span class="kb-group-count">${g.items.length}</span>
          </div>
          ${g.items.map(kbHitHtml).join('')}
        </section>`).join('')}
    </div>
  </div>`;
}

function kbDetailHtml() {
  const kb = state.kb || {};
  const it = kb.item;
  if (!it) return '';
  const ev = kbEvidenceId(it.source);
  const versions = kb.versions;
  const verr = kb.versionsError;
  return `
    <div class="kb-detail">
      <div class="wp-row" style="justify-content:space-between;align-items:flex-start">
        <h3 style="margin:0">${esc(it.title)}</h3>
        <button class="btn-ghost btn-mini" type="button" data-kb-close>收起</button>
      </div>
      <div class="meta">${esc(kbKindLabel(it.kind))} · 第 ${esc(it.version_no)} 版 · 已确认有效</div>
      <div class="meta">来源：${esc(kbSourceLabel(it.source))}</div>
      <div class="kb-detail-body">${mdRender(it.body || '')}</div>
      ${ev ? `<div class="wp-row" style="margin-top:10px">
        <a class="btn-ghost" href="${api_path('/v1/evidence/' + encodeURIComponent(ev) + '/download')}"
           target="_blank" rel="noopener">查看原件</a>
        <span class="meta">仅当前账号有权查看时可读。</span>
      </div>` : ''}
      ${versions ? `<details class="fold" style="margin-top:12px">
        <summary>版本历史与审核结论（${versions.length}）</summary>
        <div class="fold-body">
          <ul class="list">${versions.map((v) => `
            <li>
              <div class="t">第 ${esc(v.version_no)} 版 · ${esc(kbStatusLabel(v.status))}</div>
              <div class="meta">来源：${esc(kbSourceLabel(v.source))}</div>
              ${v.decision ? `<div class="meta">审核结论：${esc(kbDecisionLabel(v.decision, v.resolution))}
                ${(v.reviewer_name || v.confirmer_name) ? '（' + esc(v.reviewer_name || v.confirmer_name) + '）' : ''}
                ${v.reason ? '｜理由：' + esc(v.reason) : ''}</div>` : ''}
            </li>`).join('')}</ul>
        </div>
      </details>` : (verr ? '<div class="meta" style="margin-top:8px">版本历史与审核结论需要确认权才看得到。</div>' : '')}
    </div>`;
}

function knowledgeBrowseCard() {
  const kb = state.kb || {};
  const label = kb.scope === 'project' ? '搜索项目知识' : '搜索公司知识';
  const projects = kb.spaces?.length ? `<label class="field kb-project-select">
    <span>项目知识空间</span>
    <select id="kb-space">
      <option value="">全部可见项目</option>
      ${kb.spaces.map(space => `<option value="${esc(space.space_id)}"${kb.spaceId === space.space_id ? ' selected' : ''}>${esc(space.name)}</option>`).join('')}
    </select>
  </label>` : '';
  return `
    <div class="card" id="kb-card">
      ${projects}
      <div class="kb-search-row">
        <input id="kb-q" class="kb-search-input" autocomplete="off"
               placeholder="${label}" aria-label="${label}"
               value="${esc(kb.q || '')}" />
        <button class="btn-primary" type="button" id="kb-go">搜索</button>
        <button class="btn-ghost" type="button" id="kb-clear" hidden>清空</button>
      </div>
      <div id="kb-msg" class="small" role="status"></div>
      <!-- 原来这里还有一块「最近更新」的三张大卡片：内容就是下面列表的前 3 条，
           一个页面摆两种版式，看着乱。列表改成按「最近改动」排序后，
           最新的自然排在最上面，那块卡片就没有存在理由了。 -->
      <div id="kb-results">${kbResultsHtml()}</div>
    </div>`;
}

/** 类别标签：给详情页用。跟列表分组用同一套口径（KB_KIND_ORDER）。 */
function kbKindLabel(kind) {
  const g = KB_KIND_ORDER.find((x) => x.kind === kind);
  return g ? g.label : '知识';
}

/** 知识条目日期：M/D。拿不到时间就返回空，不编一个。 */
function kbDate(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  return (d.getMonth() + 1) + '/' + d.getDate();
}

function sharedKnowledgeSearch(kb, query) {
  const params = new URLSearchParams({ q: query, limit: '200', space_type: kb.scope });
  if (kb.spaceId) params.set('space_id', kb.spaceId);
  return '/v1/knowledge/search?' + params.toString();
}

async function renderKnowledge(tok = state.navTok) {
  const links = [
    ['company', '公司知识', '#/knowledge'],
    ['project', '项目知识', '#/knowledge?scope=project'],
    ['pending', '经验候选', '#/knowledge?scope=pending'],
  ];
  if (canUsePersonalSpace()) links.unshift(['personal', '个人知识', '#/knowledge?scope=personal']);
  const target = state.homeCandidateTarget;
  if (target) {
    state.homeCandidateTarget = null;
    history.replaceState(null, '', '#/knowledge?scope=pending');
  }
  const requested = target ? 'pending' : parseHash().query.scope;
  const scope = links.some(([key]) => key === requested) ? requested : 'company';
  const kb = state.kb = { scope, q: '', limit: 200, spaceId: '', spaces: [], hits: null };
  const head = `<div class="page-head"><h1>知识库</h1></div>${pageSectionLinks('知识范围', links, scope)}`;
  if (!commitView(tok, head + '<div id="knowledge-section"><p role="status">读取中…</p></div>', 'view knowledge-page')) return;
  const content = $('#knowledge-section');
  if (scope === 'personal') {
    bindPersonalSpace(content, 'knowledge');
    return;
  }
  if (scope === 'pending') {
    try {
      const result = await api('/v1/knowledge/candidates');
      if (!content.isConnected) return;
      state.pendingKnowledge = result.pending || [];
      content.innerHTML = `<div id="knowledge-pending">${knowledgePendingCard() ||
        '<div class="card"><p class="empty">目前没有待确认的经验。</p></div>'}</div>`;
      bindKnowledgePending(() => renderKnowledge(tok));
      bindReviewWork(() => renderKnowledge(tok));
      if (target) {
        const item = content.querySelector('[data-k-v="' + CSS.escape(target) + '"]');
        const zone = item?.closest('li') || content;
        zone.scrollIntoView({ behavior: 'smooth', block: 'center' });
        zone.classList.add('is-jump-target');
        setTimeout(() => zone.classList.remove('is-jump-target'), 1800);
      }
    } catch (e) {
      if (content.isConnected) content.innerHTML = `<p class="banner err">读取经验候选失败：${esc(e.message)}</p>`;
    }
    return;
  }
  try {
    const [result, spaces] = await Promise.all([
      api(sharedKnowledgeSearch(kb, '')),
      scope === 'project' ? api('/v1/knowledge/spaces').catch(() => null) : null,
    ]);
    if (!content.isConnected) return;
    kb.hits = result.hits || [];
    kb.spaces = (spaces?.spaces || []).filter(space => space.space_type === 'project');
  } catch (e) {
    if (!content.isConnected) return;
    kb.hits = [];
    kb.error = e.message;
  }
  content.innerHTML = knowledgeBrowseCard();
  bindKnowledgeBrowse();
}

// 只刷新知识区，不整页重画：保住输入框与滚动位置。
function kbRefresh() {
  // 详情渲染在**被点开的那一条**内部（规范 §3：展开区在条目正下方）。
  const r = document.getElementById('kb-results');
  if (r) r.innerHTML = kbResultsHtml();
  // 「清空」按钮的出现与否跟着检索状态走：搜过才有。
  // 按钮**常驻 DOM**，只切 hidden —— 若按条件渲染，kbRefresh 就没法把它显示出来。
  const clearBtn = document.getElementById('kb-clear');
  const has = !!(state.kb && state.kb.searched);
  if (clearBtn) clearBtn.hidden = !has;
}

async function kbOpen(itemId) {
  const kb = state.kb;
  const current = () => state.kb === kb && kb.openId === itemId;
  // 再点同一条 = 收起（规范 §3：展开区在条目正下方，可开可合）
  if (state.kb.openId === itemId) {
    kb.openId = null;
    kb.item = null;
    kb.versions = null;
    kb.versionsError = null;
    kbRefresh();
    return;
  }
  kb.openId = itemId;
  const msg = document.getElementById('kb-msg');
  if (msg) msg.textContent = '读取中…';
  try {
    const it = await api('/v1/knowledge/' + encodeURIComponent(itemId));
    if (!current()) return;
    kb.item = it;
    kb.versions = null;
    kb.versionsError = null;
    // 版本历史与审核结论：只有持确认权的身份看得到（服务端判定）
    try {
      const vs = await api('/v1/knowledge/' + encodeURIComponent(itemId) + '/versions');
      if (!current()) return;
      kb.versions = (vs && vs.versions) || [];
    } catch (e) {
      kb.versions = null;
      if (!current()) return;
      kb.versionsError = (e && e.message) || '无权限';
    }
    if (msg) msg.textContent = '';
  } catch (e) {
    if (!current()) return;
    if (msg) msg.innerHTML = '<span style="color:var(--danger)">读不到：' + esc(e.message) + '</span>';
  }
  kbRefresh();
}

function bindKnowledgeBrowse() {
  const box = document.getElementById('kb-card');
  if (!box) return;
  const kb = state.kb;
  const space = box.querySelector('#kb-space');
  let searchId = 0;
  const q = document.getElementById('kb-q');
  const go = document.getElementById('kb-go');
  const msg = document.getElementById('kb-msg');

  const run = async () => {
    const search = ++searchId;
    kb.spaceId = space?.value || '';
    const term = (q && q.value || '').trim();
    kb.q = term;
    const current = () => box.isConnected && search === searchId;
    if (go) go.disabled = true;
    if (msg) msg.textContent = '搜索中…';
    try {
      const res = await api(sharedKnowledgeSearch(kb, term));
      if (!current()) return;
      kb.hits = (res && res.hits) || [];
      kb.limit = 200;
      kb.titles = (res && res.available_titles) || null;
      kb.error = null;
      kb.searched = !!term;
      // 新一轮检索：旧的展开项不再展开（它属于上一轮的结果）。
      kb.openId = null;
      kb.item = null;
      kb.versions = null;
      kb.versionsError = null;
      kb.collapsed = false;
      if (msg) msg.textContent = '';
    } catch (e) {
      if (!current()) return;
      kb.hits = [];
      kb.error = (e && e.message) || '搜索失败';
      kb.searched = !!term;
      if (msg) msg.innerHTML = '<span style="color:var(--danger)">搜索失败：' + esc(kb.error) + '</span>';
    }
    if (go) go.disabled = false;
    kbRefresh();
  };

  if (go) go.onclick = run;
  if (space) space.onchange = run;
  if (q) {
    q.onkeydown = (ev) => { if (ev.key === 'Enter') { ev.preventDefault(); run(); } };
    // 输入框被清空时，旧结果必须跟着走 —— 否则页面上还挂着上一轮的命中，
    // 而输入框是空的，看着像"搜出来的"。
    q.oninput = () => {
      if ((q.value || '').trim() === '' && kb.searched) run();
    };
  }
  const clearBtn = document.getElementById('kb-clear');
  if (clearBtn) clearBtn.onclick = () => { q.value = ''; run(); };
  box.addEventListener('click', (ev) => {
    const openBtn = ev.target.closest && ev.target.closest('[data-kb-open]');
    if (openBtn) { kbOpen(openBtn.dataset.kbOpen); return; }
    const collapseBtn = ev.target.closest && ev.target.closest('[data-kb-collapse]');
    if (collapseBtn) {
      // 结果区整块收起/展开：搜完不想一直占着版面。
      kb.collapsed = !kb.collapsed;
      if (kb.collapsed) {
        kb.openId = null;
        kb.item = null;
        kb.versions = null;
        kb.versionsError = null;
      }
      kbRefresh();
      return;
    }
    const closeBtn = ev.target.closest && ev.target.closest('[data-kb-close]');
    if (closeBtn) {
      kb.item = null;
      kb.versions = null;
      kb.versionsError = null;
      kb.openId = null;
      kbRefresh();
    }
  });
}

function bindKnowledgePending(onDone) {
  const msg = $('#kp-msg');
  view.querySelectorAll('[data-k-act]').forEach((b) => {
    b.onclick = async () => {
      const v = b.dataset.kV;
      const act = b.dataset.kAct;
      const reasonBox = view.querySelector(`[data-k-reason="${CSS.escape(v)}"]`);
      const reason = reasonBox ? reasonBox.value.trim() : '';
      b.disabled = true;
      if (msg) msg.textContent = act === 'confirm' ? '确认中…' : '处理中…';
      try {
        if (act === 'confirm') {
          // 结论一起提交：采纳时可留空（后端落默认结论），不采纳时必填。
          await apiSend('POST', `/v1/knowledge/candidates/${v}/confirm`, { reason });
        } else {
          if (!reason) {
            if (msg) msg.innerHTML = '<span style="color:var(--danger)">退回补充或不采纳请写清具体理由（退回要写缺项与补证/改法），好让提出者下次提对。</span>';
            b.disabled = false;
            return;
          }
          await apiSend('POST', `/v1/knowledge/candidates/${v}/reject`, { reason,
            resolution: act === 'supplement' ? 'supplement' : 'reject' });
        }
        if (typeof onDone === "function") await onDone(); else await renderMe();
      } catch (e) {
        if (msg) msg.innerHTML = `<span style="color:var(--danger)">操作失败：${esc(e.message)}</span>`;
        b.disabled = false;
      }
    };
  });
}

// ── 项目模板（2026-12-03）──────────────────────────────────────────────
//
// 为什么要有这一块：模板机制三步（建表 / 入库校验 / 起草套用）全部验收上线了，
// 但入口只在 AI 工具侧（MCP 的 list_available_templates / apply_template）。
// **人打开网页看不到任何模板** —— 客户视角里这个功能等于不存在。
// 这一块只做「看得见」：列清单、看阶段与任务、逐条看要求/验收/检查项。
//
// 边界（故意不做）：
//   · 网页不提供套用。套用要选工位、执行人、审核人、预计结束日期，
//     那是起草时跟 AI 对话完成的；网页上摆一个半套用按钮只会造出没人负责的任务。
//   · 网页不提供确认/停用。那是管理员动作，且公司自建模板必须另一人确认，
//     网页点一下很容易变成自审。要管就走 AI 工具侧的 confirm_template。

const TPL_STATUS_TEXT = {
  confirmed: '在用',
  candidate: '待确认',
  disabled: '已停用',
};

function projectSections(selected) {
  return pageSectionLinks('项目内容', [
    ['projects', '项目列表', '#/projects'],
    ['templates', '项目模板', '#/projects?view=templates'],
  ], selected);
}

async function renderProjectTemplates(tok) {
  if (!commitView(tok, `
    <div class="page-head"><h1>项目</h1></div>
    ${projectSections('templates')}
    <div id="tpl-zone"><p role="status">读取中…</p></div>
  `, 'view')) return;
  await rerenderTemplates(tok);
}

async function renderTemplates(tok, host) {
  const qs = state.isAdmin
    ? '?include_unconfirmed=true' + (state.tplShowDisabled ? '&include_disabled=true' : '')
    : '';
  let list = [];
  let err = '';
  try {
    const r = await api('/v1/templates' + qs);
    list = (r && r.templates) || [];
  } catch (e) {
    err = (e && e.message) || '读取失败';
  }
  if (!navCurrent(tok) || !host.isConnected) return;
  state.templates = list;
  const openId = state.tplOpenId || null;

  // 管理员多一个开关：把停用的历史版本也列出来。
  const disabledToggle = state.isAdmin ? `
    <div class="tpl-filter">
      <button class="chip${state.tplShowDisabled ? ' is-active' : ''}" type="button"
        id="tpl-show-disabled" aria-pressed="${state.tplShowDisabled ? 'true' : 'false'}">显示已停用</button>
    </div>` : '';

  const body = err
    ? `<div class="read-fail"><div class="rf-title">读不到模板</div>
        <div class="muted">${esc(err)}</div>
        <button class="btn-ghost" type="button" id="tpl-retry">重试</button></div>`
    : (list.length
      ? `<div class="tpl-list">${list.map((t) => tplRowHtml(t, t.template_id === openId)).join('')}</div>`
      // 空清单不是错：新企业一条模板都没有，AI 会走老路从零起草，这是正常状态。
      : `<div class="card"><h2>还没有可套用的模板</h2>
          <div class="muted" style="margin-top:6px">
            模板是「做过的活存成骨架，下次直接套」。没有模板时，起草项目由 AI 从零问清楚再做，
            不影响正常使用。要沉淀第一份模板，让 AI 在完成任务后把流程提成模板候选。</div></div>`);

  const inner = `
    <div class="small muted" style="margin:0 0 12px">
      模板是能直接展开成任务的骨架：阶段、任务、每条任务要做到什么算过。
      起草项目时 AI 会先列出可用模板让你选；网页这一页只用于查看，不在这里套用。
    </div>
    ${disabledToggle}
    ${body}`;

  host.innerHTML = inner;
  bindTemplateZone(host, tok);
  if (openId && !(state.tplDetail || {})[openId]) await tplLoadDetail(openId, tok);
}

/** 模板区的交互绑定。容器与重画方式都传进来，页签与整页两条路共用一套。 */
function bindTemplateZone(root, tok) {
  const retry = root.querySelector('#tpl-retry');
  if (retry) retry.onclick = () => rerenderTemplates(tok);

  const dToggle = root.querySelector('#tpl-show-disabled');
  if (dToggle) dToggle.onclick = () => {
    state.tplShowDisabled = !state.tplShowDisabled;
    // 收起详情：勾出停用的会换一批行，留着上一条的展开状态会指向不存在的那条。
    state.tplOpenId = null;
    rerenderTemplates(tok);
  };

  root.querySelectorAll('[data-tpl-open]').forEach((b) => {
    b.onclick = async () => {
      const id = b.dataset.tplOpen;
      if (state.tplOpenId === id) { state.tplOpenId = null; delete state.tplDetail[id]; rerenderTemplates(tok); return; }
      state.tplOpenId = id;
      await rerenderTemplates(tok);
    };
  });
}

/** 模板区重画：在知识库页签里就填那个容器，否则整页重画。
 *  为什么需要它：模板是在页签里渲染的，整页 commitView 会把页签条一起冲掉。 */
async function rerenderTemplates(tok) {
  const zone = document.getElementById('tpl-zone');
  if (zone) return renderTemplates(tok, zone);
}

async function tplLoadDetail(templateId, tok) {
  state.tplDetail = state.tplDetail || {};
  try {
    const d = await api('/v1/templates/' + encodeURIComponent(templateId));
    state.tplDetail[templateId] = { ok: true, data: d };
  } catch (e) {
    state.tplDetail[templateId] = { ok: false, msg: (e && e.message) || '读取失败' };
  }
  if (navCurrent(tok)) rerenderTemplates(tok);
}

function tplRowHtml(t, open) {
  const d = (state.tplDetail || {})[t.template_id];
  const scale = { days: '几天', weeks: '几周', months: '几个月' }[t.scale_hint] || '';
  const meta = [
    t.milestone_count ? t.milestone_count + ' 个阶段' : '',
    t.task_count ? t.task_count + ' 条任务' : '',
    scale,
    // 版本数只在多于一个时说，写着「共 3 版」让人知道这东西改过，
    // 不是假装只有一版；只有一版时不必占位置。
    (t.version_count && t.version_count > 1) ? '共 ' + t.version_count + ' 版' : '',
    t.status !== 'confirmed' ? TPL_STATUS_TEXT[t.status] || t.status : '',
  ].filter(Boolean).join(' · ');
  let detail = '';
  if (open) {
    if (!d) detail = '<div class="small muted" style="padding:12px 0">读取中…</div>';
    else if (!d.ok) detail = `<div class="small" style="padding:12px 0;color:var(--danger)">${esc(d.msg)}</div>`;
    else detail = tplDetailHtml(d.data);
  }
  return `
  <div class="tpl-item${open ? ' is-open' : ''}">
    <button type="button" class="tpl-head" data-tpl-open="${esc(t.template_id)}"
            aria-expanded="${open ? 'true' : 'false'}">
      <span class="tpl-title">${esc(t.title)}</span>
      <span class="tpl-meta">${esc(meta)}</span>
      <span class="tpl-caret">${icon('chevron')}</span>
    </button>
    <div class="tpl-scenario">${esc(t.scenario || '')}</div>
    ${open ? `<div class="tpl-body">${detail}</div>` : ''}
  </div>`;
}

/** 套用记录：这条模板被用过几次、落到哪个项目、做到什么程度。
 *
 *  **默认关闭**（2026-12-03 定，等真实样本攒够再开）。
 *
 *  为什么先不放出来：这套机制至今只被套用过 1 次，而且用的是旧一阶段版，
 *  落到的那个项目只有 1 条任务、还停在待领取。放上去客户会看到
 *  「用过 1 次」，然后看到那个项目没做成 —— 会以为模板没用，
 *  而真相是**还没有人真正用它干完过一件活**。拿坏样本当卖点比不显示更糟。
 *
 *  什么时候开：这套模板在 2–3 个真实项目上跑完、至少有一两个验收通过之后。
 *  打开方式：把 TPL_SHOW_USAGE 改成 true。数据一直在读，不用改后端。 */
const TPL_SHOW_USAGE = false;

function tplUsageHtml(u) {
  if (!TPL_SHOW_USAGE || !u) return '';
  const n = Number(u.usage_count || 0);
  if (!n) {
    return `<div class="tpl-usage">
      <div class="tpl-usage-head">用过 0 次</div>
      <div class="meta">这套做法还没有真实项目用过。第一次套用之后，这里会显示落到哪个项目、做到什么程度。</div>
    </div>`;
  }
  const rows = (u.recent || []).map((r) => {
    const pct = r.task_total ? Math.round(100 * r.task_accepted / r.task_total) : 0;
    const state = r.archived
      ? '项目已归档'
      : (r.task_total && r.task_accepted >= r.task_total ? '已全部验收' : '进行中');
    return `<li>
      <a class="tpl-usage-proj" href="#/projects/${esc(r.project_id)}">${esc(r.project_name)}</a>
      <span class="meta">${esc(r.template_title)}${r.ext_version ? '（' + esc(r.ext_version) + '）' : ''}</span>
      <span class="meta">${r.task_accepted}/${r.task_total} 条任务验收 · ${esc(state)}${r.selected_at ? ' · ' + esc(fmtTime(r.selected_at)) : ''}</span>
    </li>`;
  }).join('');
  const more = n > (u.recent || []).length
    ? `<div class="meta" style="margin-top:6px">只列最近 ${(u.recent || []).length} 次，共 ${n} 次。</div>` : '';
  return `<div class="tpl-usage">
    <div class="tpl-usage-head">用过 ${n} 次</div>
    <ul class="tpl-usage-list">${rows}</ul>
    ${more}
  </div>`;
}

/** 版本行：同一模板的其他版本。只给管理员看，且只有多于一个版本时才出现。 */
function tplVersionsHtml(d) {
  const vs = d.versions || [];
  if (vs.length <= 1) return '';
  const cur = d.template_id;
  return `<details class="fold" style="margin-top:10px">
    <summary>这份模板共 ${vs.length} 版（含停用的历史版）</summary>
    <div class="fold-body"><ul class="tpl-ul">
      ${vs.map((v) => `<li>
        ${v.template_id === cur ? '<b>当前这一版</b>' : '历史版'}
        · v${esc(v.version_seq)} · ${esc(TPL_STATUS_TEXT[v.status] || v.status)}
        ${v.ext_version ? ' · 外部版本 ' + esc(v.ext_version) : ''}
      </li>`).join('')}
    </ul>
    <div class="meta" style="margin-top:6px">
      停用的不会消失：套用过它的项目还要能查出当初用的是哪一版。要重新启用，
      提一条同模板键的新版本再确认，确认后旧版会自动停用——同一模板始终只有一版在用。
    </div></div>
  </details>`;
}

function tplDetailHtml(d) {
  const phases = d.phases || [];
  if (!phases.length) return '<div class="small muted">这条模板里没有任务。</div>';
  return `
    <div class="meta" style="margin-bottom:10px">版本 v${esc(d.version_seq)}${d.ext_version ? ' · 外部版本 ' + esc(d.ext_version) : ''}</div>
    ${tplUsageHtml(d.usage)}
    ${phases.map((ph, pi) => `
      <section class="tpl-phase">
        <div class="tpl-phase-head">
          <span class="tpl-phase-n">${pi + 1}</span>
          <span class="tpl-phase-name">${esc(ph.name)}</span>
          <span class="meta">${(ph.tasks || []).length} 条任务</span>
        </div>
        ${(ph.tasks || []).map((k) => `
          <div class="tpl-task">
            <!-- 一条任务先只给两样：标题 + 一句话目标。要能一口气扫完 12 条任务。
                 要求/验收/检查项全部收进去 —— 摊开一份模板是三四屏，
                 那是「读文档」，不是「看清单」。 -->
            <details class="tpl-task-fold">
              <summary class="tpl-task-sum">
                <span class="tpl-task-title">${esc(k.title)}</span>
                <span class="tpl-task-counts">要求 ${(k.requirements || []).length}
                  · 验收 ${(k.acceptance || []).length}
                  · 检查项 ${(k.checklist || []).length}</span>
              </summary>
              <div class="tpl-task-body">
                ${k.objective ? `<div class="tpl-task-obj">${esc(k.objective)}</div>` : ''}
                ${(k.requirements || []).length ? `
                  <div class="tpl-sec"><span class="tpl-sec-k">要求</span>
                    <ul class="tpl-ul">${k.requirements.map((x) => `<li>${esc(x)}</li>`).join('')}</ul>
                  </div>` : ''}
                ${(k.acceptance || []).length ? `
                  <div class="tpl-sec"><span class="tpl-sec-k">做到什么算过</span>
                    <ul class="tpl-ul">${k.acceptance.map((x) => `<li>${esc(x)}</li>`).join('')}</ul>
                  </div>` : ''}
                ${(k.checklist || []).length ? `
                  <div class="tpl-sec"><span class="tpl-sec-k">检查项（执行时逐条勾）</span>
                    <ul class="tpl-ul">${k.checklist.map((c) => `
                      <li><b>${esc(c.body)}</b>${c.details ? ' —— ' + esc(c.details) : ''}</li>`).join('')}
                    </ul>
                  </div>` : ''}
              </div>
            </details>
          </div>`).join('')}
      </section>`).join('')}
    ${tplVersionsHtml(d)}`;
}

// ── 站内通知 ────────────────────────────────────────────────

const INBOX_EVENT_TEXT = {
  task_returned: '任务被退回',
  question_asked: '有人提问等你答',
  submission_pending: '成果等你审',
  plan_pending: '计划/变更等你审',
  task_handover: '任务交接给你',
  change_ready_to_apply: '变更等你应用',
  plan_ready_to_publish: '计划等你发布',
  task_assigned: '新任务派给你',
  awaiting_submit_overdue: '你领的活超时未交',
  question_answered: '你的提问被答复',
  submission_accepted: '你的成果已通过',
  knowledge_confirmed: '你提的知识已采纳',
  knowledge_rejected: '你提的知识未采纳',
  change_applied: '变更已生效',
  task_cancelled: '任务被取消',
};

const notificationButton = document.getElementById('notification-entry');
const notificationCenter = { dialog: null, mode: 'unread', offset: 0, items: [], request: 0 };
const NOTIFICATION_PAGE_SIZE = 20;

if (notificationButton) {
  notificationButton.innerHTML = icon('bell') + '<span class="notification-badge" aria-hidden="true" hidden></span>';
  notificationButton.onclick = openNotificationCenter;
}

async function updateNotificationBadge() {
  if (!notificationButton || !state.authed || state.me?.must_change_password) return;
  notificationButton.hidden = false;
  try {
    const result = await api('/v1/my/inbox?state=unread&limit=1');
    if (!state.authed || notificationButton.hidden) return;
    const badge = notificationButton.querySelector('.notification-badge');
    const count = result.total;
    badge.textContent = count > 99 ? '99+' : String(count || '');
    badge.hidden = !count;
    notificationButton.setAttribute('aria-label', count ? `系统通知，${count} 条未读` : '系统通知');
  } catch {
    // 摘要读取失败时，列表入口仍可使用并可重试。
  }
}

function openNotificationCenter() {
  if (!state.authed) return;
  const center = notificationCenter;
  if (!center.dialog) {
    center.dialog = element('dialog', 'sheet notification-sheet', `
      <div class="sheet-head"><h2 id="notification-title">系统通知</h2>
        <button class="sheet-close" type="button" data-notification-close aria-label="关闭通知">×</button>
      </div>
      <div class="sheet-body notification-body"></div>`);
    center.dialog.setAttribute('aria-labelledby', 'notification-title');
    document.body.appendChild(center.dialog);
    center.dialog.addEventListener('close', () => {
      center.request++;
      document.body.classList.remove('sheet-open');
      if (!notificationButton.hidden) notificationButton.focus({ preventScroll: true });
    });
    center.dialog.addEventListener('click', event => {
      const control = event.target.closest('[data-notification-close],[data-notification-mode],[data-notification-page],[data-notification-detail],[data-notification-back],[data-notification-target]');
      if (!control) return;
      if (control.hasAttribute('data-notification-close') || control.hasAttribute('data-notification-target')) {
        center.dialog.close();
      } else if (control.dataset.notificationMode) {
        center.mode = control.dataset.notificationMode;
        center.offset = 0;
        showNotificationList();
      } else if (control.dataset.notificationPage) {
        center.offset = Math.max(0, center.offset + Number(control.dataset.notificationPage) * NOTIFICATION_PAGE_SIZE);
        showNotificationList();
      } else if (control.dataset.notificationDetail) {
        const item = center.items.find(x => x.item_id === control.dataset.notificationDetail);
        if (item) showNotificationDetail(item);
      } else {
        showNotificationList();
      }
    });
  }
  center.mode = 'unread';
  center.offset = 0;
  if (!center.dialog.open) {
    center.dialog.showModal();
    document.body.classList.add('sheet-open');
  }
  apiCacheClear('/v1/my/inbox');
  showNotificationList();
  updateNotificationBadge();
}

function notificationLabel(item) {
  return INBOX_EVENT_TEXT[item.event_type] || '系统消息';
}

async function showNotificationList() {
  const center = notificationCenter;
  const version = ++center.request;
  const body = center.dialog.querySelector('.notification-body');
  const modes = [['unread', '未读'], ['all', '全部']].map(([key, label]) =>
    `<button type="button" class="chip${center.mode === key ? ' is-active' : ''}"
      aria-pressed="${center.mode === key}" data-notification-mode="${key}">${label}</button>`).join('');
  body.innerHTML = `<div class="notification-filters" aria-label="通知筛选">${modes}</div>
    <div id="notification-list" aria-live="polite">读取中…</div>`;
  const list = body.querySelector('#notification-list');
  try {
    const params = new URLSearchParams({
      state: center.mode === 'unread' ? 'unread' : '',
      offset: String(center.offset), limit: String(NOTIFICATION_PAGE_SIZE),
    });
    const result = await api('/v1/my/inbox?' + params.toString());
    if (!center.dialog.open || center.request !== version) return;
    center.items = result.items || [];
    list.innerHTML = center.items.length ? `
      <ul class="notification-list">${center.items.map(item => `
        <li>
          <button type="button" class="notification-item" data-notification-detail="${esc(item.item_id)}">
            <span class="notification-item-main"><strong>${esc(notificationLabel(item))}</strong>
              <span class="muted small">${esc([item.project_name, item.task_title].filter(Boolean).join(' · '))}</span>
            </span>
            <span class="muted small">${item.state === 'unread' ? '未读 · ' : ''}${esc(fmtTime(item.created_at))}</span>
          </button>
        </li>`).join('')}</ul>` : '<p class="empty">目前没有通知。</p>';
    if (center.offset > 0 || center.offset + center.items.length < result.total) {
      list.insertAdjacentHTML('beforeend', `<div class="notification-filters">
        ${center.offset ? '<button type="button" class="btn-ghost" data-notification-page="-1">上一页</button>' : ''}
        ${center.offset + center.items.length < result.total ? '<button type="button" class="btn-ghost" data-notification-page="1">下一页</button>' : ''}
      </div>`);
    }
  } catch (e) {
    if (center.dialog.open && center.request === version) {
      list.innerHTML = `<p class="banner err">${esc(e.message)}</p>
        <button type="button" class="btn-ghost" data-notification-back>重试</button>`;
    }
  }
}

async function showNotificationDetail(item) {
  const center = notificationCenter;
  const version = ++center.request;
  const body = center.dialog.querySelector('.notification-body');
  const href = item.task_id ? '#/tasks/' + encodeURIComponent(item.task_id)
    : item.project_id ? '#/projects/' + encodeURIComponent(item.project_id)
    : (item.subject_type === 'project_draft' ? '#/projects?open=plan' : '');
  const targetLabel = item.task_id ? '查看相关任务' : (item.project_id ? '查看相关项目' : '查看计划与变更');
  body.innerHTML = `
    <div class="notification-filters"><button type="button" class="btn-ghost" data-notification-back>返回通知列表</button></div>
    <h3>${esc(notificationLabel(item))}</h3>
    <p class="small muted">${esc([fmtTime(item.created_at), item.project_name, item.task_title].filter(Boolean).join(' · '))}</p>
    ${item.summary ? `<p class="notification-summary">${esc(plainText(item.summary))}</p>` : ''}
    ${href ? `<a class="btn-ghost" href="${esc(href)}" data-notification-target>${esc(targetLabel)}</a>` : ''}
    <p class="small" role="status" data-notification-status></p>`;
  body.querySelector('[data-notification-back]').focus({ preventScroll: true });
  if (item.state === 'unread') {
    try {
      await apiSend('POST', '/v1/my/inbox/' + encodeURIComponent(item.item_id) + '/read');
      updateNotificationBadge();
    } catch (e) {
      if (center.dialog.open && center.request === version) {
        body.querySelector('[data-notification-status]').textContent = '标记已读失败：' + e.message;
      }
    }
  }
}

/** 首页的行动清单根据工作对象的当前状态生成。 */
function appSectionHtml() {
  const snapshot = homeSnapshot || { pending: [], waiting: [], projects: [], errors: {} };
  const n = (snapshot.pending || []).length;
  return '<section class="cockpit-inbox" aria-labelledby="home-inbox-title">'
    + '<div class="cockpit-inbox-head"><h2 id="home-inbox-title">待我处理</h2>'
    + (n > 4
      ? '<button type="button" class="cockpit-link" data-home-group="pending">全部 ' + n + ' 项 ›</button>'
      : '')
    + '</div><div class="cockpit-list">' + homeContent('pending') + '</div></section>';
}

// 列表层的死锁提示。任务详情页已经有一张完整的提示卡，但只看列表的人
// 会把「待审核」当成有人该审——实际没人有权审，成果会一直卡住。
function reviewerGapNote(t) {  if (t.status !== 'review' || t.reviewer) return '';
  return '<div class="meta" style="color:var(--danger)">未指定审核人，成果无法进入审核</div>';
}
// ---------------------------------------------------------------- 项目

/** 当前阶段：第一个还有未完成任务（未验收）的里程碑；都做完了就取最后一个。 */
function currentPhaseName(ms) {
  if (!ms || !ms.length) return '';
  const mt = (m) => Number(m.total || 0);
  const ma = (m) => Number(m.accepted || 0);
  let i = ms.findIndex((m) => ma(m) < mt(m));
  if (i < 0) i = ms.length - 1;
  return ms[i] ? ms[i].name : '';
}

// 项目状态筛选也要记住：从项目详情返回列表时，人刚选的条件不该丢。
// 做法与任务侧的关系/状态筛选**同一套**（localStorage 记住 key，不存业务正文）。
const PROJ_FILTER_KEY = 'cube:proj:filter';
const PROJ_FILTERS = ['all', 'doing', 'done'];

function readProjFilter() {
  try {
    const v = localStorage.getItem(PROJ_FILTER_KEY);
    return (v && PROJ_FILTERS.includes(v)) ? v : 'all';
  } catch { return 'all'; }
}
function writeProjFilter(v) {
  try { localStorage.setItem(PROJ_FILTER_KEY, v); } catch { /* 忽略 */ }
}

/** 折叠面板现在是不是展开的。整页重画会把它重置成默认收起，
 *  重画前用它记一下，重画后恢复——否则点一次筛选就要重新点开一次。 */
function isFoldOpen(sel) {
  const el = document.querySelector(sel);
  return !!(el && el.open);
}

/** 「计划与变更」按钮上的待处理数字（2026-11-27）。
 *  数字来自服务端队列，与弹窗里看到的条数是同一个源——
 *  按钮上写几件，点开就得是几件，不能两个口径。 */
async function updateProjectQueueBadge() {
  // 同一次请求同时喂两个地方：按钮上的待处理数量 + 项目区的「未发布草案」提示。
  // 不为了一个提示再发一次请求。
  const badge = document.getElementById('proj-queue-badge');
  const note = document.getElementById('draft-note');
  try {
    const q = await api('/v1/my/review-queue');
    paintDraftNote(note, q);
    const n = ((q && q.plan_reviews_pending) || []).length
      + ((q && q.change_reviews_pending) || []).length
      + ((q && q.my_plans_waiting_review) || []).length
      + ((q && q.my_plans_waiting_authorization) || []).length
      + ((q && q.my_changes_ready_to_apply) || []).length
      + ((q && q.drafts_ready_to_publish) || []).length;
    if (!badge) return;
    if (n > 0) { badge.textContent = String(n); badge.hidden = false; }
    else { badge.textContent = ''; badge.hidden = true; }
  } catch {
    if (badge) badge.hidden = true;
    if (note) note.hidden = true;
  }
}

/** 项目区的「尚未发布」提示。
 *
 * 为什么要有：草案不落地成项目，项目列表里就什么都看不到，
 * 于是「有计划但还没发布」这件事在看板上是隐形的 —— 人会以为没人在起草。
 * 这里只说两件真事：还在等我审的草案几份、我起草但还没发出去的几份。
 * 一份都没有就整块藏起来，不显示「0 份」占位。
 */
function paintDraftNote(el, q) {
  if (!el) return;
  const toReview = ((q && q.plan_reviews_pending) || []).length;
  const mine = ((q && q.my_plans_waiting_review) || []).length
    + ((q && q.my_plans_waiting_authorization) || []).length
    + ((q && q.drafts_ready_to_publish) || []).length;
  const bits = [];
  if (toReview) bits.push('等你审的草案 ' + toReview + ' 份');
  if (mine) bits.push('你起草但尚未发布的草案 ' + mine + ' 份');
  if (!bits.length) { el.hidden = true; el.textContent = ''; return; }
  el.hidden = false;
  el.textContent = bits.join(' · ') + ' — 在「计划与变更」里打开';
}

async function renderProjects(tok = state.navTok) {
  // 原来这里是「先 await 项目列表 → 再逐个项目补里程碑与任务 → 全部读完才 commitView」，
  // 期间地址已经切到「项目」，正文却还停在上一页（旧页面暂留），读完才整页跳过去。
  // 现在拆成两步：先 commitView 加载态（闸门照旧），再按需补全。
  if (!commitView(tok, `
    <div class="page-bar">
      <div>
        <h1>项目</h1>
        <div class="page-sub">正在读取项目…</div>
      </div>
    </div>`, 'view')) return;

  // 默认**不含已归档项目**：看板只显示还在进行中的项目。
  // 勾上「含已归档」才带上——与 HTTP /v1/projects?include_archived= 同名同默认。
  const body = await api(`/v1/projects?include_archived=${state.includeArchived ? 'true' : 'false'}`);
  // 过期导航（导航序号闸门）不碰 DOM。
  if (!navCurrent(tok)) return;
  state.projects = body.projects || [];

  // 恢复上次选的项目状态筛选：人从项目详情返回列表，条件不丢。
  state.projFilter = readProjFilter();
  state.projQuery = '';

  // 先用**项目自身已有的事实**把列表画出来（名称、类型、进度都是真字段）。
  // 说明句与当前阶段随后按需补上——不必等所有项目都读完才见页面。
  state.projectCards = state.projects.map((p) => ({ p, one: p.objective || '', phase: '' }));

  if (!commitView(tok, `
    <div class="page-bar">
      <div>
        <h1>项目</h1>
      </div>
      <div class="page-bar-right">
        <div class="searchbox">
          ${icon('search', 'ico')}
          <input id="proj-q" type="search" placeholder="搜索项目" autocomplete="off" aria-label="搜索项目" />
        </div>
        <!-- 计划与变更：照 UI 设计包，和搜索同一行，点开是弹窗，不铺在页面里。
             待处理数量直接写在按钮上（有才显示），不用单独一行提示。 -->
        <button class="btn-ghost project-queue-trigger" type="button" data-project-review
                aria-haspopup="dialog">
          ${icon('clipboard')}<span>计划与变更</span><span class="pqt-badge" id="proj-queue-badge" hidden></span>
        </button>
      </div>
    </div>

    ${projectSections('projects')}
    <details class="filter-fold" id="proj-filter-fold">
      <summary class="filter-fold-sum">
        <span class="ff-label">${icon('filter')||''} 筛选</span>
        <span class="ff-summary" id="proj-filter-summary">${state.projFilter === 'all' && !state.includeArchived ? '默认：进行中项目' : (state.projFilter === 'all' ? '全部状态' : (state.projFilter === 'doing' ? '进行中' : '已完成')) + (state.includeArchived ? ' · 含已归档' : '')}</span>
      </summary>
      <div class="filterbar" id="proj-filters" role="group" aria-label="项目状态筛选">
        <button class="chip${state.projFilter === 'all' ? ' is-active' : ''}" data-pf="all">全部</button>
        <button class="chip${state.projFilter === 'doing' ? ' is-active' : ''}" data-pf="doing">进行中</button>
        <button class="chip${state.projFilter === 'done' ? ' is-active' : ''}" data-pf="done">已完成</button>
        <button class="chip${state.includeArchived ? ' is-active' : ''}" id="proj-arch"
          aria-pressed="${state.includeArchived ? 'true' : 'false'}">含已归档</button>
      </div>
      <!-- 未发布草案提示（2026-11-29 补）：项目区要能看见「有草案还没发布」。
           数据来自 /v1/my/review-queue 的 my_plans_waiting_review 与
           plan_reviews_pending，读不到就整块不显示，不编数字。 -->
      <div id="draft-note" class="draft-note" hidden></div>

      <!-- 清除筛选放在面板底部的同一条底栏里（2026-11-27）。
           原来它跟条件挤在同一个 flex 行里、靠 margin-left:auto 顶到最右，
           看起来像个孤立按钮，跟左边条件不在一个视觉组里。 -->
      <div class="filter-foot">
        <span class="filter-note" id="proj-note"></span>
        <button class="btn-ghost pf-clear" type="button" id="proj-filter-clear">清除筛选</button>
      </div>
    </details>

    <div id="proj-list" class="proj-list"></div>`, 'view')) return;

  paintProjectCards();

  // 计划与变更：按钮点开审核队列弹窗（二级面板），页面上不再铺一块。
  const queueBtn = view.querySelector('[data-project-review]');
  if (queueBtn) queueBtn.onclick = () => openReviewQueue();
  // 按钮上的待处理数量：读一次队列，有就显示数字，没有就藏起来。
  updateProjectQueueBadge();
  // 深链接 #/projects?open=plan：直接打开审核队列弹窗。
  if (location.hash.indexOf('open=plan') >= 0) openReviewQueue();

  const q = $('#proj-q');
  if (q) {
    q.addEventListener('input', () => { state.projQuery = q.value.trim(); paintProjectCards(); });
  }
  // 整页重画后恢复筛选面板的展开状态：点「含已归档」或「清除筛选」时
  // 面板不该自己收回去——用户的动作是改条件，不是关面板。
  if (state.projFilterOpen) {
    const fold = document.getElementById('proj-filter-fold');
    if (fold) fold.open = true;
  }
  const bar = $('#proj-filters');
  if (bar) {
    bar.querySelectorAll('[data-pf]').forEach((b) => {
      b.onclick = () => {
        state.projFilter = b.dataset.pf;
        // 记住：返回列表时条件不丢（与任务侧筛选同一套做法）。
        writeProjFilter(state.projFilter);
        bar.querySelectorAll('[data-pf]').forEach((x) => x.classList.toggle('is-active', x === b));
        paintProjectCards();
      };
    });
  }
  // 「含已归档」：必须重新取一次列表——归档项目默认不在返回里。
  // 但**不整页重画**：整页重画会滚回顶部、丢掉筛选面板展开状态，
  // 看起来就跟别的筛选项不一样（老大 2026-11-27 报的正是这个）。
  // 现在只重取数据 + 重画卡片，页面位置和面板状态都不动。
  const archBtn = $('#proj-arch');
  if (archBtn) {
    archBtn.onclick = async () => {
      const next = !state.includeArchived;
      archBtn.disabled = true;
      try {
        const body2 = await api(`/v1/projects?include_archived=${next ? 'true' : 'false'}`);
        state.includeArchived = next;
        state.projects = body2.projects || [];
        state.projectCards = state.projects.map((p) => ({ p, one: p.objective || '', phase: '' }));
        archBtn.classList.toggle('is-active', next);
        archBtn.setAttribute('aria-pressed', next ? 'true' : 'false');
        paintProjectCards();
        // 摘要行跟着更新（「含已归档」是摘要的一部分）
        const sum = document.getElementById('proj-filter-summary');
        if (sum) {
          const base = state.projFilter === 'all' ? '全部状态'
            : (state.projFilter === 'doing' ? '进行中' : '已完成');
          sum.textContent = base + (next ? ' · 含已归档' : '');
        }
        // 补充数据（说明句、当前阶段）后台拉，不阻塞按钮反馈
        fillProjectCards(state.navTok);
      } catch (e) {
        // 读不到就说读不到，不能默默失败让按钮看起来"没反应"
        const note = document.getElementById('proj-note');
        if (note) note.textContent = '归档项目读取失败：' + (e.message || '连接失败');
      } finally {
        archBtn.disabled = false;
      }
    };
  }
  const pclear = $('#proj-filter-clear');
  if (pclear) pclear.onclick = () => clearProjectFilters();

  // 说明句与当前阶段随后补上（2026-11-27 改）。
  //
  // **不 await**：项目卡的主数据（名称/进度/日期/成员）在 paintProjectCards
  // 时已经画完了，"一句话说明 + 当前阶段"是锦上添花。
  // 原来这里 await 会把整页返回卡住——13 个项目逐个补里程碑，
  // 实测要 2-3 秒，老板点了导航以为没反应。现在后台补，画完就回。
  fillProjectCards(tok);
}

// 项目卡补充数据：**受控并发**补取里程碑与任务，读完一个回填一个。
// 不再「所有项目逐个读完才画页面」——那是旧页暂留的根因。
// 过期导航保护沿用导航序号闸门（navCurrent），不另写一套。
const PROJ_FILL_CONCURRENCY = 3;

/** 清除项目筛选（用户主动点的那个动作）。
 *
 * 单独成函数而不是内联在 renderProjects 里，是为了让「进入列表页」与
 * 「用户主动清空条件」在代码上分得开：前者只能**读回**上次的选择，
 * 后者才是真的复位。混在一起时，读代码的人（和守卫用例）分不清
 * 哪一处复位是无条件的 —— 那正是「返回列表筛选被重置」这个缺陷的成因。
 */
async function clearProjectFilters() {
  const hadArch = state.includeArchived;
  state.projFilter = 'all';
  writeProjFilter('all');
  state.projQuery = '';
  const qi = $('#proj-q');
  if (qi) qi.value = '';
  state.includeArchived = false;
  document.querySelectorAll('#proj-filters [data-pf]').forEach((x) => {
    x.classList.toggle('is-active', x.dataset.pf === 'all');
  });
  const ab = document.getElementById('proj-arch');
  if (ab) { ab.classList.remove('is-active'); ab.setAttribute('aria-pressed', 'false'); }
  if (hadArch) {
    // 之前带了归档项目，现在要重新取一次列表把它们去掉
    try {
      const b2 = await api('/v1/projects?include_archived=false');
      state.projects = b2.projects || [];
      state.projectCards = state.projects.map((p) => ({ p, one: p.objective || '', phase: '' }));
    } catch { /* 取不到就保持现状，不假装清掉了 */ }
  }
  paintProjectCards();
  const sum = document.getElementById('proj-filter-summary');
  if (sum) sum.textContent = '全部状态';
}

async function fillProjectCards(tok) {
  const cards = state.projectCards || [];
  if (!cards.length) return;
  let next = 0;
  const worker = async () => {
    while (next < cards.length) {
      const c = cards[next++];
      if (!c) return;
      const ms = await projectMilestonesWithTasks(c.p.project_id);
      c.one = c.p.objective || projectOneLiner(c.p.project_id, ms);
      c.phase = currentPhaseName(ms);
      // 过期导航不碰 DOM。
      if (!navCurrent(tok)) return;
      paintProjectCards();
    }
  };
  const n = Math.min(PROJ_FILL_CONCURRENCY, cards.length);
  const workers = [];
  for (let i = 0; i < n; i++) workers.push(worker());
  await Promise.all(workers);
}

function paintProjectCards() {
  const box = $('#proj-list');
  if (!box) return;
  const all = state.projectCards || [];
  const f = state.projFilter || 'all';
  const q = (state.projQuery || '').toLowerCase();
  const rows = all.filter(({ p, one }) => {
    const total = Number(p.total || 0);
    const accepted = Number(p.accepted || 0);
    if (f === 'doing') {
      if (total > 0 && accepted >= total) return false;
      if (total === 0 && !Number(p.in_progress || 0) && !Number(p.pending_review || 0)) return false;
      return true;
    }
    if (f === 'done') return total > 0 && accepted >= total;
    return true;
  }).filter(({ p, one }) => {
    if (!q) return true;
    return `${p.name} ${one || ''}`.toLowerCase().includes(q);
  });

  const note = $('#proj-note');
  if (note) note.textContent = `共 ${rows.length} 个项目`;
  const psum = $('#proj-filter-summary');
  if (psum) {
    const f = state.projFilter === 'doing' ? '进行中' : state.projFilter === 'done' ? '已完成' : '全部状态';
    psum.textContent = `${f}${state.includeArchived ? ' · 含已归档' : ''} · 共 ${rows.length} 个`;
  }

  if (!rows.length) {
    box.innerHTML = `<div class="card"><div class="empty">${
      (state.projectCards || []).length
        ? '没有符合条件的项目。换个筛选或清空搜索词。'
        : '暂无项目。请在已连接的 AI 工具中向 AI 秘书提出立项，由它拟定计划供你确认。'
    }</div></div>`;
    return;
  }

  // UX13：同名项目必须能分开看。
  // **只在真的有同名时**补一个真实短编号（project_id 后 6 位）——
  // 给所有项目都加编号会把列表弄脏，而且编号本身不是给人读的语义。
  const nameCount = new Map();
  for (const c of all) {
    const k = (c.p && c.p.name) || '';
    nameCount.set(k, (nameCount.get(k) || 0) + 1);
  }

  box.innerHTML = rows.map(({ p, one, phase }) => {
    const pct = p.progress_percent || 0;
    const pending = Number(p.pending_review || 0);
    const stTag = pending > 0 ? 'review'
      : (p.total && p.accepted === p.total ? 'accepted'
        : (p.in_progress > 0 ? 'in_progress' : 'ready'));
    const dup = (nameCount.get(p.name || '') || 0) > 1;
    const shortId = dup ? shortProjectId(p.project_id) : '';
    return `<button class="proj-card" data-go="/projects/${esc(p.project_id)}">
      <span class="proj-ico">${icon('folder')}</span>
      <span class="proj-body">
        <span class="proj-head">
          <span class="proj-name-wrap">
            <span class="proj-name">${esc(p.name)}</span>
            ${shortId ? `<span class="proj-id">编号 ${esc(shortId)}</span>` : ''}
          </span>
          <span class="proj-tags">
            ${p.archived ? '<span class="tag archived">已归档</span>' : ''}
            ${tag(stTag)}
          </span>
        </span>
        ${one ? `<span class="proj-desc">${esc(one)}</span>` : ''}
        ${phase ? `<span class="proj-phase">${icon('layers')} 当前阶段 · ${esc(phase)}</span>` : ''}
        ${projectFactsHtml(p)}
      </span>
      <span class="proj-right">
        <span class="proj-progress">
          <span class="pr-top"><span>已验收 ${p.accepted || 0}/${p.total || 0}</span><span class="pr-pct">${pct}%</span></span>
          <span class="pbar"><i style="width:${pct}%"></i></span>
        </span>
        ${pending ? `<span class="proj-warn">${icon('warning')} ${pending} 项待审核</span>` : ''}
      </span>
      <span class="caret">${icon('chevron')}</span>
    </button>`;
  }).join('');
}

/** 项目日志（项目级时间线）。
 *
 * 为什么做成**按钮 + 弹窗**（2026-11-30 Owner 定）：
 * 这条流水是「换人接手能看懂」的依据，但它**不该占着项目的页面**——
 * 铺在项目详情里，进度、里程碑、任务全被挤到下面。
 * 所以页面上只留一个按钮（跟归档那一排放一起），点开弹窗看，
 * 弹窗里先看列表，点某一条看详情。
 *
 * 弹窗里点某一条**不再发请求**：列表接口已经把整条数据给全了
 * （正文、下一步、时间、人），就地展开即可 —— 少一次往返，少一个接口。
 */
const PLOG_KIND_TEXT = {
  status: '进展', delivery: '交付', review: '审核',
  decision: '决定', blocker: '阻塞', risk: '风险', next: '下一步',
};

function plogKindText(kind) {
  return PLOG_KIND_TEXT[kind] || kind || '';
}

/** 一条日志的时间与署名。 */
function plogMetaText(x) {
  const t = String(x.created_at || '').slice(0, 16).replace('T', ' ');
  const who = x.actor_name || (x.by_system ? '系统' : '');
  return (who ? t + ' · ' + who : t);
}

/** 页面上那个按钮：跟归档并排放，说清有多少条。 */
function projectLogButtonHtml(total) {
  const n = Number(total || 0);
  return '<button class="btn-ghost" type="button" id="proj-logs">'
    + icon('clipboard')
    + '<span>项目日志</span>'
    + (n ? '<span class="pqt-badge">' + n + '</span>' : '')
    + '</button>';
}

/** 弹窗里的一条（列表与详情共用一套渲染）。 */
function projectLogRowHtml(x, detail) {
  const head = '<div class="plog-head"><span class="tag">'
    + esc(plogKindText(x.kind))
    + '</span><span class="meta">' + esc(plogMetaText(x)) + '</span></div>';
  const body = '<div class="plog-body">' + esc(x.body || '') + '</div>';
  const next = x.next_step
    ? '<div class="plog-next">下一步：' + esc(x.next_step) + '</div>'
    : (x.by_system ? '' : '<div class="plog-next warn">缺「下一步」</div>');
  const task = (detail && x.task_id)
    ? '<div class="meta">关联任务：' + esc(x.task_title || x.task_id) + '</div>'
    : '';
  if (detail) {
    return '<div class="plog-detail">' + head + body + next + task + '</div>';
  }
  // 列表里也要显示「下一步」——这条日志的全部意义就是「下一步谁干什么」，
  // 少了它，列表就只剩一堆发生过的事。（这里漏过一次：next 算了却没拼上。）
  return '<button class="plog-item" type="button" data-plog-open="' + esc(x.log_id) + '">'
    + head + body + next + '<span class="plog-open-hint">看详情</span></button>';
}

/** 弹窗正文：列表，或某一条的详情。 */
function projectLogSheetHtml(logs, total, openId) {
  const list = logs || [];
  if (!list.length) {
    return '<div class="meta">这个项目还没有日志。任务开始、交成果、审核结论会自动记；'
      + '「定了什么 / 卡在哪 / 风险 / 下一步」由执行方补写。</div>';
  }
  const open = openId ? list.find((x) => x.log_id === openId) : null;
  if (open) {
    // 详情只有这一条。想看别的，回到列表再点。
    // （原来详情下面还把整份列表再列一遍——那是自己加的第三层，去掉。）
    return '<button class="btn-ghost btn-mini" type="button" data-plog-back>返回列表</button>'
      + projectLogRowHtml(open, true);
  }
  const n = Number(total || list.length);
  const more = n > list.length
    ? '<div class="meta">只显示最近 ' + list.length + ' 条，一共 ' + n + ' 条。</div>'
    : '';
  return '<div class="meta">共 ' + n + ' 条（最近的在上）。点一条看详情。</div>'
    + '<ol class="plog-list">' + list.map((x) => projectLogRowHtml(x, false)).join('') + '</ol>'
    + more;
}

async function renderProjectDetail(projectId, tok = state.navTok) {
  // 先切页画骨架（2026-11-27）：项目详情要读两个接口（项目 + 里程碑），
  // 原来都等完才画，点进去要空等。
  if (!commitView(tok, skeleton('项目详情', 5), 'view')) return;
  const p = (await api(`/v1/projects/${encodeURIComponent(projectId)}`));
  // 里程碑计数与列表、首页同一个口径（服务端已统一），
  // 这里仍然做 || 0 兜底：字段缺失时显示「没取到」而不是 NaN。
  const detail = (await api(`/v1/projects/${encodeURIComponent(projectId)}/milestones`)).milestones || [];
  // 项目日志：**页面不读它**。页面上只有一个按钮（跟归档那一排放一起），
  // 点开弹窗时才去读 —— 页面加载不为一堆日志多跑一趟接口。
  // 这里只取一个**总数**给按钮上的数字（读失败就不显示数字，不影响页面）。
  let logTotal = 0;
  try {
    const r = await api(`/v1/projects/${encodeURIComponent(projectId)}/logs?limit=1`);
    logTotal = Number(r.total || 0);
  } catch (e) { /* 读不到就不显示数字，按钮照样能点开 */ }

  // 全部里程碑都要看得见，但只展开「当前阶段」：
  // 当前 = 第一个还有未完成任务（未 accepted）的里程碑；都做完了就展开最后一个。
  const mt = (m) => Number(m.total || 0);
  const ma = (m) => Number(m.accepted || 0);
  let currentIdx = detail.findIndex((m) => ma(m) < mt(m));
  if (currentIdx < 0) currentIdx = Math.max(0, detail.length - 1);

  const total = detail.reduce((a, m) => a + mt(m), 0);
  const accepted = detail.reduce((a, m) => a + ma(m), 0);
  const pending = detail.reduce((a, m) => a + Number(m.pending_review || 0), 0);
  const running = detail.reduce((a, m) => a + Number(m.in_progress || 0), 0);
  const pct = total ? Math.round(100 * accepted / total) : 0;

  // 归档／恢复入口：只给**有权的人**看（项目负责人／manager，或本公司管理员）。
  // 这只是界面不给「点了没用的按钮」；**真正的权限判定在后端**。
  const canArchive = ['owner', 'manager'].includes(p.my_role) || state.isAdmin;

  // TASK-015：里程碑区先算好字符串，避免模板里嵌套条件表达式。
  const msHtml = detail.length === 0
    ? `<div class="card">${empty('这个项目还没有里程碑')}</div>`
    : `<div class="ms-layout" data-project="${esc(projectId)}">
      <section class="ms-rail" aria-label="全部里程碑">
        <div class="grp-h">项目里程碑</div>
        <ol class="ms-node-list">
          ${detail.map((m, i) => `<li><button type="button" class="ms-node${i === currentIdx ? ' is-active' : ''}"
            data-ms-select="${esc(m.milestone_id)}" aria-pressed="${i === currentIdx}"
            aria-controls="ms-task-panel">
            <span class="ms-node-idx">${String(i + 1).padStart(2, '0')}</span>
            <span class="ms-node-name">${esc(m.name)}</span>
            <span class="ms-node-meta">${ma(m)}/${mt(m)} 完成${Number(m.pending_review || 0) ? ` · ${Number(m.pending_review)} 待审` : ''}</span>
          </button></li>`).join('')}
        </ol>
      </section>
      <aside class="ms-task-panel" id="ms-task-panel" aria-label="里程碑任务">
        <div class="grp-h">里程碑任务</div>
        <div id="ms-task-body" class="ms-task-body">${empty('正在读取这一阶段的任务…')}</div>
      </aside>
    </div>`;
  if (!commitView(tok, `
    ${backBar('#/projects', '返回项目')}
    <div class="card project-hero">
      <div class="row project-name-row"><h1 class="project-name-title">${esc(p.name)}</h1>
        ${p.archived ? '<span class="tag archived">已归档</span>' : ''}</div>
      ${p.objective ? `<div class="project-goal">
        <div class="project-goal-label"><i class="goal-mark" aria-hidden="true"></i>项目目标</div>
        <p class="project-goal-text">${esc(p.objective)}</p>
      </div>` : ''}
      <div class="proj-facts-block">${projectFactsHtml(p)}</div>
      ${projectTemplateUsedHtml(p)}

      <div class="stat-block">
        <div class="sum">
          <span class="sum-k">审核通过</span><span class="sum-v">${accepted}/${total}</span>
          <span class="sum-k">待审</span><span class="sum-v">${pending}</span>
          <span class="sum-k">进行中</span><span class="sum-v">${running}</span>
        </div>
        <div class="bar"><i style="width:${pct}%"></i></div>
        <div class="meta">进度只统计「审核通过」的任务。提交但没审的不算完成。</div>
      </div>
    </div>
    <div class="card">
      <div class="row" style="gap:var(--sp-2);flex-wrap:wrap">
        ${projectLogButtonHtml(logTotal)}
        ${canArchive ? (p.archived
          ? '<button class="btn-ghost" type="button" id="proj-restore">恢复项目</button>'
          : '<button class="btn-ghost" type="button" id="proj-archive">归档项目</button>') : ''}
      </div>
      ${p.archived && p.archived_reason
        ? `<div class="meta" style="margin-top:var(--sp-2)">归档原因：${esc(p.archived_reason)}</div>` : ''}
      ${p.archived && p.archived_at
        ? `<div class="meta">归档时间：${esc(String(p.archived_at).slice(0, 19).replace('T', ' '))}</div>` : ''}
    </div>
    ${msHtml}`)) return;

  // 归档／恢复。危险动作**不常驻**在阅读页上：入口就在项目详情这一处，
  // 点下去才问原因；确认后回到详情页看新状态。
  const archBtn = view.querySelector('#proj-archive');
  // 项目日志弹窗（2026-11-30 Owner 定：按钮 + 弹窗，不占页面）。
  // 复用现成的原生 dialog 模式：Esc 能关、点遮罩能关、背景锁滚、关后焦点归位。
  // PC 与手机同一套：.sheet 的宽度与移动端全屏规则已经在样式里定好了。
  const logBtn = view.querySelector('#proj-logs');
  if (logBtn) logBtn.onclick = () => openProjectLogSheet(projectId);
  if (archBtn) {
    archBtn.onclick = async () => {
      const reason = await askReason(
        '归档项目',
        '归档后这个项目不能再做任务操作，历史记录都会保留。',
        '归档原因（必填）',
        '例如：本期已交付，转入归档');
      if (!reason) return;
      const r = await postAction(`/v1/projects/${encodeURIComponent(projectId)}/archive`,
        { reason }, '项目已归档。历史记录仍然可以查看。');
      if (r) renderProjectDetail(projectId, tok);
    };
  }
  const restoreBtn = view.querySelector('#proj-restore');
  if (restoreBtn) {
    restoreBtn.onclick = async () => {
      const ok = window.confirm(
        '恢复后可以继续安排工作；已取消的任务保持原状态。\n'
        + '确定恢复吗？');
      if (!ok) return;
      const r = await postAction(`/v1/projects/${encodeURIComponent(projectId)}/restore`,
        {}, '项目已恢复。');
      if (r) renderProjectDetail(projectId, tok);
    };
  }

  // 里程碑右栏：只显示当前选中节点；切换节点用同一套 navSeq 闸门防晚到覆盖。
  if (!detail.length) return;
  const selMs = (state.projMilestoneCtx && state.projMilestoneCtx.projectId === projectId
    && detail.some((m) => m.milestone_id === state.projMilestoneCtx.selectedMs))
    ? state.projMilestoneCtx.selectedMs : detail[currentIdx].milestone_id;
  const keepExpanded = (state.projMilestoneCtx && state.projMilestoneCtx.projectId === projectId
    && state.projMilestoneCtx.expanded instanceof Set) ? state.projMilestoneCtx.expanded : new Set();
  state.projMilestoneCtx = { projectId, selectedMs: selMs, expanded: keepExpanded };

  const paintMs = async (mid) => {
    const m = detail.find((x) => x.milestone_id === mid) || detail[currentIdx];
    const body = document.getElementById('ms-task-body');
    if (!body) return;
    body.innerHTML = `<div class="meta">正在读取「${esc(m.name)}」的任务…</div>`;
    try {
      const extra = await api(`/v1/projects/${encodeURIComponent(projectId)}/milestones/${encodeURIComponent(mid)}`);
      if (!navCurrent(tok)) return;
      // 只有仍选中该节点时才落 DOM：切到别的节点后，晚到响应不能盖掉新节点。
      if (state.projMilestoneCtx.selectedMs !== mid) return;
      body.innerHTML = renderMilestoneTasks({ ...m, tasks: extra.tasks || [] }, state.projMilestoneCtx.expanded);
      bindMsTasks(body);
    } catch (e) {
      if (!navCurrent(tok)) return;
      body.innerHTML = moduleFail('这一阶段的任务读取失败：' + (e.message || '连接失败'), `ms:${projectId}:${mid}`);
    }
  };
  // 检查项**按需取**：里程碑接口不含 checklist，展开时走任务详情接口取真实值。
  // 落地前必须确认「仍在当前节点」且「该行仍展开」，否则晚到响应会盖掉现状。
  const loadChecklist = async (taskId, mid) => {
    const box = document.getElementById('ms-ck-' + CSS.escape(taskId));
    if (!box) return;
    box.innerHTML = '<div class="small muted">读取检查项…</div>';
    const stillWanted = () => {
      const ctx = state.projMilestoneCtx;
      return !!ctx && ctx.selectedMs === mid && ctx.expanded.has(taskId) && navCurrent(tok);
    };
    try {
      const t = await api('/v1/tasks/' + encodeURIComponent(taskId));
      if (!stillWanted()) return;
      const list = Array.isArray(t.checklist) ? t.checklist : [];
      // 只有**成功返回**且列表为空，才算「这条没有检查项」。
      box.innerHTML = list.length
        ? checklistHtml({ checklist: list })
        : '<div class="meta">未登记检查项。</div>';
      const panel = box.closest('[data-ms-task]');
      const hint = panel && panel.querySelector('.ms-expand-hint');
      if (hint) hint.textContent = '收起检查项（' + list.length + '）';
    } catch (e) {
      if (!stillWanted()) return;
      box.innerHTML = `<div class="note-line err">检查项读取失败：${esc(e.message || '连接失败')}
        <button class="retry" type="button" data-ms-ck-retry="${esc(taskId)}">重试</button></div>`;
      const rb = box.querySelector('[data-ms-ck-retry]');
      if (rb) rb.onclick = () => loadChecklist(taskId, mid);
    }
  };
  const bindMsTasks = (box) => {
    // 合同 §2.3：点任务行=在右栏展开只读检查项；详情走行内独立「查看任务详情」按钮。
    box.querySelectorAll('[data-task-open]').forEach((b) => {
      b.onclick = () => openTaskDialog(b.dataset.taskOpen);
    });
    box.querySelectorAll('[data-ms-expand]').forEach((b) => {
      b.onclick = () => {
        const id = b.dataset.msExpand;
        const mid = state.projMilestoneCtx ? state.projMilestoneCtx.selectedMs : '';
        const set = state.projMilestoneCtx.expanded;
        if (set.has(id)) set.delete(id); else set.add(id);
        const panel = b.closest('[data-ms-task]');
        const openBox = panel && panel.querySelector('.ms-task-open');
        const on = set.has(id);
        if (openBox) openBox.hidden = !on;
        b.setAttribute('aria-expanded', on ? 'true' : 'false');
        const hint = b.querySelector('.ms-expand-hint');
        if (hint && !on) hint.textContent = '展开检查项';
        if (on) loadChecklist(id, mid);
      };
    });
    // 切回节点或返回页面时，展开状态要连同真实检查项一起回来。
    const mid = state.projMilestoneCtx ? state.projMilestoneCtx.selectedMs : '';
    state.projMilestoneCtx.expanded.forEach((id) => loadChecklist(id, mid));
  };
  view.querySelectorAll('[data-ms-select]').forEach((btn) => {
    btn.onclick = () => {
      const mid = btn.dataset.msSelect;
      state.projMilestoneCtx.selectedMs = mid;
      view.querySelectorAll('[data-ms-select]').forEach((x) => {
        const on = x === btn;
        x.classList.toggle('is-active', on);
        x.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      paintMs(mid);
    };
  });
  paintMs(selMs);
}

function renderMilestoneTasks(m, expanded) {
  if (!m.tasks || m.tasks.length === 0) return empty('这个里程碑还没有任务');
  const open = expanded instanceof Set ? expanded : new Set();
  // 里程碑接口**不返回 checklist**：这里只画任务摘要与展开容器，
  // 展开时再按任务详情接口取真实检查项（见 loadChecklist）。
  return `<ul class="list">${m.tasks.map((t) => {
    const isOpen = open.has(t.task_id);
    return `<li data-ms-task="${esc(t.task_id)}">
      <button class="ms-task" type="button" data-ms-expand="${esc(t.task_id)}"
        aria-expanded="${isOpen ? 'true' : 'false'}" aria-controls="ms-ck-${esc(t.task_id)}">
        <span class="ms-task-top">
          <span class="ms-task-title">${esc(t.title)}</span>
          ${tag(t.status, t)}
        </span>
        <span class="ms-task-meta">
          <span>负责人：${esc(taskOwnerText(t))}</span>
          <span>审核人：${esc(t.reviewer_name || t.reviewer || '未指定')}</span>
          <span class="ms-expand-hint">${isOpen ? '收起检查项' : '展开检查项'}</span>
        </span>
      </button>
      <div class="ms-task-open"${isOpen ? '' : ' hidden'}>
        <div class="ms-checklist" id="ms-ck-${esc(t.task_id)}"></div>
        <button class="btn-ghost btn-mini" type="button" data-task-open="${esc(t.task_id)}">查看任务详情</button>
      </div>
    </li>`;
  }).join('')}</ul>`;
}

// ---------------------------------------------------------------- 任务

// 「能看」不等于「轮到我做」。按本人真实关系分四组：
// 我执行 / 我审核 / 等待他人审核 / 全部可见。
// 分不清就会把别人的活显示成自己的待办。
function taskBuckets(tasks) {
  return {
    exec: tasks.filter((t) => t.is_mine_responsible),
    review: tasks.filter((t) => t.is_mine_reviewer),
    // 等待他人审核：状态已进审核、但审核人不是本人（含「我交了等别人审」）
    waiting: tasks.filter((t) => t.status === 'review' && !t.is_mine_reviewer),
    all: tasks,
  };
}

/**
 * 这条任务「归谁」：**点名**与**责任**是两回事，必须分开显示。
 *
 * 点名 = 计划里已经指定了执行人（这条只归他领），他还没领 → 责任还没落到人名下。
 * 责任 = 他已经领了这条（task_assignments 里 role='responsible'）。
 *
 * 以前界面只读 responsible，于是「已点名但还没领」的任务一律显示「没人接」，
 * Owner 会以为任务根本没分配到人——实际早就能看到它归谁。
 */
function taskOwner(t) {
  const resp = t.responsible_name || t.responsible;
  // ★ id：给人编号，头像要靠它去取那张图。
  //   has：服务端说有没有图，没有就不发那个请求（免得白拉一次 404）。
  if (resp) return { name: resp, id: t.responsible_actor_id || t.responsible || '',
                     has: !!t.responsible_has_avatar, pending: false, empty: false };
  const named = t.assigned_actor_name || t.assigned_actor_id;
  if (named) return { name: named, id: t.assigned_actor_id || '',
                     has: false, pending: true, empty: false };
  return { name: '待指派', id: '', has: false, pending: false, empty: true };
}

/** 负责人口径：已领=名字，点名未领=名字（点名待领取），都没有=待指派。 */
function taskOwnerText(t) {
  const o = taskOwner(t);
  return o.pending ? o.name + '（点名待领取）' : o.name;
}

/** 任务行下面那行小字：说清「我跟这条是什么关系」，不重复标题。 */
/** 任务行关系徽标（新版视觉）：文本沿用 taskRelationLine，按关系/状态着色，不新增数据。 */
function relationBadge(t, canClaim) {
  const txt = taskRelationLine(t, canClaim);
  let cls = 'rel-neutral';
  if ((t.rework_count || 0) > 0) cls = 'rel-rework';
  else if (canClaim) cls = 'rel-claim';
  else if (t.relation === 'reviewer' || (t.status === 'review' && t.relation !== 'responsible')) cls = t.status === 'review' ? 'rel-review' : 'rel-neutral';
  else if (t.relation === 'responsible') cls = 'rel-mine';
  else if (t.relation === 'submitter') cls = 'rel-submit';
  return `<span class="rel-badge ${cls}">${esc(txt)}</span>`;
}
function taskRelationLine(t, canClaim) {
  const who = t.reviewer_name || t.reviewer;
  if (t.relation === 'responsible') {
    // 返工任务要**说清要按哪儿的意见改**，否则员工只知道「又被打回」，
    // 不知道下一步做什么。
    return (t.rework_count || 0) > 0
      ? `我执行 · 被退回 ${t.rework_count} 次，按审核记录里的意见改`
      : '我执行';
  }
  if (t.relation === 'reviewer') {
    if (t.status === 'review') return '待我审核';
    if (t.status === 'accepted') return '已审核通过';
    return '评审人';
  }
  if (t.relation === 'submitter') return who ? `我提交 · 等 ${who} 审核` : '我提交 · 等人审核';
  if (canClaim) return '可领取';
  if (t.status === 'review' && who) return `等待 ${who} 审核`;
  if (t.status === 'review') return '等待他人审核';
  return '仅可见';
}

// UX14：状态筛选与**关系筛选**是两回事，必须分开说。
// 关系＝我跟这条任务是什么关系（我执行/我审核/等待他人）；
// 状态＝这条任务本身处在哪一步（进行中/待审核/已完成/已取消）。
// 原来只有一个「全部可见」，18 条里混着已完成与已取消，找眼下工作得逐条排除。
const TASK_STATUS_GROUPS = [
  { key: 'all', label: '全部状态', match: () => true },
  { key: 'active', label: '进行中', match: (t) => t.status === 'ready' || t.status === 'in_progress' || t.status === 'blocked' },
  { key: 'review', label: '待审核', match: (t) => t.status === 'review' },
  { key: 'accepted', label: '已完成', match: (t) => t.status === 'accepted' },
  { key: 'cancelled', label: '已取消', match: (t) => t.status === 'cancelled' },
];
const TASK_REL_LABEL = { exec: '我执行', review: '我审核', waiting: '等待他人审核', all: '全部可见' };
// 一页先给这么多，剩下的点「显示更多」——用**现有数据**分页，不新建查询服务。
const TASK_PAGE = 12;
const TASK_STATUS_KEY = 'cube:task:status';
const TASK_REL_KEY = 'cube:task:rel';
const TASK_PROJ_KEY = 'cube:task:proj';

function readTaskStatus() {
  try {
    const v = localStorage.getItem(TASK_STATUS_KEY);
    return (v && TASK_STATUS_GROUPS.some((g) => g.key === v)) ? v : 'all';
  } catch { return 'all'; }
}
function writeTaskStatus(v) {
  try { localStorage.setItem(TASK_STATUS_KEY, v); } catch { /* 忽略 */ }
}

// 关系筛选与项目筛选也要记住：从任务详情返回列表时，人刚选的条件不该丢。
// 只存 key，不存任务正文。
function readTaskRel() {
  try {
    const v = localStorage.getItem(TASK_REL_KEY);
    return (v && TASK_REL_LABEL[v]) ? v : 'all';
  } catch { return 'all'; }
}
function writeTaskRel(v) {
  try { localStorage.setItem(TASK_REL_KEY, v); } catch { /* 忽略 */ }
}
function readTaskProj() {
  try { return localStorage.getItem(TASK_PROJ_KEY) || ''; } catch { return ''; }
}
function writeTaskProj(v) {
  try { localStorage.setItem(TASK_PROJ_KEY, v || ''); } catch { /* 忽略 */ }
}

// 任务筛选在手机（<=760px）与 PC 的**分组方式**不同：手机用 2×2 关系网格 +
// 原生下拉（状态/项目），PC 保留 chips。筛选状态只有一份（state + localStorage），
// 这里按视口**只渲染其中一套 DOM** —— 不做「同一状态两套可点控件」。
const TASK_LAYOUT_QUERY = '(max-width: 760px)';
function isMobileTaskLayout() {
  return typeof window.matchMedia === 'function' && window.matchMedia(TASK_LAYOUT_QUERY).matches;
}
let _taskLayoutMq = null;
function watchTaskLayout() {
  if (_taskLayoutMq || typeof window.matchMedia !== 'function') return;
  _taskLayoutMq = window.matchMedia(TASK_LAYOUT_QUERY);
  const onChange = () => {
    // 断点切换只改**呈现**，选中项在 state 里，重画不丢；
    // 搜索词与已显示条数也必须留着（keepView），不能因为换个断点就清空。
    const { id, query } = parseHash();
    if (state.view === 'tasks' && !id && query.view !== 'personal') renderTasks(state.navTok, { keepView: true });
  };
  if (_taskLayoutMq.addEventListener) _taskLayoutMq.addEventListener('change', onChange);
  else if (_taskLayoutMq.addListener) _taskLayoutMq.addListener(onChange);
}

function pageSectionLinks(label, links, selected) {
  return `<nav class="kb-tabs" aria-label="${esc(label)}">
    ${links.map(([key, title, href]) => `<a class="kb-tab${key === selected ? ' is-active' : ''}"
      href="${esc(href)}"${key === selected ? ' aria-current="page"' : ''}>${esc(title)}</a>`).join('')}
  </nav>`;
}

function taskSections(selected) {
  if (!canUsePersonalSpace()) return '';
  return pageSectionLinks('任务类型', [
    ['project', '项目任务', '#/tasks'],
    ['personal', '个人待办', '#/tasks?view=personal'],
  ], selected);
}

function renderTaskPersonalTodos(tok) {
  if (!commitView(tok, `
    <div class="page-head"><h1>任务</h1></div>
    ${taskSections('personal')}
    <div id="task-personal-todos"><p role="status">读取中…</p></div>
  `, 'view')) return;
  bindPersonalSpace($('#task-personal-todos'), 'todos');
}

async function renderTasks(tok = state.navTok, opts = {}) {
  // 默认**不含已归档项目**的任务：归档的事不再作为「在办」出现在默认列表。
  // 勾上「含已归档项目」才带上，带出来时行上标「项目已归档」——历史保留可查。
  const body = await api(`/v1/tasks?include_archived=${state.includeArchivedTasks ? 'true' : 'false'}`);
  const tasks = body.tasks || [];
  state.tasks = tasks;
  // 可领取是「按当前身份算出来的资格」，任务接口本身不带；与首页同一个 worklist 来源。
  try { state.worklist = await api('/v1/my/worklist?limit=500'); } catch (e) { state.worklist = null; }
  // 待我答复：拉不到也不该挡住任务列表（它只是个提醒，不是主流程）。
  try {
    const pq = await api('/v1/my/pending-questions');
    state.pendingQuestions = pq.pending_questions || [];
  } catch {
    state.pendingQuestions = [];
  }
  // 记住上次选的关系筛选与项目筛选：从任务详情返回列表时条件不丢。
  state.taskFilter = readTaskRel();
  state.taskProject = readTaskProj();
  // keepView=true 用于**只改呈现**的重画（断点切换）：保留搜索词与已显示条数；
  // 普通进入任务页仍按原规则重置（不变原行为）。
  const keepView = !!(opts && opts.keepView);
  if (!keepView) state.taskQuery = '';
  // 记住上次选的状态筛选：换页回来不用重新点一遍。
  state.taskStatus = readTaskStatus();
  if (!keepView) state.taskLimit = TASK_PAGE;

  // 项目下拉按 **project_id** 建，不按名字建：
  // 同名项目在名字上分不开，按名字筛会把两个项目的任务一起筛掉。
  // 只有**真的同名**时才补一个真实短编号（与项目卡片同一口径）。
  const projMap = new Map();
  for (const t of tasks) {
    const pid = t.project_id || '';
    if (!pid) continue;
    if (!projMap.has(pid)) projMap.set(pid, { id: pid, name: t.project_name || '（未命名项目）' });
  }
  const projNameCount = new Map();
  for (const p of projMap.values()) projNameCount.set(p.name, (projNameCount.get(p.name) || 0) + 1);
  const projOptions = [...projMap.values()].map((p) => ({
    id: p.id,
    name: p.name,
    label: projNameCount.get(p.name) > 1 ? `${p.name}（编号 ${shortProjectId(p.id)}）` : p.name,
  }));
  state.taskProjOptions = projOptions;
  // 记住的项目可能这次不在可见范围里（换了可见范围），那就当没选过。
  if (state.taskProject && !projOptions.some((p) => p.id === state.taskProject)) {
    state.taskProject = '';
    writeTaskProj('');
  }

  // 手机：标题 → 全宽搜索 → 2×2 关系 → 状态/项目两列原生下拉 → 归档开关 → 独立计数
  // PC：保留原有 chips 结构（关系 / 状态 / 归档三组 + 页头项目下拉与搜索）
  const mobileLayout = isMobileTaskLayout();

  const relButtons = [
    ['exec', '我执行'], ['review', '我审核'], ['waiting', '等待他人审核'], ['all', '全部可见'],
  ].map(([k, label]) => `<button class="chip${state.taskFilter === k ? ' is-active' : ''}" data-tf="${k}" aria-pressed="${state.taskFilter === k}">${label}</button>`).join('');

  const statusChips = TASK_STATUS_GROUPS.map((g) => `<button class="chip${g.key === state.taskStatus ? ' is-active' : ''}" data-ts="${g.key}" aria-pressed="${g.key === state.taskStatus}">${g.label}</button>`).join('');

  const projSelect = `
            <select id="task-proj" aria-label="按项目筛选">
              <option value="">全部项目</option>
              ${projOptions.map((p) => `<option value="${esc(p.id)}"${p.id === state.taskProject ? ' selected' : ''}>${esc(p.label)}</option>`).join('')}
            </select>`;

  const statusSelect = `
              <select id="task-status-sel" aria-label="按任务状态筛选">
                ${TASK_STATUS_GROUPS.map((g) => `<option value="${g.key}"${g.key === state.taskStatus ? ' selected' : ''}>${g.label}</option>`).join('')}
              </select>`;

  const searchBox = `
        <div class="searchbox">
          ${icon('search', 'ico')}
          <input id="task-q" type="search" placeholder="搜索任务" autocomplete="off" aria-label="搜索任务" />
        </div>`;

  const archChip = `<button class="chip${state.includeArchivedTasks ? ' is-active' : ''}" id="task-arch" aria-pressed="${state.includeArchivedTasks}">含已归档项目</button>`;

  // 「待我答复」入口（2026-11-27）：跟项目页的「计划与变更」同一套做法——
  // 搜索旁边一个按钮，点开弹窗，页面里不再铺一块。
  // 有提问才出现，没提问就不占位置。
  const nQuestion = (state.pendingQuestions || []).length;
  const askBtn = nQuestion
    ? `<button class="btn-ghost project-queue-trigger" type="button" data-task-ask
              aria-haspopup="dialog">${icon('bell')}<span>待我答复</span><span class="pqt-badge">${nQuestion}</span></button>`
    : '';

  if (!commitView(tok, `
    <div class="page-bar">
      <div>
        <h1>任务</h1>
      </div>
      <div class="page-bar-right">
        ${mobileLayout ? searchBox : `<div class="selbox">${projSelect}${icon('chevron', 'ico')}</div>${searchBox}`}
        ${askBtn}
      </div>
    </div>

    ${taskSections('project')}
    ${mobileLayout ? `
    <details class="filter-fold task-fold" id="task-filter-fold">
    <summary class="filter-fold-sum"><span class="ff-label">筛选</span><span class="ff-summary" id="task-filter-summary">默认：我执行 · 全部状态</span></summary>
    <div class="tfilter">
      <div class="tf-block">
        <span class="tf-label">任务关系</span>
        <div class="tf-rel" id="task-filters" role="group" aria-label="按我与任务的关系筛选">${relButtons}</div>
      </div>
      <div class="tf-cols">
        <div class="tf-field">
          <span class="tf-label">状态</span>
          <div class="selbox">${statusSelect}${icon('chevron', 'ico')}</div>
        </div>
        <div class="tf-field">
          <span class="tf-label">项目</span>
          <div class="selbox">${projSelect}${icon('chevron', 'ico')}</div>
        </div>
      </div>
      <div class="tf-arch" id="task-arch-bar">
        ${archChip}
      </div>
      <div class="filter-foot">
        <span class="filter-note" id="task-note"></span>
        <button class="btn-ghost pf-clear" type="button" id="task-filter-clear">清除筛选</button>
      </div>
    </div>
    </details>` : `
    <details class="filter-fold task-fold" id="task-filter-fold">
    <summary class="filter-fold-sum"><span class="ff-label">筛选</span><span class="ff-summary" id="task-filter-summary">默认：我执行 · 全部状态</span></summary>
    <div class="filterbar" id="task-filters" role="group" aria-label="按我与任务的关系筛选">
      <span class="filter-label">关系</span>
      ${relButtons}
    </div>

    <div class="filterbar" id="task-status-bar" role="group" aria-label="按任务状态筛选">
      <span class="filter-label">状态</span>
      ${statusChips}
    </div>

    <div class="filterbar" id="task-arch-bar" role="group" aria-label="归档项目的任务">
      <span class="filter-label">归档</span>
      ${archChip}
    </div>
    <div class="filter-foot">
      <span class="filter-note" id="task-note"></span>
      <button class="btn-ghost pf-clear" type="button" id="task-filter-clear">清除筛选</button>
    </div>
    </details>`}

    <div id="task-box"></div>`, 'view')) return;

  paintTasks();

  // 「待我答复」按钮：点开二级弹窗（与「计划与变更」同一套交互）。
  const askBtnEl = view.querySelector('[data-task-ask]');
  if (askBtnEl) askBtnEl.onclick = () => openAskSheet();

  const q = $('#task-q');
  // 重画后把搜索词写回输入框：断点切换时不能让已输入的词凭空消失。
  if (q) { q.value = state.taskQuery || ''; q.addEventListener('input', () => { state.taskQuery = q.value.trim(); paintTasks(); }); }
  const ps = $('#task-proj');
  if (ps) ps.addEventListener('change', () => { state.taskProject = ps.value; writeTaskProj(state.taskProject); paintTasks(); });
  const bar = $('#task-filters');
  if (bar) {
    bar.querySelectorAll('[data-tf]').forEach((b) => {
      b.onclick = () => {
        state.taskFilter = b.dataset.tf;
        writeTaskRel(state.taskFilter);
        bar.querySelectorAll('[data-tf]').forEach((x) => {
          const on = x === b;
          x.classList.toggle('is-active', on);
          x.setAttribute('aria-pressed', on ? 'true' : 'false');
        });
        paintTasks();
      };
    });
  }
  const sbar = $('#task-status-bar');
  if (sbar) {
    sbar.querySelectorAll('[data-ts]').forEach((b) => {
      b.onclick = () => {
        state.taskStatus = b.dataset.ts;
        state.taskLimit = TASK_PAGE;
        writeTaskStatus(state.taskStatus);
        sbar.querySelectorAll('[data-ts]').forEach((x) => {
          const on = x === b;
          x.classList.toggle('is-active', on);
          x.setAttribute('aria-pressed', on ? 'true' : 'false');
        });
        paintTasks();
      };
    });
  }
  // 手机端：状态下拉（PC 用 chips，同一状态**不会同时存在两套控件**）。
  const ssel = $('#task-status-sel');
  if (ssel) {
    ssel.addEventListener('change', () => {
      state.taskStatus = ssel.value;
      state.taskLimit = TASK_PAGE;
      writeTaskStatus(state.taskStatus);
      paintTasks();
    });
  }
  // 视口跨过手机/PC 断点时重画当前任务页：只有呈现变了，选中项在 state 里，不丢。
  watchTaskLayout();
  // 「含已归档项目」：勾上要**重新取一次列表**——归档项目的任务默认根本不在返回里。
  const archBtn = $('#task-arch');
  if (archBtn) {
    archBtn.onclick = async () => {
      state.includeArchivedTasks = !state.includeArchivedTasks;
      await renderTasks(state.navTok);
    };
  }
  const tclear = $('#task-filter-clear');
  if (tclear) tclear.onclick = async (ev) => {
    ev.preventDefault(); ev.stopPropagation();
    state.taskFilter = 'exec'; writeTaskRel('exec');
    state.taskStatus = 'all'; writeTaskStatus('all');
    state.taskProject = ''; writeTaskProj('');
    state.taskQuery = ''; const qi=$('#task-q'); if (qi) qi.value='';
    if (state.includeArchivedTasks) { state.includeArchivedTasks=false; await renderTasks(state.navTok); }
    else paintTasks();
  };
}

/**
 * 把长问题截成一段短预览（2026-11-27 加）。
 *
 * 为什么：AI 的提问常常是长文。原界面把完整原文直接铺在列表里，
 * 两条长文就把「答复」按钮顶出视野，老板得先滚很久才知道该点哪个。
 * 列表里只给一句预览要点开才看全文 —— 这跟手机短信预览是一个道理。
 *
 * 怎么截：按句号断，取第一句；如果第一句还太长，再按字数硬截。
 * 目的是让人一眼知道「这条要我决定什么」，不是把原文改写。
 */
function briefQuestion(text) {
  const s = String(text || '').trim();
  if (!s) return '';
  const firstStop = s.search(/[。！？!?\n]/);
  let brief = firstStop > 0 ? s.slice(0, firstStop + 1) : s;
  if (brief.length > 60) brief = brief.slice(0, 60) + '…';
  return brief;
}

/** 待我答复的问题：放在任务列表**上面**，点一下进那条任务。 */
/** 待我答复：弹窗内容（2026-11-27 改成二级面板，与「计划与变更」同一套交互）。
 *  列表只给「任务名 + 提问人 + 已等多久」，正文点开那条才看；
 *  「答复这条」直接跳到那条任务的答复框并聚焦。
 *  页面上不再铺这块——搜索旁边的按钮带数字，点开才是清单。 */
function pendingQuestionsHtml() {
  const items = state.pendingQuestions || [];
  if (!items.length) {
    return '<div class="empty">没有等你答复的提问</div>';
  }
  const day = 86400;
  return `<div class="inq-list">
      ${items.map((q) => {
        const brief = briefQuestion(q.question || q.title || '');
        const full = q.question || '';
        return `
        <article class="inq-item">
          <details class="inq-expand">
            <summary class="inq-expand-sum">
              <span class="inq-expand-title">${esc(q.task_title || q.task_id || '未命名任务')}</span>
              <span class="inq-who">${esc(q.asked_by_name || '未署名')}</span>
              ${q.waiting_seconds >= day ? `<span class="inq-wait">已等 ${Math.floor(q.waiting_seconds / day)} 天</span>` : ''}
            </summary>
            ${brief !== full ? `<div class="inq-brief">${esc(brief)}</div>` : ''}
            <div class="inq-full">${esc(full)}</div>
          </details>
          <div class="inq-card-foot">
            <button class="btn-primary inq-answer" type="button"
              data-go="/tasks/${esc(q.task_id)}?answer=${encodeURIComponent(esc(q.question_id || ''))}">答复这条</button>
          </div>
        </article>`;
      }).join('')}
    </div>`;
}

/** 打开「待我答复」弹窗。复用审核队列那套二级面板样式，交互一致。 */
let askSheet = null;
function openAskSheet() {
  if (!askSheet || !document.body.contains(askSheet)) {
    const dlg = document.createElement('dialog');
    dlg.className = 'sheet ask-sheet';
    dlg.setAttribute('aria-labelledby', 'ask-sheet-title');
    dlg.innerHTML = `
      <div class="sheet-head">
        <h2 id="ask-sheet-title">待我答复</h2>
        <button class="sheet-close" type="button" aria-label="关闭">×</button>
      </div>
      <div class="sheet-body" id="ask-sheet-body"></div>`;
    document.body.appendChild(dlg);
    dlg.querySelector('.sheet-close').onclick = () => { if (dlg.open) dlg.close(); };
    dlg.addEventListener('click', (ev) => { if (ev.target === dlg) dlg.close(); });
    askSheet = dlg;
  }
  const body = askSheet.querySelector('#ask-sheet-body');
  body.innerHTML = pendingQuestionsHtml();
  if (!askSheet.open) { askSheet.showModal(); document.body.classList.add('sheet-open'); }
  askSheet.addEventListener('close', () => document.body.classList.remove('sheet-open'), { once: true });
}

function paintPendingQuestions() {
  // 页面里那块已经不渲染了（改成弹窗）。这里保留函数是因为别处还在调它，
  // 只更新按钮上的数字，不再往页面里插内容。
  const btn = view.querySelector('[data-task-ask] .pqt-badge');
  if (btn) btn.textContent = String((state.pendingQuestions || []).length);
}

/** 任务列表的时间列（2026-11-27，交接包要求）。
 *  口径：有真实更新时间就显示「更新 M/D」，没有就退回「创建 M/D」。
 *  两者都没有时显示「—」，**不编一个时间**。
 *  为什么用 M/D 而不是完整时间：列表一行放不下，完整时间在详情里看。 */
function taskDateMarkup(t) {
  const up = t && t.updated_at;
  const cr = t && t.created_at;
  const fmt = (iso) => {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    return (d.getMonth() + 1) + '/' + d.getDate();
  };
  // 列表行的时间列（2026-12-01）：**优先显示预计结束**，因为这一列现在要回答
  // 「这条活答应什么时候做完、有没有拖」，而不是「上次改动是哪天」。
  // 行宽有限，只加最关键的一项；三个时间全塞进去会挤成一团（任务要求里已定）。
  //
  // 超期/延期标记直接用后端给的 overdue / delayed，前端**不自己比较日期**——
  // 两处各算一遍必然对不上（后端那份是 task_time_flags，详情也在用）。
  const planned = t && t.planned_end_date;
  if (planned) {
    const due = fmt(planned);
    let tail = '';
    if (t.overdue) {
      // 与首页「超时未交」区分：那个是领用满 48 小时没交，这个是过了预计结束日还没验收。
      const n = t.overdue_days || 0;
      tail = ` <span class="tag warn" title="已过预计结束日但还没验收通过">超期${n ? n + '天' : ''}</span>`;
    } else if (t.delayed) {
      const n = t.delayed_days || 0;
      tail = ` <span class="tag" title="已验收通过，但完成时间晚于预计结束">延期${n ? n + '天' : ''}</span>`;
    }
    return `<span class="task-date-k">预计</span> ${esc(due)}${tail}`;
  }
  if (up) return `<span class="task-date-k">更新</span> ${esc(fmt(up))}`;
  if (cr) return `<span class="task-date-k">创建</span> ${esc(fmt(cr))}`;
  return '—';
}

/**
 * 任务详情里的三个时间（2026-12-01）：开始 / 预计结束 / 实际结束。
 *
 * 为什么单独一个块：这三个是同一件事的三段——什么时候动手、答应什么时候做完、
 * 实际什么时候做完。拆到正文各处就拼不回一条时间线了。
 *
 * 空值一律显示破折号或「未开始」「未完成」，**不显示 null / undefined / 空白**：
 * 现役 196 条任务三个字段全是空（存量不回填，属设计），页面上出现 null 会像坏了。
 *
 * 超期与延期直接用后端 task_time_flags 的结果，前端不比较日期——
 * 后端那份详情和列表共用，前端再算一遍必然对不上。
 */
function taskTimesBlock(t) {
  if (!t) return '';
  const fmt = (iso) => {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    return `${d.getFullYear()}/${d.getMonth() + 1}/${d.getDate()}`;
  };
  const started = fmt(t.started_at) || '未开始';
  const planned = fmt(t.planned_end_date) || '未填';
  const actual = fmt(t.actual_end_at) || (t.status === 'accepted' ? '未记录' : '未完成');

  // 超期 / 延期标记。与首页那个「超时未交」是两回事：
  //   超期   = 已过预计结束日、但还没验收通过
  //   超时未交 = 领了活满 48 小时还没交（另一组统计，与预计结束日无关）
  // 两个都叫「超时」会让人分不清，所以文案分开写。
  let flag = '';
  if (t.overdue) {
    const n = t.overdue_days || 0;
    flag = ` <span class="tag warn" title="已过预计结束日，但还没验收通过">已超期${n ? ` ${n} 天` : ''}</span>`;
  } else if (t.delayed) {
    const n = t.delayed_days || 0;
    flag = ` <span class="tag" title="已验收通过，但完成时间晚于预计结束日">延期${n ? ` ${n} 天` : ''}完成</span>`;
  }

  return `<div class="fld task-times">
    <div class="fld-k">时间${flag}</div>
    <div class="fld-v task-times-row">
      <span><em>开始</em> ${esc(started)}</span>
      <span><em>预计结束</em> ${esc(planned)}</span>
      <span><em>实际结束</em> ${esc(actual)}</span>
    </div>
  </div>`;
}

function paintTasks() {
  const box = $('#task-box');
  if (!box) return;
  paintPendingQuestions();
  const b = taskBuckets(state.tasks || []);
  const list = b[state.taskFilter] || b.all;
  const proj = state.taskProject || '';
  const q = (state.taskQuery || '').toLowerCase();
  const group = TASK_STATUS_GROUPS.find((g) => g.key === (state.taskStatus || 'all')) || TASK_STATUS_GROUPS[0];
  const filtered = list.filter((t) => {
    if (!group.match(t)) return false;
    // 按 project_id 筛，不按名字筛：同名项目分得开。
    if (proj && t.project_id !== proj) return false;
    if (!q) return true;
    return `${t.title || ''} ${t.project_name || ''} ${t.responsible_name || ''}`.toLowerCase().includes(q);
  });
  const limit = state.taskLimit || TASK_PAGE;
  const rows = filtered.slice(0, limit);
  const rest = filtered.length - rows.length;
  const claimableIds = new Set(((state.worklist && state.worklist.claimable) || []).map((x) => x.task_id));

  const note = $('#task-note');
  if (note) {
    note.textContent = rest > 0
      ? `符合当前筛选 ${filtered.length} 条，已显示 ${rows.length} 条`
      : `符合当前筛选 ${filtered.length} 条`;
  }
  const tsum = $('#task-filter-summary');
  if (tsum) {
    const rel = TASK_REL_LABEL[state.taskFilter] || '全部可见';
    const st = TASK_STATUS_GROUPS.find((g) => g.key === (state.taskStatus || 'all'));
    const parts = [rel, (st ? st.label : '全部状态')];
    if (proj) { const opt=(state.taskProjOptions||[]).find((p)=>p.id===proj); parts.push(opt?opt.label:'指定项目'); }
    if (state.includeArchivedTasks) parts.push('含归档');
    tsum.textContent = `${parts.join(' · ')} · ${filtered.length} 条`;
  }

  if (!filtered.length) {
    // 空结果必须说清是**哪个筛选**筛掉的，不能让人以为「没权限」或「没数据」。
    const parts = [`关系：${TASK_REL_LABEL[state.taskFilter] || '全部可见'}`];
    if (group.key !== 'all') parts.push(`状态：${group.label}`);
    if (proj) {
      const opt = (state.taskProjOptions || []).find((p) => p.id === proj);
      parts.push(`项目：${opt ? opt.label : proj}`);
    }
    if (q) parts.push(`搜索词：${q}`);
    const msg = (state.tasks || []).length
      ? `当前筛选（${parts.join('｜')}）下没有任务。换个筛选或清空搜索词。`
      : '当前没有可查看的任务。';
    box.innerHTML = `<div class="card"><div class="empty">${esc(msg)}</div></div>`;
    return;
  }

  box.innerHTML = `
    <div class="tasktbl">
      <div class="tr-head">
        <span>任务</span><span>所属项目</span><span>负责人</span><span>状态</span><span>时间</span><span></span>
      </div>
      ${rows.map((t) => {
        const ownerBox = taskOwner(t);
        const owner = ownerBox.pending ? ownerBox.name + '（点名待领取）' : ownerBox.name;
        return `<button class="task-row" data-go="/tasks/${esc(t.task_id)}">
          <span class="task-cell">
            <span class="task-t">${esc(t.title || '（未命名）')}</span>
            <span class="task-sub">${relationBadge(t, claimableIds.has(t.task_id))}</span>
          </span>
          <span class="task-proj">${icon('cube')}<span>${esc(t.project_name || '—')}</span></span>
          <span class="task-owner">${ownerBox.pending ? '' : avatarHtml(ownerBox.name, '', ownerBox.has ? ownerBox.id : '')}<span>${esc(owner)}</span></span>
          <span class="task-status">${tag(t.status, t)}${t.project_archived ? '<span class="tag archived" title="所属项目已归档，这条是历史记录">项目已归档</span>' : ''}</span>
          <span class="task-date">${taskDateMarkup(t)}</span>
          <span class="caret">${icon('chevron')}</span>
        </button>`;
      }).join('')}
    </div>
    ${rest > 0 ? `<div class="more-wrap"><button class="btn-ghost" type="button" id="task-more">显示更多（还有 ${rest} 条）</button></div>` : ''}`;

  const more = $('#task-more');
  if (more) {
    more.onclick = () => {
      state.taskLimit = (state.taskLimit || TASK_PAGE) + TASK_PAGE;
      paintTasks();
    };
  }
}

function reviewerGap(t) {
  if (t.reviewer) return '';
  // 工位里的人：编号给程序，姓名给人看。两者一一对应、顺序一致。
  const rawHolders = (t.workstation || {}).current_holders || [];
  const rawNames = (t.workstation || {}).current_holder_names || [];
  const pairs = rawHolders
    .map((id, i) => ({ id, name: rawNames[i] || id }))
    .filter((p) => p.id !== t.responsible);
  const holders = pairs.map((p) => p.id);
  const holderLabel = (id) => (pairs.find((p) => p.id === id) || {}).name || id;
  const me = (state.identity || {}).actor_id;
  const canAssign = !!me && (state.identity.is_admin || (state.identity.roles || []).length);
  const waiting = t.status === 'review';
  return `
    <div class="card" style="border-color:#f7ddb4;background:#fffaf3">
      <h2>${waiting ? '成果待审核，但未指定审核人' : '未指定审核人'}</h2>
      <div class="body">
        审核只能由<strong>被指定的审核人</strong>做，不是老板也不是管理员都能代劳。
        ${waiting ? '所以这份成果现在会一直停在「待审核」，直到有人被指派。' : '一旦有人交了东西，就会出现上面这种情况。'}
        ${holders.length ? `建议指派同工位的其他成员之一：${pairs.map((p) => esc(p.name)).join('、')}。` : ''}
      </div>
      ${canAssign && holders.length ? `<div class="mt-3">
        <div class="wp-label">指定审核人（人选由业务决定）</div>
        <div class="wp-row">
          ${holders.map((h) => `<button class="btn-ghost" data-act="assign-reviewer" data-to="${esc(h)}">${esc(holderLabel(h))}</button>`).join('')}
        </div>
        <div id="rv-msg" class="small"></div>
      </div>` : (canAssign ? '<div id="rv-msg" class="small"></div>' : '')}
    </div>`;
}

function bindReviewerPicker(taskId) {
  view.querySelectorAll('[data-act="assign-reviewer"]').forEach((btn) => {
    const msg = $('#rv-msg');
    btn.onclick = async () => {
      const to = btn.dataset.to;
      btn.disabled = true;
      if (msg) msg.innerHTML = `<div class="muted">正在把 ${esc(to)} 设为审核人…</div>`;
      try {
        await apiSend('POST', `/v1/tasks/${taskId}/assign`,
                      { actor_id: to, role: 'reviewer' });
        if (msg) msg.innerHTML = `<div class="muted">已指派 ${esc(to)}，他会在自己的待审里看到这条。</div>`;
        await renderTaskDetail(taskId);
      } catch (e) {
        if (msg) msg.innerHTML = `<div style="color:var(--danger)">指派失败：${esc(e.message)}</div>`;
        btn.disabled = false;
      }
    };
  });
}

function progressBlock(t) {
  const items = t.progress || [];
  if (!items.length) return empty('暂无进展记录');
  return `<ul class="list">${items.map((p) => `
          <li>
            <div class="t">${esc(p.note)}</div>
            <div class="meta">${esc(p.by_name || p.by)} · ${esc(fmtTime(p.at))}</div>
          </li>`).join('')}</ul>`;
}

/** 当前责任：这条任务此刻该谁动。全部按服务端真实状态推导。 */
function currentDuty(t) {
  const st = t.status;
  if (st === 'review') {
    return {
      who: t.reviewer_name || t.reviewer || '未指定审核人',
      whoId: t.reviewer_actor_id || t.reviewer || '',
      whoHas: !!t.reviewer_has_avatar,
      note: '通过后计入项目进度',
      tag: 'review',
    };
  }
  if (st === 'accepted') {
    return { who: t.responsible_name || '—', whoId: t.responsible_actor_id || '',
             whoHas: !!t.responsible_has_avatar,
             note: '这条已验收，进度已计入', tag: 'accepted' };
  }
  if (st === 'blocked') {
    return { who: t.responsible_name || '—', whoId: t.responsible_actor_id || '',
             whoHas: !!t.responsible_has_avatar,
             note: '这条受阻，需要有人先解开', tag: 'blocked' };
  }
  if (st === 'cancelled') {
    return { who: t.responsible_name || '—', whoId: t.responsible_actor_id || '',
             whoHas: !!t.responsible_has_avatar,
             note: '这条已取消', tag: 'cancelled' };
  }
  const box = taskOwner(t);
  return {
    who: box.pending ? box.name + '（点名待领取）' : box.name,
    whoId: box.id,
    whoHas: box.has,
    note: box.pending ? '已点名到人，等他领了这条，责任才落到他名下'
          : (box.empty ? '暂无负责人' : '执行中，交付后进入审核'),
    tag: st,
  };
}

/** 处理记录：只画真实发生过的事。没发生的写「还没…」，不编结论。 */
function taskTimeline(t) {
  const subs = t.submissions || [];
  const last = subs.length ? subs[subs.length - 1] : null;
  const items = [];
  const namedBox = taskOwner(t);
  items.push({
    title: '任务领取',
    state: t.responsible ? '已完成'
      : (namedBox.pending ? '待领取 · 已指派 ' + namedBox.name : '待领取'),
    cls: t.responsible ? 'done' : '',
  });
  items.push({
    title: '成果提交',
    state: subs.length ? `已完成 · 共 ${subs.length} 版` : '未提交',
    cls: subs.length ? 'done' : '',
  });
  if (last && last.decision === 'accept') {
    items.push({ title: '独立审核', state: '已完成 · 已通过', cls: 'done' });
  } else if (last && last.decision === 'reject') {
    items.push({ title: '独立审核', state: '当前 · 退回返工', cls: 'now' });
  } else if (t.status === 'review') {
    items.push({ title: '独立审核', state: '当前 · 等待审核', cls: 'now' });
  } else {
    items.push({ title: '独立审核', state: '未审核', cls: '' });
  }
  return { items, reason: last ? last.reason : '', mode: last ? last.review_mode : '' };
}

// ---------------------------------------------------------------- 任务详情（共用组件）
//
// 项目内任务列表、任务列表、任务直达链接共用同一份渲染、同一份接口
// （GET /v1/tasks/{id}）和同一套成果读取逻辑——不另写「弹窗版」业务接口。
// 整页用视图；列表里点行用原生 dialog 打开同一份内容。

function taskDetailHead(t) {
  const respName = taskOwnerText(t);
  const next = nextActionText(t);
  const revName = t.reviewer_name || t.reviewer || '未指定审核人';
  return `
    <div class="detail-title">
      <h1>${esc(t.title)}</h1>
      ${tag(t.status, t)}
    </div>
    <div class="detail-people">
      <span class="p">${icon('user')} 负责人 ${esc(respName)}</span>
      <span class="p">${icon('clipboard')} 审核人 ${esc(revName)}</span>
      ${t.workstation ? `<span class="p">${icon('layers')} ${esc(t.workstation.name)}</span>` : ''}
    </div>
    ${next ? `<div class="detail-status">${esc(next)}</div>` : ''}`;
}

// 审核记录：只展示服务端实际记录。
// 不按任务状态自动给验收标准打勾——那是编出来的。
function reviewRecordHtml(t) {
  const ls = t.latest_submission;
  const reviews = Array.isArray(t.reviews) ? t.reviews : [];
  if (!ls) return `<div class="meta">尚未提交成果，暂无审核记录。</div>`;
  const dec = ls.decision;
  const reason = ls.reason || '';
  const head = reviews.length ? reviews[0] : null;
  const reviewer = (head && (head.reviewer_name || head.reviewer_actor_id))
    || ls.reviewer_actor_id || t.reviewer_name || t.reviewer || '';

  // 三态要分清：**待审核 / 已通过 / 已退回**。
  // 待审核时**不渲染**「审核人未记录」「这次审核没有留下文字意见」——
  // 那两条说的是「历史审核缺字段」，会把「还没审」说成「审过但信息丢了」。
  if (!dec) {
    return `
      <div class="rv-state"><span class="tag in_progress">待审核</span>
        <span class="rv-meta">这条任务已交成果，正在等待审核结论。</span></div>
      ${reviewer ? `<div class="rv-meta">当前指定审核人：${esc(reviewer)}</div>` : ''}
      ${reviewer ? '' : '<div class="rv-missing">这条任务当前<strong>没有指定审核人</strong>：成果会一直停在待审核，需要先指派审核人。</div>'}`;
  }

  const verdict = dec === 'accept' ? '已通过' : '已退回';
  const cls = dec === 'accept' ? 'accepted' : 'blocked';
  const when = head ? head.created_at : '';
  // 真的缺字段时如实单列，**不补造审核人和意见**。
  const missing = (!head)
    ? '<div class="rv-missing">这条审核记录缺少可读的审核人信息（原始记录里没有），这里不替它补。</div>'
    : '';
  return `
    <div class="review-line">
      <span class="tag ${cls}">${esc(verdict)}</span>
      ${reviewer ? `<span class="rv-meta">审核人 ${esc(reviewer)}</span>` : ''}
      ${when ? `<span class="rv-meta">${esc(fmtTime(when))}</span>` : ''}
      ${ls.review_mode ? `<span class="rv-meta">${esc(reviewModeText(ls.review_mode))}</span>` : ''}
    </div>
    ${missing}
    ${reason
      ? (reason.length > 60
        ? `<details class="review-long"><summary>审核意见（${reason.length} 字）</summary><div class="review-full">${esc(reason)}</div></details>`
        : `<div class="review-long">${esc(reason)}</div>`)
      : `<div class="meta">这次审核没有留下文字意见。</div>`}
    ${reviews.length > 1 ? `<div class="meta">共 ${reviews.length} 条审核记录。</div>` : ''}`;
}

// 检查项：人看到只读勾选状态，点条目展开检查内容与依据。
// 勾选由执行方通过工具更新，网页不提供改勾选的入口。
function checklistHtml(t) {
  const list = t.checklist || [];
  if (!list.length) return `<div class="meta">未登记检查项。</div>`;
  return `<ul class="check-list">${list.map((c) => `
    <li><details class="check-item ${c.done ? 'done' : ''}">
      <summary>
        <span class="check-box">${c.done ? '✓' : ''}</span>
        <span class="check-text">${esc(c.body || '')}</span>
      </summary>
      <div class="check-detail">
        ${c.details ? esc(c.details) : '<span class="muted">暂无补充说明</span>'}
        <div class="meta">勾选状态由执行方通过工具记录：${c.done ? '已完成' : '未完成'}。</div>
      </div>
    </details></li>`).join('')}</ul>`;
}

// TASK-015：任务详情首屏按「我与该任务的关系」说话——
// 执行者先看要交什么/检查项/返工原因，审核者先看成果原件/验收标准/审核动作。
// 只加提示与直达入口，不改既有分区顺序与动作绑定（防回归）。
function taskRelationBrief(t, sfx) {
  const rel = t.my_relation || {};
  const kind = rel.relation || '';
  const last = t.latest_submission;
  const rejected = last && last.decision === 'reject';
  // 审核者：按实际 relation=reviewer 或服务端的 can_review 判定，不看 t.responsible。
  if (kind === 'reviewer' || rel.can_review) {
    return `<div class="rel-brief review">
      <div class="rb-line"><strong>你在这里负责审核</strong><span class="meta">先看成果原件，再逐条对照验收标准</span></div>
      <div class="rb-acts">
        <button type="button" class="btn-mini" data-jump="ev-sec${esc(sfx || '')}">看成果原件</button>
      </div></div>`;
  }
  // 执行者：只有服务端明确点名给我（responsible / named_executor）才说「你负责执行」；
  // 仅查看者（observer/visible）必须显示「仅查看」，不能误报成执行人。
  if (kind === 'responsible' || kind === 'named_executor' || rel.can_claim) {
    return `<div class="rel-brief execute">
      <div class="rb-line"><strong>${kind === 'named_executor' ? '任务点名给你执行' : '你在这里负责执行'}</strong><span class="meta">${rejected ? '这条被打回过，先看返工原因，再对照检查项补交' : '先看检查项与要交的结果，按检查项推进'}</span></div>
      ${rejected && last.reason ? `<div class="rb-reason">返工原因：${esc(last.reason)}</div>` : ''}
      <div class="rb-acts"><button type="button" class="btn-mini" data-jump="ck-sec${esc(sfx || '')}">看检查项</button></div>
      </div>`;
  }
  if (kind === 'submitter') {
    return `<div class="rel-brief">
      <div class="rb-line"><strong>你提交了这条成果</strong><span class="meta">正在等待审核，结果出来会在这里显示</span></div></div>`;
  }
  return `<div class="rel-brief">
    <div class="rb-line"><strong>仅查看</strong><span class="meta">这条任务当前与你没有执行或审核关系</span></div></div>`;
}
// 正文顺序：任务说明 → 检查项 → 交付成果 → 审核记录 / 执行记录。
// sfx 用来区分页面上与弹窗里的同名 id，避免两处元素 id 撞车。
function taskDetailBody(t, sfx, opts) {
  const o = opts || {};
  const ls = t.latest_submission;
  const tl = taskTimeline(t);
  const rel = t.my_relation || {};
  const duty = currentDuty(t);
  // UX19：已完成任务首屏给**成果/审核摘要 + 定位入口**，
  // 不要再用一段绿色说明重复讲「已通过审核、下面都能核对」。
  const sfx2 = sfx || '';
  // §29 已验收成果更正：网页上的**必要动作入口**（原合同只要求入口，不造编辑平台）。
  // 更正成果提交到一条更正任务上，并带上原成果编号 corrects_submission_id；
  // 原 accepted 行、旧审计与原件一律不覆盖，更正本身还要再走一次独立审核。
  const corrId = ls ? (ls.submission_id || '') : '';
  const doneNote = (t.status === 'accepted' && ls) ? `
    <div class="detail-summary">
      <div class="ds-line">
        <span class="tag accepted">已完成</span>
        <span class="ds-meta">第 ${esc(ls.evidence_version)} 版 · 提交人 ${esc(ls.submitted_by_name || ls.submitted_by || '未记录')}${ls.created_at ? ' · ' + esc(fmtTime(ls.created_at)) : ''}</span>
      </div>
      <div class="ds-line ds-verdict">审核结论：${esc(ls.decision === 'reject' ? '已退回' : '已通过')}${ls.review_mode ? ' · ' + esc(reviewModeText(ls.review_mode)) : ''}</div>
      <div class="ds-jumps">
        <button type="button" class="ds-jump" data-jump="ev-sec${sfx2}">成果原件</button>
        <button type="button" class="ds-jump" data-jump="rv-sec${sfx2}">审核记录</button>
        ${corrId ? '<button type="button" class="ds-jump" data-corr-open>更正这份已验收成果</button>' : ''}
      </div>
    </div>
    ${corrId ? `
    <div class="card" id="corr-box${sfx2}" hidden style="margin-top:var(--sp-3)">
      <div class="body">
        <b>更正已验收成果（原成果不会被覆盖）</b>
        <div class="meta">更正会新增一版待审成果并关联原成果，原成果、审核记录与原件都会保留；更正后的成果仍需独立审核。</div>
        <label class="field"><span>更正任务编号（须与原成果同一个项目）</span>
          <input id="corr-task${sfx2}" type="text" placeholder="task-…" autocomplete="off"></label>
        <label class="field"><span>更正说明</span>
          <input id="corr-summary${sfx2}" type="text" placeholder="例如：修正交付稿第 3 节的数据"></label>
        <label class="field"><span>更正成果正文</span>
          <textarea id="corr-content${sfx2}" rows="5" placeholder="填写更正后的成果正文"></textarea></label>
        <button class="btn-mini" type="button" id="corr-submit${sfx2}"
          data-corr="${esc(corrId)}">提交更正成果</button>
        <div class="meta">服务端会校验原成果确已通过独立验收、与你同项目且对你可见；
          跨项目挂接或未验收成果一律被拒。</div>
      </div>
    </div>` : ''}` : '';

  // 正文按**角色**重排：DOM 顺序 = 阅读顺序 = Tab 顺序（不能用 CSS order 代替）。
  // 审核者：成果原件/版本 → 验收标准 → 审核动作 → 再看历史；
  // 执行者：返工原因 → 要交的结果与检查项 → 再看记录。
  const secBrief = `        <section class="detail-section sec-brief">
          <h3>${icon('file')} 任务说明</h3>
          ${taskTimesBlock(t)}
          ${t.objective ? `<div class="fld"><div class="fld-k">任务目标</div><div class="fld-v">${esc(t.objective)}</div></div>` : ''}
          ${t.context ? `<div class="fld"><div class="fld-k">背景说明</div><div class="fld-v">${esc(t.context)}</div></div>` : ''}
          ${safeList(t.requirements, '执行要求', (arr) => `
            <div class="fld"><div class="fld-k">执行要求</div>
              <ul class="body-list fld-v">${arr.map((r) => `<li>${esc(r)}</li>`).join('')}</ul></div>`, '')}
          ${safeList(t.inputs, '输入资料', (arr) => `
            <div class="fld"><div class="fld-k">输入资料</div>
              <ul class="body-list fld-v">${arr.map((r) => `<li>${esc(typeof r === 'string' ? r : JSON.stringify(r))}</li>`).join('')}</ul></div>`, '')}
          ${!t.objective && !t.context
            && !(Array.isArray(t.requirements) && t.requirements.length)
            && !(Array.isArray(t.inputs) && t.inputs.length)
            ? `<div class="meta">未填写任务目标、背景说明、执行要求或输入资料。</div>` : ''}
        </section>`;
  const secChecklist = `        <section class="detail-section sec-checklist" id="ck-sec${sfx || ''}">
          <h3>${icon('check')} 检查项</h3>
          ${checklistHtml(t)}
        </section>`;
  const secEvidence = `        <section class="detail-section sec-evidence" id="ev-sec${sfx || ''}">
          <h3>${icon('doc')} 交付成果</h3>
          ${ls ? `
            <div class="ev-card">
              <div class="ev-head">
                <h2>成果原件</h2>
                <span class="ev-ver">第 ${esc(ls.evidence_version)} 版</span>
              </div>
              <div class="ev-file">
                <span class="ev-ico">${icon('file')}</span>
                <span>
                  <span class="ev-name">${esc(ls.evidence_filename || ls.summary || '成果文件')}</span>
                  <div class="ev-meta">
                    <span>提交人 ${esc(ls.submitted_by_name || ls.submitted_by || '未记录')}</span>
                    <span>提交于 ${esc(fmtTime(ls.created_at))}</span>
                    <span>第 ${esc(ls.evidence_version)} 版</span>
                    ${ls.evidence_size ? `<span>${esc(ls.evidence_size)} 字节</span>` : ''}
                  </div>
                </span>
              </div>
              ${ls.summary ? `
                <details class="ev-summary">
                  <summary>提交说明</summary>
                  <div class="ev-summary-full">${esc(ls.summary)}</div>
                </details>` : ''}
              <div class="ev-actions">
                <button class="btn-primary" type="button" data-evidence="${esc(ls.evidence_id)}">${icon('doc')} 查看成果原件</button>
                ${submissionHistory(t, sfx || '') ? `<button class="btn-ghost" type="button" id="hist-toggle${sfx || ''}">查看提交记录</button>` : ''}
              </div>
              <div id="evidence-box${sfx || ''}"></div>
              ${krefBox(ls)}
                             ${quoteBox(ls)}

              <div id="hist-box${sfx || ''}" hidden>${submissionHistory(t, sfx || '')}</div>
              <div class="ev-rule"></div>
            </div>`
          + `<section class="detail-section ev-acc-panel">
               <h3>${icon('check')} 验收标准</h3>
               ${safeList(t.acceptance, '验收标准', (arr) => `
                 <ul class="ev-acc">${arr.map((a) => `<li><span class="acc-mark"></span><span>${esc(a)}</span></li>`).join('')}</ul>
                 <details class="help-fold"><summary>说明</summary>
                   <div class="help-body">这些是验收标准。提交不等于已通过，要审核人点头才算。</div>
                 </details>`,
                 `<div class="meta">未填写验收标准，审核人缺少判定依据。</div>`)}
             </section>`
            : `<div class="empty">尚未提交交付成果</div>`}
        </section>`;
  const secReview = `        <section class="detail-section" id="rv-sec${sfx || ''}">
          <h3>${icon('clipboard')} 审核记录</h3>
          ${reviewRecordHtml(t)}
        </section>`;
  const secProgress = `        <section class="detail-section sec-progress">
          <h3>${icon('chart')} 执行记录</h3>
          ${progressBlock(t)}
        </section>`;
  /* 提问区（2026-11-27 按交接包改：多条提问默认收起）。
   * 原来所有提问连同原文、答复、输入框**全部平铺**：
   * 一条任务挂 5 个提问就是 5 屏长内容，答复按钮被顶到看不见的地方。
   * 现在：待答复的排在最前且**默认展开**（那是要你动手的），
   * 已答复与已撤回的收进折叠层，要看再点开。
   * 直达链接 ?answer=<qid> 过来的那条会自动展开（见 focusQuestionAnswer）。 */
  const qList = (t.questions || []);
  const qWaiting = qList.filter((q) => q.status === 'waiting');
  const qDone = qList.filter((q) => q.status !== 'waiting');
  const qItem = (q) => `
    <li>
      <div class="t">${esc(q.question)}</div>
      ${q.status === 'withdrawn'
        ? `<div class="meta">已撤回${q.withdraw_reason ? '（原因：' + esc(q.withdraw_reason) + '）' : ''} · 记录保留可查</div>`
        : q.answer
          ? `<div class="meta">${esc(q.answered_by_name || q.answered_by)} 已答复：${esc(q.answer)}</div>`
          : '<div class="meta"><span class="tag review">待答复</span></div>'}
      ${(q.additional_answers || []).length ? `<div class="meta">补充答复 ${q.additional_answers.length} 条（原答复保留）：${q.additional_answers.map((a) => `${esc(a.answered_by_name || a.answered_by || '')}：${esc(a.answer)}`).join('　｜　')}</div>` : ''}
      ${q.status === 'waiting' && canAnswerQuestion(q) ? `<div class="qa-answer" data-qid="${esc(q.question_id)}">
        <textarea class="qa-answer-input" rows="2" placeholder="填写答复（答复是执行者的正式依据，答复后不能改口）"></textarea>
        <div class="qa-answer-actions">
          <button class="btn-primary qa-answer-send" type="button">提交答复</button>
          ${canWithdrawQuestion(q) ? `<button class="btn-ghost qa-answer-withdraw" type="button" data-withdraw-question="${esc(q.question_id)}">撤回提问</button>` : ''}
          <span class="qa-answer-msg meta"></span>
        </div>
      </div>` : (q.status === 'waiting' && canWithdrawQuestion(q) ? `<div class="qa-answer-actions"><button class="btn-ghost" type="button" data-withdraw-question="${esc(q.question_id)}">撤回提问</button></div>` : '')}
    </li>`;
  const secQuestions = qList.length ? `<section class="detail-section">
          <h3>${icon('bell')} 问题与答复</h3>
          ${qWaiting.length ? `<ul class="list">${qWaiting.map(qItem).join('')}</ul>` : ''}
          ${qDone.length ? `
          <details class="fold qa-fold" id="qa-done-fold">
            <summary>已答复与已撤回（${qDone.length} 条）</summary>
            <div class="fold-body"><ul class="list">${qDone.map(qItem).join('')}</ul></div>
          </details>` : ''}
        </section>` : '';
  const decisionPanel = `               ${(ls && t.my_relation && t.my_relation.can_review && !ls.decision) ? `
               <div class="rv-decision-panel" data-sid="${esc(ls.submission_id)}" data-hash="${esc(ls.evidence_hash)}" data-ver="${esc(ls.evidence_version)}">
                 <div class="rv-dec-head"><h3>${icon('flag')} 成果审核决定</h3><span class="meta">对照验收标准检查成果原件后决定</span></div>
                 <p class="rv-dec-note">审核结论只有通过 / 退回返工；退回必须写原因，可以引用成果原文。执行者不能审核自己的成果。</p>
                 <textarea class="rv-dec-reason" rows="2" placeholder="退回原因（退回必填；通过可留空）"></textarea>
                 <div class="rv-dec-actions">
                   <button class="btn-primary rv-dec-accept" type="button">通过审核</button>
                   <button class="btn-ghost rv-dec-reject" type="button">退回返工</button>
                   <span class="rv-dec-msg meta"></span>
                 </div>
               </div>` : ''}`;
  const secDecision = decisionPanel.trim() ? `<section class="detail-section sec-decision">${decisionPanel}</section>` : '';
  const gapBlock = o.withReviewerGap === false ? '' : reviewerGap(t);
  const relBriefHtml = taskRelationBrief(t, sfx);
  const isReviewer = !!(rel.can_review || rel.relation === 'reviewer');
  const isExecutor = rel.relation === 'responsible' || rel.relation === 'named_executor';
  const orderedBody = [
    relBriefHtml,
    ...(isReviewer
      ? [gapBlock, secEvidence, secDecision, secBrief, secChecklist]
      : isExecutor
        ? [secBrief, secChecklist, secEvidence]
        : [secBrief, secChecklist, secEvidence, gapBlock]),
    secReview, secProgress, secQuestions,
  ].join('\n');

  return `
    ${doneNote}
    <div class="detail">
      <div class="detail-main${isReviewer ? ' role-review' : (isExecutor ? ' role-execute' : '')}">
        ${orderedBody}
      </div>

      <aside class="detail-side">
        <div class="rail-card">
          <h3>当前责任</h3>
          <div class="rail-person">
            ${avatarHtml(duty.who, '', duty.whoHas ? duty.whoId : '')}
            <span>
              <span class="rp-name">${esc(duty.who)}</span>
              <span class="rp-note">${esc(duty.note)}</span>
            </span>
            ${tag(duty.tag)}
          </div>
          <div class="rail-note">参与职责：${esc(RELATION_TEXT[rel.relation] || '仅可见')}${
            rel.can_review ? ' · 我可以审核' : ''}${rel.can_claim ? ' · 我可以领取' : ''}</div>
        </div>

        <div class="rail-card">
          <h3>处理进度</h3>
          <div class="timeline">
            ${tl.items.map((i) => `
              <div class="tl-item ${i.cls}">
                <span class="tl-node">${i.cls === 'done' ? icon('check', '') : ''}</span>
                <div class="tl-title">${esc(i.title)}</div>
                <div class="tl-state">${esc(i.state)}</div>
              </div>`).join('')}
          </div>
          ${tl.mode ? `<div class="rail-note">审核方式：${esc(reviewModeText(tl.mode))}</div>` : ''}
        </div>
      </aside>
    </div>`;
}

// 详情里的交互绑定。root 可以是整页 view，也可以是弹窗里的容器。
function bindTaskDetail(t, root, sfx) {
  const s = sfx || '';
  const btn = root.querySelector('[data-evidence]');
  if (btn) btn.onclick = () => loadEvidence(btn.dataset.evidence, `#evidence-box${s}`);
  const histToggle = root.querySelector(`#hist-toggle${s}`);
  const histBox = root.querySelector(`#hist-box${s}`);
  if (histToggle && histBox) {
    histToggle.onclick = () => {
      const open = histBox.hasAttribute('hidden');
      if (open) { histBox.removeAttribute('hidden'); histToggle.textContent = '收起提交记录'; }
      else { histBox.setAttribute('hidden', ''); histToggle.textContent = '查看提交记录'; }
    };
  }
  root.querySelectorAll('[data-hist-evidence]').forEach((b) => {
    b.onclick = () => loadEvidence(b.dataset.histEvidence, `#evidence-history-box${s}`);
  });
  // UX19：首屏「成果原件 / 审核记录」定位入口。
  bindJumpLinks(root);
  // §29 已验收成果更正：网页上的必要动作。用的是既有正式接口
  // （上传证据 + 带 corrects_submission_id 提交成果），不新建业务端点、不造编辑平台。
  const corrOpen = root.querySelector('[data-corr-open]');
  const corrBox = root.querySelector(`#corr-box${s}`);
  if (corrOpen && corrBox) {
    corrOpen.onclick = () => { corrBox.hidden = !corrBox.hidden; };
  }
  const corrSubmit = root.querySelector(`#corr-submit${s}`);
  if (corrSubmit) corrSubmit.onclick = async () => {
    const taskEl = root.querySelector(`#corr-task${s}`);
    const sumEl = root.querySelector(`#corr-summary${s}`);
    const bodyEl = root.querySelector(`#corr-content${s}`);
    const targetTask = taskEl ? taskEl.value.trim() : '';
    const content = bodyEl ? bodyEl.value : '';
    if (!targetTask) { banner('先填更正任务编号（须与原成果同一个项目）', 'err'); return; }
    if (!content.trim()) { banner('先填更正成果正文', 'err'); return; }
    corrSubmit.disabled = true;
    try {
      const ev = await uploadEvidence(content);
      await apiSend('POST', `/v1/tasks/${encodeURIComponent(targetTask)}/submissions`, {
        evidence_id: ev.evidence_id,
        evidence_hash: ev.content_hash,
        summary: (sumEl && sumEl.value.trim()) || '更正已验收成果',
        idempotency_key: `corr-${corrSubmit.dataset.corr}-${Date.now()}`,
        corrects_submission_id: corrSubmit.dataset.corr,
      });
      banner('更正成果已提交，等待独立审核；原已验收成果保持原样。', 'ok');
      if (s === '-dlg') await openTaskDialog(targetTask);
      else await renderTaskDetail(targetTask);
    } catch (e) {
      corrSubmit.disabled = false;
      banner(e.message || '提交更正失败', 'err');
    }
  };
  // 撤回未答复的提问（Owner 2026-11-11 批准）：只有提问人本人或管理员能撤。
  // 服务端是真正的权限闸门，这里只是不把灰按钮摆给无关的人。
  root.querySelectorAll('[data-withdraw-question]').forEach((b) => {
    b.onclick = async () => {
      const qid = b.dataset.withdrawQuestion;
      // 2026-11-27 改：撤回必须写原因（服务端也强制）。
      // 为什么：一条 withdrawn 的提问，事后分不清是「问题问错了作废」
      // 还是「没人理所以撤掉」——两种含义完全不同，对复盘是两回事。
      const reason = window.prompt(
        '撤回提问，请写一句原因（必填）：\n'
        + '比如「问题问错了，重新提」或「已经不用问了」',
        '');
      if (reason === null) return;                 // 点了取消
      if (!reason.trim()) {
        setNotice('撤回必须写一句原因，否则事后分不清是作废还是没人理', 'error');
        return;
      }
      if (!confirm('确认撤回？记录与原因都会保留可查。')) return;
      b.disabled = true;
      try {
        await apiSend('POST', `/v1/questions/${qid}/withdraw`,
                      { withdraw_reason: reason.trim() });
        if (s === '-dlg') await openTaskDialog(t.task_id);
        else await renderTaskDetail(t.task_id);
      } catch (e) {
        b.disabled = false;
        setNotice('撤回失败：' + (e.message || '连接失败'), 'error');
      }
    };
  });
  // R2 新版：成果审核决策（真实对接 POST /v1/submissions/{id}/reviews）
  const rvPanel = root.querySelector('.rv-decision-panel');
  if (rvPanel) {
    const sid = rvPanel.dataset.sid;
    const hash = rvPanel.dataset.hash;
    const reasonEl = rvPanel.querySelector('.rv-dec-reason');
    const msgEl = rvPanel.querySelector('.rv-dec-msg');
    const fire = async (decision) => {
      const reason = reasonEl ? reasonEl.value.trim() : '';
      if (decision === 'reject' && !reason) {
        if (msgEl) msgEl.textContent = '退回返工必须写原因';
        return;
      }
      const ver = Number(rvPanel.dataset.ver || 1);
      const payload = { decision, expected_hash: hash, expected_version: ver };
      if (reason) payload.reason = reason;
      try {
        await apiSend('POST', `/v1/submissions/${encodeURIComponent(sid)}/reviews`, payload);
        banner(decision === 'accept' ? '已通过成果审核' : '已退回返工，等待执行方修改', 'ok');
        if (s === '-dlg') await openTaskDialog(t.task_id);
        else await renderTaskDetail(t.task_id);
      } catch (e) {
        if (msgEl) msgEl.textContent = e.message || '提交审核失败';
        banner(e.message || '提交审核失败', 'err');
      }
    };
    const acc = rvPanel.querySelector('.rv-dec-accept');
    const rej = rvPanel.querySelector('.rv-dec-reject');
    if (acc) acc.onclick = () => fire('accept');
    if (rej) rej.onclick = () => fire('reject');
  }
  // R2 新版：任务详情内直接答复提问（真实 POST /v1/questions/{id}/answers）
  root.querySelectorAll('.qa-answer').forEach((box) => {
    const btn = box.querySelector('.qa-answer-send');
    const input = box.querySelector('.qa-answer-input');
    const msg = box.querySelector('.qa-answer-msg');
    if (!btn || !input) return;
    btn.onclick = async () => {
      const text = input.value.trim();
      if (!text) { if (msg) msg.textContent = '先填写答复内容'; return; }
      btn.disabled = true;
      try {
        await apiSend('POST', `/v1/questions/${encodeURIComponent(box.dataset.qid)}/answers`, { answer: text });
        banner('答复已提交；答复是执行者的正式依据，之后不能改口', 'ok');
        if (s === '-dlg') await openTaskDialog(t.task_id);
        else await renderTaskDetail(t.task_id);
      } catch (e) {
        btn.disabled = false;
        if (msg) msg.textContent = e.message || '提交答复失败';
      }
    };
  });
}

/** 谁能撤回提问：提问人本人或管理员。身份没加载出来时不藏按钮，点了服务端会明确拒。 */
/** 谁能答复：待答复、且不是提问人本人（不能自答自批）。最终由服务端裁决。 */
function canAnswerQuestion(q) {
  const me = (state.identity || {}).actor_id;
  if (!me || !q || q.status !== 'waiting') return false;
  return q.asked_by !== me;
}
function canWithdrawQuestion(q) {
  if (state.isAdmin) return true;
  const me = (state.identity || {}).actor_id || (state.me || {}).actor_id;
  if (me && q && q.asked_by) return me === q.asked_by;
  return true;
}

// 详情里的「定位到某一节」入口。
// 用按钮滚动而不是 <a href="#…">——这个应用的 location.hash 是路由，
// 改 hash 会把用户踢出当前页面。
function bindJumpLinks(root) {
  root.querySelectorAll('[data-jump]').forEach((b) => {
    b.onclick = () => {
      const el = root.querySelector(`#${CSS.escape(b.dataset.jump)}`);
      if (!el) return;
      el.scrollIntoView({ behavior: 'smooth', block: 'start' });
      el.classList.add('is-jump-target');
      setTimeout(() => el.classList.remove('is-jump-target'), 1800);
    };
  });
}

async function ensureTaskContext() {
  // 「我能不能领这条」必须按当前身份的待办判定，不能只看任务状态。
  if (!state.worklist) {
    try { state.worklist = await api('/v1/my/worklist'); } catch { state.worklist = null; }
  }
  if (!state.identity) {
    try { state.identity = await api('/v1/my/identity'); } catch { state.identity = null; }
  }
}

function taskBackTarget() {
  // 返回目标：从项目里点进来的回原项目/里程碑，从任务列表进来的回列表。
  const cameFromProject = state.origin && /^#\/projects\//.test(state.origin);
  return cameFromProject
    ? { target: state.origin, label: '返回项目' }
    : { target: '#/tasks', label: '返回任务' };
}

// 整页任务详情（直达链接 #/tasks/{id}）。
async function renderTaskDetail(taskId, tok = state.navTok) {
  // 先切页画骨架（2026-11-27）：点任务列表的某一行，页面立刻变过去，
  // 数据回来再填。原来要等接口，人会觉得点了没反应。
  const taskBack = taskBackTarget();
  if (!commitView(tok, `
    ${backBar(taskBack.target, taskBack.label)}
    ${skeleton('任务详情', 5)}`, 'view')) return;
  const t = await api(`/v1/tasks/${taskId}`);
  await ensureTaskContext();
  if (!commitView(tok, `
    <div class="detail-head">
      ${backBar(taskBack.target, taskBack.label)}
      ${taskDetailHead(t)}
    </div>
    ${taskDetailBody(t, '', { withReviewerGap: true })}`, 'view')) return;
  bindTaskDetail(t, view, '');
  bindReviewerPicker(taskId);
  // 待答复面板的「答复这条」直达（2026-11-27 加）：
  // 光跳到任务页没用 —— 老板还得自己找哪条是刚才那条。
  // 这里直接滚到那条提问的输入框并把光标放进去，打完就能提交。
  focusQuestionAnswer(taskId);
}

/**
 * 跳到指定提问的答复输入框并聚焦。
 *
 * 从哪儿来：待答复面板的「答复这条」→ /tasks/<id>?answer=<question_id>
 * 为什么用 query：这个应用的 location.hash 就是路由（#/tasks/xxx），
 * 再挂 #answer-xxx 会被 parseHash 当成路由的一部分，路由直接坏掉。
 * parseHash() 本来就返回 {name, id, query}，query 是干净的传参方式。
 *
 * 找不到时不报错：可能是那条已被别人答复了，或者权限不够看不到。
 * 这时正常显示任务页就好，不要打断老板。
 */
function focusQuestionAnswer(taskId) {
  let qid = '';
  try {
    const { query } = parseHash();
    qid = (query && query.answer) || '';
  } catch { qid = ''; }
  if (!qid) return;
  // 等一拍：bindTaskDetail 刚画完，DOM 已在，但保险起见让它稳定。
  requestAnimationFrame(() => {
    const box = document.querySelector(`.qa-answer[data-qid="${CSS.escape(qid)}"]`);
    if (!box) return;
    // 直达的那条可能在「已答复与已撤回」的折叠层里（2026-11-27）：
    // 不先展开的话，找得到 DOM 但用户看不到，答复框等于不存在。
    const fold = box.closest('details');
    if (fold && !fold.open) fold.open = true;
    const input = box.querySelector('.qa-answer-input');
    if (input) {
      input.focus();
      input.scrollIntoView({ behavior: 'smooth', block: 'center' });
    } else {
      box.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  });
}

// ---------------------------------------------------------------- 任务详情弹窗
//
// 列表里点任务行就打开，不跳页。原生 dialog：Esc 能关、点遮罩能关、
// 关闭后焦点回到原来的行、背景锁滚。内容与整页同一份组件、同一份接口。

let taskDialog = null;
let taskDialogOpener = null;

function ensureTaskDialog() {
  if (taskDialog && document.body.contains(taskDialog)) return taskDialog;
  const dlg = document.createElement('dialog');
  dlg.className = 'sheet task-sheet';
  dlg.innerHTML = `
    <div class="sheet-head">
      <h2>任务详情</h2>
      <button class="sheet-close" type="button" aria-label="关闭">×</button>
    </div>
    <div class="sheet-body"></div>`;
  document.body.appendChild(dlg);
  dlg.querySelector('.sheet-close').onclick = () => closeTaskDialog();
  dlg.addEventListener('close', () => {
    document.body.classList.remove('sheet-open');
    // 弹窗关掉：它自己那两个区域的原件地址回收（别的区域不受影响）。
    releaseEvidenceIn(dlg.querySelector('.sheet-body'));
    if (taskDialogOpener && document.body.contains(taskDialogOpener)) {
      try { taskDialogOpener.focus(); } catch { /* 忽略 */ }
    }
    taskDialogOpener = null;
    // 首页驾驶舱开的任务弹窗：关掉后清标记，焦点还给首页那一行。
    if (dlg.classList.contains('home-task-sheet')) {
      dlg.classList.remove('home-task-sheet');
      delete dlg.dataset.homeFocus;
      if (homeTaskOrigin && homeTaskOrigin.isConnected) {
        try { homeTaskOrigin.focus({ preventScroll: true }); } catch { /* 忽略 */ }
      }
      homeTaskOrigin = null;
      // 处理成果时若发生写操作，弹窗关掉后刷新首页数字（不丢上下文）。
      if (homeMutationPending && parseHash().name === 'home') {
        homeMutationPending = false;
        renderHome().then(() => {
          const host = homeListDialog && homeListDialog.open ? homeListDialog : view;
          const original = homeTaskEntry && host.querySelector('[data-home-item="' + CSS.escape(homeTaskEntry) + '"]');
          (original || host.querySelector('[data-home-group="pending"]'))?.focus({ preventScroll: true });
        });
      }
    }
  });
  dlg.addEventListener('click', (ev) => { if (ev.target === dlg) closeTaskDialog(); });
  taskDialog = dlg;
  return dlg;
}

function closeTaskDialog() {
  if (taskDialog && taskDialog.open) taskDialog.close();
}

async function openTaskDialog(taskId) {
  const dlg = ensureTaskDialog();
  const body = dlg.querySelector('.sheet-body');
  body.innerHTML = '<div class="small muted">读取中…</div>';
  if (!dlg.open) {
    taskDialogOpener = document.activeElement;
    dlg.showModal();
    document.body.classList.add('sheet-open');
  }
  try {
    const t = await api(`/v1/tasks/${taskId}`);
    // 弹窗正文要换了：先把**这块**里的原件地址回收（只影响这个弹窗的区域）。
    releaseEvidenceIn(body);
    body.innerHTML = `
      <div class="detail-head">${taskDetailHead(t)}</div>
      ${taskDetailBody(t, '-dlg', { withReviewerGap: false })}`;
    bindTaskDetail(t, body, '-dlg');
    const closeBtn = dlg.querySelector('.sheet-close');
    if (closeBtn) closeBtn.focus();
  } catch (e) {
    body.innerHTML = moduleFail('任务详情读取失败：' + (e.message || '连接失败'), 'taskdlg');
  }
}

// 员工自己干活的面板：领取 / 记进展 / 提交成果 / 提问。
// 看板原本只能看，但目标写明真人要能「领取、推进、提问、提交」——
// 安排派谁做是老板的事，领取和交付是员工自己的事，两者不冲突。
// 真人实测时正是卡在这里：任务在自己的可领列表里，页面上却没有领取入口。
async function uploadEvidence(content) {
  const res = await fetch(api_path(`/v1/evidence?filename=交付稿.md`), {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'text/markdown; charset=utf-8' }),
    credentials: 'same-origin',
    body: content,
  });
  let out = {};
  try { out = await res.json(); } catch { out = {}; }
  if (res.status === 401) handleSessionExpired();
  if (!res.ok || out.ok === false) {
    throw new Error(out.message || out.detail || `HTTP ${res.status}`);
  }
  return out;
}

// 写操作统一走这里：带凭据、带业务错误消息，不用 HTTP 200 冒充成功。
async function apiSend(method, path, body, query) {
  const url = api_path(path) + (query ? `?${query}` : '');
  const opt = { method, headers: authHeaders(), credentials: 'same-origin' };
  if (body !== undefined && body !== null) {
    opt.headers['Content-Type'] = 'application/json';
    opt.body = JSON.stringify(body);
  }
  const res = await fetch(url, opt);
  let out = {};
  try { out = await res.json(); } catch { out = {}; }
  if (res.status === 401) handleSessionExpired();
  if (!res.ok || out.ok === false) {
    const err = new Error(out.message || out.detail || `HTTP ${res.status}`);
    err.code = out.error;
    throw err;
  }
  // 写操作成功后清空读缓存：改完必须立刻看到真实结果，
  // 不能让人点了「通过审核」还看到旧的「待审核」（2026-11-27）。
  try { apiCacheClear(); } catch { /* 缓存清理失败不影响写操作本身 */ }
  // 首页驾驶舱：写操作成功后先记标记，等详情弹窗关掉再刷新数字，
  // 避免用户正在审核时数字在背后跳变。
  try { markHomeMutation(path); } catch { /* 标记失败不影响写操作本身 */ }
  return out;
}

// 从 Content-Disposition 里取**真实文件名**（中文名按 RFC 5987 的 filename*）。
function evidenceFileName(disposition, fallback) {
  const d = disposition || '';
  const star = /filename\*\s*=\s*UTF-8''([^;]+)/i.exec(d);
  if (star) {
    try { return decodeURIComponent(star[1].trim()); } catch (e) { /* 解不开就用兜底 */ }
  }
  const plain = /filename="([^"]*)"/i.exec(d);
  if (plain && plain[1]) return plain[1];
  return fallback;
}

// 二进制原件的预览地址：**按展示区域各管各的**。
//
// 上一版用一个全局单例 `_evObjUrl`：每打开一份二进制就把上一个 revoke 掉 ——
// 结果是「当前图片」与「历史 PDF」先后打开后，**前一份的打开/下载跟着失效，页面还不提示**
// （这是 64cabe 引入的真实使用缺陷）。
//
// 现在：地址挂在**展示区域元素**上（WeakMap）：
//   · 不同区域（当前成果区 / 历史成果区；整页 / 弹窗）**互不影响**；
//   · 同一区域重新打开时只清理**自己**那一份；
//   · 区域从 DOM 上被换掉时随元素一起回收 —— **不无界持有 URL**（WeakMap 的键随元素消亡）。
const _evObjUrls = new WeakMap();

function releaseEvidenceBox(box) {
  if (!box) return;
  const old = _evObjUrls.get(box);
  if (!old) return;
  _evObjUrls.delete(box);
  try { URL.revokeObjectURL(old); } catch (e) { /* 忽略 */ }
}

function setEvidenceUrl(box, url) {
  releaseEvidenceBox(box);
  _evObjUrls.set(box, url);
}

/** 某个容器里的原件区域（当前成果区 / 历史成果区）整体清理。 */
function releaseEvidenceIn(root) {
  if (!root || !root.querySelectorAll) return;
  root.querySelectorAll('[id^="evidence-box"], [id^="evidence-history-box"]')
    .forEach((el) => releaseEvidenceBox(el));
}

// 原件读取共用逻辑：最终版和历史版都走同一条带凭据的下载接口，不产生公开裸链接。
//
// **按 Content-Type 分流**（v1.2.8 C 组定点修复）：
// 原来不管什么类型都 `r.text()` 再按 Markdown 渲染——二进制（照片／PDF）取回来就是
// 一串乱码，**人根本看不到自己交的成果**。现在：
//   · 文本／Markdown：照旧按 Markdown 预览 ＋「查看原文」；
//   · 图片（PNG/JPEG…）：**直接显示图**，并给「下载原件」；
//   · PDF：给「在新标签打开 PDF」＋「下载原件」，并用浏览器自带 PDF 阅读器内嵌；
//   · 其他二进制：明确说「不能预览，可下载」，**不显示乱码**。
// 权限与错误语义照旧：401/403/404/超限各按服务端的真实响应给清晰反馈，
// 不暴露令牌、不绕过权限；原件本身与哈希都不动。
async function loadEvidence(eid, boxSelector) {
  const box = $(boxSelector);
  if (!box) return;
  // 快速切换时的结果一致性：后一次打开拿到自己的序号，
  // 旧请求回来时**不许再改这块**（否则会把新结果覆盖掉，或把新地址误撤销）。
  const seq = (box._evSeq || 0) + 1;
  box._evSeq = seq;
  box.innerHTML = '<div class="small muted">读取中…</div>';
  try {
    const r = await fetch(api_path(`/v1/evidence/${encodeURIComponent(eid)}/download`), {
      headers: authHeaders(),
      credentials: 'same-origin',
    });
    if (box._evSeq !== seq) return;
    if (!r.ok) {
      if (r.status === 401) { handleSessionExpired(); return; }
      const j = await r.json().catch(() => ({}));
      // 分开说：无权看 / 真的读不到，别一律叫「读取失败」。
      const why = r.status === 403 ? '你没有查看这份成果的权限。'
        : r.status === 404 ? '找不到这份原件，可能已被清理。'
        : (j.message || `HTTP ${r.status}`);
      releaseEvidenceBox(box);
      box.innerHTML = `<div class="note-line err">${esc(why)}</div>`;
      return;
    }
    const hash = r.headers.get('X-Evidence-Hash') || '';
    const mime = (r.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase();
    const fname = evidenceFileName(r.headers.get('Content-Disposition'), eid);
    const isText = mime.startsWith('text/') || mime === 'application/json'
      || mime === 'application/xhtml+xml' || mime.includes('markdown')
      || mime.includes('xml');
    if (isText) {
      const text = await r.text();
      if (box._evSeq !== seq) return;
      // 这一块现在显示文字了，它原来的二进制地址就没用了 —— 只清**这一块**。
      releaseEvidenceBox(box);
      box.innerHTML = `
        <div class="ev-preview">
          <div class="ev-preview-head">阅读预览 · 原件内容已校验，排版不改动原文</div>
          ${mdRender(text)}
        </div>
        <details class="fold" style="margin-top:8px">
          <summary>查看原文</summary>
          <div class="fold-body"><pre class="pre">${esc(text)}</pre></div>
        </details>`;
      return;
    }
    // 二进制：按类型给「能看／能开／能下」的动作，**不把字节当文本渲染**。
    const blob = await r.blob();
    if (box._evSeq !== seq) return;
    releaseEvidenceBox(box);
    const url = URL.createObjectURL(blob);
    setEvidenceUrl(box, url);
    const size = blob.size < 1024 ? `${blob.size} 字节`
      : blob.size < 1024 * 1024 ? `${(blob.size / 1024).toFixed(1)} KB`
      : `${(blob.size / 1024 / 1024).toFixed(1)} MB`;
    const dl = `<a class="btn-mini" href="${url}" download="${esc(fname)}">下载原件</a>`;
    if (mime.startsWith('image/')) {
      box.innerHTML = `
        <div class="meta">原件图片：${esc(fname)} · ${esc(size)}</div>
        <div class="ev-media"><img class="ev-image" src="${url}" alt="${esc(fname)}"></div>
        <div class="ev-actions">${dl}</div>`;
    } else if (mime === 'application/pdf') {
      box.innerHTML = `
        <div class="meta">原件 PDF：${esc(fname)} · ${esc(size)}</div>
        <div class="ev-actions">
          <a class="btn-mini" href="${url}" target="_blank" rel="noopener">在新标签打开 PDF</a>
          ${dl}
        </div>
        <object class="ev-pdf" data="${url}" type="application/pdf">
          <div class="small muted">这个浏览器不能直接显示 PDF，请用上面的「在新标签打开 PDF」或「下载原件」。</div>
        </object>`;
    } else {
      box.innerHTML = `
        <div class="note-line">这份原件暂不能在网页里直接预览，原件没有被改动，可以下载后用本地程序打开。</div>
        <div class="meta">${esc(fname)} · ${esc(size)}</div>
        <div class="ev-actions">${dl}</div>`;
    }
  } catch (e) {
    if (box._evSeq !== seq) return;
    releaseEvidenceBox(box);
    box.innerHTML = `<div class="note-line err">读取失败：${esc(e.message || '连接中断')}</div>`;
  }
}

function nextActionText(t) {
  const rel = t.my_relation || {};
  const myId = (state.identity || {}).actor_id;
  // 谁在执行已经由「当前责任」卡片结构化呈现（负责人/审核人/工位），
  // 所以这一行**只说与当前用户有关的事**：你要做什么、或者你被卡在哪。
  // 与你无关的状态（别人在做、别人在审、已验收、已取消）一律不重复播报——
  // 那是聊天窗的做法，不是软件该有的样子。
  const responsibleId = t.responsible_actor_id || t.responsible || '';
  if (t.status === 'ready') {
    // 待领取不等于「要去找 AI 秘书要人」。也不指向「我可以接的」——
    // 那个页面根本不存在，让人去找等于把人引到死路。
    const mine = (state.worklist && state.worklist.claimable) || [];
    // F2：这一版的执行主路径是**员工自己的 AI 工具经 MCP**——
    // 领取、记进展、交成果都在 AI 工具那一侧做，网页这一层是**只读看板**。
    // 所以这里只讲清「谁在执行、你要做什么、下一步去哪个入口」，
    // **不再暗示网页上能手工领**，也**不重新加人工执行表单**。
    // （旧文案说「在网页上领走就能开工」，把人引到一个网页上并不存在的动作。）
    const claim = mine.find((x) => x.task_id === t.task_id);
    if (claim) {
      return '这条任务可由你承接。请在已连接的 AI 工作助手里领取并开始执行，进展和成果会同步到这里。';
    }
    const blockedHere = ((state.worklist && state.worklist.blocked) || []).find((x) => x.task_id === t.task_id);
    if (blockedHere) {
      const b = blockedHere.claim_blocker || {};
      const waits = (b.blocking_tasks || []).map((x) => x.title).filter(Boolean).join('、');
      const unblock = b.unblock || {};
      return `当前还不能领取：${b.reason || blockedHere.blocked_reason || rel.claim_reason || '前置条件未满足'}${waits ? ('在等：' + waits + '。') : ''}${unblock.who ? ('需要 ' + unblock.who + '：' + (unblock.condition || '')) : ''}`;
    }
    // 已经点名给别人、只是对方还没领：对当前用户没有待办，
    // 责任归属由「当前责任」卡片显示，这里不再复述。
    const box = taskOwner(t);
    if (box.pending) {
      return '';
    }
    // 不能领就把**当前承接条件**讲清楚，并给出真实可行的下一步。
    const why = rel.claim_reason || '这条不在你当前可承接的范围里。';
    return `当前不可领取：${why}`;
  }
  if (t.status === 'in_progress') {
    // F2：旧文案说进展与成果「都在下面」，暗示人可以在网页上手工记进展与手工交成果，
    // 与真实执行路径（AI 工具经 MCP）矛盾。改成讲清进展会回到哪。
    // 负责人本人打开自己负责的任务时，必须给出入口指引，不能把他挡在门外。
    if (myId && responsibleId === myId) {
      return '执行与交付在已连接的 AI 工作助手里推进，进展和成果会同步到这里。';
    }
    // 别人在做：状态由「当前责任」显示，这里不重复播报。
    return '';
  }
  if (t.status === 'review') {
    // 「轮到你」只在真的轮到你时才说。审核人是别人，就明说是别人的责任。
    if (rel.can_review) {
      return '轮到你审核：对照验收标准检查成果原件，决定通过或退回。';
    }
    // 审核人是谁由「当前责任」卡片显示；缺审核人的情况由页面里的审核人缺口卡片显示。
    // 这里只回答「轮到你了吗」。
    return '';
  }
  // UX19：状态就一句规范短语，别写成交接说明。
  // 成果与审核摘要放在首屏的「已完成」摘要块里，不塞进这句话。
  if (t.status === 'accepted') return '';
  if (t.status === 'blocked') {
    return (myId && responsibleId === myId)
      ? '该任务受阻，需你解除阻塞后继续。'
      : '';
  }
  if (t.status === 'cancelled') return '';
  return '';
}

function fmtTime(iso) {
  if (!iso) return '';
  try { return new Date(iso).toLocaleString('zh-CN', { hour12: false }); }
  catch { return iso; }
}

function reviewModeText(m) {
  return { independent: '独立审核', delegated: '代理审核', self: '自审' }[m] || m;
}

function decisionText(d) {
  return { accept: '通过', reject: '退回返工', }[d] || '还没审';
}

// 审核点名的原句。返工的一方靠它定位，不用全文 grep 猜是哪几处。
function quoteBox(s) {
  const q = s && s.quoted;
  if (!q || !q.length) return '';
  return `
    <div class="qbox">
      <div class="q-h">被点名的原句（就改这些）</div>
      ${q.map((x) => `
        <div class="q-item">
          <div class="q-text">${esc(x.text)}</div>
          ${x.note ? `<div class="small">为什么：${esc(x.note)}</div>` : ''}
        </div>`).join('')}
    </div>`;
}

// 这份成果引用了哪几条知识（2026-11-29）。
// 为什么摆在成果卡里、而不是另开一页：审核人本来就在读这份成果，
// 引用必须在他眼皮底下 —— 换个地方让他跳过去看，多半没人看。
// 空列表就整块不渲染：没挂引用不是问题，不该占版面。
function krefBox(s) {
  const refs = s && s.knowledge_refs;
  if (!refs || !refs.length) return '';
  return `
    <div class="qbox kref-box">
      <div class="q-h">这份成果参考了这些知识（第几版是提交那一刻记下的）</div>
      ${refs.map((r) => `
        <div class="q-item">
          <div class="q-text">${esc(r.title || r.item_id)}<span class="meta"> · 第 ${esc(r.version_no)} 版</span></div>
          ${r.tampered
            ? `<div class="small" style="color:var(--warn)">⚠ 这一版正文在引用之后被改过（版本号没变）—— 引用时记下的指纹与现在的正文对不上，请联系管理员核对。</div>`
            : ''}
        </div>`).join('')}
    </div>`;
}

// 返工与审核历程。老板要能看见「退了几回才过」，不能只看到最终一版。
function submissionHistory(t, sfx) {
  const all = t.submissions || [];
  if (all.length < 2) return '';
  const rejected = all.filter(s => s.decision === 'reject').length;
  return `
    <h2 style="margin-top:18px">返工与审核历程</h2>
    <div class="meta">一共交了 ${all.length} 版，退回返工 ${rejected} 次。每版原件都能单独打开核对。</div>
    <ul class="hist">
      ${all.map((s, i) => `
        <li>
          <div class="hist-h">
            <b>第 ${i + 1} 次交付</b>
            <span class="tag ${s.decision === 'accept' ? 'accepted' : s.decision === 'reject' ? 'ready' : 'in_progress'}">${esc(decisionText(s.decision))}</span>
          </div>
          <div class="meta">${esc(s.submitted_by)} 于 ${esc(fmtTime(s.created_at))} 提交
            ${s.evidence_size ? ` · ${esc(s.evidence_size)} 字节` : ''}
            ${s.review_mode ? ` · ${esc(reviewModeText(s.review_mode))}` : ''}
            ${s.reviewer_actor_id ? ` · 审核人 ${esc(s.reviewer_actor_id)}` : ''}</div>
          ${s.summary ? `<div class="small">${esc(s.summary)}</div>` : ''}
          ${s.reason ? `<div class="small" style="color:var(--warn)">审核意见：${esc(s.reason)}</div>` : ''}
          ${krefBox(s)}
          ${quoteBox(s)}
          <button class="btn-chip" type="button" data-hist-evidence="${esc(s.evidence_id)}">看这一版原件</button>
        </li>`).join('')}
    </ul>
    <div id="evidence-history-box${sfx || ''}"></div>`;
}

// ---------------------------------------------------------------- 登录

function renderLogin(msg, tok = state.navTok) {
  setChromeVisible(false);
  if (notificationButton) notificationButton.hidden = true;
  if (notificationCenter.dialog?.open) notificationCenter.dialog.close();
  const nameEl = $('#who-name');
  if (nameEl) nameEl.textContent = '未登录';
  // 回到登录页 = 当前没有有效身份：必须清掉上一个企业的名称。
  // 会话中途失效（401）走的是这条路径，且不会整页重载，
  // 所以 boot() 开头的兜底不会执行——清理必须下沉到这里。
  applyOrgIdentity('');
  // 登录是商业第一印象：单独版式（居中、窄卡、品牌图形），
  // 不套业务页的 .card。表单语义、字段 ID、错误提示与登录中状态保持原样。
  if (!commitView(tok, `
    <div class="login-shell">
      <div class="login-card">
        <div class="login-brand">
          <img src="./community-logo.svg" alt="" aria-hidden="true" />
          <span class="login-brand-name" id="brandName">计划魔方社区版</span>
        </div>
        <h1 class="login-title">登录<span id="brandName2">计划魔方社区版</span></h1>
        <p class="login-sub">登录后查看并推进分配给你的工作。</p>
        <form id="login-form" class="login-form">
          <label class="field"><span>登录名</span>
            <input id="li-name" autocomplete="username" required /></label>
          <label class="field"><span>密码</span>
            <input id="li-pw" type="password" autocomplete="current-password" required /></label>
          <div class="login-actions">
            <button class="btn-primary" id="li-go" type="submit">登录</button>
          </div>
        </form>
        ${msg ? `<div class="banner err login-err">${esc(msg)}</div>` : ''}
        <div class="meta login-meta">
          账号由管理员在员工名单中登记并分配初始密码。
          首次登录须先修改初始密码。
        </div>
      </div>
    </div>`)) return;
  const form = $('#login-form');
  form.onsubmit = async (ev) => {
    ev.preventDefault();
    const btn = $('#li-go');
    btn.disabled = true; btn.textContent = '登录中…';
    try {
      const res = await fetch(api_path('/v1/auth/login'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          login_name: $('#li-name').value.trim(),
          password: $('#li-pw').value,
        }),
      });
      const out = await res.json().catch(() => ({}));
      if (!res.ok || out.ok === false) {
        banner(out.message || `登录失败（HTTP ${res.status}）`, 'err');
        btn.disabled = false; btn.textContent = '登录';
        return;
      }
      banner('');
      await boot();
    } catch (e) {
      banner(`登录失败：${e.message}`, 'err');
      btn.disabled = false; btn.textContent = '登录';
    }
  };
}

﻿/* v1.3 §10.12.6 四入口必要显示：待审计划/变更、预览与差异、审核动作、回执查询。
 * 只用现有四个导航，不加第五导航、不做聊天/通用编辑器/视觉改版。 */

/* ============================================================
   计划与变更审核：二级列表 + 详情面板

   原来的做法是把整条队列铺在「我的」页那一长串列表下面，
   点一行就把加载/正文/错误**追加到列表最底部**——
   列表一长，正文就被推到屏幕外，人根本看不到自己点的是哪一条。
   现在改成：队列是**二级面板**（原生 dialog），点行就在**当前可见的
   面板里**显示加载、正文或错误重试；返回列表时页签、页码、
   滚动位置和焦点都还在原处。
   ============================================================ */

// 审核队列的界面状态。分页、当前页签、打开到哪一条、回到列表时的
// 滚动与焦点，都是**本机的阅读位置**，不写服务端。
const stateQ = {
  queue: null,
  tab: 'mine',          // 'mine'＝待我审核；'submitted'＝我提交的（只跟踪）
  page: 0,
  pageSize: 8,
  listScroll: 0,
  focusKind: null,
  focusId: null,
  detail: null,         // {kind, id, mode}
};

const REVIEW_TABS = [
  { key: 'mine', label: '待我审核' },
  { key: 'submitted', label: '我提交的' },
  { key: 'authorize', label: '等我授权' },
];

/** 姓名优先；拿不到姓名就给**完整编号**。
 *
 * 原来这里只留后 6 位（slice(-6)），结果 knowledge-admin-agent 被显示成「-agent」——
 * 人根本看不出在等谁审。编号完整给人看，好过一个残缺字符串。
 * 接口直接给了姓名的（reviewer_name）优先用，不用绕管理员名单。 */
function actorLabel(id, fallback, name) {
  if (!id) return fallback || '未指定';
  if (name) return name;
  const e = (state.employees || []).find((x) => x.actor_id === id);
  if (e && e.name) return e.name;
  return String(id);
}

/** 内部状态说人话。 */
function reviewStatusText(s) {
  return ({
    draft: '未发布',
    published: '已发布',
    accepted: '已通过',
    rejected: '已退回',
    applied: '已生效',
    superseded: '已被新版本替代',
    voided: '已作废',
  })[s] || s || '状态未知';
}

function esc2(s) { return esc(s); }

/**
 * 检查项条目转成可读文字。**兼容两种形状**（2026-11-27 加）。
 *
 * 为什么需要：检查项原来是纯字符串，2026-11-27 改成 {body, details} 对象
 * （details 是「做到什么算过」）。前端旧代码把整项直接 esc2()，
 * 对象进来就渲染成 `[object Object]` —— 老板在草案预览里看到的就是那个。
 *
 * 现在：
 *   · 老数据（字符串）→ 原样返回
 *   · 新数据（对象）  → 取 body；有 details 就带上，因为细节才是「算不算过」的依据
 *   · 认不出来（数字/布尔/空）→ 空字符串，宁可少显示也不显示 [object Object]
 *
 * **不抛错**：预览是只读展示，一项坏了不该让整个预览白屏。
 */
function ckText(raw) {
  if (raw == null) return '';
  if (typeof raw === 'string') return esc(raw);
  if (typeof raw === 'object') {
    const body = raw.body || raw.text || '';
    const det = raw.details || '';
    if (!body && !det) return '';
    if (body && det) return esc(body) + '（' + esc(det) + '）';
    return esc(body || det);
  }
  return '';
}

/** 「我的待办」里显示当前指定给我的计划/变更审核，不要求猜 ID。 */
async function loadReviewQueue() {
  try { stateQ.queue = await api('/v1/my/review-queue'); }
  catch { stateQ.queue = null; }
}

/** 队列里的对象，按类型分开。审核对象与「我提交的」是两回事，不混。 */
function reviewQueueItems(tab) {
  const q = stateQ.queue || {};
  if (tab === 'submitted') {
    return [].concat(
      (q.my_plans_waiting_review || []).map((x) => ({ ...x, _kind: 'project_draft', _mode: 'track' })),
      (q.my_changes_waiting_review || []).map((x) => ({ ...x, _kind: 'task_change', _mode: 'track' })),
      // 已独立审核通过、还没应用的变更：没有这一组，老板在网页上找不到
      // 「重大变更重新授权 / 应用」的入口（总控 2026-11-15 #6886604196）。
      (q.my_changes_ready_to_apply || []).map((x) => ({ ...x, _kind: 'task_change', _mode: 'track' })),
    );
  }
  if (tab === 'authorize') {
    // 授权方视角的「缺项待办」：我是授权方，但这份草案还有门禁没走完。
    // 没有这一组，授权方与起草人不是同一人时，**授权方在队列里发现不了这份草案**。
    return (q.my_plans_waiting_authorization || []).map(
      (x) => ({ ...x, _kind: 'project_draft', _mode: 'authorize' }));
  }
  return [].concat(
    (q.plan_reviews_pending || []).map((x) => ({ ...x, _kind: 'project_draft', _mode: 'review' })),
    (q.change_reviews_pending || []).map((x) => ({ ...x, _kind: 'task_change', _mode: 'review' })),
  );
}

/** 一行队列项。未命名的对象不写「未命名计划」这种半截话。 */
/** 审核队列的一行（2026-11-27 改成人话）。
 *
 *  改之前的样子：「XX 项目的要求变更 ｜ 要求变更 ｜ 第 3 版 ｜ 提交人 知识管理员 ｜ 还差：立项授权、分工确认」
 *  问题：一屏术语，用户看不出「这是什么、要我干什么」。
 *
 *  现在的写法只回答两件事：
 *    ① 这是谁的事（项目名 + 一句话说明状态）
 *    ② 要你干什么（右侧一个明确的动词：去审核 / 去确认 / 去发布 / 去应用）
 *  版本号、编号这些留着但压到最弱，需要核对时还找得到。 */
function rqItemHtml(x) {
  const isChange = x._kind === 'task_change';
  const who = x.project_name || (isChange ? '一份没说项目名的变更' : '一份没说项目名的计划');

  // 一句话说清「现在是什么状态、轮到你做什么」。措辞从配置读（uiText），
  // 不写死在代码里——改说法不用发版。
  let line = '';
  let action = uiText('ui.text.view_action');
  if (x._mode === 'review') {
    line = isChange
      ? `改了${x.task_count != null ? ' ' + x.task_count + ' 件事' : '一些要求'}，${uiText('ui.text.change.review')}`
      : uiText('ui.text.plan.review');
    action = uiText('ui.text.plan.review_action');
  } else if (x._mode === 'authorize') {
    const ver = Number(x.version);
    const miss = [];
    if (Number(x.project_authorized_version || -1) !== ver) miss.push('同意立项');
    if (Number(x.assignment_confirmed_version || -1) !== ver) miss.push('确认分工');
    if (!x.already_accepted) miss.push('等独立评审');
    line = miss.length ? (uiText('ui.text.authorize.missing') + miss.join('、')) : uiText('ui.text.authorize.ready');
    action = miss.length && miss[0] !== '等独立评审' ? uiText('ui.text.authorize.action') : uiText('ui.text.view_action');
  } else if (x.already_accepted && isChange) {
    line = uiText('ui.text.apply');
    action = uiText('ui.text.apply_action');
  } else {
    line = x.reviewer_actor_id
      ? (uiText('ui.text.waiting') + '（' + actorLabel(x.reviewer_actor_id) + '）')
      : '还没指定谁来看';
    action = uiText('ui.text.view_action');
  }

  // 版本与提交人留在最弱一行：核对时用得上，不占注意力。
  const faint = [];
  faint.push('第 ' + x.version + ' 版');
  if (x._mode === 'review' && x.author_actor_id) faint.push('提交人 ' + actorLabel(x.author_actor_id));
  if (x._mode === 'authorize' && x.owner_actor_id) faint.push('起草人 ' + actorLabel(x.owner_actor_id));

  return `<button class="rq-item" type="button" data-rq-open="${esc(x.source_id)}"
      data-rq-kind="${esc(x._kind)}" data-rq-mode="${esc(x._mode)}">
    <span class="rq-item-t">${esc(who)}</span>
    <span class="rq-item-m">${esc(line)}</span>
    ${x.reason ? `<span class="rq-item-r">${esc(x.reason)}</span>` : ''}
    <span class="rq-item-faint">${esc(faint.join(' · '))}</span>
    <span class="rq-item-act">${esc(action)}${icon('chevron')}</span>
  </button>`;
}

/* ---------------------------------------------------------------- 面板 */

let reviewSheet = null;

function ensureReviewSheet() {
  if (reviewSheet && document.body.contains(reviewSheet)) return reviewSheet;
  const dlg = document.createElement('dialog');
  dlg.className = 'sheet review-sheet';
  dlg.innerHTML = `
    <div class="sheet-head">
      <h2>计划与变更审核</h2>
      <button class="sheet-close" type="button" aria-label="关闭">×</button>
    </div>
    <div class="sheet-body"></div>`;
  document.body.appendChild(dlg);
  dlg.querySelector('.sheet-close').onclick = () => { if (dlg.open) dlg.close(); };
  dlg.addEventListener('close', () => {
    document.body.classList.remove('sheet-open');
    stateQ.detail = null;
  });
  dlg.addEventListener('click', (ev) => { if (ev.target === dlg && dlg.open) dlg.close(); });
  reviewSheet = dlg;
  return dlg;
}

/** 打开二级列表。focus 给了就直接进到那一条。 */
async function openReviewQueue(focus) {
  const dlg = ensureReviewSheet();
  const body = dlg.querySelector('.sheet-body');
  if (!dlg.open) { dlg.showModal(); document.body.classList.add('sheet-open'); }
  if (!stateQ.queue) {
    body.innerHTML = '<div class="small muted">读取中…</div>';
    await loadReviewQueue();
    if (!stateQ.queue) {
      body.innerHTML = `<div class="note-line err">审核队列读取失败，这不代表没有待审的东西。
        <button class="retry" type="button" data-rq-reload>重试</button></div>`;
      const r = body.querySelector('[data-rq-reload]');
      if (r) {
        r.onclick = async () => {
          r.disabled = true;
          await loadReviewQueue();
          if (stateQ.queue) renderReviewList();
          else openReviewQueue();
        };
      }
      return;
    }
  }
  if (focus && focus.kind && focus.id) {
    stateQ.detail = { kind: focus.kind, id: focus.id, mode: focus.mode || 'review' };
    stateQ.focusKind = focus.kind;
    stateQ.focusId = focus.id;
  }
  if (stateQ.detail) await renderReviewDetail(stateQ.detail);
  else renderReviewList();
}

/** 列表视图。页签、页码、滚动位置、焦点都记在 stateQ 里。 */
function renderReviewList() {
  const dlg = ensureReviewSheet();
  const body = dlg.querySelector('.sheet-body');
  const items = reviewQueueItems(stateQ.tab);
  const total = items.length;
  const pages = Math.max(1, Math.ceil(total / stateQ.pageSize));
  if (stateQ.page > pages - 1) stateQ.page = pages - 1;
  if (stateQ.page < 0) stateQ.page = 0;
  const start = stateQ.page * stateQ.pageSize;
  const slice = items.slice(start, start + stateQ.pageSize);
  const counts = {
    mine: reviewQueueItems('mine').length,
    submitted: reviewQueueItems('submitted').length,
    authorize: reviewQueueItems('authorize').length,
  };

  body.innerHTML = `
    <div class="rq-tabs" role="tablist" aria-label="审核队列分类">
      ${REVIEW_TABS.map((t) => `
        <button class="rq-tab ${stateQ.tab === t.key ? 'is-active' : ''}" role="tab" type="button"
          aria-selected="${stateQ.tab === t.key ? 'true' : 'false'}"
          data-rq-tab="${t.key}">${esc(t.label)}<span class="cnt">${counts[t.key]}</span></button>`).join('')}
    </div>
    <!-- 不写「通过不等于自动发布…」这类解释：每行右侧已经写明要你做什么。
         空列表才需要一句话说清为什么空。 -->
    <div class="rq-list">${slice.length ? slice.map(rqItemHtml).join('')
      : `<div class="empty">${stateQ.tab === 'mine'
          ? '没有等你审的东西'
          : (stateQ.tab === 'authorize'
            ? '没有等你确认的计划'
            : '你没有在等别人看的计划或变更')}</div>`}</div>
    ${pages > 1 ? `
      <div class="rq-pager">
        <button class="btn-mini" type="button" data-rq-page="-1" ${stateQ.page <= 0 ? 'disabled' : ''}>上一页</button>
        <span class="meta">第 ${stateQ.page + 1} / ${pages} 页 · 共 ${total} 项</span>
        <button class="btn-mini" type="button" data-rq-page="1" ${stateQ.page >= pages - 1 ? 'disabled' : ''}>下一页</button>
      </div>` : (total ? `<div class="rq-pager meta">共 ${total} 项</div>` : '')}`;

  body.querySelectorAll('[data-rq-tab]').forEach((b) => {
    b.onclick = () => {
      stateQ.tab = b.dataset.rqTab;
      stateQ.page = 0;
      stateQ.listScroll = 0;
      renderReviewList();
    };
  });
  body.querySelectorAll('[data-rq-page]').forEach((b) => {
    b.onclick = () => {
      stateQ.page = Math.max(0, Math.min(pages - 1, stateQ.page + Number(b.dataset.rqPage)));
      stateQ.listScroll = 0;
      renderReviewList();
    };
  });
  body.querySelectorAll('[data-rq-open]').forEach((b) => {
    b.onclick = () => {
      stateQ.focusKind = b.dataset.rqKind;
      stateQ.focusId = b.dataset.rqOpen;
      stateQ.listScroll = body.scrollTop;
      stateQ.detail = { kind: b.dataset.rqKind, id: b.dataset.rqOpen, mode: b.dataset.rqMode || 'review' };
      renderReviewDetail(stateQ.detail);
    };
  });

  // 回到列表：滚动位置与焦点都还原到刚才那一行。
  body.scrollTop = stateQ.listScroll;
  if (stateQ.focusId) {
    const rows = Array.from(body.querySelectorAll('[data-rq-open]'));
    const el = rows.find((x) => x.dataset.rqOpen === stateQ.focusId
      && x.dataset.rqKind === stateQ.focusKind);
    if (el) el.focus();
  }
}

/** 详情视图：在**当前可见的面板里**显示加载、正文或错误重试。 */
async function renderReviewDetail(detail) {
  const dlg = ensureReviewSheet();
  const body = dlg.querySelector('.sheet-body');
  body.innerHTML = `
    <div class="rq-detail-bar">
      <button class="btn-mini" type="button" data-rq-back>${icon('back', 'ico')} 返回列表</button>
      <span class="meta">${detail.kind === 'project_draft' ? '计划草案' : '要求变更'}</span>
    </div>
    <div id="rq-detail-body"><div class="small muted">读取中…</div></div>`;
  const back = body.querySelector('[data-rq-back]');
  if (back) {
    back.onclick = () => {
      stateQ.detail = null;
      renderReviewList();
    };
  }
  const panel = body.querySelector('#rq-detail-body');
  if (!panel) return;
  const fail = (e) => {
    const msg = (e && e.message) || '连接失败';
    panel.innerHTML = `<div class="note-line err">读取失败：${esc2(msg)}
      <button class="retry" type="button" data-rq-retry>重试</button></div>`;
    const r = panel.querySelector('[data-rq-retry]');
    if (r) r.onclick = () => renderReviewDetail(detail);
  };
  try {
    if (detail.kind === 'project_draft') {
      // publish：已独立审核通过 + 两道门禁已走完，只差授权方按发布。
      // 原来没有这一支，「待发布」点进来会落到下面的审核表单——
      // 老板对着自己的草案选「通过/退回」，提交还会被服务端拒（不能自审）。
      if (detail.mode === 'track' || detail.mode === 'authorize'
          || detail.mode === 'publish') {
        // 我起草的（track）：老板在这里往下走——指定审核人、确认分工、发布。
        // 我是授权方（authorize）：**同一块面板**——授权方也要在这儿补两道门。
        // 原来只有 track 走这块面板，授权方从「等我授权」点进来只能看到审核表单，
        // 门禁没有入口（授权方与起草人不是同一人时尤其明显）。
        const d = await api(`/v1/drafts/${encodeURIComponent(detail.id)}`);
        // 审核人下拉要员工名单；只有网页管理员读得到，读不到就只显示当前审核人。
        let empList = state.employees || [];
        if (!empList.length) {
          try {
            const ed = await api('/v1/employees');
            empList = ed.employees || [];
            state.employees = empList;
          } catch { empList = []; }
        }
        const isAuth = detail.mode === 'authorize';
        const isPublish = detail.mode === 'publish';
        panel.innerHTML = `
          <div class="banner info" style="margin-top:8px">
            ${isPublish
              ? `已审待发布 ｜ 第 ${esc2(d.version)} 版 ｜ ${esc2(reviewStatusText(d.status))}
                 ｜ 独立审核已通过、两道门禁已齐，确认内容无误就按「发布这份计划」`
              : (isAuth
                ? `这份草案等你授权 ｜ 第 ${esc2(d.version)} 版 ｜ ${esc2(reviewStatusText(d.status))}
                   ｜ 起草人 ${esc2(actorLabel(d.drafted_by || d.owner_actor_id))}`
                : `你起草的计划草案 ｜ 第 ${esc2(d.version)} 版 ｜ ${esc2(reviewStatusText(d.status))}
                   ${d.reviewer_actor_id ? `｜ 等 ${esc2(actorLabel(d.reviewer_actor_id))} 审` : '｜ 未指定审核人'}`)}
          </div>
          <div class="meta" style="margin-top:6px">
            起草人：${esc2(actorLabel(d.drafted_by || d.owner_actor_id))}
            ｜ 授权方：${esc2(actorLabel(d.authorizer_actor_id || d.owner_actor_id))}
            <span class="meta">（分工只由授权方确认；改稿后要重新确认）</span>
          </div>
          ${d.status === 'voided' ? `
            <div class="note-line" style="margin-top:var(--sp-2)">
              <b>已作废</b>（${esc2(d.void_reason || '未填写原因')}）——
              这份草案不再进入发布流程。正文与审核历史仍然保留。
            </div>` : ''}
          ${renderTaskPlanOverview(d.task_plan)}
          ${renderDraftContent(d.payload)}
          ${renderDraftOwnerActions(d, empList)}
          ${d.status === 'draft' && !isAuth ? `
            <div class="row" style="margin-top:var(--sp-3)">
              <button class="btn-mini" type="button" id="void-draft-btn"
                data-void-id="${esc2(d.draft_id)}" data-void-ver="${esc2(d.version)}">作废草案</button>
              <span class="meta">作废后这份草案不再进入发布流程。</span>
            </div>` : ''}
          <details class="techbox">
            <summary>技术信息（追溯用）</summary>
            <div class="kv"><span>草案编号</span><b><code>${esc2(d.draft_id)}</code></b></div>
            <div class="kv"><span>内容哈希</span><b><code>${esc2(d.content_hash || '')}</code></b></div>
          </details>`;
        wireDraftOwnerActions(panel, d);
        wireVoidDraft(panel);
        return;
      }
      const d = await api(`/v1/drafts/${encodeURIComponent(detail.id)}/reviews`);
      const cur = d.current || {};
      panel.innerHTML = `
        <div class="banner info" style="margin-top:8px">
          第 ${esc2(cur.version)} 版 ｜ 要你审的人：${esc2(actorLabel(cur.reviewer_actor_id, '未指定'))}
        </div>
        ${renderTaskPlanOverview(cur.task_plan)}
        ${renderDraftContent(cur.payload)}
        <details class="techbox">
          <summary>技术信息（追溯用）</summary>
          <div class="kv"><span>内容哈希</span><b><code>${esc2(cur.content_hash || '')}</code></b></div>
          <div class="kv"><span>对象编号</span><b><code>${esc2(detail.id)}</code></b></div>
          <div class="kv"><span>审核历史</span><b>${(d.reviews || []).length} 条</b></div>
        </details>
        ${renderReviewForm(detail.kind, detail.id, cur.version, cur.content_hash, cur.task_plan)}
        ${renderReceiptLookup()}`;
      wireReviewForm(panel, detail.kind, detail.id, cur.version, cur.content_hash, cur.task_plan);
      wireReceiptLookup(panel);
      return;
    }
    if (detail.mode === 'track') {
      const c = await api(`/v1/changes/${encodeURIComponent(detail.id)}`);
      panel.innerHTML = `
        <div class="banner info" style="margin-top:8px">
          你起草的要求变更 ｜ 第 ${esc2(c.version)} 版 ｜ ${esc2(reviewStatusText(c.status))}
          ${c.reviewer_actor_id ? `｜ 等 ${esc2(actorLabel(c.reviewer_actor_id, null, c.reviewer_name))} 审` : '｜ 未指定审核人'}
        </div>
        <div class="meta">理由：${esc2(c.reason || '未填写')}</div>
        ${c.status === 'voided' ? `
          <div class="note-line" style="margin-top:var(--sp-2)">
            <b>已作废</b>（${esc2(c.void_reason || '未填写原因')}）——
            这份变更不再进入待审。原内容与审核历史仍然保留。
          </div>` : ''}
        ${(c.items || []).map((it) => renderChangeItem(it)).join('')}
        ${renderTaskPlanOverview(c.task_plan)}
        ${renderNewTasksBlock(c)}
        ${renderChangeMajorBlock(c, detail)}
        ${c.status === 'draft' ? `
          <div class="row" style="margin-top:var(--sp-3)">
            <button class="btn-mini" type="button" id="void-change-btn"
              data-void-id="${esc2(c.change_id)}" data-void-ver="${esc2(c.version)}">作废变更</button>
            <span class="meta">作废后这份变更不再进入待审。</span>
          </div>` : ''}
        <details class="techbox">
          <summary>技术信息（追溯用）</summary>
          <div class="kv"><span>变更编号</span><b><code>${esc2(c.change_id)}</code></b></div>
          <div class="kv"><span>内容哈希</span><b><code>${esc2(c.content_hash || '')}</code></b></div>
        </details>`;
      wireVoidChange(panel);
      wireChangeMajorBlock(panel, c, detail);
      return;
    }
    const c = await api(`/v1/changes/${encodeURIComponent(detail.id)}`);
    panel.innerHTML = `
      <div class="banner info" style="margin-top:8px">
        第 ${esc2(c.version)} 版 ｜ ${esc2(reviewStatusText(c.status))}
        ｜ 要你审的人：${esc2(actorLabel(c.reviewer_actor_id, '未指定'))}
        ${c.reason ? `｜ 提这个变更的理由：${esc2(c.reason)}` : ''}
      </div>
      ${(c.items || []).map((it) => renderChangeItem(it)).join('')}
      ${renderTaskPlanOverview(c.task_plan)}
      ${renderNewTasksBlock(c)}
      ${renderChangeMajorBlock(c, detail)}
      ${renderReviewForm(detail.kind, detail.id, c.version, c.content_hash, c.task_plan)}
      ${renderReceiptLookup()}`;
    wireReviewForm(panel, detail.kind, detail.id, c.version, c.content_hash, c.task_plan);
    wireReceiptLookup(panel);
    wireChangeMajorBlock(panel, c, detail);
  } catch (e) {
    fail(e);
  }
}

/** 变更详情里的「新增任务」块：修改 N 项、新增 M 项 + 新增任务的目标/输入/验收/分工。
 *
 * 只做**阅读展示**——新增任务由 AI/MCP 起草（合同 §10.17.1 不加站内长文编辑器）。
 */
function renderNewTasksBlock(c) {
  const items = c.items || [];
  const nt = c.new_tasks || [];
  if (!items.length && !nt.length) return '';
  return `
    <div class="note-line" style="margin-top:var(--sp-2)">
      修改 <b>${items.length}</b> 项，新增 <b>${nt.length}</b> 项
    </div>
    ${nt.map((t) => `
      <div class="card" style="margin-top:var(--sp-2)">
        <div class="body">
          <b>新增任务：${esc2(t.title || '（未命名）')}</b>
          <div class="meta">目标：${esc2(t.objective || '未填写')}</div>
          <div class="meta">输入：${esc2((t.inputs || []).join('、') || '未填写')}</div>
          <div class="meta">验收：${esc2((t.acceptance || []).join('、') || '未填写')}</div>
          <div class="meta">执行：${esc2(actorLabel(t.responsible_actor_id, '未指定'))}｜审核：${esc2(actorLabel(t.reviewer_actor_id, '未指定'))}</div>
          ${(t.gaps || []).length ? `<div class="note-line err" style="margin-top:var(--sp-2)">还缺：${esc2(t.gaps.join('；'))}</div>` : ''}
        </div>
      </div>`).join('')}`;
}

/** §28 重大变更在网页上的**必要动作**：老板重新授权 + 应用。
 *
 * 原来网页只能「看」变更详情和投独立审核票，重授权与应用只有 HTTP/MCP 接口
 * —— 老板在网页上根本没有可点的入口。这里补的是同一批既有接口的动作，
 * 不新增服务端契约、不建第二套规则；权限仍由服务端判定（非法身份点了会明确 403）。
 * `major_dimensions` / `major_reauthorization` 来自 get_project_change，
 * 与 apply／reauthorize 的服务端判定同源（changes.major_dimensions_of）。
 */
function renderChangeMajorBlock(c, detail) {
  const dims = c.major_dimensions || [];
  const ra = c.major_reauthorization || {};
  const valid = !!ra.valid_for_current_version;
  const draft = c.status === 'draft';
  const applyBtn = draft ? `
            <button class="btn-mini" type="button" id="chg-apply"
              data-change-id="${esc2(c.change_id)}">应用这份变更</button>` : '';
  if (!dims.length) {
    // 边界内普通变更：不加老板门，但「独审通过 → 应用」在网页上必须真的能点到
    // （总控 #6887892018 A：不能只测预览，要实际创建任务）。
    // 旧实现非重大时整块不渲染，apply 只有接口、网页没有入口。
    return `
    <div class="card" style="margin-top:var(--sp-3)">
      <div class="body">
        <b>普通变更 · 独立审核通过后可应用</b>
        <div class="meta">这份变更没有改变已授权的目标／人员分工／资源／日期边界，
          不需要老板重新授权；应用仍要求当前版本的独立审核通过。</div>
        ${draft ? `<div class="row" style="margin-top:var(--sp-2)">${applyBtn}</div>` : ''}
      </div>
    </div>`;
  }
  return `
    <div class="card" style="margin-top:var(--sp-3)">
      <div class="body">
        <b>这是重大变更 · 还要老板重新授权</b>
        <div class="meta">改变的已授权维度：${esc2((c.major_dimension_labels || dims).join('、'))}</div>
        <div class="meta">重授权状态：${valid
          ? `已对当前版本重新授权（第 ${esc2(ra.version)} 版，由 ${esc2(actorLabel(ra.by))}）`
          : '还没对当前版本重新授权 —— 独立审核通过不能代替这一步'}</div>
        ${c.status === 'draft' ? `
          <div class="row" style="margin-top:var(--sp-2)">
            <button class="btn-mini" type="button" id="chg-reauthorize"
              data-change-id="${esc2(c.change_id)}"${valid ? ' disabled' : ''}>老板重新授权重大变更</button>
            <button class="btn-mini" type="button" id="chg-apply"
              data-change-id="${esc2(c.change_id)}">应用这份变更</button>
          </div>` : ''}
        <div class="meta">重新授权只有项目授权方（老板）或本公司管理员能做；应用还要
          当前版本的独立审核通过。两件事互相独立、缺一不可，服务端是最终闸门。</div>
      </div>
    </div>`;
}

function wireChangeMajorBlock(panel, c, detail) {
  const refresh = async () => renderReviewDetail(detail);
  const az = panel.querySelector('#chg-reauthorize');
  if (az) az.onclick = async () => {
    az.disabled = true;
    try {
      await apiSend('POST', `/v1/changes/${encodeURIComponent(c.change_id)}/reauthorize`,
        null, `expected_version=${Number(c.version)}`);
      banner('已对当前版本重新授权重大变更。', 'ok');
      await refresh();
    } catch (e) {
      az.disabled = false;
      banner(e.message || '重新授权失败', 'err');
    }
  };
  const ap = panel.querySelector('#chg-apply');
  if (ap) ap.onclick = async () => {
    ap.disabled = true;
    try {
      await apiSend('POST', `/v1/changes/${encodeURIComponent(c.change_id)}/apply`, {
        expected_version: Number(c.version),
        idempotency_key: `apply-${c.change_id}-${c.version}-${Date.now()}`,
      });
      banner('变更已应用。', 'ok');
      await refresh();
    } catch (e) {
      ap.disabled = false;
      banner(e.message || '应用失败', 'err');
    }
  };
}

/** 草案所有者往下走的三步：指定审核人 → 确认分工 → 发布。
 *
 * 只加这一处入口，不新增页面、不改后端契约：
 * - 指定/改派审核人：POST /v1/drafts/{id}/reviewer（JSON body）
 * - 确认分工：POST /v1/drafts/{id}/confirm-assignment（expected_version 走 query）
 * - 发布：POST /v1/drafts/{id}/publish（idempotency_key 走 query）
 *
 * **网页只是可选路径**（2026-10-31 流程纠偏）：负责人与总控 AI 在对话里谈定并明确同意后，
 * AI 可以用负责人绑定的工具连接调同一批接口推进，**不必再回到网页点一遍**。
 * 所以这里不写「必须你本人点」——写成那样会让人以为只有网页这一条路。
 *
 * 能不能发由服务端判定；缺项直接用服务端给的 publish_gaps 显示，
 * **不在前端另造一套规则**，服务端返回的中文错误原样显示。
 */
function renderDraftOwnerActions(d, empList) {
  const me = (state.identity || {}).actor_id;
  // 两份硬门禁的授权方是**授权方（authorizer）**，可能不等于起草人（owner）。
  // 所以面板对「所有者 或 授权方」都可见；两者都不是的人看不到操作区。
  const authId = d.authorizer_actor_id || d.owner_actor_id;
  if (me && d.owner_actor_id && me !== d.owner_actor_id && me !== authId) return '';
  if (d.status !== 'draft') return '';
  const gaps = d.publish_gaps || [];
  const ac = d.assignment_confirmation || {};
  const az = d.authorization_state || {};
  const confirmedNow = ac.confirmed_version != null
      && Number(ac.confirmed_version) === Number(d.version);
  // 立项授权（硬门禁一）：必须针对**当前版本**做过授权；改稿会让旧授权失效。
  const authConfirmed = !!az.authorized_by
      && Number(az.authorized_version) === Number(d.version);
  const needConfirm = d.assignment_needs_confirmation === true && !confirmedNow;
  const needAuthorize = !authConfirmed;
  // 立项授权只能由本计划的授权方（或管理员）来做；其他人看到按钮但不可用。
  const isAuthorizer = me === authId;
  const opts = (empList || [])
      .filter((e) => e.active !== false && e.actor_id !== d.owner_actor_id)
      .map((e) => `<option value="${esc2(e.actor_id)}"${e.actor_id === d.reviewer_actor_id ? ' selected' : ''}>${esc2(e.name || e.actor_id)}（${e.kind === 'agent' ? 'AI' : '真人'}）</option>`)
      .join('');
  // 两道门任一未过都禁止发布；独立审核（reviewer accept）不能替代其中任何一道。
  const blocked = gaps.length || needConfirm || needAuthorize;
  // assignment_notes 服务端已经把「分工：」写在句首了，这里不要再加一遍；
  // 里面的 actor_id 换成人名，人才看得懂谁负责哪条。
  const notes = (d.assignment_notes || []).join('；')
      .replace(/(actor-[0-9a-f]+)/g, (m) => actorLabel(m))
      || '没点名执行人，不需要确认分工';
  // 立项授权状态文案：区分「未授权 / 已授权但针对旧版本（改稿后过期）/ 已授权当前版」。
  // 名字取不到时用**完整编号**：actorLabel 的兜底是「后 6 位」，
  // "actor-authorizer" → "orizer"，读起来像坏掉（授权方本人不是网页管理员，
  // 读不到员工名单，只能这样兜底）。
  const nameOf = (id) => {
    if (!id) return '未指定';
    const e = (state.employees || []).find((x) => x.actor_id === id);
    return e && e.name ? e.name : String(id);
  };
  const azText = az.authorized_by
      ? (authConfirmed
          ? `已立项授权（第 ${esc2(d.version)} 版，由 ${esc2(nameOf(az.authorized_by))}）`
          : `立项授权过期（授权的是第 ${esc2(az.authorized_version)} 版，草案已是第 ${esc2(d.version)} 版，需重新授权）`)
      : '尚未立项授权（发布前必须老板立项授权）';
  const azLabel = az.authorized_by ? '重新授权立项' : '立项授权';

  // ── 2026-11-27 改：分阶段 + 突出此刻可用动作 ──
  // 原来四个动作并排一列，老板分不清「现在该点哪个」。
  // 现在按四步走，每步写清自己的状态，只有当前该做的那步是亮的。
  //
  // 「当前版本独立审核」这一维原来前端完全没呈现 —— publish 只看
  // gaps/needConfirm/needAuthorize，不看审核状态。所以会出现
  // 「还在等审核，却显示可以发布」。
  //
  // **服务端算好的当前版本审核状态**（2026-11-27 服务端新增字段）。
  //
  // 为什么不在前端算：网页的预览接口（service.preview_draft）不返回 reviews 数组，
  // 前端拿不到「审过没有」这个事实，只能猜 → 就会出现
  // 「还在等审核，却显示可以发布」。
  //
  // 服务端那边的判据跟 assert_draft_approved 完全一致
  // （当前版本 + 当前 hash + 当前指定审核人，有一条 accept 才算通过），
  // 所以**界面上显示的和真能发布的是同一件事**，不是两套规则。
  const reviewState = d.plan_review_state || {};
  const reviewApproved = reviewState.approved === true;
  const reviewRejected = reviewState.rejected === true;
  const reviewPending = !!d.reviewer_actor_id && !reviewApproved && !reviewRejected;

  // 每一步：{ key, 标题, 状态, 状态色, 按钮, 提示 }
  const steps = [];

  steps.push({
    key: 'reviewer',
    title: '1. 定审核人',
    state: d.reviewer_actor_id ? `已指定：${actorLabel(d.reviewer_actor_id)}` : '还没指定（谁都没法审它）',
    tone: d.reviewer_actor_id ? 'ok' : 'wait',
    buttons: (opts ? `<label class="field"><span>指定/改派审核人</span><select id="dr-reviewer">${opts}</select></label>
          <button class="btn-mini" type="button" id="dr-set-reviewer" data-draft-id="${esc2(d.draft_id)}" data-ver="${esc2(d.version)}">设定审核人</button>` : ''),
    hint: d.reviewer_actor_id ? '要换人直接改，改完版本会 +1，下面几步要重做。' : '先指定一个审核人，他才能独立审这份计划。',
  });

  steps.push({
    key: 'review',
    title: '2. 独立审核',
    state: !d.reviewer_actor_id
      ? '没审核人，这一步还没开始'
      : (reviewApproved
          ? `已通过（第 ${esc2(d.version)} 版）`
          : (reviewRejected
              ? `被退回（第 ${esc2(d.version)} 版）—— 要改完再交`
              : `等 ${actorLabel(d.reviewer_actor_id)} 审当前第 ${esc2(d.version)} 版`)),
    tone: reviewApproved ? 'ok' : 'wait',
    buttons: '',
    hint: reviewApproved
      ? '独立审核已通过。'
      : '这一步由审核人做。审核通过不能代替下面两道授权。',
  });

  steps.push({
    key: 'auth',
    title: '3. 授权方两道门（立项授权 + 分工确认）',
    state: `分工确认：${confirmedNow ? '已确认（第 ' + esc2(d.version) + ' 版）' : (needConfirm ? '还没确认' : '不需要确认')}　|　${azText}`,
    tone: (needConfirm || needAuthorize) ? 'wait' : 'ok',
    buttons: `<button class="btn-mini" type="button" id="dr-authorize" data-draft-id="${esc2(d.draft_id)}" data-ver="${esc2(d.version)}"${isAuthorizer ? '' : ' disabled'}>${azLabel}</button>
          <button class="btn-mini" type="button" id="dr-confirm-assignment" data-draft-id="${esc2(d.draft_id)}" data-ver="${esc2(d.version)}"${needConfirm ? '' : ' disabled'}>确认分工</button>`,
    hint: isAuthorizer
      ? '这两道门互相独立，缺一不可。改稿后两道授权都会失效，要重做。'
      : '这两道门只有这份计划的授权方能做。',
  });

  // 发布禁用理由：**逐条说清**，不只靠 disabled 让人猜。
  const publishBlockers = [];
  if (reviewRejected) publishBlockers.push('当前版本被审核人退回了，要改完重新交');
  else if (reviewPending) publishBlockers.push('当前版本还没独立审核通过');
  if (gaps.length) publishBlockers.push(...gaps);
  if (needConfirm) publishBlockers.push('分工还没确认');
  if (needAuthorize) publishBlockers.push('立项授权还没做（或已过期，要重做）');
  const canPublish = publishBlockers.length === 0;
  // 服务端的 gaps 是最终闸门；前端只是把它说清楚。
  const publishDisabled = blocked || reviewPending;

  steps.push({
    key: 'publish',
    title: '4. 发布',
    state: canPublish ? '现在可以发布' : '还不能发布',
    tone: canPublish ? 'ok' : 'wait',
    buttons: `<button class="btn-mini" type="button" id="dr-publish" data-draft-id="${esc2(d.draft_id)}"${publishDisabled ? ' disabled' : ''}>发布这份计划</button>`,
    hint: canPublish
      ? '发布成功后这里会给出项目入口。'
      : '还需要：' + publishBlockers.join('；'),
  });

  const stepHtml = steps.map((st) => `
      <div class="dr-step dr-step-${st.tone}">
        <div class="dr-step-head"><span class="dr-step-title">${esc2(st.title)}</span><span class="dr-step-state">${esc2(st.state)}</span></div>
        ${st.buttons ? `<div class="row dr-step-btns">${st.buttons}</div>` : ''}
        <div class="meta dr-step-hint">${esc2(st.hint)}</div>
      </div>`).join('');

  return `
    <div class="card dr-owner-card" style="margin-top:var(--sp-3)">
      <div class="body">
        <b>你起草/被授权立项计划 · 往下走</b>
        <div class="meta">${esc2(notes)}</div>
        <div class="dr-steps">${stepHtml}</div>
        <!-- 行内反馈区：弹窗叠在全局提示条上时，全局 banner 看不见。
             所以每个动作的结果必须显示在这里。（2026-11-27 加） -->
        <div class="dr-feedback" id="dr-feedback" role="status" aria-live="polite"></div>
        <div class="meta">立项授权与分工确认是<b>两道互相独立的硬门禁</b>，都由<b>这份计划的授权方</b>来做（默认是你）。
          两者都过了才能发布；独立审核（reviewer accept）不能替代其中任何一道。
          改稿之后两道授权都会失效，要重新做。你可以在这里点，<b>也可以在自己和总控 AI 的对话里谈定后，
          让它用你绑定的工具连接代为推进</b>——两种做法都行，但都要求你<b>真的同意过</b>。</div>
      </div>
    </div>`;
}

/** 三个编排动作的点击处理。每个动作成功后重新读回这一条草案，让状态跟着服务端走。 */
function wireDraftOwnerActions(panel, d) {
  const id = d.draft_id;
  const ver = Number(d.version);
  const refresh = async () => {
    await loadReviewQueue();
    if (stateQ.detail) renderReviewDetail(stateQ.detail);
    else renderReviewList();
  };

  // 行内反馈（2026-11-27 加）：弹窗叠在全局 banner 上时 banner 看不见。
  // 结果必须写在面板里，老板点了按钮当场就知道成没成、成了下一步是什么。
  const fb = panel.querySelector('#dr-feedback');
  const say = (msg, kind) => {
    if (fb) {
      fb.textContent = msg;
      fb.className = 'dr-feedback' + (kind ? ' is-' + kind : '');
    }
    banner(msg, kind || 'info');
  };

  const setBtn = panel.querySelector('#dr-set-reviewer');
  if (setBtn) setBtn.onclick = async () => {
    const sel = panel.querySelector('#dr-reviewer');
    const reviewer = sel ? sel.value : '';
    if (!reviewer) { say('先选一个审核人', 'err'); return; }
    const scope = `dr-reviewer-${id}`;
    try {
      await apiSend('POST', `/v1/drafts/${encodeURIComponent(id)}/reviewer`, {
        reviewer_actor_id: reviewer,
        expected_version: ver,
        idempotency_key: currentKey(scope, `dr-reviewer:${id}`),
      });
      forgetKey(scope);
      say('审核人已设定。换人或改稿之后，分工确认要重新做一次。', 'ok');
      await refresh();
    } catch (e) { say(e.message || '设定审核人失败', 'err'); }
  };

  const cfBtn = panel.querySelector('#dr-confirm-assignment');
  if (cfBtn) cfBtn.onclick = async () => {
    try {
      await apiSend('POST', `/v1/drafts/${encodeURIComponent(id)}/confirm-assignment`,
        null, `expected_version=${ver}`);
      say('分工已确认。可以发布这份计划。', 'ok');
      await refresh();
    } catch (e) { say(e.message || '确认分工失败', 'err'); }
  };

  const azBtn = panel.querySelector('#dr-authorize');
  if (azBtn) azBtn.onclick = async () => {
    try {
      await apiSend('POST', `/v1/drafts/${encodeURIComponent(id)}/authorize`,
        null, `expected_version=${ver}`);
      say('立项已授权。可以接着确认分工并发布。', 'ok');
      await refresh();
    } catch (e) { say(e.message || '立项授权失败', 'err'); }
  };

  const pubBtn = panel.querySelector('#dr-publish');
  if (pubBtn) pubBtn.onclick = async () => {
    const scope = `dr-publish-${id}`;
    try {
      await apiSend('POST', `/v1/drafts/${encodeURIComponent(id)}/publish`,
        null, `idempotency_key=${encodeURIComponent(currentKey(scope, `dr-publish:${id}`))}`);
      forgetKey(scope);
      say('计划已发布：项目、里程碑和任务都已建好。', 'ok');
      await refresh();
    } catch (e) { say(e.message || '发布失败', 'err'); }
  };
}

/** 作废计划草案：原因必填；作废后重新读回这一条并刷新队列。 */
function wireVoidDraft(panel) {
  const b = panel.querySelector('#void-draft-btn');
  if (!b) return;
  b.onclick = async () => {
    const reason = await askReason(
      '作废计划草案',
      '作废后这份草案不再进入发布流程。'
      + '正文、旧版本与审核记录都会保留。',
      '作废原因（必填）',
      '例如：计划已改由新草案承接');
    if (!reason) return;
    const r = await postAction(`/v1/drafts/${encodeURIComponent(b.dataset.voidId)}/void`,
      { reason, expected_version: Number(b.dataset.voidVer) }, '草案已作废。');
    if (!r) return;
    await loadReviewQueue();
    if (stateQ.detail) renderReviewDetail(stateQ.detail);
    else renderReviewList();
  };
}

/** 作废要求变更草案：原因必填；作废后重新读回这一条并刷新队列。 */
function wireVoidChange(panel) {
  const b = panel.querySelector('#void-change-btn');
  if (!b) return;
  b.onclick = async () => {
    const reason = await askReason(
      '作废要求变更',
      '作废后这份变更不再进入待审。'
      + '原内容与审核历史都会保留。',
      '作废原因（必填）',
      '例如：条件已经变了，不再需要这次变更');
    if (!reason) return;
    const r = await postAction(`/v1/changes/${encodeURIComponent(b.dataset.voidId)}/void`,
      { reason, expected_version: Number(b.dataset.voidVer) }, '变更已作废。');
    if (!r) return;
    await loadReviewQueue();
    if (stateQ.detail) renderReviewDetail(stateQ.detail);
    else renderReviewList();
  };
}

/** 「我的」页里那块的入口：一个摘要 + 打开二级列表。 */
function renderReviewQueue(box) {
  const q = stateQ.queue;
  if (!q) {
    // 初始密码状态下服务端不放行读待审队列（403），那不是「读取失败」，
    // 而是「还没到能看的时候」——别把正常状态说成故障。
    if (state.me?.must_change_password) {
      box.innerHTML = '<div class="small muted">改完初始密码后，这里会显示指定你审核的计划与变更。</div>';
      return;
    }
    box.innerHTML = `<div class="note-line err">审核队列读取失败
      <button class="retry" type="button" data-rq-reload>重试</button></div>`;
    const r = box.querySelector('[data-rq-reload]');
    if (r) {
      r.onclick = async () => {
        r.disabled = true;
        await loadReviewQueue();
        renderReviewQueue(box);
      };
    }
    return;
  }
  const mine = reviewQueueItems('mine').length;
  const submitted = reviewQueueItems('submitted').length;
  const authorize = reviewQueueItems('authorize').length;
  if (!mine && !submitted && !authorize) {
    box.innerHTML = '<div class="meta">没有指定你审核的计划或变更，也没有等待他人审核的事项。</div>';
    return;
  }
  box.innerHTML = `
    <div class="rq-summary">
      <div class="rq-sum-row"><span class="rq-sum-k">待我审核</span><span class="rq-sum-v">${mine} 项</span></div>
      <div class="rq-sum-row"><span class="rq-sum-k">我提交的</span><span class="rq-sum-v">${submitted} 项</span></div>
      <div class="rq-sum-row"><span class="rq-sum-k">等我授权</span><span class="rq-sum-v">${authorize} 项</span></div>
    </div>
    <div class="emp-sec-act">
      <button class="btn-primary" type="button" data-rq-open-list>打开审核队列</button>
    </div>
    <div class="meta" style="margin-top:8px">队列里分「待我审核」「我提交的」「等我授权」三栏，按实际条数分页。</div>`;
  const btn = box.querySelector('[data-rq-open-list]');
  if (btn) btn.onclick = () => openReviewQueue();
}


/** 逐任务实际前置 / 顺序 / 受影响项 / 输入准备度（2026-12-25，与服务端 task_plan 同源）。 */
function renderTaskPlanOverview(tp) {
  if (!tp || !(tp.tasks || []).length) return '';
  const cards = (tp.tasks || []).map((t) => {
    const deps = (t.depends_on || []).length ? t.depends_on.map(esc2).join('、') : '空（可最早开工，不等于别人必须先做）';
    const unlocks = (t.unlocks || []).length ? t.unlocks.map(esc2).join('、') : '—';
    const ins = (t.inputs || []).map((it) => {
      if (it.type === 'capability') {
        return '<li>能力 ' + esc2(it.stable_key || '') + (it.required ? '｜必需' : '｜可选') + '｜' + esc2(it.readiness || '') + (it.version ? '｜v' + esc2(it.version) : '') + '</li>';
      }
      if (it.type === 'resource') {
        return '<li>资料 ' + esc2(it.source || '') + '｜' + (it.required ? '必需' : '可选') + '｜' + esc2(it.readiness || '') + (it.missing_fields && it.missing_fields.length ? '｜缺：' + esc2(it.missing_fields.join('、')) : '') + '</li>';
      }
      return '<li>' + esc2(it.summary || it.type || '') + '｜' + esc2(it.readiness || '') + '</li>';
    }).join('');
    const flags = (t.flags || []).map((f) => '<div class="meta" style="color:var(--orange)">' + esc2(f.message || '') + '</div>').join('');
    return '<div class="note-line"><b>' + esc2(t.title || t.client_ref || '') + '</b> <span class="meta">顺序 ' + (t.position === null ? '未写' : esc2(t.position)) + '</span>' +
      '<div class="meta">实际前置：' + deps + '；会解锁：' + unlocks + '</div>' +
      (ins ? '<ul class="list">' + ins + '</ul>' : '') + flags + '</div>';
  }).join('');
  return '<div class="card preview-card"><div class="small muted">逐任务前置与输入核对（给评审）</div>' + cards + '</div>';
}

/** 计划预览：按 项目 → 里程碑 → 任务 展开，人能读懂，不给 JSON。 */
function renderDraftContent(payload) {
  if (!payload || !payload.project_name) {
    return '<div class="empty">这份草案暂时没有内容</div>';
  }
  const ms = payload.milestones || [];
  return `
    <div class="card preview-card">
      <div class="row">
        <div>
          <div class="small muted">这份计划要做的是</div>
          <h2 style="margin:2px 0 0">${esc2(payload.project_name)}</h2>
        </div>
        <span class="tag in_progress">${ms.length} 个里程碑</span>
      </div>
      ${ms.map((m) => `
        <div class="ms open">
          <div class="t" style="font-weight:600">${esc2(m.name || '未命名里程碑')}</div>
          <ul class="list" style="margin-top:6px">
            ${(m.tasks || []).map((t) => `
              <li>
                <div class="t">${esc2(t.title || '未命名任务')}</div>
                ${fieldLines('要求', t.requirements)}
                ${fieldLines('验收', t.acceptance)}
                ${t.objective ? `<div class="meta">要达成：${esc2(t.objective)}</div>` : ''}
                ${(t.checklist || []).length ? `<div class="meta">步骤：${(t.checklist || []).map(ckText).join(' → ')}</div>` : ''}
              </li>`).join('')}
          </ul>
        </div>`).join('')}
    </div>`;
}

/** 旧记录里可能存着**非数组**的列表字段正文（早期发布没校过形状）。
 *
 * 那是「**格式异常待核对**」：把原文安全展示出来 + 明确标注，
 * **不当成合格的列表**、**不让整页崩掉**、**不改库也不自动重写已发布合同**。 */
function abnormalList(value, fieldName) {
  const kind = value === null || value === undefined ? '空值'
    : (typeof value === 'string' ? '字符串'
      : (typeof value === 'object' ? '对象' : typeof value));
  const raw = typeof value === 'string' ? value : JSON.stringify(value);
  return `<div class="meta" style="color:var(--orange)">格式异常待核对：${fieldName} 不是数组（存成了${kind}），下面是原文，请人工核对后再判断。</div>
    <div class="body">${esc(raw)}</div>`;
}

/** 只认数组的列表渲染：合法数组走原渲染，空值走原空态，非数组走「格式异常待核对」。 */
function safeList(value, fieldName, renderList, emptyHtml) {
  if (Array.isArray(value)) return value.length ? renderList(value) : emptyHtml;
  if (value === null || value === undefined || value === '') return emptyHtml;
  return abnormalList(value, fieldName);
}

function fieldLines(label, arr) {
  if (!Array.isArray(arr)) {
    // 非数组的旧记录：别默默当成「没有内容」，标出来待核对。
    if (arr === null || arr === undefined || arr === '') return '';
    return abnormalList(arr, label);
  }
  if (!arr.length) return '';
  return `<div class="meta"><span class="tag-label">${esc2(label)}</span>${arr.map(esc2).join('；')}</div>`;
}

/** 变更预览：按字段说「原来是什么 → 要改成什么」，不给两坨 JSON。 */
function renderChangeItem(it) {
  const before = it.before || {};
  const patch = it.patch || {};
  const fields = Object.keys(patch);
  const FIELD_LABEL = {
    title: '标题', objective: '要达成', requirements: '要求', inputs: '输入',
    acceptance: '验收', checklist: '步骤', dependency_task_ids: '前置任务',
    responsible_actor_id: '负责人', reviewer_actor_id: '审核人', workstation_id: '工位',
    context: '背景', constraints: '限制',
  };
  const fmt = (v) => Array.isArray(v)
    ? (v.length ? v.map((x) => (typeof x === 'object' ? (x.body ?? JSON.stringify(x)) : String(x))).join('；') : '（空）')
    : (v == null || v === '' ? '（空）' : String(v));
  return `
    <div class="card preview-card">
      <div class="t" style="font-weight:600">${esc2(it.title || it.task_id)}</div>
      <div class="meta">这条任务的要求现在是第 ${esc2(it.base_requirements_version)} 版</div>
      ${fields.length ? fields.map((f) => `
        <div class="diff-row">
          <div class="diff-k">${esc2(FIELD_LABEL[f] || f)}</div>
          <div class="diff-before">原来：${esc2(fmt(before[f]))}</div>
          <div class="diff-after">要改成：${esc2(fmt(patch[f]))}</div>
        </div>`).join('') : '<div class="meta">这份变更没有具体字段改动</div>'}
    </div>`;
}

/** MCP 实际地址：跟着当前页面走，不写死某台机器。 */
function mcpBase() {
  if (location.origin === 'null' || !location.origin.startsWith('http')) {
    return location.origin + (BASE ? '/cube' : '') + '/mcp';
  }
  return location.origin + (BASE ? '/cube' : '') + '/mcp';
}

/** 一段**可以直接复制给 AI 执行的**接入提示词。
 *
 *  原来这只是一份「字段对照说明」（地址/传输/认证各填什么），
 *  还得用户自己把三样东西拼到客户端里。现在是一段任务：
 *  复制给 AI，AI 就能按自己客户端支持的方式接上去，并**自己核对**接的是谁。
 *
 *  诚实边界：不能保证任何客户端都能无交互一键装上（有的要重启、有的要用户确认），
 *  所以提示词里让 AI 如实说明「需要你做什么」，而不是假称装好了就算接通。
 *  「我的」页和公司初始化向导共用这一份，避免两处说法不一致。 */
function buildInstruction(token, me) {
  const url = mcpBase();
  const who = me.name || me.login_name || me.actor_id;
  return [
    '# 任务：把「计划魔方社区版」接进你，并确认你接的是谁',
    '',
    '请按下面四步做。**只做只读操作，不要替我改任何业务数据。**',
    '',
    '## 第一步：接入',
    `把这个 MCP 服务器接进你现在的客户端（用你支持的方式就行）：`,
    `- 地址：${url}`,
    '- 传输：Streamable HTTP（有些客户端写作 HTTP）',
    `- 认证：请求头 Authorization: Bearer ${token}`,
    '',
    '你自己客户端的字段名、安装方式各不相同，按它的实际做法来。',
    '如果接入需要我确认、需要重启客户端、或需要我手动贴一次配置，',
    '**请直接告诉我具体要做什么**，不要默默跳过，也不要假称已经装好。',
    '',
    '## 第二步：确认你接的是哪个身份（必须做）',
    '接上以后，调用一次 list_my_tasks，再调用一次 list_projects。',
    '然后核对返回的身份是不是下面这个：',
    `- 姓名：${who}`,
    `- 身份编号：${me.actor_id}`,
    `- 类型：${(me.kind || 'human') === 'agent' ? '独立 AI 员工' : '真人'}`,
    '',
    '如果返回的待办/项目不是这个身份的，就是配错了：',
    '**停下来告诉我**，别继续用——用错身份会读到别人的工作。',
    '（待办和项目返回空数组是正常的：这个身份确实可能还没有活。）',
    '',
    '## 第三步：读一次工作指南（必须做）',
    '调用一次 read_work_guide（只读）。',
    '它说明这个产品是什么、员工与工位的区别、你在流程里的位置、',
    '以及遇到阻塞时该问什么、怎么交接。读完再动手，别凭猜测改业务数据。',
    '',
    '## 第四步：把结果说清楚',
    '用你自己的话告诉我三件事：',
    '1. 接入成功没有，如果没成功，卡在哪一步、需要我做什么；',
    '2. 你读到的身份是不是上面这个（姓名 + 身份编号）；',
    '3. 你现在能用哪些只读能力（读自己的待办、读自己的项目、读自己的工位等）。',
    '',
    '## 范围与安全',
    '- 这串凭据属于上面这个身份，你以这个身份干活，**不会新增员工**；',
    '- 这一步只做只读核对，**不要**替我提交成果、审核或改动任何任务；',
    '- 令牌只显示这一次，离开这个页面就查不到了，**别写进代码仓库或聊天记录**；',
    '- 不用了，在「工具连接」里撤销。',
  ].join('\n');
}

// ---------------------------------------------------------------- 使用指南
//
// 指南的已读标记**只存 actor_id 与指南版本**：
// 不存令牌、密码，也一行业务正文都不存。换设备再看一次是可接受的。

function guideKey(actorId, version) { return `cube:guide:${actorId}:${version}`; }

function guideReadState() {
  const actorId = (state.me && state.me.actor_id) || '';
  const version = state.guideVersion || '';
  if (!actorId || !version) return { unread: false, actorId: actorId, version: version };
  let read = false;
  try { read = localStorage.getItem(guideKey(actorId, version)) === '1'; } catch { read = false; }
  return { unread: !read, actorId: actorId, version: version };
}

function markGuideRead() {
  const st = guideReadState();
  if (!st.actorId || !st.version) return;
  try { localStorage.setItem(guideKey(st.actorId, st.version), '1'); } catch { /* 忽略 */ }
}

let guideSheet = null;

function ensureGuideSheet() {
  if (guideSheet && document.body.contains(guideSheet)) return guideSheet;
  const dlg = document.createElement('dialog');
  dlg.className = 'sheet guide-sheet';
  dlg.innerHTML = `
    <div class="sheet-head">
      <h2>使用指南</h2>
      <button class="sheet-close" type="button" aria-label="关闭">×</button>
    </div>
    <div class="sheet-body"></div>`;
  document.body.appendChild(dlg);
  dlg.querySelector('.sheet-close').onclick = () => { if (dlg.open) dlg.close(); };
  dlg.addEventListener('close', () => { document.body.classList.remove('sheet-open'); });
  dlg.addEventListener('click', (ev) => { if (ev.target === dlg && dlg.open) dlg.close(); });
  guideSheet = dlg;
  return dlg;
}

function renderGuideContent(g) {
  const content = String((g && g.content) || '');
  const who = (g && g.audience) === 'ai' ? 'AI 员工' : '人';
  // 指南正文里单独一行 `---` 是「首屏 / 详细」的分界：
  // 首屏只给流程，详细说明折起来。UX05：Markdown 要结构化排版，不再显示裸记号。
  const parts = content.split(/\n---\s*\n/);
  const head = parts[0] || '';
  const rest = parts.slice(1).join('\n---\n');
  return `
    <div class="meta">版本 ${esc((g && g.version) || '')} · 面向${esc(who)}</div>
    ${guideFlowFigure()}
    ${mdRender(head)}
    ${rest.trim()
      ? `<details class="guide-more"><summary>展开详细说明（权限、字段与流程细节）</summary>${mdRender(rest)}</details>`
      : ''}`;
}

/** 指南首屏的**产品流程图示**（规范 §5 flow）。
 *
 * 指南正文是 Markdown 文字，堆叠起来读不下去、看不出全貌。
 * 这里给一张确定的三段图：人 → AI 工具 → 计划魔方社区版，各段做什么一眼看到。
 * 图示不替代正文，正文讲细节、图示讲结构。 */
function guideFlowFigure() {
  const steps = [
    { n: 1, t: '人', d: '在看板上看进展、审核成果、确认知识' },
    { n: 2, t: 'AI 工具', d: '接一条连接，领任务、记进展、交成果' },
    { n: 3, t: '计划魔方社区版', d: '派工、留痕、独立审核、沉淀知识' },
  ];
  return `
    <div class="flow">
      ${steps.map((s) => `
        <div class="flow-step">
          <span class="fs-n">${s.n}</span>
          <span class="fs-t">${esc(s.t)}</span>
          <span class="fs-d">${esc(s.d)}</span>
        </div>`).join('')}
    </div>`;
}

async function openGuideSheet() {
  const dlg = ensureGuideSheet();
  const body = dlg.querySelector('.sheet-body');
  body.innerHTML = '<div class="small muted">读取中…</div>';
  if (!dlg.open) { dlg.showModal(); document.body.classList.add('sheet-open'); }
  try {
    const g = await api('/v1/help/guide');
    if (g && g.version) state.guideVersion = g.version;
    body.innerHTML = renderGuideContent(g);
    markGuideRead();
  } catch (e) {
    body.innerHTML = moduleFail('使用指南读取失败：' + ((e && e.message) || '连接失败'), 'guide');
  }
}

/** 一块连续的面板：地址、类型、认证、怎么验证。不让用户自己拼。
 *  （2026-11-27 删除：这段说明已被 buildInstruction 取代——
 *   签发指令的三处入口都走它，这个函数没人调用了。） */

function renderReviewForm(kind, id, version, hash, taskPlan) {
  // 版本与哈希由服务端返回，直接带进表单，不让页面自己算
  const need = (taskPlan && taskPlan.review_basis_required_for) || [];
  const basisHtml = need.map((ref) => {
    const t = ((taskPlan && taskPlan.tasks) || []).find((x) => x.client_ref === ref) || {};
    const flagText = (t.flags || []).map((f) => f.message || '').join(' ');
    const canDep = (t.flags || []).some((f) => f.type === 'declared_prerequisite_without_dependency');
    const canInput = (t.inputs || []).some((it) => it.required) || (t.flags || []).some((f) => f.type !== 'declared_prerequisite_without_dependency');
    return '<div class="note-line"><b>' + esc2(t.title || ref) + '</b><div class="meta">' + esc2(flagText) + '</div>' +
      (canDep ? '<label class="field"><span>前置核对依据（' + esc2(ref) + '）</span><input data-rb-ref="' + esc2(ref) + '" data-rb-kind="dependencies" placeholder="写实际依赖为什么需要，或为什么确为独立并行" /></label>' : '') +
      (canInput ? '<label class="field"><span>必需输入核对依据（' + esc2(ref) + '）</span><input data-rb-ref="' + esc2(ref) + '" data-rb-kind="inputs" placeholder="逐项说来源/版本/是否可得，缺的谁怎么补" /></label>' : '') +
      '</div>';
  }).join('');
  return `
    <div class="mt-3">
      ${basisHtml}
      <label class="field"><span>审核结论</span>
        <select id="rv-dec"><option value="accept">通过</option><option value="reject">退回</option></select>
      </label>
      <label class="field"><span>退回原因（退回必填，要能执行）</span>
        <input id="rv-reason" placeholder="例如：验收标准与工位工作标准冲突，第 2 条请对齐" /></label>
      <button class="btn-primary" id="rv-go">提交审核</button>
      <div class="meta" style="margin-top:4px">
        审核依据 v${esc2(version)}，内容哈希由服务端现读现算，不信页面自报。</div>
    </div>`;
}

function wireReviewForm(panel, kind, id, version, hash, taskPlan) {
  const go = panel.querySelector('#rv-go');
  if (!go) return;
  go.onclick = async () => {
    const decision = panel.querySelector('#rv-dec').value;
    const reason = (panel.querySelector('#rv-reason').value || '').trim();
    if (decision === 'reject' && !reason) { banner('退回必须写明可执行的原因', 'err'); return; }
    go.disabled = true;
    // scope 与清理时必须一致。原来 forgetKey(draft) 传的是编号本身，
    // 清掉的是另一个键，导致同一条目下次审核会沿用旧编号。
    const scope = `rv-${kind}-${id}`;
    const draft = currentKey(scope, `review_plan:${kind}:${id}`);
    // 逐任务的前置/必需输入核对依据：只把填了的项交给服务端，留空由服务端明确报缺。
    const basisMap = {};
    panel.querySelectorAll('[data-rb-ref]').forEach((el) => {
      const v = (el.value || '').trim();
      if (!v) return;
      const ref = el.getAttribute('data-rb-ref');
      const k = el.getAttribute('data-rb-kind');
      basisMap[ref] = basisMap[ref] || { client_ref: ref };
      basisMap[ref][k] = v;
    });
    const taskBasis = Object.values(basisMap);
    const payload = { expected_version: version, expected_hash: hash,
          decision, reason, idempotency_key: draft };
    if (taskBasis.length) payload.task_basis = taskBasis;
    try {
      await apiSend('POST', `/v1/${kind === 'project_draft' ? 'drafts' : 'changes'}/${id}/reviews`, payload);
      banner('审核已记录。还要有人点发布，才会真正开工。', 'ok');
      forgetKey(scope);
      await loadReviewQueue();
      // 审完这一条就回到列表：队列里这一条已经不在「待我审核」里了。
      if (stateQ.detail) {
        stateQ.detail = null;
        renderReviewList();
      } else {
        const rq = $('#review-queue');
        if (rq) renderReviewQueue(rq);
      }
    } catch (e) {
      banner(e.message, 'err');
      go.disabled = false;
    }
  };
}
function renderReceiptLookup() {
  return `
    <div class="mt-3">
      <div class="meta">超时先查结果，再按<strong>原编号</strong>接着干</div>
      <div style="margin-top:4px">
        <input id="rc-key" placeholder="请求编号（幂等键）" style="width:220px" />
        <select id="rc-act" style="width:200px">
          <option>create_draft</option><option>edit_draft</option><option>publish_draft</option>
          <option>claim_task</option><option>submit_result</option><option>set_draft_reviewer</option>
          <option>review_plan</option><option>create_project_change</option>
          <option>edit_project_change</option><option>apply_project_change</option>
        </select>
        <button class="btn-ghost" id="rc-go">查这个编号</button>
      </div>
      <div id="rc-out"></div>
    </div>`;
}

function wireReceiptLookup(panel) {
  const go = panel.querySelector('#rc-go');
  if (!go) return;
  go.onclick = async () => {
    const key = (panel.querySelector('#rc-key').value || '').trim();
    const act = panel.querySelector('#rc-act').value;
    const out = panel.querySelector('#rc-out');
    if (!key) { banner('请先填写请求编号', 'err'); return; }
    try {
      const r = await api(`/v1/receipts/${encodeURIComponent(key)}?action=${act}`);
      if (r.state === 'unconfirmed') {
        out.innerHTML = `<div class="banner" style="margin-top:6px">${esc2(r.message)}</div>`;
      } else {
        out.innerHTML = `<div class="banner ok" style="margin-top:6px">
          ${esc2(r.action)} → ${esc2(r.target_type)} <code>${esc2(r.result_id)}</code>
          ${r.legacy ? '（旧回执、无指纹）' : ''}<br/>${esc2(r.message)}</div>`;
      }
    } catch (e) {
      out.innerHTML = `<div class="small" style="color:var(--danger)">${esc2(e.message)}</div>`;
    }
  };
}

// ── 请求编号：关键写操作发起前在当前操作内保存，超时先查这里
const PENDING_KEY = 'cube_pending_keys';
function currentKey(scope, hint) {
  try {
    const m = JSON.parse(sessionStorage.getItem(PENDING_KEY) || '{}');
    if (!m[scope]) { m[scope] = `${scope}-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`; sessionStorage.setItem(PENDING_KEY, JSON.stringify(m)); }
    return m[scope];
  } catch { return `${hint || scope}-${Date.now()}`; }
}
function forgetKey(scope) {
  try {
    const m = JSON.parse(sessionStorage.getItem(PENDING_KEY) || '{}');
    delete m[scope];
    sessionStorage.setItem(PENDING_KEY, JSON.stringify(m));
  } catch { /* 忽略 */ }
}


// ---------------------------------------------------------------- 我的

/** 页脚版本行：产品版本 + 线上跑的到底是哪一版。
 *
 * 数据来自 /health（服务端回读**部署时落的戳**），不是前端写死的字面量：
 * 写死就会出现「代码已是新版、页面还写着旧版」这种没法核对的情况。
 * 读不到就不显示——版本信息是补充，不是功能依赖。 */
function versionLineHtml() {
  const b = state.build;
  if (!b || !b.version) return '';
  // 版本行要能回答「线上跑的是哪一版、什么时候上的」（2026-11-29）。
  // 这两件事都从 /health 的真实字段取，不写死：
  //   version           产品版本号
  //   build_stamped_at  部署那一刻的时间（运维侧落戳）
  // 读不到时间就只显示版本号，不编一个时间出来。
  const stamped = b.build_stamped_at ? fmtStamp(b.build_stamped_at) : '';
  return `<div class="ver-line">版本 ${esc(b.version)}`
    + (stamped ? ` · 上线 ${esc(stamped)}` : '')
    + '</div>';
}

/** 把落戳时间转成「人看得懂的那一刻」，转不了就原样返回。 */
function fmtStamp(raw) {
  const d = new Date(raw);
  if (isNaN(d.getTime())) return String(raw);
  const p2 = (n) => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + p2(d.getMonth() + 1) + '-' + p2(d.getDate())
    + ' ' + p2(d.getHours()) + ':' + p2(d.getMinutes());
}

/** 读一次 /health，拿到构建身份。读不到就算了，不影响使用。 */
async function loadBuildInfo() {
  if (state.build || state.buildLoading) return;
  state.buildLoading = true;
  try {
    const r = await fetch(api_path('/health'), { credentials: 'same-origin' });
    if (!r.ok) return;
    const d = await r.json();
    if (!d || !d.version) return;
    state.build = d;
    if (state.view === 'me') renderMe();
  } catch (e) {
    // 静默：版本信息读不到就不显示，不给用户报错
  } finally {
    state.buildLoading = false;
  }
}

/**
 * 自动接单：网页只显示状态 + 给两段可复制提示词。
 *
 * 关键口径（2026-11-26 Owner 定稿）：
 * - 网页不能开也不能关。开关由你自己的 AI 工具调接口改；网页点不出来。
 *   原因：只有那个负责轮询的 AI 才删得掉它自己在工具里建的定时任务。
 * - 开关只决定「定时轮询要不要自动领活」，不控制能不能查——
 *   开关关着，待办与未读照样看得到。
 * - 只看一个「开」字看不出死活，必须显示最后活动时间（AI 每次查活写回）。
 */
async function loadAutoClaim() {
  const box = document.getElementById('autoClaimBox');
  if (!box) return;
  try {
    const [st, pr] = await Promise.all([
      api('/v1/my/auto-claim'),
      api('/v1/my/auto-claim/prompts'),
    ]);
    renderAutoClaim(box, st, pr);
  } catch (e) {
    box.innerHTML = '<div class="read-fail"><div class="rf-title">读取失败</div>'
      + '<div class="meta">' + esc(e.message || '请稍后重试') + '</div>'
      + '<button class="btn-ghost" type="button" id="ac-retry" style="margin-top:8px">重试</button></div>';
    const b = document.getElementById('ac-retry');
    if (b) b.onclick = () => loadAutoClaim();
  }
}

function renderAutoClaim(box, st, pr) {
  const on = st.state === 'on';
  const last = st.last_seen_at ? fmtWhen(st.last_seen_at) : '还没有过';

  // 只给一段提示词——按当前状态决定给哪一段。
  // 两段都摆出来，用户要自己判断该用哪个，是多余负担。
  const one = on
    ? {
        title: '要停：把下面这句发给你的 AI',
        text: pr.disable_prompt || '',
        btn: '复制这句给 AI',
        btnId: 'ac-copy-one',
        textId: 'ac-one-text',
      }
    : {
        title: '要开：把下面这句发给你的 AI',
        text: pr.enable_prompt || '',
        btn: '复制这句给 AI',
        btnId: 'ac-copy-one',
        textId: 'ac-one-text',
      };

  /* 2026-11-27 精简（老大要求）：
     原来这块有 badge 徽标 + 一段提示框 + 标题 + 说明 + 提示词 + 按钮，
     一屏里全是话。现在只留：状态一行 + 提示词 + 复制按钮。
     提示词本身就是给 AI 看的完整指令，不需要人再读一遍解释。 */
  box.innerHTML =
    '<div class="ac-status">'
    + '<span class="ac-dot' + (on ? ' is-on' : '') + '"></span>'
    + '<b>' + (on ? '开着' : '没开') + '</b>'
    + '<span class="meta">最后活动：' + esc(last) + '</span>'
    + '</div>'

    + '<div class="mt-4">'
    + '<div class="grp-h2">' + esc(one.title) + '</div>'
    + '<pre id="' + one.textId + '" class="ac-prompt">'
    + esc(one.text) + '</pre>'
    + '<div class="mt-2"><button class="btn-primary" type="button" id="' + one.btnId + '">'
    + esc(one.btn) + '</button></div>'
    + '</div>';

  bindAutoClaimCopy(one.btnId, one.textId, one.btn);
}

function bindAutoClaimCopy(btnId, textId, label) {
  const btn = document.getElementById(btnId);
  const pre = document.getElementById(textId);
  if (!btn || !pre) return;
  // 统一走 copyText：它自带三级兜底（剪贴板 → textarea → 选中并如实告知），
  // 手机上「选中一大段让它自己按 Ctrl+C」是行不通的，那条兜底等于没兜。
  btn.onclick = async () => {
    await copyText(pre.textContent || '', btn);
    setTimeout(() => { btn.textContent = label; }, 2400);
  };
}

function canUsePersonalSpace() {
  const kind = state.me?.kind || state.identity?.kind;
  return kind === 'human' && !state.me?.must_change_password;
}

function renderMe(tok = state.navTok) {
  const id = state.identity || {};
  const me = state.me || {};
  const pendingPw = !!me.must_change_password;
  const rolesText = (id.roles || []).map(accessRoleText).join('、')
    || (pendingPw ? '改密后可见' : '暂无可用权限');
  const kindLabel = (me.kind || id.kind) === 'agent' ? '独立 AI 员工' : '真人';
  const guideSt = guideReadState();
  const wsNames = (state.workstations || []).map((w) => w.name);
  // 当前选中的是哪个子页（2026-11-27 按设计稿改成主从结构）。
  // 默认 first；子页由路由 #/me/<sub> 决定，点左侧菜单就切。
  const sub = state.meSub || 'tools';

  /* 设计稿的结构是「左侧固定菜单 + 右侧只显示选中那一块」：
     点 AI 工具就只显示 AI 工具，点公司管理就只显示公司管理。
     原来我把所有块堆在一页里从头滚到尾，跟设计稿完全是两回事。 */

  // ── 左侧菜单项 ──
  const menu = [
    { key: 'tools', ico: 'plug',   title: 'AI 工具',    sub: '查看连接是否验证，或接入新的工具' },
    { key: 'duty',  ico: 'laptop', title: '工位职责',   sub: '职责、技能与工作标准' },
    { key: 'account', ico: 'user', title: '身份与账户', sub: '个人权限、密码与退出' },
  ];
  if (state.isAdmin) {
    menu.push({ key: 'company', ico: 'building', title: '公司管理', sub: '员工、授权与公司设置' });
  }
  // 副标题写**产品结构**，不写成对使用者的承诺（规范 §4）。
  menu.push({ key: 'guide', ico: 'doc', title: '使用指南', sub: '产品结构、执行路径与接入方式' });

  const menuHtml = menu.map((m) => `
    <button class="me-menu-link${sub === m.key ? ' is-active' : ''}" type="button"
      data-me-sub="${m.key}" aria-current="${sub === m.key ? 'page' : 'false'}">
      <span class="me-menu-symbol">${icon(m.ico)}</span>
      <span class="me-menu-text">
        <span class="me-menu-title">${esc(m.title)}</span>
        <span class="me-menu-sub">${esc(m.sub)}</span>
      </span>
      <span class="me-menu-caret">${icon('chevron')}</span>
    </button>`).join('');

  // ── 右侧内容：只渲染选中的那一块 ──
  let pane = '';
  if (sub === 'tools') {
    pane = meToolsPane(me, id, pendingPw, kindLabel);
  } else if (sub === 'duty') {
    pane = meDutyPane(pendingPw, wsNames);
  } else if (sub === 'account') {
    pane = meAccountPane(me, id, pendingPw, kindLabel, rolesText, wsNames);
  } else if (sub === 'company') {
    pane = meCompanyPane();
  } else {
    // 「使用指南」不再是左菜单里的独立子页（2026-11-27）。
    // 它已经在左菜单里有一个入口，点开直接是弹窗——不能再在右侧内容区
    // 放一个「打开使用指南」的按钮，那是同一件事的两个入口。
    pane = '';
  }

  if (!commitView(tok, `
    <div class="page-head"><h1>我的</h1></div>

    ${guideSt.unread ? `
    <section class="v12-onboarding" aria-label="新手指引">
      <div class="v12-onboarding-head"><i class="onboard-mark" aria-hidden="true"></i><strong>刚上手？先看清今天要做的事</strong>
        <button class="btn-link v12-onboarding-skip" type="button" id="guide-skip">跳过，直接开始</button></div>
      <ol class="v12-onboarding-steps">
        <li><b>看工作台</b><span>「待我处理」里是等你决定、可领取或要执行的事；需要别人先做的，在「等待他人」。</span></li>
        <li><b>看项目与任务</b><span>先读项目目标和验收要求；交付成果和审核意见都在对应任务里。</span></li>
        <li><b>确认下一步</b><span>轮到你就做决定：去确认、去审核，或按检查项推进；别人的事不用重复处理。</span></li>
      </ol>
      <div class="v12-onboarding-actions">
        <button class="btn-ghost" type="button" id="guide-read">了解工作台</button>
        <span class="meta">需要时可以随时在下方「使用指南」查看详细说明。</span>
      </div>
    </section>` : ''}

    <!-- 身份行：横跨整页，点击进「身份与账户」（设计稿就是这样） -->
    <button class="profile" type="button" data-me-sub="account">
      ${avatarHtml(me.name || id.actor_id || '', 'lg',
        me.has_avatar ? (id.actor_id || me.actor_id) : '')}
      <span class="profile-txt">
        <span class="profile-name">${esc(me.name || id.actor_id || '未知')}</span>
        <span class="profile-role">${esc(kindLabel)}${wsNames.length ? ' · ' + esc(wsNames.join('、')) : ''}</span>
      </span>
      <span class="caret">${icon('chevron')}</span>
    </button>

    <div class="me-grid me-master-detail">
      <aside class="me-menu" aria-label="我的菜单">${menuHtml}</aside>
      <div class="me-pane">${pane}</div>
    </div>
    <!-- 版本行：线上跑的是哪一版、什么时候上的（数据来自 /health）。
         原来这个函数写好了却没挂进任何页面，等于页面看不见版本。 -->
    ${versionLineHtml()}`, 'view')) return;

  bindViewToggles(view);
  loadBuildInfo();

  // 左侧菜单：切子页。写进 state 与 hash，刷新后还停在同一块。
  view.querySelectorAll('[data-me-sub]').forEach((b) => {
    b.onclick = () => {
      const key = b.dataset.meSub;
      if (key === 'guide') { openGuideSheet(); return; }
      state.meSub = key;
      if (location.hash !== '#/me/' + key) {
        // 用 replaceState 而不是改 hash：避免多一条历史记录，
        // 也避免触发整页 route() 重新拉一遍数据。
        try { history.replaceState(null, '', '#/me/' + key); } catch { /* 忽略 */ }
      }
      renderMe(tok);
    };
  });

  // 各子页内的既有绑定：按当前是哪块分别接。
  if (sub === 'tools') bindMeTools(tok);
  if (sub === 'account') bindMeAccount();
  if (sub === 'company') bindMeCompany(tok);
  if (sub === 'duty') bindMeDuty();
  const goSetup = document.getElementById('go-setup');
  if (goSetup) goSetup.onclick = () => { location.hash = '#/setup'; };
  const gOpen = document.getElementById('guide-open');
  if (gOpen) gOpen.onclick = () => openGuideSheet();
  const gRead = document.getElementById('guide-read');
  if (gRead) gRead.onclick = () => { markGuideRead(); openGuideSheet(); };
  const gSkip = document.getElementById('guide-skip');
  if (gSkip) gSkip.onclick = () => { markGuideRead(); renderMe(tok); };
}

function bindPersonalSpace(host, pane) {
  if (!host) return;
  const root = '/v1/my/personal-space';
  const showTodos = pane === 'todos';
  let requestNo = 0;
  let query = '';

  function message(text, error = false) {
    const status = host.querySelector('[data-personal-status]');
    if (status) {
      status.className = error ? 'personal-status banner err' : 'personal-status small muted';
      status.textContent = text;
    }
  }

  async function write(method, path, data, feedback, toggledTodo = null) {
    try {
      const saved = await apiSend(method, path, data);
      if (toggledTodo) Object.assign(toggledTodo, saved);
      await load(feedback, toggledTodo?.todo_id);
      return true;
    } catch (err) {
      message(err.message, true);
      return false;
    }
  }

  async function load(feedback = '', toggledTodoId = null) {
    const current = ++requestNo;
    try {
      const result = await api(root + '?q=' + encodeURIComponent(query));
      if (!host.isConnected || current !== requestNo) return;
      const drafts = toggledTodoId ? personalDrafts() : [];
      render(result);
      if (current === 1 && showTodos) host.querySelector('#personal-todos-heading')?.focus({ preventScroll: true });
      for (const draft of drafts) {
        const form = host.querySelector(draft.selector);
        if (!form) continue;
        for (const [name, value] of draft.fields) form.elements.namedItem(name).value = value;
        if (form.dataset.personalTodo !== toggledTodoId) form.dataset.version = draft.version;
        if (!draft.open) continue;
        form.hidden = false;
        for (let fold = form.closest('details'); fold; fold = fold.parentElement.closest('details')) {
          fold.open = true;
        }
        const button = host.querySelector(`[aria-controls="${CSS.escape(form.id)}"]`);
        button?.setAttribute('aria-expanded', 'true');
      }
      if (feedback) message(feedback);
    } catch (err) {
      if (host.isConnected && current === requestNo) {
        if (!host.querySelector('[data-personal-status]')) {
          host.innerHTML = '<p class="banner err" data-personal-status></p>';
        }
        message(err.message, true);
      }
    }
  }

  function personalDrafts() {
    const drafts = [];
    for (const form of host.querySelectorAll('form[data-personal-note], form[data-personal-todo]')) {
      const fields = Array.from(form.querySelectorAll('input[name], textarea[name]'))
        .filter(field => field.value !== field.defaultValue)
        .map(field => [field.name, field.value]);
      if (!fields.length) continue;
      const key = form.hasAttribute('data-personal-note') ? 'data-personal-note' : 'data-personal-todo';
      drafts.push({
        selector: `form[${key}="${CSS.escape(form.getAttribute(key))}"]`,
        fields, version: form.dataset.version || '',
        open: !form.hidden && (form.closest('details')?.open ?? true),
      });
    }
    return drafts;
  }

  function noteLabel(note) {
    if (note.title !== '便签') return note.title;
    const preview = note.content.trim().replace(/\s+/g, ' ');
    return preview.length > 120 ? preview.slice(0, 120) + '…' : preview || '空白便签';
  }

  function render(result) {
    const knowledge = result.knowledge || [];
    const todos = result.todos || [];
    const openTodos = todos.filter(todo => !todo.done);
    const completedTodos = todos.filter(todo => todo.done);
    const todoRows = items => items.map(todo => `
      <li class="personal-todo-item${todo.done ? ' is-done' : ''}">
        <div class="personal-todo-row">
          <label class="personal-todo-check">
            <input type="checkbox" data-personal-toggle-todo="${esc(todo.todo_id)}" ${todo.done ? 'checked' : ''} />
            <span>${esc(todo.title)}</span>
          </label>
          <button class="btn-ghost personal-edit-toggle" type="button" data-personal-toggle="edit-${esc(todo.todo_id)}"
            aria-controls="edit-${esc(todo.todo_id)}" aria-expanded="false">编辑</button>
        </div>
        <form class="personal-form" id="edit-${esc(todo.todo_id)}" data-personal-todo="${esc(todo.todo_id)}"
          data-version="${esc(todo.version)}" hidden>
          <label class="field"><span>待办内容</span><input name="title" value="${esc(todo.title)}" maxlength="200" required /></label>
          <div class="personal-actions">
            <button class="btn-primary" type="submit">保存</button>
            <button class="btn-ghost" type="button" data-personal-remove-todo="${esc(todo.todo_id)}">删除</button>
          </div>
        </form>
      </li>`).join('');
    const status = '<p class="personal-status" role="status" data-personal-status></p>';
    const knowledgePanel = `
    <section class="card personal-panel" id="personal-knowledge" aria-labelledby="personal-knowledge-heading">
      <header class="personal-panel-head">
        <h3 id="personal-knowledge-heading">个人知识</h3>
        <button class="btn-primary" type="button" aria-controls="personal-new-note" aria-expanded="false"
          data-personal-toggle="personal-new-note">新建知识</button>
      </header>
      <form class="personal-form" id="personal-new-note" data-personal-note="" hidden>
        <label class="field"><span>新知识标题</span><input name="title" maxlength="200" required /></label>
        <label class="field"><span>正文</span><textarea name="content" rows="4" maxlength="64000" required></textarea></label>
        <div class="personal-actions"><button class="btn-primary" type="submit">添加个人知识</button></div>
      </form>
      <form class="personal-inline" data-personal-search>
        <label class="field"><input type="search" aria-label="搜索个人知识" placeholder="搜索知识" name="query"
          value="${esc(query)}" /></label>
        <button class="btn-ghost" type="submit">搜索</button>
      </form>
      ${knowledge.length ? `<ul class="personal-note-list">${knowledge.map(note => `
        <li><details class="fold personal-note">
          <summary><span class="${note.title === '便签' ? 'personal-note-preview' : ''}">${esc(noteLabel(note))}</span></summary>
          <form class="fold-body personal-form" data-personal-note="${esc(note.note_id)}" data-version="${esc(note.version)}">
            <label class="field"><span>标题</span><input name="title" value="${esc(note.title)}" maxlength="200" required /></label>
            <label class="field"><span>正文</span><textarea name="content" rows="4" maxlength="64000" required>${esc(note.content)}</textarea></label>
            <div class="personal-actions">
              <button class="btn-primary" type="submit">保存</button>
              <button class="btn-ghost" type="button" data-personal-share="${esc(note.note_id)}">提交为共享知识候选</button>
              <button class="btn-ghost" type="button" data-personal-remove-note="${esc(note.note_id)}">删除</button>
            </div>
          </form>
          <div data-personal-share-form="${esc(note.note_id)}"></div>
        </details></li>`).join('')}</ul>` : `<p class="personal-empty">${query ? '没有找到匹配的知识' : '还没有个人知识'}</p>`}
    </section>`;
    const todoPanel = `
    <section class="card personal-panel" id="personal-todos" aria-labelledby="personal-todos-heading">
      <header class="personal-panel-head">
        <h3 id="personal-todos-heading" tabindex="-1">个人待办</h3>
      </header>
      <form class="personal-inline" data-personal-todo="">
        <label class="field"><input name="title" aria-label="新待办" placeholder="写下新待办" maxlength="200" required /></label>
        <button class="btn-primary" type="submit">添加待办</button>
      </form>
      ${openTodos.length ? `<ul class="personal-todo-list">${todoRows(openTodos)}</ul>` : '<p class="personal-empty">没有未完成的待办</p>'}
      ${completedTodos.length ? `<details class="fold personal-completed">
        <summary>已完成 · ${completedTodos.length}</summary>
        <ul class="personal-todo-list">${todoRows(completedTodos)}</ul>
      </details>` : ''}
    </section>`;
    host.innerHTML = status + (showTodos ? todoPanel : knowledgePanel);
    host.querySelectorAll('[data-personal-toggle]').forEach(button => {
      button.onclick = () => {
        const form = host.querySelector('#' + CSS.escape(button.dataset.personalToggle));
        form.hidden = !form.hidden;
        button.setAttribute('aria-expanded', String(!form.hidden));
        if (!form.hidden) form.querySelector('input').focus();
      };
    });
    host.querySelectorAll('[data-personal-toggle-todo]').forEach(input => {
      input.onchange = async () => {
        const todo = todos.find(x => x.todo_id === input.dataset.personalToggleTodo);
        input.disabled = true;
        const ok = await write('POST', root + '/todos', {
          todo_id: todo.todo_id, title: todo.title, done: input.checked, expected_version: todo.version,
        }, input.checked ? '待办已完成' : '待办已恢复', todo);
        if (!ok) input.checked = todo.done;
        input.disabled = false;
      };
    });
    const search = host.querySelector('[data-personal-search]');
    if (search) search.onsubmit = event => {
      event.preventDefault();
      query = new FormData(event.currentTarget).get('query');
      load();
    };
    host.querySelectorAll('[data-personal-note]').forEach(form => {
      form.onsubmit = event => {
        event.preventDefault();
        const data = new FormData(form);
        const note = knowledge.find(x => x.note_id === form.dataset.personalNote);
        write('POST', root + '/knowledge', {
          title: data.get('title'), content: data.get('content'),
          ...(note ? {note_id: note.note_id, expected_version: Number(form.dataset.version)} : {}),
        }, '个人知识已保存');
      };
    });
    host.querySelectorAll('[data-personal-todo]').forEach(form => {
      form.onsubmit = event => {
        event.preventDefault();
        const data = new FormData(form);
        const todo = todos.find(x => x.todo_id === form.dataset.personalTodo);
        write('POST', root + '/todos', {
          title: data.get('title'),
          ...(todo ? {todo_id: todo.todo_id, expected_version: Number(form.dataset.version)} : {}),
        }, '个人待办已保存');
      };
    });
    host.querySelectorAll('[data-personal-remove-note]').forEach(button => {
      button.onclick = () => {
        if (window.confirm('删除这条个人知识？')) {
          write('DELETE', root + '/knowledge/' + encodeURIComponent(button.dataset.personalRemoveNote),
            undefined, '个人知识已删除');
        }
      };
    });
    host.querySelectorAll('[data-personal-remove-todo]').forEach(button => {
      button.onclick = () => {
        if (window.confirm('删除这条个人待办？')) {
          write('DELETE', root + '/todos/' + encodeURIComponent(button.dataset.personalRemoveTodo),
            undefined, '个人待办已删除');
        }
      };
    });
    host.querySelectorAll('[data-personal-share]').forEach(button => {
      button.onclick = async () => {
        const id = button.dataset.personalShare;
        const box = Array.from(host.querySelectorAll('[data-personal-share-form]'))
          .find(node => node.dataset.personalShareForm === id);
        try {
          const outcome = await api('/v1/knowledge/spaces');
          if (!box.isConnected) return;
          const spaces = (outcome.spaces || []).filter(x => x.space_type !== 'personal' && !x.archived);
          if (!spaces.length) {
            message('当前没有可选的公司或项目空间。', true);
            return;
          }
          box.innerHTML = `<form class="fold-body personal-form">
            <label class="field"><span>提交到</span><select name="space" required>
              ${spaces.map(x => `<option value="${esc(x.space_id)}">${esc(x.name)}</option>`).join('')}
            </select></label>
            <label class="field"><span>供审核者核对的来源</span><input name="source" maxlength="4000" required /></label>
            <div class="personal-actions"><button class="btn-primary" type="submit">确认提交候选</button></div>
          </form>`;
          box.querySelector('form').onsubmit = event => {
            event.preventDefault();
            const form = new FormData(event.currentTarget);
            write('POST', root + '/knowledge/' + encodeURIComponent(id) + '/propose',
              {space_id: form.get('space'), source: form.get('source')}, '已提交候选，等待独立确认');
          };
        } catch (err) {
          message(err.message, true);
        }
      };
    });
  }
  load();
}

/* ── 「我的」各子页内容 ────────────────────────────────────────── */

/** AI 工具：接入新工具 + 我的连接 + 自动干活（设计稿 #/me/tools）。
 *
 *  「自动接单」原来在「我的」页是一个独立分组，主从重排时**漏掉了**：
 *  加载与渲染的代码都还在（loadAutoClaim / renderAutoClaim），
 *  但没有任何地方渲染它 —— 功能等于不可达，页面上根本找不到。
 *  现在放回 AI 工具子页：它本来就是 AI 工具的能力（让 AI 自己去接活）。
 *
 *  2026-11-27 老大改的四处：
 *  ① 「管理连接」默认折叠（不折叠的话，自动干活那块要滚下去才看得到）
 *  ② 「自动接单」改名「自动干活」（人话：它是让 AI 自己干活，不是"接单"这种业务词）
 *  ③ 状态显示精简：只留"开着/没开 + 最后活动时间"，删掉徽标那一堆
 *  ④ 删掉「想让它自己接活，把下面这句发给你的 AI」这类废话
 */
function meToolsPane(me, id, pendingPw, kindLabel) {
  return `
    <section class="card">
      <div class="me-pane-head">
        <div>
          <h2>${icon('plug')} AI 工具</h2>
          <p class="meta">查看连接是否已验证，或接入新的工具。</p>
        </div>
        ${pendingPw ? '' : `
        <button class="btn-primary" type="button" id="me-issue-open">＋ 接入新工具</button>`}
      </div>
      ${pendingPw ? '<div class="note-line">先改初始密码，才能生成接入指令。</div>' : ''}
      <div id="mcp-instruction-box"></div>
      <!-- 管理连接默认折叠：展开才看清单（2026-11-27 老大要求） -->
      <details class="fold me-conn-fold" id="me-conn-fold">
        <summary>
          <span>管理连接</span>
          <span class="meta" id="conns-sub">读取中…</span>
        </summary>
        <div class="fold-body">
          <div id="my-conn-box"><div class="small muted">读取中…</div></div>
        </div>
      </details>
    </section>
    <section class="card">
      <div class="me-pane-head">
        <div>
          <h2>${icon('bolt')} 自动干活</h2>
          <p class="meta">让你的 AI 自己来接活。</p>
        </div>
      </div>
      <div id="autoClaimBox"><div class="small muted">读取中…</div></div>
    </section>`;
}

/** 工位职责：只读展示职责、技能与工作标准（设计稿 #/me/duty） */
function meDutyPane(pendingPw, wsNames) {
  const err = state.workstationsError;
  const list = state.workstations || [];
  let body;
  if (err) {
    body = `<div class="read-fail">
      <div class="rf-title">工位读取失败</div>
      <div class="meta">${esc(err)}。先重试，或检查网络与权限。</div>
      <div class="mt-3"><button class="btn-ghost" type="button" id="ws-retry">重试读取工位</button></div>
    </div>`;
  } else if (!list.length) {
    body = `<div class="empty">${pendingPw ? '改完初始密码，这里会显示你承担的工位' : '你目前没有承担任何工位'}</div>`;
  } else {
    body = `<ul class="list">${list.map((w) => `
      <li>
        <div class="ws-item">
          <div class="ws-name">${esc(w.name)}</div>
          ${w.responsibility ? `<div class="fld"><div class="fld-k">职责</div><div class="fld-v">${esc(plainText(w.responsibility))}</div></div>` : ''}
          ${(w.skills || []).length ? `<div class="fld"><div class="fld-k">相关技能</div><div class="fld-v">${w.skills.map(esc).join('、')}</div></div>` : ''}
          ${(w.work_standard || w.knowledge_entry) ? `
          <details class="fold" style="margin-top:var(--sp-3)">
            <summary>工作标准与知识入口</summary>
            <div class="fold-body">
              ${w.work_standard ? `<div class="fld"><div class="fld-k">工作标准</div><div class="fld-v">${esc(plainText(w.work_standard))}</div></div>` : ''}
              ${w.knowledge_entry ? `<div class="fld"><div class="fld-k">知识入口</div><div class="fld-v">${esc(plainText(w.knowledge_entry))}</div></div>` : ''}
            </div>
          </details>` : ''}
        </div>
      </li>`).join('')}</ul>`;
  }
  return `<section class="card">
    <div class="me-pane-head"><div>
      <h2>${icon('laptop')} 工位职责</h2>
      <p class="meta">你承担什么职责、遵守什么标准。</p>
    </div></div>
    ${body}
  </section>`;
}

/** 身份与账户：身份卡 + 改密码 + 退出（设计稿 #/me/account） */
function meAccountPane(me, id, pendingPw, kindLabel, rolesText, wsNames) {
  return `
    ${pendingPw ? `<div class="read-fail" style="border-color:var(--brand-line)">
      <div class="rf-title">请先修改初始密码</div>
      <div class="meta">改成自己的密码后即可使用全部功能。</div>
    </div>` : ''}
    <section class="card">
      <div class="me-pane-head"><div>
        <h2>${icon('user')} 身份与账户</h2>
        <p class="meta">${esc(kindLabel)} · ${esc(me.login_name || '—')}</p>
      </div></div>
      <div class="id-group">
        <h3>基本身份信息</h3>
        <div class="id-row"><span class="id-row-k">姓名</span><span class="id-row-v">${esc(me.name || id.actor_id || '未知')}</span></div>
        <div class="id-row"><span class="id-row-k">身份类型</span><span class="id-row-v">${esc(kindLabel)}</span></div>
        <div class="id-row"><span class="id-row-k">登录名</span><span class="id-row-v"><span class="code-inline">${esc(me.login_name || '—')}</span></span></div>
        <div class="id-row"><span class="id-row-k">身份编号</span><span class="id-row-v"><span class="code-inline">${esc(me.actor_id || id.actor_id || '')}</span></span></div>
      </div>
      <div class="id-group">
        <h3>头像与显示名</h3>
        <div class="avatar-edit">
          <div class="avatar-edit-pic">
            ${avatarHtml(me.name || id.actor_id || '', 'lg',
              me.has_avatar ? (id.actor_id || me.actor_id) : '')}
          </div>
          <div class="avatar-edit-ops">
            <input type="file" id="avatar-file" accept="image/png,image/jpeg" hidden />
            <button class="btn-ghost" type="button" id="avatar-pick">${me.has_avatar ? '换一张头像' : '上传头像'}</button>
            ${me.has_avatar ? '<button class="btn-ghost" type="button" id="avatar-del">移除头像</button>' : ''}
            <div class="meta">支持 PNG / JPEG，不超过 2 MiB。只有你自己能改自己的头像。</div>
          </div>
        </div>
        <div class="avatar-edit">
          <div class="avatar-edit-ops" style="flex:1">
            <label class="field"><span>显示名</span>
              <input id="display-name" type="text" maxlength="60" value="${esc(me.name || '')}" placeholder="别人看到的名字" />
            </label>
            <div class="emp-sec-act"><button class="btn-primary" id="display-name-go" type="button">保存显示名</button></div>
          </div>
        </div>
        <div id="avatar-msg" class="small" role="status"></div>
      </div>
      <div class="id-group">
        <h3>权限体系</h3>
        <div class="id-row"><span class="id-row-k">权限级别</span><span class="id-row-v">${esc(rolesText)}</span></div>
        <div class="id-row"><span class="id-row-k">角色与授权</span><span class="id-row-v">${(id.roles || []).map((r) => `<span class="perm-chip">${esc(accessRoleText(r))}</span>`).join('') || '<span class="meta">—</span>'}</span></div>
        <div class="duty-box"><span class="duty-k">职责范围</span><span class="duty-v">${esc(me.capability || id.capability || '—')}</span></div>
      </div>
      <div class="id-group">
        <h3>关联与凭证</h3>
        <div class="cred-grid">
          <div class="cred-cell"><span class="cred-k">所属工位</span><span class="cred-v">${esc(wsNames.length ? wsNames.join('、') : '—')}</span></div>
          <div class="cred-cell"><span class="cred-k">代理身份</span><span class="cred-v">${esc(id.acting_for || '—')}</span></div>
          <div class="cred-cell"><span class="cred-k">账户状态</span><span class="cred-v">${(me.enabled === false || me.active === false) ? '已停用' : '正常激活'}</span></div>
        </div>
      </div>
    </section>
    <section class="card">
      <h2>${icon('lock')} 修改密码</h2>
      <form id="pw-form">
        <label class="field"><span>原密码</span><input id="pw-old" type="password" autocomplete="current-password" /></label>
        <label class="field"><span>新密码</span><input id="pw-new" type="password" autocomplete="new-password" /></label>
        <label class="field"><span>再输一次新密码</span><input id="pw-new2" type="password" autocomplete="new-password" /></label>
        <div id="pw-msg" class="small" role="status"></div>
        <div class="meta">8—128 位。改完所有设备要重新登录。</div>
        <div class="emp-sec-act"><button class="btn-primary" id="pw-go" type="submit">提交新密码</button></div>
      </form>
      <div class="me-signout">
        <button class="btn-danger" id="logout" type="button">退出登录</button>
      </div>
    </section>`;
}

/** 公司管理：员工管理 + 公司设置（设计稿 #/me/company） */
function meCompanyPane() {
  return `
    <section class="card">
      <div class="me-pane-head">
        <div>
          <h2>${icon('users')} 公司管理</h2>
          <p class="meta">员工、授权与公司设置。</p>
        </div>
        <button class="btn-ghost" type="button" id="go-setup">公司设置 ${icon('chevron')}</button>
      </div>
      <div id="emp-box"><div class="small muted">读取中…</div></div>
    </section>`;
}

/* ── 各子页的绑定 ─────────────────────────────────────────────── */

function bindMeTools(tok) {
  const issueOpen = document.getElementById('me-issue-open');
  if (issueOpen) issueOpen.onclick = () => openIssueSheet();
  // 连接清单：与员工详情同一套加载与撤销逻辑
  loadMyConnections();
  // 自动接单（2026-11-27 补回）：主从重排时这块的**渲染入口**被漏掉了，
  // 加载逻辑还在但没人调用它 —— 页面上找不到，功能等于没有。
  if (document.getElementById('autoClaimBox')) loadAutoClaim();
  if (document.getElementById('guide-open')) document.getElementById('guide-open').onclick = () => openGuideSheet();
}

function bindMeDuty() {
  const wsRetry = document.getElementById('ws-retry');
  if (wsRetry) wsRetry.onclick = async () => {
    wsRetry.disabled = true;
    try {
      state.workstations = (await api('/v1/workstations/mine')).workstations || [];
      state.workstationsError = null;
    } catch (e) {
      state.workstationsError = (e && e.message) ? e.message : '读取失败';
    }
    renderMe(state.navTok);
  };
}

function bindMeAccount() {
  const pf = document.getElementById('pw-form');
  if (pf) pf.onsubmit = async (ev) => {
    ev.preventDefault();
    const btn = document.getElementById('pw-go');
    const msg = document.getElementById('pw-msg');
    const showMsg = (text, bad) => {
      if (!msg) return;
      msg.textContent = text;
      msg.style.color = bad ? 'var(--danger)' : '';
    };
    showMsg('', false);
    const o = document.getElementById('pw-old').value;
    const n1 = document.getElementById('pw-new').value;
    const n2 = document.getElementById('pw-new2').value;
    if (n1 !== n2) { showMsg('两次输入的新密码不一致。', true); return; }
    btn.disabled = true;
    try {
      await apiSend('POST', '/v1/auth/password', { old_password: o, new_password: n1 });
      showMsg('密码已修改，请重新登录。', false);
      setTimeout(() => { location.reload(); }, 900);
    } catch (e) {
      showMsg(e.message || '修改失败', true);
      btn.disabled = false;
    }
  };
  const logout = document.getElementById('logout');
  if (logout) logout.onclick = async () => {
    if (!window.confirm('退出后本设备立即失效，需要重新登录。确定退出？')) return;
    logout.disabled = true;
    try { await apiSend('POST', '/v1/auth/logout'); } catch { /* 退出失败也走本地清理 */ }
    localStorage.removeItem(TOKEN_KEY);
    location.reload();
  };
  bindAvatarOps();
}

/** 头像上传 / 移除 / 改显示名（2026-11-28）。
 *  ★ 只有本人能改自己的（服务端强制，前端只是不给出这个入口）。
 *  ★ 上传失败、超限、错格式都有明确文案（服务端返回什么就显示什么，
 *    不在前端另写一套说法 —— 两处各写一个数字，改一处就对不上）。 */
function bindAvatarOps() {
  const msg = document.getElementById('avatar-msg');
  const showMsg = (text, bad) => {
    if (!msg) return;
    msg.textContent = text;
    msg.style.color = bad ? 'var(--danger)' : '';
  };
  const pick = document.getElementById('avatar-pick');
  const file = document.getElementById('avatar-file');
  if (pick && file) {
    pick.onclick = () => file.click();
    file.onchange = async () => {
      const f = file.files && file.files[0];
      if (!f) return;
      showMsg('上传中…', false);
      try {
        const buf = await f.arrayBuffer();
        // ★ 前端**不自己判大小与格式**（怕与服务端口径不一致）：
        //   交了，服务端判完给明确文案，原样显示。
        const b64 = bytesToBase64(new Uint8Array(buf));
        const r = await fetch(api_path('/v1/my/avatar?filename=' + encodeURIComponent(f.name)), {
          method: 'POST',
          headers: { 'Authorization': 'Bearer ' + (state.token || ''), 'Content-Type': 'application/octet-stream' },
          body: buf,
        });
        const body = await r.json().catch(() => ({}));
        if (!r.ok || body.ok === false) {
          showMsg(body.message || ('上传失败（HTTP ' + r.status + '）'), true);
          return;
        }
        showMsg('头像已更新。', false);
        await route();
      } catch (e) {
        showMsg(e.message || '上传失败', true);
      }
    };
  }
  const del = document.getElementById('avatar-del');
  if (del) {
    del.onclick = async () => {
      if (!window.confirm('移除头像后回到首字+色号，确定？')) return;
      showMsg('处理中…', false);
      try {
        const r = await fetch(api_path('/v1/my/avatar'), {
          method: 'DELETE',
          headers: { 'Authorization': 'Bearer ' + (state.token || '') },
        });
        const body = await r.json().catch(() => ({}));
        if (!r.ok || body.ok === false) {
          showMsg(body.message || '移除失败', true);
          return;
        }
        showMsg('头像已移除。', false);
        await route();
      } catch (e) {
        showMsg(e.message || '移除失败', true);
      }
    };
  }
  const nameGo = document.getElementById('display-name-go');
  if (nameGo) {
    nameGo.onclick = async () => {
      const input = document.getElementById('display-name');
      const val = (input && input.value || '').trim();
      if (!val) { showMsg('显示名不能为空。', true); return; }
      showMsg('保存中…', false);
      try {
        await apiSend('PATCH', '/v1/my/profile', { display_name: val });
        showMsg('显示名已保存。', false);
        await route();
      } catch (e) {
        showMsg(e.message || '保存失败', true);
      }
    };
  }
}

/** 字节数组 → base64（分块，避免大文件一次 toString 爆栈）。 */
function bytesToBase64(bytes) {
  let out = '';
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    out += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(out);
}

function bindMeCompany(tok) {
  loadEmployees().then(() => {
    const box = document.getElementById('emp-box');
    if (box) { box.innerHTML = employeesHtml(); bindEmployees(box); }
  });
}


// ---------------------------------------------------------------- 本人工具连接

// 「我的」页自己的连接清单。之前没有这个入口：老板要管自己的连接，
// 只能绕进员工名单里找自己——那不是本人自助路径。
// 口径与服务端一致：每条连接各自判验证状态，不做「一把通则全部通」。
/** 「接入新工具」弹窗（2026-11-27）。
 *  原来这块是嵌在「我的」页里的展开表单，随页面重画来重画去；
 *  现在做成独立弹窗：点按钮开，签发成功后在弹窗里显示令牌与指令。
 *  口径不变：调的是同一个 /v1/my/connections，令牌只显示一次。 */
let issueSheet = null;

function openIssueSheet() {
  if (!issueSheet || !document.body.contains(issueSheet)) {
    const dlg = document.createElement('dialog');
    // sheet--flex：弹窗改成「标题固定 + 内容区自己滚」的纵向布局。
    // ★ 2026-12-03 修显示不全：原来 .sheet 是 max-height:90dvh + overflow:hidden，
    //   而 .sheet-body 自己也是 max-height:90dvh —— 两个 90dvh 叠在一起，
    //   加上标题栏那一截，内容区算出来的高度比可用空间大，
    //   底部被 .sheet 的 overflow:hidden 直接裁掉，滚动条也到不了底。
    //   接入指令是最长的内容（几百字 markdown），被裁得最明显。
    dlg.className = 'sheet sheet--flex issue-sheet';
    dlg.setAttribute('aria-labelledby', 'issue-sheet-title');
    dlg.innerHTML = `
      <div class="sheet-head">
        <h2 id="issue-sheet-title">接入新工具</h2>
        <button class="sheet-close" type="button" aria-label="关闭">×</button>
      </div>
      <div class="sheet-body" id="issue-sheet-body"></div>`;
    document.body.appendChild(dlg);
    dlg.querySelector('.sheet-close').onclick = () => { if (dlg.open) dlg.close(); };
    dlg.addEventListener('click', (ev) => { if (ev.target === dlg) dlg.close(); });
    issueSheet = dlg;
  }
  const body = issueSheet.querySelector('#issue-sheet-body');
  body.innerHTML = `
    <form id="issue-form-sheet">
      <label class="field"><span>连接名称</span>
        <input id="issue-name" placeholder="如「我 Mac 上的助手」，不填按时间命名" autocomplete="off" /></label>
      <label class="field"><span>有效期</span>
        <input id="issue-exp" type="date" />
        <span class="field-hint">留空＝一直有效</span></label>
      <div class="issue-act">
        <button class="btn-primary" id="mcp-issue" type="submit">生成接入指令</button>
      </div>
      <div class="meta issue-note">指令里含令牌，只显示一次。这把连接只属于你，不会给任何额外权限。</div>
    </form>`;
  const form = body.querySelector('#issue-form-sheet');
  const btn = body.querySelector('#mcp-issue');
  form.onsubmit = async (ev) => {
    ev.preventDefault();
    const nameInput = body.querySelector('#issue-name');
    const expInput = body.querySelector('#issue-exp');
    btn.disabled = true;
    try {
      const payload = {};
      const nm = (nameInput.value || '').trim();
      if (nm) payload.connection_name = nm;
      const exp = (expInput.value || '').trim();
      if (exp) payload.expires_at = exp;
      const res = await apiSend('POST', '/v1/my/connections', payload);
      // 签发结果就地显示在弹窗里（令牌只出现这一次）。
      body.innerHTML = issueResultHtml(res);
      const copyBtn = body.querySelector('#issued-copy');
      if (copyBtn) copyBtn.onclick = () => copyIssuedToken(body, res.token);
      // ★ 2026-12-03 补：完整的接入指令原来**没有复制按钮**，
      //   只能手动拖选那一大段 markdown（弹窗里还有滚动条，选不全）。
      //   而这段指令的用途就是「整段贴给 AI」—— 手动拖选等于把最容易出错的一步留给用户。
      const copyInstr = body.querySelector('#issued-copy-instr');
      if (copyInstr) {
        copyInstr.onclick = async () => {
          const instr = body.querySelector('#issued-instr-text');
          const text = instr ? instr.textContent : '';
          copyInstr.disabled = true;
          try {
            await copyText(text, copyInstr);
          } finally { copyInstr.disabled = false; }
        };
      }
      const closeBtn = body.querySelector('#issued-close');
      if (closeBtn) closeBtn.onclick = () => issueSheet.close();
      // 连接清单也要刷新：刚签的这条要出现在列表里。
      apiCacheClear();
      loadMyConnections();
    } catch (e) {
      banner(e.message || '生成失败', 'err');
      btn.disabled = false;
    }
  };
  if (!issueSheet.open) {
    issueSheet.showModal();
    document.body.classList.add('sheet-open');
  }
  issueSheet.addEventListener('close', () => document.body.classList.remove('sheet-open'), { once: true });
}

/** 复制一段文字，并给出人话反馈。
 *
 *  为什么抽出来（2026-12-03）：复制这件事原来在三处各写一遍
 *  （我的页、员工详情、接入弹窗），每处都只做了一半：
 *  弹窗那份**连复制按钮都没有**，另外两处在剪贴板不可用时只是「帮你选中」——
 *  手机上选中一大段 markdown 基本做不到，等于没复制。
 *
 *  三级兜底，前一级失败才走下一级：
 *    ① navigator.clipboard（现代浏览器、且是 HTTPS）
 *    ② 临时 textarea + execCommand('copy')（老浏览器；iOS Safari 在这条上通常可用）
 *    ③ 都失败 → 选中文本 + 明确告诉用户「请手动复制」，**不假装成功**
 *
 *  @param btn 可选。给了就在成功时把按钮文案临时改成「已复制」，2 秒后还原——
 *             手机上 banner 在页面顶部，按钮在弹窗里，光靠 banner 用户看不到。
 */
async function copyText(text, btn) {
  const body = String(text == null ? '' : text);
  if (!body) { banner('没有可复制的内容。', 'err'); return false; }
  let ok = false;
  try {
    await navigator.clipboard.writeText(body);
    ok = true;
  } catch {
    // ① 失败：走 ②。安卓 WebView、部分非 HTTPS 场景会走到这里。
    const ta = document.createElement('textarea');
    ta.value = body;
    // 放在视口内但不可见：iOS 对 display:none 的元素不认 select()
    ta.style.cssText = 'position:fixed;top:0;left:0;opacity:0;pointer-events:none';
    ta.setAttribute('readonly', '');
    document.body.appendChild(ta);
    try {
      ta.select();
      ta.setSelectionRange(0, body.length);  // iOS 需要这一句才真的全选
      ok = document.execCommand('copy');
    } catch { ok = false; }
    document.body.removeChild(ta);
  }
  if (ok) {
    banner('已复制到剪贴板。', 'ok');
    if (btn) {
      const old = btn.textContent;
      btn.textContent = '已复制';
      btn.disabled = true;
      setTimeout(() => { btn.textContent = old; btn.disabled = false; }, 2000);
    }
    return true;
  }
  // ③ 都失败：选中可见文本让用户手动复制，并如实说清楚
  banner('浏览器不允许自动复制，已为你选中文字，请手动复制。', 'info');
  return false;
}

/** 签发结果。
 *
 *  ★ 2026-12-03 第二个修（Owner 问「令牌要单独复制吗」引出来的设计缺陷）：
 *    原来这里并排两个按钮 ——「复制令牌」和「复制完整接入指令」，
 *    而**完整接入指令里已经含令牌了**（`Authorization: Bearer <令牌>` 那一行）。
 *    于是人看着会以为要复制两样东西、然后按顺序贴两次。
 *
 *    实际上只该复制一样：那段完整指令。它已经带好了地址、传输方式、
 *    令牌、身份编号和四步操作，整段贴给 AI 就够。
 *
 *    为什么令牌还要单独显示：**它是只出现一次的凭据**，
 *    有人可能只想把它填进客户端已有的配置项（不经过 AI），
 *    或者需要单独存进密码管理器。所以留着，但降级成「备用」，
 *    并且明说「下面的完整指令里已经包含它，不用重复复制」。
 */
function issueResultHtml(res) {
  const identity = state.identity || {};
  const me = state.me || {};
  const boundName = me.name || me.login_name || identity.actor_id || '你';
  const boundKind = kindText(me.kind || 'human');
  const boundWs = (state.workstations || []).map((w) => w.name);
  // ★ 传参必须是令牌字符串，不是整个 res —— 传错会输出 [object Object]
  const instruction = res.token ? buildInstruction(res.token, identity) : '';
  return `
    <div class="banner ok" style="margin:0 0 12px">
      <div><strong>连接「${esc(res.connection_name || '')}」已签发</strong>。
      令牌只显示这一次，关掉就再也查不到了。</div>
      <div class="emp-facts" style="margin-top:8px">
        <div class="kv"><span>绑给谁</span><b>${esc(boundName)}（${esc(boundKind)}）</b></div>
        <div class="kv"><span>身份编号</span><b><code>${esc(identity.actor_id || res.actor_id || '')}</code></b></div>
        <div class="kv"><span>承担的工位</span><b>${boundWs.length ? boundWs.map(esc).join('、') : '还没有'}</b></div>
      </div>
    </div>
    ${instruction ? `
    <div class="card" style="margin:0 0 4px">
      <h3 style="margin:0 0 6px">把这段整段复制给 AI 工具</h3>
      <div class="meta">只要复制这一段就够了：地址、传输方式、令牌、身份编号和要做的事都在里面。</div>
      <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">
        <button class="btn-primary" id="issued-copy-instr" type="button">复制这段指令</button>
        <button class="btn-ghost" id="issued-close" type="button">我已贴好，关闭</button>
      </div>
      <pre class="pre" id="issued-instr-text"
           style="margin-top:10px;white-space:pre-wrap;word-break:break-word;max-height:340px;overflow:auto">${esc(instruction)}</pre>
    </div>
    <details class="fold" style="margin-top:12px">
      <summary>只想把令牌填进客户端配置（不走 AI）</summary>
      <div class="fold-body">
        <div class="meta">令牌是<b>只出现这一次</b>的凭据。上面的完整指令里已经包含它，
        不需要再单独复制一遍；下面留着是给需要单独填配置或存密码管理器的场景。</div>
        <pre class="pre" id="issued-token-text" style="word-break:break-all;margin-top:8px">${esc(res.token)}</pre>
        <div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">
          <button class="btn-ghost" id="issued-copy" type="button">复制令牌</button>
          <span class="meta">连接编号：<code>${esc(res.credential_id)}</code></span>
        </div>
      </div>
    </details>` : `
    <pre class="pre" id="issued-token-text" style="word-break:break-all">${esc(res.token)}</pre>
    <div class="meta">连接编号：<code>${esc(res.credential_id)}</code></div>
    <div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap">
      <button class="btn-primary" id="issued-copy" type="button">复制令牌</button>
      <button class="btn-ghost" id="issued-close" type="button">我已保存，关闭</button>
    </div>`}`;
}

/** 复制令牌。保留这个壳是为了不动老的调用点，实现统一走 copyText。 */
async function copyIssuedToken(scope, tokenText) {
  return copyText(tokenText);
}

async function loadMyConnections() {
  const box = $('#my-conn-box');
  if (!box) return;
  try {
    const data = await api('/v1/my/connections');
    state.myConnections = data;
    box.innerHTML = myConnectionsHtml(data);
    bindMyConnections(box);
    // 折叠标题上给一句**结论**：几条在用、几条已验证（规范 §1）。
    const sub = $('#conns-sub');
    if (sub) {
      sub.textContent = `在用 ${data.live_count} 条 · 已验证 ${data.verified_count} 条`;
    }
  } catch (e) {
    box.innerHTML = moduleFail('工具连接读取失败：' + (e.message || '连接失败'), 'myconn');
  }
}

function myConnectionsHtml(data) {
  const list = sortConnections(data.connections || []);
  if (!list.length) {
    return empty('你还没有签发过工具连接。上面「接入新工具」生成的接入指令，就是给 AI 工具用的。');
  }
  // UX16：**默认只显示有效连接**与验证状态。
  // 已撤销/已过期的是历史，折叠成计数后展开，不再反客为主淹没当前连接。
  // 判定与员工详情共用 isLiveConn / connTagClass：两处必须是同一套。
  const isLive = isLiveConn;
  const live = list.filter(isLive);
  const history = list.filter((c) => !isLive(c));
  const one = (c) => {
    const cls = connTagClass(c);
    return `
      <div class="conn-item">
        <div class="conn-head">
          <span class="t">${esc(c.connection_name || '未命名连接')}</span>
          <span class="tag ${cls}">${esc(selfConnStatusText(c.status))}</span>
        </div>
        <div class="conn-facts">
          <div class="fld">
            <div class="fld-k">签发</div>
            <div class="fld-v">${esc(fmtTime(c.issued_at))}${c.expires_at ? ` ｜ 到期 ${esc(String(c.expires_at).slice(0, 10))}` : ''}</div>
          </div>
          <div class="fld">
            <div class="fld-k">读取次数</div>
            <div class="fld-v">${c.activity ? `${c.activity} 次` : '尚未读取'}</div>
          </div>
        </div>
        ${c.revoked_at ? `<div class="meta">已于 ${esc(fmtTime(c.revoked_at))} 撤销</div>` : ''}
        <div class="meta" style="margin-top:var(--sp-2)">
          <span class="meta-k">连接编号</span>
          <span class="code-inline">${esc(c.credential_id)}</span>
        </div>
        ${isLive(c) ? `<div class="mt-2"><button class="btn-mini" type="button"
          data-my-conn-revoke="${esc(c.credential_id)}"
          data-my-conn-name="${esc(c.connection_name || '这条连接')}">撤销这条连接</button></div>` : ''}
      </div>`;
  };
  return `
    <div class="sum">
      <span class="sum-k">在用</span><span class="sum-v">${data.live_count} 条</span>
      <span class="sum-k">已验证</span><span class="sum-v">${data.verified_count} 条</span>
    </div>
    <div class="meta">这些连接属于<strong>你自己</strong>，用于你自己的 AI 工具；公司统一签发的连接在「员工管理」里。</div>
    ${live.length ? `<div class="conn-list">${live.map(one).join('')}</div>`
      : '<div class="meta" style="margin-top:8px">当前没有有效连接。</div>'}
    ${history.length ? `<details class="fold" style="margin-top:10px">
      <summary>历史连接（${history.length} 条，已撤销或已过期）</summary>
      <div class="fold-body"><div class="conn-list">${history.map(one).join('')}</div></div>
    </details>` : ''}`;
}

function bindMyConnections(box) {
  box.querySelectorAll('[data-my-conn-revoke]').forEach((b) => {
    b.onclick = async () => {
      const name = b.dataset.myConnName || '这条连接';
      // 撤销是不可逆操作，先讲清影响再问一次。
      const ok = window.confirm(
        `确定要撤销「${name}」吗？\n\n` +
        `撤销后这条连接立刻失效，正在用它的那台工具需要重新接入。\n` +
        `仅撤销该连接，不影响账号与其他连接。`);
      if (!ok) return;
      b.disabled = true;
      try {
        await apiSend('POST', `/v1/my/connections/${encodeURIComponent(b.dataset.myConnRevoke)}/revoke`);
        banner(`已撤销「${name}」。`, 'ok');
        await loadMyConnections();
      } catch (e) {
        banner(e.message, 'err');
        b.disabled = false;
      }
    };
  });
}

/** 还原从员工详情返回时的名单上下文（UX04）。
 *  展开状态、筛选、滚动位置、焦点行都回到进来之前的样子。 */
function restoreEmployeeListCtx() {
  const ctx = state.empReturnCtx;
  if (!ctx) return;
  state.empReturnCtx = null;
  // 主从结构（2026-11-27）：员工管理已经是「公司管理」子页的整块内容，
  // 不再有折叠面板要展开。从详情返回时把子页停在 company 即可。
  if (state.meSub !== 'company') {
    state.meSub = 'company';
    try { history.replaceState(null, '', '#/me/company'); } catch { /* 忽略 */ }
    renderMe(state.navTok);
  }
  if (ctx.filter && state.empFilter !== ctx.filter) {
    state.empFilter = ctx.filter;
    const box = document.querySelector('#emp-box');
    if (box) { box.innerHTML = employeesHtml(); bindEmployees(box); }
  }
  try {
    requestAnimationFrame(() => {
      window.scrollTo(0, ctx.scrollY || 0);
      if (ctx.focusId) {
        const rows = Array.from(document.querySelectorAll('[data-emp-open]'));
        const row = rows.find((x) => x.dataset.empOpen === ctx.focusId);
        if (row && row.focus) row.focus();
      }
    });
  } catch (e) { /* 忽略：还原失败不该挡住页面 */ }
}

// ---------------------------------------------------------------- 员工名单（管理员）

async function loadEmployees() {
  const box = $('#emp-box');
  try {
    const data = await api('/v1/employees');
    state.employees = data.employees || [];
    if (!state.empFilter) state.empFilter = 'active';
    // 员工详情页没有列表容器：只刷新数据，不画列表。
    if (!box) return;
    box.innerHTML = employeesHtml();
    bindEmployees(box);
  } catch (e) {
    if (!box) return;
    box.innerHTML = `<div class="small" style="color:var(--danger)">读取失败：${esc(e.message)}</div>`;
  }
}

const kindText = (k) => (k === 'agent' ? '独立 AI' : '真人');

function employeesHtml() {
  // 列表只留四列：姓名与类型、岗位分工、进行中任务、启用状态。整行进入详情。
  // 不再全员展开大量字段和按钮——那些在详情里分项编辑。
  const list = state.employees || [];
  const f = state.empFilter || 'active';
  const shown = f === 'all' ? list : list.filter((e) => (f === 'active' ? e.active : !e.active));
  // 登记表单改成弹窗（2026-11-27）：原来在列表顶上摊一个折叠表单，
  // 五六行输入框把员工名单挤到屏幕外，看不到「有谁」这件事本身。
  return `
    <div class="emp-toolbar">
      <div class="emp-filter" id="emp-filter" role="group" aria-label="员工状态筛选">
        <button class="chip ${f === 'active' ? 'is-active' : ''}" type="button" data-ef="active">启用中</button>
        <button class="chip ${f === 'stopped' ? 'is-active' : ''}" type="button" data-ef="stopped">已停用</button>
        <button class="chip ${f === 'all' ? 'is-active' : ''}" type="button" data-ef="all">全部</button>
        <span class="filter-note">${shown.length} 人</span>
      </div>
      <button class="btn-primary" type="button" data-emp-new>登记新员工</button>
    </div>
    <ul class="emp-list">${shown.map((e) => `
      <li class="emp-item">
        <button class="emp-row" data-emp-open="${esc(e.actor_id)}">
          <span class="emp-name">${avatarHtml(e.name, 'sm', e.has_avatar ? e.actor_id : '')}<span class="emp-name-txt">${esc(e.name)}</span> <span class="emp-kind">${kindText(e.kind)}</span></span>
          <span class="emp-role">${esc((e.workstations || []).map((w) => w.name).join('、') || '未分工位')}</span>
          <span class="emp-role">进行中 ${e.open_tasks === undefined ? '—' : e.open_tasks}</span>
          <span class="emp-state ${e.active ? 'on' : 'off'}">${e.active ? '启用中' : '已停用'}</span>
          <span class="caret">›</span>
        </button>
      </li>`).join('')}</ul>`;
}

/** 登记新员工的弹窗（2026-11-27）。表单搬进 dialog，列表保持清爽。 */
let empNewSheet = null;
function openEmpNewSheet() {
  if (!empNewSheet || !document.body.contains(empNewSheet)) {
    const dlg = document.createElement('dialog');
    dlg.className = 'sheet emp-new-sheet';
    dlg.setAttribute('aria-labelledby', 'emp-new-title');
    dlg.innerHTML = `
      <div class="sheet-head">
        <h2 id="emp-new-title">登记新员工</h2>
        <button class="sheet-close" type="button" aria-label="关闭">×</button>
      </div>
      <div class="sheet-body">
        <form id="emp-new">
          <label class="field"><span>姓名</span><input id="en-name" required /></label>
          <label class="field"><span>类型</span>
            <select id="en-kind"><option value="human">真人</option><option value="agent">独立 AI</option></select></label>
          <label class="field"><span>擅长（可选）</span><input id="en-cap" placeholder="文案与选题 / 数据整理" /></label>
          <label class="field"><span>登录名（真人必填）</span><input id="en-login" /></label>
          <label class="field"><span>初始密码（真人必填，至少 8 位）</span><input id="en-pw" type="password" /></label>
          <label class="field"><span>设为网页管理员</span>
            <span class="opt-row" style="border-bottom:0"><input id="en-admin" type="checkbox" />
              <span class="opt-t">可管理员工名单、签发连接与公司设置</span></span></label>
          <div class="issue-act" style="margin-top:14px">
            <button class="btn-primary" type="submit" id="en-go">登记</button>
            <button class="btn-ghost" type="button" data-emp-cancel>取消</button>
          </div>
        </form>
      </div>`;
    document.body.appendChild(dlg);
    dlg.querySelector('.sheet-close').onclick = () => dlg.close();
    const cancel = dlg.querySelector('[data-emp-cancel]');
    if (cancel) cancel.onclick = () => dlg.close();
    dlg.addEventListener('click', (ev) => { if (ev.target === dlg) dlg.close(); });
    empNewSheet = dlg;
  }
  if (!empNewSheet.open) {
    empNewSheet.showModal();
    document.body.classList.add('sheet-open');
  }
  empNewSheet.addEventListener('close', () => document.body.classList.remove('sheet-open'), { once: true });
  bindEmpNewForm(empNewSheet);
}

/** 登记表单的提交绑定（弹窗内）。重开弹窗不用重建 DOM，只是重绑一次。 */
function bindEmpNewForm(dlg) {
  const form = dlg.querySelector('#emp-new');
  if (!form) return;
  form.onsubmit = async (ev) => {
    ev.preventDefault();
    const kind = dlg.querySelector('#en-kind').value;
    const body = {
      name: dlg.querySelector('#en-name').value.trim(),
      kind,
      capability: dlg.querySelector('#en-cap').value.trim() || null,
      browser_admin: dlg.querySelector('#en-admin').checked,
    };
    if (kind === 'human') {
      body.login_name = dlg.querySelector('#en-login').value.trim();
      body.temp_password = dlg.querySelector('#en-pw').value;
    }
    const btn = dlg.querySelector('#en-go');
    btn.disabled = true;
    try {
      await apiSend('POST', '/v1/employees', body);
      banner('已登记。', 'ok');
      dlg.close();
      form.reset();
      await loadEmployees();
    } catch (e) {
      banner(e.message, 'err');
    } finally {
      btn.disabled = false;
    }
  };
}

// 员工详情：基本资料 / 岗位分工与项目权限 / 工具连接 三组，默认只读、分项编辑。
// 停用、重置密码、撤销连接这类有真实损失的动作统一收进「更多操作」，
// 并写清会影响谁。
async function renderEmployeeDetail(actorId, tok = state.navTok) {
  const emp = (state.employees || []).find((x) => x.actor_id === actorId);
  if (!emp) { location.hash = '#/me/company'; return; }
  // 先切页画骨架（2026-11-27）
  if (!commitView(tok, `${backBar('#/me/company', '返回员工名单')}${skeleton('员工详情', 5)}`, 'view')) return;
  // UX17：删除资格只挂在**详情接口**上（列表接口不给这个字段，
  // 免得给每个员工都查一遍 18 张引用表）。这里读一次详情拿判定。
  // 读不到就**不猜**：按钮保持可点，服务端最终校验会拒。
  try {
    const d = await api(`/v1/employees/${encodeURIComponent(actorId)}`);
    emp.deletable = d.deletable;
    emp.delete_blocked_by = d.delete_blocked_by || [];
  } catch (e) { /* 读不到就不给判定，服务端会兜底 */ }
  // 员工详情按**六件事**分区，不再是「基本资料 / 岗位分工 / 工具连接 / 更多操作」四块混排：
  // 资料 → 工位分配 → 项目权限 → AI 工具连接 → 账号管理 → 危险操作。
  // 每件事一个分区，各自有标题与说明，读的人不用猜哪块是什么。
  const accountState = !emp.login_name
    ? '独立 AI 员工，没有网页登录账号'
    : (emp.must_change_password ? '等待本人首次登录后修改初始密码' : '已启用，可正常登录');
  if (!commitView(tok, `
    ${backBar('#/me', '返回员工名单')}
    <div class="card" id="emp-detail">
      <div class="emp-detail-head">
        <div class="emp-detail-who">
          ${avatarHtml(emp.name, 'lg', emp.has_avatar ? emp.actor_id : '')}
          <div>
            <h2>${esc(emp.name)}</h2>
            <div class="meta">${kindText(emp.kind)}${emp.login_name ? ' · 登录名 ' + esc(emp.login_name) : ''}${emp.browser_admin ? ' · 网页管理员' : ''}</div>
          </div>
        </div>
        <div class="emp-state ${emp.active ? 'on' : 'off'}">${emp.active ? '启用中' : '已停用'}</div>
      </div>

      <section class="emp-sec">
        <h3 class="emp-sec-h">${icon('user')} 员工资料</h3>
        <div class="emp-facts">
          <div class="kv"><span>姓名</span><b>${esc(emp.name)}</b></div>
          <div class="kv"><span>类型</span><b>${kindText(emp.kind)}</b></div>
          <div class="kv is-wide"><span>擅长</span><b>${esc(emp.capability || '未填')}</b></div>
          <div class="kv"><span>进行中任务</span><b>${emp.open_tasks === undefined ? '—' : emp.open_tasks}</b></div>
          <div class="kv"><span>身份编号</span><b><code class="nowrap-anywhere">${esc(emp.actor_id)}</code></b></div>
        </div>
        <div class="emp-sec-act">
          <button class="btn-ghost" id="emp-basic-edit">修改资料</button>
        </div>
        <form id="emp-basic-form" hidden class="emp-form">
          <label class="field"><span>姓名</span><input id="eb-name" value="${esc(emp.name)}" /></label>
          <label class="field"><span>擅长</span><input id="eb-cap" value="${esc(emp.capability || '')}" /></label>
          <div class="mcp-actions">
            <button class="btn-primary" type="submit" id="eb-go">保存</button>
            <button class="btn-ghost" type="button" id="eb-cancel">取消</button>
          </div>
          <div class="emp-save-msg" id="emp-basic-msg"></div>
        </form>
      </section>

      <section class="emp-sec">
        <h3 class="emp-sec-h">${icon('layers')} 工位分配</h3>
        <div class="emp-sec-note">分配员工承担的工位，可多选（一个人可以兼多个工位）。</div>
        <div class="emp-ops" data-ops-ws="${esc(actorId)}">
          <div class="small muted">读取中…</div>
        </div>
      </section>

      <section class="emp-sec">
        <h3 class="emp-sec-h">${icon('cube')} 项目访问权限</h3>
        <div class="emp-sec-note">配置员工可访问的项目；具体操作仍受任务权限限制。</div>
        <div class="emp-ops" data-ops-pj="${esc(actorId)}">
          <div class="small muted">读取中…</div>
        </div>
      </section>

      <section class="emp-sec">
        <h3 class="emp-sec-h">${icon('plug')} AI 工具连接</h3>
        <div class="emp-ops" data-ops-conn="${esc(actorId)}">
          <div class="small muted">读取中…</div>
        </div>
      </section>

      <section class="emp-sec" id="emp-acct-sec">
        <h3 class="emp-sec-h">${icon('lock')} 账号管理</h3>
        <div class="emp-acct">
          <div class="emp-acct-row">
            <div class="emp-acct-txt">
              <div class="emp-acct-k">网页登录账号</div>
              <div class="emp-acct-v">${esc(accountState)}</div>
            </div>
            <div class="emp-acct-act">
              <button class="btn-ghost" type="button" data-emp-toggle="${esc(actorId)}" data-active="${emp.active}">
                ${emp.active ? '停用账号' : '重新启用'}</button>
            </div>
          </div>
          <div class="emp-acct-row">
            <div class="emp-acct-txt">
              <div class="emp-acct-k">重置登录密码</div>
              <div class="emp-acct-v">${emp.login_name
                ? '重置后这个人的所有设备登录立即失效，需要用新密码重新登录。'
                : '独立 AI 员工没有网页登录账号，不用重置密码。'}</div>
            </div>
            <div class="emp-acct-act">
              ${emp.login_name ? `
                <label class="field emp-pw-field"><span>新密码（至少 8 位）</span>
                  <input id="rp-${esc(actorId)}" type="password" autocomplete="new-password"
                         placeholder="留空表示不改" /></label>
                <button class="btn-ghost" type="button" data-emp-reset="${esc(actorId)}">重置密码</button>` : ''}
            </div>
          </div>
        </div>
        <div class="emp-sec-note">停用保留全部历史成果与审核记录，只收回访问能力；重新启用可以恢复。</div>
        <div class="emp-save-msg" id="emp-acct-msg">${state.empAcctMsg || ''}</div>
      </section>

      <section class="emp-sec">
        <h3 class="emp-sec-h">${icon('warning')} 危险操作</h3>
        <div class="emp-danger">
          <div class="emp-danger-title">删除员工</div>
          <div class="meta">只适用于<strong>误建且没有业务记录</strong>的员工。删除后从名单移除、账号与连接立即失效，
            系统保留必要的操作记录，<strong>不能再重新启用</strong>。已有任务、成果或审核记录的只能停用。</div>
          <div class="emp-danger-msg" id="emp-del-msg">${emp.deletable === false
            ? `<span class="rv-missing">这个员工已有业务记录，<strong>不能删除</strong>。
                 要收回访问能力请改用「停用」——停用只收回访问能力，历史成果与审核记录一条不丢。</span>`
            : (emp.deletable === true
              ? '<span class="ok-text">这个员工没有业务记录，可以删除。</span>'
              : '<span class="meta">正在核对删除资格…</span>')}</div>
          <div class="emp-danger-act">
            <button class="btn-danger" type="button" data-emp-delete="${esc(actorId)}"
              ${emp.deletable === false ? 'disabled title="有业务记录，不能删除；请改用停用"' : ''}>删除这个员工</button>
            ${emp.deletable === false
              ? '<button class="btn-ghost" type="button" data-jump="emp-acct-sec">去停用这个员工</button>' : ''}
          </div>
        </div>
      </section>
    </div>`, 'view')) return;

  const root = $('#emp-detail');
  const editBtn = $('#emp-basic-edit');
  const basicForm = $('#emp-basic-form');
  const basicMsg = $('#emp-basic-msg');
  if (editBtn && basicForm) {
    editBtn.onclick = () => { basicForm.hidden = false; editBtn.hidden = true; };
    $('#eb-cancel').onclick = () => { basicForm.hidden = true; editBtn.hidden = false; };
    basicForm.onsubmit = async (ev) => {
      ev.preventDefault();
      const go = $('#eb-go');
      go.disabled = true;
      if (basicMsg) basicMsg.innerHTML = '<span class="muted">保存中…</span>';
      try {
        await apiSend('PATCH', `/v1/employees/${actorId}`, {
          name: $('#eb-name').value.trim(),
          capability: $('#eb-cap').value.trim(),
        });
        state.employees = (state.employees || []).map((e) => (
          e.actor_id === actorId
            ? { ...e, name: $('#eb-name').value.trim(), capability: $('#eb-cap').value.trim() }
            : e));
        if (basicMsg) basicMsg.innerHTML = '<span class="ok-text">资料已更新。</span>';
        banner('资料已更新。', 'ok');
        basicForm.hidden = true;
        editBtn.hidden = false;
      } catch (e) {
        // 保存反馈落在**这一块里**，不是只飘一条全局提示：改的是哪块，
        // 反馈就该在那一块下面，不让人再找。
        if (basicMsg) basicMsg.innerHTML = `<span class="err-text">保存失败：${esc((e && e.message) || '未知错误')}</span>`;
      }
      go.disabled = false;
    };
  }

  bindEmployeeMore(root, actorId);
  // F2：删除禁用说明里的「去停用」入口，定位到「账号管理」那一节。
  bindJumpLinks(root);
  await loadEmployeeOps(root, actorId);

  // 删除与停用是两种不同动作。删除不可逆，先把影响讲清再问一次。
  const delBtn = root.querySelector('[data-emp-delete]');
  const delMsg = $('#emp-del-msg');
  if (delBtn) {
    delBtn.onclick = async () => {
      const ok = window.confirm(
        `确定要删除「${emp.name}」吗？\n\n` +
        `删除后这个员工会从名单移除，账号与连接立即失效，\n` +
        `并且不能再重新启用。系统只保留必要的操作记录。\n` +
        `如果他已经有任务、成果或审核记录，系统会拒绝删除，那时请改用「停用」。`);
      if (!ok) return;
      delBtn.disabled = true;
      if (delMsg) delMsg.innerHTML = '<span class="muted">正在检查能否删除…</span>';
      try {
        await apiSend('DELETE', `/v1/employees/${encodeURIComponent(actorId)}`);
        banner(`已删除「${emp.name}」。`, 'ok');
        location.hash = '#/me';
        await loadEmployees();
      } catch (e) {
        // 服务端会说明**具体是哪几类业务记录**挡住了删除。
        // 把这句话原样说清楚，不要只说「删除失败」。
        const msg = (e && e.message) || '删除失败';
        if (delMsg) delMsg.innerHTML = `<span class="err-text">${esc(msg)}</span>`;
        banner(msg, 'err');
        delBtn.disabled = false;
      }
    };
  }
}

// 员工详情里的分工与接入操作（R1）。展开时才读可分配工位/项目，
// 不在列表渲染时把几十个工位全拉一遍。
async function loadEmployeeOps(box, actorId) {
  // 详情页把「工位分配」「项目权限」「AI 工具连接」分成三块，各写各的宿主。
  const host = box.querySelector(`[data-ops-ws="${CSS.escape(actorId)}"]`);
  const pjHost = box.querySelector(`[data-ops-pj="${CSS.escape(actorId)}"]`);
  const connHost = box.querySelector(`[data-ops-conn="${CSS.escape(actorId)}"]`);
  if (!host) return;
  try {
    const [ws, pj] = await Promise.all([
      api('/v1/workstations/assignable'),
      api('/v1/projects/assignable'),
    ]);
    state.assignableWorkstations = ws.workstations || [];
    state.assignableProjects = pj.projects || [];
  } catch (e) {
    const failMsg = `<div class="small" style="color:var(--danger)">读取可分配数据失败：${esc(e.message)}</div>`;
    host.innerHTML = failMsg;
    if (pjHost) pjHost.innerHTML = failMsg;
    return;
  }
  const emp = (state.employees || []).find((x) => x.actor_id === actorId);
  if (!emp) return;
  const myWs = new Set((emp.workstations || []).map((w) => w.workstation_id));
  const myPj = new Set((emp.projects || []).map((p) => p.project_id));
  const wsAll = state.assignableWorkstations || [];
  const pjAll = state.assignableProjects || [];

  // 同名项目必须能分开看。真实创建时间优先，没有就给短编号——
  // 只靠名字，两条同名项目在勾选列表里根本分不出是哪一条。
  const nameCount = new Map();
  for (const p of pjAll) {
    const k = p.name || '';
    nameCount.set(k, (nameCount.get(k) || 0) + 1);
  }
  const projectLabel = (p) => {
    const dup = (nameCount.get(p.name || '') || 0) > 1;
    const short = shortProjectId(p.project_id);
    const date = p.created_at ? String(p.created_at).slice(0, 10) : '';
    if (!dup) return { main: p.name || '（未命名项目）', sub: '' };
    return { main: p.name || '（未命名项目）', sub: [date, `编号 ${short}`].filter(Boolean).join(' · ') };
  };

  // 已保存 / 待保存：勾选框改了但还没点保存时，页面必须说清楚。
  // 「已选 N 个」只说明**当前勾了几个**，不说明服务端已经是这样了；
  // 原来只有「已选 N 个」和一条「已有资格」胶囊，撤选之后胶囊还在，
  // 看起来像是「已经保存过」。
  // 这里以**服务端当前真实值**为基线，勾选与基线不一致就是「待保存」。
  const saveState = {
    ws: new Set(myWs),
    pj: new Set(myPj),
  };
  const refreshSaveState = () => {
    const upd = (key, attr, sel) => {
      const el = box.querySelector(`[data-${key}-state]`);
      if (!el) return;
      const base = saveState[key];
      const now = new Set([...box.querySelectorAll(sel)]
        .filter((x) => x.checked).map((x) => x.dataset[attr]));
      const n = [...now].filter((x) => !base.has(x)).length
        + [...base].filter((x) => !now.has(x)).length;
      if (!n) {
        el.textContent = '已保存';
        el.className = 'save-state ok';
      } else {
        el.textContent = `待保存（${n} 项变更）`;
        el.className = 'save-state pending';
      }
    };
    upd('ws', 'ws', '[data-ws]');
    upd('pj', 'pj', '[data-pj]');
  };

  host.innerHTML = `
    ${wsAll.length === 0 ? '<div class="meta">本公司还没有工位。</div>' : `
      <div class="opt-list">${wsAll.map((w) => `
        <label class="opt-row"><input type="checkbox" data-ws="${esc(w.workstation_id)}"
          ${myWs.has(w.workstation_id) ? 'checked' : ''} />
          <span class="opt-t">${esc(w.name)}</span>
        </label>`).join('')}</div>
      <div class="emp-sec-act">
        <span class="save-state ok" data-ws-state>已保存</span>
        <button class="btn-primary" data-ws-save="${esc(actorId)}">保存工位分配</button>
        ${myWs.size ? '<button class="btn-link" data-ws-clear="' + esc(actorId) + '">移除全部分配</button>' : ''}
      </div>
      <div class="emp-save-msg" data-ws-msg></div>`}`;

  if (pjHost) {
    pjHost.innerHTML = `
    ${pjAll.length === 0 ? '<div class="meta">还没有已发布的项目。</div>' : `
      <div class="pj-picker">
        <div class="pj-picker-head">
          <div class="searchbox pj-search">
            ${icon('search', 'ico')}
            <input id="pj-q" type="search" placeholder="搜索项目名称或编号" autocomplete="off" aria-label="搜索项目" />
          </div>
          <span class="pj-count" id="pj-count">已选 ${myPj.size} 个</span>
        </div>
        <div class="opt-list opt-scroll" id="pj-list">${pjAll.map((p) => {
          const lab = projectLabel(p);
          return `<label class="opt-row"><input type="checkbox" data-pj="${esc(p.project_id)}"
            ${myPj.has(p.project_id) ? 'checked' : ''} />
            <span class="opt-t">${esc(lab.main)}${lab.sub ? `<span class="opt-sub">${esc(lab.sub)}</span>` : ''}</span>
          </label>`;
        }).join('')}</div>
      </div>
      <div class="emp-sec-act">
        <span class="save-state ok" data-pj-state>已保存</span>
        <button class="btn-primary" data-pj-save="${esc(actorId)}">保存项目访问权限</button>
      </div>
      <div class="emp-save-msg" data-pj-msg></div>`}`;

    // UX15：项目选择要有搜索、已选计数和**有限高度**的列表，
    // 否则项目一多，这一区就变成要滚好几屏的长条。
    const pjQ = box.querySelector('#pj-q');
    const pjList = box.querySelector('#pj-list');
    const pjCount = box.querySelector('#pj-count');
    const syncCount = () => {
      const n = box.querySelectorAll('[data-pj]:checked').length;
      if (pjCount) pjCount.textContent = `已选 ${n} 个`;
    };
    if (pjQ && pjList) {
      pjQ.addEventListener('input', () => {
        const q = pjQ.value.trim().toLowerCase();
        pjList.querySelectorAll('.opt-row').forEach((row) => {
          const cb = row.querySelector('[data-pj]');
          const pid = cb ? String(cb.dataset.pj || '').toLowerCase() : '';
          const hit = !q || row.textContent.toLowerCase().includes(q) || pid.includes(q);
          row.style.display = hit ? '' : 'none';
        });
      });
    }
    box.querySelectorAll('[data-pj]').forEach((cb) => cb.addEventListener('change', syncCount));
    syncCount();
  }

  if (connHost) {
    // UX20｜按钮与文案说人话：这里生成的是**接入指令**，不是「签发一把连接」；
    // 连接凭据含敏感信息，只交给本人。
    const who = esc(emp.name || emp.actor_id || '该员工');
    // 2026-10-31 D 项：签发前就要看清**这把连接绑的是谁**——
    // 姓名、类型（真人／独立 AI）、承担的工位。
    // 管理员替别人签发时，这里显示的必须是**目标员工**，不是管理员自己。
    const wsNames = (emp.workstations || []).map((w) => esc(w.name)).filter(Boolean);
    const boundWho = `${who}（${kindText(emp.kind)}）`;
    connHost.innerHTML = `
    <div class="emp-sec-note">${
      emp.kind === 'human'
        ? '这个人的每一台工具各发一把连接，都属于他本人，不是新员工。'
        : '独立 AI 员工用自己的机器凭据执行。'}</div>
    <div class="emp-facts">
      <div class="kv"><span>这把连接绑给</span><b>${boundWho}</b></div>
      <div class="kv"><span>身份编号</span><b><code>${esc(emp.actor_id)}</code></b></div>
      <div class="kv"><span>承担的工位</span><b>${wsNames.length ? wsNames.join('、') : '还没有'}</b></div>
    </div>
    ${emp.active ? `
      <div class="emp-form">
        <label class="field field-narrow"><span>连接名称</span>
          <input id="cn-${esc(actorId)}" placeholder="如「笔记本 IDE」" autocomplete="off" /></label>
        <label class="field field-narrow"><span>到期时间（留空＝一直有效，用的时候再撤销）</span>
          <input id="ce-${esc(actorId)}" type="date" /></label>
        <div class="emp-sec-note">到期时间可以留空：留空＝一直有效，用的时候再撤销。
          只有你想让这把连接自动失效时才设（比如明天到期就选明天）；
          到期后这把连接自动失效，不影响本人网页登录。</div>
        <div class="emp-sec-act">
          <button class="btn-primary" data-conn-issue="${esc(actorId)}">生成接入指令</button>
        </div>
        <div class="emp-sec-note">生成后给出一段<strong>完整接入指令</strong>（地址、传输方式、认证头、身份编号）。
          这把连接以<strong>${boundWho}</strong>的身份访问该员工已获授权的内容；
          指令里含敏感连接信息，<strong>只交给本人使用</strong>，不要转发，也不要写进公开的地方。<br>
          <strong>连接名称只用来分辨是哪台工具</strong>（你自己起个好记的名字）；
          这把连接能访问什么，<strong>取决于这个员工的身份与项目授权</strong>，不取决于连接名称。</div>
      </div>` : '<div class="meta">已停用，不能再发连接。</div>'}
    <div data-conn-list>${connListHtml(emp, actorId)}</div>
    <div class="emp-save-msg" data-conn-msg></div>`;
  }

  // 勾选一变就更新「已保存 / 待保存」；基线在保存成功后刷新。
  box.querySelectorAll('[data-ws]').forEach((cb) => cb.addEventListener('change', refreshSaveState));
  box.querySelectorAll('[data-pj]').forEach((cb) => cb.addEventListener('change', refreshSaveState));
  refreshSaveState();

  const qs = (sel) => box.querySelector(sel);
  // 保存反馈落在**对应分区里**，不是只飘一条全局提示：
  // 改的是工位，反馈就该在工位这块下面；全局提示会被下一屏冲掉。
  const setMsg = (key, html) => {
    const el = box.querySelector(`[data-${key}-msg]`);
    if (el) el.innerHTML = html;
  };
  // 差集基线必须**在点击那一刻**从 state 取，不能用面板渲染时捕获的 emp。
  // 面板不整块重绘（否则会冲掉 U1 的一次性明文），所以闭包里的 emp 一直是
  // 首次渲染时的旧对象：连续操作两次时，第二次保存会拿旧基线算差集，
  // 典型表现是「刚新增的项再取消 → 提示没有变化 → 什么都没做」。
  const current = () =>
    (state.employees || []).find((x) => x.actor_id === actorId) || emp;

  // U3｜工位保存只发差集。原来是「先 revoke 全部，再 assign 想要的」，
  // 同一个工位也会 revoke(w1)→assign(w1)：两个请求之间执行资格中断，
  // 第二步一失败原分工就没了。无变化的工位一个字节都不该写。
  const save = qs('[data-ws-save]');
  if (save) save.onclick = async () => {
    save.disabled = true;
    const before = (current().workstations || []).map((w) => w.workstation_id);
    const want = new Set([...box.querySelectorAll('[data-ws]')].filter((x) => x.checked)
      .map((x) => x.dataset.ws));
    const added = [...want].filter((w) => !before.includes(w));
    const removed = before.filter((w) => !want.has(w));
    if (!added.length && !removed.length) {
      banner('工位分配没有变化，未做任何改动。', 'info');
      setMsg('ws', '<span class="muted">工位分配没有变化，未做任何改动。</span>');
      save.disabled = false;
      return;
    }
    let ok = true, failed = [];
    // 先取消、再新增：万一新增失败，被取消的那几个是真的取消了，
    // 但**没动过**的那些仍然有效，不会连坐。
    for (const w of removed) {
      try {
        await apiSend('POST', `/v1/employees/${actorId}/workstations/revoke`,
          { workstation_ids: [w] });
      } catch (e) {
        ok = false; failed.push(`${w} 取消失败`);
      }
    }
    if (added.length) {
      try {
        await apiSend('POST', `/v1/employees/${actorId}/workstations`,
          { workstation_ids: added });
      } catch (e) {
        ok = false; failed.push(`${added.join('、')} 新增失败：${e.message}`);
      }
    }
    // 失败时不报告整批成功：读回实际结果如实说
    const now = await readWorkstations(actorId);
    state.employees = (state.employees || []).map((e) => (
      e.actor_id === actorId ? { ...e, workstations: now } : e));
    // 保存成功后基线换成服务端真实值 → 状态回到「已保存」。
    saveState.ws = new Set(now.map((w) => w.workstation_id));
    refreshSaveState();
    const kept = now.map((w) => w.name || w.workstation_id);
    if (ok) {
      banner(`工位分配已保存：新增 ${added.length} 个、取消 ${removed.length} 个。当前：${kept.join('、') || '无'}`, 'ok');
      setMsg('ws', `<span class="ok-text">工位分配已保存：新增 ${added.length} 个、取消 ${removed.length} 个。当前：${esc(kept.join('、') || '无')}。</span>`);
    } else {
      banner(`部分操作未成功（${failed.join('；')}）。当前实际分工：${kept.join('、') || '无'}，未改动的分工保持有效。`, 'err');
      setMsg('ws', `<span class="err-text">部分操作未成功（${esc(failed.join('；'))}）。当前实际分工：${esc(kept.join('、') || '无')}，未改动的分工保持有效。</span>`);
    }
    save.disabled = false;
  };
  const clear = qs('[data-ws-clear]');
  if (clear) clear.onclick = async () => {
    // 批量移除是高影响操作：先说清对谁、涉及哪些工位，确认了再执行。
    // 旁边的「保存工位分工」是低风险编辑，不加确认。
    const who = (current().name || current().login_name || actorId);
    const names = (current().workstations || []).map((w) => w.name || w.workstation_id);
    if (!names.length) {
      banner('这个人当前没有承担任何工位，不用移除。', 'info');
      return;
    }
    const ok = window.confirm(
      `确定要移除「${who}」的全部分配吗？\n\n` +
      `会撤销这些工位（${names.join('、')}）。\n` +
      `撤销后这个人就不再是这些工位的承担人，历史记录保留。\n\n` +
      `本操作不影响他本人的账号和已签发的工具连接。`);
    if (!ok) return;
    clear.disabled = true;
    try {
      await apiSend('POST', `/v1/employees/${actorId}/workstations/revoke`,
        { workstation_ids: (current().workstations || []).map((w) => w.workstation_id) });
      banner(`已移除 ${who} 的全部分配（原：${names.join('、')}）。`, 'ok');
      await loadEmployees();
    } catch (e) {
      banner(e.message, 'err');
      clear.disabled = false;
    }
  };

  // U2｜项目保存只发差集，并对已勾选项**不写**。
  // 原来对所有仍勾选的项目都 POST role=member，而 add_project_member 的
  // ON CONFLICT DO UPDATE 会覆盖 role —— 于是「不改勾选只点保存」就把
  // owner/manager 降成 member。
  const psave = qs('[data-pj-save]');
  if (psave) psave.onclick = async () => {
    psave.disabled = true;
    const before = (current().projects || []).map((p) => p.project_id);
    const want = new Set([...box.querySelectorAll('[data-pj]')].filter((x) => x.checked)
      .map((x) => x.dataset.pj));
    const added = [...want].filter((p) => !before.includes(p));
    const removed = before.filter((p) => !want.has(p));
    if (!added.length && !removed.length) {
      banner('项目访问权限没有变化，既有角色保持原样。', 'info');
      setMsg('pj', '<span class="muted">项目访问权限没有变化，既有角色保持原样。</span>');
      psave.disabled = false;
      return;
    }
    let ok = true, failed = [];
    for (const p of removed) {
      try {
        await apiSend('POST', `/v1/projects/${p}/members/${actorId}/revoke`);
      } catch (e) {
        ok = false; failed.push(`${p} 取消失败：${e.message}`);
      }
    }
    for (const pid of added) {
      try {
        await apiSend('POST', `/v1/projects/${pid}/members`,
          { actor_id: actorId, role: 'member' });
      } catch (e) {
        ok = false; failed.push(`新增失败：${e.message}`);
      }
    }
    const now = await readProjects(actorId);
    state.employees = (state.employees || []).map((e) => (
      e.actor_id === actorId ? { ...e, projects: now } : e));
    saveState.pj = new Set(now.map((p) => p.project_id));
    refreshSaveState();
    if (ok) {
      banner(`项目访问权限已保存：新增 ${added.length} 个（普通成员）、取消 ${removed.length} 个。既有角色未被改动。`, 'ok');
      setMsg('pj', `<span class="ok-text">项目访问权限已保存：新增 ${added.length} 个（普通成员）、取消 ${removed.length} 个。既有角色未被改动。</span>`);
    } else {
      banner(`部分操作未成功（${failed.join('；')}）。当前实际权限：${now.map((p) => `${p.name}(${p.role})`).join('、') || '无'}。`, 'err');
      setMsg('pj', `<span class="err-text">部分操作未成功（${esc(failed.join('；'))}）。当前实际权限：${esc(now.map((p) => `${p.name}(${p.role})`).join('、') || '无')}。</span>`);
    }
    psave.disabled = false;
  };

  // U1｜一次性明文必须留到用户确认之后。
  // 原来设置完 conn-out.innerHTML 立刻 await loadEmployees()，
  // 而它会 box.innerHTML = employeesHtml() 整体重绘 —— 明文当场被抹掉，
  // 管理员来不及复制，之后又查不回来。
  const issue = qs('[data-conn-issue]');
  if (issue) issue.onclick = async () => {
    issue.disabled = true;
    // 连接名留空不该卡住人：自动按时间给一个名字。
    const name = qs(`#cn-${CSS.escape(actorId)}`).value.trim()
      || `连接 ${new Date().toLocaleString('zh-CN', { hour12: false })}`;
    // 到期时间用 <input type="date">，给出 2026-10-19 这种日期，
    // 服务端要带时区的 ISO，这里补成当天 23:59:59。
    const rawExp = qs(`#ce-${CSS.escape(actorId)}`).value.trim();
    const exp = rawExp ? new Date(rawExp + 'T23:59:59').toISOString() : null;
    try {
      const res = await apiSend('POST', `/v1/employees/${actorId}/connections`,
        { connection_name: name, expires_at: exp });
      // 明文只在这一刻出现一次。不写 localStorage、不进 URL、不进日志。
      // **不要在这里调 loadEmployees()**：它会重绘整个员工列表把这块冲掉。
      // 传身份进去：除了令牌，还给**完整接入指令**（地址/传输/认证/身份编号/四步），
      // 和「我的」页的「接入新工具」保持同一份说法。
      showIssuedToken(actorId, res, current());
      qs(`#cn-${CSS.escape(actorId)}`).value = '';
      setMsg('conn', '<span class="ok-text">连接已签发，明文令牌只显示一次，请立刻复制。</span>');
      // 列表状态局部更新：在原 DOM 上改那一条，不整块重绘。
      await refreshEmployeeRow(actorId, res);
      // **签发成功后这一区的状态要补齐**：原来按钮一直是禁用的、连接列表也不刷新，
      // 表现为「刚签完就卡住」——既看不到刚签的那把，也不能接着签第二把。
      issue.disabled = false;
      const fresh = current();
      const listBox = connHost.querySelector('[data-conn-list]');
      if (listBox && fresh) {
        listBox.innerHTML = connListHtml(fresh, actorId);
        bindConnRevoke(listBox, setMsg);
      }
    } catch (e) {
      const msg = (e && e.message) || '签发失败';
      setMsg('conn', `<span class="err-text">签发失败：${esc(msg)}</span>`);
      banner(msg, 'err');
      issue.disabled = false;
    }
  };
  // 撤销按钮统一走 bindConnRevoke：撤销后要把这一区的清单就地重画
  // （只刷新员工名单的话，详情页里的连接清单还是撤销前的样子）。
  const connListBox = box.querySelector('[data-conn-list]');
  if (connListBox) bindConnRevoke(connListBox, setMsg);
}

// U1 的展示区独立于员工列表：列表整体重绘也不会把它冲掉。
// 明确「已保存并关闭」才清除；离开页面（hash 变化）时也清除，
// 保证明文不会一直挂在屏幕上。不做任何持久化。
function showIssuedToken(actorId, res, identity) {
  let panel = $('#issued-token-box');
  if (!panel) {
    panel = document.createElement('div');
    panel.id = 'issued-token-box';
    // 插在「员工名单」那张卡片**之前**，让它一眼可见。
    // 注意别拿 #emp-box 直接当锚点：它嵌在卡片 div 里，不是 #view 的直接子节点，
    // insertBefore 会抛 NotFoundError，然后被外层 try 的 catch 吞掉，
    // 表现就是「点了签发什么都没发生」。
    const empBox = $('#emp-box');
    const card = empBox ? empBox.closest('.card') : null;
    const main = $('#view');
    if (card && card.parentNode) card.parentNode.insertBefore(panel, card);
    else if (main) main.appendChild(panel);
  }
  panel.dataset.actor = actorId;
  // 2026-10-31 D 项：结果区域也要说清**这把连接绑的是谁**。
  // 管理员替别人签发时，这里显示**目标员工**（不是管理员自己）——
  // 否则看的人会以为这把连接是管理员的。
  // 注意：形参就叫 identity，这里不能再声明同名常量（会 SyntaxError 让整页崩掉）。
  const bound = identity || {};
  const boundName = bound.name || bound.login_name || bound.actor_id || '该员工';
  const boundKind = bound.kind === 'agent' ? '独立 AI 员工' : '真人';
  const boundWs = (bound.workstations || []).map((w) => w.name).filter(Boolean);
  // 完整接入指令：光给一串令牌，管理员/本人还得自己把地址、传输、认证拼进客户端。
  // 员工详情里的「签发连接」原来只给令牌（本人页给的是完整指令），两边不一致。
  // 这次统一：给了身份就给完整指令（含地址、传输、令牌、身份编号与四步自检）。
  const instruction = (bound && res.token) ? buildInstruction(res.token, bound) : '';
  panel.innerHTML = `
    <div class="banner ok" style="margin:12px 0">
      <div><strong>连接「${esc(res.connection_name || '')}」已签发。令牌只显示这一次</strong>，
      关掉或离开本页后就再也查不到了。</div>
      <div class="emp-facts" style="margin-top:8px">
        <div class="kv"><span>绑给谁</span><b>${esc(boundName)}（${esc(boundKind)}）</b></div>
        <div class="kv"><span>身份编号</span><b><code>${esc(identity.actor_id || res.actor_id || '')}</code></b></div>
        <div class="kv"><span>承担的工位</span><b>${boundWs.length ? boundWs.map(esc).join('、') : '还没有'}</b></div>
      </div>
    </div>
    ${instruction ? `
    <div class="card" style="margin:12px 0">
      <h2>把这段整段复制给 AI 工具</h2>
      <div class="body">只要复制这一段就够了：地址、传输方式、令牌、身份编号和要做的事都在里面。</div>
      <div class="mt-2">
        <button class="btn-primary" id="issued-copy-instruction">复制这段指令</button>
        <button class="btn-ghost" id="issued-close">我已贴好，关闭</button>
      </div>
      <pre class="pre" id="issued-instruction-text" style="white-space:pre-wrap;word-break:break-word;margin-top:10px">${esc(instruction)}</pre>
    </div>
    <details class="fold" style="margin:12px 0">
      <summary>只想把令牌填进客户端配置（不走 AI）</summary>
      <div class="fold-body">
        <div class="meta">令牌是<b>只出现这一次</b>的凭据。上面的完整指令里已经包含它，
        不需要再单独复制一遍；下面留着是给需要单独填配置或存密码管理器的场景。</div>
        <pre class="pre" id="issued-token-text" style="word-break:break-all;margin-top:8px">${esc(res.token)}</pre>
        <div class="mt-2">
          <button class="btn-ghost" id="issued-copy">复制令牌</button>
          <span class="meta">连接编号：<code>${esc(res.credential_id)}</code></span>
        </div>
      </div>
    </details>` : `
    <pre class="pre" id="issued-token-text" style="word-break:break-all">${esc(res.token)}</pre>
    <div class="meta">连接编号：<code>${esc(res.credential_id)}</code></div>
    <div class="mt-2">
      <button class="btn-primary" id="issued-copy">复制令牌</button>
      <button class="btn-ghost" id="issued-close">我已保存，关闭</button>
    </div>`}`;
  $('#issued-copy').onclick = async () => {
    await copyText($('#issued-token-text').textContent, $('#issued-copy'));
  };
  const copyInstruction = $('#issued-copy-instruction');
  if (copyInstruction) {
    copyInstruction.onclick = async () => {
      await copyText($('#issued-instruction-text').textContent, copyInstruction);
    };
  }
  $('#issued-close').onclick = () => {
    panel.innerHTML = '';
    panel.dataset.actor = '';
    banner('展示已关闭。令牌此后无法再查询。', 'info');
  };
  panel.scrollIntoView({ block: 'nearest' });
}

async function readWorkstations(actorId) {
  const d = await api(`/v1/employees/${actorId}`);
  return d.workstations || [];
}

async function readProjects(actorId) {
  const d = await api(`/v1/employees/${actorId}`);
  return d.projects || [];
}

// 只把列表里那一条员工的连接摘要就地改掉，不动整个列表，
// 也就不会碰掉上面那块一次性明文展示区。
async function refreshEmployeeRow(actorId, issued) {
  try {
    const d = await api(`/v1/employees/${actorId}`);
    state.employees = (state.employees || []).map((e) => (
      e.actor_id === actorId ? { ...e, ...d } : e));
    const line = document.querySelector(`[data-conn-line="${CSS.escape(actorId)}"]`);
    if (line) {
      const conns = d.connections || [];
      line.textContent = conns.length === 0 ? '无'
        : conns.map((c) => `${c.connection_name || '未命名'}(${c.status})`).join('、');
    }
  } catch {
    /* 摘要刷新失败不掩盖已签发的事实；一次性明文仍在展示区 */
  }
}

function bindEmployees(box) {
  // 启用/停用筛选：只改客户端视图，不重新拉名单。
  box.querySelectorAll('[data-ef]').forEach((b) => {
    b.onclick = () => {
      state.empFilter = b.dataset.ef;
      box.innerHTML = employeesHtml();
      bindEmployees(box);
    };
  });
  // 「登记新员工」按钮：打开弹窗，不在列表里摊表单。
  const newBtn = box.querySelector('[data-emp-new]');
  if (newBtn) newBtn.onclick = () => openEmpNewSheet();

  box.querySelectorAll('[data-emp-toggle]').forEach((b) => {
    b.onclick = async () => {
      const id = b.dataset.empToggle;
      const next = b.dataset.active !== 'true';
      // 停用有真实损失（这个人立刻接不了任务、进不了项目），确认一次。
      // 重新启用没有损失，不加弹窗——不是每一步都要拦一下。
      if (!next && !window.confirm('停用后这个人立刻接不了任务、进不了项目，历史成果保留。确定停用？')) return;
      b.disabled = true;
      try {
        await apiSend('PATCH', `/v1/employees/${id}`, { active: next });
        banner(next ? '已重新启用。' : '已停用，历史成果保留。', 'ok');
        await loadEmployees();
      } catch (e) {
        banner(e.message, 'err');
        b.disabled = false;
      }
    };
  });

  box.querySelectorAll('[data-emp-reset]').forEach((b) => {
    b.onclick = async () => {
      const id = b.dataset.empReset;
      const pw = (box.querySelector(`#rp-${id}`) || {}).value || '';
      // 重置会立刻撤销这个人所有设备的登录，属于撤权动作，确认一次。
      if (pw && !window.confirm('重置后这个人所有设备的登录会立刻失效。确定重置？')) return;
      b.disabled = true;
      try {
        await apiSend('POST', `/v1/employees/${id}/password`, { new_password: pw });
        banner('密码已重置，该账号的登录已全部撤销。', 'ok');
        await loadEmployees();
      } catch (e) {
        banner(e.message, 'err');
        b.disabled = false;
      }
    };
  });
}

// 员工详情页「账号管理」里的动作：停用与重置密码。
// 单独抽出来是因为详情页不在列表容器里，绑定和刷新路径都不同。
// 反馈放在**账号管理这一块里面**（state.empAcctMsg → 重画时带回去），
// 不只飘一条会被下一屏冲掉的全局提示。
function bindEmployeeMore(root, actorId) {
  const toggle = root.querySelector(`[data-emp-toggle="${CSS.escape(actorId)}"]`);
  if (toggle) toggle.onclick = async () => {
    const next = toggle.dataset.active !== 'true';
    // 停用有真实损失（这个人立刻接不了任务、进不了项目），确认一次。
    // 重新启用没有损失，不加弹窗——不是每一步都要拦一下。
    if (!next && !window.confirm('停用后这个人立刻接不了任务、进不了项目，历史成果保留。确定停用？')) return;
    toggle.disabled = true;
    try {
      await apiSend('PATCH', `/v1/employees/${actorId}`, { active: next });
      banner(next ? '已重新启用。' : '已停用，历史成果保留。', 'ok');
      state.empAcctMsg = next
        ? '<span class="ok-text">已重新启用，这个人可以正常接活和进项目。</span>'
        : '<span class="ok-text">已停用：这个人暂时接不了任务、进不了项目，历史成果与审核记录全部保留。</span>';
      await loadEmployees();
      await renderEmployeeDetail(actorId);
    } catch (e) {
      const msg = (e && e.message) || '操作失败';
      banner(msg, 'err');
      state.empAcctMsg = `<span class="err-text">${esc(msg)}</span>`;
      toggle.disabled = false;
    }
  };

  const reset = root.querySelector(`[data-emp-reset="${CSS.escape(actorId)}"]`);
  if (reset) reset.onclick = async () => {
    const pw = (root.querySelector(`#rp-${CSS.escape(actorId)}`) || {}).value || '';
    // 重置会立刻撤销这个人所有设备的登录，属于撤权动作，确认一次。
    if (pw && !window.confirm('重置后这个人所有设备的登录会立刻失效。确定重置？')) return;
    reset.disabled = true;
    try {
      await apiSend('POST', `/v1/employees/${actorId}/password`, { new_password: pw });
      banner('密码已重置，该账号的登录已全部撤销。', 'ok');
      state.empAcctMsg = '<span class="ok-text">密码已重置，这个账号在所有设备上的登录已全部撤销，需要用新密码重新登录。</span>';
      await loadEmployees();
      await renderEmployeeDetail(actorId);
    } catch (e) {
      const msg = (e && e.message) || '重置失败';
      banner(msg, 'err');
      state.empAcctMsg = `<span class="err-text">${esc(msg)}</span>`;
      reset.disabled = false;
    }
  };
}

// ---------------------------------------------------------------- 路由

function parseHash() {
  const h = (location.hash || '#/home').replace(/^#\/?/, '');
  // 允许轻量深链接参数（如 #/me?open=plan）：name 不吞 query，参数单独返回。
  const [pathPart, queryPart = ''] = h.split('?');
  const [name, id] = pathPart.split('/');
  const query = {};
  for (const pair of queryPart.split('&')) {
    if (!pair) continue;
    const [k, v = ''] = pair.split('=');
    query[k] = decodeURIComponent(v);
  }
  return { name: name || 'home', id, query };
}

async function route() {
  if (!state.authed) { location.hash = '#/login'; renderLogin(); return; }
  // 导航序号：这次导航领一个号。**过期导航不许碰 DOM**——
  // 旧页面的异步渲染晚于新页面完成时，会把新页面盖回旧页面
  // （实测：加载后 1 秒内进「公司配置」，正文却还是首页内容）。
  // 闸门见 commitView：落在实际提交处，不只是 await 之后。
  const tok = ++navSeq;
  state.navTok = tok;
  banner('');
  // 站得住的提示要在清空之后立刻放回来：条件还成立就别让它消失。
  if (state.notice) banner(state.notice.msg, state.notice.kind);
  const { name, id, query } = parseHash();
  // 初始密码状态下只有「我的」可用，其他入口直接送回去，
  // 免得点了才报「请先修改初始密码」，看起来像坏了。
  if (state.me?.must_change_password && name !== 'me') {
    location.hash = '#/me';
    setNotice('你还在用初始密码，请先在「我的」里改成自己的密码。', 'info');
    return;
  }
  try {
    // 首页看板用的是另一套容器（.board-wrap），其余页面用 .view。
    // 切页时先归位，避免上一页的容器样式漏到下一页。
    if (!commitViewClass(tok, 'view')) return;

    /* 先切页、再加载（2026-11-27 第二次修）。
     *
     * 上一轮我把骨架加进了各 render 函数内部，但这个 route() 的调度顺序
     * 没改：「我的」页在调 renderMe 之前还要串行等两个接口
     * （/v1/workstations/mine 与 /v1/help/guide），那段时间屏幕上
     * 还是**上一页的内容**——所以看起来点了导航要等一秒才动。
     *
     * 现在把「立刻画骨架」提前到 route 层：认出路由名就先画一屏占位，
     * 之后的接口等待都发生在新页面上，人一眼就能看到"已经切过去了"。
     * 各 render 函数内部原有的骨架保持不变（它们是二次保险，不会重复伤人）。
     */
    const SKEL = {
      home: ['首页', 4], projects: ['项目', 5], tasks: ['任务', 6],
      knowledge: ['知识库', 5],
      me: ['我的', 4], setup: ['公司设置', 4],
    };
    // 旧链接兼容（2026-12-03 合并后，这两个一级页已经并走了）：
    //   #/inbox    → 通知入口
    //   #/templates → 「项目」中的模板页
    // 直接把 hash 改回去，**不留一个空白页** —— 人手里可能有旧书签。
    if (name === 'inbox') { location.replace('#/home'); openNotificationCenter(); return; }
    if (name === 'templates') { location.replace('#/projects?view=templates'); return; }
    if (name === 'me' && id === 'personal') {
      if (!canUsePersonalSpace()) { location.replace('#/me'); return; }
      location.replace(query.section === 'todos' ? '#/tasks?view=personal' : '#/knowledge?scope=personal');
      return;
    }
    const sk = id
      ? (name === 'projects' ? ['项目详情', 5]
        : name === 'tasks' ? ['任务详情', 5]
          : name === 'employees' ? ['员工详情', 5] : null)
      : SKEL[name];
    if (sk) commitView(tok, skeleton(sk[0], sk[1]), 'view');

    /* 导航高亮必须和骨架**同一帧**落下（2026-11-27）。
       原来 setActive 分散在各个分支里、且在 await 之后才执行，
       于是点了导航先是内容不变、高亮也不变，等接口回来才一起变。
       现在先按路由名把高亮定好，再进分支。 */
    const ACTIVE_OF = {
      home: 'home', projects: 'projects', tasks: 'tasks',
      knowledge: 'knowledge',
      me: 'me', setup: 'me', employees: 'me',
    };
    if (ACTIVE_OF[name]) setActive(ACTIVE_OF[name]);

    if (name === 'home') { await renderHome(tok); }
    else if (name === 'projects' && id) { await renderProjectDetail(id, tok); }
    else if (name === 'projects' && query.view === 'templates') { await renderProjectTemplates(tok); }
    else if (name === 'projects') { await renderProjects(tok); }
    else if (name === 'tasks' && id) { await renderTaskDetail(id, tok); }
    else if (name === 'tasks' && query.view === 'personal' && canUsePersonalSpace()) { renderTaskPersonalTodos(tok); }
    else if (name === 'tasks') { await renderTasks(tok); }
    else if (name === 'knowledge') { await renderKnowledge(tok); }
    else if (name === 'employees' && id) {
      // 直接打开/刷新详情页时员工名单还没拉过，renderEmployeeDetail 找不到人
      // 就把人弹回名单页。进详情前先把名单读出来。
      if (!state.employees || !state.employees.length) await loadEmployees();
      await renderEmployeeDetail(id, tok);
    }
    else if (name === 'setup') {
      // 从导航进来时按服务端的 next_step 走（缺项驱动的下一步），
      // 不要用上一次留在内存里的那一步，否则改完状态再进来会停在旧地方。
      // 向导内部的步骤条点击不走这里，state.setupStep 会保留。
      state.setupStep = null;
      await renderSetup(tok);
    }
    else if (name === 'me') {
      // 子页（2026-11-27 主从结构）：#/me/tools、#/me/duty、#/me/account、#/me/company。
      // 不传就是 tools；未知值退回 tools，不报错。
      const ME_SUBS = ['tools', 'duty', 'account', 'company'];
      state.meSub = ME_SUBS.includes(id) ? id : 'tools';
      /* 这两个接口**并行**读，原来是一个接一个 await（串行）：
         /v1/workstations/mine 大约 5ms、/v1/help/guide 大约 3ms，
         本身不慢，但串行叠加在网络往返上就是双份 RTT。
         改并行后只花一次往返的时间（2026-11-27）。 */
      state.workstationsError = null;
      await Promise.all([
        api('/v1/workstations/mine')
          .then((r) => { state.workstations = r.workstations || []; })
          .catch((e) => {
            // 读工位失败**不能**说成「你没有承担任何工位」——那是把网络或
            // 权限错误伪装成空数据。明确记下失败，页面给只读重试入口。
            state.workstations = [];
            state.workstationsError = (e && e.message) ? e.message : '读取失败';
          }),
        api('/v1/help/guide')
          .then((g) => { state.guideVersion = g.version || ''; })
          .catch(() => { state.guideVersion = ''; }),
      ]);
      renderMe(tok);
      // 深链接：#/me?open=plan 等——从项目页/首页一步到对应分区，并滚动到入口。
      // 只展开已存在的分区，参数非法时保持默认折叠，不影响正常进入「我的」。
      if (query && query.open && /^[a-z-]+$/.test(query.open)) {
        // 旧 #/me?open=plan 不再展开已移除的工作区：计划归项目页，知识确认归知识区。
        const sec = document.getElementById('sec-' + query.open);
        if (sec && sec.id !== 'sec-plan') {
          sec.hidden = false;
          sec.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
      }
    }
    else { location.hash = '#/home'; }
    // 渲染完成后再落滚动位置：一级切页落首屏，从详情返回落回原位置。
    // **过期导航不落滚动**——否则旧页面会把新页面的滚动位置也带走。
    if (navCurrent(tok)) applyScroll();
    // 首页「待我确认」跨页跳入：上面所有滚动结束后，最后定位候选卡。
    if (kpPendingLocate && navCurrent(tok)) {
      kpPendingLocate = false;
      const card = document.getElementById('kp-card');
      const zone = card || document.getElementById('me-knowledge-zone');
      if (zone) {
        const y = Math.max(0, window.scrollY + zone.getBoundingClientRect().top);
        window.scrollTo(0, y);
        requestAnimationFrame(() => {
          const d = zone.getBoundingClientRect().top;
          if (Math.abs(d) > 6) window.scrollTo(0, Math.max(0, window.scrollY + d));
        });
      }
    }
  } catch (e) {
    // 过期导航**不弹错误、不改登录态、不碰 DOM**：那已经不是当前这一屏的事了。
    if (!navCurrent(tok)) return;
    if (e.code === 'UNAUTHORIZED' || e.status === 401) {
      localStorage.removeItem(TOKEN_KEY);
      state.authed = false; state.me = null;
      renderLogin('登录已过期，请重新登录。', tok);
      return;
    }
    banner(e.message, 'err');
    commitView(tok, `<div class="card"><h2>读取失败</h2><div class="muted">${esc(e.message)}</div></div>`);
  }
}

function setActive(name) {
  state.view = name;
  updateNotificationBadge();
  document.querySelectorAll('.tab, .tabbar-btn').forEach((b) => {
    const on = b.dataset.view === name;
    b.classList.toggle('is-active', on);
    if (b.classList.contains('tab')) b.setAttribute('aria-selected', on ? 'true' : 'false');
    else if (on) b.setAttribute('aria-current', 'page');
    else b.removeAttribute('aria-current');
  });
}

/* ============================================================
 * v1.0.7 公司首次使用初始化向导
 *
 * 六步：公司信息 → 登记员工 → 安排工位 → 总控与接入 → 检查准备 → 完成。
 *
 * 三条硬约束在前端也守一遍（但**真正的保证在服务端**，前端只是体验）：
 * - 重复点击不重复建：员工登记带一个**稳定**的操作编号，成功前不换号；
 *   工位模板按 template_key 幂等。
 * - 进度可保存、可回头改：每步的完成状态写在服务端，刷新/退出后可继续。
 * - 「已签发连接」不等于「已接通」：验证状态只读服务端的真实判定，
 *   前端不自己算、不显示「已连接」这种话。
 * ============================================================ */

const SETUP_STEPS = [
  { key: 'company', label: '公司信息' },
  { key: 'employees', label: '登记员工' },
  { key: 'workstations', label: '安排工位' },
  { key: 'lead', label: '总控与接入' },
  { key: 'verify', label: '检查准备' },
  { key: 'finish', label: '完成' },
];

const CONN_STATUS_TEXT = {
  verified: '已接通（每条有效连接都真的动过手）',
  issued_unverified: '有连接还没验证',
  not_connected: '还没接入',
};

// 单条连接自己的状态。产品现在按 credential_id 逐条判，
// 不再让同一身份下任意一条连接动过手就替其他连接背书。
const CONN_ONE_TEXT = {
  verified: '已验证',
  issued_unverified: '待验证',
  revoked: '已撤销',
  expired: '已过期',
};

function setupStepInfo(st, key) {
  return (st.steps || []).find((s) => s.step === key) || { step: key, done: false };
}

function setupStepper(st) {
  const cur = state.setupStep;
  const idx = SETUP_STEPS.findIndex((s) => s.key === cur);
  const prev = idx > 0 ? SETUP_STEPS[idx - 1] : null;
  const next = idx >= 0 && idx < SETUP_STEPS.length - 1 ? SETUP_STEPS[idx + 1] : null;
  const curLabel = idx >= 0 ? SETUP_STEPS[idx].label : '';
  // UX12：形状**只画在 button 自己身上**（单层语义按钮）。
  // 原来边框画在 <li> 上、<button> 完全没有样式 → 浏览器默认灰底方框
  // 套在胶囊里（PC 与 320 手机都看到）。
  const items = SETUP_STEPS.map((s, i) => {
    const info = setupStepInfo(st, s.key);
    // 当前步**同时**已完成时两个 class 都要有：
    // 只挂 is-done 会让「你正在看哪一步」完全看不出来（实测第 5 步就丢了当前标记）。
    const cls = [s.key === cur ? 'is-current' : '', info.done ? 'is-done' : '']
      .filter(Boolean).join(' ');
    const isCur = s.key === cur;
    // 当前步另外给 aria-current="step"：颜色之外还有一条**语义**线索，
    // 不让「当前步」只靠绿色/蓝色区分。
    return `<li><button type="button" class="setup-step ${cls}" data-setup-step="${s.key}"`
      + `${isCur ? ' aria-current="step"' : ''}>`
      + `<span class="n">${i + 1}</span><span class="lb">${esc(s.label)}</span>`
      + `${info.done ? '<span class="ok" aria-label="已完成">✓</span>' : ''}</button></li>`;
  }).join('');
  // 手机：紧凑步骤摘要 + 上下步切换。**不与六步列表同时出现**，
  // 免得两套边框叠在一起。
  const navBtn = (attr, key, label) => (key
    ? `<button class="setup-stepbar-nav" type="button" ${attr}="${esc(key)}">${label}</button>`
    : `<button class="setup-stepbar-nav" type="button" disabled>${label}</button>`);
  const bar = `
    <div class="setup-stepbar">
      <div class="setup-stepbar-txt">第 <b>${idx + 1}</b> / ${SETUP_STEPS.length} 步 · ${esc(curLabel)}</div>
      <div class="setup-stepbar-navs">
        ${navBtn('data-setup-prev', prev && prev.key, '上一步')}
        <select class="setup-stepbar-sel" id="setup-step-jump" aria-label="跳到某一步">
          ${SETUP_STEPS.map((s, i) => `<option value="${esc(s.key)}"${s.key === cur ? ' selected' : ''}>${i + 1}. ${esc(s.label)}</option>`).join('')}
        </select>
        ${navBtn('data-setup-next', next && next.key, '下一步')}
      </div>
    </div>`;
  return `<ol class="setup-steps">${items}</ol>${bar}`;
}

/** 同名项目要能分开看时用的**真实短编号**。
 *
 *  取 project_id 的末 6 位，再去掉开头的分隔符
 * （'proj-ui-11' → 'ui-11'，不带一个孤零零的短横线）。
 * 只在**真的有同名**的项目上出现，不给整张列表都加编号。 */
function shortProjectId(projectId) {
  return String(projectId || '').slice(-6).replace(/^[^0-9A-Za-z]+/, '');
}

function setupEmpRow(e) {
  const kind = e.kind === 'agent' ? '独立 AI' : '真人';
  return `<li><div class="t">${esc(e.name)}</div>`
    + `<div class="meta">${kind} ｜ 编号 <code>${esc(e.actor_id)}</code></div></li>`;
}

/** 把工位卡上**改过但还没保存**的内容收进草稿。

 * 为什么必须每次重画前都收一次：
 * 「保存 A 卡」会重画整个向导，重画就把 B 卡上刚改的职责/标准/承担人冲掉了——
 * 老板辛辛苦苦改的内容无声消失，还以为是保存了。
 * 所以：重画之前先把当前 DOM 上的值抓进草稿，重画时用草稿回填。 */
function captureSetupDraft() {
  const cards = document.querySelectorAll('.setup-tpl');
  if (!cards.length) return;
  state.setupDraft = state.setupDraft || {};
  cards.forEach((card) => {
    const key = card.dataset.tpl;
    const get = (f) => { const el = card.querySelector(`[data-f="${f}"]`); return el ? el.value : ''; };
    const holders = Array.from(card.querySelectorAll('[data-holder]'))
      .filter((c) => c.checked).map((c) => c.dataset.holder);
    state.setupDraft[key] = {
      name: get('name'),
      responsibility: get('responsibility'),
      work_standard: get('work_standard'),
      holders,
    };
  });
}

function setupTplCard(t, emps) {
  const d = (state.setupDraft || {})[t.key] || {};
  const pick = (v, cur) => (v === undefined || v === null ? (cur || '') : v);
  const name = pick(d.name, t.adopted ? (t.current_name || t.name) : t.name);
  const resp = pick(d.responsibility, t.adopted ? (t.current_responsibility || t.responsibility) : t.responsibility);
  const std = pick(d.work_standard, t.adopted ? (t.current_work_standard || t.work_standard) : t.work_standard);
  const holders = d.holders || t.holders || [];
  // UX01：员工一多（实测 33 人），每个模板把所有人**平铺**出来，
  // 整页被拉到三千多像素高，后面三个模板要滚很久才看得到。
  //
  // 做法：**有限展开**——默认只给一行「已选摘要」（谁承担了，一眼可核），
  // 点开才出现选择区；选择区**就是**「我的 → 员工详情」里项目选择那一套
  // （搜索 + 已选计数 + 有限高度列表），不另发明一套。
  //
  // 不改三个模板、不改身份语义，只改「怎么挑人」这一屏。
  const key = esc(t.key);
  const open = !!(state.setupHolderOpen || {})[t.key];
  const nameOf = (id) => {
    const e = emps.find((x) => x.actor_id === id);
    return e ? e.name : id;
  };
  const summaryText = holders.length
    ? `已选 ${holders.length} 人：${holders.map(nameOf).join('、')}`
    : '还没有勾选承担人。';
  return `<div class="card setup-tpl" data-tpl="${key}">
    <h3>${esc(t.name)}${t.adopted ? ' <span class="tag">已采用</span>' : ''}</h3>
    <label class="field"><span>工位名称</span><input data-f="name" value="${esc(name)}" /></label>
    <label class="field"><span>职责</span><textarea data-f="responsibility" rows="2">${esc(resp)}</textarea></label>
    <label class="field"><span>最低工作标准</span><textarea data-f="work_standard" rows="4">${esc(std)}</textarea></label>
    <div class="field"><span>谁承担（可多选；一个人可兼多岗，一个工位可多人）</span>
      ${emps.length ? `<div class="holder-picker">
        <div class="holder-summary">
          <span class="holder-summary-txt" id="holder-summary-${key}">${esc(summaryText)}</span>
          <button type="button" class="btn-link holder-toggle" data-holder-toggle="${key}">${open ? '收起选择' : '选择承担人'}</button>
        </div>
        <div class="holder-panel" id="holder-panel-${key}"${open ? '' : ' hidden'}>
          <div class="pj-picker-head">
            <div class="searchbox pj-search">
              ${icon('search', 'ico')}
              <input id="holder-q-${key}" type="search" placeholder="搜索员工姓名或编号" autocomplete="off" aria-label="搜索承担人" />
            </div>
            <span class="pj-count" id="holder-count-${key}">已选 ${holders.length} 人</span>
          </div>
          <div class="opt-pick opt-scroll holder-list" id="holder-list-${key}">${emps.map((e) => `
            <label class="opt-row">
              <input type="checkbox" data-holder="${esc(e.actor_id)}" data-holder-name="${esc(e.name)}"${holders.includes(e.actor_id) ? ' checked' : ''} />
              <span class="opt-t">${esc(e.name)}<span class="opt-kind">${e.kind === 'agent' ? '独立 AI' : '真人'}</span></span>
            </label>`).join('')}</div>
        </div>
      </div>` : '<div class="muted">还没有员工，先去上一步登记。</div>'}
    </div>
    <div class="mt-3"><button class="btn-primary" type="button" data-setup-apply="${key}">${t.adopted ? '保存修改与承担人' : '采用这个工位'}</button></div>
  </div>`;
}

/** UX01：给每个模板的承担人选择绑上「有限展开 + 搜索 + 已选摘要」。
 *  展开后的选择区与「我的 → 员工详情」的项目选择是同一套做法，不另发明一套。 */
function bindHolderPickers() {
  state.setupHolderOpen = state.setupHolderOpen || {};
  document.querySelectorAll('.setup-tpl').forEach((card) => {
    const key = card.dataset.tpl;
    if (!key) return;
    const toggle = card.querySelector(`[data-holder-toggle="${CSS.escape(key)}"]`);
    const panel = card.querySelector(`#holder-panel-${CSS.escape(key)}`);
    const summary = card.querySelector(`#holder-summary-${CSS.escape(key)}`);
    const q = card.querySelector(`#holder-q-${CSS.escape(key)}`);
    const list = card.querySelector(`#holder-list-${CSS.escape(key)}`);
    const count = card.querySelector(`#holder-count-${CSS.escape(key)}`);
    if (!panel || !list) return;

    const sync = () => {
      const boxes = [...list.querySelectorAll('[data-holder]')];
      const on = boxes.filter((b) => b.checked);
      if (count) count.textContent = `已选 ${on.length} 人`;
      if (summary) {
        summary.textContent = on.length
          ? `已选 ${on.length} 人：${on.map((b) => b.dataset.holderName || '').filter(Boolean).join('、')}`
          : '还没有勾选承担人。';
      }
    };

    if (toggle) {
      toggle.onclick = () => {
        const willOpen = panel.hasAttribute('hidden');
        if (willOpen) panel.removeAttribute('hidden'); else panel.setAttribute('hidden', '');
        state.setupHolderOpen[key] = willOpen;
        toggle.textContent = willOpen ? '收起选择' : '选择承担人';
        if (willOpen && q) q.focus();
      };
    }
    if (q) {
      q.addEventListener('input', () => {
        const s = q.value.trim().toLowerCase();
        list.querySelectorAll('.opt-row').forEach((row) => {
          const cb = row.querySelector('[data-holder]');
          const id = cb ? String(cb.dataset.holder || '').toLowerCase() : '';
          const hit = !s || row.textContent.toLowerCase().includes(s) || id.includes(s);
          row.style.display = hit ? '' : 'none';
        });
      });
    }
    list.querySelectorAll('[data-holder]').forEach((cb) => cb.addEventListener('change', sync));
    sync();
  });
}

function setupConnRow(c) {
  const kind = c.kind === 'agent' ? '独立 AI' : '真人';
  const canIssue = c.kind === 'agent';
  const conns = c.connections || [];
  const live = c.live_connections || 0;
  const done = c.verified_connections || 0;
  // 身份级只做归纳，**不**说成「全部接通」。
  const summary = live
    ? `${done} / ${live} 条有效连接已验证`
    : '没有有效连接';
  const one = conns.map((x) => `<li>
      <div class="t">${esc(x.connection_name || x.credential_id)}</div>
      <div class="meta">${esc(CONN_ONE_TEXT[x.status] || x.status)}${x.activity ? ` ｜ 真实读取 ${x.activity} 次` : ''}</div>
    </li>`).join('');
  return `<li>
    <div class="t">${esc(c.name)} <span class="muted">${kind}</span></div>
    <div class="meta">${esc(CONN_STATUS_TEXT[c.status] || c.status)} ｜ ${esc(summary)}</div>
    ${one ? `<ul class="list sub">${one}</ul>` : ''}
    ${canIssue ? `<div class="mt-2"><button class="btn-chip" type="button" data-setup-issue="${esc(c.actor_id)}" data-setup-conn-name="${esc(c.name)}">为它签发机器连接</button></div>` : '<div class="meta">真人的工具连接由本人在「我的」页自助签发。</div>'}
  </li>`;
}

function setupStepCompany(st) {
  const org = st.organization || {};
  const me = state.me || {};
  return `
    <div class="body">这一步只确认一下，<b>不用重复注册公司或账号</b>。</div>
    <div class="kv"><span>公司</span><b>${esc(org.name || '—')}</b></div>
    <div class="kv"><span>公司编号</span><b><code>${esc(org.organization_id || '')}</code></b></div>
    <div class="kv"><span>当前登录</span><b>${esc(me.name || me.login_name || '')}（网页管理员）</b></div>
    <div class="meta">安装时公司和管理员已经建好，这里直接复用；也不会改你的密码。
      已有的员工和工位都可以直接接着用，不用清库重来。</div>
    <div class="meta" style="margin-top:8px">这是<strong>首次配置向导</strong>，不是重置公司：
      任何一步都不会清掉已有的员工、工位、任务或成果。已有的东西都能直接接着用。</div>
    <div class="mt-4">
      <button class="btn-ghost" type="button" data-setup-next="employees">下一步：登记员工</button>
    </div>`;
}

function setupStepEmployees(st) {
  const emps = st.employees || [];
  const reuse = emps.map((e) => `<option value="${esc(e.actor_id)}">${esc(e.name)}（${e.kind === 'agent' ? '独立 AI' : '真人'}）</option>`).join('');
  return `
    <div class="body">登记真正负责的人或独立 AI。<b>不用先填「一共几个人」</b>——
      登记几个，统计就是几个；一个人可以兼多个工位。
      独立 AI 有自己的身份和机器凭据，真人需要时再开登录账号。</div>
    <h3 class="emp-sec-h" style="margin-top:16px">${icon('user')} 现有员工（${emps.length} 人）</h3>
    <div id="setup-emp-list">${emps.length ? `<ul class="list">${emps.map(setupEmpRow).join('')}</ul>` : empty('未登记员工')}</div>
    <!-- UX15：**现有人员列表**与**新增入口**分开。
         原来一进来先列 8 名员工，新增表单压在最下面；改一个人要先滚过一整屏别人的名字。 -->
    <details class="emp-fold" id="setup-emp-add">
      <summary>新增员工</summary>
      <div class="emp-fold-body">
    <form id="setup-emp-form">
      <label class="field"><span>姓名</span><input id="se-name" required /></label>
      <label class="field"><span>这是</span>
        <select id="se-kind">
          <option value="human">真人</option>
          <option value="agent">独立 AI（用机器凭据接入，不设密码）</option>
        </select></label>
      ${emps.length ? `<label class="field"><span>复用已有员工（可选）</span>
        <select id="se-reuse">
          <option value="">— 登记一个新人 —</option>
          ${reuse}
        </select></label>` : ''}
      <label class="field"><span>擅长（可选）</span><input id="se-cap" /></label>
      <label class="field"><span>登录名（仅真人开账号时填）</span><input id="se-login" /></label>
      <label class="field"><span>初始密码（真人开账号时必填）</span><input id="se-pw" type="password" autocomplete="new-password" /></label>
      <div class="mt-3"><button class="btn-primary" id="se-add" type="submit">登记这个员工</button></div>
      <div class="meta">同名的人<b>不是同一个人</b>：库里已经有同名的人时，这次会<b>再登记一个</b>，
        各自有唯一编号，不会把人搞混。要复用已有的某个人，在上面「复用已有员工」里明确选他。
        重复点、请求超时后重试<b>同一次提交</b>不会重复建。</div>
    </form>
      </div>
    </details>
    <div class="mt-4">
      <button class="btn-ghost" type="button" data-setup-prev="company">上一步</button>
      <button class="btn-primary" type="button" data-setup-next="workstations">下一步：安排工位</button>
    </div>`;
}

function setupStepWorkstations(st) {
  const tpls = st.templates || [];
  const emps = st.employees || [];
  const adopted = tpls.filter((t) => t.adopted).length;
  return `
    <div class="body">下面是三个<b>起步模板</b>：总控、执行、独立评审。职责和最低工作标准都能改，改完再确认。
      <b>不是强制每个公司都三个工位</b>，不采用的可以不采用，采用之后还能改名或调整。</div>
    <div class="meta">当前已采用 ${adopted} / ${tpls.length} 个模板。公司实际有多少工位，按你确认的来。</div>
    ${tpls.map((t) => setupTplCard(t, emps)).join('')}
    <div class="mt-4">
      <button class="btn-ghost" type="button" data-setup-prev="employees">上一步</button>
      <button class="btn-primary" type="button" data-setup-next="lead">下一步：指定总控与接入</button>
    </div>`;
}

function setupStepLead(st) {
  const emps = st.employees || [];
  const conns = st.connections || [];
  const lead = st.lead;
  const hist = st.lead_history || [];
  return `
    <div class="body">总控是<b>明确的工作职责和当前负责人</b>，不是选一个工具厂商品牌就自动成立。
      同一时刻只有一个当前总控，以后可以换人，换下来的人留在历史里。</div>
    <div class="kv"><span>当前总控</span><b>${lead ? `${esc(lead.name)}（<code>${esc(lead.actor_id)}</code>）` : '还没有指定'}</b></div>
    <label class="field"><span>设为当前总控</span>
      <select id="setup-lead-pick">
        <option value="">— 选择一个员工 —</option>
        ${emps.map((e) => `<option value="${esc(e.actor_id)}"${lead && lead.actor_id === e.actor_id ? ' selected' : ''}>${esc(e.name)}（${e.kind === 'agent' ? '独立 AI' : '真人'}）</option>`).join('')}
      </select></label>
    <div class="mt-2"><button class="btn-primary" id="setup-lead-set" type="button">设为当前总控</button></div>
    ${hist.length > 1 ? `<div class="meta">历任总控：${hist.map((h) => `${esc(h.name)}${h.revoked_at ? '（已换下）' : '（现任）'}`).join('、')}</div>` : ''}

    <h3 style="margin-top:22px">工具接入</h3>
    <div class="body">给独立 AI 签一条机器连接；真人的工具连接由本人自助签（在「我的」页）。
      <b>签了连接不等于接通</b>——必须这个身份真的在 AI 工具里读过一次自己的待办，才算已验证。</div>
    ${conns.length ? `<ul class="list">${conns.map(setupConnRow).join('')}</ul>` : empty('还没有任何身份')}

    <div class="mt-4">
      <button class="btn-ghost" type="button" data-setup-prev="workstations">上一步</button>
      <button class="btn-primary" type="button" data-setup-next="verify">下一步：检查准备情况</button>
    </div>`;
}

function setupStepVerify(st) {
  const c = st.counts || {};
  const gaps = st.gaps || [];
  const conns = st.connections || [];
  const lead = st.lead;
  return `
    <div class="body">下面全部是<b>从真实记录算出来的</b>，不是登记时填的数字。</div>
    <div class="kv"><span>员工</span><b>${c.employees || 0} 个</b></div>
    <div class="kv"><span>工位</span><b>${c.workstations || 0} 个</b></div>
    <div class="kv"><span>没有承担人的工位</span><b>${c.workstations_without_holder || 0} 个</b></div>
    <div class="kv"><span>兼岗（一人多岗）</span><b>${c.employees_with_multiple_workstations || 0} 人</b></div>
    <div class="kv"><span>当前总控</span><b>${lead ? esc(lead.name) : '还没有指定'}</b></div>
    <div class="kv"><span>还缺什么</span><b>${gaps.length ? gaps.length + ' 项' : '没有缺项'}</b></div>

    <h3 style="margin-top:18px">缺项</h3>
    ${gaps.length ? `<ul class="list">${gaps.map((g) => `<li><div class="t">${esc(g.text)}</div></li>`).join('')}</ul>` : '<div class="ok-box">准备齐了。</div>'}

    <h3 style="margin-top:18px">每个人的接入状态</h3>
    ${conns.length ? `<ul class="list">${conns.map(setupConnRow).join('')}</ul>` : empty('还没有任何身份')}

    <div class="mt-4">
      <button class="btn-ghost" type="button" id="setup-recheck">重新检查</button>
      <button class="btn-ghost" type="button" data-setup-prev="lead">上一步</button>
      <button class="btn-primary" type="button" data-setup-next="finish">下一步：完成</button>
    </div>
    <div class="meta">「已签发连接 / 复制了指令 / 工具里能看到工具列表」<b>都不算接通</b>。
      只有这个身份真的在 AI 工具里读过一次自己的待办或项目，状态才会变成「已接通」。</div>`;
}

function setupStepFinish(st) {
  const gaps = st.gaps || [];
  const c = st.counts || {};
  const org = st.organization || {};
  const lead = st.lead;
  const conns = st.connections || [];
  const verified = conns.filter((x) => x.status === 'verified').length;
  const live = conns.reduce((n, x) => n + Number(x.live_connections || 0), 0);

  // 完成页要给出**真实配置摘要**：全部来自服务端返回的真实记录，
  // 不写模板里那两个名字。原来这里硬编码「老板个人助手 / 员工AI助手」，
  // 那是模板文字，不是这家公司真实存在的项目。
  const summary = [
    ['公司', org.name || '—'],
    ['员工', `${c.employees || 0} 个`],
    ['工位', `${c.workstations || 0} 个`],
    ['当前总控', lead ? lead.name : '还没有指定'],
    ['工具接入', live ? `${verified} / ${live} 条连接已验证` : '还没有有效连接'],
    ['还缺什么', gaps.length ? `${gaps.length} 项` : '没有缺项'],
  ];

  return `
    <div class="body">${gaps.length
      ? '还差上面那几项。没关系，可以随时回来接着弄——进度都存在公司这边，刷新或重新登录都还在。'
      : '准备齐了。下面这些活<strong>在计划魔方社区版里做</strong>：草案、评审、发布、执行记录、成果与审核结论都存在这里。'}</div>
    ${gaps.length ? '' : `
    <div class="ok-box">对话在你已经接好的 AI 工具里，过程和结果落在计划魔方社区版里：
      计划草案 → 指定独立审核人 → 审核通过 → 确认发布 → 执行 → 交成果 → 审核通过。
      每一步都有记录，回头能查是谁在什么时候做的。</div>`}

    <h3 class="mt-5">现在的配置</h3>
    <div class="setup-summary">
      ${summary.map(([k, v]) => `<div class="kv"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join('')}
    </div>

    <h3 class="mt-5">下一步：让总控拟第一份计划</h3>
    <div class="body">把下面这段发给总控（在你已经接好的 AI 工具里说就行）。
      这段话<strong>不含任何凭据</strong>，也不让它自己建项目、审计划或提交成果——它只出一份草案给你确认。</div>
    <pre class="mcp-instr" id="setup-first-work">${esc(buildFirstWorkInstruction(st))}</pre>
    <div class="emp-sec-act">
      <button class="btn-primary" type="button" id="setup-first-copy">复制这段话</button>
      <button class="btn-ghost" type="button" id="setup-first-conn">去生成工具接入指令</button>
    </div>
    <div class="meta" style="margin-top:8px">还没接上工具的话，先在「我的」页生成接入指令并让那台工具真的读一次自己的待办；
      只有真的读过，状态才会变成「已接通」。</div>

    <div class="emp-sec-act" style="margin-top:18px">
      <button class="btn-ghost" type="button" data-setup-prev="verify">上一步</button>
      <button class="btn-ghost" type="button" data-setup-step="company">从头再看一遍</button>
      <a class="btn-primary" href="#/projects">回到项目</a>
    </div>`;
}

/** 完成页给总控的第一段话：**不含凭据**，只让它出一份草案等确认。 */
function buildFirstWorkInstruction(st) {
  const org = st.organization || {};
  const lead = st.lead;
  const c = st.counts || {};
  return [
    `# 任务：为「${org.name || '这家公司'}」拟第一份工作计划`,
    '',
    '我是这家公司的负责人。请你担任总控，先做这三件事，**只做只读操作**：',
    '',
    '1. 读一次 read_work_guide（只读），确认你的职责、工作标准和所在流程位置；',
    '2. 读一次我的待办和工位，确认你看到的是这个公司的真实配置；',
    '3. 按我下面说的目标，拟一份**计划草案**给我确认。',
    '',
    '## 草案要写清楚',
    `- 项目名：你自己拟一个，不要用「示例」「测试」这类名字；`,
    '- 项目类型：one_off（一次性项目）或 recurring（周期性项目），必须明确写；',
    '- 预计结束日期：YYYY-MM-DD；周期性项目可以留空表示不限；',
    '- 里程碑：每段一句话说明这段做完算什么；',
    '- 任务：每条写清「要达成 / 执行要求 / 输入资料 / 验收标准」；',
    '- 每条任务都要指定**独立审核人**，不能自己审自己；',
    '- 工位：每条任务放在哪个工位下，职责和最低工作标准是什么。',
    '',
    '## 边界',
    `- 当前已登记员工 ${c.employees || 0} 个、工位 ${c.workstations || 0} 个；`,
    `- 当前总控：${lead ? lead.name : '还没指定'}；`,
    '- **先拟草案给我看，不要自己往下推进**。我看完并明确同意之后，',
    '  你再用**我绑定的工具连接**把获准内容录入计划魔方社区版、确认分工、推进发布；',
    '  在我同意之前不要发布计划、不要提交成果、不要审核、不要新增员工；',
    '- **同意要落在对话里**：我没说过同意，就不要替我确认任何东西，',
    '  也不要把你代做的动作说成「我已确认」；',
    '- 需要我回答才能定下来的地方，直接列成问题问我，不要替我猜。',
  ].join('\n');
}


/* 普通员工只看自己的入职/接入，不给全员名单，也不给管理入口。 */
function setupMemberView(st) {
  const mine = (st.connections || [])[0] || {};
  const ws = st.my_workstations || [];
  return `
    <div class="body">入职与接入情况。</div>
    <div class="kv"><span>姓名</span><b>${esc(mine.name || (state.me && state.me.name) || '—')}</b></div>
    <div class="kv"><span>类型</span><b>${mine.kind === 'agent' ? '独立 AI 员工' : '真人'}</b></div>
    <div class="kv"><span>接入状态</span><b>${esc(CONN_STATUS_TEXT[mine.status] || '未知')}</b></div>
    <div class="kv"><span>我承担的工位</span><b>${ws.length ? ws.map((w) => esc(w.name)).join('、') : '还没有'}</b></div>
    <div class="ok-box" style="margin-top:14px">${esc(st.next_action || '')}</div>
    <div class="meta" style="margin-top:10px">在「我的」页可以<strong>自己</strong>生成属于你自己的工具接入指令，
      也可以随时撤销自己的连接。
      别人的连接与分工由管理员管，你这里看不到也不需要管。</div>
    <div class="mt-4"><a class="btn-ghost" href="#/me">回到「我的」</a></div>`;
}

async function renderSetup(tok = state.navTok) {
  // 重画之前先把用户改过但还没保存的内容抓进草稿（见 captureSetupDraft 说明）。
  captureSetupDraft();
  // 先切页画骨架（2026-11-27）
  if (!commitView(tok, skeleton('公司设置', 4), 'view')) return;
  let st;
  try {
    st = await api('/v1/setup/state');
  } catch (e) {
    if (!commitView(tok, `${backBar('#/me/company', '返回公司管理')}
      <div class="card"><h2>公司设置</h2><div class="muted">读取失败：${esc(e.message)}</div></div>`, 'view')) return;
    return;
  }
  state.setup = st;
  if (!state.setupStep) state.setupStep = st.next_step || 'company';

  if (!st.is_admin) {
    if (!commitView(tok, `<div class="card"><h2>我的入职</h2>${setupMemberView(st)}</div>`)) return;
    return;
  }

  const body = state.setupStep === 'company' ? setupStepCompany(st)
    : state.setupStep === 'employees' ? setupStepEmployees(st)
      : state.setupStep === 'workstations' ? setupStepWorkstations(st)
        : state.setupStep === 'lead' ? setupStepLead(st)
          : state.setupStep === 'verify' ? setupStepVerify(st)
            : setupStepFinish(st);

  // 一次性令牌面板不能被这次重渲染抹掉。
  // 它挂在 #view 里，而 view.innerHTML = ... 会连同令牌一起清掉——
  // Owner 点了「为它签发机器连接」却永远拿不到令牌，这条连接等于白签，
  // 库里还多一条谁都看不到、用不了的孤儿凭据。
  // 所以先把面板节点抓在手里，重画完再原样放回去（节点连同内容一起保留）。
  const keepTokenPanel = document.querySelector('#issued-token-box');

  if (!commitView(tok, `
    ${backBar('#/me/company', '返回公司管理')}
    <div class="page-head">
      <h1>公司设置</h1>
      <p class="meta">${esc((st.organization || {}).name || '—')} ｜
        员工 ${(st.counts || {}).employees || 0} 个 ｜ 工位 ${(st.counts || {}).workstations || 0} 个 ｜
        ${st.lead ? `总控 ${esc(st.lead.name)}` : '总控未定'}</p>
    </div>
    <div class="card setup-shell">
      ${setupStepper(st)}
      <div class="setup-body" id="setup-step-body">${body}</div>
    </div>`, 'view')) return;

  if (keepTokenPanel) view.insertBefore(keepTokenPanel, view.firstChild);

  wireSetup(st);
}

function setupSave(step, payload, done) {
  return apiSend('PUT', `/v1/setup/progress/${step}`, { payload: payload || null, done: !!done });
}

async function setupRefresh() {
  state.setup = await api('/v1/setup/state');
}

function wireSetup(st) {
  const onStep = async (key) => {
    state.setupStep = key;
    await renderSetup();
  };

  view.querySelectorAll('[data-setup-step]').forEach((b) => {
    b.onclick = () => onStep(b.dataset.setupStep);
  });
  view.querySelectorAll('[data-setup-next]').forEach((b) => {
    b.onclick = async () => {
      try { await setupSave(state.setupStep, null, true); } catch (e) { banner(e.message, 'err'); }
      await onStep(b.dataset.setupNext);
    };
  });
  view.querySelectorAll('[data-setup-prev]').forEach((b) => {
    b.onclick = () => onStep(b.dataset.setupPrev);
  });
  // UX12：手机端的紧凑步骤摘要用下拉直接跳步，不依赖六步列表。
  const jump = $('#setup-step-jump');
  if (jump) jump.onchange = () => onStep(jump.value);

  // UX01：模板承担人选择的搜索、已选计数与有限高度列表。
  bindHolderPickers();

  // ---- 完成页：复制第一段工作指令 / 去生成工具接入指令 ----
  const firstCopy = $('#setup-first-copy');
  if (firstCopy) {
    firstCopy.onclick = async () => {
      const el = $('#setup-first-work');
      await copyText(el ? el.textContent : '', firstCopy);
    };
  }
  const firstConn = $('#setup-first-conn');
  if (firstConn) firstConn.onclick = () => { location.hash = '#/me'; };

  // ---- 登记员工（幂等：同一次提交的操作编号重复发不重复建） ----
  const reuseSel = $('#se-reuse');
  if (reuseSel) {
    // 明确选了要复用的员工 → 把姓名和类型带过去，用户仍可改。
    reuseSel.onchange = () => {
      const a = reuseSel.value;
      if (!a) return;
      const e = (st.employees || []).find((x) => x.actor_id === a);
      if (e) {
        $('#se-name').value = e.name;
        $('#se-kind').value = e.kind;
      }
    };
  }
  const form = $('#setup-emp-form');
  if (form) {
    form.onsubmit = async (ev) => {
      ev.preventDefault();
      const name = ($('#se-name').value || '').trim();
      const kind = $('#se-kind').value;
      const cap = ($('#se-cap').value || '').trim();
      const login = ($('#se-login').value || '').trim();
      const pw = $('#se-pw').value || '';
      const reuseId = (reuseSel && reuseSel.value) || null;
      if (!name) { banner('姓名不能为空。', 'err'); return; }
      if (kind === 'human' && login && !pw) {
        banner('给真人开登录账号时必须给一次性初始密码。', 'err');
        return;
      }
      // 操作编号：**一次提交 = 一个编号**。
      // 请求失败时保留它（重试用同一个编号 → 服务端不会重复建）；
      // 成功后清掉，下一次提交是新意图 → 新编号（同名也建新的人）。
      // 幂等的保证在服务端的操作编号台账，不在「同名=同一个人」。
      if (!state.setupPendingKey) {
        state.setupPendingKey = `se-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
      }
      const clientKey = state.setupPendingKey;
      const btn = $('#se-add');
      btn.disabled = true;
      btn.textContent = '登记中…';
      try {
        const r = await apiSend('POST', '/v1/setup/employees', {
          client_key: clientKey,
          name,
          kind,
          capability: cap || null,
          login_name: login || null,
          temp_password: pw || null,
          reuse_actor_id: reuseId,
        });
        if (r.reused_by_choice) {
          banner(`已复用已有的「${name}」（编号 ${r.actor_id}），没有新建。`, 'ok');
        } else if (r.created) {
          const same = (r.same_name_actors || []).length;
          banner(same
            ? `已登记「${name}」。库里已经有 ${same} 个同名的人，这是第 ${same + 1} 个，各自有唯一编号；要接着用之前那一位，在「复用已有员工」里明确选他。`
            : `已登记「${name}」。`, 'ok');
        } else if (r.account_created) {
          banner(`「${name}」已经登记过了，没有重复建；这次给他补开了登录账号。`, 'ok');
        } else {
          banner(`「${name}」已经登记过了（同一个操作编号），没有重复建。`, 'ok');
        }
        state.setupPendingKey = null;
        $('#se-name').value = ''; $('#se-cap').value = '';
        $('#se-login').value = ''; $('#se-pw').value = '';
        if (reuseSel) reuseSel.value = '';
        await setupRefresh();
        await setupSave('employees', { last_added: name }, true);
        await renderSetup();
      } catch (e) {
        // 保留操作编号：这次重试是同一次提交，不会重复建。
        banner(e.message, 'err');
        btn.disabled = false;
        btn.textContent = '登记这个员工';
      }
    };
  }

  // ---- 采用工位模板 ----
  view.querySelectorAll('[data-setup-apply]').forEach((b) => {
    b.onclick = async () => {
      const key = b.dataset.setupApply;
      const card = view.querySelector(`.setup-tpl[data-tpl="${CSS.escape(key)}"]`);
      if (!card) return;
      const get = (f) => { const el = card.querySelector(`[data-f="${f}"]`); return el ? el.value : ''; };
      const holders = Array.from(card.querySelectorAll('[data-holder]'))
        .filter((c) => c.checked).map((c) => c.dataset.holder);
      state.setupDraft = state.setupDraft || {};
      state.setupDraft[key] = {
        name: get('name'),
        responsibility: get('responsibility'),
        work_standard: get('work_standard'),
        holders,
      };
      b.disabled = true;
      b.textContent = '保存中…';
      try {
        const r = await apiSend('POST', '/v1/setup/workstations', {
          items: [{
            template_key: key,
            name: get('name') || null,
            responsibility: get('responsibility') || null,
            work_standard: get('work_standard') || null,
            holders,
          }],
        });
        const created = (r.created || []).length;
        const updated = (r.updated || []).length;
        const assigned = (r.assigned || []).length;
        const revoked = (r.revoked || []).length;
        // 提示必须说**实际发生了什么**。原来无论改没改都只说「承担人已按你的选择更新」，
        // 而服务端当时根本没写档案、也没撤人——用户以为保存了，其实没保存。
        let msg;
        if (created) {
          msg = assigned
            ? `工位已建好，${assigned} 位承担人已设置。`
            : '工位已建好。';
        } else {
          const bits = [];
          if (updated) bits.push('档案已按你保存的内容更新');
          if (assigned) bits.push(`新增 ${assigned} 位承担人`);
          if (revoked) bits.push(`撤下 ${revoked} 位承担人`);
          msg = bits.length
            ? `这个工位已经在了，${bits.join('，')}。`
            : '这个工位已经在了，这次没有改动。';
        }
        banner(msg, 'ok');
        await setupRefresh();
        await setupSave('workstations', { last: key }, true);
        await renderSetup();
      } catch (e) {
        banner(e.message, 'err');
        b.disabled = false;
        b.textContent = '保存';
      }
    };
  });

  // ---- 指定当前总控 ----
  const leadBtn = $('#setup-lead-set');
  if (leadBtn) {
    leadBtn.onclick = async () => {
      const actor = $('#setup-lead-pick').value;
      if (!actor) { banner('先选一个员工。', 'err'); return; }
      leadBtn.disabled = true;
      try {
        const r = await apiSend('PUT', '/v1/setup/lead', { actor_id: actor });
        banner(r.changed ? '已设为当前总控。' : '这个人已经是当前总控了。', 'ok');
        await setupRefresh();
        await setupSave('lead', { actor_id: actor }, true);
        await renderSetup();
      } catch (e) {
        banner(e.message, 'err');
        leadBtn.disabled = false;
      }
    };
  }

  // ---- 为独立 AI 签发机器连接 ----
  view.querySelectorAll('[data-setup-issue]').forEach((b) => {
    b.onclick = async () => {
      const actorId = b.dataset.setupIssue;
      const cname = b.dataset.setupConnName || '工具连接';
      b.disabled = true;
      try {
        const res = await apiSend('POST', `/v1/employees/${encodeURIComponent(actorId)}/connections`, {
          connection_name: `${cname} 的工具连接`,
        });
        // 明文只这一次。整段接入指令直接给出来，地址/传输/身份/只读验证都在里面。
        const emps = (state.setup.employees || []);
        const me = emps.find((e) => e.actor_id === actorId) || { name: cname, actor_id: actorId, kind: 'agent' };
        const instr = buildInstruction(res.token, me);
        showSetupToken(actorId, res, instr);
        await setupRefresh();
        await renderSetup();
      } catch (e) {
        banner(e.message, 'err');
        b.disabled = false;
      }
    };
  });

  // ---- 重新检查准备情况 ----
  const recheck = $('#setup-recheck');
  if (recheck) {
    recheck.onclick = async () => {
      recheck.disabled = true;
      try {
        await setupRefresh();
        await renderSetup();
        banner('已按最新数据重新检查。', 'ok');
      } catch (e) {
        banner(e.message, 'err');
        recheck.disabled = false;
      }
    };
  }
}

function showSetupToken(actorId, res, instruction) {
  let panel = $('#issued-token-box');
  if (!panel) {
    panel = document.createElement('div');
    panel.id = 'issued-token-box';
    const main = $('#view');
    if (main) main.insertBefore(panel, main.firstChild);
  }
  panel.dataset.actor = actorId;
  panel.innerHTML = `
    <div class="banner ok" style="margin:12px 0">
      <div><strong>连接「${esc(res.connection_name || '')}」已签发。令牌只显示这一次</strong>，
      离开本页就再也查不到了。</div>
    </div>
    <div class="card" style="margin:12px 0">
      <h2>把这段整段复制给 AI 工具</h2>
      <div class="body">只要复制这一段就够了：地址、传输方式、令牌、身份编号和要做的事都在里面。</div>
      <div class="mt-2">
        <button class="btn-primary" id="issued-copy-instr">复制这段指令</button>
        <button class="btn-ghost" id="issued-close">我已贴好，关闭</button>
      </div>
      <pre class="pre" id="setup-instruction" style="white-space:pre-wrap;word-break:break-word;margin-top:10px">${esc(instruction)}</pre>
    </div>
    <details class="fold" style="margin:12px 0">
      <summary>只想把令牌填进客户端配置（不走 AI）</summary>
      <div class="fold-body">
        <div class="meta">令牌是<b>只出现这一次</b>的凭据。上面的完整指令里已经包含它，
        不需要再单独复制一遍。</div>
        <pre class="pre" id="issued-token-text" style="word-break:break-all;margin-top:8px">${esc(res.token)}</pre>
        <div class="mt-2">
          <button class="btn-ghost" id="issued-copy">复制令牌</button>
          <span class="meta">连接编号：<code>${esc(res.credential_id)}</code></span>
        </div>
      </div>
    </details>`;
  $('#issued-copy').onclick = async () => {
    await copyText($('#issued-token-text').textContent, $('#issued-copy'));
  };
  $('#issued-copy-instr').onclick = async () => {
    await copyText($('#setup-instruction').textContent, $('#issued-copy-instr'));
  };
  $('#issued-close').onclick = () => {
    panel.innerHTML = '';
    panel.dataset.actor = '';
    banner('展示已关闭。令牌此后无法再查询。', 'info');
  };
  panel.scrollIntoView({ block: 'nearest' });
}

// ---------------------------------------------------------------- 局部重试
//
// 一个模块读失败，不该让整页重来。这里按 key 只重跑挂掉的那一块。
async function runRetry(key, btn) {
  try {
    if (key === 'home') {
      // 首页整体重画：保持在一级首屏，不跳。
      setScrollIntent('top');
      await route();
      return;
    }
    if (key === 'myconn') {
      await loadMyConnections();
      return;
    }
    if (key.startsWith('ms:')) {
      // ms:<project_id>:<milestone_id>
      const parts = key.split(':');
      const pid = parts[1] || '';
      const mid = parts.slice(2).join(':');
      const box = view.querySelector(`[data-ms="${CSS.escape(mid)}"]`);
      if (!box) { if (btn) btn.disabled = false; return; }
      box.innerHTML = empty('正在重新读取这一阶段的任务…');
      try {
        const extra = await api(`/v1/projects/${encodeURIComponent(pid)}/milestones/${encodeURIComponent(mid)}`);
        box.innerHTML = renderMilestoneTasks({ tasks: extra.tasks });
      } catch (err) {
        box.innerHTML = moduleFail('这一阶段的任务读取失败：' + (err.message || '连接失败'), key);
      }
      return;
    }
    if (btn) btn.disabled = false;
  } catch (e) {
    banner(e.message, 'err');
    if (btn) btn.disabled = false;
  }
}

// ---------------------------------------------------------------- 启动

document.addEventListener('click', (e) => {
  // 局部失败的重试：只重跑挂掉的那一块，不整页重来。
  const retry = e.target.closest('[data-retry]');
  if (retry) {
    e.preventDefault();
    retry.disabled = true;
    runRetry(retry.dataset.retry || '', retry);
    return;
  }

  // ---- 首页驾驶舱交互（交接包口径）----
  // 点顶栏数字 /「全部 N 项」→ 弹窗显示完整清单。
  const homeGroup = e.target.closest('.cockpit-home [data-home-group]');
  if (homeGroup) { showHomeList(homeGroup.dataset.homeGroup, homeGroup); return; }
  const homeClaim = e.target.closest('[data-home-claim-review]');
  if (homeClaim) {
    const bits = (homeClaim.dataset.homeClaimReview || '').split('|');
    if (bits.length === 3 && !homeClaim.disabled) {
      homeClaim.disabled = true;
      apiSend('POST', '/v1/review-work/claim', {
        review_type: bits[0], subject_id: bits[1], subject_version: Number(bits[2]),
        idempotency_key: 'rw-web-' + Date.now() + '-' + Math.random().toString(36).slice(2),
      }).then(() => renderHome(state.navTok)).catch((err) => {
        homeClaim.disabled = false;
        banner('领取评审没有成功：' + (err.message || '请稍后重试'), 'err');
      });
    }
    return;
  }
  if (e.target.closest('[data-home-close]')) { closeHomeList(); return; }
  const homeRetry = e.target.closest('[data-home-retry]');
  if (homeRetry) { homeRetry.disabled = true; renderHome(); return; }
  // 待我处理里的任务 → 开任务详情弹窗（保留焦点，关窗后回到这里）。
  const homeTask = e.target.closest('[data-home-task]');
  if (homeTask) {
    homeTaskOrigin = homeTask;
    homeTaskEntry = homeTask.dataset.homeItem;
    const dlg = ensureTaskDialog();
    dlg.classList.add('home-task-sheet');
    dlg.dataset.homeFocus = homeTask.dataset.homeFocus || 'task';
    const head = dlg.querySelector('.sheet-head h2');
    if (head) head.id = 'cockpit-task-dialog-title';
    dlg.setAttribute('aria-labelledby', 'cockpit-task-dialog-title');
    openTaskDialog(homeTask.dataset.homeTask);
    return;
  }
  // 经验候选 → 跳知识页并定位到那条候选。
  const homeKb = e.target.closest('[data-home-knowledge]');
  if (homeKb) {
    state.homeCandidateTarget = homeKb.dataset.homeKnowledge;
    closeHomeList();
    location.hash = '#/knowledge/pending';
    return;
  }
  if (e.target.closest('.home-list-sheet [data-go]')) closeHomeList();

  const nav = e.target.closest('[data-view]');
  if (nav) {
    if (!state.authed) { e.preventDefault(); renderLogin(); return; }
    // 一级切页：落在一级页面的合理首屏，不继承上一页的滚动。
    const target = `#/${nav.dataset.view}`;
    if (location.hash === target) { scrollToTopNow(); return; }
    setScrollIntent('top');
    location.hash = target;
    return;
  }

  // 返回条。原来的 <button data-go="tasks"> 落到下面 data-go 分支，
  // 而那个分支只认 href——按钮没有 href，所以点了什么都没发生。
  const back = e.target.closest('[data-back]');
  if (back) {
    e.preventDefault();
    // 返回列表：回到刚才那一屏，不是一律滚顶。
    setScrollIntent('restore');
    const target = back.dataset.back;
    if (location.hash === target) { applyScroll(); return; }
    location.hash = target;
    return;
  }

  // 「待我确认」：旧实现 data-go="#/me"，从「我的」页内点同 hash 不触发路由，
  // 等于死链；从别的页点进来也只是回到「我的」而看不到候选卡片。
  const kp = e.target.closest('[data-kp-jump]');
  if (kp) {
    const revealKp = () => {
      const card = document.getElementById('kp-card');
      const zone = card || document.getElementById('me-knowledge-zone') || document.getElementById('knowledge-pending');
      if (zone) zone.scrollIntoView({ behavior: 'smooth', block: 'start' });
    };
    if (location.hash === '#/me') revealKp();
    else { kpJumpPending = true; location.hash = '#/me'; }
    return;
  }

  const go = e.target.closest('[data-go]');
  if (go) {
    // data-go 本身就是路由（不是 href）。原来只读 href 才导致返回失效。
    const target = go.getAttribute('href') || go.dataset.go;
    if (target) {
      // 从列表进详情：详情页从自己的开头读起。
      setScrollIntent('top');
      location.hash = target.replace('#', '');
      return;
    }
  }

  // 草案/变更：**按对象类型**开详情，不能拼成任务链接。
  // 在审核队列这个二级面板里展示加载、正文或错误重试。
  const qOpen = e.target.closest('[data-q-open]');
  if (qOpen) {
    e.preventDefault();
    openReviewQueue({
      kind: qOpen.dataset.qKind,
      id: qOpen.dataset.qOpen,
      mode: qOpen.dataset.qMode || 'review',
    });
    return;
  }

  // 整行可点的列表项（项目行、任务行）。它们是 <button> 且只带 href，
  // 不在 data-go / data-view / data-back 任何一个选择器里 —— 点了没反应。
  const empOpen = e.target.closest('[data-emp-open]');
  if (empOpen) {
    // UX04：进详情前把名单的上下文存下来（展开状态、筛选、滚动位置、焦点行），
    // 返回时原样还原——否则每次看一个员工都要重新找入口、展开、定位。
    const sec = document.querySelector('#sec-emp');
    state.empReturnCtx = {
      open: !!(sec && !sec.hasAttribute('hidden')),
      filter: state.empFilter || 'active',
      scrollY: window.scrollY || 0,
      focusId: empOpen.dataset.empOpen || '',
    };
    location.hash = `#/employees/${empOpen.dataset.empOpen}`;
    return;
  }

  const rowLink = e.target.closest('a.rowlink, button.rowlink');
  if (rowLink) {
    const href = rowLink.getAttribute('href');
    if (href) { location.hash = href.replace('#', ''); return; }
  }
});

window.addEventListener('hashchange', (e) => {
  const oldHash = hashFromUrl(e.oldURL);
  const newHash = location.hash;
  // 离开这一屏时先把它的位置存下来，返回时才有原上下文可回。
  if (oldHash) saveScrollFor(oldHash);
  // 来源页 = 刚才那一屏。详情页据此决定返回去哪儿、叫什么。
  // 原来只在「落到列表页时」记录，导致「项目详情 → 任务详情」也回不到项目。
  if (/^#\/(home|projects|tasks|me|employees)(\/|$)/.test(oldHash || '')) {
    state.origin = oldHash;
    try { sessionStorage.setItem('cube:origin', oldHash); } catch { /* 忽略 */ }
  }
  // 滚动意图：默认「从详情退回列表 → 恢复原位置；其余 → 一级首屏」。
  // 点击处理里已经明确过意图的（一级切页、返回条）不覆盖。
  if (!scrollIntent) {
    scrollIntent = (isDetailHash(oldHash) && !isDetailHash(newHash)) ? 'restore' : 'top';
  }
  // 一次性明文只在当前页展示；离开本页就清掉，不让它一直挂在屏幕上。
  // 不做持久化，也就没有"下次还能看到"的可能。
  const panel = $('#issued-token-box');
  if (panel) { panel.innerHTML = ''; panel.dataset.actor = ''; }
  route();
});

// 先确认身份：网页会话优先；没有会话再回退到本机保存的令牌（兼容旧接入）。
// UX-01：真实企业名称只在有合法身份时显示；无身份一律回退通用名，绝不残留上一企业。
function applyOrgIdentity(name) {
  const clean = (typeof name === 'string' ? name.trim() : '');
  state.organization = clean || null;
  document.title = clean ? (clean + '｜' + BRAND.product_name) : BRAND.product_name;
  const el = document.getElementById('brand-org');
  if (el) {
    if (clean) { el.textContent = '· ' + clean; el.hidden = false; }
    else { el.textContent = ''; el.hidden = true; }
  }
}
async function refreshOrgIdentity() {
  try {
    const st = await api('/v1/setup/state');
    applyOrgIdentity(st && st.organization && st.organization.name);
  } catch { applyOrgIdentity(''); }
}
async function boot() {
  applyOrgIdentity(""); // 无身份先回退通用名，绝不残留上一企业
  try {
    const me = await api('/v1/auth/me');
    state.authed = true;
    setChromeVisible(true);
    state.me = me.account;
    state.isAdmin = !!me.account.browser_admin;
    const now = new Date();
    const wd = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'][now.getDay()] || '';
    const dateEl = $('#who-date');
    if (dateEl) dateEl.textContent = `${now.getMonth() + 1}月${now.getDate()}日 · ${wd}`;
    const nameEl = $('#who-name');
    if (nameEl) nameEl.textContent = me.account.name || kindText(me.account.kind);
    const avaEl = $('#who-avatar');
    if (avaEl) {
      const who = me.account.name || me.account.login_name;
      // ★ 2026-11-28：优先用上传的头像，取不到自动回落首字+色号。
      //   没上传过就不发那个请求（否则每次刷首都白拉一次 404）。
      const url = me.account.has_avatar ? avatarImgUrl(me.account.actor_id) : '';
      if (url) {
        avaEl.innerHTML = `<img class="avatar-img" src="${esc(url)}" alt="" `
          + `onerror="this.remove();this.parentNode.textContent='${esc(avatarChar(who))}'">`;
        avaEl.setAttribute('data-tone', avatarTone(who));   // 固定配色，同一人每次一样
      } else {
        avaEl.textContent = avatarChar(who);
        avaEl.setAttribute('data-tone', avatarTone(who));
      }
    }
    await refreshOrgIdentity();
    sessionLive = true; // 业务身份已确立，此后的 401 视为会话失效
    if (me.account.must_change_password) {
      // 初始密码状态下后端只放行改密码/查本人/退出。
      // 前端必须把人直接送到「我的」的改密表单，否则就是一张
      // 「读取失败」的死胡同——用户既不知道为什么，也不知道下一步点哪。
      location.hash = '#/me';
      // 用 setNotice 而不是 banner()：route() 一开头会 banner(''),
      // 一次性的提示会被自己抹掉，页面上只剩空横幅和一片空态。
      setNotice('你还在用初始密码。请先在下面改成自己的密码，之后才能用其他功能。', 'info');
      await route();
      return;
    }
    try { state.identity = await api('/v1/my/identity'); }
    catch { state.identity = null; }
  } catch (e) {
    if (e.status === 401 || e.code === 'UNAUTHORIZED') {
      state.authed = false;
      if (token()) {
        try {
          state.identity = await api('/v1/my/identity');
          $('#who').textContent = state.identity.actor_id +
            (state.identity.kind === 'agent' ? '（AI 员工）' : '');
          await refreshOrgIdentity();
          sessionLive = true; // Bearer 回退身份已确立
          state.authed = true;
          setChromeVisible(true);
          await route();
          return;
        } catch { /* 令牌也不行就回登录页 */ }
      }
      state.identity = null;
      renderLogin();
      return;
    }
    banner(e.message, 'err');
  }
  await route();
}

(async function start() {
  // 必须等 DOM 就绪再查身份。app.js 是 module（延迟执行），首次进页面时
  // #who 还没建好，顶栏会先渲染成「未登录」，要刷新一次才对——
  // 已登录用户第一眼看到的是错的状态。
  if (document.readyState === 'loading') {
    await new Promise((r) => document.addEventListener('DOMContentLoaded', r, { once: true }));
  }
  await boot();
})();

// 页面就绪即加载品牌配置（module 是 defer，此时 DOM 已可操作）
loadBrand();

// 深浅色切换按钮（2026-11-28）：挂在 DOM 就绪后，与 loadBrand 无关 ——
// 它是纯本机操作，不依赖服务端接口，接口失败也能切。
(function wireThemeToggle() {
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', wireThemeToggle, { once: true });
    return;
  }
  var btn = document.getElementById('theme-toggle');
  if (!btn) return;
  btn.addEventListener('click', function () {
    toggleTheme();
  });
  // 按钮上的提示文案要跟当前主题对得上（首帧可能还没跑完 loadBrand）。
  var now = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
  var label = now === 'dark' ? '切换到浅色模式' : '切换到深色模式';
  btn.setAttribute('aria-label', label);
  btn.setAttribute('title', label);
  btn.setAttribute('aria-pressed', now === 'dark' ? 'true' : 'false');
})();
