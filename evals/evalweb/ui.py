"""平台页面外壳、导航与各功能页。

页面：结果 / 评测集 / 被测环境 / 批次对比四页，以及批次看板、用例详情、运行轨迹、
人工复核、发起批次与批次详情。页面内容以平台生成的结果为准，图表用内联 SVG，不加载外部资源。

设计规范与 evals/evalkit/dashboard.py 一致：
  * 系统无衬线字体；蓝色 --series-1 为唯一数据主色；细线表格与卡片；
  * 亮/暗主题默认跟随系统，页头按钮可手动切换（localStorage 键 evalweb-theme，循环 跟随系统→浅色→深色）；
  * 面向桌面浏览器，最小宽度 1280 像素；页面不加载任何外部资源。

安全约定：
  * 所有动态文本必须经 esc() 转义（html.escape）后写入；
  * 内联样式与脚本使用 CSP nonce（api.py 每次响应生成），页面不使用 style 属性；
  * 页面脚本只调用同源 JSON 接口（写请求带 X-Evalweb 头），动态文本用 textContent/value 写入。
"""
from __future__ import annotations

import datetime as dt
import html
import math
from urllib.parse import quote, urlencode

from . import PLATFORM_NAME, PLATFORM_TAGLINE

THEME_STORAGE_KEY = 'evalweb-theme'

# (导航键, 显示名, 路径)：本版无账号，导航只有四个功能页。
NAV_ITEMS = (
    ('results', '结果', '/results'),
    ('dataset', '评测集', '/dataset'),
    ('environments', '被测环境', '/environments'),
    ('compare', '批次对比', '/compare'),
)

# 各功能页的占位说明。
PAGES = {
    'results': {
        'title': '结果',
        'summary': '按评测集版本查看批次与关键指标，并从结果页发起新的评测批次。',
        'planned': (
            '评测集版本切换：查看某个版本下的全部批次',
            '批次列表：状态、进度、7 项关键指标、完整性与人工复核进度',
            '批次看板与用例详情下钻（系统回答、证据、评分理由、运行轨迹）',
            '发起批次入口：被测环境、批次类型、用例范围与参数',
        ),
    },
    'dataset': {
        'title': '评测集',
        'summary': '查看当前冻结的评测集、配额与用例金标，并在需要时重新冻结。',
        'planned': (
            '概览：版本、冻结时间、文件指纹、业务基准日、法规切块版本',
            '分母与配额核对、未就绪用例及原因',
            '用例浏览与筛选：路由金标、SQL 标准结果、必要证据组、答案要点',
            '历史版本与冻结操作；dataset.yaml 改动后提示“需要重新冻结”',
        ),
    },
    'environments': {
        'title': '被测环境',
        'summary': '登记被测系统环境并检查可用性；评测批次从这里选择被测环境。',
        'planned': (
            '环境列表：名称、接口地址、评测 Key（只显示掩码）、每分钟上限、备注',
            '连通性检查：账号角色、数据范围、模型环节、法规切块版本、配置指纹',
            '登记、修改、删除被测环境',
            '存在排队或执行中批次的环境不能修改或删除',
        ),
    },
    'compare': {
        'title': '批次对比',
        'summary': '把一个或多个已评分批次放在一起，比较指标并检查可比性。',
        'planned': (
            '选择 2 个及以上已评分批次，并排对比 7 项指标与分类型结果',
            '可比性检查：评测集版本、批次类型、用例集合、重复次数、业务基准日',
            '按环境快速选择各环境最新正式批次',
            '逐题差异：同一目标上结果不同的列表',
        ),
    },
}


def esc(value) -> str:
    """转义动态文本（None 视为空串）。"""
    return html.escape('' if value is None else str(value), quote=True)


# ------------------------------------------------------------------ style / theme
STYLE = r"""
:root { color-scheme: light;
  --page:#f9f9f7; --surface-1:#fcfcfb; --surface-2:#f0efec; --text-primary:#0b0b0b; --text-secondary:#52514e;
  --muted:#898781; --grid:#e1e0d9; --axis:#c3c2b7; --border:rgba(11,11,11,.10); --series-1:#2a78d6;
  --good:#0ca30c; --warning:#fab219; --critical:#d03b3b; }
@media (prefers-color-scheme: dark) { :root:where(:not([data-theme="light"])) { color-scheme: dark;
  --page:#0d0d0d; --surface-1:#1a1a19; --surface-2:#242422; --text-primary:#f0efec; --text-secondary:#c3c2b7;
  --muted:#898781; --grid:#2c2c2a; --axis:#383835; --border:rgba(255,255,255,.10); --series-1:#3987e5;
  --good:#3fbf3f; --warning:#fab219; --critical:#e45757; } }
:root[data-theme="dark"] { color-scheme: dark;
  --page:#0d0d0d; --surface-1:#1a1a19; --surface-2:#242422; --text-primary:#f0efec; --text-secondary:#c3c2b7;
  --muted:#898781; --grid:#2c2c2a; --axis:#383835; --border:rgba(255,255,255,.10); --series-1:#3987e5;
  --good:#3fbf3f; --warning:#fab219; --critical:#e45757; }
* { box-sizing: border-box; }
html { background: var(--page); }
body { margin:0; min-width:1280px; background:var(--page); color:var(--text-primary);
  font:14px/1.55 system-ui,-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
  -webkit-font-smoothing:antialiased; }
a { color:var(--series-1); text-decoration:none; }
a:hover { text-decoration:underline; }
a:focus-visible, button:focus-visible { outline:2px solid var(--series-1); outline-offset:2px; }
.shell { max-width:1680px; margin:0 auto; padding:0 40px 32px; }
header.top { display:flex; align-items:baseline; justify-content:space-between; gap:24px; padding:22px 0 14px; }
.brand { display:flex; align-items:baseline; gap:12px; min-width:0; }
.brand h1 { margin:0; font-size:20px; font-weight:600; letter-spacing:.01em; white-space:nowrap; }
.tagline { color:var(--muted); font-size:12.5px; white-space:nowrap; }
.theme-btn { flex:none; font:inherit; font-size:12.5px; color:var(--text-secondary); background:var(--surface-1);
  border:1px solid var(--border); border-radius:6px; padding:4px 10px; cursor:pointer; }
.theme-btn:hover { background:var(--surface-2); color:var(--text-primary); }
nav.main-nav { display:flex; gap:26px; border-bottom:1px solid var(--grid); }
nav.main-nav a { display:inline-block; padding:9px 2px 10px; margin-bottom:-1px; color:var(--text-secondary);
  border-bottom:2px solid transparent; font-weight:500; }
nav.main-nav a:hover { color:var(--text-primary); text-decoration:none; }
nav.main-nav a.active { color:var(--series-1); border-bottom-color:var(--series-1); }
main { padding:24px 0 0; display:grid; gap:20px; }
.layout { display:grid; grid-template-columns:minmax(0,1.9fr) minmax(360px,1fr); gap:20px; align-items:start; }
.card { background:var(--surface-1); border:1px solid var(--border); border-radius:10px; padding:18px 20px; min-width:0; }
.card h2 { margin:0 0 2px; font-size:15px; font-weight:600; }
.card .sub { color:var(--text-secondary); font-size:12.5px; margin-bottom:14px; }
.card.narrow { max-width:640px; }
.section-title { margin:22px 0 8px; font-size:13px; font-weight:600; color:var(--text-secondary); }
.placeholder { border:1px dashed var(--axis); border-radius:8px; padding:22px 18px; text-align:center;
  color:var(--muted); font-size:13px; background:var(--page); }
.placeholder strong { display:block; margin-bottom:4px; color:var(--text-secondary); font-weight:600; font-size:13.5px; }
.plan { margin:0; padding-left:20px; color:var(--text-secondary); font-size:13px; line-height:1.85; }
.status-list { list-style:none; margin:0; padding:0; display:grid; gap:9px; font-size:13px; color:var(--text-secondary); }
.status-list li { display:grid; grid-template-columns:20px minmax(0,1fr); gap:7px; align-items:baseline; }
.mark { font-weight:700; text-align:center; font-size:12px; }
.mark.ok { color:var(--good); }
.mark.todo { color:var(--muted); }
.kv { display:grid; grid-template-columns:92px minmax(0,1fr); gap:7px 14px; margin:0; font-size:13px; }
.kv dt { color:var(--text-secondary); }
.kv dd { margin:0; color:var(--text-primary); word-break:break-all; font-variant-numeric:tabular-nums; }
.error-code { font-size:12.5px; color:var(--muted); letter-spacing:.08em; text-transform:uppercase; margin-bottom:2px; }
.actions { margin:16px 0 0; font-size:13px; }
.foot { display:flex; justify-content:space-between; gap:16px; margin-top:28px; padding-top:14px;
  border-top:1px solid var(--grid); color:var(--muted); font-size:12px; }
[hidden] { display:none !important; }
.page-head { display:flex; align-items:center; justify-content:space-between; gap:16px; }
.page-title { margin:0; font-size:22px; font-weight:600; letter-spacing:.01em; }
.btn { appearance:none; font:inherit; font-size:13px; line-height:1.2; padding:7px 14px; border-radius:6px;
  border:1px solid var(--border); background:var(--surface-1); color:var(--text-primary); cursor:pointer; }
.btn:hover:not(:disabled) { background:var(--surface-2); }
.btn.primary { background:var(--series-1); border-color:var(--series-1); color:#fff; }
.btn.primary:hover:not(:disabled) { filter:brightness(1.08); }
.btn.danger { color:var(--critical); }
.btn.small { padding:4px 10px; font-size:12.5px; }
.btn:disabled { opacity:.45; cursor:not-allowed; }
.btn-row { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
.data-table { width:100%; border-collapse:collapse; font-size:13.5px; }
.data-table th { text-align:left; font-weight:500; color:var(--muted); font-size:12.5px;
  padding:7px 12px 10px; border-bottom:1px solid var(--grid); white-space:nowrap; }
.data-table td { padding:12px; border-bottom:1px solid var(--grid); vertical-align:middle; }
.data-table tr:last-child td { border-bottom:none; }
.data-table th.num, .data-table td.num { text-align:right; font-variant-numeric:tabular-nums; }
.data-table .env-name { font-weight:500; }
.data-table .empty { text-align:center; color:var(--muted); padding:28px 12px; }
.nowrap { white-space:nowrap; }
.mono { font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace; font-size:12px; }
.muted { color:var(--muted); }
.mark.fail { color:var(--critical); }
.data-table .check-summary { margin-left:4px; }
.check-summary.ok { color:var(--good); }
.check-summary.fail { color:var(--critical); }
.hint { margin:12px 0 0; color:var(--muted); font-size:12px; }
.form-grid { display:grid; grid-template-columns:120px minmax(0,1fr) 120px minmax(0,1fr);
  gap:13px 16px; align-items:center; }
.form-grid > label { color:var(--text-secondary); font-size:13px; }
.form-grid .span-3 { grid-column:span 3; }
.form-grid .span-4 { grid-column:1 / -1; }
.form-grid input, .form-grid textarea { font:inherit; font-size:13px; color:var(--text-primary);
  background:var(--page); border:1px solid var(--axis); border-radius:6px; padding:7px 10px; width:100%; }
.form-grid input:focus, .form-grid textarea:focus { outline:2px solid var(--series-1); outline-offset:-1px; }
.form-grid input::placeholder, .form-grid textarea::placeholder { color:var(--muted); }
.form-grid textarea { min-height:64px; resize:vertical; }
.form-actions { display:flex; justify-content:flex-end; gap:10px; }
.banner { border:1px solid var(--border); border-radius:8px; padding:10px 14px; font-size:13px;
  background:var(--surface-1); }
.banner.error { border-color:var(--critical); color:var(--critical); }
.check-list { list-style:none; margin:0; padding:0; display:grid; gap:9px; font-size:13px; }
.check-list li { display:grid; grid-template-columns:18px 130px minmax(0,1fr); gap:8px; align-items:baseline; }
.check-label { color:var(--text-secondary); }
.check-detail { color:var(--text-primary); word-break:break-word; }
.status-chip { display:inline-flex; align-items:center; gap:5px; font-size:12.5px; font-weight:500;
  border:1px solid var(--border); border-radius:999px; padding:2px 10px; background:var(--surface-1);
  white-space:nowrap; }
.status-chip .status-icon { font-size:10px; line-height:1; }
.status-chip.ok { color:var(--good); border-color:var(--good); }
.status-chip.fail { color:var(--critical); border-color:var(--critical); }
.status-chip.warn { color:var(--text-primary); border-color:var(--warning); }
.status-chip.warn .status-icon { color:var(--warning); }
.status-chip.run { color:var(--series-1); border-color:var(--series-1); }
.status-chip.todo { color:var(--muted); }
.progress-track { height:8px; border-radius:4px; background:var(--surface-2);
  border:1px solid var(--border); overflow:hidden; }
.progress-fill { height:100%; width:0; background:var(--series-1); transition:width .3s ease; }
.progress-line { display:flex; justify-content:space-between; gap:12px; align-items:baseline;
  font-size:13px; margin-bottom:7px; font-variant-numeric:tabular-nums; }
.progress-line .muted { font-size:12.5px; }
.phase-row { display:flex; gap:8px; flex-wrap:wrap; margin:0 0 14px; }
.phase { font-size:12.5px; color:var(--text-secondary); border:1px solid var(--border);
  border-radius:6px; padding:3px 10px; background:var(--page); }
.phase.done { color:var(--good); border-color:var(--good); }
.phase.active { color:var(--series-1); border-color:var(--series-1); }
.phase.fail { color:var(--critical); border-color:var(--critical); }
.metric-grid { display:grid; grid-template-columns:repeat(4, minmax(0,1fr)); gap:10px; margin:0 0 4px; }
.metric { border:1px solid var(--border); border-radius:8px; padding:9px 12px; min-width:0; }
.metric .metric-k { color:var(--muted); font-size:12px; }
.metric .metric-v { font-size:16px; font-weight:600; font-variant-numeric:tabular-nums; margin-top:2px; }
.metric .metric-note { color:var(--muted); font-size:11.5px; }
.radio-row { display:flex; gap:22px; align-items:center; font-size:13px; color:var(--text-primary); }
.radio-row label { display:inline-flex; gap:6px; align-items:center; color:var(--text-primary); }
.form-grid select { font:inherit; font-size:13px; color:var(--text-primary); background:var(--page);
  border:1px solid var(--axis); border-radius:6px; padding:7px 10px; width:100%; }
.form-grid select:focus { outline:2px solid var(--series-1); outline-offset:-1px; }
.form-grid input[type="radio"], .form-grid input[type="checkbox"] { width:auto; }
.banner.ok { border-color:var(--good); color:var(--good); }
.banner.warn { border-color:var(--warning); color:var(--text-primary); }
.case-group { border-top:1px solid var(--grid); padding-top:12px; margin-top:12px; }
.case-group:first-child { border-top:none; padding-top:0; margin-top:0; }
.case-group-head { display:flex; justify-content:space-between; align-items:center; gap:12px; margin-bottom:8px; }
.case-group-head h3 { margin:0; font-size:13px; font-weight:600; }
.case-group-head .muted { font-size:12px; font-weight:400; margin-left:6px; }
.selection-grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(190px, 1fr)); gap:5px 16px; }
.case-option { display:flex; align-items:baseline; gap:7px; font-size:12.5px; color:var(--text-secondary); }
.case-option input { width:auto; margin:0; }
.case-option .cid { color:var(--text-primary); font-variant-numeric:tabular-nums; }
.case-option .mark { font-size:11px; }
.log-box { margin:0; font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;
  font-size:12px; line-height:1.65; color:var(--text-primary); background:var(--page);
  border:1px solid var(--grid); border-radius:8px; padding:10px 12px; max-height:360px;
  overflow:auto; white-space:pre-wrap; word-break:break-word; }
.kv.wide { grid-template-columns:150px minmax(0,1fr); }
.check-list.compact li { grid-template-columns:18px 116px minmax(0,1fr); }
.problem-list { margin:8px 0 0; padding-left:20px; color:var(--critical); font-size:13px; line-height:1.7; }
.warning-list { margin:8px 0 0; padding-left:20px; color:var(--text-secondary); font-size:13px; line-height:1.7; }
.file-list { list-style:none; margin:0; padding:0; display:grid; gap:6px; font-size:12.5px; }
.file-list li { display:flex; gap:8px; align-items:baseline; }
.link-row { display:flex; gap:14px; align-items:center; font-size:13px; flex-wrap:wrap; }
.form-grid .form-actions { margin-top:4px; }
.version-row { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin:0 0 14px; font-size:13px; }
.version-row a { padding:3px 10px; border:1px solid var(--border); border-radius:999px; color:var(--text-secondary); }
.version-row a:hover { text-decoration:none; background:var(--surface-2); color:var(--text-primary); }
.version-row a.active { color:var(--series-1); border-color:var(--series-1); }
.data-table .status-col { white-space:nowrap; }
a.btn { display:inline-block; }
a.btn:hover { text-decoration:none; }
.stack { display:grid; gap:20px; min-width:0; }
.layout > .stack, .layout > aside { min-width:0; }

/* ---- 结果首页与批次看板 ---- */
:root { --seq-1:#e9f1fb; --seq-2:#c6dbf4; --seq-3:#8fbae9; --seq-4:#4f92dd; --seq-5:#2a78d6;
  --seq-ink-1:var(--text-primary); --seq-ink-2:var(--text-primary); --seq-ink-3:var(--text-primary);
  --seq-ink-4:#ffffff; --seq-ink-5:#ffffff; }
@media (prefers-color-scheme: dark) { :root:where(:not([data-theme="light"])) {
  --seq-1:#16304f; --seq-2:#1d4470; --seq-3:#27619d; --seq-4:#3e83c8; --seq-5:#57a0e6;
  --seq-ink-1:var(--text-primary); --seq-ink-2:var(--text-primary); --seq-ink-3:var(--text-primary);
  --seq-ink-4:#ffffff; --seq-ink-5:#ffffff; } }
:root[data-theme="dark"] { --seq-1:#16304f; --seq-2:#1d4470; --seq-3:#27619d; --seq-4:#3e83c8; --seq-5:#57a0e6;
  --seq-ink-1:var(--text-primary); --seq-ink-2:var(--text-primary); --seq-ink-3:var(--text-primary);
  --seq-ink-4:#ffffff; --seq-ink-5:#ffffff; }
.mark.warn { color:var(--warning); }
.badge { display:inline-block; border:1px solid var(--border); border-radius:999px; padding:1px 8px;
  font-size:11.5px; color:var(--text-secondary); white-space:nowrap; }
.badge.info { color:var(--series-1); border-color:var(--series-1); }
.badge.warn { color:var(--warning); border-color:var(--warning); }
.badge.ok { color:var(--good); border-color:var(--good); }
.version-tabs { display:flex; gap:8px; flex-wrap:wrap; margin:0 0 10px; font-size:13px; }
.version-tabs a { padding:3px 11px; border:1px solid var(--border); border-radius:999px; color:var(--text-secondary); }
.version-tabs a:hover { background:var(--surface-2); color:var(--text-primary); text-decoration:none; }
.version-tabs a.active { color:var(--series-1); border-color:var(--series-1); background:var(--page); font-weight:500; }
.version-note { color:var(--text-secondary); font-size:12.5px; margin:0 0 10px; }
.version-note b { color:var(--text-primary); font-weight:600; }
.meta-line { display:flex; flex-wrap:wrap; gap:6px 20px; font-size:12.5px; color:var(--text-secondary); }
.meta-line b { font-weight:500; color:var(--text-primary); }
.cell-sub { color:var(--muted); font-size:11.5px; margin-top:1px; }
.metric-lines { font-variant-numeric:tabular-nums; white-space:nowrap; font-size:12.5px; }
.metric-lines .muted { font-size:11.5px; margin-top:1px; }
.table-scroll { overflow-x:auto; }
.results-table { font-size:13px; }
.results-table th, .results-table td { padding:10px 8px; }
.results-table .metric-lines { font-size:12px; }
.results-table .metric-lines .muted { font-size:11px; }
.results-table .progress-col { min-width:104px; }
.results-table .progress-line { white-space:nowrap; font-size:12px; gap:8px; margin-bottom:5px; }
.results-table .progress-line .muted { font-size:11.5px; }
.trend-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:14px; }
.trend-chart { border:1px solid var(--border); border-radius:8px; padding:10px 12px 4px; min-width:0; background:var(--page); }
.trend-chart h3 { margin:0 0 1px; font-size:13px; font-weight:600; }
.trend-chart .sub { color:var(--muted); font-size:11.5px; margin-bottom:2px; }
.chart-wrap { overflow-x:auto; }
.chart-wrap svg { display:block; width:100%; height:auto; overflow:visible; }
svg text { font-size:11px; }
svg .chart-text { fill:var(--text-secondary); }
svg .chart-muted { fill:var(--muted); }
svg .chart-grid { stroke:var(--grid); stroke-width:1; }
svg .chart-axis { stroke:var(--axis); stroke-width:1; }
svg .series-line { fill:none; stroke:var(--series-1); stroke-width:2; }
svg .series-dot { fill:var(--series-1); stroke:var(--surface-1); stroke-width:2; }
svg .chart-bar { fill:var(--series-1); }
svg .chart-mean { stroke:var(--text-primary); stroke-width:2; stroke-linecap:round; }
svg .dot-done { fill:var(--series-1); stroke:var(--surface-1); stroke-width:2; }
svg .dot-open { fill:var(--surface-1); stroke:var(--series-1); stroke-width:2; }
.legend { display:flex; flex-wrap:wrap; gap:14px; font-size:12px; color:var(--text-secondary); margin:2px 0 6px; }
.legend i { display:inline-block; margin-right:5px; vertical-align:-1px; }
.legend i.swatch-dot { width:9px; height:9px; border-radius:50%; background:var(--series-1); }
.legend i.swatch-ring { width:9px; height:9px; border-radius:50%; background:var(--surface-1); border:2px solid var(--series-1); }
.legend i.swatch-line { width:14px; height:2px; background:var(--text-primary); vertical-align:2px; }
.case-table td.q { max-width:420px; }
.case-table td.q span { display:inline-block; max-width:420px; overflow:hidden; text-overflow:ellipsis;
  white-space:nowrap; vertical-align:bottom; }
.heat-table th.row-head { text-align:left; }
.heat-table td.heat { text-align:center; font-variant-numeric:tabular-nums; font-weight:500; }
.heat-0 { background:var(--surface-2); color:var(--muted); }
.heat-1 { background:var(--seq-1); color:var(--seq-ink-1); }
.heat-2 { background:var(--seq-2); color:var(--seq-ink-2); }
.heat-3 { background:var(--seq-3); color:var(--seq-ink-3); }
.heat-4 { background:var(--seq-4); color:var(--seq-ink-4); }
.heat-5 { background:var(--seq-5); color:var(--seq-ink-5); }
.dash-metrics .metric-v { font-size:21px; }
.page-head { flex-wrap:wrap; }
.page-head > .btn-row { flex-wrap:nowrap; margin-left:auto; }
.breadcrumb { display:flex; gap:8px; align-items:center; font-size:13px; color:var(--text-secondary); }
.case-question { margin:6px 0 0; padding:10px 12px; border:1px solid var(--border); border-radius:8px;
  background:var(--page); font-size:14px; line-height:1.7; white-space:pre-wrap; }
details.datatable { margin-top:10px; }
details.datatable summary { cursor:pointer; color:var(--muted); font-size:12px; }
details.datatable[open] summary { margin-bottom:8px; }
.data-note { color:var(--muted); font-size:12px; margin:8px 0 0; }

/* ---- 用例详情 ---- */
.turn-block { border-top:1px solid var(--grid); padding-top:15px; margin-top:15px; }
.turn-block:first-of-type { border-top:none; padding-top:0; margin-top:0; }
.turn-head { display:flex; align-items:baseline; gap:10px; flex-wrap:wrap; margin:0 0 8px; }
.turn-head h3 { margin:0; font-size:13.5px; font-weight:600; }
.case-question { margin:0; padding:9px 12px; border:1px solid var(--border); border-radius:8px;
  background:var(--page); font-size:13.5px; line-height:1.7; white-space:pre-wrap; word-break:break-word; }
.answer-block { border:1px solid var(--border); border-left:3px solid var(--series-1); border-radius:8px;
  padding:11px 14px; background:var(--surface-1); font-size:13.5px; line-height:1.75;
  white-space:pre-wrap; word-break:break-word; }
.answer-block.empty { color:var(--muted); border-left-color:var(--axis); }
.block-label { color:var(--text-secondary); font-size:12.5px; font-weight:600; margin:13px 0 5px; }
.history-box { border:1px dashed var(--axis); border-radius:8px; padding:10px 12px; margin:0;
  background:var(--page); display:grid; gap:12px; }
.history-item { font-size:12.5px; line-height:1.7; }
.history-q { color:var(--text-secondary); }
.history-a { white-space:pre-wrap; word-break:break-word; margin-top:3px; }
.turn-meta { display:flex; flex-wrap:wrap; gap:5px 18px; font-size:12px; color:var(--muted); margin-top:10px; }
.turn-meta b { color:var(--text-secondary); font-weight:500; }
.turn-meta .mono { color:var(--text-secondary); }
.point-list { margin:5px 0 0; padding-left:20px; font-size:13px; line-height:1.75; }
.point-list li { margin:2px 0; }
.flat-list { margin:5px 0 0; padding-left:20px; font-size:12.5px; line-height:1.75; color:var(--text-secondary); }
.flat-list li { margin:2px 0; }
.target-block { border:1px solid var(--border); border-radius:8px; padding:11px 13px; margin:10px 0 0; background:var(--page); }
.target-head { display:flex; align-items:baseline; gap:10px; flex-wrap:wrap; font-size:13px; font-weight:600; }
.target-head .mono { font-weight:500; }
.kv-line { display:grid; grid-template-columns:108px minmax(0,1fr); gap:5px 12px; margin:8px 0 0; font-size:12.5px; }
.kv-line dt { color:var(--text-secondary); }
.kv-line dd { margin:0; word-break:break-word; line-height:1.65; }
.code-block { margin:4px 0 0; font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;
  font-size:12px; line-height:1.65; background:var(--surface-2); border:1px solid var(--grid);
  border-radius:6px; padding:8px 10px; white-space:pre-wrap; word-break:break-word;
  max-height:300px; overflow:auto; }
.evidence-item { border:1px solid var(--border); border-radius:8px; padding:10px 12px; margin:9px 0 0; background:var(--page); }
.evidence-head { font-size:12.5px; color:var(--text-secondary); line-height:1.65; word-break:break-word; }
.evidence-head .mono { color:var(--text-primary); }
.evidence-item summary { cursor:pointer; color:var(--muted); font-size:12px; margin-top:5px; }
.evidence-text { margin:6px 0 0; font-size:12.5px; line-height:1.7; white-space:pre-wrap; word-break:break-word; }
.tag { display:inline-block; border:1px solid var(--border); border-radius:999px; padding:0 8px;
  font-size:11.5px; color:var(--text-secondary); white-space:nowrap; }
.score-chip { display:inline-block; min-width:50px; text-align:center; font-size:12.5px; font-weight:600;
  border:1px solid var(--border); border-radius:6px; padding:1px 8px; font-variant-numeric:tabular-nums; }
.score-chip.ok { color:var(--good); border-color:var(--good); }
.score-chip.warn { color:var(--warning); border-color:var(--warning); }
.score-chip.fail { color:var(--critical); border-color:var(--critical); }
.score-chip.none { color:var(--muted); }
.point-check { display:grid; grid-template-columns:46px minmax(0,1fr); gap:3px 10px;
  padding:8px 0; border-top:1px solid var(--grid); font-size:12.5px; line-height:1.6; }
.point-check:first-of-type { border-top:none; }
.point-check .pc-status { font-weight:600; text-align:center; }
.pc-覆盖 { color:var(--good); }
.pc-缺失 { color:var(--warning); }
.pc-错误 { color:var(--critical); }
.pc-待评 { color:var(--muted); }
.pc-basis { color:var(--text-secondary); margin-top:2px; }
.problem-item { border-left:2px solid var(--critical); padding:2px 0 2px 10px; margin:8px 0 0; font-size:12.5px; }
.problem-quote { white-space:pre-wrap; word-break:break-word; }
.problem-issue { color:var(--critical); margin-top:3px; }
.no-data { color:var(--muted); font-size:12.5px; margin:8px 0 0; }
.failure-item { border-left:2px solid var(--warning); padding:2px 0 3px 10px; margin:8px 0 0; font-size:12.5px; }
.failure-item .failure-metric { font-weight:600; }
.failure-item .failure-detail { color:var(--text-secondary); margin-top:2px; line-height:1.65; }
.case-table td.q span { max-width:360px; }

/* ---- 运行轨迹 ---- */
.trace-card .sub { margin-bottom:12px; }
.trace-toolbar { display:flex; align-items:center; justify-content:space-between; gap:16px; flex-wrap:wrap;
  border:1px solid var(--border); border-radius:8px; background:var(--page); padding:9px 12px; margin:0 0 12px; }
.trace-stats { display:flex; gap:20px; flex-wrap:wrap; font-size:12.5px; color:var(--muted); }
.trace-stats b { color:var(--text-primary); font-weight:600; font-variant-numeric:tabular-nums; }
.trace-stats b.fail { color:var(--critical); }
.trace-stats .trace-stat-note { color:var(--muted); }
.trace-tabs { display:flex; gap:8px; flex-wrap:wrap; margin:0 0 12px; font-size:13px; }
.trace-tab { appearance:none; font:inherit; font-size:12.5px; line-height:1.2; padding:4px 12px; border-radius:999px;
  border:1px solid var(--border); background:var(--surface-1); color:var(--text-secondary); cursor:pointer; }
.trace-tab:hover { background:var(--surface-2); color:var(--text-primary); }
.trace-tab.active { color:var(--series-1); border-color:var(--series-1); background:var(--page); font-weight:500; }
.trace-panel-head { display:flex; gap:16px; flex-wrap:wrap; font-size:12px; color:var(--muted); margin:0 0 9px; }
.trace-panel-head b { color:var(--text-secondary); font-weight:500; }
.trace-steps { margin:0; padding:0; list-style:none; display:grid; gap:7px; }
.trace-step { border:1px solid var(--border); border-radius:8px; background:var(--page); }
.trace-step[open] { border-color:var(--axis); }
.trace-step.error { border-color:var(--critical); }
.trace-step.error[open] { border-color:var(--critical); }
.trace-summary { display:grid; gap:3px; padding:8px 12px; cursor:pointer; list-style:none; }
.trace-summary::-webkit-details-marker { display:none; }
.trace-line1 { display:flex; gap:9px; align-items:baseline; flex-wrap:wrap; font-size:12.5px; }
.trace-seq { color:var(--muted); font-variant-numeric:tabular-nums; min-width:30px; }
.trace-node { font-weight:600; color:var(--text-primary); }
.trace-event { color:var(--muted); }
.trace-time { color:var(--text-secondary); font-variant-numeric:tabular-nums; }
.trace-dur { color:var(--text-secondary); }
.trace-badge { font-size:11.5px; color:var(--critical); border:1px solid var(--critical); border-radius:999px;
  padding:0 7px; white-space:nowrap; }
.trace-toggle { margin-left:auto; color:var(--muted); font-size:11.5px; }
.trace-toggle::before { content:'展开'; }
.trace-step[open] .trace-toggle::before { content:'收起'; }
.trace-io-line { display:grid; grid-template-columns:32px minmax(0,1fr); gap:8px; align-items:baseline; font-size:12px; }
.trace-io-tag { color:var(--muted); }
.trace-io-text { color:var(--text-secondary); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.trace-io-text.is-missing { color:var(--muted); font-style:italic; }
.trace-body { border-top:1px dashed var(--grid); padding:10px 12px 12px; display:grid; gap:10px; }
.trace-meta { display:flex; gap:14px; flex-wrap:wrap; font-size:11.5px; color:var(--muted); }
.trace-error { border-left:2px solid var(--critical); background:var(--surface-2); border-radius:4px;
  padding:6px 10px; font-size:12.5px; color:var(--critical); line-height:1.6; word-break:break-word; }
.trace-cols { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:16px; }
.trace-col .block-label { margin-top:0; }
.trace-kv { display:grid; gap:6px; }
.trace-kv-row { display:grid; grid-template-columns:104px minmax(0,1fr); gap:8px; font-size:12.5px; line-height:1.6; }
.trace-kv-key { color:var(--text-secondary); }
.trace-kv-val { word-break:break-word; white-space:pre-wrap; }
.trace-full { margin:3px 0 0; }
.trace-full summary { cursor:pointer; color:var(--muted); font-size:11.5px; }
.trace-missing { color:var(--muted); font-size:12.5px; margin:0; font-style:italic; }
.trace-raw { margin-top:2px; }
.trace-raw summary { cursor:pointer; color:var(--muted); font-size:12px; }
.trace-empty { color:var(--muted); font-size:12.5px; border:1px dashed var(--axis); border-radius:8px;
  padding:14px 16px; background:var(--page); }
.trace-note { color:var(--muted); font-size:12px; margin:10px 0 0; }

/* ---- 在线人工复核 ---- */
.review-progress-grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:14px; }
.review-progress-grid.compact { grid-template-columns:minmax(0,1fr); gap:10px; }
.review-progress-card { border:1px solid var(--border); border-radius:8px; padding:11px 13px;
  background:var(--page); min-width:0; }
.review-progress-card .progress-line { margin-bottom:6px; font-size:12.5px; }
.review-progress-card .cell-sub { margin-top:7px; }
.review-tabs { display:flex; gap:8px; flex-wrap:wrap; margin:0 0 12px; font-size:13px; }
.review-tabs a { padding:3px 11px; border:1px solid var(--border); border-radius:999px;
  color:var(--text-secondary); }
.review-tabs a:hover { background:var(--surface-2); color:var(--text-primary); text-decoration:none; }
.review-tabs a.active { color:var(--series-1); border-color:var(--series-1); background:var(--page);
  font-weight:500; }
.review-table td.q { max-width:360px; }
.review-table td.q span { display:inline-block; max-width:360px; overflow:hidden; text-overflow:ellipsis;
  white-space:nowrap; vertical-align:bottom; }
.review-state { white-space:nowrap; }
.review-form .review-field { margin:0 0 13px; }
.review-form .review-field > label, .review-form .review-field-label { display:block;
  color:var(--text-secondary); font-size:12.5px; font-weight:600; margin-bottom:5px; }
.review-form textarea, .review-form input[type="text"] { font:inherit; font-size:13px;
  color:var(--text-primary); background:var(--page); border:1px solid var(--axis); border-radius:6px;
  padding:7px 10px; width:100%; }
.review-form textarea:focus, .review-form input[type="text"]:focus { outline:2px solid var(--series-1);
  outline-offset:-1px; }
.review-form textarea { min-height:92px; resize:vertical; }
.review-score-options { display:flex; gap:8px; flex-wrap:wrap; }
.score-option { display:inline-flex; align-items:center; gap:6px; border:1px solid var(--border);
  border-radius:8px; padding:7px 12px; cursor:pointer; background:var(--page); font-size:13px; }
.score-option:has(input:checked) { border-color:var(--series-1); color:var(--series-1);
  background:var(--surface-2); }
.score-option input { accent-color:var(--series-1); margin:0; }
.review-form .form-foot { display:flex; align-items:center; justify-content:space-between; gap:10px;
  margin-top:4px; }
.review-form .counter { color:var(--muted); font-size:11.5px; font-variant-numeric:tabular-nums; }
.review-status { margin-top:12px; }
.review-history { display:grid; gap:0; }
.review-history-item { border-top:1px solid var(--grid); padding:11px 0; font-size:12.5px; }
.review-history-item:first-child { border-top:none; padding-top:2px; }
.review-history-head { display:flex; gap:8px 14px; align-items:baseline; flex-wrap:wrap; }
.review-history-note { margin-top:5px; white-space:pre-wrap; word-break:break-word; line-height:1.7; }
.review-current { color:var(--series-1); }
.review-subscore { font-variant-numeric:tabular-nums; }
.review-empty { color:var(--muted); font-size:12.5px; margin:6px 0 0; }
.review-hit-by { color:var(--text-secondary); font-size:11.5px; margin-top:2px; }

/* ---- 评测集浏览与冻结 ---- */
.dataset-cards { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:12px; }
.dataset-card { background:var(--surface-1); border:1px solid var(--border); border-radius:10px;
  padding:14px 16px; min-width:0; }
.dataset-card .k { color:var(--muted); font-size:12px; }
.dataset-card .v { font-size:21px; font-weight:600; margin-top:3px; letter-spacing:.01em;
  font-variant-numeric:tabular-nums; }
.dataset-card .v .unit { font-size:13px; color:var(--text-secondary); font-weight:500; margin-left:5px; }
.dataset-card .note { color:var(--muted); font-size:11.5px; margin-top:5px; line-height:1.55;
  word-break:break-word; }
.dataset-card .note b { color:var(--text-secondary); font-weight:600; }
.warn-text { color:var(--critical); }
.ok-text { color:var(--good); }
.banner .banner-title { font-weight:600; margin-bottom:3px; }
.blockers { margin:6px 0 0; padding-left:20px; font-size:12.5px; line-height:1.8; }
.freeze-line { display:flex; align-items:center; justify-content:space-between; gap:16px; flex-wrap:wrap; }
.freeze-text { color:var(--text-secondary); font-size:13px; line-height:1.75; }
.freeze-text b { color:var(--text-primary); }
.confirm-box { border:1px solid var(--warning); border-radius:8px; background:var(--page);
  padding:12px 14px; margin-top:12px; display:grid; gap:10px; }
.confirm-box p { margin:0; font-size:13px; line-height:1.75; color:var(--text-secondary); }
.confirm-box p b { color:var(--text-primary); }
.freeze-status { margin-top:12px; font-size:12.5px; color:var(--text-secondary); line-height:1.7; }
.freeze-status b { color:var(--text-primary); }
.freeze-last { border-top:1px solid var(--grid); margin-top:13px; padding-top:11px; font-size:12.5px;
  color:var(--text-secondary); line-height:1.7; }
.freeze-last b { color:var(--text-primary); }
.freeze-last .cell-sub { margin-top:3px; }
.quota-table td .cell-sub { color:var(--critical); font-size:11.5px; margin-top:1px; }
.quota-table td.ok { color:var(--good); white-space:nowrap; }
.quota-table td.fail { color:var(--critical); white-space:nowrap; }
.quota-table tr.total-row td { font-weight:600; border-top:1px solid var(--axis); }
.quota-table tr.total-row td:first-child { color:var(--text-primary); }
.not-ready-item { border-left:2px solid var(--critical); padding:3px 0 5px 11px; margin:12px 0 0; }
.not-ready-item:first-child { margin-top:6px; }
.not-ready-head { display:flex; gap:9px; align-items:baseline; flex-wrap:wrap; font-size:13px; }
.not-ready-head b { font-weight:600; }
.not-ready-head .muted { font-size:12px; }
.not-ready-item .problem-list { margin:4px 0 0; font-size:12.5px; }
.empty-ok { display:flex; align-items:baseline; gap:8px; color:var(--text-secondary); font-size:13px; }
.snapshot-table td:first-child { white-space:nowrap; color:var(--text-secondary); }
.snapshot-table td:last-child { font-variant-numeric:tabular-nums; }
.history-table .cell-sub { font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;
  font-size:11px; }
.filter-bar { display:flex; gap:14px; align-items:center; flex-wrap:wrap; }
.filter-bar label { display:inline-flex; gap:6px; align-items:center; font-size:12.5px;
  color:var(--text-secondary); white-space:nowrap; }
.filter-bar select, .filter-bar input[type="search"] { font:inherit; font-size:13px;
  color:var(--text-primary); background:var(--page); border:1px solid var(--axis); border-radius:6px;
  padding:6px 9px; }
.filter-bar select { min-width:132px; }
.filter-bar input[type="search"] { min-width:300px; }
.filter-bar select:focus, .filter-bar input[type="search"]:focus { outline:2px solid var(--series-1);
  outline-offset:-1px; }
.filter-bar .spacer { flex:1 1 auto; }
.filter-summary { color:var(--muted); font-size:12px; }
.pager { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-top:16px;
  font-size:12.5px; color:var(--text-secondary); }
.pager a, .pager span.pager-disabled { padding:4px 11px; border:1px solid var(--border); border-radius:6px; }
.pager a:hover { background:var(--surface-2); text-decoration:none; color:var(--text-primary); }
.pager span.pager-disabled { color:var(--muted); opacity:.5; }
.pager .pager-current { color:var(--text-primary); font-variant-numeric:tabular-nums; }
.pager .pager-note { color:var(--muted); margin-left:auto; }
.case-table td.id-col a { font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;
  font-size:12.5px; white-space:nowrap; }
.case-table td.q span { max-width:420px; }
.case-table td.q a { color:var(--text-primary); }
.case-table .route-cell { font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;
  font-size:12px; white-space:nowrap; }
.case-table .targets-cell { font-variant-numeric:tabular-nums; white-space:nowrap; }
.case-table .targets-cell .cell-sub { white-space:nowrap; }
.gold-target { border:1px solid var(--border); border-radius:8px; padding:12px 14px; margin:14px 0 0;
  background:var(--surface-1); }
.gold-target .target-head { margin-bottom:2px; }
.gold-meta { display:grid; grid-template-columns:104px minmax(0,1fr); gap:6px 14px; margin:10px 0 0;
  font-size:12.5px; line-height:1.65; }
.gold-meta dt { color:var(--text-secondary); }
.gold-meta dd { margin:0; word-break:break-word; white-space:pre-wrap; }
.gold-value { font-size:18px; font-weight:600; font-variant-numeric:tabular-nums; }
.gold-grid-table { margin-top:6px; }
.gold-grid-table th { padding:5px 10px 7px; }
.gold-grid-table td { padding:6px 10px; font-size:12.5px; vertical-align:top; }
.evidence-group { border:1px solid var(--border); border-radius:8px; padding:10px 12px; margin:10px 0 0;
  background:var(--page); }
.evidence-group-head { display:flex; gap:8px; align-items:baseline; font-size:12.5px;
  font-weight:600; line-height:1.65; }
.evidence-group-head .index { color:var(--muted); font-weight:500; white-space:nowrap; }
.evidence-any { margin-top:7px; display:grid; gap:9px; }
.evidence-chunk { border-top:1px dashed var(--grid); padding-top:8px; }
.evidence-chunk:first-child { border-top:none; padding-top:0; }
.evidence-chunk-id { font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;
  font-size:11.5px; color:var(--series-1); }
.evidence-chunk-text { margin:3px 0 0; font-size:12.5px; line-height:1.7; color:var(--text-secondary);
  white-space:pre-wrap; word-break:break-word; }
.evidence-more { margin-top:4px; }
.evidence-more summary { cursor:pointer; color:var(--muted); font-size:11.5px; }
.evidence-more .evidence-chunk-text { color:var(--text-primary); }
.gold-list-note { color:var(--muted); font-size:11.5px; margin:2px 0 0; }
.meta-chip-line { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-top:9px; }

/* ---- 批次对比 ---- */
.compare-chips { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin:0 0 12px;
  font-size:12.5px; color:var(--text-secondary); }
.compare-chip { display:inline-flex; align-items:center; gap:7px; border:1px solid var(--border);
  border-radius:999px; padding:2px 10px; background:var(--page); color:var(--text-primary); }
.compare-chip a { color:var(--muted); font-size:15px; line-height:1; padding:0 1px; }
.compare-chip a:hover { color:var(--critical); text-decoration:none; }
.compare-picker-details { margin:0 0 10px; }
.compare-picker-details > summary { cursor:pointer; color:var(--series-1); font-size:12.5px; margin:0 0 9px; }
.compare-picker-details[open] > summary { margin-bottom:11px; }
.compare-picker { margin:0 0 4px; }
.compare-option { align-items:center; gap:7px; padding:3px 0; }
.compare-option .cid { color:var(--text-primary); }
.compare-option .muted { font-size:11.5px; }
.compare-paste-row { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin:10px 0 0;
  padding-top:12px; border-top:1px solid var(--grid); font-size:12.5px; color:var(--text-secondary); }
.compare-paste-row input { font:inherit; font-size:13px; color:var(--text-primary);
  background:var(--page); border:1px solid var(--axis); border-radius:6px; padding:6px 10px;
  min-width:320px; }
.compare-paste-row input:focus { outline:2px solid var(--series-1); outline-offset:-1px; }
.compare-paste-row input::placeholder { color:var(--muted); }
.compare-status { margin-top:12px; }
.compare-selection-compact { padding:13px 20px; }
.compare-selection-compact .compare-chips { margin:0; }
.compare-selection-compact .compare-picker-details > summary { margin:7px 0 0; }
.compare-cards { display:grid; grid-template-columns:repeat(auto-fit, minmax(230px, 1fr)); gap:12px; }
.compare-batch-card { border:1px solid var(--border); border-radius:10px; background:var(--surface-1);
  padding:12px 14px; min-width:0; }
.compare-batch-card .name { display:flex; gap:8px; align-items:baseline; flex-wrap:wrap;
  font-weight:600; font-size:13.5px; margin-bottom:8px; }
.compare-batch-card .name .mono { font-weight:500; }
.compare-batch-card .kv { grid-template-columns:74px minmax(0,1fr); gap:5px 10px; font-size:12px; }
.compare-batch-card .kv dd { line-height:1.5; }
.compare-verdict { display:flex; gap:13px; align-items:flex-start; padding:13px 16px; border-radius:8px;
  background:var(--surface-1); }
.compare-verdict .verdict-icon { font-size:21px; line-height:1.15; font-weight:700; flex:none; }
.compare-verdict .verdict-title { font-weight:700; font-size:14.5px; margin-bottom:2px; }
.compare-verdict .verdict-text { font-size:12.5px; line-height:1.7; color:var(--text-secondary); }
.compare-verdict.ok { border:1px solid var(--good); color:var(--good); }
.compare-verdict.bad { border:1px solid var(--critical); color:var(--critical);
  box-shadow:inset 4px 0 0 var(--critical); }
.compare-verdict.bad .verdict-title { font-size:15px; }
.compare-checks { list-style:none; margin:14px 0 0; padding:0; display:grid; gap:7px 22px;
  grid-template-columns:repeat(2, minmax(0,1fr)); }
.compare-checks li { display:grid; grid-template-columns:20px 148px minmax(0,1fr); gap:9px;
  align-items:baseline; font-size:12.5px; line-height:1.6; }
.compare-checks .check-label { color:var(--text-secondary); font-weight:500; }
.compare-checks .check-values { color:var(--text-primary); word-break:break-word; }
.compare-checks li.bad .check-values { color:var(--critical); }
.compare-diff { margin-top:16px; }
.compare-diff-table th, .compare-diff-table td { padding:9px 10px; vertical-align:top; }
.compare-diff-table td.field-cell { font-weight:600; white-space:nowrap; }
.compare-diff-table td.field-cell .cell-sub { font-weight:400; }
.compare-diff-table td.diff-value { color:var(--critical); font-variant-numeric:tabular-nums; }
.compare-diff-table td.explain { color:var(--text-secondary); min-width:250px; line-height:1.65; }
.badge.critical { color:var(--critical); border-color:var(--critical); }
.compare-table { font-size:13px; }
.compare-table th, .compare-table td { padding:9px 12px; }
.compare-table th.num, .compare-table td.num { text-align:right; font-variant-numeric:tabular-nums; }
.compare-table td.metric-label { white-space:normal; min-width:188px; }
.compare-table .metric-note { color:var(--muted); font-size:11.5px; margin-top:2px; white-space:nowrap; }
.compare-table .metric-value { font-size:14px; font-weight:500; }
.compare-table .lat-line { font-size:12px; white-space:nowrap; }
.compare-table .lat-line span { color:var(--muted); margin-right:4px; }
.compare-table th .cell-sub { white-space:nowrap; }
.compare-cat-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:16px; }
.compare-cat h3 { margin:0 0 2px; font-size:13px; font-weight:600; }
.compare-cat .sub { color:var(--muted); font-size:11.5px; margin-bottom:6px; }
.compare-env-table td { font-size:12.5px; vertical-align:top; }
.compare-empty { margin:0; }
"""

# 首次绘制前应用已保存的主题，避免亮/暗闪烁（data-theme-mode 供页尾脚本读取）。
_THEME_BOOT_JS = r"""
(function () {
  var mode = 'auto';
  try { mode = localStorage.getItem('evalweb-theme') || 'auto'; } catch (e) { mode = 'auto'; }
  if (mode !== 'light' && mode !== 'dark') mode = 'auto';
  if (mode === 'auto') document.documentElement.removeAttribute('data-theme');
  else document.documentElement.setAttribute('data-theme', mode);
  document.documentElement.setAttribute('data-theme-mode', mode);
})();
"""

# 页头按钮：跟随系统 → 浅色 → 深色循环，写入 localStorage。
_THEME_TOGGLE_JS = r"""
(function () {
  var order = ['auto', 'light', 'dark'];
  var labels = { auto: '跟随系统', light: '浅色', dark: '深色' };
  var btn = document.getElementById('theme-toggle');
  if (!btn) return;
  var mode = document.documentElement.getAttribute('data-theme-mode') || 'auto';
  if (order.indexOf(mode) < 0) mode = 'auto';
  function apply(next) {
    mode = next;
    if (mode === 'auto') document.documentElement.removeAttribute('data-theme');
    else document.documentElement.setAttribute('data-theme', mode);
    document.documentElement.setAttribute('data-theme-mode', mode);
    try {
      if (mode === 'auto') localStorage.removeItem('evalweb-theme');
      else localStorage.setItem('evalweb-theme', mode);
    } catch (e) { /* 隐私模式下不可写：仅本次页面生效 */ }
    btn.textContent = '主题：' + labels[mode];
  }
  btn.textContent = '主题：' + labels[mode];
  btn.addEventListener('click', function () { apply(order[(order.indexOf(mode) + 1) % 3]); });
})();
"""


# 运行轨迹卡片交互（仅「展开全部 / 折叠全部」与多轮切换；每步展开用原生 details，页面其余部分不需要脚本）。
_CASE_TRACE_JS = r"""
(function () {
  var card = document.getElementById('case-trace');
  if (!card) return;
  function steps() { return card.querySelectorAll('details.trace-step'); }
  var expand = card.querySelector('[data-trace-expand]');
  var collapse = card.querySelector('[data-trace-collapse]');
  if (expand) expand.addEventListener('click', function () {
    steps().forEach(function (item) { item.open = true; });
  });
  if (collapse) collapse.addEventListener('click', function () {
    steps().forEach(function (item) { item.open = false; });
  });
  var tabs = card.querySelectorAll('[data-trace-tab]');
  tabs.forEach(function (tab) {
    tab.addEventListener('click', function () {
      var target = tab.getAttribute('data-trace-tab');
      tabs.forEach(function (item) {
        var active = item === tab;
        item.classList.toggle('active', active);
        item.setAttribute('aria-selected', active ? 'true' : 'false');
      });
      card.querySelectorAll('[data-trace-panel]').forEach(function (panel) {
        panel.hidden = panel.getAttribute('data-trace-panel') !== target;
      });
    });
  });
})();
"""


# ------------------------------------------------------------------ shell
def render_page(title, active_nav, content_html, *, nonce, status=None):
    """渲染完整页面外壳。

    title        页面标题（会转义）
    active_nav   当前导航键（NAV_ITEMS 中的键；None 表示不高亮）
    content_html 内容区 HTML（由本模块生成，动态文本已逐项转义）
    nonce        本次响应的 CSP nonce，用于内联 <style>/<script>
    status       可选的平台状态字典（address / version / db / schema_version，展示时转义）
    """
    nav_html = []
    for key, label, href in NAV_ITEMS:
        active = key == active_nav
        attrs = ' class="nav-link active" aria-current="page"' if active else ' class="nav-link"'
        nav_html.append(f'<a href="{esc(href)}"{attrs}>{esc(label)}</a>')
    return (
        '<!doctype html>\n'
        '<html lang="zh-CN"><head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="light dark">\n'
        f'<title>{esc(title)} · {esc(PLATFORM_NAME)}</title>\n'
        '<link rel="icon" href="data:,">\n'
        f'<style nonce="{esc(nonce)}">{STYLE}</style>\n'
        f'<script nonce="{esc(nonce)}">{_THEME_BOOT_JS}</script>\n'
        '</head>\n<body>\n<div class="shell">\n'
        '<header class="top">'
        f'<div class="brand"><h1>{esc(PLATFORM_NAME)}</h1><span class="tagline">{esc(PLATFORM_TAGLINE)}</span></div>'
        '<button type="button" class="theme-btn" id="theme-toggle" aria-label="切换主题">主题：跟随系统</button>'
        '</header>\n'
        f'<nav class="main-nav" aria-label="主导航">{"".join(nav_html)}</nav>\n'
        f'<main id="main">{content_html}</main>\n'
        '<footer class="foot">'
        f'<span>{esc(PLATFORM_NAME)} · 本地评测服务</span>'
        '<span>仅监听 127.0.0.1 · 页面不加载外部资源</span>'
        '</footer>\n'
        '</div>\n'
        f'<script nonce="{esc(nonce)}">{_THEME_TOGGLE_JS}</script>\n'
        '</body></html>\n'
    )


def _status_card(status) -> str:
    """右侧“平台状态”卡片：基础能力清单 + 服务信息。"""
    status = status or {}
    schema_version = status.get('schema_version')
    capabilities = (
        ('ok', 'HTTP 服务已启动，仅监听本机回环地址'),
        ('ok', 'SQLite 平台存储已就绪（environments / batches / jobs）'),
        ('ok', '健康检查接口 GET /api/health'),
    )
    items = ''.join(
        f'<li><span class="mark {"ok" if state == "ok" else "todo"}" aria-hidden="true">{"✓" if state == "ok" else "○"}</span>'
        f'<span>{esc(text)}</span></li>'
        for state, text in capabilities
    )
    info_rows = (
        ('监听地址', status.get('address')),
        ('平台版本', status.get('version')),
        ('数据库', status.get('db')),
        ('存储 schema', f'v{schema_version}' if schema_version else None),
    )
    info_html = ''.join(
        f'<dt>{esc(label)}</dt><dd>{esc(value)}</dd>'
        for label, value in info_rows if value not in (None, '')
    )
    info = f'<h3 class="section-title">服务信息</h3><dl class="kv">{info_html}</dl>' if info_html else ''
    return (
        '<aside class="card" aria-label="平台状态">'
        '<h2>平台状态</h2>'
        '<div class="sub">平台基础能力</div>'
        f'<ul class="status-list">{items}</ul>'
        f'{info}'
        '</aside>'
    )


def render_placeholder(page_key, *, nonce, status=None):
    """渲染尚未接入的功能页占位内容。"""
    page = PAGES[page_key]
    planned = ''.join(f'<li>{esc(item)}</li>' for item in page['planned'])
    content = (
        '<div class="layout">'
        '<section class="card">'
        f'<h2>{esc(page["title"])}</h2>'
        f'<div class="sub">{esc(page["summary"])}</div>'
        '<div class="placeholder" role="status">'
        '<strong>该页内容尚未接入</strong>'
        f'{esc(page["title"])}页的正文与数据暂不可用，请从上方导航进入其它功能页。'
        '</div>'
        '<h3 class="section-title">该页将包含</h3>'
        f'<ul class="plan">{planned}</ul>'
        '</section>'
        f'{_status_card(status)}'
        '</div>'
    )
    return render_page(page['title'], page_key, content, nonce=nonce, status=status)


def render_error_page(code, title, message, *, nonce):
    """渲染 HTML 错误页（404 / 405 / 500），与正常页面共用外壳。"""
    content = (
        '<section class="card narrow">'
        f'<div class="error-code">HTTP {esc(code)}</div>'
        f'<h2>{esc(title)}</h2>'
        f'<p class="sub">{esc(message)}</p>'
        '<p class="actions"><a href="/results">返回结果首页</a></p>'
        '</section>'
    )
    return render_page(title, None, content, nonce=nonce)


# ------------------------------------------------------------------ environments page
def _short_time(value) -> str:
    """ISO 时间 → 列表用短格式（MM-DD HH:MM）；解析失败时返回原文本（仍会转义）。"""
    if not value:
        return ''
    text = str(value)
    try:
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        return text
    return moment.strftime('%m-%d %H:%M')


def _check_cell(environment) -> str:
    """列表中的「检查结果」单元格：✓/✗ + 结论；未检查显示 —。"""
    check = environment.get('last_check') or {}
    if not check:
        return '<span class="muted">—</span>'
    ok = bool(check.get('ok'))
    mark = '✓' if ok else '✗'
    label = '检查通过' if ok else (check.get('summary') or '检查未通过')
    state = 'ok' if ok else 'fail'
    return (f'<span class="mark {state}" aria-hidden="true">{mark}</span>'
            f'<span class="check-summary {state}">{esc(label)}</span>')


def _environment_row(environment) -> str:
    """环境列表的一行；编辑所需字段放在 data-* 属性中（全部转义，Key 只有掩码）。"""
    environment_id = esc(environment.get('id'))
    name = esc(environment.get('name'))
    base_url = esc(environment.get('base_url'))
    rate = esc(environment.get('rate_per_min'))
    note = esc(environment.get('note') or '')
    mask = esc(environment.get('api_key_mask') or '')
    locked = bool(environment.get('locked'))
    locked_title = esc(environment.get('locked_reason') or '')
    disabled = ' disabled' if locked else ''
    title_attr = f' title="{locked_title}"' if locked else ''
    last_check = environment.get('last_check') or {}
    last_checked = esc(_short_time(last_check.get('checked_at')) or '') or '<span class="muted">—</span>'
    actions = (
        '<div class="btn-row">'
        '<button type="button" class="btn small" data-action="check">检查</button>'
        f'<button type="button" class="btn small" data-action="edit"{title_attr}{disabled}>编辑</button>'
        f'<button type="button" class="btn small danger" data-action="delete"{title_attr}{disabled}>删除</button>'
        '</div>'
    )
    return (
        f'<tr data-env-id="{environment_id}" data-env-name="{name}" data-env-url="{base_url}"'
        f' data-env-rate="{rate}" data-env-note="{note}" data-env-mask="{mask}">'
        f'<td class="env-name">{name}</td>'
        f'<td class="mono">{base_url}</td>'
        f'<td class="mono">{mask} <span class="muted">（已掩码）</span></td>'
        f'<td class="num">{rate}</td>'
        f'<td class="nowrap">{last_checked}</td>'
        f'<td>{_check_cell(environment)}</td>'
        f'<td>{actions}</td>'
        '</tr>'
    )


def _environment_form() -> str:
    """登记 / 编辑表单（默认隐藏，由页面脚本切换；提交走同源 JSON 接口）。"""
    return (
        '<section class="card" id="form-card" hidden>'
        '<h2 id="form-title">登记环境</h2>'
        '<div class="sub" id="form-sub">填写被测系统接口地址与评测账号 Key；Key 保存后只显示掩码。</div>'
        '<form id="env-form">'
        '<div class="form-grid">'
        '<label for="env-name">名称</label>'
        '<input id="env-name" name="name" type="text" maxlength="64" required autocomplete="off" placeholder="如：本机 18000">'
        '<label for="env-rate">每分钟上限</label>'
        '<input id="env-rate" name="rate_per_min" type="number" min="1" max="1000" step="1" required value="10">'
        '<label for="env-url">接口地址</label>'
        '<input id="env-url" name="base_url" type="url" class="span-3" required autocomplete="off" placeholder="http://127.0.0.1:18000">'
        '<label for="env-key">评测账号 Key</label>'
        '<input id="env-key" name="api_key" type="password" class="span-3" autocomplete="new-password" placeholder="key_id:key_secret">'
        '<label for="env-note">备注</label>'
        '<textarea id="env-note" name="note" class="span-3" maxlength="500" placeholder="可选"></textarea>'
        '<div class="form-actions span-4">'
        '<button type="button" class="btn" id="btn-cancel">取消</button>'
        '<button type="submit" class="btn primary" id="btn-save">保存</button>'
        '</div>'
        '</div></form></section>'
    )


def _check_panel(environment) -> str:
    """最近一次连通性检查的逐项结果与配置指纹（服务端渲染，全部转义）。"""
    check = environment.get('last_check') or {}
    ok = bool(check.get('ok'))
    items_html = []
    items = check.get('items') if isinstance(check.get('items'), list) else []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_ok = bool(item.get('ok'))
        items_html.append(
            f'<li><span class="mark {"ok" if item_ok else "fail"}" aria-hidden="true">{"✓" if item_ok else "✗"}</span>'
            f'<span class="check-label">{esc(item.get("label"))}</span>'
            f'<span class="check-detail">{esc(item.get("detail"))}</span></li>')
    items_markup = ''.join(items_html) or (
        '<li><span class="mark fail" aria-hidden="true">✗</span>'
        '<span class="check-label">检查结果</span><span class="check-detail">没有可显示的逐项结果</span></li>')
    details = []
    fingerprint = check.get('fingerprint')
    if fingerprint:
        details.append(f'<dt>配置指纹</dt><dd class="mono">{esc(fingerprint)}</dd>')
    duration = check.get('duration_ms')
    if isinstance(duration, (int, float)):
        details.append(f'<dt>检查耗时</dt><dd>{esc(int(duration))} ms</dd>')
    http_status = check.get('http_status')
    if http_status:
        details.append(f'<dt>HTTP 状态</dt><dd>{esc(http_status)}</dd>')
    corpus = check.get('corpus') if isinstance(check.get('corpus'), dict) else {}
    expected_sha = corpus.get('expected_sha256')
    if expected_sha:
        details.append(f'<dt>冻结语料</dt><dd class="mono">{esc(expected_sha)}</dd>')
    details_markup = (f'<h3 class="section-title">检查详情</h3><dl class="kv">{"".join(details)}</dl>'
                      if details else '')
    summary = check.get('summary') or ('检查通过' if ok else '检查未通过')
    return (
        '<section class="card" id="check-card">'
        f'<h2>连通性检查 · {esc(environment.get("name"))}</h2>'
        f'<div class="sub">{esc(_short_time(check.get("checked_at")))} · {esc(summary)} · '
        '检查结果不通过时，该环境不能发起正式批次</div>'
        f'<ul class="check-list">{items_markup}</ul>'
        f'{details_markup}'
        '</section>'
    )


# 页面脚本：只做表单切换、调用同源 JSON 接口与错误提示；动态文本一律 textContent/value 写入。
_ENVIRONMENTS_JS = r"""
(function () {
  'use strict';
  var API = '/api/environments';
  function byId(id) { return document.getElementById(id); }
  var formCard = byId('form-card');
  var form = byId('env-form');
  if (!formCard || !form) return;
  var state = { mode: 'create', id: null };
  var errorBox = byId('page-error');
  function showError(message) {
    if (!errorBox) return;
    errorBox.textContent = message;
    errorBox.hidden = false;
  }
  function clearError() {
    if (!errorBox) return;
    errorBox.hidden = true;
    errorBox.textContent = '';
  }
  function request(method, url, payload) {
    var options = { method: method, credentials: 'same-origin', headers: { 'X-Evalweb': '1' } };
    if (payload !== undefined) {
      options.headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(payload);
    }
    return fetch(url, options).then(function (response) {
      return response.text().then(function (text) {
        var data = {};
        try { data = JSON.parse(text); } catch (e) { data = {}; }
        if (!response.ok) {
          var error = data && data.error;
          var message = (error && error.message) ? error.message : ('请求失败：HTTP ' + response.status);
          throw new Error(message);
        }
        return data;
      });
    }, function () {
      throw new Error('无法连接平台服务，请确认服务仍在运行');
    });
  }
  function openForm(mode, row) {
    state.mode = mode;
    state.id = row ? row.getAttribute('data-env-id') : null;
    var name = row ? row.getAttribute('data-env-name') : '';
    byId('form-title').textContent = mode === 'create' ? '登记环境' : ('编辑环境 · ' + name);
    byId('env-name').value = name;
    byId('env-url').value = row ? row.getAttribute('data-env-url') : '';
    byId('env-rate').value = row ? row.getAttribute('data-env-rate') : '10';
    byId('env-note').value = row ? row.getAttribute('data-env-note') : '';
    var keyInput = byId('env-key');
    keyInput.value = '';
    var mask = row ? row.getAttribute('data-env-mask') : '';
    keyInput.placeholder = (mode === 'create')
      ? 'key_id:key_secret'
      : ('留空表示不修改（当前 ' + mask + '）');
    byId('form-sub').textContent = (mode === 'create')
      ? '填写被测系统接口地址与评测账号 Key；Key 保存后只显示掩码。'
      : '只填写要修改的字段；评测账号 Key 留空表示不修改。';
    clearError();
    formCard.hidden = false;
    byId('env-name').focus();
    formCard.scrollIntoView({ block: 'start' });
  }
  function closeForm() {
    formCard.hidden = true;
    clearError();
  }
  var addButton = byId('btn-add');
  if (addButton) addButton.addEventListener('click', function () { openForm('create', null); });
  var cancelButton = byId('btn-cancel');
  if (cancelButton) cancelButton.addEventListener('click', closeForm);

  form.addEventListener('submit', function (event) {
    event.preventDefault();
    clearError();
    var payload = {
      name: byId('env-name').value,
      base_url: byId('env-url').value,
      rate_per_min: byId('env-rate').value,
      note: byId('env-note').value
    };
    var key = byId('env-key').value.trim();
    if (key) payload.api_key = key;
    var saveButton = byId('btn-save');
    saveButton.disabled = true;
    var method = state.mode === 'create' ? 'POST' : 'PUT';
    var url = state.mode === 'create' ? API : (API + '/' + state.id);
    request(method, url, payload).then(function () {
      window.location.reload();
    }).catch(function (error) {
      saveButton.disabled = false;
      showError(error.message);
    });
  });

  document.addEventListener('click', function (event) {
    var target = event.target;
    if (!target || !target.closest) return;
    var button = target.closest('button[data-action]');
    if (!button) return;
    var action = button.getAttribute('data-action');
    var row = button.closest('tr');
    if (!row) return;
    clearError();
    if (action === 'edit') {
      openForm('edit', row);
      return;
    }
    if (action === 'delete') {
      var name = row.getAttribute('data-env-name') || '';
      if (!window.confirm('确定删除环境「' + name + '」？已执行批次会保留环境名称与地址快照。')) return;
      button.disabled = true;
      request('DELETE', API + '/' + row.getAttribute('data-env-id')).then(function () {
        window.location.reload();
      }).catch(function (error) {
        button.disabled = false;
        showError(error.message);
      });
      return;
    }
    if (action === 'check') {
      var original = button.textContent;
      button.disabled = true;
      button.textContent = '检查中…';
      request('POST', API + '/' + row.getAttribute('data-env-id') + '/check').then(function () {
        window.location.reload();
      }).catch(function (error) {
        button.disabled = false;
        button.textContent = original;
        showError(error.message);
      });
    }
  });
})();
"""


def render_environments(environments, *, nonce, status=None):
    """渲染 /environments 页面：环境列表、登记/编辑表单、最近一次连通性检查结果。"""
    rows = ''.join(_environment_row(environment) for environment in environments)
    if not rows:
        rows = ('<tr><td colspan="7" class="empty">还没有登记被测环境。'
                '点击右上角「登记环境」添加被测系统。</td></tr>')
    checked = [environment for environment in environments
               if isinstance(environment.get('last_check'), dict)]
    latest = max(checked, key=lambda environment: str(
        (environment.get('last_check') or {}).get('checked_at') or '')) if checked else None
    content = (
        '<div class="page-head">'
        '<h2 class="page-title">被测环境</h2>'
        '<button type="button" class="btn primary" id="btn-add">＋ 登记环境</button>'
        '</div>'
        '<div class="banner error" id="page-error" role="alert" hidden></div>'
        '<section class="card">'
        '<table class="data-table">'
        '<thead><tr><th>名称</th><th>接口地址</th><th>评测账号</th><th class="num">每分钟上限</th>'
        '<th>最近检查</th><th>检查结果</th><th>操作</th></tr></thead>'
        f'<tbody>{rows}</tbody>'
        '</table>'
        '<p class="hint">评测账号只显示掩码；有排队或执行中批次的环境不能编辑或删除。</p>'
        '</section>'
        f'{_environment_form()}'
        f'{_check_panel(latest) if latest is not None else ""}'
        f'<script nonce="{esc(nonce)}">{_ENVIRONMENTS_JS}</script>'
    )
    return render_page('被测环境', 'environments', content, nonce=nonce, status=status)


# ------------------------------------------------------------------ batch shared helpers
BATCH_STATUS_UI = {
    'queued': ('○', '排队中', 'todo'),
    'running': ('●', '执行中', 'run'),
    'scoring': ('●', '评分中', 'run'),
    'completed': ('✓', '已完成', 'ok'),
    'stopped': ('▲', '已停止', 'warn'),
    'interrupted': ('▲', '已中断', 'warn'),
    'aborted': ('✗', '已中止', 'fail'),
    'refused': ('✗', '拒绝执行', 'fail'),
    'failed': ('✗', '失败', 'fail'),
    'cancelled': ('✗', '已取消', 'warn'),
}
JOB_STATUS_UI = {
    'queued': ('○', '排队', 'todo'),
    'running': ('●', '执行中', 'run'),
    'succeeded': ('✓', '成功', 'ok'),
    'failed': ('✗', '失败', 'fail'),
    'cancelled': ('✗', '已取消', 'warn'),
    'interrupted': ('▲', '已中断', 'warn'),
}
FILE_ITEMS = (
    ('batch.json', '批次参数、环境快照与配置指纹'),
    ('runs.jsonl', '逐轮执行记录（系统完整返回）'),
    ('report.json', '评分报告（指标与完整性）'),
    ('report.md', '报告 Markdown'),
    ('dashboard.html', '批次看板（单文件，可离线打开）'),
    ('review_sample.jsonl', '人工抽查清单'),
)


def _status_chip(status, *, kind='batch') -> str:
    table = BATCH_STATUS_UI if kind == 'batch' else JOB_STATUS_UI
    icon, label, state = table.get(str(status), ('○', str(status or '—'), 'todo'))
    return (f'<span class="status-chip {state}">'
            f'<span class="status-icon" aria-hidden="true">{icon}</span>{esc(label)}</span>')


def _fmt_num(value, digits=1) -> str:
    if isinstance(value, bool) or value is None:
        return '—'
    if isinstance(value, (int, float)):
        return f'{value:.{digits}f}' if isinstance(value, float) else str(value)
    return str(value)


def _percent(progress) -> float:
    try:
        return float((progress or {}).get('percent') or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _progress_cell(batch) -> str:
    progress = batch.get('progress') or {}
    done, total = progress.get('done'), progress.get('total')
    pct = _percent(progress)
    return (
        '<div class="progress-line"><span>'
        f'{esc(done if done is not None else 0)} / {esc(total if total is not None else 0)}'
        f'（{esc(_fmt_num(pct))}%）</span></div>'
        f'<div class="progress-track"><div class="progress-fill" data-percent="{esc(_fmt_num(pct))}"></div></div>'
    )


def _batch_metrics_text(batch) -> str:
    report = batch.get('report')
    if not report:
        return '<span class="muted">—</span>'
    parts = []
    routing = report.get('routing') or {}
    if routing.get('accuracy_pct') is not None:
        parts.append(f"路由 {_fmt_num(routing['accuracy_pct'])}%")
    sql = report.get('sql') or {}
    if sql.get('accuracy_pct') is not None:
        parts.append(f"SQL {_fmt_num(sql['accuracy_pct'])}%")
    recall = (report.get('rag_recall') or {}).get('mean_recall_at_5')
    if recall is not None:
        parts.append(f'召回 {_fmt_num(recall, 3)}')
    satisfaction = (report.get('rag_satisfaction') or {}).get('mean_score')
    if satisfaction is not None:
        parts.append(f'满意度 {_fmt_num(satisfaction)}')
    if report.get('partial_report'):
        parts.append('▲ 部分报告')
    return esc(' · '.join(parts)) if parts else '<span class="muted">—</span>'


def _load_batch_page_script(nonce) -> str:
    return f'<script nonce="{esc(nonce)}">{_BATCH_PROGRESS_JS}</script>'


# ------------------------------------------------------------------ results page
def _text(value, digits=1, suffix='') -> str:
    """数字格式化（None/布尔 → —）；返回纯文本，由调用方 esc() 后写入。"""
    if isinstance(value, bool) or value is None:
        return '—'
    if isinstance(value, int):
        return f'{value}{suffix}'
    if isinstance(value, float):
        return f'{value:.{digits}f}{suffix}'
    return f'{value}{suffix}'


def _int_text(value) -> str:
    if isinstance(value, bool) or value is None:
        return '—'
    if isinstance(value, (int, float)):
        return f'{int(round(value)):,}'
    return str(value)


def _ratio_text(ok, total) -> str:
    if isinstance(ok, bool) or isinstance(total, bool) or ok is None or total is None or not total:
        return '—'
    try:
        good, count = int(ok), int(total)
    except (TypeError, ValueError):
        return '—'
    return f'{good} / {count}（{100.0 * good / count:.1f}%）'


def _full_time(value) -> str:
    """ISO 时间 → 完整展示（悬停标题用）。"""
    if not value:
        return ''
    return str(value).replace('T', ' ')[:19]


def _time_cell(value, *, extra='') -> str:
    """时间单元格：短格式 + 完整时间悬停提示；extra 为附加标记（如“部分报告”）。"""
    short = _short_time(value)
    if not short:
        return '<span class="muted">—</span>'
    return (f'<span class="nowrap" title="{esc(_full_time(value))}">{esc(short)}</span>{extra}')


def _nice_ticks(max_value, target=4, *, integer=False):
    """坐标轴刻度：1/2/5 × 10^k，返回 (轴最大值, 刻度列表, 小数位)。"""
    if not isinstance(max_value, (int, float)) or max_value <= 0:
        max_value = 1
    raw = max_value / max(1, target)
    power = 10 ** math.floor(math.log10(raw))
    step = next(multiplier * power for multiplier in (1, 2, 5, 10) if multiplier * power >= raw - 1e-12)
    if integer:
        step = max(1, int(round(step)))
    top = math.ceil(max_value / step - 1e-9) * step
    ticks = []
    value = 0
    while value <= top + 1e-9:
        ticks.append(round(value, 10))
        value += step
    decimals = 0 if integer else max(0, -int(math.floor(math.log10(step) + 1e-9)))
    return top, ticks, decimals


def _svg_trend(points, *, low, high, unit='', digits=1, width=560, height=176) -> str:
    """指标趋势折线图（内联 SVG，无外部资源）：x = 同版本批次（按评分时间），y = 指标值。"""
    rotate = len(points) > 4
    left, right, top, bottom = 46, 18, 20, (56 if rotate else 40)
    plot_w = width - left - right
    plot_h = height - top - bottom
    if not isinstance(high, (int, float)) or not isinstance(low, (int, float)) or high - low <= 0:
        low, high = 0, 1

    def x_at(index):
        if len(points) == 1:
            return left + plot_w / 2
        return left + plot_w * index / (len(points) - 1)

    def y_at(value):
        return top + plot_h * (1 - (value - low) / (high - low))

    parts = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="指标趋势">']
    for step in range(5):
        value = low + (high - low) * step / 4
        y = y_at(value)
        css = 'chart-axis' if step == 0 else 'chart-grid'
        parts.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" class="{css}"/>')
        parts.append(f'<text x="{left - 8}" y="{y + 4:.1f}" class="chart-muted" text-anchor="end">'
                     f'{esc(_text(value, digits, unit))}</text>')
    coords = [(x_at(index), y_at(point['value'])) for index, point in enumerate(points)]
    if len(coords) > 1:
        polyline = ' '.join(f'{x:.1f},{y:.1f}' for x, y in coords)
        parts.append(f'<polyline points="{polyline}" class="series-line"/>')
    for index, ((x, y), point) in enumerate(zip(coords, points)):
        parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" class="series-dot">'
                     f'<title>{esc(point["label"])}：{esc(_text(point["value"], digits, unit))}</title></circle>')
        if len(points) > 1 and index == 0:
            value_anchor, value_x = 'start', x + 7
        elif len(points) > 1 and index == len(points) - 1:
            value_anchor, value_x = 'end', x - 7
        else:
            value_anchor, value_x = 'middle', x
        parts.append(f'<text x="{value_x:.1f}" y="{y - 9:.1f}" class="chart-text" text-anchor="{value_anchor}">'
                     f'{esc(_text(point["value"], digits, unit))}</text>')
        label = str(point['label'])
        short = label if len(label) <= 16 else label[:15] + '…'
        label_y = top + plot_h + 16
        if rotate:
            parts.append(f'<text x="{x:.1f}" y="{label_y:.1f}" class="chart-muted" text-anchor="end" '
                         f'transform="rotate(-28 {x:.1f} {label_y:.1f})">{esc(short)}</text>')
        else:
            parts.append(f'<text x="{x:.1f}" y="{label_y:.1f}" class="chart-muted" text-anchor="middle">'
                         f'{esc(short)}</text>')
    parts.append('</svg>')
    return ''.join(parts)


def _svg_satisfaction(bars, *, width=460, height=200) -> str:
    """满意度分布柱状图（内联 SVG）：x = 1–5 分，y = 目标数。"""
    left, right, top, bottom = 36, 12, 22, 32
    plot_w = width - left - right
    plot_h = height - top - bottom
    counts = [bar.get('count') or 0 for bar in bars]
    top_value, ticks, decimals = _nice_ticks(max(counts + [1]), target=3, integer=True)
    band = plot_w / len(bars) if bars else plot_w
    bar_w = min(40, band * 0.44)
    parts = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="RAG 答案满意度分布">']
    for tick in ticks:
        y = top + plot_h * (1 - tick / top_value)
        css = 'chart-axis' if tick == 0 else 'chart-grid'
        parts.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" class="{css}"/>')
        parts.append(f'<text x="{left - 6}" y="{y + 4:.1f}" class="chart-muted" text-anchor="end">'
                     f'{esc(_int_text(tick))}</text>')
    for index, bar in enumerate(bars):
        count = bar.get('count') or 0
        x = left + band * index + (band - bar_w) / 2
        height_px = plot_h * count / top_value if top_value else 0
        y = top + plot_h - height_px
        if count:
            parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{height_px:.1f}" '
                         f'rx="3" class="chart-bar"><title>{esc(bar.get("label"))}：{count} 个目标</title></rect>')
            parts.append(f'<text x="{x + bar_w / 2:.1f}" y="{y - 6:.1f}" class="chart-text" text-anchor="middle">'
                         f'{count}</text>')
        parts.append(f'<text x="{x + bar_w / 2:.1f}" y="{height - 10}" class="chart-muted" text-anchor="middle">'
                     f'{esc(bar.get("label"))}</text>')
    parts.append('</svg>')
    return ''.join(parts)


def _svg_latency(rounds, category_names, *, width=640) -> str:
    """各轮时延分布（内联 SVG）：按类型分行，每个点是一轮运行的客户端耗时；竖线为已完成均值。"""
    groups = []
    for name in category_names:
        rows = [row for row in rounds if row.get('category') == name]
        if rows:
            groups.append((name, rows))
    for row in rounds:
        if row.get('category') not in [group[0] for group in groups]:
            groups.append((row.get('category') or '—', [row]))
    if not groups:
        return ''
    row_h, left, right, top, bottom = 34, 96, 16, 10, 30
    top_value, ticks, decimals = _nice_ticks(max((row.get('latency_s') or 0) for row in rounds), target=5)
    height = top + row_h * len(groups) + bottom

    def x_at(value):
        return left + (width - left - right) * min(value, top_value) / top_value

    parts = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="各轮时延分布">']
    for tick in ticks:
        x = x_at(tick)
        css = 'chart-axis' if tick == 0 else 'chart-grid'
        parts.append(f'<line x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{top + row_h * len(groups)}" class="{css}"/>')
        parts.append(f'<text x="{x:.1f}" y="{height - 8}" class="chart-muted" text-anchor="middle">'
                     f'{esc(_text(tick, decimals, "s"))}</text>')
    for index, (name, rows) in enumerate(groups):
        center_y = top + row_h * index + row_h / 2
        parts.append(f'<text x="{left - 10}" y="{center_y + 4:.1f}" class="chart-text" text-anchor="end">'
                     f'{esc(name)}</text>')
        done = [row['latency_s'] for row in rows if row.get('complete') and row.get('latency_s') is not None]
        if done:
            mean = sum(done) / len(done)
            x = x_at(mean)
            parts.append(f'<line x1="{x:.1f}" y1="{center_y - 13:.1f}" x2="{x:.1f}" y2="{center_y + 13:.1f}" '
                         f'class="chart-mean"><title>已完成均值 {esc(_text(mean, 2, "s"))}</title></line>')
        for j, row in enumerate(rows):
            latency = row.get('latency_s')
            if latency is None:
                continue
            jitter = ((j * 37) % 11 - 5) * 1.4
            css = 'dot-done' if row.get('complete') else 'dot-open'
            parts.append(f'<circle cx="{x_at(latency):.1f}" cy="{center_y + jitter:.1f}" r="4.5" class="{css}">'
                         f'<title>{esc(row.get("case"))} 第{esc(row.get("turn"))}轮 · '
                         f'{esc(_text(latency, 2, "s"))} · {esc(row.get("status_label"))}</title></circle>')
    parts.append('</svg>')
    return ''.join(parts)


def _svg_tokens(rows, max_mean, *, width=640) -> str:
    """各类型平均业务 LLM tokens（内联 SVG 横向条形图）。"""
    row_h, left, right, top, bottom = 30, 122, 128, 8, 22
    top_value, ticks, _decimals = _nice_ticks(max(max_mean or 0, 1), target=3)
    height = top + row_h * len(rows) + bottom
    plot_w = width - left - right

    def x_at(value):
        return left + plot_w * min(value, top_value) / top_value

    parts = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="各类型平均业务 tokens">']
    for tick in ticks[1:]:
        x = x_at(tick)
        parts.append(f'<line x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{top + row_h * len(rows)}" class="chart-grid"/>')
    for index, row in enumerate(rows):
        y = top + index * row_h + row_h / 2
        parts.append(f'<text x="{left - 10}" y="{y + 4:.1f}" class="chart-text" text-anchor="end">'
                     f'{esc(row.get("name"))}</text>')
        value = row.get('mean_llm_tokens')
        if value is None:
            parts.append(f'<text x="{left + 6}" y="{y + 4:.1f}" class="chart-muted">计量不完整（≥ '
                         f'{esc(_int_text(row.get("observed_tokens_lower_bound")))}）</text>')
            continue
        width_px = max(2.0, x_at(value) - left)
        parts.append(f'<rect x="{left}" y="{y - 9:.1f}" width="{width_px:.1f}" height="18" rx="4" class="chart-bar">'
                     f'<title>{esc(row.get("name"))}：{esc(_int_text(value))} tokens / 轮，'
                     f'{esc(row.get("runs"))} 轮</title></rect>')
        parts.append(f'<text x="{left + width_px + 8:.1f}" y="{y + 4:.1f}" class="chart-text">'
                     f'{esc(_int_text(value))}</text>')
    parts.append('</svg>')
    return ''.join(parts)


# 批次来源 / 复核 / 部分报告的展示徽标。
def _source_badge(batch) -> str:
    source = str(batch.get('source') or '')
    label = batch.get('source_label') or ('平台' if source == 'platform' else '命令行')
    css = 'info' if source == 'platform' else ''
    return f'<span class="badge {css}">{esc(label)}</span>'


def _partial_badge(batch) -> str:
    if not batch.get('partial_report'):
        return ''
    return '<span class="badge warn" title="报告不完整：缺少部分轮次或满意度待评分">▲ 部分报告</span>'


def _review_cell(batch) -> str:
    progress = batch.get('review_progress')
    if not progress:
        return '<span class="muted">—</span>'
    total = progress.get('total') or 0
    reviewed = progress.get('reviewed') or 0
    return f'<span class="nowrap">{reviewed} / {total}</span>'


def _env_cell(batch) -> str:
    environment = batch.get('environment') or {}
    name = environment.get('name') or ''
    address = environment.get('base_url') or ''
    if name:
        return f'{esc(name)}<div class="cell-sub mono">{esc(address or "—")}</div>'
    if address:
        return f'<span class="mono">{esc(address)}</span>'
    return '<span class="muted">—</span>'


def _batch_metrics_cell(batch) -> str:
    if not batch.get('report_available'):
        return '<span class="muted">尚未评分</span>'
    metrics = batch.get('metrics') or {}
    routing = metrics.get('routing') or {}
    sql = metrics.get('sql') or {}
    recall = metrics.get('rag_recall') or {}
    satisfaction = metrics.get('rag_satisfaction') or {}
    cost = metrics.get('cost') or {}
    latency = metrics.get('latency') or {}
    primary = []
    if routing.get('accuracy_pct') is not None:
        primary.append(f"路由 {_text(routing['accuracy_pct'], 1, '%')}")
    if sql.get('accuracy_pct') is not None:
        primary.append(f"SQL {_text(sql['accuracy_pct'], 1, '%')}")
    if recall.get('mean_recall_at_5') is not None:
        primary.append(f"召回 {_text(recall['mean_recall_at_5'], 3)}")
    if satisfaction.get('mean_score') is not None:
        primary.append(f"满意度 {_text(satisfaction['mean_score'], 2)}")
    secondary = []
    if cost.get('mean_llm_tokens_per_run') is not None:
        secondary.append(f"tokens {_int_text(cost['mean_llm_tokens_per_run'])}")
    if cost.get('mean_requests_per_run') is not None:
        secondary.append(f"请求 {_text(cost['mean_requests_per_run'], 2)}")
    if latency.get('single_p50_s') is not None:
        secondary.append(f"单轮时延 P50 {_text(latency['single_p50_s'], 2, 's')}"
                         f"（均值 {_text(latency.get('single_mean_s'), 2, 's')}）")
    elif latency.get('single_mean_s') is not None:
        secondary.append(f"单轮时延 {_text(latency['single_mean_s'], 2, 's')}")
    if not primary and not secondary:
        return '<span class="muted">—</span>'
    lines = []
    for index in range(0, len(primary), 2):
        lines.append(f'<div>{" · ".join(primary[index:index + 2])}</div>')
    secondary_html = (f'<div class="muted">{" · ".join(secondary)}</div>' if secondary else '')
    return f'<div class="metric-lines">{"".join(lines)}{secondary_html}</div>'


def _results_progress_cell(batch) -> str:
    """结果首页的紧凑进度列：完成/总数 + 百分比 + 细进度条（宽度由页尾脚本设置）。"""
    progress = batch.get('progress') or {}
    done, total = progress.get('done'), progress.get('total')
    percent = _percent(progress)
    return (
        f'<div class="progress-line"><span>{esc(done if done is not None else 0)} / '
        f'{esc(total if total is not None else 0)}</span>'
        f'<span class="muted">{esc(_fmt_num(percent))}%</span></div>'
        f'<div class="progress-track"><div class="progress-fill" data-percent="{esc(_fmt_num(percent))}"></div></div>'
    )


def _batch_row(batch) -> str:
    name = str(batch.get('name') or '')
    quoted = quote(name, safe='')
    dashboard_href = f'/batches/{quoted}/dashboard'
    detail_href = f'/batches/{quoted}'
    is_platform = batch.get('source') == 'platform'
    report_available = bool(batch.get('report_available'))
    actions = []
    if report_available:
        actions.append(f'<a href="{esc(dashboard_href)}">查看看板</a>')
    else:
        actions.append('<span class="muted">看板 —</span>')
    if batch.get('review_progress'):
        review_href = f'/batches/{quote(name, safe="")}/reviews'
        actions.append(f'<a href="{esc(review_href)}">人工复核</a>')
    if is_platform:
        actions.append(f'<a href="{esc(detail_href)}">批次详情</a>')
    name_html = (f'<a class="nowrap" href="{esc(dashboard_href)}">{esc(name)}</a>' if report_available
                 else f'<span class="nowrap">{esc(name)}</span>')
    partial_badge = _partial_badge(batch)
    score_time = _time_cell(batch.get('scored_at'), extra=(' ' + partial_badge if partial_badge else ''))
    return (
        '<tr>'
        f'<td>{name_html}<div class="cell-sub">{esc(batch.get("mode_label") or "")} · {esc(batch.get("dataset_version") or "—")}</div></td>'
        f'<td class="status-col">{_status_chip(batch.get("status"))}</td>'
        f'<td class="nowrap">{esc(batch.get("mode_label") or "—")}</td>'
        f'<td>{_source_badge(batch)}</td>'
        f'<td>{_env_cell(batch)}</td>'
        f'<td class="progress-col">{_results_progress_cell(batch)}</td>'
        f'<td>{_batch_metrics_cell(batch)}</td>'
        f'<td>{score_time}</td>'
        f'<td class="nowrap">{_review_cell(batch)}</td>'
        f'<td class="nowrap">{" ".join(actions)}</td>'
        '</tr>')


def _version_tabs(payload) -> str:
    versions = payload.get('versions') or []
    selected = payload.get('selected_version')
    total = payload.get('total_batches') or 0
    links = [('all', '全部版本', total)]
    for group in versions:
        links.append((group.get('version'), group.get('version'), group.get('batch_count') or 0))
    html_links = []
    for value, label, count in links:
        href = '/results' if value == 'all' else f'/results?version={quote(str(value), safe="")}'
        active = ' class="active"' if str(value) == str(selected) else ''
        html_links.append(f'<a href="{esc(href)}"{active}>{esc(label)}（{esc(count)}）</a>')
    return f'<div class="version-tabs">{"".join(html_links)}</div>'


def _version_summary(payload) -> str:
    selected = payload.get('selected_version')
    versions = payload.get('versions') or []
    if selected == 'all':
        return f'<span>当前范围 <b>全部版本</b></span><span>批次总数 <b>{esc(payload.get("total_batches") or 0)}</b></span>'
    group = next((item for item in versions if item.get('version') == selected), None)
    if group is None:
        return ''
    parts = [
        f'<span>版本 <b>{esc(group.get("version"))}</b></span>',
        f'<span>冻结时间 <b>{esc(_short_time(group.get("freeze_time")) or "—")}</b></span>',
        f'<span>业务基准日 <b>{esc(group.get("business_date") or "—")}</b></span>',
        f'<span>批次 <b>{esc(group.get("batch_count") or 0)}</b>（正式 {esc(group.get("formal_count") or 0)} / 调试 {esc(group.get("debug_count") or 0)}）</span>',
        f'<span>最近正式批次 <b>{esc(group.get("latest_formal") or "—")}</b></span>',
    ]
    return ''.join(parts)


def _trend_card(payload) -> str:
    batches = [batch for batch in (payload.get('batches') or []) if batch.get('report_available')]
    batches.sort(key=lambda batch: (batch.get('scored_at') or '', batch.get('name') or ''))
    metrics = payload.get('trend_metrics') or []
    if not batches:
        return ('<section class="card"><h2>指标趋势</h2>'
                '<div class="sub">同一版本下已评分批次按评分时间排列</div>'
                '<div class="placeholder">当前范围还没有已评分批次，暂无趋势可看。</div></section>')
    charts = []
    table_rows = []
    for metric in metrics:
        points = []
        for batch in batches:
            section = (batch.get('metrics') or {}).get(metric.get('key')) or {}
            value = section.get(metric.get('field'))
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                points.append({'label': batch.get('name') or '', 'value': float(value)})
        digits = 1 if metric.get('unit') == '%' else (3 if metric.get('key') == 'rag_recall' else 2)
        chart = _svg_trend(points, low=metric.get('min', 0), high=metric.get('max', 1),
                           unit=metric.get('unit') or '', digits=digits) if points else (
            '<div class="placeholder">没有可比较的批次</div>')
        charts.append(f'<div class="trend-chart"><h3>{esc(metric.get("label"))}</h3>'
                      f'<div class="sub">{len(points)} 个已评分批次</div>'
                      f'<div class="chart-wrap">{chart}</div></div>')
        table_rows.append((metric, points))
    data_rows = []
    for batch in batches:
        cells = [f'<td>{esc(batch.get("name"))}</td>', f'<td class="nowrap">{esc(_short_time(batch.get("scored_at")) or "—")}</td>']
        for metric, _points in table_rows:
            section = (batch.get('metrics') or {}).get(metric.get('key')) or {}
            value = section.get(metric.get('field'))
            digits = 1 if metric.get('unit') == '%' else (3 if metric.get('key') == 'rag_recall' else 2)
            cells.append(f'<td class="num">{esc(_text(value, digits, metric.get("unit") or ""))}</td>')
        data_rows.append(f'<tr>{"".join(cells)}</tr>')
    header = ('<th>批次</th><th>评分时间</th>'
              + ''.join(f'<th class="num">{esc(metric.get("label"))}</th>' for metric, _points in table_rows))
    table = (f'<details class="datatable"><summary>查看数据表</summary>'
             f'<div class="table-scroll"><table class="data-table"><thead><tr>{header}</tr></thead>'
             f'<tbody>{"".join(data_rows)}</tbody></table></div></details>')
    return ('<section class="card"><h2>指标趋势</h2>'
            '<div class="sub">同一版本下已评分批次按评分时间排列；各指标使用各自口径与分母。</div>'
            f'<div class="trend-grid">{"".join(charts)}</div>{table}</section>')


def render_results_home(payload, *, nonce, status=None):
    """结果首页（DSB-02 / DSB-04）：版本切换、批次列表（状态/进度/关键指标/完整性/复核）、指标趋势。"""
    payload = payload or {}
    batches = payload.get('batches') or []
    rows = ''.join(_batch_row(batch) for batch in batches)
    if not rows:
        selected = payload.get('selected_version')
        if selected and selected != 'all' and not payload.get('selected_version_valid', True):
            message = f'版本 {selected} 不存在：该版本还没有批次。请切换其他版本。'
        elif selected == 'all' or not payload.get('versions'):
            message = '还没有批次。可用「发起批次」创建第一个评测批次。'
        else:
            message = f'评测集版本 {selected} 下还没有批次。'
        rows = f'<tr><td colspan="10" class="empty">{esc(message)}</td></tr>'
    default_version = payload.get('default_version')
    default_note = (f'默认版本 <b>{esc(default_version)}</b>'
                    '（该版本最近一次正式批次）' if default_version else '还没有批次')
    source_counts = payload.get('source_counts') or {}
    source_note = (f'共 {esc(payload.get("total_batches") or 0)} 个批次 · 平台 {esc(source_counts.get("platform") or 0)}'
                   f' · 命令行 {esc(source_counts.get("command") or 0)}')
    selected = payload.get('selected_version')
    refresh_href = ('/results' if selected in (None, 'all')
                    else f'/results?version={quote(str(selected), safe="")}')
    content = (
        '<div class="page-head">'
        '<div>'
        '<h2 class="page-title">结果</h2>'
        f'<div class="muted">按评测集版本组织历史结果；{source_note}。版本、批次与看板均可直接访问。</div>'
        '</div>'
        '<div class="btn-row">'
        f'<a class="btn" href="{esc(refresh_href)}">刷新</a>'
        '<a class="btn primary" href="/batches/new">＋ 发起批次</a>'
        '</div>'
        '</div>'
        '<div class="banner error" id="page-error" role="alert" hidden></div>'
        '<section class="card">'
        f'{_version_tabs(payload)}'
        f'<div class="version-note">{default_note}</div>'
        f'<div class="meta-line">{_version_summary(payload)}</div>'
        '</section>'
        '<section class="card">'
        f'<h2>批次列表 · {esc("全部版本" if selected == "all" else (selected or "—"))}</h2>'
        '<div class="sub">状态一律以图标加文字表达；进度按用例计；「部分报告」表示报告不完整或满意度待评分。'
        '点批次名或「查看看板」进入批次看板。</div>'
        '<div class="table-scroll"><table class="data-table results-table">'
        '<thead><tr><th>批次</th><th>状态</th><th>类型</th><th>来源</th><th>环境</th><th>进度</th>'
        '<th>关键指标</th><th>评分时间</th><th>复核</th><th>操作</th></tr></thead>'
        f'<tbody>{rows}</tbody></table></div>'
        '<p class="hint">平台批次的「批次详情」页提供执行日志与停止/续跑/重新评分；命令行批次的报告直接来自 '
        '<span class="mono">evals/runs/&lt;批次&gt;/report.json</span>。</p>'
        '</section>'
        f'{_trend_card(payload)}'
    )
    return render_page('结果', 'results', content, nonce=nonce, status=status)


# ------------------------------------------------------------------ batch dashboard page
def _dash_metric(label, value_html, note=''):
    return _metric(label, value_html, note)


def _dashboard_metrics(report, satisfaction) -> str:
    routing = report.get('routing') or {}
    sql = report.get('sql') or {}
    recall = report.get('rag_recall') or {}
    cost = report.get('cost') or {}
    latency = report.get('latency') or {}
    single = latency.get('single') or {}
    per_turn = latency.get('multi_per_turn') or {}
    group = latency.get('multi_group') or {}
    sat_value = _text(satisfaction.get('mean_score'), 2)
    sat_note = (f"已评 {satisfaction.get('scored')} 项，待评分 {satisfaction.get('pending')} 项"
                if satisfaction.get('pending') else f"{satisfaction.get('targets')} 个目标，满分 5")
    if satisfaction.get('mean_score') is None and satisfaction.get('scored'):
        sat_value = _text(satisfaction.get('mean_score_scored_only'), 2)
        sat_note = f"已评 {satisfaction.get('scored')} 项（非最终）"
    tiles = ''.join([
        _dash_metric('路由准确率（工具路径）', esc(_text(routing.get('accuracy_pct'), 1, '%')),
                     _ratio_text(routing.get('correct'), routing.get('total')) + ' 轮 · 按实际工具调用'),
        _dash_metric('SQL 准确率', esc(_text(sql.get('accuracy_pct'), 1, '%')),
                     _ratio_text(sql.get('correct'), sql.get('total')) + ' 个目标'),
        _dash_metric('RAG 证据召回 Recall@5', esc(_text(recall.get('mean_recall_at_5'), 3)),
                     f"{esc(recall.get('targets'))} 个目标均值；全中 {esc(recall.get('full_hit_targets'))}"),
        _dash_metric('RAG 答案满意度', esc(sat_value), sat_note),
        _dash_metric('平均业务 LLM tokens', esc(_int_text(cost.get('mean_llm_tokens_per_run'))),
                     f"计量覆盖 {esc(_text(cost.get('metering_coverage_pct'), 1, '%'))}；"
                     f"已观测 {esc(_int_text(cost.get('observed_llm_tokens_lower_bound')))}"),
        _dash_metric('平均模型请求次数', esc(_text(cost.get('mean_requests_per_run'), 2)), '每次运行'),
        _dash_metric('单轮时延 P50', esc(_text(single.get('p50_s'), 2, 's')),
                     f"均值 {esc(_text(single.get('mean_s'), 2, 's'))} · P95 {esc(_text(single.get('p95_s'), 2, 's'))}；"
                     f"成功 {esc(single.get('n'))}，失败 {esc(single.get('failed_n'))}"),
        _dash_metric('多轮每轮时延 P50', esc(_text(per_turn.get('p50_s'), 2, 's')),
                     f"均值 {esc(_text(per_turn.get('mean_s'), 2, 's'))} · P95 {esc(_text(per_turn.get('p95_s'), 2, 's'))}；"
                     f"成功 {esc(per_turn.get('n'))} 轮"),
        _dash_metric('多轮整组时延 P50', esc(_text(group.get('p50_s'), 2, 's')),
                     f"均值 {esc(_text(group.get('mean_s'), 2, 's'))} · P95 {esc(_text(group.get('p95_s'), 2, 's'))}；"
                     f"完整 {esc(group.get('n'))} 组"),
    ])
    return f'<section class="card"><h2>指标总览</h2><div class="sub">7 项指标各用各自的分母，不合成总分；— 表示不适用或暂无数据。</div>' \
           f'<div class="metric-grid dash-metrics">{tiles}</div></section>'


def _dashboard_categories(categories) -> str:
    rows = []
    for category in categories:
        tokens = ('—' if not category.get('runs') else
                  (_int_text(category.get('tokens')) if category.get('tokens') is not None
                   else f"计量不完整（≥ {_int_text(category.get('tokens_lower'))}）"))
        latency = ('—' if not category.get('latency_n') else
                   f"{_text(category.get('latency_mean_s'), 2, 's')} / "
                   f"{_text(category.get('latency_p50_s'), 2, 's')} / "
                   f"{_text(category.get('latency_p95_s'), 2, 's')}")
        if not category.get('rag_n'):
            satisfaction = '—'
        elif category.get('satisfaction') is None:
            satisfaction = f"待评分（已评 {esc(category.get('satisfaction_scored'))}）"
        else:
            satisfaction = _text(category.get('satisfaction'), 2)
        rows.append(
            '<tr>'
            f'<td>{esc(category.get("name"))}</td>'
            f'<td class="num">{esc(category.get("cases"))}</td>'
            f'<td class="num">{esc(category.get("turns"))}</td>'
            f'<td class="num">{esc(_ratio_text(category.get("route_ok"), category.get("route_n")))}</td>'
            f'<td class="num">{esc(_ratio_text(category.get("sql_ok"), category.get("sql_n")))}</td>'
            f'<td class="num">{esc(_text(category.get("recall"), 3))}</td>'
            f'<td class="num">{esc(satisfaction)}</td>'
            f'<td class="num">{esc(tokens)}</td>'
            f'<td class="num">{esc(_text(category.get("requests"), 2))}</td>'
            f'<td class="num">{esc(latency)}</td>'
            '</tr>')
    if not rows:
        rows = ['<tr><td colspan="10" class="empty">本批次没有逐轮评分数据。</td></tr>']
    return ('<section class="card"><h2>分类型结果</h2>'
            '<div class="sub">各指标使用各自的分母；“—”表示该类型没有这项目标。多轮时延为每轮耗时。</div>'
            '<div class="table-scroll"><table class="data-table"><thead><tr>'
            '<th>类型</th><th class="num">用例</th><th class="num">轮</th><th class="num">路径正确</th>'
            '<th class="num">SQL 正确</th><th class="num">Recall@5</th><th class="num">满意度</th>'
            '<th class="num">平均 tokens</th><th class="num">平均请求</th><th class="num">时延 均值 / P50 / P95</th>'
            f'</tr></thead><tbody>{"".join(rows)}</tbody></table></div></section>')


def _dashboard_confusion(confusion) -> str:
    rows = confusion.get('rows') or []
    columns = confusion.get('columns') or []
    if not rows:
        return ('<section class="card"><h2>路由混淆矩阵</h2>'
                '<div class="placeholder">本批次没有路由评分数据。</div></section>')
    header = ('<th class="row-head">金标路径 \\ 实际路径</th>'
              + ''.join(f'<th class="num">{esc(column.get("label"))}</th>' for column in columns)
              + '<th class="num">合计</th>')
    body = []
    for row in rows:
        cells = []
        for cell in row.get('cells') or []:
            cells.append(f'<td class="heat heat-{esc(cell.get("level"))}" '
                         f'title="金标路径 {esc(row.get("label"))} → 实际路径 {esc(cell.get("label"))}：'
                         f'{esc(cell.get("count"))} 轮，占该行 {esc(cell.get("share_pct"))}%">'
                         f'{esc(cell.get("count"))}</td>')
        body.append(f'<tr><th class="row-head">{esc(row.get("label"))}</th>'
                    f'{"".join(cells)}<td class="num">{esc(row.get("total"))}</td></tr>')
    return ('<section class="card"><h2>路由混淆矩阵</h2>'
            f'<div class="sub">行：金标工具路径；列：按实际执行的工具调用推断的实际路径。正确 '
            f'{esc(confusion.get("correct"))} / {esc(confusion.get("total"))} 轮（'
            f'{esc(_text(confusion.get("accuracy_pct"), 1, "%"))}）。颜色深浅 = 占该行金标路径的比例（20% 一档）。</div>'
            '<div class="table-scroll"><table class="data-table heat-table"><thead><tr>'
            f'{header}</tr></thead><tbody>{"".join(body)}</tbody></table></div>'
            '<p class="data-note">对角线为路径一致；悬停单元格可看占该行比例。</p></section>')


def _dashboard_satisfaction(satisfaction) -> str:
    bars = satisfaction.get('bars') or []
    if not satisfaction.get('targets'):
        return ('<section class="card"><h2>RAG 答案满意度分布</h2>'
                '<div class="placeholder">本批次没有法规问答目标。</div></section>')
    svg = _svg_satisfaction(bars)
    stats = (f"评分模型 <b>{esc(satisfaction.get('judge_model') or '未调用')}</b>"
             f" · 已评 {esc(satisfaction.get('scored'))} / {esc(satisfaction.get('targets'))} 项"
             f" · 待评分 {esc(satisfaction.get('pending'))} 项"
             f" · 人工纠正 {esc(satisfaction.get('manual_corrections'))} 项")
    table = ('<details class="datatable"><summary>查看数据表</summary>'
             '<table class="data-table"><thead><tr><th>分数</th><th class="num">目标数</th></tr></thead><tbody>'
             + ''.join(f'<tr><td>{esc(bar.get("label"))}</td><td class="num">{esc(bar.get("count"))}</td></tr>'
                       for bar in bars)
             + '</tbody></table></details>')
    return ('<section class="card"><h2>RAG 答案满意度分布</h2>'
            f'<div class="sub">{stats}</div><div class="chart-wrap">{svg}</div>{table}</section>')


def _dashboard_latency(latency, categories) -> str:
    rounds = latency.get('rounds') or []
    names = [category.get('name') for category in categories if category.get('name')]
    if not rounds:
        return ('<section class="card"><h2>各轮时延分布</h2>'
                '<div class="placeholder">本批次没有计时数据。</div></section>')
    svg = _svg_latency(rounds, names)
    legend = ('<div class="legend">'
              '<span><i class="swatch-dot"></i>已完成</span>'
              '<span><i class="swatch-ring"></i>未完成或失败</span>'
              '<span><i class="swatch-line"></i>已完成均值</span></div>')
    single = latency.get('single') or {}
    per_turn = latency.get('multi_per_turn') or {}
    group = latency.get('multi_group') or {}
    summary = ''.join([
        f'<span>单轮 {esc(_text(single.get("mean_s"), 2, "s"))}'
        f'（P50 {esc(_text(single.get("p50_s"), 2, "s"))} · P95 {esc(_text(single.get("p95_s"), 2, "s"))}，'
        f'失败 {esc(single.get("failed_n"))}）</span>',
        f'<span>多轮每轮 {esc(_text(per_turn.get("mean_s"), 2, "s"))}'
        f'（P50 {esc(_text(per_turn.get("p50_s"), 2, "s"))} · P95 {esc(_text(per_turn.get("p95_s"), 2, "s"))}）</span>',
        f'<span>多轮整组 {esc(_text(group.get("mean_s"), 2, "s"))}'
        f'（P50 {esc(_text(group.get("p50_s"), 2, "s"))} · P95 {esc(_text(group.get("p95_s"), 2, "s"))}）</span>',
    ])
    rows = []
    for category in categories:
        if not category.get('latency_n'):
            continue
        rows.append(f'<tr><td>{esc(category.get("name"))}</td>'
                    f'<td class="num">{esc(category.get("latency_n"))}</td>'
                    f'<td class="num">{esc(_text(category.get("latency_mean_s"), 2, "s"))}</td>'
                    f'<td class="num">{esc(_text(category.get("latency_p50_s"), 2, "s"))}</td>'
                    f'<td class="num">{esc(_text(category.get("latency_p95_s"), 2, "s"))}</td></tr>')
    table = ('<details class="datatable"><summary>查看数据表</summary>'
             '<table class="data-table"><thead><tr><th>类型</th><th class="num">已完成轮数</th>'
             '<th class="num">均值</th><th class="num">P50</th><th class="num">P95</th></tr></thead><tbody>'
             + ''.join(rows) + '</tbody></table></details>')
    return ('<section class="card"><h2>各轮时延分布</h2>'
            '<div class="sub">每个点是一轮运行的客户端耗时（秒）；未完成的轮次用时单独标出，不计入均值。</div>'
            f'<div class="meta-line">{summary}</div>{legend}'
            f'<div class="chart-wrap">{svg}</div>{table}</section>')


def _dashboard_tokens(tokens) -> str:
    rows = tokens.get('by_type') or []
    summary = ''.join([
        f'<span>平均 tokens <b>{esc(_int_text(tokens.get("mean_llm_tokens_per_run")))}</b> / 轮</span>',
        f'<span>已观测合计 <b>{esc(_int_text(tokens.get("observed_llm_tokens_lower_bound")))}</b></span>',
        f'<span>计量覆盖 <b>{esc(_text(tokens.get("metering_coverage_pct"), 1, "%"))}</b></span>',
        f'<span>平均请求 <b>{esc(_text(tokens.get("mean_requests_per_run"), 2))}</b> / 轮</span>',
    ])
    if not rows:
        body = '<div class="placeholder">本批次没有 tokens 计量数据。</div>'
    else:
        svg = _svg_tokens(rows, tokens.get('max_mean_tokens') or 0)
        table_rows = ''.join(
            f'<tr><td>{esc(row.get("name"))}</td>'
            f'<td class="num">{esc(row.get("runs"))}</td>'
            f'<td class="num">{esc(_int_text(row.get("mean_llm_tokens")))}</td>'
            f'<td class="num">{esc(_int_text(row.get("observed_tokens_lower_bound")))}</td>'
            f'<td class="num">{esc(_text(row.get("mean_requests"), 2))}</td></tr>'
            for row in rows)
        table = ('<details class="datatable"><summary>查看数据表</summary>'
                 '<table class="data-table"><thead><tr><th>类型</th><th class="num">轮数</th>'
                 '<th class="num">平均 tokens</th><th class="num">已观测合计</th><th class="num">平均请求</th>'
                 f'</tr></thead><tbody>{table_rows}</tbody></table></details>')
        body = f'<div class="chart-wrap">{svg}</div>{table}'
    return ('<section class="card"><h2>tokens / 成本</h2>'
            f'<div class="sub">业务 LLM 的 input + output tokens；任一调用缺少用量时该类型只给已观测下界。</div>'
            f'<div class="meta-line">{summary}</div>{body}</section>')


_FAILURE_SHORT = {'路由准确率': '路由', 'SQL准确率': 'SQL', 'RAG证据召回': '召回',
                  'RAG答案满意度': '满意度', '运行完成': '运行'}
_RUN_STATUS_MARKS = {
    'succeeded': ('✓', 'ok'), 'clarify': ('○', 'todo'), 'partial': ('▲', 'warn'),
    'failed': ('✗', 'fail'), 'client_timeout': ('✗', 'fail'),
    'connection_error': ('✗', 'fail'), 'exception': ('✗', 'fail'),
    'cancelled': ('▲', 'warn'), 'budget_exceeded': ('▲', 'warn'), 'aborted': ('✗', 'fail'),
}


def _run_status_html(turn) -> str:
    status = str(turn.get('status') or '')
    icon, css = _RUN_STATUS_MARKS.get(status, ('○', 'todo'))
    return f'<span class="mark {css}" aria-hidden="true">{icon}</span> {esc(turn.get("status_label") or status or "—")}'


def _turn_failure_html(turn) -> str:
    metrics = turn.get('failed_metrics') or []
    if not metrics:
        return '<span class="muted">—</span>'
    short = '、'.join(_FAILURE_SHORT.get(metric, metric) for metric in metrics)
    return f'<span class="mark warn" aria-hidden="true">▲</span> <span title="{esc("；".join(metrics))}">{esc(short)}</span>'


def _dashboard_turns(data, *, batch_name) -> str:
    turns = data.get('turns') or []
    cases = data.get('cases') or []
    failures = data.get('failures') or []
    repeat = (data.get('meta') or {}).get('repeat') or 1
    quoted_batch = quote(str(batch_name), safe='')
    show_repeat = isinstance(repeat, int) and repeat > 1
    header = ['用例', '轮', '类型', '问题', '路径', 'SQL', 'Recall@5', '满意度', '失败', '终态', '耗时']
    if show_repeat:
        header.insert(2, '重复')
    rows = []
    for turn in turns:
        route = turn.get('route') or {}
        case = str(turn.get('case') or '')
        case_href = f'/batches/{quoted_batch}/cases/{quote(case, safe="")}'
        route_css = 'ok' if route.get('correct') else 'fail'
        route_icon = '✓' if route.get('correct') else '✗'
        route_html = (f'<span class="nowrap" title="金标路径 {esc(route.get("expected_label"))}；'
                      f'实际路径 {esc(route.get("actual_label"))}">'
                      f'<span class="mark {route_css}" aria-hidden="true">{route_icon}</span> '
                      f'{esc(route.get("actual_label") or "—")}</span>')
        sql_total = turn.get('sql_total') or 0
        if sql_total:
            sql_ok = turn.get('sql_correct') or 0
            sql_css = 'ok' if sql_ok == sql_total else 'fail'
            sql_icon = '✓' if sql_ok == sql_total else '✗'
            sql_html = (f'<span class="mark {sql_css}" aria-hidden="true">{sql_icon}</span> '
                        f'{esc(sql_ok)} / {esc(sql_total)}')
        else:
            sql_html = '<span class="muted">—</span>'
        recall = turn.get('recall')
        if recall is None:
            recall_html = '<span class="muted">—</span>'
        else:
            recall_css = 'ok' if recall >= 1 else 'fail'
            recall_icon = '✓' if recall >= 1 else '✗'
            recall_html = (f'<span class="mark {recall_css}" aria-hidden="true">{recall_icon}</span> '
                           f'{esc(_text(recall, 2))}')
        satisfaction = turn.get('satisfaction')
        if satisfaction is None:
            satisfaction_html = ('<span class="muted">—</span>' if not (turn.get('rag_targets') or [])
                                 else '<span class="muted">待评分</span>')
        else:
            satisfaction_html = f'<span class="num">{esc(_text(satisfaction, 0))}</span>'
        question = str(turn.get('question') or '')
        cells = [
            f'<td class="nowrap"><a class="case-link" href="{esc(case_href)}">{esc(case)}</a></td>',
            f'<td class="num">{esc(turn.get("turn"))}</td>',
            f'<td class="nowrap">{esc(turn.get("category"))}</td>',
            f'<td class="q" title="{esc(question)}"><span>{esc(question)}</span></td>',
            f'<td>{route_html}</td>',
            f'<td>{sql_html}</td>',
            f'<td class="num">{recall_html}</td>',
            f'<td class="num">{satisfaction_html}</td>',
            f'<td>{_turn_failure_html(turn)}</td>',
            f'<td class="nowrap">{_run_status_html(turn)}</td>',
            f'<td class="num">{esc(_text(turn.get("latency_s"), 2, "s"))}</td>',
        ]
        if show_repeat:
            cells.insert(2, f'<td class="num">{esc(turn.get("repeat"))}</td>')
        rows.append(f'<tr>{"".join(cells)}</tr>')
    if not rows:
        rows = [f'<tr><td colspan="{len(header)}" class="empty">本批次没有评分明细（scores.jsonl 为空）。</td></tr>']
    return ('<section class="card"><h2>逐题明细</h2>'
            f'<div class="sub">共 {esc(len(turns))} 轮（{esc(len(cases))} 个用例），失败记录 {esc(len(failures))} 条；'
            '点击用例编号进入用例详情（DSB-05）。失败列按报告失败记录与逐目标判定汇总。</div>'
            '<div class="table-scroll"><table class="data-table case-table"><thead><tr>'
            + ''.join(f'<th class="{"num" if name in ("轮", "重复", "Recall@5", "满意度", "耗时") else ""}">'
                      f'{esc(name)}</th>' for name in header)
            + f'</tr></thead><tbody>{"".join(rows)}</tbody></table></div></section>')


def render_batch_dashboard(data, *, nonce, status=None):
    """平台内批次看板（DSB-01 / DSB-04）：指标总览、分类型、混淆矩阵、满意度、时延、tokens、逐题明细。"""
    data = data or {}
    summary = data.get('summary') or {}
    meta = data.get('meta') or {}
    report = data.get('report') or {}
    completeness = data.get('completeness') or {}
    name = str(meta.get('name') or summary.get('name') or '')
    quoted_name = quote(name, safe='')
    version = meta.get('dataset_version') or summary.get('dataset_version') or ''
    back_href = '/results' if not version else f'/results?version={quote(str(version), safe="")}'
    partial = bool((summary or {}).get('partial_report'))
    banner = ''
    if partial:
        banner = ('<div class="banner warn" role="status"><span aria-hidden="true">▲</span><div>'
                  f'<strong>部分报告：</strong>应有 {esc(completeness.get("expected_turns"))} 轮，'
                  f'记录 {esc(completeness.get("recorded_turns"))} 轮，'
                  f'缺失 {esc(len(completeness.get("missing_turns") or []))} 轮，'
                  f'待评分 {esc(completeness.get("satisfaction_pending"))} 项。'
                  '报告指标可能不完整。</div></div>')
    notes = completeness.get('notes') or []
    notes_html = ''
    if notes:
        notes_html = ('<div class="banner warn"><span aria-hidden="true">▲</span><div>'
                      + '<br>'.join(esc(note) for note in notes) + '</div></div>')
    environment = summary.get('environment') or {}
    env_text = environment.get('name') or environment.get('base_url') or '—'
    address = environment.get('base_url') or meta.get('address') or ''
    source_badge = _source_badge(summary)
    meta_items = [
        f'<span>模式 <b>{esc(meta.get("mode_label") or "—")}</b></span>',
        f'<span>评测集 <b>{esc(version or "—")}</b></span>',
        f'<span>业务基准日 <b>{esc(meta.get("business_date") or "—")}</b></span>',
        f'<span>重复 <b>{esc(meta.get("repeat"))}</b> 次</span>',
        f'<span>评分时间 <b>{esc(_full_time(meta.get("scored_at")) or "—")}</b></span>',
        f'<span>被测环境 <b>{esc(env_text)}</b>{(" " + esc(address)) if address and address != env_text else ""}</span>',
        f'<span>应有 / 记录轮数 <b>{esc(completeness.get("expected_turns"))} / {esc(completeness.get("recorded_turns"))}</b></span>',
        f'<span>配置指纹 <b class="mono">{esc(str(meta.get("fingerprint") or "—")[:12])}</b></span>',
    ]
    buttons = [f'<a class="btn" href="{esc(back_href)}">← 结果首页</a>',
               f'<a class="btn" href="/api/batches/{quoted_name}/report">报告 JSON</a>']
    review_progress = (data.get('review') or {}).get('progress')
    if review_progress:
        buttons.append(f'<a class="btn" href="/batches/{quoted_name}/reviews">人工复核 · '
                       f'{esc(review_progress.get("reviewed") or 0)} / {esc(review_progress.get("total") or 0)}</a>')
    if summary.get('source') == 'platform':
        buttons.append(f'<a class="btn" href="/batches/{quoted_name}">批次详情</a>')
    content = (
        '<nav class="breadcrumb" aria-label="面包屑">'
        f'<a href="{esc(back_href)}">结果首页</a><span class="muted">/</span>'
        f'<span>批次看板 · {esc(name)}</span></nav>'
        f'{banner}{notes_html}'
        '<div class="page-head">'
        '<div>'
        '<div class="link-row">'
        f'<h2 class="page-title">批次看板 · <span class="mono">{esc(name)}</span></h2>'
        f'{_status_chip(summary.get("status"))}{source_badge}{_partial_badge(summary)}'
        '</div>'
        f'<div class="meta-line">{_join_fragments(meta_items)}</div>'
        '</div>'
        f'<div class="btn-row">{"".join(buttons)}</div>'
        '</div>'
        f'{_dashboard_metrics(report, data.get("satisfaction") or {})}'
        f'{_dashboard_categories(data.get("categories") or [])}'
        '<div class="trend-grid">'
        f'{_dashboard_confusion(data.get("confusion") or {})}'
        f'{_dashboard_satisfaction(data.get("satisfaction") or {})}'
        '</div>'
        '<div class="trend-grid">'
        f'{_dashboard_latency(data.get("latency") or {}, data.get("categories") or [])}'
        f'{_dashboard_tokens(data.get("tokens") or {})}'
        '</div>'
        f'{_dashboard_turns(data, batch_name=name)}'
    )
    title = f'批次看板 · {name}'
    return render_page(title, 'results', content, nonce=nonce, status=status)


def _join_fragments(parts) -> str:
    """拼接已转义的片段（仅用于本模块内部拼装，调用方保证片段安全）。"""
    return ''.join(str(part) for part in parts if part)


# ------------------------------------------------------------------ case detail page
def _case_mark(ok, text, *, title='') -> str:
    """用例详情里的 ✓/✗ 判定标记（ok 为 None → 灰色待评分）。"""
    if ok is None:
        return f'<span class="muted">{esc(text)}</span>'
    css = 'ok' if ok else 'fail'
    icon = '✓' if ok else '✗'
    attr = f' title="{esc(title)}"' if title else ''
    return (f'<span class="nowrap"{attr}><span class="mark {css}" aria-hidden="true">{icon}</span> '
            f'{esc(text)}</span>')


def _case_status_chip(status, label) -> str:
    text = str(status or '')
    icon, css = _RUN_STATUS_MARKS.get(text, ('○', 'todo'))
    return (f'<span class="status-chip {css}"><span class="status-icon" aria-hidden="true">{icon}</span>'
            f'{esc(label or text or "未执行")}</span>')


def _case_score_chip(score) -> str:
    """满意度分数徽标：> 2 分通过（与报告口径一致），否则不通过；None → 待评分。"""
    if score is None:
        return '<span class="score-chip none">待评分</span>'
    css = 'ok' if score > 2 else 'fail'
    return f'<span class="score-chip {css}">{esc(_text(score, 0))} 分</span>'


def _case_short(text, limit=90) -> str:
    value = '' if text is None else str(text)
    return value if len(value) <= limit else value[:limit - 1] + '…'


def _case_capabilities_text(capabilities) -> str:
    items = [str(item) for item in capabilities or [] if item]
    return '、'.join(items) if items else '—'


def _case_turn_head(turn, *, show_repeat=False) -> str:
    parts = [f'<h3>第 {esc(turn.get("turn"))} 轮</h3>',
             _case_status_chip(turn.get('status'), turn.get('status_label'))]
    if show_repeat:
        parts.append(f'<span class="muted">重复第 {esc(turn.get("repeat"))} 次</span>')
    return f'<div class="turn-head">{"".join(parts)}</div>'


def _case_turn_meta(turn) -> str:
    """系统回答卡下的运行信息（耗时 / tokens / 模型请求 / 运行编号 / trace）。"""
    cost = turn.get('cost') or {}
    items = []
    latency = cost.get('latency_s')
    items.append(f'<span>耗时 <b>{esc(_text(latency, 2, "s"))}</b></span>')
    tokens = cost.get('tokens_observed')
    if cost.get('tokens_complete'):
        prompt, completion = cost.get('tokens_prompt'), cost.get('tokens_completion')
        detail = (f'（输入 {esc(_int_text(prompt))} / 输出 {esc(_int_text(completion))}）'
                  if prompt is not None and completion is not None else '')
        items.append(f'<span>tokens <b>{esc(_int_text(tokens))}</b>{detail}</span>')
    elif tokens is not None:
        missing = '、'.join(str(item) for item in cost.get('tokens_missing_routes') or [])
        items.append(f'<span>tokens <b>≥ {esc(_int_text(tokens))}</b>'
                     f'<span class="muted">（计量不完整：{esc(missing or "部分调用未返回用量")}）</span></span>')
    requests = cost.get('requests') or {}
    if requests:
        request_text = ' · '.join(f'{esc(name)} {esc(value)}' for name, value in requests.items())
        items.append(f'<span>模型请求 <b>{esc(cost.get("requests_total") or 0)}</b>'
                     f'<span class="muted">（{request_text}）</span></span>')
    if turn.get('http_status') is not None:
        items.append(f'<span>HTTP <b>{esc(turn.get("http_status"))}</b></span>')
    if turn.get('started_at'):
        items.append(f'<span>开始时间 <b>{esc(_full_time(turn.get("started_at")))}</b></span>')
    if turn.get('run_id'):
        items.append(f'<span>运行编号 <b class="mono">{esc(turn.get("run_id"))}</b></span>')
    if turn.get('trace_id'):
        items.append(f'<span>Trace 编号 <b class="mono">{esc(turn.get("trace_id"))}</b></span>')
    items.append(f'<span>轨迹事件 <b>{esc(turn.get("trace_events") or 0)}</b></span>')
    return f'<div class="turn-meta">{_join_fragments(items)}</div>'


def _case_answer_section(detail) -> str:
    """首屏第一块：系统回答（多轮按轮展示，每轮附此前对话中系统的真实回答）。"""
    turns = detail.get('turns') or []
    multi_repeat = len((detail.get('batch') or {}).get('available_repeats') or []) > 1
    blocks = []
    for turn in turns:
        parts = [_case_turn_head(turn, show_repeat=multi_repeat)]
        parts.append('<div class="block-label">问题</div>'
                     f'<div class="case-question">{esc(turn.get("question") or "（未记录问题）")}</div>')
        history = turn.get('history') or []
        if history:
            items = []
            for item in history:
                answer = item.get('answer')
                answer_html = (f'<div class="history-a">{esc(answer)}</div>'
                               if isinstance(answer, str) and answer.strip()
                               else '<div class="history-a muted">（该轮未返回答案）</div>')
                items.append('<div class="history-item">'
                             f'<div class="history-q">第 {esc(item.get("turn"))} 轮 · 用户：'
                             f'{esc(item.get("question") or "（未记录问题）")}</div>'
                             f'{answer_html}</div>')
            parts.append('<div class="block-label">此前对话（前面轮次系统的真实回答）</div>'
                         f'<div class="history-box">{"".join(items)}</div>')
        answer = turn.get('answer')
        if isinstance(answer, str) and answer.strip():
            parts.append('<div class="block-label">系统回答</div>'
                         f'<div class="answer-block">{esc(answer)}</div>')
        else:
            parts.append('<div class="block-label">系统回答</div>'
                         '<div class="answer-block empty">（本次运行未返回答案）</div>')
        if not turn.get('has_run'):
            parts.append('<p class="no-data">该轮没有运行记录：批次执行时未运行该轮或执行中断。</p>')
        parts.append(_case_turn_meta(turn))
        blocks.append(f'<div class="turn-block">{"".join(parts)}</div>')
    return ('<section class="card case-answer-card">'
            '<h2>系统回答</h2>'
            '<div class="sub">首屏优先展示系统的真实回答；多轮用例按轮展示，并在每轮列出此前对话中系统的真实回答。'
            '回答、耗时与 tokens 均来自 runs.jsonl 与评分记录的原始数据。</div>'
            f'{"".join(blocks)}</section>')


def _case_sql_gold_html(target) -> str:
    gold = target.get('gold') or {}
    parts = [f'<div class="target-head"><span class="tag">SQL</span>'
             f'<span class="mono">{esc(target.get("target"))}</span></div>',
             f'<dl class="kv-line"><dt>判定口径</dt><dd>{esc(target.get("requirement") or "—")}</dd></dl>']
    if gold.get('text'):
        parts.append('<div class="block-label">标准结果</div>'
                     f'<pre class="code-block">{esc(gold.get("text"))}</pre>')
    if gold.get('reference_sql'):
        parts.append('<details class="datatable"><summary>查看参考 SQL</summary>'
                     f'<pre class="code-block">{esc(gold.get("reference_sql"))}</pre></details>')
    return f'<div class="target-block">{"".join(parts)}</div>'


def _case_rag_gold_html(target) -> str:
    gold = target.get('gold') or {}
    hit_map = {}
    for group in target.get('groups') or []:
        if isinstance(group, dict):
            hit_map[str(group.get('point'))] = group
    parts = [f'<div class="target-head"><span class="tag">RAG</span>'
             f'<span class="mono">{esc(target.get("target"))}</span></div>']
    if gold.get('retrieval_question'):
        parts.append(f'<dl class="kv-line"><dt>检索问题</dt><dd>{esc(gold.get("retrieval_question"))}</dd></dl>')
    answer_points = gold.get('answer_points') or []
    if answer_points:
        parts.append('<div class="block-label">标准答案与答案要点</div>'
                     '<ul class="point-list">'
                     + ''.join(f'<li>{esc(point)}</li>' for point in answer_points) + '</ul>')
    forbidden = gold.get('forbidden') or []
    if forbidden:
        parts.append('<div class="block-label">禁止断言</div>'
                     '<ul class="point-list">'
                     + ''.join(f'<li>{esc(item)}</li>' for item in forbidden) + '</ul>')
    groups = [group for group in gold.get('groups') or [] if isinstance(group, dict)]
    if groups:
        items = []
        for group in groups:
            hit = hit_map.get(str(group.get('point'))) or {}
            if group.get('point') in hit_map:
                hit_ok = bool(hit.get('hit'))
                status = _case_mark(hit_ok, '命中' if hit_ok else '未命中')
            else:
                status = '<span class="muted">未评分</span>'
            any_of = '、'.join(str(item.get('chunk')) for item in group.get('any_of') or []
                               if isinstance(item, dict) and item.get('chunk'))
            suffix = f'<span class="muted">（任一块：{esc(any_of)}）</span>' if any_of else ''
            items.append(f'<li>{status} {esc(group.get("point"))}{suffix}</li>')
        parts.append('<div class="block-label">必要证据组</div>'
                     f'<ul class="flat-list">{"".join(items)}</ul>')
    evidence_texts = [item for item in gold.get('evidence_texts') or [] if isinstance(item, dict)]
    if evidence_texts:
        chunks = []
        for item in evidence_texts:
            chunks.append(f'<div class="evidence-head mono">[{esc(item.get("chunk"))}]</div>'
                          f'<div class="evidence-text">{esc(item.get("text"))}</div>')
        parts.append('<details class="datatable">'
                     f'<summary>查看金标原文（{esc(len(evidence_texts))} 段）</summary>'
                     f'{"".join(chunks)}</details>')
    return f'<div class="target-block">{"".join(parts)}</div>'


def _case_gold_section(detail) -> str:
    """标准答案与答案要点：逐轮给出金标路由、SQL 标准结果 / 参考 SQL、RAG 答案要点与必要证据组。"""
    turns = detail.get('turns') or []
    multi_repeat = len((detail.get('batch') or {}).get('available_repeats') or []) > 1
    has_gold = bool((detail.get('dataset') or {}).get('has_gold'))
    blocks = []
    for turn in turns:
        parts = [_case_turn_head(turn, show_repeat=multi_repeat)]
        route = turn.get('route') or {}
        parts.append('<dl class="kv-line"><dt>金标路由路径</dt><dd>'
                     f'{esc(route.get("expected_label") or "—")}'
                     f'（金标能力：{esc(_case_capabilities_text(route.get("expected_capabilities")))}）</dd></dl>')
        targets = turn.get('targets') or []
        if not targets:
            parts.append('<p class="no-data">该轮没有 SQL / RAG 评分目标（例如澄清或范围外请求）。</p>')
        for target in targets:
            if target.get('gold') is None:
                parts.append(f'<div class="target-block"><div class="target-head">'
                             f'<span class="tag">{esc("SQL" if target.get("kind") == "sql" else "RAG")}</span>'
                             f'<span class="mono">{esc(target.get("target"))}</span></div>'
                             '<p class="no-data">当前冻结评测集中没有找到该目标的金标（批次可能使用历史冻结版本）。</p>'
                             '</div>')
            elif target.get('kind') == 'sql':
                parts.append(_case_sql_gold_html(target))
            else:
                parts.append(_case_rag_gold_html(target))
        blocks.append(f'<div class="turn-block">{"".join(parts)}</div>')
    note = ('' if has_gold else
            '<p class="no-data">当前冻结评测集中没有该用例的金标，以下只展示运行数据与评分记录。</p>')
    empty = '<p class="no-data">该用例没有可展示的金标。</p>'
    return ('<section class="card">'
            '<h2>标准答案与答案要点</h2>'
            '<div class="sub">来自批次执行时冻结的评测集金标：SQL 标准结果与参考 SQL、RAG 答案要点 / 禁止断言 / 必要证据组。'
            '“命中”按 scores.jsonl 的召回判定标注。</div>'
            f'{note}{"".join(blocks) or empty}</section>')


def _case_evidence_item_html(item) -> str:
    snippet = item.get('snippet') or ''
    head = (f'<div class="evidence-head"><span class="tag">[{esc(item.get("n"))}]</span> '
            f'<span class="mono">{esc(item.get("chunk_id") or "—")}</span> '
            f'《{esc(item.get("title") or "未命名")}》'
            f'{(" " + esc(item.get("doc_no"))) if item.get("doc_no") else ""}'
            f'{(" · " + esc(item.get("citation"))) if item.get("citation") else ""}</div>')
    scores = []
    if item.get('relevance') is not None:
        scores.append(f'相关度 {_text(item.get("relevance"), 3)}')
    if item.get('rerank_score') is not None:
        scores.append(f'重排 {_text(item.get("rerank_score"), 3)}')
    if scores:
        head += f'<div class="evidence-head muted">{" · ".join(esc(text) for text in scores)}</div>'
    if len(snippet) > 240:
        body = (f'<details><summary>展开证据原文（{esc(len(snippet))} 字）</summary>'
                f'<div class="evidence-text">{esc(snippet)}</div></details>')
    elif snippet:
        body = f'<div class="evidence-text">{esc(snippet)}</div>'
    else:
        body = '<div class="evidence-text muted">（该证据没有返回正文）</div>'
    return f'<div class="evidence-item">{head}{body}</div>'


def _case_evidence_section(detail) -> str:
    """送入答案生成的证据：逐轮列出 RAG 检索证据（长文可折叠），并给出检索元信息。"""
    turns = detail.get('turns') or []
    multi_repeat = len((detail.get('batch') or {}).get('available_repeats') or []) > 1
    blocks = []
    for turn in turns:
        parts = [_case_turn_head(turn, show_repeat=multi_repeat)]
        evidence = turn.get('evidence') or []
        search = turn.get('search') or {}
        meta_items = [f'<span>送入答案生成的证据 <b>{esc(len(evidence))}</b> 条（按证据块合并去重）</span>']
        if search:
            if search.get('tasks') is not None:
                meta_items.append(f'<span>检索任务 <b>{esc(search.get("tasks"))}</b> 个</span>')
            if search.get('evidence_count') is not None:
                meta_items.append(f'<span>检索证据数合计 <b>{esc(search.get("evidence_count"))}</b></span>')
            if search.get('retrieval_mode'):
                meta_items.append(f'<span>检索模式 <b>{esc(search.get("retrieval_mode"))}</b></span>')
            if search.get('latency_ms') is not None:
                meta_items.append(f'<span>检索耗时 <b>{esc(_text(search.get("latency_ms"), 0, "ms"))}</b></span>')
            rerank = search.get('rerank') or {}
            if rerank.get('enabled'):
                meta_items.append(f'<span>重排 <b>{esc(rerank.get("model") or "启用")}</b>'
                                  f'<span class="muted">（{esc(rerank.get("status") or "—")}'
                                  f'{("，返回 " + esc(rerank.get("returned"))) if rerank.get("returned") is not None else ""}）</span></span>')
        parts.append(f'<div class="turn-meta">{"".join(meta_items)}</div>')
        if evidence:
            parts.append(''.join(_case_evidence_item_html(item) for item in evidence))
        else:
            parts.append('<p class="no-data">该轮没有送入答案生成的证据（SQL 查询类运行不会送入法规证据；'
                         '或本次运行未返回证据）。</p>')
        blocks.append(f'<div class="turn-block">{"".join(parts)}</div>')
    empty = '<p class="no-data">该用例没有运行记录。</p>'
    return ('<section class="card">'
            '<h2>送入答案生成的证据</h2>'
            '<div class="sub">下游答案生成实际使用的法规证据（runs.jsonl 中 results[].observation.evidence），'
            '按证据块去重后展示；长文默认折叠。</div>'
            f'{"".join(blocks) or empty}</section>')


def _case_rows_table(rows) -> str:
    """系统实际查询结果行（只用于评分理由里的可折叠明细）。"""
    if not isinstance(rows, list) or not rows:
        return '<p class="no-data">（没有结果行）</p>'
    columns = []
    for row in rows:
        if isinstance(row, dict):
            for key in row:
                if key not in columns:
                    columns.append(key)
    if not columns:
        return '<p class="no-data">（没有可展示的结果列）</p>'
    head = ''.join(f'<th>{esc(column)}</th>' for column in columns)
    body = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        cells = ''.join(f'<td>{esc("NULL" if row.get(column) is None else row.get(column))}</td>'
                        for column in columns)
        body.append(f'<tr>{cells}</tr>')
    return ('<div class="table-scroll"><table class="data-table"><thead><tr>'
            f'{head}</tr></thead><tbody>{"".join(body)}</tbody></table></div>')


def _case_actual_sql_html(target) -> str:
    queries = [item for item in target.get('actual_sql') or [] if isinstance(item, dict)]
    actual_rows = target.get('actual_rows') or []
    if not queries and not actual_rows:
        return '<p class="no-data">系统没有执行业务数据查询。</p>'
    parts = ['<details class="datatable"><summary>查看系统实际查询与结果行</summary>']
    for index, query in enumerate(queries):
        params = query.get('params')
        if isinstance(params, list):
            params_text = '[' + ', '.join(str(item) for item in params) + ']'
        elif params is None:
            params_text = '[]'
        else:
            params_text = str(params)
        parts.append(f'<div class="block-label">系统查询 {index + 1}</div>'
                     f'<pre class="code-block">{esc(query.get("sql") or "—")}\n参数：{esc(params_text)}</pre>')
        rows = actual_rows[index] if index < len(actual_rows) else None
        parts.append(_case_rows_table(rows))
    parts.append('</details>')
    return ''.join(parts)


def _case_sql_score_html(target) -> str:
    correct = target.get('correct')
    verdict = _case_mark(correct, '正确' if correct else '错误') if correct is not None else '<span class="muted">未评分</span>'
    parts = [f'<div class="target-head"><span class="tag">SQL</span>'
             f'<span class="mono">{esc(target.get("target"))}</span>{verdict}</div>']
    reason = target.get('reason') or ('与参考结果一致' if correct else '—')
    parts.append('<dl class="kv-line">'
                 f'<dt>判定理由</dt><dd>{esc(reason)}</dd>'
                 f'<dt>中文节点</dt><dd>{esc(target.get("node_zh") or "—")}</dd>'
                 f'<dt>判定口径</dt><dd>{esc(target.get("requirement") or "—")}</dd>'
                 '</dl>')
    parts.append(_case_actual_sql_html(target))
    return f'<div class="target-block">{"".join(parts)}</div>'


_POINT_STATUS_CSS = {'覆盖': 'pc-覆盖', '缺失': 'pc-缺失', '错误': 'pc-错误'}


def _case_rag_score_html(target) -> str:
    score = target.get('final_score')
    parts = [f'<div class="target-head"><span class="tag">RAG</span>'
             f'<span class="mono">{esc(target.get("target"))}</span>{_case_score_chip(score)}</div>']
    score_notes = []
    if target.get('model_score') is not None:
        score_notes.append(f'模型分 {_text(target.get("model_score"), 0)}')
    if target.get('raw_score') is not None and target.get('raw_score') != target.get('model_score'):
        score_notes.append(f'原始分 {_text(target.get("raw_score"), 0)}')
    manual = target.get('manual') or target.get('manual_review')
    if isinstance(manual, dict):
        review_text = f'人工复核 {_text(manual.get("score"), 0)} 分'
        if manual.get('reviewer'):
            review_text += f'（{manual.get("reviewer")}）'
        if manual.get('note'):
            review_text += f'：{manual.get("note")}'
        score_notes.append(review_text)
    recall = target.get('recall_at_5')
    groups = [group for group in target.get('groups') or [] if isinstance(group, dict)]
    hit_count = sum(1 for group in groups if group.get('hit'))
    recall_text = ('—' if recall is None else
                   f'{_text(recall, 2)}（必要证据组命中 {hit_count} / {len(groups)}）')
    flags = []
    judge_flags = target.get('judge_flags') or {}
    if judge_flags.get('major_fact_error'):
        flags.append('重大事实错误')
    if judge_flags.get('fabricated_or_core_wrong'):
        flags.append('编造或核心错误')
    if judge_flags.get('refused_answerable'):
        flags.append('可回答却拒答')
    if target.get('illegal_citations'):
        flags.append('引用违规')
    parts.append('<dl class="kv-line">'
                 f'<dt>满意度</dt><dd>{_case_score_chip(score)}'
                 f'{(" · " + esc("；".join(score_notes))) if score_notes else ""}</dd>'
                 f'<dt>Recall@5</dt><dd>{esc(recall_text)}</dd>'
                 f'<dt>中文节点</dt><dd>{esc(target.get("node_zh") or "—")}</dd>'
                 f'<dt>评分模型</dt><dd>{esc(target.get("judge_model") or "未调用")}</dd>'
                 f'<dt>评定理由</dt><dd>{esc(target.get("judge_reason") or target.get("judge_error") or "—")}</dd>'
                 f'<dt>评分标志</dt><dd>{esc("、".join(flags) if flags else "无")}</dd>'
                 '</dl>')
    point_checks = [item for item in target.get('point_checks') or [] if isinstance(item, dict)]
    if point_checks:
        rows = []
        for item in point_checks:
            status = str(item.get('status') or '')
            css = _POINT_STATUS_CSS.get(status, 'pc-待评')
            rows.append('<div class="point-check">'
                        f'<div class="pc-status {esc(css)}">{esc(status or "—")}</div>'
                        f'<div><div>{esc(item.get("point") or "—")}</div>'
                        f'<div class="pc-basis">{esc(item.get("basis") or "")}</div></div></div>')
        parts.append(f'<div class="block-label">要点检查（{esc(len(point_checks))} 项）</div>'
                     + ''.join(rows))
    problems = [item for item in target.get('problems') or [] if isinstance(item, dict)]
    if problems:
        rows = []
        for item in problems:
            rows.append('<div class="problem-item">'
                        f'<div class="problem-quote">摘录：{esc(item.get("quote") or "—")}</div>'
                        f'<div class="problem-issue">问题：{esc(item.get("issue") or "—")}</div></div>')
        parts.append(f'<div class="block-label">问题摘录（{esc(len(problems))} 处）</div>'
                     + ''.join(rows))
    return f'<div class="target-block">{"".join(parts)}</div>'


def _case_failure_html(failure) -> str:
    metric = failure.get('metric') or ''
    short = failure.get('metric_short') or _FAILURE_SHORT.get(metric, metric)
    target = failure.get('target')
    head = f'<div class="failure-metric">{esc(short)} · {esc(metric or "—")}'
    if target:
        head += f' · 目标 <span class="mono">{esc(target)}</span>'
    head += '</div>'
    details = (f'<div class="failure-detail"><b>中文节点：</b>{esc(failure.get("node_zh") or "—")}<br>'
               f'<b>期望：</b>{esc(failure.get("expected") or "—")}<br>'
               f'<b>实际：</b>{esc(failure.get("actual") or "—")}</div>')
    return f'<div class="failure-item">{head}{details}</div>'


def _case_scoring_section(detail) -> str:
    """评分理由：路由判定、逐目标模型分与中文节点、要点检查、问题摘录、批次失败记录。"""
    turns = detail.get('turns') or []
    batch = detail.get('batch') or {}
    case = detail.get('case') or {}
    review = detail.get('review') or {}
    multi_repeat = len(batch.get('available_repeats') or []) > 1
    blocks = []
    for turn in turns:
        parts = [_case_turn_head(turn, show_repeat=multi_repeat)]
        route = turn.get('route') or {}
        route_ok = route.get('correct')
        route_verdict = (_case_mark(route_ok, '正确' if route_ok else '错误')
                         if route_ok is not None else _case_mark(None, '未评分'))
        route_failure = next((item for item in turn.get('failures') or []
                              if item.get('metric') == '路由准确率'), None)
        node_text = (route_failure.get('node_zh') if route_failure else None) or '—'
        parts.append('<dl class="kv-line">'
                     f'<dt>路由判定</dt><dd>{route_verdict} · 金标路径 '
                     f'{esc(route.get("expected_label") or "—")}'
                     f'（能力：{esc(_case_capabilities_text(route.get("expected_capabilities")))}）'
                     f' → 实际路径 {esc(route.get("actual_label") or "—")}'
                     f'（实际工具：{esc(_case_capabilities_text(route.get("actual_capabilities")))}）</dd>'
                     f'<dt>路由中文节点</dt><dd>{esc(node_text)}</dd>'
                     '</dl>')
        targets = turn.get('targets') or []
        if not targets:
            parts.append('<p class="no-data">该轮没有 SQL / RAG 评分目标。</p>')
        for target in targets:
            if target.get('kind') == 'sql':
                parts.append(_case_sql_score_html(target))
            else:
                parts.append(_case_rag_score_html(target))
        failures = turn.get('failures') or []
        if failures:
            parts.append(f'<div class="block-label">批次失败记录（{esc(len(failures))} 条，含中文节点）</div>'
                         + ''.join(_case_failure_html(failure) for failure in failures))
        else:
            parts.append('<p class="no-data">该轮没有批次失败记录。</p>')
        blocks.append(f'<div class="turn-block">{"".join(parts)}</div>')
    report_note = ('' if batch.get('report_available') else
                   '<p class="no-data">该批次还没有评分报告（report.json 不存在），以下只有评分明细中已写入的判定。</p>')
    sample_note = ''
    if review:
        if review.get('sampled'):
            sample_note = (f"人工抽查：本用例命中批次随机样本 {esc(len(review.get('sample_hits') or []))} 项；"
                           f"批次已复核 {esc((review.get('progress') or {}).get('reviewed'))} / "
                           f"{esc((review.get('progress') or {}).get('total'))} 项。")
        else:
            sample_note = ('人工抽查：本用例未命中批次抽查样本；批次已复核 '
                           f"{esc((review.get('progress') or {}).get('reviewed'))} / "
                           f"{esc((review.get('progress') or {}).get('total'))} 项。")
        manual = review.get('manual') or []
        if manual:
            sample_note += f" 本用例人工复核记录 {esc(len(manual))} 条。"
    status_text = '失败' if case.get('failed') else '无失败'
    empty = '<p class="no-data">该用例没有可展示的评分理由。</p>'
    return ('<section class="card">'
            '<h2>评分理由</h2>'
            f'<div class="sub">用例在内批次的判定：{esc(status_text)}（'
            f'{"、".join(esc(_FAILURE_SHORT.get(metric, metric)) for metric in case.get("failed_metrics") or []) or "无失败指标"}）。'
            '路由与逐目标判定来自 scores.jsonl，模型分 / 要点检查 / 问题摘录来自 judgments.jsonl，'
            f'中文节点与失败记录来自 report.json。{sample_note}</div>'
            f'{report_note}{"".join(blocks) or empty}</section>')


def _case_targets_table(detail) -> str:
    """逐目标结果表：路由 + 每个 SQL / RAG 目标的判定、得分、召回与中文节点。"""
    turns = detail.get('turns') or []
    rows = []
    for turn in turns:
        turn_no = esc(turn.get('turn'))
        route = turn.get('route') or {}
        route_ok = route.get('correct')
        route_failure = next((item for item in turn.get('failures') or []
                              if item.get('metric') == '路由准确率'), None)
        rows.append('<tr>'
                    f'<td class="num">{turn_no}</td>'
                    '<td class="nowrap">路径</td>'
                    '<td class="nowrap">路径</td>'
                    f'<td>{_case_mark(route_ok, "正确" if route_ok else ("错误" if route_ok is not None else "未评分"))}</td>'
                    '<td class="num muted">—</td>'
                    '<td class="num muted">—</td>'
                    f'<td class="nowrap">{esc((route_failure or {}).get("node_zh") or "—")}</td>'
                    f'<td class="q" title="{esc((route.get("expected_label") or "") + " → " + (route.get("actual_label") or ""))}">'
                    f'<span>{esc(_case_short((route.get("expected_label") or "—") + " → " + (route.get("actual_label") or "—"), 70))}</span></td>'
                    '</tr>')
        for target in turn.get('targets') or []:
            kind = 'SQL' if target.get('kind') == 'sql' else 'RAG'
            if target.get('kind') == 'sql':
                correct = target.get('correct')
                verdict = _case_mark(correct, '正确' if correct else ('错误' if correct is not None else '未评分'))
                score_text = '<span class="muted">—</span>'
                recall_text = '<span class="muted">—</span>'
                note = target.get('reason') or (('与参考结果一致' if correct else '—'))
            else:
                score = target.get('final_score')
                if score is None:
                    verdict = _case_mark(None, '待评分')
                else:
                    verdict = _case_mark(score > 2, '满意' if score > 2 else '不满意')
                score_text = _case_score_chip(score)
                recall = target.get('recall_at_5')
                recall_text = ('<span class="muted">—</span>' if recall is None else esc(_text(recall, 2)))
                note = target.get('judge_reason') or target.get('judge_error') or '—'
            rows.append('<tr>'
                        f'<td class="num">{turn_no}</td>'
                        f'<td class="mono nowrap">{esc(target.get("target"))}</td>'
                        f'<td class="nowrap">{esc(kind)}</td>'
                        f'<td>{verdict}</td>'
                        f'<td class="num">{score_text}</td>'
                        f'<td class="num">{recall_text}</td>'
                        f'<td class="nowrap">{esc(target.get("node_zh") or "—")}</td>'
                        f'<td class="q" title="{esc(note)}"><span>{esc(_case_short(note, 90))}</span></td>'
                        '</tr>')
    if not rows:
        rows = ['<tr><td colspan="8" class="empty">该用例没有可展示的逐目标结果。</td></tr>']
    return ('<section class="card">'
            '<h2>逐目标结果</h2>'
            '<div class="sub">路由判定按“轮”计，SQL / RAG 按“目标”计；满意度 &gt; 2 分为通过（与批次报告口径一致）。</div>'
            '<div class="table-scroll"><table class="data-table case-table"><thead><tr>'
            '<th class="num">轮</th><th>目标</th><th>类型</th><th>判定</th>'
            '<th class="num">得分</th><th class="num">Recall@5</th><th>中文节点</th><th>说明</th>'
            f'</tr></thead><tbody>{"".join(rows)}</tbody></table></div></section>')


def _trace_offset(t_ms) -> str:
    """相对时间偏移（事件 t_ms，毫秒）。"""
    if isinstance(t_ms, bool) or not isinstance(t_ms, (int, float)):
        return '—'
    return f'+{int(t_ms)} ms'


def _trace_duration(ms) -> str:
    """耗时文本（毫秒转秒，保留两位小数）。"""
    if isinstance(ms, bool) or not isinstance(ms, (int, float)):
        return '—'
    if abs(ms) >= 1000:
        return f'{ms / 1000:.2f} s'
    return f'{int(ms)} ms'


def _trace_field_html(item) -> str:
    """单个输入 / 输出字段：中文名 + 摘要值；超长值可展开全文。"""
    item = item or {}
    value_html = esc(item.get('display'))
    if item.get('truncated'):
        note = '（字段过长，最多显示 4000 字）' if item.get('full_truncated') else ''
        value_html += (f'<details class="trace-full"><summary>展开全文{esc(note)}</summary>'
                       f'<pre class="code-block">{esc(item.get("full"))}</pre></details>')
    return ('<div class="trace-kv-row">'
            f'<div class="trace-kv-key">{esc(item.get("label") or item.get("field"))}</div>'
            f'<div class="trace-kv-val">{value_html}</div></div>')


def _trace_io_column(title, items, missing_text) -> str:
    """展开态的输入 / 输出列：有字段时逐项展示，没有字段时明确标注。"""
    if not items:
        return (f'<div class="trace-col"><div class="block-label">{esc(title)}</div>'
                f'<p class="trace-missing">{esc(missing_text)}</p></div>')
    rows = ''.join(_trace_field_html(item) for item in items)
    return (f'<div class="trace-col"><div class="block-label">{esc(title)}（{esc(len(items))} 项）</div>'
            f'<div class="trace-kv">{rows}</div></div>')


def _trace_step_html(step) -> str:
    """单个步骤：默认摘要（序号 / 中文节点 / 事件名 / 时间偏移 / 耗时 / 输入输出摘要），可展开。"""
    step = step or {}
    is_error = bool(step.get('is_error'))
    badge = '<span class="trace-badge">出错</span>' if is_error else ''
    input_missing = ' is-missing' if not step.get('has_input') else ''
    output_missing = ' is-missing' if not step.get('has_output') else ''
    summary = (
        '<summary class="trace-summary">'
        '<span class="trace-line1">'
        f'<span class="trace-seq mono">#{esc(step.get("step"))}</span>'
        f'<span class="trace-node">{esc(step.get("node_zh") or step.get("event"))}</span>'
        f'<span class="trace-event mono">{esc(step.get("event"))}</span>'
        f'<span class="trace-time mono" title="相对时间偏移（事件 t_ms）">'
        f'{esc(_trace_offset(step.get("t_ms")))}</span>'
        f'<span class="trace-dur" title="事件记录的耗时 latency_ms">'
        f'耗时 {esc(_trace_duration(step.get("latency_ms")))}</span>'
        f'{badge}'
        '<span class="trace-toggle" aria-hidden="true"></span>'
        '</span>'
        f'<span class="trace-io-line"><span class="trace-io-tag">输入</span>'
        f'<span class="trace-io-text{input_missing}">{esc(step.get("input_summary"))}</span></span>'
        f'<span class="trace-io-line"><span class="trace-io-tag">输出</span>'
        f'<span class="trace-io-text{output_missing}">{esc(step.get("output_summary"))}</span></span>'
        '</summary>'
    )
    meta = [f'展示序号 {esc(step.get("step"))}',
            f'事件 seq {esc(step.get("seq"))}',
            f'事件 {esc(step.get("event"))}']
    if step.get('phase'):
        meta.append(f'阶段 {esc(step.get("phase"))}')
    if step.get('latency_ms') is not None:
        meta.append(f'耗时 {esc(_trace_duration(step.get("latency_ms")))}')
    error_html = ''
    if step.get('error'):
        error_html = (f'<div class="trace-error" role="alert"><b>错误：</b>'
                      f'{esc(step.get("error"))}</div>')
    note_html = ''
    if step.get('note'):
        note_html = f'<p class="trace-missing">{esc(step.get("note"))}</p>'
    raw_text = str(step.get('raw_json') or '{}')
    if len(raw_text) > 4000:
        raw_text = raw_text[:4000] + '\n…（原始字段 JSON 过长，页面仅显示前 4000 字；完整值见轨迹 API）'
    body = (
        '<div class="trace-body">'
        f'{error_html}{note_html}'
        f'<div class="trace-meta">{" · ".join(meta)}</div>'
        '<div class="trace-cols">'
        f'{_trace_io_column("输入", step.get("input") or [], "该步未记录输入（runs.jsonl 中该事件没有可展示的输入字段）")}'
        f'{_trace_io_column("输出", step.get("output") or [], "该步未记录输出（runs.jsonl 中该事件没有可展示的输出字段）")}'
        '</div>'
        '<details class="trace-raw">'
        '<summary>原始字段 JSON（白名单字段，已过滤 Key / 口令 / 认证头 / 调用方身份）</summary>'
        f'<pre class="code-block">{esc(raw_text)}</pre></details>'
        '</div>'
    )
    css = 'trace-step error' if is_error else 'trace-step'
    return f'<li class="trace-item"><details class="{css}">{summary}{body}</details></li>'


def _trace_panel_html(turn_no, data, is_first) -> str:
    """一轮轨迹：轮次统计 + 步骤时间轴；该轮没有轨迹时明确标注。"""
    data = data or {}
    steps = data.get('steps') or []
    if not steps:
        body = ('<div class="trace-empty">该轮无运行轨迹记录'
                '（runs.jsonl 中该轮没有运行记录，或 response.trace 为空）。</div>')
    else:
        head_items = [
            f'事件 <b>{esc(len(steps))}</b>',
            f'出错 <b class="{"fail" if data.get("error_count") else ""}">'
            f'{esc(data.get("error_count") or 0)}</b>',
            f'轨迹跨度 <b>{esc(_trace_duration(data.get("duration_ms")))}</b>',
        ]
        if data.get('latency_s') is not None:
            head_items.append(f'应用耗时 <b>{esc(_text(data.get("latency_s"), 2, " s"))}</b>')
        if data.get('trace_id'):
            head_items.append(f'Trace 编号 <b class="mono">{esc(data.get("trace_id"))}</b>')
        body = (f'<div class="trace-panel-head">{" · ".join(head_items)}</div>'
                f'<ol class="trace-steps">'
                f'{"".join(_trace_step_html(step) for step in steps)}</ol>')
    hidden = '' if is_first else ' hidden'
    return (f'<div class="trace-panel" data-trace-panel="{esc(turn_no)}"'
            f' role="tabpanel"{hidden}>{body}</div>')


def _case_trace_section(detail, *, nonce) -> str:
    """运行轨迹卡片（DSB-06）：统计、展开全部 / 折叠全部、按轮切换、每步输入输出与原始字段。"""
    detail = detail or {}
    batch = detail.get('batch') or {}
    case = detail.get('case') or {}
    trace = detail.get('trace') or {}
    name = str(batch.get('name') or '')
    case_id = str(case.get('id') or '')
    repeat = batch.get('repeat') or 1
    sub_html = (
        '<div class="sub">来自 runs.jsonl 的 response.trace：按步骤展示每次运行的时间轴与每步的输入 / 输出'
        '（任务问题、槽位参数、子问题、上下文；决策与理由、执行结果摘要、模型与 tokens、错误）。'
        '默认单行摘要，点击某一步或「展开全部」查看结构化字段与白名单原始 JSON；'
        '某步没有记录输入 / 输出或整轮没有轨迹时明确标注。展示前已过滤 Key、口令、认证头与调用方身份字段。</div>')
    head = '<h2>运行轨迹</h2>'
    if trace.get('error'):
        return ('<section class="card trace-card" id="case-trace">'
                f'{head}{sub_html}'
                f'<div class="trace-empty">该用例暂时无法读取运行轨迹：{esc(trace.get("error"))}</div>'
                '</section>')
    trace_turns = trace.get('turns') or []
    by_turn = {}
    for item in trace_turns:
        turn_no = item.get('turn')
        if isinstance(turn_no, int):
            by_turn[turn_no] = item
    numbers = []
    for item in detail.get('turns') or []:
        turn_no = item.get('turn')
        if isinstance(turn_no, int) and turn_no not in numbers:
            numbers.append(turn_no)
    for turn_no in sorted(by_turn):
        if turn_no not in numbers:
            numbers.append(turn_no)
    if not numbers:
        return ('<section class="card trace-card" id="case-trace">'
                f'{head}{sub_html}'
                '<div class="trace-empty">该轮无运行轨迹记录（该用例在批次中没有任何运行记录）。</div>'
                '</section>')

    total_events = sum(len((by_turn.get(turn_no) or {}).get('steps') or []) for turn_no in numbers)
    total_errors = sum((by_turn.get(turn_no) or {}).get('error_count') or 0 for turn_no in numbers)
    durations = [(by_turn.get(turn_no) or {}).get('duration_ms') for turn_no in numbers]
    durations = [value for value in durations if isinstance(value, (int, float)) and not isinstance(value, bool)]
    total_duration = sum(durations) if durations else None
    duration_title = ('各轮最后一个事件的相对时间之和（轨迹跨度，不是应用时延）'
                      if len(numbers) > 1 else '最后一个事件的相对时间（轨迹跨度，不是应用时延）')
    trace_href = (f'/api/batches/{quote(name, safe="")}/cases/{quote(case_id, safe="")}'
                  f'/trace?repeat={quote(str(repeat), safe="")}&turn={quote(str(numbers[0]), safe="")}')
    toolbar = (
        '<div class="trace-toolbar">'
        '<div class="trace-stats">'
        f'<span>事件数 <b>{esc(total_events)}</b></span>'
        f'<span>出错步数 <b class="{"fail" if total_errors else ""}">{esc(total_errors)}</b></span>'
        f'<span title="{esc(duration_title)}">总耗时 <b>{esc(_trace_duration(total_duration))}</b></span>'
        f'<span>轮次 <b>{esc(len(numbers))}</b></span>'
        '</div>'
        '<div class="btn-row">'
        '<button type="button" class="btn small" data-trace-expand>展开全部</button>'
        '<button type="button" class="btn small" data-trace-collapse>折叠全部</button>'
        f'<a class="btn small" href="{esc(trace_href)}">轨迹 JSON</a>'
        '</div>'
        '</div>'
    )
    tabs_html = ''
    if len(numbers) > 1:
        buttons = []
        for index, turn_no in enumerate(numbers):
            active = ' active' if index == 0 else ''
            errors = (by_turn.get(turn_no) or {}).get('error_count') or 0
            suffix = f'（出错 {errors}）' if errors else ''
            buttons.append(
                f'<button type="button" class="trace-tab{active}" role="tab"'
                f' data-trace-tab="{esc(turn_no)}" aria-selected="{"true" if index == 0 else "false"}">'
                f'第 {esc(turn_no)} 轮{suffix}</button>')
        tabs_html = ('<div class="trace-tabs" role="tablist" aria-label="运行轨迹轮次">'
                     f'{"".join(buttons)}</div>')
    panels = ''.join(
        _trace_panel_html(turn_no, by_turn.get(turn_no) or {'turn': turn_no, 'steps': []}, index == 0)
        for index, turn_no in enumerate(numbers))
    note = ('<p class="trace-note">步序号为展示顺序；事件自带的 seq 可能不连续，展开后可看到原始 seq 与阶段。'
            '轨迹只读取 runs.jsonl，不修改任何批次文件。</p>')
    return ('<section class="card trace-card" id="case-trace">'
            f'{head}{sub_html}'
            f'{toolbar}{tabs_html}'
            f'<div class="trace-panels">{panels}</div>'
            f'{note}'
            f'<script nonce="{esc(nonce)}">{_CASE_TRACE_JS}</script>'
            '</section>')


def render_case_detail(detail, *, nonce, status=None):
    """用例详情页（DSB-05 / DSB-06）：系统回答置顶，其后金标、证据、评分理由、逐目标结果与运行轨迹。"""
    detail = detail or {}
    batch = detail.get('batch') or {}
    case = detail.get('case') or {}
    name = str(batch.get('name') or '')
    case_id = str(case.get('id') or '')
    version = batch.get('dataset_version') or ''
    back_href = '/results' if not version else f'/results?version={quote(str(version), safe="")}'
    quoted_batch = quote(name, safe='')
    quoted_case = quote(case_id, safe='')
    repeat = batch.get('repeat') or 1
    batch_href = f'/batches/{quoted_batch}/dashboard'
    case_api_href = f'/api/batches/{quoted_batch}/cases/{quoted_case}?repeat={quote(str(repeat), safe="")}'
    review = detail.get('review') or {}
    failed_metrics = case.get('failed_metrics') or []
    failed_text = '、'.join(_FAILURE_SHORT.get(metric, metric) for metric in failed_metrics) or '无'
    meta_items = [
        f'<span>类型 <b>{esc(case.get("category") or "—")}</b></span>',
        f'<span>子类 <b>{esc(case.get("subcategory") or "—")}</b></span>',
        f'<span>会话 <b>{esc("多轮" if case.get("session") == "multi" else "单轮")}</b></span>',
        f'<span>轮数 <b>{esc(case.get("turn_count") or 0)}</b></span>',
        f'<span>重复 <b>{esc(repeat)} / {esc(len(batch.get("available_repeats") or [1]))}</b></span>',
        f'<span>批次 <b class="mono">{esc(name)}</b> {_source_badge(batch)}</span>',
        f'<span>评测集 <b>{esc(version or "—")}</b></span>',
        f'<span>业务基准日 <b>{esc(batch.get("business_date") or "—")}</b></span>',
        f'<span>评分时间 <b>{esc(_full_time(batch.get("scored_at")) or "—")}</b></span>',
        f'<span>失败指标 <b>{esc(failed_text)}</b></span>',
        f'<span>人工抽查 <b>{esc("命中随机样本" if review.get("sampled") else "未命中")}</b></span>',
    ]
    environment = batch.get('environment')
    if environment:
        meta_items.append(f'<span>被测环境 <b class="mono">{esc(environment)}</b></span>')
    repeat_tabs = ''
    repeats = batch.get('available_repeats') or []
    if len(repeats) > 1:
        links = []
        for item in repeats:
            href = f'/batches/{quoted_batch}/cases/{quoted_case}?repeat={quote(str(item), safe="")}'
            cls = ' active' if item == repeat else ''
            links.append(f'<a class="{cls.strip()}" href="{esc(href)}">第 {esc(item)} 次重复</a>')
        repeat_tabs = f'<div class="version-tabs" aria-label="重复次数">{"".join(links)}</div>'
    content = (
        '<nav class="breadcrumb" aria-label="面包屑">'
        f'<a href="{esc(back_href)}">结果首页</a><span class="muted">/</span>'
        f'<a href="{esc(batch_href)}">批次看板 · {esc(name)}</a><span class="muted">/</span>'
        f'<span>用例 · {esc(case_id)}</span></nav>'
        '<div class="page-head">'
        '<div>'
        '<div class="link-row">'
        f'<h2 class="page-title">用例详情 · <span class="mono">{esc(case_id)}</span></h2>'
        f'{_case_status_chip(case.get("status"), case.get("status_label"))}'
        '</div>'
        f'<div class="meta-line">{_join_fragments(meta_items[:6])}</div>'
        f'<div class="meta-line">{_join_fragments(meta_items[6:])}</div>'
        '</div>'
        '<div class="btn-row">'
        f'<a class="btn" href="{esc(batch_href)}">← 返回批次看板</a>'
        f'<a class="btn" href="{esc(case_api_href)}">用例 JSON</a>'
        f'<a class="btn" href="/api/batches/{quoted_batch}/report">报告 JSON</a>'
        '</div>'
        '</div>'
        f'{repeat_tabs}'
        f'{_case_answer_section(detail)}'
        f'{_case_gold_section(detail)}'
        f'{_case_evidence_section(detail)}'
        f'{_case_scoring_section(detail)}'
        f'{_case_targets_table(detail)}'
        f'{_case_trace_section(detail, nonce=nonce)}'
        '<p class="data-note">本页只读：系统回答与证据来自 evals/runs/&lt;批次&gt;/runs.jsonl，'
        '评分来自 scores.jsonl / judgments.jsonl / report.json / manual_reviews.jsonl，'
        '金标来自批次执行时冻结的评测集；不修改任何批次文件。</p>'
    )
    title = f'用例详情 · {case_id} · 批次 {name}'
    return render_page(title, 'results', content, nonce=nonce, status=status)


# ------------------------------------------------------------------ reviews
def _review_sample_badge(item) -> str:
    sample_type = item.get('sample_type')
    if sample_type == 'random':
        return '<span class="badge info">随机样本</span>'
    if sample_type == 'targeted':
        return '<span class="badge warn">定向样本</span>'
    return '<span class="badge">未抽样</span>'


def _review_score_chip(score, *, reviewed=False) -> str:
    """复核页面的分数徽标：与报告口径一致（> 2 分通过），人工复核过的目标另标「人工」。"""
    chip = _case_score_chip(score)
    if not reviewed:
        return chip
    return f'{chip} <span class="badge info">人工</span>'


def _review_progress_card(data, *, compact=False) -> str:
    progress = data.get('progress') or {}
    batch = data.get('batch') or {}
    sampling = batch.get('sampling') or {}
    satisfaction = batch.get('satisfaction') or {}

    def entry(label, key):
        item = progress.get(key) or {}
        reviewed = item.get('reviewed') or 0
        total = item.get('total') or 0
        percent = item.get('percent') or 0
        if item.get('complete'):
            state = '已全部复核'
        elif total:
            state = f'待复核 {max(0, total - reviewed)} 项'
        else:
            state = '没有样本'
        return ('<div class="review-progress-card">'
                f'<div class="progress-line"><span>{esc(label)}</span>'
                f'<span class="muted">{esc(reviewed)} / {esc(total)}（{esc(_fmt_num(percent))}%）</span></div>'
                '<div class="progress-track">'
                f'<div class="progress-fill" data-percent="{esc(_fmt_num(percent))}"></div></div>'
                f'<div class="cell-sub">{esc(state)}</div></div>')

    grid = ''.join([entry('随机样本', 'random'), entry('定向样本', 'targeted'),
                    entry('全部 RAG 目标', 'all')])
    aside_meta = ''.join([
        f'<span>抽查设置 <b>随机 {esc(sampling.get("random"))} / 定向 {esc(sampling.get("targeted"))}</b></span>',
        f'<span>抽样种子 <b class="mono">{esc(sampling.get("seed"))}</b></span>',
        f'<span>人工纠正 <b>{esc(satisfaction.get("manual_corrections"))}</b> 项目标</span>',
        f'<span>满意度均值 <b>{esc(_text(satisfaction.get("mean_score"), 2))}</b>（5 分制）</span>',
        f'<span>评分模型 <b>{esc(satisfaction.get("judge_model") or "未调用")}</b></span>',
    ])
    meta = '' if compact else ('<h3 class="section-title">抽查与评分</h3>'
                               f'<div class="meta-line">{aside_meta}</div>')
    return ('<section class="card"><h2>复核进度</h2>'
            '<div class="sub">随机 / 定向样本按 review_sample.jsonl 计；「全部 RAG 目标」按 scores.jsonl 的 RAG 目标计。'
            '同一目标以最后一条复核结论为准。</div>'
            f'<div class="review-progress-grid{" compact" if compact else ""}">{grid}</div>'
            f'{meta}</section>')


def _review_tabs(data) -> str:
    name = str((data.get('batch') or {}).get('name') or '')
    quoted = quote(name, safe='')
    current = data.get('sample') or 'all'
    samples = data.get('samples') or {}
    progress = data.get('progress') or {}
    links = []
    for value, label, count in (
            ('all', '全部 RAG 目标', (progress.get('all') or {}).get('total')),
            ('random', '随机样本', samples.get('random')),
            ('targeted', '定向样本', samples.get('targeted'))):
        href = f'/batches/{quoted}/reviews' + ('' if value == 'all' else f'?sample={quote(value, safe="")}')
        css = ' class="active"' if value == current else ''
        links.append(f'<a href="{esc(href)}"{css}>{esc(label)}（{esc(count or 0)}）</a>')
    return f'<div class="review-tabs" aria-label="复核清单范围">{"".join(links)}</div>'


def _review_list_table(data) -> str:
    name = str((data.get('batch') or {}).get('name') or '')
    quoted = quote(name, safe='')
    sample = data.get('sample') or 'all'
    items = data.get('items') or []
    rows = []
    for item in items:
        key = str(item.get('target_key') or '')
        href = f'/batches/{quoted}/reviews/{quote(key, safe="")}'
        last = item.get('last_review') or {}
        if item.get('reviewed'):
            state = ('<span class="review-state"><span class="mark ok" aria-hidden="true">✓</span> '
                     f'已复核（{esc(item.get("review_count") or 0)} 次）</span>')
        else:
            state = ('<span class="review-state muted"><span class="mark todo" aria-hidden="true">○</span> '
                     '待复核</span>')
        if last:
            last_html = (f'{esc(last.get("reviewer") or "—")}'
                         f'<div class="cell-sub">{esc(_short_time(last.get("reviewed_at")) or "—")}</div>')
        else:
            last_html = '<span class="muted">—</span>'
        case_text = ('用例 ' + str(item.get('case_id') or '—')
                     + f' · 第 {item.get("turn")} 轮 · 重复 {item.get("repeat")}')
        question = str(item.get('question') or '')
        reason = item.get('why')
        reason_html = f'<div class="cell-sub">{esc(reason)}</div>' if reason else ''
        rows.append(
            '<tr>'
            f'<td>{_review_sample_badge(item)}{reason_html}</td>'
            f'<td><a class="mono" href="{esc(href)}">{esc(key)}</a>'
            f'<div class="cell-sub">{esc(case_text)}</div></td>'
            f'<td>{esc(item.get("category") or "—")}'
            f'<div class="cell-sub">{esc(item.get("subcategory") or "—")}</div></td>'
            f'<td class="q" title="{esc(question)}"><span>{esc(_case_short(question, 80))}</span></td>'
            f'<td class="num">{esc(_text(item.get("model_score"), 0))}</td>'
            f'<td class="num">{_review_score_chip(item.get("final_score"), reviewed=bool(item.get("reviewed")))}</td>'
            f'<td>{state}</td>'
            f'<td class="nowrap">{last_html}</td>'
            '</tr>')
    if not rows:
        messages = {
            'random': '该批次没有随机样本（review_sample.jsonl 中没有随机样本）。',
            'targeted': '该批次没有定向样本（抽查清单中没有低分或疑似引用错误的目标）。',
            'all': '该批次没有 RAG 目标（scores.jsonl 中没有 kind=rag 的评分行）。',
        }
        rows = [f'<tr><td colspan="8" class="empty">{esc(messages.get(sample, "没有可复核的目标。"))}</td></tr>']
    return ('<div class="table-scroll"><table class="data-table review-table"><thead><tr>'
            '<th>样本</th><th>目标 / 用例</th><th>类别</th><th>问题</th>'
            '<th class="num">模型分</th><th class="num">最终分</th><th>复核</th><th>最后复核</th>'
            f'</tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def render_reviews_list(data, *, nonce, status=None):
    """人工复核清单页（REV-01/REV-05）：随机 / 定向进度、可切换全部 RAG 目标、逐项摘要。"""
    data = data or {}
    batch = data.get('batch') or {}
    name = str(batch.get('name') or '')
    quoted = quote(name, safe='')
    version = batch.get('dataset_version') or ''
    back_href = '/results' if not version else f'/results?version={quote(str(version), safe="")}'
    dashboard_href = f'/batches/{quoted}/dashboard'
    api_href = f'/api/batches/{quoted}/reviews?sample={quote(data.get("sample") or "all", safe="")}'
    meta_items = [
        f'<span>批次 <b class="mono">{esc(name)}</b> {_source_badge(batch)}</span>',
        f'<span>模式 <b>{esc(batch.get("mode_label") or "—")}</b></span>',
        f'<span>评测集 <b>{esc(version or "—")}</b></span>',
        f'<span>业务基准日 <b>{esc(batch.get("business_date") or "—")}</b></span>',
        f'<span>评分时间 <b>{esc(_full_time(batch.get("scored_at")) or "—")}</b></span>',
        f'<span>复核记录文件 <b class="mono">{esc(data.get("manual_file") or "—")}</b></span>',
    ]
    content = (
        '<nav class="breadcrumb" aria-label="面包屑">'
        f'<a href="{esc(back_href)}">结果首页</a><span class="muted">/</span>'
        f'<a href="{esc(dashboard_href)}">批次看板 · {esc(name)}</a><span class="muted">/</span>'
        '<span>人工复核</span></nav>'
        '<div class="page-head">'
        '<div>'
        '<div class="link-row">'
        f'<h2 class="page-title">人工复核 · <span class="mono">{esc(name)}</span></h2>'
        '</div>'
        f'<div class="meta-line">{_join_fragments(meta_items[:4])}</div>'
        f'<div class="meta-line">{_join_fragments(meta_items[4:])}</div>'
        '</div>'
        '<div class="btn-row">'
        f'<a class="btn" href="{esc(dashboard_href)}">← 返回批次看板</a>'
        f'<a class="btn" href="{esc(api_href)}">清单 JSON</a>'
        '</div>'
        '</div>'
        f'{_review_progress_card(data)}'
        '<section class="card">'
        '<h2>复核清单</h2>'
        '<div class="sub">随机 / 定向样本来自 review_sample.jsonl；「全部 RAG 目标」还包含未抽样的目标，'
        '用于按需复核。点击目标进入详情；复核后自动重新评分（复用评分缓存，不新增评分模型调用）。</div>'
        f'{_review_tabs(data)}'
        f'{_review_list_table(data)}'
        '<p class="hint">复核结论写入 <span class="mono">'
        f'{esc(data.get("manual_file") or "evals/runs/<批次>/manual_reviews.jsonl")}'
        '</span>（追加一行，不覆盖历史）；重新评分后批次报告、看板与结果页的复核进度同步更新。</p>'
        '</section>'
        f'<script nonce="{esc(nonce)}">{_BATCH_PROGRESS_JS}</script>'
    )
    return render_page(f'人工复核 · {name}', 'results', content, nonce=nonce, status=status)


def _review_answer_card(detail) -> str:
    answer = detail.get('answer') or {}
    target = detail.get('target') or {}
    parts = [
        '<div class="turn-head"><h3>问题</h3>'
        f'<span class="muted">用例 {esc(target.get("case_id"))} · 第 {esc(target.get("turn"))} 轮 · '
        f'重复 {esc(target.get("repeat"))}</span></div>',
        f'<div class="case-question">{esc(answer.get("question") or "（未记录问题）")}</div>',
    ]
    history = answer.get('history') or []
    if history:
        items = []
        for item in history:
            text = item.get('answer')
            answer_html = (f'<div class="history-a">{esc(text)}</div>'
                           if isinstance(text, str) and text.strip()
                           else '<div class="history-a muted">（该轮未返回答案）</div>')
            items.append('<div class="history-item">'
                         f'<div class="history-q">第 {esc(item.get("turn"))} 轮 · 用户：'
                         f'{esc(item.get("question") or "（未记录问题）")}</div>{answer_html}</div>')
        parts.append('<div class="block-label">此前对话（前面轮次系统的真实回答）</div>'
                     f'<div class="history-box">{"".join(items)}</div>')
    answer_text = answer.get('answer')
    if isinstance(answer_text, str) and answer_text.strip():
        parts.append('<div class="block-label">系统回答</div>'
                     f'<div class="answer-block">{esc(answer_text)}</div>')
    else:
        parts.append('<div class="block-label">系统回答</div>'
                     '<div class="answer-block empty">（本次运行未返回答案）</div>')
    if not answer.get('has_run'):
        parts.append('<p class="no-data">该轮没有运行记录：批次执行时未运行该轮或执行中断。</p>')
    meta_items = [f'<span>状态 <b>{esc(answer.get("status_label") or "未执行")}</b></span>',
                  f'<span>耗时 <b>{esc(_text(answer.get("latency_s"), 2, "s"))}</b></span>']
    if answer.get('http_status') is not None:
        meta_items.append(f'<span>HTTP <b>{esc(answer.get("http_status"))}</b></span>')
    if answer.get('started_at'):
        meta_items.append(f'<span>开始时间 <b>{esc(_full_time(answer.get("started_at")))}</b></span>')
    if answer.get('run_id'):
        meta_items.append(f'<span>运行编号 <b class="mono">{esc(answer.get("run_id"))}</b></span>')
    if answer.get('trace_id'):
        meta_items.append(f'<span>Trace 编号 <b class="mono">{esc(answer.get("trace_id"))}</b></span>')
    parts.append(f'<div class="turn-meta">{_join_fragments(meta_items)}</div>')
    return ('<section class="card"><h2>问题与系统回答</h2>'
            '<div class="sub">来自 evals/runs/&lt;批次&gt;/runs.jsonl 的真实运行记录；多轮题列出此前各轮系统的真实回答。</div>'
            f'{"".join(parts)}</section>')


def _review_evidence_card(detail) -> str:
    evidence = detail.get('evidence') or []
    items = ''.join(_case_evidence_item_html(item) for item in evidence)
    body = items or ('<p class="no-data">该轮没有送入答案生成的证据（本次运行未返回证据，'
                     '或该次运行不是法规问答）。</p>')
    return ('<section class="card"><h2>送入答案生成的证据</h2>'
            '<div class="sub">下游答案生成实际使用的法规证据（runs.jsonl 中 results[].observation.evidence），'
            '按证据块去重后展示；长文默认折叠。</div>'
            f'<div class="turn-meta"><span>证据 <b>{esc(len(evidence))}</b> 条</span></div>'
            f'{body}</section>')


def _review_gold_card(detail) -> str:
    target = detail.get('target') or {}
    gold = detail.get('gold') or {}
    if not gold.get('available'):
        reason = gold.get('reason') or '当前冻结评测集中没有找到该目标的金标。'
        return ('<section class="card"><h2>标准答案与金标</h2>'
                f'<p class="no-data">{esc(reason)}</p></section>')
    groups = gold.get('groups') or []
    hit_map = {str(group.get('point')): group for group in target.get('groups') or []}
    group_items = []
    for group in groups:
        hit = hit_map.get(str(group.get('point'))) or {}
        if hit.get('hit') is True:
            status = _case_mark(True, '命中')
        elif hit.get('hit') is False:
            status = _case_mark(False, '未命中')
        else:
            status = '<span class="muted">未评分</span>'
        any_of = '、'.join(str(item.get('chunk')) for item in group.get('any_of') or []
                           if isinstance(item, dict) and item.get('chunk'))
        suffix = f'<span class="muted">（任一块：{esc(any_of)}）</span>' if any_of else ''
        hit_by = [str(item) for item in hit.get('hit_by') or [] if item]
        hit_by_html = (f'<div class="review-hit-by">命中证据：{esc("、".join(hit_by))}</div>'
                       if hit_by else '')
        group_items.append(f'<li>{status} {esc(group.get("point"))}{suffix}{hit_by_html}</li>')
    parts = []
    if gold.get('retrieval_question'):
        parts.append('<dl class="kv-line"><dt>检索问题</dt>'
                     f'<dd>{esc(gold.get("retrieval_question"))}</dd></dl>')
    answer_points = gold.get('answer_points') or []
    if answer_points:
        parts.append('<div class="block-label">答案要点</div><ul class="point-list">'
                     + ''.join(f'<li>{esc(point)}</li>' for point in answer_points) + '</ul>')
    forbidden = gold.get('forbidden') or []
    if forbidden:
        parts.append('<div class="block-label">禁止断言</div><ul class="point-list">'
                     + ''.join(f'<li>{esc(item)}</li>' for item in forbidden) + '</ul>')
    if group_items:
        parts.append(f'<div class="block-label">必要证据组命中（{esc(len(groups))} 组）</div>'
                     f'<ul class="flat-list">{"".join(group_items)}</ul>')
    evidence_texts = [item for item in gold.get('evidence_texts') or [] if isinstance(item, dict)]
    if evidence_texts:
        chunks = ''.join(
            f'<div class="evidence-head mono">[{esc(item.get("chunk"))}]</div>'
            f'<div class="evidence-text">{esc(item.get("text"))}</div>'
            for item in evidence_texts)
        parts.append('<details class="datatable">'
                     f'<summary>查看金标原文（{esc(len(evidence_texts))} 段）</summary>{chunks}</details>')
    return ('<section class="card"><h2>标准答案与金标</h2>'
            '<div class="sub">来自批次执行时冻结的评测集金标：答案要点、禁止断言、必要证据组与原文；'
            '「命中」按 scores.jsonl 的召回判定标注。</div>'
            f'{"".join(parts)}</section>')


def _review_score_card(detail) -> str:
    target = detail.get('target') or {}
    reviews = detail.get('reviews') or []
    last = reviews[-1] if reviews else None
    score_target = dict(target)
    score_target['manual'] = ({'score': last.get('score'), 'reviewer': last.get('reviewer'),
                               'note': last.get('note')} if last else None)
    score_html = _case_rag_score_html(score_target)
    final = target.get('final_score')
    effective = target.get('effective_score')
    parts = [score_html]
    if effective is not None and final is not None and effective != final:
        parts.append('<p class="no-data">人工复核已保存但重新评分尚未完成：'
                     f'当前 scores.jsonl 最终分 {esc(_text(final, 0))}，'
                     f'生效人工分 {esc(_text(effective, 0))}。任务完成后本页自动刷新。</p>')
    return ('<section class="card"><h2>模型分与评分理由</h2>'
            '<div class="sub">模型分与原始分来自 scores.jsonl / judgments.jsonl；'
            '要点检查（point_checks）与问题摘录（problems）为评分模型的原始输出。</div>'
            f'{"".join(parts)}</section>')


def _review_history_card(detail) -> str:
    reviews = detail.get('reviews') or []
    blocks = []
    for review in reversed(reviews):
        head = [_case_score_chip(review.get('score'))]
        if review.get('reviewer'):
            head.append(f'<b>{esc(review.get("reviewer"))}</b>')
        if review.get('reviewed_at'):
            head.append(f'<span class="muted">{esc(_full_time(review.get("reviewed_at")))}</span>')
        if review.get('effective'):
            head.append('<span class="badge info">当前生效</span>')
        blocks.append('<div class="review-history-item">'
                      f'<div class="review-history-head">{"".join(head)}</div>'
                      f'<div class="review-history-note">{esc(review.get("note") or "")}</div></div>')
    body = f'<div class="review-history">{"".join(blocks)}</div>' if blocks else (
        '<p class="review-empty">还没有人工复核记录；提交第一条后将显示在这里。</p>')
    return ('<section class="card"><h2>历史复核记录</h2>'
            f'<div class="sub">共 {esc(len(reviews))} 条，按提交时间倒序；同一目标以最后一条为生效结论'
            f'（{esc(detail.get("manual_file") or "manual_reviews.jsonl")}）。</div>'
            f'{body}</section>')


def _review_form_card(detail) -> str:
    target = detail.get('target') or {}
    batch = detail.get('batch') or {}
    job = detail.get('job') or {}
    name = str(batch.get('name') or '')
    key = str(target.get('target_key') or '')
    score_options = ''.join(
        f'<label class="score-option"><input type="radio" name="score" value="{score}">'
        f'<span>{score} 分</span></label>'
        for score in range(1, 6))
    return ('<section class="card">'
            '<h2>提交人工复核</h2>'
            '<div class="sub">分数 1–5 分（整数），理由与复核人姓名必填；保存后自动重新评分。</div>'
            f'<form id="review-form" class="review-form" data-batch="{esc(name)}" data-target="{esc(key)}"'
            f' data-job-id="{esc(job.get("id") or "")}" data-job-status="{esc(job.get("status") or "")}">'
            '<div class="review-field"><span class="review-field-label">评分（1–5 分，必填）</span>'
            '<div class="review-score-options" role="radiogroup" aria-label="评分">'
            f'{score_options}</div></div>'
            '<div class="review-field"><label for="review-note">复核理由（必填，≤500 字）</label>'
            '<textarea id="review-note" name="note" maxlength="500" rows="4" '
            'placeholder="写明判定依据、扣分点或纠正原因"></textarea></div>'
            '<div class="review-field"><label for="review-reviewer">复核人姓名（必填，≤64 字）</label>'
            '<input type="text" id="review-reviewer" name="reviewer" maxlength="64" '
            'placeholder="例如：张三" autocomplete="off"></div>'
            '<div class="form-foot">'
            '<button type="submit" class="btn primary" id="review-submit">保存并重新评分</button>'
            '<span class="counter" id="review-counter">0 / 500</span></div>'
            '<div class="banner review-status" id="review-status" role="status" hidden></div>'
            '<p class="hint">复核记录追加到 <span class="mono">'
            f'{esc(detail.get("manual_file") or "manual_reviews.jsonl")}'
            '</span>；重新评分复用评分缓存，不新增评分模型调用。</p>'
            '</form></section>')


def render_review_detail(detail, *, nonce, status=None):
    """人工复核详情页（REV-02/REV-03/REV-04）：问题/对话/回答、证据、金标、评分理由、表单与历史复核。"""
    detail = detail or {}
    batch = detail.get('batch') or {}
    target = detail.get('target') or {}
    name = str(batch.get('name') or '')
    key = str(target.get('target_key') or '')
    quoted_batch = quote(name, safe='')
    quoted_key = quote(key, safe='')
    list_href = f'/batches/{quoted_batch}/reviews'
    dashboard_href = f'/batches/{quoted_batch}/dashboard'
    detail_api_href = f'/api/batches/{quoted_batch}/reviews/{quoted_key}'
    case_href = f'/batches/{quoted_batch}/cases/{quote(str(target.get("case_id") or ""), safe="")}'
    case_href += f'?repeat={quote(str(target.get("repeat") or 1), safe="")}'
    meta_items = [
        f'<span>批次 <b class="mono">{esc(name)}</b> {_source_badge(batch)}</span>',
        f'<span>用例 <b class="mono">{esc(target.get("case_id"))}</b> · 第 {esc(target.get("turn"))} 轮'
        f' · 重复 {esc(target.get("repeat"))}</span>',
        f'<span>类别 <b>{esc(target.get("category") or "—")}</b> / {esc(target.get("subcategory") or "—")}</span>',
        f'<span>评测集 <b>{esc(batch.get("dataset_version") or "—")}</b></span>',
        f'<span>评分时间 <b>{esc(_full_time(batch.get("scored_at")) or "—")}</b></span>',
        f'<span>复核记录 <b>{esc((detail.get("review") or {}).get("count") or 0)}</b> 条</span>',
    ]
    job = detail.get('job') or {}
    job_note = ''
    if job.get('id') and job.get('status') in ('queued', 'running'):
        job_note = ('<div class="banner warn" role="status">重新评分任务 #'
                    f'{esc(job.get("id"))} 正在执行（{esc(job.get("status"))}），完成后页面自动刷新。</div>')
    content = (
        '<nav class="breadcrumb" aria-label="面包屑">'
        f'<a href="/results">结果首页</a><span class="muted">/</span>'
        f'<a href="{esc(dashboard_href)}">批次看板 · {esc(name)}</a><span class="muted">/</span>'
        f'<a href="{esc(list_href)}">人工复核</a><span class="muted">/</span>'
        f'<span class="mono">{esc(key)}</span></nav>'
        '<div class="page-head">'
        '<div>'
        '<div class="link-row">'
        f'<h2 class="page-title">人工复核 · <span class="mono">{esc(target.get("target"))}</span></h2>'
        f'{_review_sample_badge(target)}'
        '<span class="muted">生效分</span>'
        f'{_review_score_chip(target.get("effective_score"), reviewed=bool((detail.get("review") or {}).get("reviewed")))}'
        '</div>'
        f'<div class="meta-line">{_join_fragments(meta_items[:3])}</div>'
        f'<div class="meta-line">{_join_fragments(meta_items[3:])}</div>'
        '</div>'
        '<div class="btn-row">'
        f'<a class="btn" href="{esc(list_href)}">← 返回复核清单</a>'
        f'<a class="btn" href="{esc(case_href)}">用例详情</a>'
        f'<a class="btn" href="{esc(detail_api_href)}">复核详情 JSON</a>'
        '</div>'
        '</div>'
        f'{job_note}'
        '<div class="banner error" id="page-error" role="alert" hidden></div>'
        '<div class="layout"><div class="stack">'
        f'{_review_answer_card(detail)}'
        f'{_review_evidence_card(detail)}'
        f'{_review_gold_card(detail)}'
        f'{_review_score_card(detail)}'
        f'{_review_history_card(detail)}'
        '</div><aside class="stack">'
        f'{_review_form_card(detail)}'
        f'{_review_progress_card(detail, compact=True)}'
        '</aside></div>'
        '<p class="data-note">本页的写入只追加 <span class="mono">'
        f'{esc(detail.get("manual_file") or "manual_reviews.jsonl")}'
        '</span>；保存后由任务队列调用评测引擎重新评分（复用 judgments.jsonl 缓存，不新增评分模型调用），'
        '批次报告、看板与结果页的复核进度随之更新。</p>'
        f'<script nonce="{esc(nonce)}">{_BATCH_PROGRESS_JS}</script>'
        f'<script nonce="{esc(nonce)}">{_REVIEW_DETAIL_JS}</script>'
    )
    return render_page(f'人工复核 · {target.get("target_key")}', 'results', content, nonce=nonce, status=status)


# ------------------------------------------------------------------ new batch page
def _environment_options(environments) -> str:
    options = []
    for environment in environments:
        check = environment.get('last_check') or {}
        ok = bool(check.get('ok'))
        suffix = '' if ok else '（上次检查未通过）'
        label = f"{environment.get('name')} · {environment.get('base_url')}{suffix}"
        options.append(
            f'<option value="{esc(environment.get("id"))}" data-ok="{1 if ok else 0}"'
            f' data-base-url="{esc(environment.get("base_url"))}">{esc(label)}</option>')
    if not options:
        options.append('<option value="">还没有登记被测环境（先到 /environments 登记）</option>')
    return ''.join(options)


def _case_groups_html(context) -> str:
    if not context.get('ok'):
        return ('<div class="placeholder"><strong>评测集不可用</strong>'
                + esc(context.get('error') or '无法读取冻结评测集') + '</div>')
    groups = []
    for group in context.get('groups') or []:
        cases = []
        for case in group.get('cases') or []:
            ready = bool(case.get('ready'))
            mark = ('<span class="mark ok" aria-hidden="true">✓</span>' if ready
                    else '<span class="mark fail" aria-hidden="true">✗</span>')
            cases.append(
                f'<label class="case-option" title="{esc(case.get("question") or "")}">'
                f'<input type="checkbox" name="case" value="{esc(case.get("id"))}"'
                f' data-category="{esc(case.get("category"))}">'
                f'<span class="cid">{esc(case.get("id"))}</span>'
                f'<span class="muted">{esc(case.get("subcategory") or "")} · {esc(case.get("turns"))} 轮</span>'
                f'{mark}</label>')
        category = esc(group.get('category'))
        groups.append(
            f'<div class="case-group" data-category="{category}">'
            '<div class="case-group-head">'
            f'<h3>{category}<span class="muted">{len(group.get("cases") or [])} 项 / '
            f'{esc(group.get("turns"))} 轮</span></h3>'
            '<div class="btn-row">'
            f'<button type="button" class="btn small" data-select-all="{category}">全选</button>'
            f'<button type="button" class="btn small" data-clear="{category}">清空</button>'
            '</div></div>'
            f'<div class="selection-grid">{"".join(cases)}</div></div>')
    return ''.join(groups) or '<div class="placeholder">没有可选择的用例</div>'


def _batch_new_dataset_card(context) -> str:
    if not context.get('ok'):
        body = ('<div class="placeholder"><strong>评测集不可用</strong>'
                + esc(context.get('error') or '无法读取冻结评测集') + '</div>')
    else:
        rows = [
            ('评测集', context.get('dataset')),
            ('版本', context.get('version')),
            ('冻结时间', _short_time(context.get('built_at'))),
            ('用例 / 轮', f"{context.get('total')} 项 / {context.get('turns')} 轮"),
            ('就绪', f"{context.get('ready_cases')} / {context.get('total')}"),
            ('正式批次', '可以执行' if context.get('formal_batch_allowed') else '不可执行'),
        ]
        kv = ''.join(f'<dt>{esc(label)}</dt><dd>{esc(value if value not in (None, "") else "—")}</dd>'
                     for label, value in rows)
        not_ready = context.get('not_ready') or []
        not_ready_html = ''
        if not_ready:
            not_ready_html = ('<h3 class="section-title">未就绪用例</h3><div class="banner error">'
                              + esc('、'.join(not_ready)) + '</div>')
        quota = context.get('quota_problems') or []
        quota_html = ''
        if quota:
            quota_html = ('<h3 class="section-title">配额问题</h3><div class="banner error">'
                          + esc('；'.join(quota)) + '</div>')
        body = (f'<dl class="kv wide">{kv}</dl>{not_ready_html}{quota_html}'
                '<p class="hint"><a href="/dataset">查看评测集详情</a></p>')
    return ('<aside class="card" aria-label="评测集信息"><h2>评测集</h2>'
            '<div class="sub">发起批次使用当前冻结版本</div>' + body + '</aside>')


def render_batches_new(environments, context, *, nonce, status=None):
    """发起批次页（BAT-01/BAT-02）：环境、模式、调试用例范围、参数与前置检查结果。"""
    case_groups = _case_groups_html(context)
    env_options = _environment_options(environments)
    can_create = bool(environments) and bool(context.get('ok'))
    note = ''
    if not environments:
        note = '<div class="banner error">还没有登记被测环境：先到 <a href="/environments">被测环境</a> 页登记并检查连通性。</div>'
    elif not context.get('ok'):
        note = '<div class="banner error">评测集不可用：先处理评测集问题（未冻结或文件损坏），再发起批次。</div>'
    submit_disabled = '' if can_create else ' disabled'
    content = (
        '<div class="page-head">'
        '<div>'
        '<h2 class="page-title">发起批次</h2>'
        '<div class="muted">先执行前置检查；不通过时批次记为「拒绝执行」并逐条显示原因，不提交任何问题。</div>'
        '</div>'
        '<div class="btn-row"><a class="btn" href="/results">返回结果</a></div>'
        '</div>'
        '<div class="banner error" id="page-error" role="alert" hidden></div>'
        f'{note}'
        '<div class="layout"><section class="card">'
        '<h2>批次参数</h2>'
        f'<div class="sub">当前冻结评测集 {esc(context.get("version") or "—")}：'
        f'{esc(context.get("total") if context.get("ok") else 0)} 项用例 / '
        f'{esc(context.get("turns") if context.get("ok") else 0)} 轮，'
        f'就绪 {esc(context.get("ready_cases") if context.get("ok") else 0)} 项。</div>'
        '<form id="batch-form">'
        '<div class="form-grid">'
        '<label for="b-name">批次名</label>'
        '<input id="b-name" name="name" type="text" maxlength="64" autocomplete="off"'
        ' placeholder="留空自动生成（如 debug-20261102-161234）">'
        '<label for="b-env">被测环境</label>'
        f'<select id="b-env" name="environment_id" required>{env_options}</select>'
        '<label>批次类型</label>'
        '<div class="radio-row span-3">'
        '<label><input type="radio" name="mode" value="formal" checked> 正式批次（全部用例）</label>'
        '<label><input type="radio" name="mode" value="debug"> 调试批次（可选部分用例）</label>'
        '</div>'
        '<label for="b-repeat">重复次数</label>'
        '<input id="b-repeat" type="number" min="1" max="10" step="1" value="1">'
        '<label for="b-timeout">单轮超时（秒）</label>'
        '<input id="b-timeout" type="number" min="10" max="3600" step="1" value="180">'
        '<label for="b-review">抽查随机样本数</label>'
        '<input id="b-review" type="number" min="0" max="200" step="1" value="10">'
        '<label for="b-created">发起人（可选）</label>'
        '<input id="b-created" type="text" maxlength="64" value="本机使用者">'
        '</div>'
        f'<div class="banner" id="formal-note">正式批次必须执行全部 '
        f'{esc(context.get("total") if context.get("ok") else 0)} 项已就绪用例；'
        '只跑部分用例请切换到调试批次。</div>'
        '<div id="case-selection" hidden>'
        '<h3 class="section-title">调试用例范围</h3>'
        f'{case_groups}</div>'
        '<div class="btn-row form-actions">'
        '<button type="button" class="btn" id="btn-precheck">执行前置检查</button>'
        f'<button type="submit" class="btn primary" id="btn-submit"{submit_disabled}>发起批次</button>'
        '</div>'
        '</form>'
        '<div id="check-panel" hidden>'
        '<h3 class="section-title">前置检查结果</h3>'
        '<div class="banner" id="check-summary"></div>'
        '<ul class="check-list compact" id="check-items"></ul>'
        '<div id="check-problems"></div>'
        '</div>'
        '</section>'
        f'{_batch_new_dataset_card(context)}'
        '</div>'
        f'<script nonce="{esc(nonce)}">{_BATCH_NEW_JS}</script>'
    )
    return render_page('发起批次', 'results', content, nonce=nonce, status=status)


# ------------------------------------------------------------------ batch detail page
def _phase_chips(batch) -> str:
    check = batch.get('check') or {}
    status = batch.get('status')
    files = batch.get('files') or {}
    chips = []
    if check.get('items'):
        chips.append(('done' if check.get('ok') else 'fail',
                      '前置检查 ' + ('✓ 通过' if check.get('ok') else '✗ 未通过')))
    else:
        chips.append(('', '前置检查 —'))
    run_ui = {
        'queued': ('', '执行 ○ 排队'), 'running': ('active', '执行 ● 执行中'),
        'scoring': ('done', '执行 ✓ 完成'), 'completed': ('done', '执行 ✓ 完成'),
        'stopped': ('active', '执行 ▲ 已停止'), 'interrupted': ('active', '执行 ▲ 已中断'),
        'aborted': ('fail', '执行 ✗ 已中止'), 'refused': ('', '执行 — 未执行'),
        'failed': ('fail', '执行 ✗ 失败'), 'cancelled': ('', '执行 — 已取消'),
    }
    chips.append(run_ui.get(status, ('', '执行 —')))
    score_ui = {'scoring': ('active', '评分 ● 评分中'), 'completed': ('done', '评分 ✓ 完成')}
    chips.append(score_ui.get(status, ('', '评分 —')))
    chips.append(('done', '看板 ✓ 已生成') if files.get('dashboard_html') else ('', '看板 —'))
    return ''.join(f'<span class="phase {esc(css_class)}">{text}</span>' for css_class, text in chips)


def _metric(label, value, note='') -> str:
    note_html = f'<div class="metric-note">{esc(note)}</div>' if note else ''
    return (f'<div class="metric"><div class="metric-k">{esc(label)}</div>'
            f'<div class="metric-v">{value}</div>{note_html}</div>')


def _report_card(batch) -> str:
    report = batch.get('report')
    if not report:
        body = ('<div class="placeholder"><strong>尚未生成评分报告</strong>'
                '执行完成后会自动评分并生成报告与看板；评分失败时可点「重新评分」。</div>')
        return '<section class="card"><h2>评分与报告</h2>' + body + '</section>'
    routing = report.get('routing') or {}
    sql = report.get('sql') or {}
    recall = report.get('rag_recall') or {}
    satisfaction = report.get('rag_satisfaction') or {}
    cost = report.get('cost') or {}
    latency = report.get('latency') or {}
    completeness = report.get('completeness') or {}
    partial = bool(report.get('partial_report'))
    banner = ''
    if partial:
        banner = ('<div class="banner warn" role="status">▲ 部分报告：'
                  f"应有 {esc(completeness.get('expected_turns'))} 轮，记录 {esc(completeness.get('recorded_turns'))} 轮，"
                  f"缺失 {esc(completeness.get('missing_turns'))} 轮，待评分 {esc(completeness.get('satisfaction_pending'))} 项；"
                  '可重新评分生成完整报告。</div>')
    metrics = ''.join([
        _metric('路由准确率（工具路径）', esc(_fmt_num(routing.get('accuracy_pct'))) + '%',
                f"{routing.get('correct')} / {routing.get('total')}"),
        _metric('SQL 准确率', esc(_fmt_num(sql.get('accuracy_pct'))) + '%',
                f"{sql.get('correct')} / {sql.get('total')}"),
        _metric('RAG 证据召回', esc(_fmt_num(recall.get('mean_recall_at_5'), 3)),
                f"全部命中 {recall.get('full_hit_targets')} / {recall.get('targets')} 项"),
        _metric('RAG 答案满意度', esc(_fmt_num(satisfaction.get('mean_score'), 2)),
                f"已评 {satisfaction.get('scored')} 项，待评 {satisfaction.get('pending')}"),
        _metric('平均业务 LLM tokens', esc(_fmt_num(cost.get('mean_llm_tokens_per_run'), 1)),
                f"计量覆盖 {esc(_fmt_num(cost.get('metering_coverage_pct')))}%"),
        _metric('平均模型请求', esc(_fmt_num(cost.get('mean_requests_per_run'), 2)), '每次运行'),
        _metric('单轮时延 P50', esc(_fmt_num(latency.get('single_p50_s'), 2)) + 's',
                f"均值 {esc(_fmt_num(latency.get('single_mean_s'), 2))}s · P95 {esc(_fmt_num(latency.get('single_p95_s'), 2))}s"),
        _metric('失败记录', esc(report.get('failures')), '逐题失败明细见报告'),
    ])
    detail_rows = [
        ('评分时间', _short_time(report.get('scored_at'))),
        ('完整性', '部分报告' if partial else '完整批次'),
        ('应有 / 记录轮数', f"{completeness.get('expected_turns')} / {completeness.get('recorded_turns')}"),
        ('抽查清单', f"随机 {report.get('review', {}).get('random')} 项 / 定向 {report.get('review', {}).get('targeted')} 项"),
        ('配置指纹', report.get('system_fingerprint')),
    ]
    kv = ''.join(f'<dt>{esc(label)}</dt><dd class="mono">{esc(value if value not in (None, "") else "—")}</dd>'
                 for label, value in detail_rows)
    notes = completeness.get('notes') or []
    notes_html = ''
    if notes:
        notes_html = '<ul class="warning-list">' + ''.join(f'<li>{esc(note)}</li>' for note in notes) + '</ul>'
    return ('<section class="card"><h2>评分与报告</h2>'
            f'<div class="sub">报告文件：<span class="mono">evals/runs/{esc(batch.get("name"))}/report.json</span></div>'
            f'{banner}<div class="metric-grid">{metrics}</div>'
            f'{notes_html}<h3 class="section-title">报告详情</h3><dl class="kv wide">{kv}</dl>'
            '</section>')


def _check_card(batch) -> str:
    check = batch.get('check') or {}
    items = check.get('items') or []
    if not items:
        body = '<div class="placeholder">该批次没有记录前置检查结果（历史批次或旧数据）。</div>'
        return '<section class="card"><h2>前置检查</h2>' + body + '</section>'
    item_html = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ok = bool(item.get('ok'))
        item_html.append(
            f'<li><span class="mark {"ok" if ok else "fail"}" aria-hidden="true">{"✓" if ok else "✗"}</span>'
            f'<span class="check-label">{esc(item.get("label"))}</span>'
            f'<span class="check-detail">{esc(item.get("detail"))}</span></li>')
    problems = check.get('problems') or []
    warnings = check.get('warnings') or []
    problems_html = ''
    if problems:
        problems_html = ('<h3 class="section-title">未通过原因</h3><ul class="problem-list">'
                         + ''.join(f'<li>{esc(problem)}</li>' for problem in problems) + '</ul>')
    warnings_html = ''
    if warnings:
        warnings_html = ('<h3 class="section-title">提示</h3><ul class="warning-list">'
                         + ''.join(f'<li>{esc(warning)}</li>' for warning in warnings) + '</ul>')
    details = [
        ('检查时间', _short_time(check.get('checked_at'))),
        ('检查耗时', f"{check.get('duration_ms')} ms"),
        ('配置指纹', check.get('fingerprint')),
    ]
    kv = ''.join(f'<dt>{esc(label)}</dt><dd class="mono">{esc(value if value not in (None, "") else "—")}</dd>'
                 for label, value in details)
    summary = check.get('summary') or ('检查通过' if check.get('ok') else '检查未通过')
    return ('<section class="card"><h2>前置检查</h2>'
            f'<div class="sub">{esc(summary)}（检查不通过时批次记为拒绝执行，不提交任务）</div>'
            f'<ul class="check-list compact">{"".join(item_html)}</ul>'
            f'{problems_html}{warnings_html}'
            f'<h3 class="section-title">检查详情</h3><dl class="kv wide">{kv}</dl>'
            '</section>')


def _params_card(batch) -> str:
    environment = batch.get('environment') or {}
    selected = batch.get('selected_cases')
    if batch.get('mode') == 'formal':
        selection = '全部用例（正式批次）'
    elif selected:
        selection = f'{len(selected)} 项：' + '、'.join(str(item) for item in selected)
    else:
        selection = '—'
    doc = batch.get('batch_doc') or {}
    rows = [
        ('批次类型', batch.get('mode_label') or batch.get('mode')),
        ('被测环境', environment.get('name')),
        ('接口地址', environment.get('base_url')),
        ('评测集版本', batch.get('dataset_version')),
        ('用例范围', selection),
        ('重复次数', batch.get('repeat')),
        ('单轮超时', f"{batch.get('case_timeout_s')} 秒"),
        ('抽查样本数', batch.get('review_random')),
        ('发起人', batch.get('created_by')),
        ('创建时间', _short_time(batch.get('created_at'))),
        ('开始时间', _short_time(batch.get('started_at'))),
        ('结束时间', _short_time(batch.get('ended_at'))),
        ('用时', f"{batch.get('elapsed_s')} 秒" if batch.get('elapsed_s') is not None else '—'),
        ('配置指纹（开始）', batch.get('config_fingerprint') or doc.get('system_fingerprint')),
        ('配置指纹（结束）', doc.get('system_fingerprint_at_end')),
    ]
    kv = ''.join(f'<dt>{esc(label)}</dt><dd class="mono">{esc(value if value not in (None, "") else "—")}</dd>'
                 for label, value in rows)
    resumes = doc.get('resumes') or []
    resume_html = ''
    if resumes:
        resume_html = (f'<h3 class="section-title">续跑记录（{len(resumes)} 次）</h3>'
                       '<ul class="warning-list">'
                       + ''.join(f"<li>{esc(item.get('at'))} 跳过已完成 {esc(item.get('skipped_complete'))} 组</li>"
                                 for item in resumes if isinstance(item, dict))
                       + '</ul>')
    return ('<section class="card"><h2>参数与环境</h2>'
            '<div class="sub">环境快照只保存名称与地址（不保存评测账号 Key）</div>'
            f'<dl class="kv wide">{kv}</dl>{resume_html}'
            f'<p class="hint"><a href="/environments">查看被测环境</a></p></section>')


def _execution_card(batch) -> str:
    doc = batch.get('batch_doc') or {}
    if not doc.get('exists'):
        body = '<div class="placeholder">还没有执行记录（batch.json 未生成）。</div>'
        return '<section class="card"><h2>执行记录</h2>' + body + '</section>'
    rows = [
        ('执行记录轮数', batch.get('files', {}).get('recorded_turns')),
        ('开始时间', _short_time(doc.get('started_at'))),
        ('结束时间', _short_time(doc.get('ended_at'))),
        ('被测系统配置变化', '是（结果不能作为同一批次比较）' if doc.get('system_changed_during_batch') else '否'),
        ('批次中止原因', doc.get('aborted') or '—'),
        ('并发 / 每分钟上限', f"{doc.get('concurrency')} / {doc.get('rate_limit_per_min')}"),
        ('提交方式', doc.get('transport')),
    ]
    kv = ''.join(f'<dt>{esc(label)}</dt><dd class="mono">{esc(value if value not in (None, "") else "—")}</dd>'
                 for label, value in rows)
    warnings = doc.get('warnings') or []
    warnings_html = ''
    if warnings:
        warnings_html = ('<h3 class="section-title">执行提示</h3><ul class="warning-list">'
                         + ''.join(f'<li>{esc(warning)}</li>' for warning in warnings) + '</ul>')
    return ('<section class="card"><h2>执行记录</h2>'
            '<div class="sub">execution 记录与配置指纹来自 evals/runs/&lt;批次&gt;/batch.json</div>'
            f'<dl class="kv wide">{kv}</dl>{warnings_html}</section>')


def _jobs_card(batch) -> str:
    jobs = batch.get('jobs') or []
    if not jobs:
        return ('<section class="card"><h2>任务</h2>'
                '<div class="placeholder">该批次没有关联的任务记录。</div></section>')
    rows = []
    for job in jobs:
        progress = job.get('progress') or {}
        progress_text = '—'
        if progress.get('done') is not None and progress.get('total') is not None:
            progress_text = f"{progress.get('done')} / {progress.get('total')}"
        rows.append(
            '<tr>'
            f'<td class="mono">#{esc(job.get("id"))}</td>'
            f'<td>{esc(job.get("kind"))}</td>'
            f'<td class="status-col">{_status_chip(job.get("status"), kind="job")}</td>'
            f'<td class="nowrap">{esc(_short_time(job.get("created_at")) or "—")}</td>'
            f'<td class="nowrap">{esc(_short_time(job.get("started_at")) or "—")}</td>'
            f'<td class="nowrap">{esc(_short_time(job.get("ended_at")) or "—")}</td>'
            f'<td>{esc(progress_text)}</td>'
            f'<td>{esc(job.get("message") or "")}</td>'
            '</tr>')
    return ('<section class="card"><h2>任务</h2>'
            '<div class="sub">执行与评分共用一个单线程任务队列，按提交顺序串行执行</div>'
            '<table class="data-table"><thead><tr><th>编号</th><th>类型</th><th>状态</th>'
            '<th>创建</th><th>开始</th><th>结束</th><th>进度</th><th>消息</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></section>')


FILE_FLAG_KEYS = {
    'batch.json': 'batch_json',
    'runs.jsonl': 'runs_jsonl',
    'report.json': 'report_json',
    'report.md': 'report_md',
    'dashboard.html': 'dashboard_html',
    'review_sample.jsonl': 'review_sample_jsonl',
}


def _files_card(batch) -> str:
    name = batch.get('name') or ''
    files = batch.get('files') or {}
    items = []
    for filename, label in FILE_ITEMS:
        exists = bool(files.get(FILE_FLAG_KEYS.get(filename, filename)))
        mark = ('<span class="mark ok" aria-hidden="true">✓</span>' if exists
                else '<span class="mark fail" aria-hidden="true">—</span>')
        items.append(f'<li>{mark}<span class="mono">evals/runs/{esc(name)}/{esc(filename)}</span>'
                     f'<span class="muted">{esc(label)}</span></li>')
    return ('<section class="card"><h2>文件与产物</h2>'
            '<div class="sub">结果文件保存在评测结果目录，可在本机直接打开</div>'
            f'<ul class="file-list">{"".join(items)}</ul>'
            '<p class="hint">批次看板 dashboard.html 为单文件页面，可在本机浏览器直接打开。</p>'
            '</section>')


def render_batch_detail(batch, *, nonce, status=None):
    """批次详情页（BAT-04/BAT-05/BAT-08）：状态、进度、参数、检查、执行、任务与日志。"""
    name = batch.get('name') or ''
    environment = batch.get('environment') or {}
    can = batch.get('can') or {}
    actions = []
    if can.get('cancel'):
        actions.append('<button type="button" class="btn" data-action="cancel">取消批次</button>')
    if can.get('stop'):
        actions.append('<button type="button" class="btn danger" data-action="stop">停止</button>')
    if can.get('resume'):
        actions.append('<button type="button" class="btn primary" data-action="resume">续跑</button>')
    if can.get('score'):
        actions.append('<button type="button" class="btn" data-action="score">重新评分</button>')
    progress = batch.get('progress') or {}
    if batch.get('review_progress'):
        actions.append(f'<a class="btn" href="/batches/{quote(name, safe="")}/reviews">人工复核</a>')
    actions_html = ('<div class="btn-row">' + ''.join(actions) + '</div>' if actions
                    else '<span class="muted">当前状态没有可用操作</span>')
    pct = _percent(progress)
    logs = batch.get('logs') or []
    log_text = '\n'.join(logs) if logs else '（暂无执行日志）'
    content = (
        f'<div class="page-head" id="batch-page" data-batch="{esc(name)}"'
        f' data-status="{esc(batch.get("status"))}">'
        '<div class="link-row">'
        '<a href="/results">← 返回结果</a>'
        f'<h2 class="page-title mono">{esc(name)}</h2>'
        f'{_status_chip(batch.get("status"))}'
        f'<span class="muted">{esc(batch.get("mode_label") or batch.get("mode"))} · '
        f'{esc(environment.get("name") or "环境未知")} · 评测集 {esc(batch.get("dataset_version") or "—")}</span>'
        '</div>'
        f'{actions_html}'
        '</div>'
        '<div class="banner error" id="page-error" role="alert" hidden></div>'
        '<div class="layout"><div class="stack">'
        '<section class="card">'
        '<h2>执行进度</h2>'
        f'<div class="sub">当前状态：{esc(batch.get("status_label") or batch.get("status"))}'
        f' · 刷新间隔 3 秒（仅执行中/评分中）</div>'
        f'<div class="phase-row">{_phase_chips(batch)}</div>'
        f'<div class="progress-line"><span id="progress-text">{esc(progress.get("done") or 0)} / '
        f'{esc(progress.get("total") or 0)}（{esc(_fmt_num(pct))}%）</span>'
        '<span class="muted">执行按用例、评分按轮计</span></div>'
        '<div class="progress-track"><div class="progress-fill" id="progress-fill"'
        f' data-percent="{esc(_fmt_num(pct))}"></div></div>'
        f'<p class="hint" id="progress-message">{esc(progress.get("message"))}</p>'
        '</section>'
        f'{_report_card(batch)}'
        f'{_check_card(batch)}'
        f'{_execution_card(batch)}'
        f'{_jobs_card(batch)}'
        '<section class="card"><h2>执行日志</h2>'
        '<div class="sub">最近 50 条（含阶段、用例编号、状态、耗时与路径，不含评测账号 Key 与业务正文）</div>'
        f'<pre class="log-box" id="batch-logs">{esc(log_text)}</pre>'
        '</section>'
        '</div>'
        f'<aside class="stack">{_params_card(batch)}{_files_card(batch)}</aside>'
        '</div>'
        f'<script nonce="{esc(nonce)}">{_BATCH_DETAIL_JS}</script>'
    )
    return render_page(f'批次 {name}', 'results', content, nonce=nonce, status=status)


# ------------------------------------------------------------------ 评测集
DATASET_SNAPSHOT_LABELS = {'n': '条数', 'active': '有效', 'unhandled': '未处置', 'latest': '最新'}


def _dataset_time(value):
    """ISO 时间 → YYYY-MM-DD HH:MM；解析失败时返回原文（仍会转义）。"""
    if not value:
        return '—'
    text = str(value)
    try:
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        return text
    return moment.strftime('%Y-%m-%d %H:%M')


def _dataset_sha(value, *, short=True):
    if not value:
        return '<span class="muted">—</span>'
    text = str(value)
    if short:
        text = text[:12]
    return f'<span class="mono">{esc(text)}</span>'


def _dataset_card(label, value_html, note_html):
    return (f'<article class="dataset-card"><div class="k">{esc(label)}</div>'
            f'<div class="v">{value_html}</div><div class="note">{note_html}</div></article>')


# ---- 概览：配额核对 / 未就绪 / 历史版本 / 快照 / 冻结口径 / 冻结操作
def _dataset_quota_cell(row):
    actual = _int_text(row.get('actual'))
    if row.get('ok'):
        return f'<td class="num">{esc(actual)}</td>'
    expected = _int_text(row.get('expected'))
    return (f'<td class="num fail">{esc(actual)}'
            f'<div class="cell-sub">配额 {esc(expected)}</div></td>')


def _dataset_quota_row(label, group, *, total_row=False):
    by_field = {row.get('field'): row for row in (group.get('rows') or [])}
    cells = ''.join(_dataset_quota_cell(by_field.get(field) or {})
                    for field in ('cases', 'turns', 'sql', 'rag'))
    if group.get('ok'):
        verdict = ('<td class="ok"><span class="mark ok" aria-hidden="true">✓</span> 符合</td>')
    else:
        verdict = ('<td class="fail"><span class="mark fail" aria-hidden="true">✗</span> 不一致</td>')
    row_class = ' class="total-row"' if total_row else ''
    return (f'<tr{row_class}><td>{esc(label)}</td>{cells}{verdict}</tr>')


def _dataset_quota_card(overview):
    checks = overview.get('quota_checks') or {}
    categories = checks.get('categories') or []
    total = checks.get('total') or {}
    rows = ''.join(_dataset_quota_row(item.get('label'), item) for item in categories)
    rows += _dataset_quota_row(total.get('label') or '合计', total, total_row=True)
    ok = bool(checks.get('ok'))
    verdict = ('<span class="ok-text">全部符合</span>' if ok
               else f'<span class="warn-text">{esc(len(checks.get("mismatches") or []))} 项不一致</span>')
    route_rows = []
    for row in (checks.get('routes') or {}).get('rows') or []:
        label = f'<span class="mono">{esc(row.get("label"))}</span>'
        if row.get('label_zh'):
            label += f' <span class="muted">{esc(row.get("label_zh"))}</span>'
        if row.get('ok'):
            result = '<td class="ok">✓ 符合</td>'
        else:
            result = '<td class="fail">✗ 不一致</td>'
        route_rows.append(
            f'<tr><td>{label}</td><td class="num">{esc(_int_text(row.get("actual")))}</td>'
            f'<td class="num">{esc(_int_text(row.get("expected")))}</td>{result}</tr>')
    extras = []
    mismatches = checks.get('mismatches') or []
    if mismatches:
        extras.append('<details class="datatable"><summary>核对差异（'
                      f'{esc(len(mismatches))} 项）</summary><ul class="problem-list">'
                      + ''.join(f'<li>{esc(item)}</li>' for item in mismatches) + '</ul></details>')
    quota_problems = overview.get('quota_problems') or []
    if quota_problems:
        extras.append('<details class="datatable"><summary>冻结时的配额 / 结构问题（'
                      f'{esc(len(quota_problems))} 项）</summary><ul class="problem-list">'
                      + ''.join(f'<li>{esc(item)}</li>' for item in quota_problems) + '</ul></details>')
    return (
        '<section class="card">'
        '<h2>分母与配额核对</h2>'
        '<div class="sub">冻结分母取自 manifest.json，配额取自 dataset.yaml 的 quota 节；'
        f'当前核对结果：{verdict}。</div>'
        '<div class="table-scroll"><table class="data-table quota-table">'
        '<thead><tr><th>类别</th><th class="num">用例</th><th class="num">轮次</th>'
        '<th class="num">SQL 目标</th><th class="num">RAG 目标</th><th>核对</th></tr></thead>'
        f'<tbody>{rows}</tbody></table></div>'
        '<h3 class="section-title">路由分布</h3>'
        '<div class="table-scroll"><table class="data-table quota-table">'
        '<thead><tr><th>路由方式</th><th class="num">冻结</th><th class="num">配额</th><th>核对</th></tr></thead>'
        f'<tbody>{"".join(route_rows)}</tbody></table></div>'
        f'{"".join(extras)}'
        '<p class="hint">类型配额在 dataset.yaml 中使用 sql_targets / rag_targets 字段；'
        'manifest.by_category 使用 sql / rag 字段，接口返回时已对齐。</p>'
        '</section>'
    )


def _dataset_not_ready_card(overview):
    rows = overview.get('not_ready') or []
    total = overview.get('total_cases') or 0
    if not rows:
        body = ('<div class="banner ok"><span class="mark ok" aria-hidden="true">✓</span> '
                f'全部 {esc(_int_text(total))} 项用例就绪，没有未就绪用例。</div>')
    else:
        items = []
        for row in rows:
            meta = ' · '.join(str(part) for part in (row.get('category'), row.get('subcategory')) if part)
            problems = ''.join(f'<li>{esc(problem)}</li>' for problem in (row.get('problems') or []))
            items.append(
                '<div class="not-ready-item">'
                f'<div class="not-ready-head"><b>{esc(row.get("id"))}</b>'
                f'<span class="muted">{esc(meta or "—")}</span></div>'
                f'<ul class="problem-list">{problems}</ul></div>')
        body = ''.join(items)
    return (
        '<section class="card">'
        '<h2>未就绪用例</h2>'
        '<div class="sub">readiness.json 中 ready=false 的用例与原因；存在未就绪用例时不能发起正式批次。</div>'
        f'{body}</section>'
    )


def _dataset_history_card(history):
    items = (history or {}).get('history') or []
    if not items:
        body = ('<tr><td colspan="6" class="empty">还没有历史版本：第一次重新冻结后，'
                '上一版会归档到这里。</td></tr>')
    else:
        rows = []
        for item in items:
            formal = ('<span class="badge ok">可执行</span>' if item.get('formal_batch_allowed')
                      else '<span class="badge warn">不可执行</span>')
            rows.append(
                '<tr>'
                f'<td>{esc(item.get("version") or "—")}'
                f'<div class="cell-sub">{esc(item.get("archive"))}</div></td>'
                f'<td class="nowrap">{esc(_dataset_time(item.get("built_at")))}</td>'
                f'<td>{_dataset_sha(item.get("dataset_sha256"), short=True)}</td>'
                f'<td class="num">{esc(_int_text(item.get("cases")))}</td>'
                f'<td class="num">{esc(_int_text(item.get("ready_cases")))}'
                f'<div class="cell-sub">未就绪 {esc(_int_text(item.get("not_ready_cases")))}</div></td>'
                f'<td>{formal}</td></tr>')
        body = ''.join(rows)
    return (
        '<section class="card">'
        '<h2>历史版本</h2>'
        '<div class="sub">冻结成功后上一版自动归档；已执行批次始终按其执行时的 dataset.yaml 指纹加载冻结版本评分。</div>'
        '<div class="table-scroll"><table class="data-table history-table">'
        '<thead><tr><th>版本 / 归档目录</th><th>冻结时间</th><th>文件指纹</th>'
        '<th class="num">用例</th><th class="num">就绪</th><th>正式批次</th></tr></thead>'
        f'<tbody>{body}</tbody></table></div>'
        '<p class="hint">历史版本只读；当前版本见页首概览。</p>'
        '</section>'
    )


def _dataset_snapshot_value(value):
    """快照值展示：纯数字加千分位（例如 153,803），其余按原文。"""
    text = str(value)
    return f'{int(text):,}' if text.isdigit() else text


def _dataset_snapshot_card(overview):
    snapshot = overview.get('business_snapshot') or {}
    rows = []
    for name, values in snapshot.items():
        parts = []
        for key, value in (values or {}).items():
            label = DATASET_SNAPSHOT_LABELS.get(key, key)
            parts.append(f'<span><span class="muted">{esc(label)}</span> '
                         f'{esc(_dataset_snapshot_value(value))}</span>')
        rows.append(f'<tr><td>{esc(name)}</td><td><div class="meta-line">{"".join(parts)}</div></td></tr>')
    body = ''.join(rows) or '<tr><td colspan="2" class="empty">冻结文件中没有业务数据快照。</td></tr>'
    return (
        '<section class="card">'
        '<h2>业务数据快照</h2>'
        '<div class="sub">冻结时读取的业务库摘要；批次执行前置检查要求与快照完全一致。</div>'
        '<table class="data-table snapshot-table">'
        '<thead><tr><th>数据表</th><th>摘要</th></tr></thead>'
        f'<tbody>{body}</tbody></table></section>'
    )


def _dataset_freeze_rules_card(overview):
    freeze = overview.get('freeze') or {}
    corpus = overview.get('corpus') or {}
    rules = freeze.get('rules') or []
    meta = []
    for label, value in (('业务基准日', freeze.get('business_date')),
                         ('时区', freeze.get('timezone')),
                         ('数据范围', freeze.get('account_scope')),
                         ('月度区间', freeze.get('month_interval'))):
        if value not in (None, ''):
            meta.append(f'<span>{esc(label)} <b>{esc(value)}</b></span>')
    corpus_meta = []
    if corpus.get('chunk_count') is not None:
        corpus_meta.append(f'<span>法规切块 <b>{esc(_int_text(corpus.get("chunk_count")))}</b> 块</span>')
    if corpus.get('chunks_sha256'):
        corpus_meta.append('<span>切块指纹 '
                           f'{_dataset_sha(corpus.get("chunks_sha256"), short=True)}</span>')
    if corpus.get('evidence_chars') is not None:
        corpus_meta.append(f'<span>证据截断 <b>{esc(_int_text(corpus.get("evidence_chars")))}</b> 字</span>')
    if corpus.get('recall_k') is not None:
        corpus_meta.append(f'<span>召回 K <b>{esc(_int_text(corpus.get("recall_k")))}</b></span>')
    rules_html = ''
    if rules:
        rules_html = ('<details class="datatable"><summary>查看统计与比较规则（'
                      f'{esc(len(rules))} 条）</summary><ul class="flat-list">'
                      + ''.join(f'<li>{esc(rule)}</li>' for rule in rules) + '</ul></details>')
    return (
        '<section class="card">'
        '<h2>冻结口径</h2>'
        '<div class="sub">本版评测集的业务基准日、数据范围、法规切块版本与比较规则（来自 manifest）。</div>'
        f'<div class="meta-line">{"".join(meta)}</div>'
        f'<div class="meta-line">{"".join(corpus_meta)}</div>'
        f'{rules_html}</section>'
    )


def _dataset_freeze_job_html(job):
    if not job:
        return '<div class="freeze-last"><span class="muted">还没有冻结任务记录。</span></div>'
    result = job.get('result') or {}
    when = _dataset_time(job.get('ended_at') or job.get('created_at'))
    status_chip = _status_chip(job.get('status'), kind='job')
    detail = []
    if result:
        if result.get('archived'):
            detail.append(f'上一版归档 <span class="mono">{esc(result.get("archived"))}</span>')
        detail.append('正式批次' + ('可执行' if result.get('formal_batch_allowed') else '不可执行'))
    lines = ''
    if detail:
        lines = f'<div class="cell-sub">{" · ".join(detail)}</div>'
    message = job.get('message') or ''
    return (
        '<div class="freeze-last">'
        f'最近冻结任务 <b>#{esc(job.get("id"))}</b> {status_chip} · {esc(when)}'
        + (f'<div>{esc(message)}</div>' if message else '')
        + f'{lines}</div>'
    )


def _dataset_freeze_card(overview):
    freeze = overview.get('freeze') or {}
    job = overview.get('freeze_job')
    freezing = bool(overview.get('freezing'))
    blockers = overview.get('blockers') or {}
    busy = bool(blockers.get('busy'))
    version = overview.get('version') or '—'
    frozen_sha = overview.get('dataset_sha256_short') or '—'
    current_sha = overview.get('current_sha256_short') or '—'
    if busy:
        items = [f'批次 {item.get("name")}（{item.get("status_label")}）'
                 for item in blockers.get('batches') or []]
        items += [f'任务 #{item.get("id")} {item.get("kind_label")}（{item.get("status_label")}）'
                  for item in blockers.get('jobs') or []]
        blocker_html = (
            '<div class="banner warn" role="status">'
            '<div class="banner-title">暂不能冻结：有排队或执行中的批次 / 任务</div>'
            f'<ul class="blockers">{"".join(f"<li>{esc(item)}</li>" for item in items)}</ul>'
            '<p class="hint">等这些批次 / 任务结束后再冻结；冻结不会中断正在执行的评测。</p>'
            '</div>')
    else:
        blocker_html = (
            '<div class="banner ok" role="status">'
            '<span class="mark ok" aria-hidden="true">✓</span> 冻结前检查通过：当前没有排队或执行中的批次 / 任务。'
            '</div>')
    if freezing:
        progress = (job or {}).get('progress') or {}
        message = progress.get('message') or (job or {}).get('message') or '任务处理中'
        status_html = (
            '<div class="freeze-status" id="freeze-status" role="status">'
            f'冻结任务 <b>#{esc((job or {}).get("id"))}</b> · '
            f'{esc((job or {}).get("status_label") or "处理中")} · {esc(message)}</div>')
    else:
        status_html = '<div class="freeze-status" id="freeze-status" role="status" hidden></div>'
    confirm_text = (
        f'将按当前 dataset.yaml 重新执行参考查询、核验证据与配额，并整体替换当前冻结版本 {version}；'
        '上一版自动归档到历史版本。冻结期间不要修改 dataset.yaml 或业务库。')
    return (
        '<section class="card" id="freeze-panel" data-status-url="/api/dataset"'
        ' data-freeze-url="/api/dataset/freeze"'
        f' data-freezing="{1 if freezing else 0}">'
        '<h2>冻结评测集</h2>'
        '<div class="sub">冻结会重新生成 frozen/manifest.json、cases.jsonl 与 readiness.json；'
        '失败时当前冻结版本保持不变。</div>'
        '<div class="freeze-line"><div class="freeze-text">'
        f'当前 dataset.yaml 指纹 {_dataset_sha(overview.get("current_sha256"))}'
        f'，冻结版本指纹 {_dataset_sha(overview.get("dataset_sha256"))}。'
        '<br>业务基准日 '
        f'<b>{esc(freeze.get("business_date") or "—")}</b> · 法规切块 '
        f'<b>{esc(_int_text((overview.get("corpus") or {}).get("chunk_count")))}</b> 块 · 正式批次'
        + ('<b class="ok-text">可执行</b>' if overview.get('formal_batch_allowed')
           else '<b class="warn-text">不可执行</b>')
        + '。</div></div>'
        f'{blocker_html}'
        '<div class="confirm-box" id="freeze-confirm" hidden>'
        '<p><b>确认重新冻结评测集？</b>'
        f'{esc(confirm_text)}</p>'
        '<div class="btn-row">'
        '<button type="button" class="btn" id="btn-freeze-cancel">取消</button>'
        '<button type="button" class="btn primary" id="btn-freeze-confirm">确认冻结</button>'
        '</div></div>'
        f'{status_html}'
        f'{_dataset_freeze_job_html(job)}'
        '</section>'
    )


def render_dataset(overview, history, *, nonce, status=None):
    """评测集概览页（DS-01/DS-03/DS-04/DS-05）：卡片、配额核对、未就绪、历史版本与冻结。"""
    overview = overview or {}
    if not overview.get('available'):
        message = overview.get('error') or '评测集尚未冻结'
        content = (
            '<div class="page-head">'
            '<div><h2 class="page-title">评测集</h2>'
            '<div class="muted">当前没有可用的冻结版本。</div></div>'
            '<div class="btn-row"><a class="btn" href="/dataset">刷新</a></div>'
            '</div>'
            '<section class="card narrow">'
            '<div class="error-code">DS-01</div>'
            '<h2>评测集尚未冻结</h2>'
            f'<p class="sub">{esc(message)}</p>'
            '<div class="banner">在项目根目录运行 <span class="mono">python3.12 evals/build.py</span> '
            '生成首个冻结版本；冻结成功后可在这里查看概览、核对配额并浏览用例金标。</div>'
            '</section>'
        )
        return render_page('评测集', 'dataset', content, nonce=nonce, status=status)

    counts = overview.get('counts') or {}
    freeze = overview.get('freeze') or {}
    corpus = overview.get('corpus') or {}
    total = overview.get('total_cases') or 0
    ready = overview.get('ready_cases') or 0
    not_ready = overview.get('not_ready_cases') or 0
    version = overview.get('version') or '—'
    checks = overview.get('quota_checks') or {}
    needs_refresh = bool(overview.get('needs_refreeze'))
    freezing = bool(overview.get('freezing'))
    busy = bool((overview.get('blockers') or {}).get('busy'))

    warnings = overview.get('warnings') or []
    warnings_html = ''
    if warnings:
        warnings_html = (
            '<div class="banner warn" role="status"><div class="banner-title">数据一致性提示</div>'
            f'<ul class="blockers">{"".join(f"<li>{esc(item)}</li>" for item in warnings)}</ul></div>')

    refreeze_html = ''
    if needs_refresh:
        refreeze_html = (
            '<div class="banner error" role="alert">'
            '<div class="banner-title">需要重新冻结</div>'
            'dataset.yaml 在冻结后被修改：'
            f'当前指纹 {_dataset_sha(overview.get("current_sha256"))}'
            f'，冻结指纹 {_dataset_sha(overview.get("dataset_sha256"))}。'
            '重新冻结前不能发起正式批次；已执行的批次仍按其执行时的版本评分。</div>')

    cards = (
        '<div class="dataset-cards">'
        + _dataset_card(
            '用例 / 输入轮数',
            f'{esc(_int_text(counts.get("cases")))}<span class="unit">/ '
            f'{esc(_int_text(counts.get("turns")))} 轮</span>',
            f'SQL 目标 {esc(_int_text(counts.get("sql_targets")))} · '
            f'RAG 目标 {esc(_int_text(counts.get("rag_targets")))}')
        + _dataset_card(
            '就绪用例',
            f'{esc(_int_text(ready))}<span class="unit">/ {esc(_int_text(total))}</span>',
            f'未就绪 {esc(_int_text(not_ready))} 项 · '
            + ('<span class="ok-text">配额核对全部符合</span>' if checks.get('ok')
               else '<span class="warn-text">配额核对存在差异</span>'))
        + _dataset_card(
            '当前冻结',
            esc(_dataset_time(overview.get('built_at'))),
            f'文件指纹 {_dataset_sha(overview.get("dataset_sha256"))} · '
            + ('<span class="warn-text">dataset.yaml 已修改</span>' if needs_refresh
               else 'dataset.yaml 未修改'))
        + _dataset_card(
            '冻结口径',
            esc(freeze.get('business_date') or '—'),
            f'业务基准日 · 法规切块 {esc(_int_text(corpus.get("chunk_count")))} 块 · '
            f'证据截断 {esc(_int_text(corpus.get("evidence_chars")))} 字')
        + '</div>'
    )

    freeze_disabled = freezing or busy
    disabled_attr = ' disabled' if freeze_disabled else ''
    title_attr = ''
    if busy:
        title_attr = ' title="存在排队或执行中的批次 / 任务，暂不能冻结"'
    elif freezing:
        title_attr = ' title="冻结任务正在执行，请等待完成"'
    button_text = '冻结中…' if freezing else '冻结评测集'
    head = (
        '<div class="page-head">'
        '<div>'
        f'<h2 class="page-title">评测集 · {esc(version)}</h2>'
        f'<div class="muted">{esc(overview.get("dataset") or "评测集")} · 冻结于 '
        f'{esc(_dataset_time(overview.get("built_at")))} · '
        + ('<span class="badge ok">正式批次可执行</span>'
           if overview.get('formal_batch_allowed')
           else '<span class="badge warn">正式批次不可执行</span>')
        + '</div>'
        '</div>'
        '<div class="btn-row">'
        f'<a class="btn" href="/dataset/cases">查看用例（{esc(_int_text(total))}）</a>'
        f'<button type="button" class="btn primary" id="btn-freeze"{disabled_attr}{title_attr}>'
        f'{esc(button_text)}</button>'
        '</div></div>'
    )

    layout = (
        '<div class="layout">'
        '<div class="stack">'
        f'{_dataset_quota_card(overview)}'
        f'{_dataset_not_ready_card(overview)}'
        f'{_dataset_history_card(history)}'
        '</div>'
        '<aside class="stack">'
        f'{_dataset_snapshot_card(overview)}'
        f'{_dataset_freeze_rules_card(overview)}'
        '</aside>'
        '</div>'
    )
    content = (
        f'{head}'
        '<div class="banner error" id="page-error" role="alert" hidden></div>'
        f'{warnings_html}'
        f'{refreeze_html}'
        f'{cards}'
        f'{_dataset_freeze_card(overview)}'
        f'{layout}'
        f'<script nonce="{esc(nonce)}">{_DATASET_FREEZE_JS}</script>'
    )
    return render_page(f'评测集 {version}', 'dataset', content, nonce=nonce, status=status)


# ---- 用例浏览（筛选 / 搜索 / 分页）
def _dataset_case_selects(payload):
    filters = payload.get('filters') or {}
    categories = (payload.get('facets') or {}).get('categories') or []
    selected_category = filters.get('category') or ''
    selected_sub = filters.get('subcategory') or ''
    category_options = ['<option value="">全部类型</option>']
    for item in categories:
        selected = ' selected' if item.get('name') == selected_category else ''
        category_options.append(
            f'<option value="{esc(item.get("name"))}"{selected}>'
            f'{esc(item.get("name"))}（{esc(_int_text(item.get("count")))}）</option>')
    sub_options = ['<option value="">全部子类</option>']
    for item in categories:
        subs = item.get('subcategories') or []
        if not subs:
            continue
        opts = []
        for sub in subs:
            selected = ' selected' if sub.get('name') == selected_sub else ''
            opts.append(
                f'<option value="{esc(sub.get("name"))}" data-category="{esc(item.get("name"))}"{selected}>'
                f'{esc(sub.get("name"))}（{esc(_int_text(sub.get("count")))}）</option>')
        sub_options.append(f'<optgroup label="{esc(item.get("name"))}">{"".join(opts)}</optgroup>')
    return ''.join(category_options), ''.join(sub_options)


def _dataset_case_row(item):
    case_id = str(item.get('id') or '')
    href = f'/dataset/cases/{quote(case_id, safe="")}'
    question = item.get('question') or ''
    summary = item.get('question_summary') or ''
    turns = item.get('turns') or 0
    sub_note = f'多轮 · {turns} 轮 · 首轮问题' if turns > 1 else ''
    sub_html = f'<div class="cell-sub">{esc(sub_note)}</div>' if sub_note else ''
    if item.get('ready'):
        ready_html = ('<span class="status-chip ok"><span class="status-icon" aria-hidden="true">✓</span>'
                      '就绪</span>')
    else:
        problems = '；'.join(item.get('problems') or [])
        ready_html = (f'<span class="status-chip fail" title="{esc(problems)}">'
                      '<span class="status-icon" aria-hidden="true">✗</span>未就绪</span>')
    routes = item.get('route_text') or ''
    routes_html = (f'<span class="route-cell">{esc(routes)}</span>' if routes
                   else '<span class="muted">—</span>')
    return (
        '<tr>'
        f'<td class="id-col"><a href="{href}">{esc(case_id)}</a></td>'
        f'<td>{esc(item.get("category") or "—")}</td>'
        f'<td>{esc(item.get("subcategory") or "—")}</td>'
        f'<td class="q"><a href="{href}"><span title="{esc(question)}">{esc(summary)}</span></a>'
        f'{sub_html}</td>'
        f'<td>{routes_html}</td>'
        f'<td class="num targets-cell">{esc(_int_text(item.get("targets")))}'
        f'<div class="cell-sub">SQL {esc(_int_text(item.get("sql_targets")))} · '
        f'RAG {esc(_int_text(item.get("rag_targets")))}</div></td>'
        f'<td>{ready_html}</td>'
        '</tr>'
    )


def _dataset_case_href(payload, offset):
    filters = payload.get('filters') or {}
    params = []
    for key in ('category', 'subcategory', 'q'):
        if filters.get(key):
            params.append((key, filters[key]))
    if payload.get('limit'):
        params.append(('limit', payload.get('limit')))
    if offset:
        params.append(('offset', offset))
    query = urlencode(params)
    return '/dataset/cases' + (f'?{query}' if query else '')


def _dataset_pager(payload):
    total = payload.get('total') or 0
    if not total:
        return '<p class="hint">没有匹配的用例。</p>'
    page = payload.get('page') or 1
    pages = payload.get('pages') or 1
    prev_html = (f'<a href="{esc(_dataset_case_href(payload, payload.get("prev_offset") or 0))}">上一页</a>'
                 if payload.get('has_prev') else '<span class="pager-disabled">上一页</span>')
    next_html = (f'<a href="{esc(_dataset_case_href(payload, payload.get("next_offset") or 0))}">下一页</a>'
                 if payload.get('has_next') else '<span class="pager-disabled">下一页</span>')
    return (
        '<div class="pager">'
        f'{prev_html}<span class="pager-current">第 {esc(_int_text(page))} / {esc(_int_text(pages))} 页</span>'
        f'{next_html}<span class="pager-note">每页 {esc(_int_text(payload.get("limit")))} 条 · '
        f'共 {esc(_int_text(total))} 条</span></div>'
    )


def render_dataset_cases(payload, *, nonce, status=None):
    """用例浏览页（DS-02）：类型 / 子类筛选、关键词搜索、分页与去往金标详情。"""
    payload = payload or {}
    filters = payload.get('filters') or {}
    dataset_info = payload.get('dataset') or {}
    total = payload.get('total') or 0
    all_total = payload.get('all_total') or 0
    category_options, sub_options = _dataset_case_selects(payload)
    items = payload.get('cases') or []
    rows = ''.join(_dataset_case_row(item) for item in items)
    if not rows:
        if not payload.get('available'):
            rows = ('<tr><td colspan="7" class="empty">'
                    f'{esc((payload.get("error") or "评测集尚未冻结"))}</td></tr>')
        else:
            rows = ('<tr><td colspan="7" class="empty">没有匹配的用例。'
                    '调整筛选条件，或点「清除筛选」查看全部。</td></tr>')
    head = (
        '<div class="page-head">'
        '<div>'
        '<h2 class="page-title">用例浏览</h2>'
        f'<div class="muted">评测集 {esc(dataset_info.get("version") or "—")} · '
        f'共 {esc(_int_text(all_total))} 项用例 · 点编号或问题查看完整金标。</div>'
        '</div>'
        '<div class="btn-row">'
        '<a class="btn" href="/dataset">← 评测集概览</a>'
        '</div></div>'
    )
    filter_card = (
        '<section class="card">'
        '<form class="filter-bar" id="case-filter" method="get" action="/dataset/cases"'
        ' data-base="/dataset/cases"'
        f' data-limit="{esc(_int_text(payload.get("limit") or 25))}">'
        f'<label>类型 <select name="category" id="filter-category">{category_options}</select></label>'
        f'<label>子类 <select name="subcategory" id="filter-subcategory">{sub_options}</select></label>'
        f'<label>搜索 <input type="search" name="q" id="filter-q" value="{esc(filters.get("q") or "")}"'
        ' maxlength="200" placeholder="用例编号 / 问题 / 答案要点 / 检索问题"></label>'
        '<button type="submit" class="btn primary">查询</button>'
        '<a class="btn" href="/dataset/cases">清除筛选</a>'
        '<span class="spacer"></span>'
        f'<span class="filter-summary">当前筛选 {esc(_int_text(total))} 条</span>'
        '</form></section>'
    )
    table_card = (
        '<section class="card">'
        '<div class="table-scroll"><table class="data-table case-table">'
        '<thead><tr><th>编号</th><th>类型</th><th>子类</th><th>问题</th><th>路由金标</th>'
        '<th class="num">目标</th><th>就绪</th></tr></thead>'
        f'<tbody>{rows}</tbody></table></div>'
        f'{_dataset_pager(payload)}'
        '</section>'
    )
    content = (
        f'{head}'
        '<div class="banner error" id="page-error" role="alert" hidden></div>'
        f'{filter_card}'
        f'{table_card}'
        f'<script nonce="{esc(nonce)}">{_DATASET_CASES_JS}</script>'
    )
    return render_page('用例浏览', 'dataset', content, nonce=nonce, status=status)


# ---- 用例详情（完整金标）
def _dataset_gold_cell(cell):
    """SQL 标准结果单元格：嵌套列表（参考查询元组）展开为 “a / b”。"""
    if isinstance(cell, (list, tuple)):
        return ' / '.join(_dataset_gold_cell(item) for item in cell)
    if isinstance(cell, dict):
        return ' / '.join(f'{key}={_dataset_gold_cell(value)}' for key, value in cell.items())
    if cell is None:
        return 'NULL'
    return str(cell)


def _dataset_rows_table(columns, rows):
    rows = [row for row in (rows or []) if isinstance(row, (list, tuple))]
    if not rows and not columns:
        return ''
    width = max([len(row) for row in rows] + [len(columns or [])] + [1])
    headers = [str(column) for column in (columns or [])]
    headers += [f'列 {index}' for index in range(len(headers) + 1, width + 1)]
    header = ''.join(f'<th>{esc(name)}</th>' for name in headers)
    body = []
    for row in rows:
        cells = ''.join(f'<td>{esc(_dataset_gold_cell(cell))}</td>' for cell in row)
        if len(row) < width:
            cells += '<td></td>' * (width - len(row))
        body.append(f'<tr>{cells}</tr>')
    if not body:
        body.append(f'<tr><td colspan="{width}" class="empty">没有结果行。</td></tr>')
    return (
        '<div class="table-scroll"><table class="data-table gold-grid-table">'
        f'<thead><tr>{header}</tr></thead><tbody>{"".join(body)}</tbody></table></div>'
    )


def _dataset_evidence_map(gold):
    raw = gold.get('evidence_texts')
    mapping = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            mapping[str(key)] = '' if value is None else str(value)
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get('chunk'):
                mapping[str(item['chunk'])] = str(item.get('text') or '')
    return mapping


def _dataset_sql_gold_html(target):
    gold = target.get('gold') or {}
    meta = []
    if gold.get('requirement'):
        meta.append(('判定口径', esc(gold.get('requirement'))))
    if gold.get('compare'):
        meta.append(('比较方式', f'{esc(target.get("compare_label") or gold.get("compare"))}'
                                 f' <span class="mono muted">{esc(gold.get("compare"))}</span>'))
    if 'value' in gold and gold.get('value') is not None:
        meta.append(('标准值', f'<span class="gold-value">{esc(gold.get("value"))}</span>'))
    if gold.get('row_count') is not None:
        meta.append(('标准结果行数', esc(_int_text(gold.get('row_count')))))
    if gold.get('columns'):
        meta.append(('结果列', esc('、'.join(str(column) for column in gold.get('columns') or []))))
    if gold.get('limit') is not None:
        meta.append(('结果上限', esc(_int_text(gold.get('limit')))))
    if 'allow_extra_rows' in gold:
        meta.append(('允许额外行', '是' if gold.get('allow_extra_rows') else '否'))
    meta_html = ('<dl class="gold-meta">'
                 + ''.join(f'<dt>{esc(label)}</dt><dd>{value}</dd>' for label, value in meta)
                 + '</dl>')
    parts = [
        f'<div class="gold-target"><div class="target-head"><span class="tag">SQL</span>'
        f'<span class="mono">{esc(target.get("id"))}</span></div>',
        meta_html,
    ]
    if gold.get('reference_sql'):
        parts.append('<div class="block-label">参考 SQL</div>'
                     f'<pre class="code-block">{esc(gold.get("reference_sql"))}</pre>')
    if gold.get('rows'):
        parts.append('<div class="block-label">标准结果行</div>'
                     + _dataset_rows_table(gold.get('columns'), gold.get('rows')))
    extras = []
    if gold.get('must_rows'):
        extras.append('<div class="block-label">必须包含的行</div>'
                      + _dataset_rows_table(gold.get('columns'), gold.get('must_rows')))
    if gold.get('tie_pool'):
        extras.append('<div class="block-label">并列候选行（排序键相同，可互换）</div>'
                      + _dataset_rows_table(gold.get('columns'), gold.get('tie_pool')))
    for key, label in (('must_order', '必须保序的行号'), ('pool_order', '候选行顺序')):
        if gold.get(key) is not None:
            extras.append(f'<dl class="gold-meta"><dt>{esc(label)}</dt>'
                          f'<dd>{esc(_dataset_gold_cell(gold.get(key)))}</dd></dl>')
    if gold.get('tie_note'):
        extras.append(f'<dl class="gold-meta"><dt>并列说明</dt><dd>{esc(gold.get("tie_note"))}</dd></dl>')
    if extras:
        parts.append('<details class="datatable"><summary>比较规则（必须行 / 保序 / 并列候选）</summary>'
                     f'{"".join(extras)}</details>')
    parts.append('</div>')
    return ''.join(parts)


def _dataset_rag_gold_html(target):
    gold = target.get('gold') or {}
    evidence = _dataset_evidence_map(gold)
    parts = [
        f'<div class="gold-target"><div class="target-head"><span class="tag">RAG</span>'
        f'<span class="mono">{esc(target.get("id"))}</span></div>'
    ]
    if gold.get('retrieval_question'):
        parts.append('<dl class="gold-meta"><dt>检索问题</dt>'
                     f'<dd>{esc(gold.get("retrieval_question"))}</dd></dl>')
    if gold.get('depends_on'):
        parts.append('<dl class="gold-meta"><dt>依赖前轮</dt>'
                     f'<dd>{esc(_dataset_gold_cell(gold.get("depends_on")))}</dd></dl>')
    groups = [group for group in (gold.get('groups') or []) if isinstance(group, dict)]
    if groups:
        blocks = []
        for index, group in enumerate(groups, 1):
            entries = []
            for entry in group.get('any_of') or []:
                if not isinstance(entry, dict):
                    continue
                chunk = str(entry.get('chunk') or '')
                text = evidence.get(chunk) or entry.get('text') or ''
                if not text:
                    text_html = '<div class="evidence-chunk-text muted">（缺少原文）</div>'
                elif len(text) > 180:
                    preview = text[:180].rstrip() + '…'
                    text_html = (
                        f'<div class="evidence-chunk-text">{esc(preview)}</div>'
                        '<details class="evidence-more"><summary>展开原文（'
                        f'{esc(len(text))} 字）</summary>'
                        f'<div class="evidence-chunk-text">{esc(text)}</div></details>')
                else:
                    text_html = f'<div class="evidence-chunk-text">{esc(text)}</div>'
                entries.append(
                    '<div class="evidence-chunk">'
                    f'<div class="evidence-chunk-id">[{esc(chunk or "未标注块编号")}]</div>'
                    f'{text_html}</div>')
            blocks.append(
                '<div class="evidence-group">'
                f'<div class="evidence-group-head"><span class="index">第 {index} 组</span>'
                f'<span>{esc(group.get("point") or "—")}</span></div>'
                f'<div class="evidence-any">{"".join(entries)}</div></div>')
        parts.append(f'<div class="block-label">必要证据组（{len(groups)} 组，任一块命中即可）</div>'
                     + ''.join(blocks))
    answer_points = gold.get('answer_points') or []
    if answer_points:
        parts.append(f'<div class="block-label">答案要点（{len(answer_points)} 条）</div>'
                     '<ul class="point-list">'
                     + ''.join(f'<li>{esc(point)}</li>' for point in answer_points) + '</ul>')
    forbidden = gold.get('forbidden') or []
    if forbidden:
        parts.append(f'<div class="block-label">禁止断言（{len(forbidden)} 条）</div>'
                     '<ul class="point-list">'
                     + ''.join(f'<li>{esc(item)}</li>' for item in forbidden) + '</ul>')
    if evidence:
        blocks = []
        for chunk, text in evidence.items():
            blocks.append(f'<div class="evidence-head mono">[{esc(chunk)}]</div>'
                          f'<div class="evidence-text">{esc(text)}</div>')
        parts.append('<details class="datatable"><summary>金标原文（'
                     f'{esc(len(evidence))} 段，按块编号）</summary>{"".join(blocks)}</details>')
    parts.append('</div>')
    return ''.join(parts)


def _dataset_turn_card(turn):
    route = turn.get('route') or {}
    targets = turn.get('targets') or []
    chips = []
    if route.get('mode'):
        chips.append(f'<span class="tag mono">{esc(route.get("mode"))}</span>')
    if route.get('mode_label'):
        chips.append(f'<span class="badge info">{esc(route.get("mode_label"))}</span>')
    capabilities = route.get('capabilities') or []
    for capability in capabilities:
        chips.append(f'<span class="badge">能力 {esc(capability)}</span>')
    target_blocks = ''.join(
        _dataset_sql_gold_html(target) if target.get('kind') == 'sql' else _dataset_rag_gold_html(target)
        for target in targets)
    if not targets:
        target_blocks = ('<p class="no-data">该轮没有 SQL / RAG 评分目标'
                         '（例如澄清或范围外请求，只计路由、成本与时延）。</p>')
    return (
        '<section class="card">'
        f'<div class="turn-head"><h3>第 {esc(turn.get("turn"))} 轮</h3>'
        f'<div class="meta-chip-line">{"".join(chips)}</div></div>'
        '<div class="block-label">问题</div>'
        f'<div class="case-question">{esc(turn.get("question") or "")}</div>'
        f'{target_blocks}'
        '</section>'
    )


def _dataset_case_notes_card(detail):
    note = detail.get('note')
    gap = detail.get('evidence_gap') if isinstance(detail.get('evidence_gap'), dict) else None
    if not note and not gap:
        return ''
    rows = []
    if note:
        rows.append(f'<dt>用例备注</dt><dd>{esc(note)}</dd>')
    if gap:
        terms = gap.get('checked_terms') or []
        rows.append('<dt>缺证据前提</dt><dd>已核验语料中不出现：'
                    f'{esc("、".join(str(term) for term in terms) or "—")}'
                    f'；期望拒答：{"是" if gap.get("expect_refusal") else "否"}</dd>')
    return ('<section class="card"><h2>用例说明</h2>'
            '<div class="sub">冻结数据中的 note 与 evidence_gap，仅用于解释题型，不参与评分。</div>'
            f'<dl class="gold-meta">{"".join(rows)}</dl></section>')


def render_dataset_case_detail(detail, *, nonce, status=None):
    """用例详情页（DS-02）：路由金标、SQL 口径 / 参考 SQL / 标准结果、RAG 证据组与答案要点。"""
    detail = detail or {}
    case_id = detail.get('id') or '—'
    dataset_info = detail.get('dataset') or {}
    ready = bool(detail.get('ready'))
    if ready:
        ready_chip = ('<span class="status-chip ok"><span class="status-icon" aria-hidden="true">✓</span>'
                      '就绪</span>')
    else:
        ready_chip = ('<span class="status-chip fail"><span class="status-icon" aria-hidden="true">✗</span>'
                      '未就绪</span>')
    problems = detail.get('problems') or []
    problem_html = ''
    if problems:
        problem_html = ('<div class="banner error" role="alert"><div class="banner-title">未就绪原因</div>'
                        f'<ul class="blockers">{"".join(f"<li>{esc(item)}</li>" for item in problems)}</ul></div>')
    meta = [
        f'<span>类型 <b>{esc(detail.get("category") or "—")}</b></span>',
        f'<span>子类 <b>{esc(detail.get("subcategory") or "—")}</b></span>',
        f'<span>会话 <b>{"多轮" if detail.get("session") == "multi" else "单轮"}</b></span>',
        f'<span>目标 <b>SQL {esc(_int_text(detail.get("sql_targets")))} · '
        f'RAG {esc(_int_text(detail.get("rag_targets")))}</b></span>',
        f'<span>评测集 <b>{esc(dataset_info.get("version") or "—")}</b></span>',
        f'<span>业务基准日 <b>{esc(dataset_info.get("business_date") or "—")}</b></span>',
        f'<span>指纹 <span class="mono">{esc(dataset_info.get("dataset_sha256_short") or "—")}</span></span>',
    ]
    head = (
        '<nav class="breadcrumb" aria-label="位置">'
        '<a href="/dataset">评测集</a><span aria-hidden="true">/</span>'
        '<a href="/dataset/cases">用例浏览</a><span aria-hidden="true">/</span>'
        f'<span>{esc(case_id)}</span></nav>'
        '<div class="page-head">'
        '<div>'
        f'<h2 class="page-title">用例 · {esc(case_id)}</h2>'
        f'<div class="meta-line">{"".join(meta)}</div>'
        '</div>'
        '<div class="btn-row">'
        f'{ready_chip}'
        '<a class="btn" href="/dataset/cases">← 返回用例浏览</a>'
        '<a class="btn" href="/dataset">评测集概览</a>'
        '</div></div>'
    )
    turns = ''.join(_dataset_turn_card(turn) for turn in detail.get('turns') or [])
    content = (
        f'{head}'
        f'{problem_html}'
        f'{turns}'
        f'{_dataset_case_notes_card(detail)}'
    )
    return render_page(f'用例 {case_id}', 'dataset', content, nonce=nonce, status=status)


# ------------------------------------------------------------------ compare page
def _compare_mode_badge(batch) -> str:
    label = batch.get('mode_label') or batch.get('mode') or '—'
    return f'<span class="badge">{esc(label)}</span>'


def _compare_remove_href(selection, name) -> str:
    rest = [item for item in selection if item != name]
    if not rest:
        return '/compare'
    return '/compare?batches=' + quote(','.join(rest), safe=',')


def _compare_selection_card(data) -> str:
    """选择器：当前选择回显（可移除）、已评分批次多选、粘贴名、一键填入与对比按钮。"""
    selection = data.get('selection') or []
    comparison = data.get('comparison')
    minimum = data.get('min_batches') or 2
    maximum = data.get('max_batches') or 6
    latest = (data.get('latest_formal') or {}).get('environments') or []
    latest_names = {entry.get('batch') for entry in latest if entry.get('batch')}

    chips = []
    for name in selection:
        chips.append(
            '<span class="compare-chip">'
            f'<span class="mono">{esc(name)}</span>'
            f'<a href="{esc(_compare_remove_href(selection, name))}" '
            f'aria-label="移除批次 {esc(name)}" title="移除">×</a></span>')
    count_text = (f'已选 {len(selection)} 个批次（{minimum}–{maximum} 个）' if selection
                  else f'还没有选择批次（请选择 {minimum}–{maximum} 个已评分批次）')
    chips_html = ('<div class="compare-chips" id="selection-chips">'
                  f'{"".join(chips)}<span>{esc(count_text)}</span></div>')

    options = []
    for candidate in data.get('candidates') or []:
        name = str(candidate.get('name') or '')
        checked = ' checked' if name in selection else ''
        latest_attr = ' data-latest-formal="1"' if name in latest_names else ''
        meta_parts = [candidate.get('dataset_version'), candidate.get('business_date'),
                      _short_time(candidate.get('scored_at'))]
        meta = ' · '.join(str(part) for part in meta_parts if part)
        options.append(
            '<label class="case-option compare-option">'
            f'<input type="checkbox" name="compare-batch" value="{esc(name)}"{checked}{latest_attr}>'
            f'<span class="cid mono">{esc(name)}</span>'
            f'{_source_badge(candidate)}'
            f'<span class="badge">{esc(candidate.get("mode_label") or candidate.get("mode") or "—")}</span>'
            f'{_partial_badge(candidate)}'
            f'<span class="muted">{esc(meta)}</span></label>')
    if options:
        picker = ('<div class="selection-grid compare-picker" id="compare-picker">'
                  f'{"".join(options)}</div>')
    else:
        picker = ('<div class="placeholder compare-empty">'
                  '还没有已评分批次（report.json）。先运行并评分一个批次后再来对比。</div>')

    paste = (
        '<div class="compare-paste-row">'
        '<label for="compare-names">或粘贴批次名（逗号分隔）</label>'
        '<input type="text" id="compare-names" name="compare-names" autocomplete="off" '
        'spellcheck="false" placeholder="例如：smoke-http,smoke-http-pool">'
        '<span class="muted">支持直达地址 <span class="mono">/compare?batches=...</span>，刷新后保持</span>'
        '</div>')
    controls = picker + paste
    if comparison is not None and options:
        controls = ('<details class="compare-picker-details"><summary>'
                    f'更改批次选择（{len(options)} 个已评分批次）</summary>{controls}</details>')
    sub_html = ('' if comparison is not None else
                '<div class="sub">已评分批次可多选（2–6 个）；「各环境最新正式批次」按下方环境列表填入。'
                '当前选择会回显在地址中，刷新或分享后保持。</div>')
    title_html = '' if comparison is not None else '<h2>选择批次</h2>'
    card_class = 'card compare-selection-compact' if comparison is not None else 'card'
    return (
        f'<section class="{card_class}">'
        f'{title_html}{sub_html}{chips_html}{controls}'
        '<div class="banner error compare-status" id="compare-status" role="status" hidden></div>'
        '</section>')


def _compare_batch_cards(batches) -> str:
    cards = []
    for batch in batches:
        name = str(batch.get('name') or '')
        quoted = quote(name, safe='')
        if batch.get('report_available'):
            name_html = f'<a class="mono" href="/batches/{esc(quoted)}/dashboard">{esc(name)}</a>'
        else:
            name_html = f'<span class="mono">{esc(name)}</span>'
        environment = batch.get('environment') or {}
        env_name = environment.get('name') or ''
        env_url = environment.get('base_url') or ''
        if env_name and env_url and env_name != env_url:
            env_html = f'{esc(env_name)}<div class="cell-sub mono">{esc(env_url)}</div>'
        else:
            env_html = f'<span class="mono">{esc(env_url or env_name or "—")}</span>'
        case_count = batch.get('case_count')
        expected_turns = batch.get('expected_turns')
        recorded_turns = batch.get('recorded_turns')
        turns_text = (f'{case_count if case_count is not None else "—"} 项用例 · '
                      f'{expected_turns if expected_turns is not None else "—"} 轮')
        if recorded_turns is not None and expected_turns is not None and recorded_turns != expected_turns:
            turns_text += f'（记录 {recorded_turns} 轮）'
        rows = (
            ('来源', _source_badge(batch)),
            ('模式', _compare_mode_badge(batch)),
            ('环境', env_html),
            ('评测集', esc(batch.get('dataset_version') or '—')),
            ('业务基准日', esc(batch.get('business_date') or '—')),
            ('评分时间', esc(_full_time(batch.get('scored_at')) or '—')),
            ('用例 / 轮数', esc(turns_text)),
        )
        kv = ''.join(f'<dt>{esc(label)}</dt><dd>{value}</dd>' for label, value in rows)
        cards.append(
            '<div class="compare-batch-card">'
            f'<div class="name">{name_html}{_compare_mode_badge(batch)}{_partial_badge(batch)}</div>'
            f'<dl class="kv">{kv}</dl></div>')
    return ('<section class="card"><h2>批次摘要</h2>'
            '<div class="sub">对比所选批次的模式、环境、评测集版本、业务基准日、评分时间与用例数。</div>'
            f'<div class="compare-cards">{"".join(cards)}</div></section>')


def _compare_verdict_banner(comparability) -> str:
    comparability = comparability or {}
    differences = comparability.get('differences') or []
    if comparability.get('comparable'):
        return (
            '<div class="compare-verdict ok" role="status">'
            '<span class="verdict-icon" aria-hidden="true">✓</span><div>'
            '<div class="verdict-title">口径一致，可直接比较</div>'
            '<div class="verdict-text">评测集版本与指纹、批次类型、用例集合、重复次数、业务基准日与报告完整性均一致；'
            '下方 7 项指标可直接横向比较。</div></div></div>')
    labels = '、'.join(item.get('label') or item.get('field') or '' for item in differences)
    return (
        '<div class="compare-verdict bad" role="alert">'
        '<span class="verdict-icon" aria-hidden="true">✗</span><div>'
        '<div class="verdict-title">不可直接比较</div>'
        f'<div class="verdict-text">检测到 {len(differences)} 项口径差异（{esc(labels)}）。'
        '下方并排数值仅供排查，不能作为横向结论。</div></div></div>')


def _compare_comparability_card(comparability) -> str:
    comparability = comparability or {}
    checks = comparability.get('checks') or []
    differences = comparability.get('differences') or []
    check_items = []
    for check in checks:
        ok = bool(check.get('ok'))
        values = []
        for value in check.get('values') or []:
            display = str(value.get('display') or '')
            if check.get('field') == 'selected_cases' and '（' in display:
                display = display.split('（', 1)[0]
            values.append(f'{value.get("batch")}：{display}')
        check_items.append(
            f'<li class="{"ok" if ok else "bad"}">'
            f'<span class="mark {"ok" if ok else "fail"}" aria-hidden="true">{"✓" if ok else "✗"}</span>'
            f'<span class="check-label">{esc(check.get("label"))}</span>'
            f'<span class="check-values">{esc(" / ".join(values))}</span></li>')
    checks_html = f'<ul class="compare-checks">{"".join(check_items)}</ul>' if check_items else ''

    differences_html = ''
    if differences:
        names = [value.get('batch') for value in differences[0].get('values') or []]
        header = '<th>字段</th>' + ''.join(f'<th>{esc(name)}</th>' for name in names) + '<th>说明</th>'
        rows = []
        for item in differences:
            severity = item.get('severity')
            severity_html = ('<span class="badge critical">关键</span>' if severity == 'critical'
                             else '<span class="badge warn">提示</span>')
            cells = ''.join(
                f'<td class="diff-value">{esc(value.get("display"))}</td>'
                for value in item.get('values') or [])
            rows.append(
                '<tr>'
                f'<td class="field-cell">{severity_html} {esc(item.get("label"))}'
                f'<div class="cell-sub mono">{esc(item.get("field"))}</div></td>'
                f'{cells}'
                f'<td class="explain">{esc(item.get("explain"))}</td></tr>')
        differences_html = (
            '<div class="table-scroll compare-diff">'
            '<table class="data-table compare-diff-table">'
            f'<thead><tr>{header}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>')

    title = '可比性检查 · 全部一致' if comparability.get('comparable') else '可比性检查 · 差异明细'
    return (
        f'<section class="card"><h2>{title}</h2>'
        '<div class="sub">逐项对比评测集版本与指纹、批次类型、用例集合、重复次数、业务基准日、'
        '报告完整性与实际评测口径。</div>'
        f'{checks_html}{differences_html}</section>')


def _compare_metrics_card(metrics, batches) -> str:
    header_cells = []
    for batch in batches:
        header_cells.append(
            '<th class="num">'
            f'<span class="mono">{esc(batch.get("name"))}</span>'
            f'<div class="cell-sub">{esc(batch.get("mode_label") or "—")} · '
            f'{esc(batch.get("dataset_version") or "—")} {_partial_badge(batch)}</div></th>')
    rows = []
    for metric in metrics or []:
        cells = []
        for value in metric.get('values') or []:
            if metric.get('key') == 'latency':
                lines = ''.join(
                    f'<div class="lat-line">{esc(line)}</div>' for line in value.get('lines') or [])
                note = (f'<div class="metric-note">{esc(value.get("note"))}</div>'
                        if value.get('note') else '')
                body = lines if not value.get('missing') else '<span class="muted">—</span>'
                cells.append(f'<td class="num metric-cell">{body}{note}</td>')
            else:
                display = ('<span class="muted">—</span>' if value.get('missing')
                           else esc(value.get('display')))
                note = (f'<div class="metric-note">{esc(value.get("note"))}</div>'
                        if value.get('note') and not value.get('missing') else '')
                cells.append(f'<td class="num metric-cell">'
                             f'<span class="metric-value">{display}</span>{note}</td>')
        note = (f'<div class="metric-note">{esc(metric.get("note"))}</div>'
                if metric.get('note') else '')
        rows.append(
            f'<tr><td class="metric-label">{esc(metric.get("label"))}{note}</td>{"".join(cells)}</tr>')
    return (
        '<section class="card"><h2>7 项指标并排</h2>'
        '<div class="sub">数值直接取自各批次 report.json；每个指标使用各自的分母，时延按单轮 / 多轮每轮 / '
        '多轮整组分别统计均值、P50 与 P95。</div>'
        '<div class="table-scroll"><table class="data-table compare-table">'
        f'<thead><tr><th>指标</th>{"".join(header_cells)}</tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div></section>')


def _compare_category_table(group, batches) -> str:
    group = group or {}
    rows = group.get('rows') or []
    title = group.get('label') or '分类型结果'
    sub = ('SQL 目标按用例类型统计；分母为该类型的 SQL 目标数。' if group.get('key') == 'sql'
           else '按实际执行的工具路径统计；分母为该路径的实际轮次数。')
    if not rows:
        return (f'<div class="compare-cat"><h3>{esc(title)}</h3><div class="sub">{esc(sub)}</div>'
                '<div class="placeholder compare-empty">没有分类型数据。</div></div>')
    header = ('<th>类型</th>'
              + ''.join(f'<th class="num"><span class="mono">{esc(batch.get("name"))}</span></th>'
                        for batch in batches))
    body = []
    for row in rows:
        cells = []
        for value in row.get('values') or []:
            display = ('<span class="muted">—</span>' if value.get('missing')
                       else esc(value.get('display')))
            cells.append(f'<td class="num">{display}</td>')
        body.append(f'<tr><td>{esc(row.get("label"))}</td>{"".join(cells)}</tr>')
    return (
        f'<div class="compare-cat"><h3>{esc(title)}</h3><div class="sub">{esc(sub)}</div>'
        '<div class="table-scroll"><table class="data-table compare-table">'
        f'<thead><tr>{header}</tr></thead><tbody>{"".join(body)}</tbody></table></div></div>')


def _compare_environments_card(latest) -> str:
    latest = latest or {}
    environments = latest.get('environments') or []
    if not environments:
        return ('<section class="card"><h2>各环境最新正式批次</h2>'
                '<div class="sub">平台批次按环境登记分组，命令行批次按 transport 地址近似分组。</div>'
                '<div class="placeholder compare-empty">还没有可用于分组的批次。</div></section>')
    rows = []
    for environment in environments:
        name = environment.get('name') or '—'
        base_url = environment.get('base_url') or ''
        name_html = esc(name)
        if base_url and base_url != name:
            name_html += f'<div class="cell-sub mono">{esc(base_url)}</div>'
        batch = environment.get('batch')
        if batch:
            batch_html = (f'<a class="mono" href="/batches/{esc(quote(str(batch), safe=""))}/dashboard">'
                          f'{esc(batch)}</a>')
        else:
            batch_html = '<span class="badge warn">暂无正式批次</span>'
        batch_count = environment.get('batch_count') or 0
        formal_count = environment.get('formal_count') or 0
        rows.append(
            '<tr>'
            f'<td>{_source_badge(environment)}</td>'
            f'<td>{name_html}</td>'
            f'<td>{batch_html}</td>'
            f'<td class="nowrap">{esc(_full_time(environment.get("latest_formal_at")) or "—")}</td>'
            f'<td class="nowrap">共 {esc(batch_count)} 个（正式 {esc(formal_count)}）</td>'
            f'<td class="muted">{esc(environment.get("note") or "—")}</td></tr>')
    return (
        '<section class="card"><h2>各环境最新正式批次</h2>'
        '<div class="sub">平台批次按 environment（id / name / base_url）分组，命令行批次按 transport 地址近似；'
        '每组取最近一次 mode=formal 且已评分的批次，没有正式批次的环境明确标注。</div>'
        '<div class="table-scroll"><table class="data-table compare-env-table">'
        '<thead><tr><th>来源</th><th>环境</th><th>最近正式批次</th><th>最近正式批次时间</th>'
        '<th>批次</th><th>说明</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div>'
        f'<p class="hint">当前共 {esc(latest.get("count") or 0)} 个环境找到正式批次；'
        '点击页头「各环境最新正式批次」可一键填入选择器。</p></section>')


def _compare_warnings(warnings) -> str:
    warnings = [str(item) for item in (warnings or []) if item]
    if not warnings:
        return ''
    items = ''.join(f'<li>{esc(item)}</li>' for item in warnings)
    return ('<div class="banner warn" role="status"><span aria-hidden="true">▲</span><div>'
            '<div class="banner-title">对比提示</div>'
            f'<ul class="warning-list">{items}</ul></div></div>')


def render_compare(data, *, nonce, status=None):
    """批次对比页（CMP-01～CMP-03）：选择器、可比性检查、指标与分类型并排。"""
    data = data or {}
    comparison = data.get('comparison')
    notice = data.get('notice') or {}
    latest = data.get('latest_formal') or {}
    head = (
        '<div class="page-head">'
        '<div>'
        '<h2 class="page-title">批次对比</h2>'
        '<div class="muted">选择 2–6 个已评分批次并排查看 7 项指标与分类型结果；'
        '可比性检查会指出口径差异，地址可直接直达并刷新保持。</div>'
        '</div>'
        '<div class="btn-row">'
        '<button type="button" class="btn" id="latest-formal-btn" '
        'title="按各环境最近一次正式批次填入选择器">各环境最新正式批次</button>'
        '<button type="button" class="btn primary" id="compare-submit">对比所选批次</button>'
        '</div>'
        '</div>')
    notice_html = ''
    if notice.get('text'):
        css = 'error' if notice.get('kind') != 'warn' else 'warn'
        notice_html = (f'<div class="banner {css}" role="alert">'
                       f'<span aria-hidden="true">{"✗" if css == "error" else "▲"}</span>'
                       f'<div>{esc(notice.get("text"))}</div></div>')

    sections = [head, notice_html, _compare_selection_card(data)]
    if comparison:
        comparability = comparison.get('comparability') or {}
        sections.append(_compare_warnings(comparison.get('warnings')))
        sections.append(_compare_verdict_banner(comparability))
        metrics_card = _compare_metrics_card(comparison.get('metrics') or [],
                                             comparison.get('batches') or [])
        comparability_card = _compare_comparability_card(comparability)
        if comparability.get('comparable'):
            sections.append(metrics_card)
            sections.append(comparability_card)
        else:
            sections.append(comparability_card)
            sections.append(metrics_card)
        categories = comparison.get('categories') or {}
        sections.append(
            '<section class="card"><h2>分类型结果并排</h2>'
            '<div class="sub">SQL 分类型与路由分路径各用各自分母；缺失类型显示 —。</div>'
            '<div class="compare-cat-grid">'
            f'{_compare_category_table(categories.get("sql"), comparison.get("batches") or [])}'
            f'{_compare_category_table(categories.get("routing"), comparison.get("batches") or [])}'
            '</div></section>')
        sections.append(_compare_batch_cards(comparison.get('batches') or []))
    else:
        sections.append(
            '<section class="card"><h2>并排对比</h2>'
            '<div class="sub">选择 2–6 个已评分批次后，这里显示指标、分类型结果与可比性检查。</div>'
            '<div class="placeholder"><strong>还没有开始对比</strong>'
            '从上方勾选批次后点击「对比所选批次」，或点击「各环境最新正式批次」一键填入。</div>'
            '</section>')
    sections.append(_compare_environments_card(latest))
    sections.append(
        '<p class="data-note">数据来自各批次的 <span class="mono">report.json</span> 与 '
        '<span class="mono">batch.json</span>；本页只读，不修改运行记录与批次状态。'
        '命令行批次的环境按 transport 地址近似分组。</p>')
    content = ''.join(section for section in sections if section)
    content += f'<script nonce="{esc(nonce)}">{_COMPARE_JS}</script>'
    return render_page('批次对比', 'compare', content, nonce=nonce, status=status)


# 批次对比：勾选 / 粘贴批次名 → 组合 2–6 个后跳转 /compare?batches=...；一键填入各环境最新正式批次。
_COMPARE_JS = r"""
(function () {
  'use strict';
  var statusBox = document.getElementById('compare-status');
  var namesInput = document.getElementById('compare-names');
  var submitBtn = document.getElementById('compare-submit');
  var latestBtn = document.getElementById('latest-formal-btn');
  var boxes = Array.prototype.slice.call(document.querySelectorAll('input[name="compare-batch"]'));
  if (!submitBtn && !latestBtn) return;
  function show(message, ok) {
    if (!statusBox) return;
    statusBox.hidden = false;
    statusBox.className = 'banner compare-status ' + (ok ? 'ok' : 'error');
    statusBox.textContent = message;
  }
  function selectedNames() {
    var picked = [];
    boxes.forEach(function (box) {
      if (box.checked && box.value && picked.indexOf(box.value) < 0) picked.push(box.value);
    });
    if (namesInput && namesInput.value.trim()) {
      namesInput.value.split(/[,，\s]+/).forEach(function (name) {
        name = name.trim();
        if (name && picked.indexOf(name) < 0) picked.push(name);
      });
    }
    return picked;
  }
  function openPicker() {
    var picker = document.getElementById('compare-picker');
    var details = picker ? picker.closest('details') : null;
    if (details) details.open = true;
  }
  if (latestBtn) latestBtn.addEventListener('click', function () {
    openPicker();
    boxes.forEach(function (box) {
      box.checked = box.getAttribute('data-latest-formal') === '1';
    });
    if (namesInput) namesInput.value = '';
    var picked = selectedNames();
    if (picked.length >= 2) {
      show('已填入各环境最新正式批次：' + picked.join('、') + '。点「对比所选批次」查看。', true);
    } else if (picked.length === 1) {
      show('当前只有 1 个环境找到正式批次（' + picked[0] + '），至少需要 2 个才能对比。', '');
    } else {
      show('当前没有找到任何环境的正式批次，无法填入。', '');
    }
  });
  if (submitBtn) submitBtn.addEventListener('click', function () {
    var picked = selectedNames();
    if (picked.length < 2) {
      show('请至少选择 2 个批次（当前 ' + picked.length + ' 个）。', '');
      return;
    }
    if (picked.length > 6) {
      show('最多支持 6 个批次同时对比（当前 ' + picked.length + ' 个）。', '');
      return;
    }
    window.location.assign('/compare?batches=' + picked.map(encodeURIComponent).join(','));
  });
  if (namesInput && submitBtn) namesInput.addEventListener('keydown', function (event) {
    if (event.key === 'Enter') {
      event.preventDefault();
      submitBtn.click();
    }
  });
})();
"""


# ------------------------------------------------------------------ page scripts (CSP nonce)
# 评测集冻结：二次确认 → POST /api/dataset/freeze → 轮询 GET /api/dataset 的任务状态。
_DATASET_FREEZE_JS = r"""
(function () {
  'use strict';
  var panel = document.getElementById('freeze-panel');
  var btn = document.getElementById('btn-freeze');
  if (!panel || !btn) return;
  var statusUrl = panel.getAttribute('data-status-url') || '/api/dataset';
  var freezeUrl = panel.getAttribute('data-freeze-url') || '/api/dataset/freeze';
  var confirmBox = document.getElementById('freeze-confirm');
  var confirmBtn = document.getElementById('btn-freeze-confirm');
  var cancelBtn = document.getElementById('btn-freeze-cancel');
  var statusBox = document.getElementById('freeze-status');
  var errorBox = document.getElementById('page-error');
  var polling = false;
  function showError(message) {
    if (!errorBox) return;
    errorBox.textContent = message;
    errorBox.hidden = false;
  }
  function clearError() {
    if (!errorBox) return;
    errorBox.hidden = true;
    errorBox.textContent = '';
  }
  function request(method, url, payload) {
    var options = { method: method, credentials: 'same-origin', headers: { 'X-Evalweb': '1' } };
    if (payload !== undefined) {
      options.headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(payload);
    }
    return fetch(url, options).then(function (response) {
      return response.text().then(function (text) {
        var data = {};
        try { data = JSON.parse(text); } catch (e) { data = {}; }
        if (!response.ok) {
          var error = data && data.error;
          var message = (error && error.message) ? error.message : ('请求失败：HTTP ' + response.status);
          throw new Error(message);
        }
        return data;
      });
    }, function () {
      throw new Error('无法连接平台服务，请确认服务仍在运行');
    });
  }
  function renderJob(job) {
    if (!statusBox) return;
    if (!job) { statusBox.hidden = true; return; }
    statusBox.hidden = false;
    statusBox.textContent = '';
    var name = document.createElement('b');
    name.textContent = '冻结任务 #' + (job.id === undefined ? '—' : job.id);
    statusBox.appendChild(name);
    var progress = job.progress || {};
    var message = progress.message || job.message || '任务处理中';
    statusBox.appendChild(document.createTextNode(
      ' · ' + (job.status_label || job.status || '处理中') + ' · ' + message));
  }
  function disableFreeze() {
    btn.disabled = true;
    btn.textContent = '冻结中…';
  }
  function poll() {
    if (polling) return;
    polling = true;
    request('GET', statusUrl).then(function (data) {
      var job = (data.dataset || {}).freeze_job;
      renderJob(job);
      if (!job) { polling = false; return; }
      if (job.status === 'succeeded') {
        statusBox.appendChild(document.createTextNode(' · 完成，正在刷新页面…'));
        setTimeout(function () { window.location.reload(); }, 900);
        return;
      }
      if (job.status === 'failed' || job.status === 'cancelled' || job.status === 'interrupted') {
        showError('冻结任务未成功：' + (job.message || job.status));
        polling = false;
        btn.disabled = false;
        btn.textContent = '冻结评测集';
        return;
      }
      polling = false;
      setTimeout(poll, 1500);
    }).catch(function (error) {
      showError(error.message);
      polling = false;
      setTimeout(poll, 3000);
    });
  }
  btn.addEventListener('click', function () {
    if (btn.disabled) return;
    clearError();
    if (confirmBox) confirmBox.hidden = false;
    if (confirmBtn) confirmBtn.focus();
  });
  if (cancelBtn) cancelBtn.addEventListener('click', function () {
    if (confirmBox) confirmBox.hidden = true;
  });
  if (confirmBtn) confirmBtn.addEventListener('click', function () {
    clearError();
    confirmBtn.disabled = true;
    confirmBtn.textContent = '提交中…';
    request('POST', freezeUrl).then(function (data) {
      if (confirmBox) confirmBox.hidden = true;
      disableFreeze();
      renderJob(data.job || null);
      poll();
    }).catch(function (error) {
      showError(error.message);
      if (confirmBox) confirmBox.hidden = true;
    }).then(function () {
      confirmBtn.disabled = false;
      confirmBtn.textContent = '确认冻结';
    });
  });
  if (panel.getAttribute('data-freezing') === '1') {
    disableFreeze();
    poll();
  }
})();
"""

# 用例浏览：筛选变化与搜索提交都走地址栏查询串（不使用表单提交，符合 CSP form-action 'none'）。
_DATASET_CASES_JS = r"""
(function () {
  'use strict';
  var form = document.getElementById('case-filter');
  if (!form) return;
  var category = document.getElementById('filter-category');
  var subcategory = document.getElementById('filter-subcategory');
  var keyword = document.getElementById('filter-q');
  var base = form.getAttribute('data-base') || '/dataset/cases';
  function syncOptions() {
    if (!subcategory) return;
    var selected = category ? category.value : '';
    var options = subcategory.options;
    var keep = false;
    for (var i = 0; i < options.length; i++) {
      var option = options[i];
      var owner = option.getAttribute('data-category');
      var visible = !selected || !owner || owner === selected;
      option.disabled = !visible;
      if (option.selected && visible) keep = true;
    }
    if (!keep) subcategory.value = '';
  }
  function go() {
    var params = new URLSearchParams();
    if (category && category.value) params.set('category', category.value);
    if (subcategory && subcategory.value) params.set('subcategory', subcategory.value);
    if (keyword && keyword.value.trim()) params.set('q', keyword.value.trim());
    var limit = form.getAttribute('data-limit');
    if (limit) params.set('limit', limit);
    var query = params.toString();
    window.location.assign(base + (query ? '?' + query : ''));
  }
  form.addEventListener('submit', function (event) {
    event.preventDefault();
    go();
  });
  if (category) category.addEventListener('change', function () {
    syncOptions();
    go();
  });
  if (subcategory) subcategory.addEventListener('change', go);
  syncOptions();
})();
"""

# 进度条宽度由脚本设置（页面不使用 style 属性，符合 CSP style-src 'nonce-...'）。
_BATCH_PROGRESS_JS = r"""
(function () {
  var fills = document.querySelectorAll('.progress-fill[data-percent]');
  for (var i = 0; i < fills.length; i++) {
    var pct = parseFloat(fills[i].getAttribute('data-percent')) || 0;
    fills[i].style.width = Math.max(0, Math.min(100, pct)) + '%';
  }
})();
"""

# 发起批次页：模式切换、用例全选/清空、前置检查、提交；动态文本只用 textContent 写入。
_BATCH_NEW_JS = r"""
(function () {
  'use strict';
  var form = document.getElementById('batch-form');
  if (!form) return;
  var errorBox = document.getElementById('page-error');
  var submitBtn = document.getElementById('btn-submit');
  var precheckBtn = document.getElementById('btn-precheck');
  var caseBox = document.getElementById('case-selection');
  var formalNote = document.getElementById('formal-note');
  var panel = document.getElementById('check-panel');
  var summaryEl = document.getElementById('check-summary');
  var itemsEl = document.getElementById('check-items');
  var problemsEl = document.getElementById('check-problems');
  var timer = null;
  function byId(id) { return document.getElementById(id); }
  function showError(message) {
    if (!errorBox) return;
    errorBox.textContent = message;
    errorBox.hidden = false;
  }
  function clearError() {
    if (!errorBox) return;
    errorBox.hidden = true;
    errorBox.textContent = '';
  }
  function request(method, url, payload) {
    var options = { method: method, credentials: 'same-origin', headers: { 'X-Evalweb': '1' } };
    if (payload !== undefined) {
      options.headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(payload);
    }
    return fetch(url, options).then(function (response) {
      return response.text().then(function (text) {
        var data = {};
        try { data = JSON.parse(text); } catch (e) { data = {}; }
        if (!response.ok) {
          var error = data && data.error;
          var message = (error && error.message) ? error.message : ('请求失败：HTTP ' + response.status);
          throw new Error(message);
        }
        return data;
      });
    }, function () {
      throw new Error('无法连接平台服务，请确认服务仍在运行');
    });
  }
  function mode() {
    var checked = form.querySelector('input[name="mode"]:checked');
    return checked ? checked.value : 'formal';
  }
  function selectedCases() {
    var nodes = form.querySelectorAll('input[name="case"]:checked');
    var out = [];
    for (var i = 0; i < nodes.length; i++) out.push(nodes[i].value);
    return out;
  }
  function payload() {
    return {
      name: byId('b-name').value,
      environment_id: byId('b-env').value,
      mode: mode(),
      selected_cases: mode() === 'debug' ? selectedCases() : null,
      repeat: byId('b-repeat').value,
      case_timeout_s: byId('b-timeout').value,
      review_random: byId('b-review').value,
      created_by: byId('b-created').value
    };
  }
  function syncMode() {
    var debug = mode() === 'debug';
    if (caseBox) caseBox.hidden = !debug;
    if (formalNote) formalNote.hidden = debug;
  }
  function renderCheck(check) {
    check = check || {};
    if (!panel) return;
    panel.hidden = false;
    summaryEl.className = 'banner ' + (check.ok ? 'ok' : 'error');
    summaryEl.textContent = '前置检查' + (check.ok ? '通过' : '未通过') +
      '（耗时 ' + (check.duration_ms || 0) + ' ms）：' + (check.summary || '');
    itemsEl.textContent = '';
    var items = check.items || [];
    for (var i = 0; i < items.length; i++) {
      var item = items[i] || {};
      var li = document.createElement('li');
      var mark = document.createElement('span');
      mark.className = 'mark ' + (item.ok ? 'ok' : 'fail');
      mark.setAttribute('aria-hidden', 'true');
      mark.textContent = item.ok ? '✓' : '✗';
      var label = document.createElement('span');
      label.className = 'check-label';
      label.textContent = item.label || '';
      var detail = document.createElement('span');
      detail.className = 'check-detail';
      detail.textContent = item.detail || '';
      li.appendChild(mark);
      li.appendChild(label);
      li.appendChild(detail);
      itemsEl.appendChild(li);
    }
    problemsEl.textContent = '';
    var problems = check.problems || [];
    if (problems.length) {
      var ul = document.createElement('ul');
      ul.className = 'problem-list';
      for (var j = 0; j < problems.length; j++) {
        var p = document.createElement('li');
        p.textContent = problems[j];
        ul.appendChild(p);
      }
      problemsEl.appendChild(ul);
    }
    var warnings = check.warnings || [];
    if (warnings.length) {
      var ul2 = document.createElement('ul');
      ul2.className = 'warning-list';
      for (var k = 0; k < warnings.length; k++) {
        var w = document.createElement('li');
        w.textContent = warnings[k];
        ul2.appendChild(w);
      }
      problemsEl.appendChild(ul2);
    }
  }
  function runPrecheck() {
    if (!byId('b-env') || !byId('b-env').value) return;
    if (precheckBtn) {
      precheckBtn.disabled = true;
      precheckBtn.textContent = '检查中…';
    }
    clearError();
    request('POST', '/api/batches/precheck', payload()).then(function (data) {
      renderCheck(data.check || {});
    }).catch(function (error) {
      showError(error.message);
    }).then(function () {
      if (precheckBtn) {
        precheckBtn.disabled = false;
        precheckBtn.textContent = '执行前置检查';
      }
    });
  }
  function schedulePrecheck() {
    if (timer) clearTimeout(timer);
    timer = setTimeout(runPrecheck, 400);
  }
  function casesOf(category) {
    var all = form.querySelectorAll('input[name="case"]');
    var out = [];
    for (var i = 0; i < all.length; i++) {
      if (all[i].getAttribute('data-category') === category) out.push(all[i]);
    }
    return out;
  }
  form.addEventListener('change', function (event) {
    var target = event.target;
    if (!target) return;
    if (target.name === 'mode') { syncMode(); schedulePrecheck(); }
    else if (target.id === 'b-env') { schedulePrecheck(); }
  });
  if (precheckBtn) {
    precheckBtn.addEventListener('click', function (event) {
      if (event) event.preventDefault();
      runPrecheck();
    });
  }
  document.addEventListener('click', function (event) {
    var target = event.target;
    if (!target || !target.closest) return;
    var button = target.closest('button[data-select-all], button[data-clear]');
    if (!button) return;
    var category = button.getAttribute('data-select-all') || button.getAttribute('data-clear');
    var checked = button.hasAttribute('data-select-all');
    var nodes = casesOf(category);
    for (var i = 0; i < nodes.length; i++) nodes[i].checked = checked;
  });
  form.addEventListener('submit', function (event) {
    event.preventDefault();
    clearError();
    if (mode() === 'debug' && selectedCases().length === 0) {
      showError('调试批次必须选择至少一个用例');
      return;
    }
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.textContent = '提交中…';
    }
    request('POST', '/api/batches', payload()).then(function (data) {
      var batch = data.batch || {};
      if (batch.status === 'refused') {
        renderCheck(data.check || batch.check || {});
        showError('前置检查未通过：批次已记录为「拒绝执行」，没有提交任何执行任务。');
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.textContent = '发起批次';
        }
        if (batch.name && problemsEl) {
          var line = document.createElement('p');
          line.className = 'hint';
          var link = document.createElement('a');
          link.href = '/batches/' + encodeURIComponent(batch.name);
          link.textContent = '查看拒绝执行的批次记录：' + batch.name;
          line.appendChild(link);
          problemsEl.appendChild(line);
        }
        return;
      }
      window.location.href = '/batches/' + encodeURIComponent(batch.name || '');
    }).catch(function (error) {
      if (submitBtn) {
        submitBtn.disabled = false;
        submitBtn.textContent = '发起批次';
      }
      showError(error.message);
    });
  });
  syncMode();
  if (byId('b-env') && byId('b-env').value) runPrecheck();
})();
"""

# 批次详情页：执行中/评分中每 3 秒轮询局部更新进度与日志；状态变化后整页刷新；操作按钮走同源接口。
_BATCH_DETAIL_JS = r"""
(function () {
  'use strict';
  var root = document.getElementById('batch-page');
  if (!root) return;
  var name = root.getAttribute('data-batch') || '';
  var initialStatus = root.getAttribute('data-status') || '';
  var active = ['queued', 'running', 'scoring'];
  var errorBox = document.getElementById('page-error');
  var fill = document.getElementById('progress-fill');
  var progressText = document.getElementById('progress-text');
  var messageEl = document.getElementById('progress-message');
  var logBox = document.getElementById('batch-logs');
  function showError(message) {
    if (!errorBox) return;
    errorBox.textContent = message;
    errorBox.hidden = false;
  }
  function apply(batch) {
    var progress = batch.progress || {};
    var pct = parseFloat(progress.percent) || 0;
    if (fill) fill.style.width = Math.max(0, Math.min(100, pct)) + '%';
    if (progressText) {
      progressText.textContent = (progress.done || 0) + ' / ' + (progress.total || 0) + '（' + pct + '%）';
    }
    if (messageEl) messageEl.textContent = progress.message || '';
    if (logBox) logBox.textContent = (batch.logs || []).join('\n') || '（暂无执行日志）';
    if (batch.status && batch.status !== initialStatus) window.location.reload();
  }
  if (fill) {
    var initial = parseFloat(fill.getAttribute('data-percent')) || 0;
    fill.style.width = Math.max(0, Math.min(100, initial)) + '%';
  }
  function tick() {
    fetch('/api/batches/' + encodeURIComponent(name), {
      credentials: 'same-origin',
      headers: { 'X-Evalweb': '1', 'Accept': 'application/json' }
    }).then(function (response) {
      if (!response.ok) throw new Error('HTTP ' + response.status);
      return response.json();
    }).then(function (data) {
      if (data && data.batch) apply(data.batch);
    }).catch(function () { /* 轮询失败忽略，下一轮重试 */ });
    setTimeout(tick, 3000);
  }
  if (active.indexOf(initialStatus) >= 0) setTimeout(tick, 600);
  function refresh() { window.location.reload(); }
  function doAction(actionName) {
    var buttons = root.querySelectorAll('button[data-action]');
    for (var i = 0; i < buttons.length; i++) buttons[i].disabled = true;
    fetch('/api/batches/' + encodeURIComponent(name) + '/' + actionName, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'X-Evalweb': '1', 'Content-Type': 'application/json' }
    }).then(function (response) {
      return response.text().then(function (text) {
        var data = {};
        try { data = JSON.parse(text); } catch (e) { data = {}; }
        if (!response.ok) {
          var error = data && data.error;
          throw new Error((error && error.message) ? error.message : ('请求失败：HTTP ' + response.status));
        }
        return data;
      });
    }).then(function () {
      refresh();
    }).catch(function (error) {
      for (var j = 0; j < buttons.length; j++) buttons[j].disabled = false;
      showError(error.message);
    });
  }
  document.addEventListener('click', function (event) {
    var target = event.target;
    if (!target || !target.closest) return;
    var button = target.closest('button[data-action]');
    if (!button) return;
    var action = button.getAttribute('data-action');
    if (action === 'stop') {
      if (!window.confirm('停止后当前用例执行完成即停止；已完成部分保留，可续跑。确定停止？')) return;
      doAction('stop');
    } else if (action === 'cancel') {
      if (!window.confirm('取消排队中的批次？取消后不再执行。')) return;
      doAction('cancel');
    } else if (action === 'resume') {
      if (!window.confirm('续跑该批次？会跳过已完成轮次，未完成的多轮组整组重跑。')) return;
      doAction('resume');
    } else if (action === 'score') {
      if (!window.confirm('重新评分？会复用评分缓存，不重复调用评分模型。')) return;
      doAction('score');
    }
  });
})();
"""

# 人工复核详情页：表单校验、提交复核记录、轮询重新评分任务并在完成后刷新；动态文本只用 textContent 写入。
_REVIEW_DETAIL_JS = r"""
(function () {
  'use strict';
  var form = document.getElementById('review-form');
  if (!form) return;
  var errorBox = document.getElementById('page-error');
  var statusBox = document.getElementById('review-status');
  var submitBtn = document.getElementById('review-submit');
  var noteEl = document.getElementById('review-note');
  var reviewerEl = document.getElementById('review-reviewer');
  var counter = document.getElementById('review-counter');
  var batch = form.getAttribute('data-batch') || '';
  var target = form.getAttribute('data-target') || '';
  var detailUrl = '/api/batches/' + encodeURIComponent(batch) + '/reviews/' + encodeURIComponent(target);
  var timer = null;

  function showError(message) {
    if (!errorBox) return;
    errorBox.textContent = message;
    errorBox.hidden = false;
  }
  function clearError() {
    if (!errorBox) return;
    errorBox.hidden = true;
    errorBox.textContent = '';
  }
  function setStatus(message, kind) {
    if (!statusBox) return;
    statusBox.className = 'banner review-status' + (kind ? ' ' + kind : '');
    statusBox.textContent = message;
    statusBox.hidden = false;
  }
  function updateCounter() {
    if (counter && noteEl) counter.textContent = noteEl.value.length + ' / 500';
  }
  function checkedScore() {
    var nodes = form.querySelectorAll('input[name="score"]');
    for (var i = 0; i < nodes.length; i++) {
      if (nodes[i].checked) return nodes[i].value;
    }
    return '';
  }
  function request(method, url, payload) {
    var options = { method: method, credentials: 'same-origin',
                    headers: { 'X-Evalweb': '1', 'Accept': 'application/json' } };
    if (payload !== undefined) {
      options.headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(payload);
    }
    return fetch(url, options).then(function (response) {
      return response.text().then(function (text) {
        var data = {};
        try { data = JSON.parse(text); } catch (e) { data = {}; }
        if (!response.ok) {
          var error = data && data.error;
          var message = (error && error.message) ? error.message : ('请求失败：HTTP ' + response.status);
          throw new Error(message);
        }
        return data;
      });
    }, function () {
      throw new Error('无法连接平台服务，请确认服务仍在运行');
    });
  }
  function stopTimer() {
    if (timer) { window.clearTimeout(timer); timer = null; }
  }
  function poll(jobId, startedAt) {
    stopTimer();
    request('GET', detailUrl).then(function (data) {
      var job = data.job || {};
      var currentId = job.id ? Number(job.id) : 0;
      if (currentId && (!jobId || currentId >= jobId)) {
        if (job.status === 'succeeded') {
          setStatus('重新评分完成，正在刷新页面…', 'ok');
          window.setTimeout(function () { window.location.reload(); }, 600);
          return;
        }
        if (job.status === 'failed' || job.status === 'cancelled' || job.status === 'interrupted') {
          setStatus('复核已保存，但重新评分任务未完成（' + job.status + '）：' + (job.message || '') +
                    '。可刷新页面查看记录，或到批次详情重新评分。', 'error');
          if (submitBtn) submitBtn.disabled = false;
          return;
        }
        setStatus('复核已保存，重新评分中（任务 #' + currentId + '，' +
                  (job.status === 'running' ? '执行中' : '排队中') + '）…完成后自动刷新。', 'ok');
      }
      if (Date.now() - startedAt > 180000) {
        setStatus('复核已保存；重新评分仍在进行，可稍后在批次看板查看结果。', 'warn');
        if (submitBtn) submitBtn.disabled = false;
        return;
      }
      timer = window.setTimeout(function () { poll(jobId, startedAt); }, 1500);
    }).catch(function () {
      timer = window.setTimeout(function () { poll(jobId, startedAt); }, 3000);
    });
  }
  if (noteEl) {
    noteEl.addEventListener('input', updateCounter);
    updateCounter();
  }
  form.addEventListener('submit', function (event) {
    event.preventDefault();
    clearError();
    var score = checkedScore();
    if (!score) { showError('请选择 1–5 分的复核结论'); return; }
    var note = noteEl ? noteEl.value.trim() : '';
    var reviewer = reviewerEl ? reviewerEl.value.trim() : '';
    if (!note) {
      showError('请填写复核理由（必填）');
      if (noteEl) noteEl.focus();
      return;
    }
    if (!reviewer) {
      showError('请填写复核人姓名（必填）');
      if (reviewerEl) reviewerEl.focus();
      return;
    }
    if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = '提交中…'; }
    request('POST', '/api/batches/' + encodeURIComponent(batch) + '/reviews', {
      target_key: target,
      score: parseInt(score, 10),
      note: note,
      reviewer: reviewer
    }).then(function (data) {
      var jobId = data.job_id ? Number(data.job_id) : 0;
      if (!jobId) {
        setStatus('复核已保存，但自动重新评分任务提交失败：' +
                  (data.warning || '未知原因') + '。刷新页面可查看复核记录。', 'error');
        if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = '保存并重新评分'; }
        return;
      }
      setStatus('复核已保存（' + score + ' 分），正在重新评分（任务 #' + jobId + '）…完成后自动刷新。', 'ok');
      poll(jobId, Date.now());
    }).catch(function (error) {
      if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = '保存并重新评分'; }
      showError(error.message);
    });
  });
  var initialJobId = form.getAttribute('data-job-id') || '';
  var initialJobStatus = form.getAttribute('data-job-status') || '';
  if (initialJobId && (initialJobStatus === 'queued' || initialJobStatus === 'running')) {
    setStatus('重新评分任务 #' + initialJobId + ' 正在执行，完成后自动刷新…', 'ok');
    poll(Number(initialJobId), Date.now());
  }
})();
"""
