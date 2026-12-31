"use strict";
/*
 * pAI-Gifts Mini App — клиент без сборки.
 * Правила безопасности: данные из API выводятся только через textContent,
 * атрибуты задаются через setAttribute/свойства; картинки и ссылки — только https.
 * initData берётся из фрагмента адреса (так Telegram передаёт параметры запуска);
 * токен бота сюда не попадает и не нужен.
 */
(function () {
  const TON_NANO = 1000000000n;
  const TON_RE = /^\d{1,10}([.,]\d{1,9})?$/;
  const PERCENT_RE = /^\d+([.,]\d+)?$/;
  const MARKETS = ["MRKT", "TONNEL", "GETGEMS", "PORTALS", "THERMOS", "THERMOS_ONCHAIN"];
  const SCREENS = { search: "Поиск", compare: "Сравнение", filters: "Фильтры", scan: "Находки", status: "Статус" };
  const SCAN_LIMITATIONS = "Заявки на покупку (bid-orders) в Thermos недоступны для PORTALS — ориентир идёт на floor модели/фона/коллекции и следующий похожий лот на PORTALS. Невыставленные свежие улучшения (как в Gift Check AI) через открытый Thermos API недоступны. Цвет модели оценивается приближённо по иконке и не гарантирует визуальный «монохром» на 100%. Пары из канала @gifts_monochrome — ручная подборка; цены канала (часто GRAM) не используются как цены в TON, настоящие цены и floor берутся из Thermos.";
  const SCOPE_NOTE = "Цены выставления до вычета комиссий. История продаж не учтена. Данные могут быть из кэша. Ссылки только на t.me/nft.";
  const ERROR_CATEGORY = {
    source: "ошибка источника Thermos (следующая проверка повторит попытку)",
    delivery: "ошибка отправки уведомления",
  };

  const $ = (id) => document.getElementById(id);
  const state = {
    collection: "", model: "", backdrop: "", symbol: "",
    priceMin: "", priceMax: "", market: "", paused: false,
  };
  // Вкладка «Находки»: мультивыбор коллекций (до 10), все названия для
  // подсказок, последний результат и выбранный фильтр показа монохрома.
  const SCAN_MAX_COLLECTIONS = 10;
  const scanState = {
    collections: [], names: [], hits: [], monoFilter: "all", loading: false,
  };

  // -- запуск: параметры Telegram из фрагмента адреса ---------------------------
  // Telegram передаёт initData во фрагменте (#tgWebAppData=...). После перезагрузки
  // внутри WebView фрагмента может не быть — тогда берём копию из sessionStorage.
  // Хранилище может быть запрещено: все обращения к нему под try/catch.
  const LAUNCH_KEY = "pai-gifts-launch";

  function readLaunchFromHash() {
    const params = new URLSearchParams(location.hash.replace(/^#/, ""));
    return {
      initData: params.get("tgWebAppData") || "",
      theme: params.get("tgWebAppThemeParams") || "",
    };
  }

  function saveLaunch(launch) {
    try {
      sessionStorage.setItem(LAUNCH_KEY, JSON.stringify(launch));
    } catch (_error) { /* хранилище недоступно: работаем без копии */ }
  }

  function loadLaunch() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(LAUNCH_KEY) || "null");
      if (saved && typeof saved.initData === "string") {
        return { initData: saved.initData, theme: typeof saved.theme === "string" ? saved.theme : "" };
      }
    } catch (_error) { /* повреждённая или запрещённая запись — игнорируем */ }
    return { initData: "", theme: "" };
  }

  const fromHash = readLaunchFromHash();
  if (fromHash.initData) saveLaunch(fromHash);
  const launch = fromHash.initData ? fromHash : loadLaunch();
  const initData = launch.initData;
  const themeRaw = launch.theme;
  // Убираем данные запуска из адреса сразу после чтения (и копию уже сохранили).
  if (location.hash) history.replaceState(null, "", location.pathname + location.search);

  function applyTheme() {
    if (!themeRaw) return;
    let params;
    try { params = JSON.parse(themeRaw); } catch (_error) { return; }
    const map = {
      bg_color: "--bg", secondary_bg_color: "--surface-2", section_bg_color: "--surface",
      text_color: "--text", hint_color: "--hint", button_color: "--accent",
      button_text_color: "--accent-text", link_color: "--link",
    };
    for (const key of Object.keys(map)) {
      const value = params && params[key];
      if (typeof value === "string" && /^#[0-9a-fA-F]{6}$/.test(value)) {
        document.documentElement.style.setProperty(map[key], value);
      }
    }
  }

  // -- маленькие помощники DOM ---------------------------------------------------
  function h(tag, attrs, ...children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [key, value] of Object.entries(attrs)) {
        if (value === undefined || value === null || value === false) continue;
        if (key === "class") node.className = value;
        else if (key === "text") node.textContent = String(value);
        else if (key === "on") {
          for (const [eventName, fn] of Object.entries(value)) node.addEventListener(eventName, fn);
        } else if (key === "style") {
          for (const [prop, val] of Object.entries(value)) node.style.setProperty(prop, val);
        } else node.setAttribute(key, String(value));
      }
    }
    for (const child of children.flat()) {
      if (child === null || child === undefined || child === false) continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  }

  function isHttps(url) {
    return typeof url === "string" && url.length <= 2048 && /^https:\/\/\S+$/.test(url);
  }

  function thumb(url, label) {
    const box = h("div", { class: "thumb" });
    if (isHttps(url)) {
      const img = h("img", { alt: label, loading: "lazy", referrerpolicy: "no-referrer", decoding: "async" });
      img.addEventListener("error", () => { img.remove(); box.classList.add("thumb-empty"); });
      img.src = url;
      box.append(img);
    } else {
      box.classList.add("thumb-empty");
    }
    return box;
  }

  function formatTon(nano) {
    if (typeof nano !== "string" || !/^\d+$/.test(nano)) return "—";
    const value = BigInt(nano);
    const whole = value / TON_NANO;
    const frac = value % TON_NANO;
    if (frac === 0n) return whole.toString();
    return whole.toString() + "." + frac.toString().padStart(9, "0").replace(/0+$/, "");
  }

  function tonToNano(text) {
    const normalized = text.replace(",", ".");
    const [whole, fraction = ""] = normalized.split(".");
    return BigInt(whole) * TON_NANO + BigInt((fraction + "000000000").slice(0, 9));
  }

  function skeletons(count) {
    return Array.from({ length: count }, () => h("div", { class: "skeleton", "aria-hidden": "true" }));
  }

  function emptyState(title, text) {
    return h("div", { class: "empty" }, h("h3", { text: title }), h("p", { text: text }));
  }

  function copyButton(url) {
    return h("button", {
      class: "btn small", type: "button", text: "Скопировать ссылку",
      on: {
        click: () => {
          const clipboard = navigator.clipboard;
          if (!clipboard || !clipboard.writeText) { toast("Копирование недоступно в этом клиенте"); return; }
          clipboard.writeText(url).then(
            () => toast("Ссылка скопирована"),
            () => toast("Не удалось скопировать"),
          );
        },
      },
    });
  }

  // -- тост и шторка ---------------------------------------------------------------
  let toastTimer = 0;
  function toast(text) {
    const node = $("toast");
    node.textContent = text;
    node.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => node.classList.remove("show"), 2600);
  }

  function openSheet(title, nodes) {
    $("sheet-title").textContent = title;
    $("sheet-body").replaceChildren(...nodes);
    $("scrim").classList.remove("hidden");
    requestAnimationFrame(() => {
      $("scrim").classList.add("show");
      $("sheet").classList.add("open");
    });
    $("sheet").setAttribute("aria-hidden", "false");
  }

  function closeSheet() {
    $("scrim").classList.remove("show");
    $("sheet").classList.remove("open");
    $("sheet").setAttribute("aria-hidden", "true");
    setTimeout(() => $("scrim").classList.add("hidden"), 260);
  }

  // -- сеть ------------------------------------------------------------------------
  async function api(path, options) {
    const opts = options || {};
    const headers = { "X-Telegram-Init-Data": initData };
    const init = {
      method: opts.method || "GET",
      headers,
      cache: "no-store",
      credentials: "omit",
      referrerPolicy: "no-referrer",
    };
    if (opts.body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(opts.body);
    }
    let response;
    try {
      response = await fetch(path, init);
    } catch (_error) {
      throw new Error("Нет связи с сервером. Проверьте интернет и попробуйте ещё раз.");
    }
    let data = {};
    try { data = await response.json(); } catch (_error) { data = {}; }
    if (!response.ok) {
      const error = new Error(typeof data.error === "string" ? data.error : "Ошибка запроса");
      error.status = response.status;
      throw error;
    }
    return data;
  }

  // -- карточки лотов -----------------------------------------------------------------
  function lotCard(lot) {
    const title = lot.collection + (lot.number !== null && lot.number !== undefined ? " #" + lot.number : "");
    const sub = [lot.model, lot.backdrop, lot.symbol].filter(Boolean).join(" · ") || "атрибуты не указаны";
    const badges = [h("span", { class: "badge", text: lot.marketplace })];
    if (lot.rarity_per_mille !== null && lot.rarity_per_mille !== undefined) {
      badges.push(h("span", { class: "badge", text: "редкость " + lot.rarity_per_mille + "/1000" }));
    }
    const action = isHttps(lot.url)
      ? h("a", {
          class: "btn primary", href: lot.url, target: "_blank",
          rel: "noopener noreferrer", referrerpolicy: "no-referrer", text: "Открыть в Telegram",
        })
      : h("button", { class: "btn", type: "button", disabled: true, text: "Ссылки нет" });
    return h(
      "article", { class: "card" },
      thumb(lot.image_url, title),
      h("div", { class: "row" }, badges),
      h("div", { class: "card-title", text: title }),
      h("div", { class: "card-sub", text: sub }),
      h("div", { class: "price" }, lot.price_ton, h("small", { text: "TON" })),
      action,
    );
  }

  // -- строка поиска и чипы ----------------------------------------------------------
  function searchBody() {
    const body = { collection: state.collection };
    for (const key of ["model", "backdrop", "symbol"]) {
      if (state[key]) body[key] = state[key];
    }
    if (state.priceMin) body.price_min_ton = state.priceMin;
    if (state.priceMax) body.price_max_ton = state.priceMax;
    if (state.market) body.marketplace = state.market;
    return body;
  }

  function renderChips() {
    const labels = [];
    if (state.collection) labels.push("Коллекция: " + state.collection);
    if (state.model) labels.push("Модель: " + state.model);
    if (state.backdrop) labels.push("Фон: " + state.backdrop);
    if (state.symbol) labels.push("Символ: " + state.symbol);
    if (state.priceMin || state.priceMax) {
      labels.push("Цена: " + (state.priceMin || "0") + " – " + (state.priceMax || "∞") + " TON");
    }
    if (state.market) labels.push("Маркет: " + state.market);
    const chips = labels.length
      ? labels.map((text) => h("span", { class: "chip", text: text }))
      : [h("span", { class: "chip-empty", text: "Параметры не заданы — нажмите «Настроить поиск»." })];
    $("chips").replaceChildren(...chips);
  }

  async function runSearch() {
    const results = $("results");
    $("search-notes").replaceChildren();
    $("search-scope").textContent = SCOPE_NOTE;
    if (!state.collection) {
      results.replaceChildren(emptyState("Выберите коллекцию", "Нажмите «Настроить поиск» и укажите коллекцию."));
      return;
    }
    results.replaceChildren(...skeletons(4));
    try {
      const data = await api("/api/search", { method: "POST", body: searchBody() });
      const notes = [h("p", { text: "Найдено лотов: " + data.count + ". Показаны до " + data.limit + " самых дешёвых из проверенных (просмотрено " + data.viewed + ")." })];
      for (const note of data.notes || []) notes.push(h("p", { text: note }));
      $("search-notes").replaceChildren(...notes);
      if (!data.lots.length) {
        results.replaceChildren(emptyState("Ничего не найдено", "Ослабьте условия: уберите модель, фон или цену."));
      } else {
        results.replaceChildren(...data.lots.map(lotCard));
      }
    } catch (error) {
      results.replaceChildren(emptyState("Поиск не выполнен", error.message));
    }
  }

  // -- шторка поиска -----------------------------------------------------------------
  function field(label, id, attrs) {
    const input = h("input", Object.assign({ id: id, type: "text", autocomplete: "off", spellcheck: "false" }, attrs || {}));
    return h("label", { class: "field" }, label, input);
  }

  function fillDatalist(id, names) {
    $(id).replaceChildren(...names.map((name) => h("option", { value: name })));
  }

  async function loadAttributes(name) {
    if (!name) return;
    try {
      const data = await api("/api/collections/" + encodeURIComponent(name) + "/attributes");
      fillDatalist("model-list", data.models.map((item) => item.name));
      fillDatalist("backdrop-list", data.backdrops.map((item) => item.name));
      fillDatalist("symbol-list", data.symbols.map((item) => item.name));
      if (data.name) $("f-collection").value = data.name;
    } catch (error) {
      toast(error.message);
    }
  }

  function openSearchSheet() {
    const market = h("select", { id: "f-market" }, h("option", { value: "", text: "Все маркеты" }),
      MARKETS.map((name) => h("option", { value: name, text: name })));
    const nodes = [
      field("Коллекция", "f-collection", { list: "collection-list", placeholder: "например, Xmas Stocking", on: { change: (event) => loadAttributes(event.target.value.trim()) } }),
      field("Модель (необязательно)", "f-model", { list: "model-list" }),
      field("Фон (необязательно)", "f-backdrop", { list: "backdrop-list" }),
      field("Символ (необязательно)", "f-symbol", { list: "symbol-list" }),
      field("Цена от, TON", "f-min", { inputmode: "decimal", placeholder: "например, 5" }),
      field("Цена до, TON", "f-max", { inputmode: "decimal", placeholder: "например, 10.5" }),
      h("label", { class: "field" }, "Маркет", market),
      h("div", { class: "sheet-actions" },
        h("button", { class: "btn", type: "button", text: "Сбросить", on: { click: resetSearch } }),
        h("button", { class: "btn primary", type: "button", text: "Применить", on: { click: applySearch } })),
    ];
    openSheet("Параметры поиска", nodes);
    $("f-collection").value = state.collection;
    $("f-model").value = state.model;
    $("f-backdrop").value = state.backdrop;
    $("f-symbol").value = state.symbol;
    $("f-min").value = state.priceMin;
    $("f-max").value = state.priceMax;
    $("f-market").value = state.market;
  }

  function readPrice(text, label) {
    const value = text.trim();
    if (!value) return "";
    if (!TON_RE.test(value)) {
      throw new Error(label + ": число в TON, например 7.5 (до 9 знаков после точки)");
    }
    return value.replace(",", ".");
  }

  function applySearch() {
    try {
      const collection = $("f-collection").value.trim();
      const priceMin = readPrice($("f-min").value, "Цена от");
      const priceMax = readPrice($("f-max").value, "Цена до");
      if (priceMin && !priceMax) throw new Error("Укажите и «от», и «до», или ни одной границы");
      if (priceMin && priceMax && tonToNano(priceMin) > tonToNano(priceMax)) {
        throw new Error("Нижняя граница цены больше верхней");
      }
      state.collection = collection;
      state.model = $("f-model").value.trim();
      state.backdrop = $("f-backdrop").value.trim();
      state.symbol = $("f-symbol").value.trim();
      state.priceMin = priceMin;
      state.priceMax = priceMax;
      state.market = $("f-market").value;
    } catch (error) {
      toast(error.message);
      return;
    }
    closeSheet();
    renderChips();
    runSearch();
  }

  function resetSearch() {
    Object.assign(state, { collection: "", model: "", backdrop: "", symbol: "", priceMin: "", priceMax: "", market: "" });
    closeSheet();
    renderChips();
    runSearch();
  }

  // -- сравнение ---------------------------------------------------------------------
  function scaleBar(points) {
    const wrap = h("div", { class: "scale" }, h("div", { class: "scale-line" }));
    if (!points.length) return wrap;
    const values = points.map((point) => BigInt(point.nano));
    let min = values[0];
    let max = values[0];
    for (const value of values) {
      if (value < min) min = value;
      if (value > max) max = value;
    }
    const span = max - min;
    points.forEach((point, index) => {
      // Позиция — только для показа; сами числа берутся строками с сервера.
      const ratio = span === 0n ? 0 : Number(((values[index] - min) * 10000n) / span) / 100;
      const dotClass = point.label === "Floor коллекции" ? "scale-dot floor"
        : point.label === "Лучшая заявка" ? "scale-dot order" : "scale-dot";
      const dot = h("div", { class: dotClass });
      const label = h("div", { class: "scale-label", text: point.label });
      const value = h("div", { class: "scale-value", text: formatTon(point.nano) + " TON" });
      for (const node of [dot, label, value]) node.style.setProperty("left", ratio + "%");
      wrap.append(dot, label, value);
    });
    return wrap;
  }

  function buyOrderText(order) {
    if (!order) return "нет данных";
    if (order.status === "top") {
      const where = order.marketplace ? " (" + order.marketplace + ")" : "";
      return order.price_ton + " TON" + where + " — " + order.scope;
    }
    if (order.status === "levels_only") return "есть уровни заявок (" + order.levels + "), лучшая заявка не пришла";
    if (order.status === "none") return "заявок на покупку нет";
    if (order.status === "error") return "не удалось получить";
    return "нет данных";
  }

  async function runCompare() {
    const box = $("compare");
    $("compare-scope").textContent = SCOPE_NOTE;
    if (!state.collection) {
      box.replaceChildren(emptyState("Выберите коллекцию", "Сначала настройте поиск на вкладке «Поиск»."));
      return;
    }
    box.replaceChildren(...skeletons(2));
    try {
      const data = await api("/api/deal", { method: "POST", body: searchBody() });
      renderCompare(data);
    } catch (error) {
      box.replaceChildren(emptyState("Сравнение не выполнено", error.message));
    }
  }

  function renderCompare(data) {
    const box = $("compare");
    if (!data.found) {
      const message = h("div", { class: "summary", text: data.message });
      box.replaceChildren(emptyState("Сравнить пока нечего", ""), message);
      $("compare-scope").textContent = data.disclaimer + ". " + data.scope;
      return;
    }
    const subject = data.subject;
    const next = data.next_lot;
    const children = [];
    if (data.page_cap_hit) {
      children.push(h("div", { class: "warn", text: "Проверены не все лоты: достигнут лимит страниц. Дальше не смотрели, более дешёвый похожий лот может быть глубже." }));
    }
    for (const note of data.notes || []) children.push(h("p", { class: "muted small", text: note }));
    children.push(h("div", { class: "pair" }, lotCard(subject), next ? lotCard(next) : h("div", { class: "empty" }, h("h3", { text: "Нет второго лота" }), h("p", { text: "Сравнить не с чем." }))));

    const diffText = next
      ? (data.difference_percent === "0" ? "0% — цены равны" : data.difference_percent + "%")
      : "сравнить не с чем";
    children.push(h("div", { class: "stat" },
      h("h3", { text: "Разница" }),
      h("div", { class: "big-diff", text: diffText }),
      h("p", { class: "muted small", text: "Разница между ценами выставления следующего похожего лота и самого дешёвого." })));

    children.push(h("div", { class: "stat" },
      h("h3", { text: "Шкала цен" }),
      scaleBar(data.scale || [])));

    children.push(h("div", { class: "stat" },
      h("h3", { text: "Сравнение" }),
      h("dl", { class: "kv" },
        h("dt", { text: "Floor коллекции" }), h("dd", { text: data.floor ? data.floor.floor_ton + " TON" : "нет данных" }),
        h("dt", { text: "Заявка на покупку" }), h("dd", { text: buyOrderText(data.buy_order) }))));

    if (subject.url) {
      children.push(h("div", { class: "row" }, copyButton(subject.url)));
    }
    box.replaceChildren(...children);
    $("compare-scope").textContent = data.disclaimer + ". " + data.scope;
  }

  // -- фильтры -----------------------------------------------------------------------
  async function loadFilters() {
    const list = $("filters-list");
    list.replaceChildren(...skeletons(2));
    try {
      const data = await api("/api/filters");
      $("filters-count").textContent = "Сохранено " + data.count + " из " + data.limit;
      $("add-filter").disabled = data.count >= data.limit;
      if (!data.filters.length) {
        list.replaceChildren(emptyState("Фильтров пока нет", "Добавьте условия: бот и автоуведомления будут искать выгодные лоты."));
      } else {
        list.replaceChildren(...data.filters.map(filterItem));
      }
    } catch (error) {
      list.replaceChildren(emptyState("Фильтры недоступны", error.message));
    }
    $("filters-scope").textContent = SCOPE_NOTE;
  }

  function filterItem(item) {
    const names = [item.model, item.backdrop].filter(Boolean).join(" · ") || "любая модель и фон";
    const conditions = "разница от " + item.min_diff_percent + "%" + (item.max_price_ton ? ", до " + item.max_price_ton + " TON" : "");
    return h("div", { class: "list-item" },
      h("div", { class: "meta" },
        h("strong", { text: "ID=" + item.id + ": " + item.collection }),
        h("div", { class: "card-sub", text: names }),
        h("div", { class: "small muted", text: conditions })),
      h("button", { class: "btn ghost danger small", type: "button", text: "Удалить", on: { click: () => deleteFilter(item.id) } }));
  }

  async function deleteFilter(id) {
    try {
      await api("/api/filters/" + encodeURIComponent(String(id)), { method: "DELETE" });
      toast("Фильтр ID=" + id + " удалён");
      loadFilters();
    } catch (error) {
      toast(error.message);
    }
  }

  function openFilterSheet() {
    const nodes = [
      field("Коллекция", "f-fcollection", { list: "collection-list", placeholder: "например, Xmas Stocking", on: { change: (event) => loadFilterAttributes(event.target.value.trim()) } }),
      field("Модель (необязательно)", "f-fmodel", { list: "model-list" }),
      field("Фон (необязательно)", "f-fbackdrop", { list: "backdrop-list" }),
      field("Цена до, TON (необязательно)", "f-fmax", { inputmode: "decimal", placeholder: "например, 8" }),
      field("Минимальная разница, %", "f-fpercent", { inputmode: "decimal", value: "10" }),
      h("p", { class: "muted small", text: "Разница — от 0 до 99 процентов (больше 0). По умолчанию 10." }),
      h("div", { class: "sheet-actions" },
        h("button", { class: "btn", type: "button", text: "Отмена", on: { click: closeSheet } }),
        h("button", { class: "btn primary", type: "button", text: "Сохранить", on: { click: saveFilter } })),
    ];
    openSheet("Новый фильтр", nodes);
  }

  async function loadFilterAttributes(name) {
    if (!name) return;
    try {
      const data = await api("/api/collections/" + encodeURIComponent(name) + "/attributes");
      fillDatalist("model-list", data.models.map((item) => item.name));
      fillDatalist("backdrop-list", data.backdrops.map((item) => item.name));
      if (data.name) $("f-fcollection").value = data.name;
    } catch (error) {
      toast(error.message);
    }
  }

  async function saveFilter() {
    const collection = $("f-fcollection").value.trim();
    const maxPrice = $("f-fmax").value.trim();
    const percent = $("f-fpercent").value.trim();
    if (!collection) { toast("Укажите коллекцию"); return; }
    if (maxPrice && !TON_RE.test(maxPrice)) { toast("Цена до: число в TON, например 8"); return; }
    if (!PERCENT_RE.test(percent)) { toast("Разница: число процентов, например 10"); return; }
    const body = { collection: collection, min_diff_percent: percent.replace(",", ".") };
    const model = $("f-fmodel").value.trim();
    const backdrop = $("f-fbackdrop").value.trim();
    if (model) body.model = model;
    if (backdrop) body.backdrop = backdrop;
    if (maxPrice) body.max_price_ton = maxPrice.replace(",", ".");
    try {
      const data = await api("/api/filters", { method: "POST", body: body });
      closeSheet();
      toast("Фильтр сохранён: ID=" + data.filter.id);
      loadFilters();
    } catch (error) {
      toast(error.message);
    }
  }

  async function runManualCheck() {
    const button = $("check-now");
    const box = $("check-results");
    button.disabled = true;
    box.replaceChildren(...skeletons(1));
    try {
      const data = await api("/api/filters/check", { method: "POST" });
      const children = [h("div", { class: "summary", text: data.summary })];
      for (const deal of data.deals) {
        children.push(h("div", { class: "pair" }, lotCard(deal.subject), lotCard(deal.next_lot)));
      }
      box.replaceChildren(...children);
      if (!data.deals.length) toast("Новых выгодных лотов нет");
    } catch (error) {
      box.replaceChildren(emptyState("Проверка не выполнена", error.message));
      toast(error.message);
    } finally {
      button.disabled = false;
    }
  }

  // -- находки PORTALS -------------------------------------------------------------------
  function gemPillClass(reason) {
    const text = String(reason || "");
    if (text.indexOf("монохром") >= 0) return "badge gem-mono";
    if (text.indexOf("редк") >= 0) return "badge gem-rare";
    if (text.indexOf("номер") >= 0) return "badge gem-number";
    if (text.indexOf("floor") >= 0) return "badge gem-floor";
    return "badge gem-dark";
  }

  function monoSourceLine(hit) {
    const source = hit.monochrome_source;
    const seen = hit.curated_seen_count || (hit.monochrome_combo && hit.monochrome_combo.seen_count) || 0;
    if (source === "curated_monochrome" || hit.curated_monochrome === true) {
      const suffix = seen > 1 ? " · пара встречалась " + seen + " раз" : "";
      return h("div", { class: "mono-source curated", text: "Монохром: @gifts_monochrome (ручная подборка)" + suffix });
    }
    if (source === "color_match" || hit.color_match_monochrome === true || hit.monochrome === true) {
      return h("div", { class: "mono-source", text: "Монохром: цвет иконки (приближённо)" });
    }
    if (source === "fallback" || hit.monochrome_fallback === true) {
      return h("div", { class: "mono-source", text: "Монохром-кандидат: цвет иконки не проверен (приближённо)" });
    }
    return null;
  }

  function monoFilterMatches(hit, filter) {
    if (filter === "curated") {
      return hit.monochrome_source === "curated_monochrome" || hit.curated_monochrome === true;
    }
    if (filter === "color") {
      return hit.monochrome_source === "color_match";
    }
    return true;
  }

  function applyMonoFilter() {
    const results = $("scan-results");
    const visible = scanState.hits.filter((hit) => monoFilterMatches(hit, scanState.monoFilter));
    const counter = $("scan-mono-visible");
    if (counter) {
      counter.textContent = scanState.hits.length
        ? "Показано " + visible.length + " из " + scanState.hits.length
        : "";
    }
    if (!scanState.hits.length) return;
    if (!visible.length) {
      const label = scanState.monoFilter === "curated" ? "@gifts_monochrome" : "цвету иконки";
      results.replaceChildren(emptyState(
        "По этому фильтру ничего нет",
        "В последнем скане нет находок с монохромом по " + label + ". Выберите «Все», чтобы увидеть остальные.",
      ));
      return;
    }
    results.replaceChildren(...visible.map(scanCard));
  }

  function scanCard(hit) {
    const title = hit.collection + (hit.number !== null && hit.number !== undefined ? " #" + hit.number : "");
    const sub = [hit.model, hit.backdrop, hit.symbol].filter(Boolean).join(" · ") || "атрибуты не указаны";
    const badges = [h("span", { class: "badge", text: hit.marketplace })];
    for (const reason of hit.reasons || []) {
      badges.push(h("span", { class: gemPillClass(reason), text: reason }));
    }
    const floorParts = [];
    if (hit.model_floor_ton) {
      floorParts.push("floor модели " + hit.model_floor_ton + " TON" + (hit.model_floor_discount_percent ? " (-" + hit.model_floor_discount_percent + "%)" : ""));
    }
    if (hit.backdrop_floor_ton) {
      floorParts.push("floor фона " + hit.backdrop_floor_ton + " TON" + (hit.backdrop_floor_discount_percent ? " (-" + hit.backdrop_floor_discount_percent + "%)" : ""));
    }
    const action = isHttps(hit.url)
      ? h("a", {
          class: "btn primary", href: hit.url, target: "_blank",
          rel: "noopener noreferrer", referrerpolicy: "no-referrer", text: "Открыть в Telegram",
        })
      : h("button", { class: "btn", type: "button", disabled: true, text: "Ссылки нет" });
    const children = [
      thumb(hit.image_url, title),
      h("div", { class: "row" }, badges),
      h("div", { class: "card-title", text: title }),
      h("div", { class: "card-sub", text: sub }),
      h("div", { class: "price" }, hit.price_ton, h("small", { text: "TON" })),
    ];
    if (floorParts.length) children.push(h("div", { class: "scan-floors", text: floorParts.join(" · ") }));
    const monoLine = monoSourceLine(hit);
    if (monoLine) children.push(monoLine);
    children.push(action);
    return h("article", { class: "card" }, children);
  }

  // -- мультивыбор коллекций для «Находок» -------------------------------------------
  function normalizeCollectionKey(text) {
    return String(text || "")
      .replace(/[’‘]/g, "'")
      .replace(/\s+/g, " ")
      .trim()
      .toLowerCase();
  }

  function cleanCollectionName(text) {
    return String(text || "").replace(/\s+/g, " ").trim();
  }

  function renderScanChips() {
    const box = $("scan-selected-chips");
    if (!box) return;
    if (!scanState.collections.length) {
      box.replaceChildren(h("span", { class: "chip-empty", text: "Коллекции не выбраны — начните вводить название в поле ниже." }));
    } else {
      box.replaceChildren(...scanState.collections.map((name) => h(
        "span", { class: "chip scan-chip" },
        h("span", { text: name }),
        h("button", {
          class: "chip-remove", type: "button", text: "×",
          "aria-label": "Убрать коллекцию «" + name + "»",
          on: { click: () => removeScanCollection(name) },
        }),
      )));
    }
    const counter = $("scan-collections-count");
    if (counter) counter.textContent = scanState.collections.length + " из " + SCAN_MAX_COLLECTIONS;
    const clear = $("scan-clear-collections");
    if (clear) clear.disabled = !scanState.collections.length;
  }

  function addScanCollection(name) {
    const cleaned = cleanCollectionName(name);
    if (!cleaned) return false;
    if (scanState.collections.length >= SCAN_MAX_COLLECTIONS) {
      toast("Максимум " + SCAN_MAX_COLLECTIONS + " коллекций за одно сканирование");
      return false;
    }
    const key = normalizeCollectionKey(cleaned);
    if (scanState.collections.some((item) => normalizeCollectionKey(item) === key)) {
      toast("Коллекция уже выбрана");
      return false;
    }
    scanState.collections.push(cleaned);
    renderScanChips();
    return true;
  }

  function removeScanCollection(name) {
    const key = normalizeCollectionKey(name);
    scanState.collections = scanState.collections.filter(
      (item) => normalizeCollectionKey(item) !== key,
    );
    renderScanChips();
  }

  function filterScanSuggestions(query) {
    const q = normalizeCollectionKey(query);
    const selected = new Set(scanState.collections.map(normalizeCollectionKey));
    const available = scanState.names.filter(
      (name) => !selected.has(normalizeCollectionKey(name)),
    );
    if (!q) return available.slice(0, 10);
    const prefix = [];
    const contains = [];
    for (const name of available) {
      const key = normalizeCollectionKey(name);
      if (key.startsWith(q)) prefix.push(name);
      else if (key.includes(q)) contains.push(name);
    }
    return prefix.concat(contains).slice(0, 10);
  }

  let suggestionActive = -1;
  let suggestionItems = [];

  function hideSuggestions() {
    const box = $("scan-suggestions");
    const input = $("scan-collection");
    if (box) box.classList.add("hidden");
    if (input) input.setAttribute("aria-expanded", "false");
    suggestionActive = -1;
  }

  function renderSuggestions() {
    const box = $("scan-suggestions");
    const input = $("scan-collection");
    if (!box || !input) return;
    suggestionItems = filterScanSuggestions(input.value);
    if (!suggestionItems.length) {
      const label = input.value.trim() ? "Ничего не найдено" : "Начните вводить название коллекции";
      box.replaceChildren(h("div", { class: "suggestion-empty", text: label }));
      box.classList.remove("hidden");
      input.setAttribute("aria-expanded", "true");
      suggestionActive = -1;
      return;
    }
    if (suggestionActive < 0 || suggestionActive >= suggestionItems.length) suggestionActive = -1;
    box.replaceChildren(...suggestionItems.map((name, index) => h(
      "div", {
        class: "suggestion" + (index === suggestionActive ? " active" : ""),
        id: "scan-suggestion-" + index,
        role: "option",
        "aria-selected": index === suggestionActive ? "true" : "false",
        text: name,
        on: {
          pointerdown: (event) => {
            event.preventDefault();
            pickSuggestion(name);
          },
        },
      },
    )));
    box.classList.remove("hidden");
    input.setAttribute("aria-expanded", "true");
    if (suggestionActive >= 0) input.setAttribute("aria-activedescendant", "scan-suggestion-" + suggestionActive);
    else input.removeAttribute("aria-activedescendant");
  }

  function pickSuggestion(name) {
    if (addScanCollection(name)) {
      const input = $("scan-collection");
      if (input) input.value = "";
      hideSuggestions();
      renderSuggestions();
      if (input) input.focus();
    }
  }

  function tryAddTypedCollection() {
    const input = $("scan-collection");
    if (!input) return false;
    const typed = cleanCollectionName(input.value);
    if (!typed) return false;
    const exact = scanState.names.find(
      (name) => normalizeCollectionKey(name) === normalizeCollectionKey(typed),
    );
    if (exact) {
      input.value = "";
      hideSuggestions();
      return addScanCollection(exact);
    }
    if (scanState.collections.some(
      (name) => normalizeCollectionKey(name) === normalizeCollectionKey(typed),
    )) {
      toast("Коллекция уже выбрана");
      return false;
    }
    toast("Выберите коллекцию из подсказок или допишите название полностью");
    return false;
  }

  function bindScanAutocomplete() {
    const input = $("scan-collection");
    if (!input) return;
    input.addEventListener("input", () => {
      suggestionActive = -1;
      renderSuggestions();
    });
    input.addEventListener("focus", () => {
      suggestionActive = -1;
      renderSuggestions();
    });
    input.addEventListener("blur", () => hideSuggestions());
    input.addEventListener("keydown", (event) => {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        suggestionItems = filterScanSuggestions(input.value);
        if (!suggestionItems.length) { renderSuggestions(); return; }
        if (event.key === "ArrowDown") {
          suggestionActive = suggestionActive + 1 >= suggestionItems.length ? 0 : suggestionActive + 1;
        } else {
          suggestionActive = suggestionActive - 1 < 0 ? suggestionItems.length - 1 : suggestionActive - 1;
        }
        renderSuggestions();
      } else if (event.key === "Enter") {
        event.preventDefault();
        if (suggestionActive >= 0 && suggestionItems[suggestionActive]) {
          pickSuggestion(suggestionItems[suggestionActive]);
        } else if (!tryAddTypedCollection()) {
          renderSuggestions();
        }
      } else if (event.key === "Escape") {
        event.preventDefault();
        hideSuggestions();
      }
    });
  }

  async function runScan(forceMonochrome) {
    const results = $("scan-results");
    const notes = $("scan-notes");
    const scanButton = $("scan-run");
    const monoButton = $("scan-monochrome-run");
    if (!scanState.collections.length) tryAddTypedCollection();
    if (!scanState.collections.length) { toast("Укажите хотя бы одну коллекцию"); return; }
    const maxPriceRaw = $("scan-max-price").value.trim();
    const discountRaw = $("scan-discount").value.trim();
    if (maxPriceRaw && !TON_RE.test(maxPriceRaw)) { toast("Макс. цена: число в TON, например 10"); return; }
    if (discountRaw && !PERCENT_RE.test(discountRaw)) { toast("Скидка: число процентов, например 15"); return; }
    const body = {
      collections: scanState.collections.slice(),
      marketplace: $("scan-market").value || "PORTALS",
    };
    if (forceMonochrome || $("scan-monochrome").checked) body.require_monochrome = true;
    if ($("scan-rare").checked) body.require_rare_model = true;
    if ($("scan-number").checked) body.require_nice_number = true;
    if ($("scan-dark").checked) body.require_dark_backdrop = true;
    if (maxPriceRaw) body.max_price_ton = maxPriceRaw.replace(",", ".");
    if (discountRaw) body.min_discount_model_pct = discountRaw.replace(",", ".");
    if ($("scan-save").checked) body.save_rule = true;
    $("scan-scope").textContent = SCAN_LIMITATIONS;
    notes.replaceChildren();
    scanState.hits = [];
    const counter = $("scan-mono-visible");
    if (counter) counter.textContent = "";
    results.replaceChildren(...skeletons(4));
    scanState.loading = true;
    scanButton.disabled = true;
    if (monoButton) monoButton.disabled = true;
    try {
      const data = await api("/api/scan", { method: "POST", body: body });
      const noteNodes = [h("p", {
        text: "Находок: " + data.count + " (просмотрено " + data.viewed + ", уникальных " + data.unique + ").",
      })];
      for (const note of data.notes || []) noteNodes.push(h("p", { class: "warn", text: note }));
      if (data.collections && data.collections.length > 1) {
        noteNodes.push(h("p", { text: "Просканировано коллекций: " + data.collections.join(", ") + "." }));
      }
      for (const limitation of data.limitations || []) noteNodes.push(h("p", { text: limitation }));
      notes.replaceChildren(...noteNodes);
      if (data.disclaimer) $("scan-scope").textContent = data.disclaimer + ". " + SCAN_LIMITATIONS;
      scanState.hits = Array.isArray(data.lots) ? data.lots : [];
      if (!scanState.hits.length) {
        results.replaceChildren(emptyState("Находок нет", "Ослабьте условия: уберите обязательные признаки или поднимите цену."));
      } else {
        applyMonoFilter();
      }
      const savedIds = Array.isArray(data.saved_rule_ids) ? data.saved_rule_ids : [];
      if (savedIds.length > 1) {
        toast("Правила сохранены: " + savedIds.length + " шт.");
      } else if (data.saved_rule_id !== null && data.saved_rule_id !== undefined) {
        toast("Правило сохранено: ID=" + data.saved_rule_id);
      }
    } catch (error) {
      scanState.hits = [];
      results.replaceChildren(emptyState("Скан не выполнен", error.message));
      toast(error.message);
    } finally {
      scanState.loading = false;
      scanButton.disabled = false;
      if (monoButton) monoButton.disabled = false;
    }
  }

  // -- статус ------------------------------------------------------------------------
  async function loadStatus() {
    const box = $("status-box");
    box.replaceChildren(...skeletons(1));
    $("status-scope").textContent = SCOPE_NOTE;
    try {
      const data = await api("/api/status");
      state.paused = data.paused;
      const rows = [
        ["Пауза", data.paused ? "да" : "нет"],
        ["Последняя удачная проверка", data.last_success_msk || "ещё не было"],
        ["Последняя ошибка", data.last_error_category ? ERROR_CATEGORY[data.last_error_category] || "есть ошибка" : "нет"],
        ["GET-перепроверки: сбоев / исчезли", data.get_failures + " / " + data.disappeared],
        ["Ошибки доставки", String(data.delivery_failures)],
        ["Отправлено за час", data.sent_last_hour + " из " + data.max_per_hour],
      ];
      box.replaceChildren(...rows.map(([label, value]) =>
        h("div", { class: "status-row" }, h("span", { text: label }), h("span", { text: value }))));
      $("toggle-pause").textContent = data.paused ? "Возобновить проверку" : "Поставить на паузу";
    } catch (error) {
      box.replaceChildren(emptyState("Статус недоступен", error.message));
    }
  }

  async function togglePause() {
    const path = state.paused ? "/api/notifications/resume" : "/api/notifications/pause";
    try {
      const data = await api(path, { method: "POST" });
      toast(data.message || "Готово");
      loadStatus();
    } catch (error) {
      toast(error.message);
    }
  }

  // -- навигация -----------------------------------------------------------------------
  function showTab(name) {
    for (const tab of document.querySelectorAll(".tab")) {
      const active = tab.dataset.tab === name;
      tab.classList.toggle("active", active);
      tab.setAttribute("aria-selected", active ? "true" : "false");
    }
    for (const section of document.querySelectorAll(".screen")) {
      section.classList.toggle("active", section.id === "screen-" + name);
    }
    $("screen-title").textContent = SCREENS[name];
    if (name === "compare") runCompare();
    if (name === "filters") loadFilters();
    if (name === "scan") {
      $("scan-scope").textContent = SCAN_LIMITATIONS;
      if (!scanState.collections.length && state.collection) {
        addScanCollection(state.collection);
      }
      renderScanChips();
    }
    if (name === "status") loadStatus();
  }

  async function loadCollections() {
    try {
      const data = await api("/api/collections");
      const items = Array.isArray(data.collections) ? data.collections : [];
      scanState.names = items
        .map((item) => (item && typeof item.name === "string" ? item.name : ""))
        .filter((name) => name.trim());
      fillDatalist("collection-list", scanState.names);
    } catch (error) {
      toast(error.message);
    }
  }

  function bindEvents() {
    for (const tab of document.querySelectorAll(".tab")) {
      tab.addEventListener("click", () => showTab(tab.dataset.tab));
    }
    $("open-search").addEventListener("click", openSearchSheet);
    $("sheet-close").addEventListener("click", closeSheet);
    $("scrim").addEventListener("click", closeSheet);
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closeSheet();
    });
    $("compare-refresh").addEventListener("click", runCompare);
    $("add-filter").addEventListener("click", openFilterSheet);
    $("check-now").addEventListener("click", runManualCheck);
    $("scan-run").addEventListener("click", () => runScan(false));
    $("scan-monochrome-run").addEventListener("click", () => runScan(true));
    $("scan-clear-collections").addEventListener("click", () => {
      scanState.collections = [];
      renderScanChips();
    });
    $("scan-mono-filter").addEventListener("change", (event) => {
      scanState.monoFilter = event.target.value || "all";
      applyMonoFilter();
    });
    bindScanAutocomplete();
    $("toggle-pause").addEventListener("click", togglePause);
  }

  function start() {
    applyTheme();
    if (!initData) {
      // Вне Telegram: ни данных, ни запросов к /api/*.
      $("outside").classList.remove("hidden");
      return;
    }
    $("app").classList.remove("hidden");
    bindEvents();
    renderChips();
    renderScanChips();
    loadCollections();
    showTab("search");
    runSearch();
  }

  start();
})();
