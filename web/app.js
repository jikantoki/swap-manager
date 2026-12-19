"use strict";

const TOKEN = new URLSearchParams(location.search).get("token") || "";
const $ = (id) => document.getElementById(id);
const REFRESH_MS = 3000;

let state = null;          // 最新の /api/status
let selected = null;       // 選択中の容量（MiB）
let userPicked = false;    // ユーザーが自分で選んだか（自動更新で選択を変えないため）
let busy = false;
let lastSeq = 0;           // 結果を表示済みのジョブ番号

const ICONS = {
  info: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/></svg>',
  warn: '<svg viewBox="0 0 24 24"><path d="M12 9v4M12 17h.01"/><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/></svg>',
  ok: '<svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>',
  error: '<svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6 6 18"/></svg>',
  swap: '<svg viewBox="0 0 24 24"><path d="M4 8h14M14 4l4 4-4 4M20 16H6M10 12l-4 4 4 4"/></svg>',
  arrow: '<svg viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg>',
  check: '<svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>',
};

// ------------------------------------------------------------------ API
async function api(path, body) {
  const opt = { headers: { "X-Swap-Token": TOKEN } };
  if (body !== undefined) {
    opt.method = "POST";
    opt.headers["Content-Type"] = "application/json";
    opt.body = JSON.stringify(body);
  }
  const res = await fetch(path, opt);
  let data = {};
  try { data = await res.json(); } catch (_) { /* empty */ }
  return { status: res.status, data };
}

// -------------------------------------------------------------- format
function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function fmt(bytes) {
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let v = Number(bytes) || 0;
  let i = 0;
  while (Math.abs(v) >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  if (i === 0) return `${Math.round(v)} B`;
  return `${String(Number(v.toFixed(1)))} ${units[i]}`;
}
const MIB = 1024 * 1024;
function optLabel(mib) {
  if (mib === 0) return "オフ";
  return mib >= 1024 ? `${mib / 1024}GB` : `${mib}MB`;
}

// ---------------------------------------------------------------- theme
function setThemeButtons(theme) {
  document.documentElement.dataset.theme = theme;
  document.querySelectorAll(".theme-switch button").forEach((b) => {
    b.setAttribute("aria-checked", String(b.dataset.themeValue === theme));
  });
}
document.querySelectorAll(".theme-switch button").forEach((b) => {
  b.addEventListener("click", async () => {
    const theme = b.dataset.themeValue;
    setThemeButtons(theme);
    await api("/api/theme", { theme });
  });
});

// --------------------------------------------------------------- status
async function refresh() {
  let res;
  try { res = await api("/api/status"); } catch (_) { res = { status: 0 }; }
  if (res.status !== 200) {
    $("banners").innerHTML = banner("warn", "画面の読み込みに失敗しました", "アプリを起動し直してください。");
    return;
  }
  state = res.data;
  if (!userPicked) selected = defaultSelection();
  render();
  const job = state.job;
  if (job.running && !busy) { lastSeq = job.seq - 1; startBusy(job.size_mib); }
}

function defaultSelection() {
  const positive = state.options.filter((o) => o.size_mib > 0);
  if (state.managed_size_bytes != null) {
    const cur = state.managed_size_bytes / MIB;
    return positive.reduce((a, b) => (Math.abs(b.size_mib - cur) < Math.abs(a.size_mib - cur) ? b : a)).size_mib;
  }
  if (!state.entries.length) return 0;
  const rec = state.options.find((o) => o.recommended);
  return rec ? rec.size_mib : positive[positive.length - 1].size_mib;
}

function currentMib() {
  if (state.managed_size_bytes != null) {
    const cur = state.managed_size_bytes / MIB;
    const hit = state.options.find((o) => o.size_mib > 0 && Math.abs(o.size_mib - cur) / o.size_mib < 0.03);
    return hit ? hit.size_mib : null;
  }
  return state.entries.length || state.swapfile_exists ? null : 0;
}

function banner(kind, title, text) {
  return `<div class="banner ${kind}">${ICONS[kind === "warn" ? "warn" : "info"]}<div><b>${esc(title)}</b>${esc(text)}</div></div>`;
}

function render() {
  const s = state;
  setThemeButtons(s.theme);
  $("version").textContent = `v${s.app.version}`;
  $("banners").innerHTML = s.app.dry_run
    ? banner("info", "ドライランモード", "「適用する」を押しても、実行する手順を表示するだけで何も変更しません。")
    : "";

  // overview
  const total = s.total_size_bytes;
  const used = s.total_used_bytes;
  const pct = total ? Math.round((used / total) * 100) : 0;
  $("gauge").style.setProperty("--p", pct);
  $("gauge").classList.toggle("empty", !total);
  $("g-value").textContent = total ? `${pct}%` : "オフ";
  $("s-total").textContent = total ? fmt(total) : "なし";
  $("s-used").textContent = total ? fmt(used) : "—";
  $("s-mem").textContent = s.memory.total_bytes ? fmt(s.memory.total_bytes) : "—";
  $("s-avail").textContent = s.memory.total_bytes ? fmt(s.memory.available_bytes) : "—";

  // entries
  const list = $("entries");
  if (!s.entries.length) {
    list.innerHTML = "";
    if (!$("empty-msg")) list.insertAdjacentHTML("afterend", '<p class="empty-msg" id="empty-msg">スワップは有効になっていません。</p>');
  } else {
    const em = $("empty-msg");
    if (em) em.remove();
    list.innerHTML = s.entries.map((e) => {
      const r = e.size_bytes ? Math.min(100, (e.used_bytes / e.size_bytes) * 100) : 0;
      const editable = e.kind === "swapfile" && e.path === s.swapfile;
      return `<li class="entry">
        <div class="entry-top">
          <span class="entry-path">${esc(e.path)}</span>
          <span class="chip ${editable ? "" : "off"}">${esc(e.kind_label)}${editable ? "" : "・変更しません"}</span>
          <span class="entry-size">${fmt(e.used_bytes)} / ${fmt(e.size_bytes)}（${Math.round(r)}%）</span>
        </div>
        <div class="bar"><div class="bar-fill" style="width:${r.toFixed(1)}%"></div></div>
      </li>`;
    }).join("");
  }

  renderOptions();
  renderNotice();
  renderAction();
}

function renderOptions() {
  const cur = currentMib();
  const subs = { 0: "無効にする", 500: "最小限", 1024: "少なめ", 2048: "ふつう", 4096: "おすすめ" };
  $("options").innerHTML = state.options.map((o) => {
    const mib = o.size_mib;
    const value = mib === 0 ? "オフ" : mib >= 1024 ? `${mib / 1024}<small>GB</small>` : `${mib}<small>MB</small>`;
    return `<button type="button" class="opt" role="radio" data-mib="${mib}" aria-checked="${mib === selected}" ${busy ? "disabled" : ""}>
      ${o.recommended ? '<span class="opt-badge">推奨</span>' : ""}
      <span class="opt-check">${ICONS.check}</span>
      <span class="opt-value">${value}</span>
      <span class="opt-sub">${subs[mib] || ""}</span>
      ${mib === cur ? '<span class="opt-current">現在</span>' : ""}
    </button>`;
  }).join("");
  $("options").querySelectorAll(".opt").forEach((b) => {
    b.addEventListener("click", () => {
      selected = Number(b.dataset.mib);
      userPicked = true;
      renderOptions();
      renderNotice();
      renderAction();
    });
  });
}

function hasOffTarget() {
  return state.managed_size_bytes != null || state.swapfile_exists;
}

function notice() {
  const s = state;
  const sw = s.swapfile;
  const off = selected === 0;
  const kinds = new Set(s.entries.map((e) => e.kind));
  if (s.blocked_by_partition) {
    return off
      ? ["warn", `オフにする対象の ${sw} がありません。パーティションのスワップはこのアプリでは無効にしません。`]
      : ["warn", `パーティションのスワップが使われていて、${sw} がありません。パーティションのサイズ変更はこのアプリでは行わないため、容量は変更できません。`];
  }
  if (off && !hasOffTarget()) {
    if (kinds.has("partition") || kinds.has("zram")) {
      return ["warn", `オフにする対象の ${sw} がありません。パーティション／zram のスワップは無効にしません。`];
    }
    return ["info", `すでにオフです（${sw} はありません）。容量を選ぶと新しく作成できます。`];
  }
  if (off) return ["info", `適用すると ${sw} を無効にして、/etc/fstab の行とファイル自体を削除します。`];
  if (s.other_swapfiles.length) return ["info", `${sw} 以外のスワップファイル（${s.other_swapfiles.join(", ")}）は変更しません。`];
  if (!s.entries.length && !s.swapfile_exists) return ["info", `適用すると ${sw} を新しく作成して有効にします。`];
  return null;
}

function renderNotice() {
  const n = notice();
  const el = $("notice");
  if (!n) { el.classList.add("hidden"); return; }
  el.className = `notice ${n[0]}`;
  el.innerHTML = `${ICONS[n[0]]}<span>${esc(n[1])}</span>`;
}

function canApply() {
  if (!state || busy || !state.can_apply || selected == null) return false;
  if (selected === 0 && !hasOffTarget()) return false;
  if (selected !== 0 && selected === currentMib()) return false;
  return true;
}

function renderAction() {
  $("btn-apply").disabled = !canApply();
  $("btn-refresh").disabled = busy;
  const cur = currentMib();
  let text;
  if (state.blocked_by_partition) text = "この環境では容量を変更できません";
  else if (selected === cur && selected !== null) text = `<b>${optLabel(selected)}</b> は今の設定と同じです`;
  else if (selected === 0) text = "スワップを <b>オフ</b> にします";
  else text = `スワップを <b>${optLabel(selected)}</b> に変更します`;
  $("action-text").innerHTML = text;
}

// ---------------------------------------------------------------- modal
function modal({ icon = "info", danger = false, title, body, buttons }) {
  return new Promise((resolve) => {
    $("m-icon").innerHTML = ICONS[icon];
    $("m-icon").className = "m-icon" + (danger ? " danger" : "");
    $("m-title").textContent = title;
    $("m-body").innerHTML = body;
    const box = $("m-buttons");
    box.innerHTML = "";
    buttons.forEach((b) => {
      const el = document.createElement("button");
      el.type = "button";
      el.className = "btn " + (b.cls || "");
      el.textContent = b.label;
      el.addEventListener("click", () => { $("modal").classList.add("hidden"); resolve(b.value); });
      box.appendChild(el);
    });
    $("modal").classList.remove("hidden");
    const last = box.lastElementChild;
    if (last) last.focus();
  });
}

function list(items) {
  return items.length ? `<ul>${items.map((t) => `<li>${esc(t)}</li>`).join("")}</ul>` : "";
}

// ---------------------------------------------------------------- apply
async function onApply() {
  if (!canApply()) return;
  const sw = state.swapfile;
  const curMib = currentMib();
  const before = curMib != null ? optLabel(curMib) : state.managed_size_bytes != null ? fmt(state.managed_size_bytes) : "なし";
  const after = selected === 0 ? "オフ" : optLabel(selected);
  const change = `<div class="m-change"><span><small>今</small>${esc(before)}</span>${ICONS.arrow}<span><small>変更後</small>${esc(after)}</span></div>`;
  const dry = state.app.dry_run ? '<p class="m-note">※ ドライランモードのため、実際には何も変更しません。</p>' : "";
  let opts;
  if (selected === 0) {
    opts = {
      icon: "warn", danger: true, title: "スワップをオフにしますか？",
      body: change + list([
        `${sw} を無効にして、/etc/fstab の行を削除します（変更前は .bak に保存）`,
        `${sw} ファイル自体も削除します`,
        "パーティション／zram のスワップは無効にしません",
        "スワップをたくさん使っているときは、安全のため中止します",
      ]) + dry,
      buttons: [{ label: "キャンセル", value: false }, { label: "オフにする", value: true, cls: "danger" }],
    };
  } else {
    opts = {
      icon: "swap", title: "スワップの容量を変更しますか？",
      body: change + list([
        "管理者認証の画面が表示されます",
        "作り直している間、一時的にスワップが無効になります",
        "スワップをたくさん使っているときは、安全のため中止します",
        `/etc/fstab に ${sw} を登録するので、再起動後も有効です`,
      ]) + dry,
      buttons: [{ label: "キャンセル", value: false }, { label: "変更する", value: true, cls: "primary" }],
    };
  }
  if (!(await modal(opts))) return;
  const { status } = await api("/api/apply", { size_mib: selected });
  if (status === 409) {
    await modal({ icon: "warn", title: "処理の実行中です", body: "<p>前の処理が終わるまでお待ちください。</p>", buttons: [{ label: "OK", value: true, cls: "primary" }] });
    return;
  }
  if (status !== 202) {
    await modal({ icon: "error", danger: true, title: "開始できませんでした", body: `<p>エラー（${status}）が発生しました。</p>`, buttons: [{ label: "OK", value: true, cls: "primary" }] });
    return;
  }
  startBusy(selected);
}

function startBusy(mib) {
  busy = true;
  $("busy-title").textContent = mib === 0 ? "スワップをオフにしています" : `スワップを ${optLabel(mib)} に変更しています`;
  $("busy").classList.remove("hidden");
  renderOptions();
  renderAction();
  pollJob();
}

async function pollJob() {
  let job;
  try { job = (await api("/api/job")).data; } catch (_) { job = null; }
  if (!job || job.running) { setTimeout(pollJob, 700); return; }
  busy = false;
  $("busy").classList.add("hidden");
  userPicked = false;
  await refresh();
  if (job.seq > lastSeq && job.result) {
    lastSeq = job.seq;
    await showResult(job.result);
  }
}

async function showResult(r) {
  const ok = [{ label: "OK", value: true, cls: "primary" }];
  const warnings = r.warnings && r.warnings.length ? `<p class="m-note">注意</p>${list(r.warnings)}` : "";
  const steps = r.steps && r.steps.length ? `<details><summary class="m-note">実行した手順</summary>${list(r.steps)}</details>` : "";
  if (r.ok && r.dry_run) {
    await modal({ icon: "info", title: "ドライランの結果", body: `<p>何も変更していません。実行すると次の手順で処理します。</p>${list(r.steps || [])}${warnings}`, buttons: ok });
  } else if (r.ok && r.action === "off") {
    await modal({ icon: "ok", title: "スワップをオフにしました", body: `<p>${esc(state.swapfile)} を無効にして削除しました。</p>${warnings}${steps}`, buttons: ok });
  } else if (r.ok) {
    await modal({ icon: "ok", title: "スワップの容量を変更しました", body: `<p>${esc(state.swapfile)} を <b>${esc(r.size_label || "")}</b> にしました。再起動後もこの容量で使えます。</p>${warnings}${steps}`, buttons: ok });
  } else if (r.cancelled) {
    await modal({ icon: "info", title: "変更しませんでした", body: `<p>${esc(r.error)}</p>`, buttons: ok });
  } else {
    await modal({
      icon: "error", danger: true, title: "スワップの変更に失敗しました",
      body: `<p>${esc(r.error)}</p><p class="m-note">失敗したときは、できる限り元のスワップに戻しています。今の状態は「現在のスワップ」で確認してください。</p>${steps}`,
      buttons: ok,
    });
  }
}

// ----------------------------------------------------------------- init
$("btn-apply").addEventListener("click", onApply);
$("btn-refresh").addEventListener("click", () => { userPicked = false; refresh(); });
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("modal").classList.contains("hidden")) {
    const first = $("m-buttons").firstElementChild;
    if (first) first.click();
  }
});
refresh();
setInterval(() => { if (!busy && $("modal").classList.contains("hidden")) refresh(); }, REFRESH_MS);
