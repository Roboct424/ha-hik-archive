class HikArchivePanel extends HTMLElement {
  set hass(h) { this._hass = h; this._init(); }
  set panel(p) { this._panel = p; }
  set narrow(v) {}
  set route(v) {}
  connectedCallback() { if (this._hass) this._init(); }

  async _init() {
    if (this._built || !this._hass) return;
    this._built = true;
    this._selected = null;
    this.style.display = "block";
    this.style.width = "100%";
    this.style.height = "100%";
    this._render();
    await this._loadChannels();
  }

  _el(tag, css, text) {
    const e = document.createElement(tag);
    if (css) e.style.cssText = css;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  _render() {
    const root = this._el("div", "display:flex;flex-direction:column;height:100vh;box-sizing:border-box;background:var(--primary-background-color,#fff);color:var(--primary-text-color,#000);font:14px sans-serif;");
    // toolbar
    const bar = this._el("div", "display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:8px 12px;border-bottom:1px solid var(--divider-color,#ddd);background:var(--card-background-color,#fff);");
    this._ch = this._el("select", "padding:6px 8px;border:1px solid var(--divider-color,#ccc);border-radius:6px;background:var(--card-background-color,#fff);color:inherit;");
    this._date = this._el("input", "padding:6px 8px;border:1px solid var(--divider-color,#ccc);border-radius:6px;background:var(--card-background-color,#fff);color:inherit;");
    this._date.type = "date";
    const now = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    this._date.value = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
    this._searchBtn = this._el("button", "padding:6px 14px;border:0;border-radius:6px;background:var(--primary-color,#03a9f4);color:#fff;font-weight:600;cursor:pointer;", "Найти записи");
    this._searchBtn.onclick = () => this._search();
    this._status = this._el("span", "opacity:.8;", "");
    this._ffwarn = this._el("span", "color:#c62828;font-weight:600;display:none;", "ffmpeg не найден в контейнере HA — воспроизведение недоступно");
    bar.append(this._el("span", "font-weight:600;", "Канал:"), this._ch, this._el("span", "font-weight:600;", "Дата:"), this._date, this._searchBtn, this._status, this._ffwarn);
    root.appendChild(bar);

    const body = this._el("div", "display:flex;flex:1;min-height:0;");
    const left = this._el("div", "width:360px;min-width:280px;border-right:1px solid var(--divider-color,#ddd);overflow:auto;background:var(--card-background-color,#fff);");
    this._list = this._el("div", "", "");
    left.appendChild(this._list);
    const right = this._el("div", "flex:1;display:flex;flex-direction:column;min-width:0;padding:10px;gap:8px;");
    const ctrls = this._el("div", "display:flex;flex-wrap:wrap;align-items:center;gap:8px;");
    this._info = this._el("span", "font-weight:600;", "Выберите запись слева");
    this._offset = this._el("input", "width:90px;padding:5px 6px;border:1px solid var(--divider-color,#ccc);border-radius:6px;background:var(--card-background-color,#fff);color:inherit;");
    this._offset.type = "number";
    this._offset.min = "0";
    this._offset.step = "1";
    this._offset.value = "0";
    this._dur = this._el("select", "padding:5px 6px;border:1px solid var(--divider-color,#ccc);border-radius:6px;background:var(--card-background-color,#fff);color:inherit;");
    for (const [v, t] of [["60", "1 мин"], ["120", "2 мин"], ["300", "5 мин"], ["600", "10 мин"], ["1800", "30 мин"]]) {
      const o = document.createElement("option");
      o.value = v;
      o.textContent = t;
      if (v === "120") o.selected = true;
      this._dur.appendChild(o);
    }
    const playBtn = this._el("button", "padding:5px 12px;border:0;border-radius:6px;background:var(--primary-color,#03a9f4);color:#fff;font-weight:600;cursor:pointer;", "Показать фрагмент");
    playBtn.onclick = () => this._play();
    const dlBtn = this._el("button", "padding:5px 12px;border:1px solid var(--primary-color,#03a9f4);border-radius:6px;background:transparent;color:var(--primary-color,#03a9f4);font-weight:600;cursor:pointer;", "Скачать фрагмент");
    dlBtn.onclick = () => this._download();
    ctrls.append(this._info, this._el("span", "", "смещение, сек:"), this._offset, this._el("span", "", "длина:"), this._dur, playBtn, dlBtn);
    right.appendChild(ctrls);
    this._err = this._el("div", "color:#c62828;min-height:18px;", "");
    right.appendChild(this._err);
    this._video = this._el("video", "flex:1;width:100%;min-height:0;background:#000;border-radius:6px;");
    this._video.controls = true;
    this._video.playsInline = true;
    this._video.preload = "metadata";
    right.appendChild(this._video);
    body.append(left, right);
    root.appendChild(body);
    this.appendChild(root);
  }

  async _sign(path) {
    const res = await this._hass.callWS({ type: "auth/sign_path", path, expires: 3600 });
    return (res && res.path) ? res.path : path;
  }

  async _getJSON(path) {
    const sp = await this._sign(path);
    const r = await fetch(sp, { credentials: "same-origin" });
    const t = await r.text();
    if (!r.ok) throw new Error(t || `HTTP ${r.status}`);
    return JSON.parse(t);
  }

  async _loadChannels() {
    try {
      const d = await this._getJSON("/api/hik_archive/channels");
      this._ch.innerHTML = "";
      for (const c of d.channels || []) {
        const o = document.createElement("option");
        o.value = String(c.id);
        o.textContent = `${c.id} — ${c.name}`;
        this._ch.appendChild(o);
      }
      if (!d.ffmpeg) this._ffwarn.style.display = "inline";
      if ((d.channels || []).length) await this._search();
      else this._status.textContent = "Каналы не найдены";
    } catch (e) {
      this._err.textContent = "Ошибка загрузки каналов: " + e.message;
    }
  }

  _fmtTime(iso) {
    try {
      const d = new Date(iso);
      return d.toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" });
    } catch (e) { return iso; }
  }

  _fmtDur(sec) {
    sec = Math.max(0, Math.round(sec));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    return [h, m, s].map((x) => String(x).padStart(2, "0")).join(":");
  }

  async _search() {
    this._searchBtn.disabled = true;
    this._status.textContent = "Поиск…";
    this._err.textContent = "";
    this._list.innerHTML = "";
    this._selected = null;
    try {
      const ch = this._ch.value || "1";
      const date = this._date.value;
      const d = await this._getJSON(`/api/hik_archive/search?channel=${encodeURIComponent(ch)}&date=${encodeURIComponent(date)}`);
      const ms = d.matches || [];
      if (!ms.length) {
        this._list.appendChild(this._el("div", "padding:12px;opacity:.7;", "Записей за эту дату нет"));
        this._status.textContent = "0 записей";
        return;
      }
      this._status.textContent = `Найдено: ${ms.length}`;
      for (const m of ms) {
        const s = new Date(m.start).getTime();
        const e = new Date(m.end).getTime();
        const dur = Math.max(0, (e - s) / 1000);
        const row = this._el("div", "padding:10px 12px;border-bottom:1px solid var(--divider-color,#eee);cursor:pointer;");
        row.appendChild(this._el("div", "font-weight:600;", `${this._fmtTime(m.start)} — ${this._fmtTime(m.end).slice(-8)}`));
        row.appendChild(this._el("div", "opacity:.75;font-size:12px;", `длительность ${this._fmtDur(dur)} · трек ${m.track}`));
        row.onclick = () => {
          for (const c of this._list.children) c.style.background = "";
          row.style.background = "var(--secondary-background-color,#eef4fb)";
          this._selected = m;
          this._offset.value = "0";
          this._info.textContent = `Запись ${this._fmtTime(m.start)} — ${this._fmtTime(m.end)}`;
          this._play();
        };
        this._list.appendChild(row);
      }
    } catch (e) {
      this._err.textContent = "Ошибка поиска: " + e.message;
      this._status.textContent = "";
    } finally {
      this._searchBtn.disabled = false;
    }
  }

  _streamPath(download) {
    const m = this._selected;
    const offset = Math.max(0, parseInt(this._offset.value || "0", 10) || 0);
    const duration = parseInt(this._dur.value || "120", 10) || 120;
    const q = new URLSearchParams({
      track: m.track, name: m.name, size: m.size,
      seg_start: m.start_hik, seg_end: m.end_hik,
      offset: String(offset), duration: String(duration),
    });
    if (download) q.set("download", "1");
    return "/api/hik_archive/stream?" + q.toString();
  }

  async _play() {
    if (!this._selected) return;
    this._err.textContent = "";
    this._status.textContent = "Загрузка фрагмента…";
    try {
      const signed = await this._sign(this._streamPath(false));
      this._video.pause();
      this._video.removeAttribute("src");
      this._video.src = signed;
      this._video.load();
      this._video.onplaying = () => { this._status.textContent = "Воспроизведение"; };
      this._video.onerror = () => { this._status.textContent = ""; this._err.textContent = "Не удалось воспроизвести фрагмент (ошибка потока/ffmpeg)"; };
      const p = this._video.play();
      if (p && p.catch) p.catch(() => {});
    } catch (e) {
      this._status.textContent = "";
      this._err.textContent = "Ошибка: " + e.message;
    }
  }

  async _download() {
    if (!this._selected) return;
    try {
      const signed = await this._sign(this._streamPath(true));
      const a = document.createElement("a");
      a.href = signed;
      a.download = "";
      document.body.appendChild(a);
      a.click();
      a.remove();
    } catch (e) {
      this._err.textContent = "Ошибка скачивания: " + e.message;
    }
  }
}
if (!customElements.get("hik-archive-panel")) {
  customElements.define("hik-archive-panel", HikArchivePanel);
}
