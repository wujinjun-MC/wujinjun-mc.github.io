/* Visitor counter renderer. Plain ES2017, no dependencies, no third-party requests. */
(function () {
    "use strict";

    var DEFAULTS = {
        enabled: true,
        refreshSeconds: 60,
        tickSeconds: 15,
        requestTimeoutMs: 8000,
        respectDoNotTrack: true,
        demoEndpoint: "./data/visits.example.json",
        sources: []
    };

    var PEOPLE_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"' +
        ' stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        '<circle cx="9" cy="8" r="3"></circle>' +
        '<path d="M3.5 19a5.5 5.5 0 0 1 11 0"></path>' +
        '<path d="M16 5.5a3 3 0 0 1 0 5.8"></path>' +
        '<path d="M17.5 14.5A5.5 5.5 0 0 1 21 19"></path>' +
        '</svg>';

    var config = resolveConfig();
    var state = {
        sources: [],
        cards: [],
        loading: false,
        firstLoad: true,
        lastAttemptAt: 0,
        timer: null,
        demo: isDemo()
    };
    var els = {};

    function getElement(id) {
        return document.getElementById(id);
    }

    function isObject(value) {
        return Boolean(value) && typeof value === "object" && !Array.isArray(value);
    }

    function resolveConfig() {
        var merged = {};
        var key;
        for (key in DEFAULTS) {
            if (Object.prototype.hasOwnProperty.call(DEFAULTS, key)) merged[key] = DEFAULTS[key];
        }
        var user = (typeof window.config === "object" && window.config && window.config.visitorStats)
            ? window.config.visitorStats
            : null;
        if (user && typeof user === "object") {
            for (key in user) {
                if (Object.prototype.hasOwnProperty.call(user, key)) merged[key] = user[key];
            }
        }
        if (!Array.isArray(merged.sources)) merged.sources = [];
        return merged;
    }

    function isDemo() {
        try {
            return new URLSearchParams(window.location.search).has("demo");
        } catch (error) {
            return false;
        }
    }

    function refreshMs() {
        return Math.max(30, Number(config.refreshSeconds) || 60) * 1000;
    }

    function tickMs() {
        return Math.max(5, Number(config.tickSeconds) || 15) * 1000;
    }

    function timeoutMs() {
        return Math.max(1000, Number(config.requestTimeoutMs) || 8000);
    }

    function normalizeEndpoint(value) {
        if (typeof value !== "string") return "";
        return value.trim().replace(/\/+$/, "");
    }

    function buildSources() {
        var list = [];
        for (var index = 0; index < config.sources.length; index += 1) {
            var item = config.sources[index];
            if (!isObject(item)) continue;
            var endpoint = normalizeEndpoint(item.endpoint);
            if (!endpoint) continue;
            list.push({
                id: String(item.id || "source-" + (index + 1)),
                label: String(item.label || item.id || "Source " + (index + 1)),
                endpoint: endpoint,
                track: item.track !== false,
                note: typeof item.note === "string" ? item.note : ""
            });
        }
        return list;
    }

    function cacheElements() {
        els.section = getElement("visits");
        els.grid = getElement("visits-grid");
        els.connection = getElement("visits-connection");
        els.refresh = getElement("visits-refresh");
        els.demo = getElement("visits-demo");
    }

    function setConnection(stateName, text) {
        if (!els.connection) return;
        els.connection.setAttribute("data-state", stateName);
        els.connection.textContent = text;
    }

    function setRefreshBusy(busy, manual) {
        if (!els.refresh) return;
        els.refresh.disabled = busy;
        els.refresh.textContent = busy ? (manual ? "Refreshing…" : "Loading…") : "Refresh";
    }

    function clearGrid() {
        if (!els.grid) return;
        while (els.grid.firstChild) els.grid.removeChild(els.grid.firstChild);
    }

    function showEmpty(message) {
        if (!els.grid) return;
        clearGrid();
        var paragraph = document.createElement("p");
        paragraph.className = "visits-empty";
        paragraph.textContent = message;
        els.grid.appendChild(paragraph);
    }

    function createCard(source, index) {
        var article = document.createElement("article");
        article.className = "visits-card";
        article.id = "visits-card-" + index;
        article.setAttribute("data-state", "loading");

        var head = document.createElement("div");
        head.className = "visits-card-head";

        var icon = document.createElement("span");
        icon.className = "visits-icon";
        icon.setAttribute("aria-hidden", "true");
        icon.innerHTML = PEOPLE_ICON;

        var titleWrap = document.createElement("div");
        var kicker = document.createElement("span");
        kicker.className = "visits-kicker";
        kicker.textContent = "Source";
        var label = document.createElement("h3");
        label.className = "visits-label";
        label.id = "visits-label-" + index;
        label.textContent = source.label;
        titleWrap.appendChild(kicker);
        titleWrap.appendChild(label);

        var chip = document.createElement("span");
        chip.className = "visits-chip";
        chip.setAttribute("data-state", "loading");
        chip.textContent = "Loading…";

        head.appendChild(icon);
        head.appendChild(titleWrap);
        head.appendChild(chip);
        article.setAttribute("aria-labelledby", label.id);

        var number = document.createElement("p");
        number.className = "visits-number";
        var value = document.createElement("span");
        value.className = "visits-number-value";
        value.textContent = "—";
        var unit = document.createElement("span");
        unit.className = "visits-number-unit";
        unit.textContent = "visitors";
        number.appendChild(value);
        number.appendChild(unit);

        var sub = document.createElement("p");
        sub.className = "visits-sub";
        sub.textContent = "Waiting for data";

        var today = document.createElement("p");
        today.className = "visits-today";
        today.textContent = "Today: —";

        var age = document.createElement("p");
        age.className = "visits-age";
        age.textContent = "—";

        article.appendChild(head);
        article.appendChild(number);
        article.appendChild(sub);
        article.appendChild(today);
        article.appendChild(age);

        if (source.note) {
            var note = document.createElement("p");
            note.className = "visits-source-note";
            note.textContent = source.note;
            article.appendChild(note);
        }

        return {
            article: article,
            chip: chip,
            value: value,
            unit: unit,
            sub: sub,
            today: today,
            age: age,
            state: "loading",
            lastUpdated: 0
        };
    }

    function plural(count, singular, many) {
        return count === 1 ? singular : many;
    }

    function formatNumber(value) {
        var number = Number(value);
        if (!Number.isFinite(number)) return "—";
        try {
            return new Intl.NumberFormat("en-US").format(number);
        } catch (error) {
            return String(number);
        }
    }

    function formatSince(value) {
        if (typeof value !== "string" || !value) return "";
        var raw = /^\d{4}-\d{2}-\d{2}$/.test(value) ? value + "T00:00:00Z" : value;
        var timestamp = Date.parse(raw);
        if (!Number.isFinite(timestamp)) return "";
        try {
            return new Intl.DateTimeFormat("en-US", {
                year: "numeric",
                month: "short",
                day: "numeric",
                timeZone: "UTC"
            }).format(new Date(timestamp));
        } catch (error) {
            return value;
        }
    }

    function sinceSuffix(value) {
        var formatted = formatSince(value);
        return formatted ? " · counting since " + formatted : "";
    }

    function relative(ms) {
        var seconds = Math.max(0, Math.floor(ms / 1000));
        if (seconds < 60) return "just now";
        var minutes = Math.floor(seconds / 60);
        if (minutes < 60) return minutes + " min ago";
        var hours = Math.floor(minutes / 60);
        if (hours < 24) return hours + " hr ago";
        var days = Math.floor(hours / 24);
        return days + (days === 1 ? " day ago" : " days ago");
    }

    function updateAge(card) {
        if (!card || !card.lastUpdated) return;
        var text = "Updated " + relative(Math.max(0, Date.now() - card.lastUpdated));
        if (card.state === "error") text += " · maintaining";
        card.age.textContent = text;
    }

    function toCount(value) {
        var number = Number(value);
        if (!Number.isFinite(number) || number < 0) return null;
        return Math.floor(number);
    }

    function renderSnapshot(card, stats, demo) {
        if (!isObject(stats) || stats.schemaVersion !== 1) {
            throw new Error("unsupported snapshot schema");
        }
        var totals = stats.totals;
        var views = toCount(totals && totals.views);
        var visitors = toCount(totals && totals.visitors);
        if (views === null || visitors === null) {
            throw new Error("invalid totals");
        }

        var today = isObject(stats.today) ? stats.today : {};
        var todayViews = toCount(today.views);
        var todayVisitors = toCount(today.visitors);
        if (todayViews === null) todayViews = 0;
        if (todayVisitors === null) todayVisitors = 0;

        card.value.textContent = formatNumber(visitors);
        card.unit.textContent = plural(visitors, "visitor", "visitors");
        card.sub.textContent = formatNumber(views) + " " +
            plural(views, "page view", "page views") + sinceSuffix(stats.trackingSince);
        card.today.textContent = "Today: " + formatNumber(todayVisitors) + " " +
            plural(todayVisitors, "visitor", "visitors") + " · " +
            formatNumber(todayViews) + " " + plural(todayViews, "view", "views");
        card.chip.textContent = demo ? "Demo" : "Live";
        card.chip.setAttribute("data-state", demo ? "demo" : "ok");
        card.article.setAttribute("data-state", demo ? "demo" : "ok");
        card.state = demo ? "demo" : "ok";
        card.lastUpdated = Date.now();
        updateAge(card);
    }

    function errorLabel(code) {
        var key = String(code || "");
        if (/^http_\d+$/.test(key)) return "HTTP " + key.slice(5);
        if (key === "timeout") return "Request timed out";
        if (key === "network") return "Check your network";
        if (key === "bad_json" || key === "bad_response") return "Invalid response";
        return "Source unavailable";
    }

    function renderError(card, code) {
        var label = errorLabel(code);
        card.state = "error";
        card.article.setAttribute("data-state", "error");
        card.chip.textContent = "Maintaining";
        card.chip.setAttribute("data-state", "error");
        if (card.lastUpdated) {
            updateAge(card);
            return;
        }
        card.value.textContent = "—";
        card.unit.textContent = "visitors";
        card.sub.textContent = "Source unavailable";
        card.today.textContent = "Today: —";
        card.age.textContent = label;
    }

    function applyStats(card, stats, demo) {
        try {
            renderSnapshot(card, stats, demo);
        } catch (error) {
            if (window.console && console.warn) console.warn("visits: invalid snapshot", error);
            renderError(card, "bad_response");
        }
    }

    function withCacheBuster(url) {
        return url + (url.indexOf("?") === -1 ? "?" : "&") + "t=" + Date.now();
    }

    function fetchJson(url, method) {
        return new Promise(function (resolve, reject) {
            if (typeof fetch !== "function") {
                reject("network");
                return;
            }
            if (method === "GET") url = withCacheBuster(url);

            var controller = null;
            var timer = null;
            var settled = false;
            if (typeof AbortController === "function") {
                controller = new AbortController();
                timer = setTimeout(function () {
                    controller.abort();
                }, timeoutMs());
            }

            function settle(handler, value) {
                if (settled) return;
                settled = true;
                if (timer) clearTimeout(timer);
                timer = null;
                handler(value);
            }

            var options = {
                method: method,
                cache: "no-store",
                credentials: "omit",
                mode: "cors"
            };
            if (method === "POST") options.keepalive = true;
            if (controller) options.signal = controller.signal;

            fetch(url, options).then(function (response) {
                if (!response.ok) {
                    settle(reject, "http_" + response.status);
                    return null;
                }
                return response.json().then(function (data) {
                    settle(resolve, data);
                }, function () {
                    settle(reject, "bad_json");
                });
            }).catch(function (error) {
                if (settled) return;
                settle(reject, error && error.name === "AbortError" ? "timeout" : "network");
            });
        });
    }

    function request(source, path, method) {
        return fetchJson(source.endpoint + path, method);
    }

    function loadStats(source) {
        return request(source, "/api/stats", "GET").then(function (stats) {
            applyStats(source.card, stats, false);
        }, function (code) {
            renderError(source.card, code);
        });
    }

    function trackAllowed() {
        if (window.location.protocol !== "http:" && window.location.protocol !== "https:") {
            return false;
        }
        try {
            if (document.prerendering) return false;
        } catch (error) {
            /* Older browsers do not expose the prerendering flag. */
        }
        if (!config.respectDoNotTrack) return true;
        var dnt = navigator.doNotTrack || window.doNotTrack || navigator.msDoNotTrack;
        return !(dnt === "1" || dnt === "yes" || dnt === true);
    }

    function loadSource(source) {
        if (state.firstLoad && source.track && trackAllowed()) {
            return request(source, "/api/hit", "POST").then(function (stats) {
                applyStats(source.card, stats, false);
            }, function () {
                return loadStats(source);
            });
        }
        return loadStats(source);
    }

    function updateOverall(loading, manual) {
        if (loading) {
            setConnection("loading", manual ? "Refreshing…" : "Connecting…");
            return;
        }
        var total = state.cards.length;
        if (!total) {
            setConnection("idle", "Not configured");
            return;
        }
        var ok = 0;
        for (var index = 0; index < state.cards.length; index += 1) {
            if (state.cards[index].state === "ok" || state.cards[index].state === "demo") {
                ok += 1;
            }
        }
        if (ok === total) {
            setConnection(state.demo ? "demo" : "ok", "Connected");
        } else if (ok > 0) {
            setConnection("partial", "Some sources unavailable");
        } else {
            setConnection("error", "Data temporarily unavailable");
        }
    }

    function loadAll(manual) {
        if (state.loading) return;
        if (state.demo) {
            loadDemo();
            return;
        }
        if (!state.sources.length) return;
        state.loading = true;
        state.lastAttemptAt = Date.now();
        updateOverall(true, manual);
        setRefreshBusy(true, manual);

        var jobs = [];
        for (var index = 0; index < state.sources.length; index += 1) {
            jobs.push(loadSource(state.sources[index]));
        }
        Promise.all(jobs).then(function () {
            state.firstLoad = false;
            state.loading = false;
            setRefreshBusy(false, manual);
            updateOverall(false, manual);
        });
    }

    function loadDemo() {
        if (state.loading) return;
        state.loading = true;
        state.lastAttemptAt = Date.now();
        updateOverall(true, false);
        setRefreshBusy(true, false);
        if (els.demo) els.demo.hidden = false;

        fetchJson(config.demoEndpoint, "GET").then(function (data) {
            if (!isObject(data) || !Array.isArray(data.sources)) {
                throw new Error("invalid demo fixture");
            }
            clearGrid();
            var cards = [];
            for (var index = 0; index < data.sources.length; index += 1) {
                var entry = data.sources[index];
                if (!isObject(entry) || !isObject(entry.stats)) continue;
                var source = {
                    id: String(entry.id || "demo-" + index),
                    label: String(entry.label || "Demo source"),
                    note: typeof entry.note === "string" ? entry.note : ""
                };
                var card = createCard(source, cards.length);
                els.grid.appendChild(card.article);
                cards.push(card);
                applyStats(card, entry.stats, true);
            }
            state.cards = cards;
            state.loading = false;
            state.lastAttemptAt = Date.now();
            setRefreshBusy(false, false);
            updateOverall(false, false);
        }).catch(function (error) {
            if (window.console && console.warn) console.warn("visits: demo fixture unavailable", error);
            state.cards = [];
            state.loading = false;
            showEmpty("Demo data is unavailable.");
            setConnection("error", "Data temporarily unavailable");
            setRefreshBusy(false, false);
        });
    }

    function tick() {
        for (var index = 0; index < state.cards.length; index += 1) {
            updateAge(state.cards[index]);
        }
        if (state.demo || document.hidden) return;
        if (state.lastAttemptAt && Date.now() - state.lastAttemptAt >= refreshMs()) {
            loadAll(false);
        }
    }

    function onVisibilityChange() {
        if (document.hidden) return;
        if (state.demo) {
            tick();
            return;
        }
        if (!state.lastAttemptAt || Date.now() - state.lastAttemptAt >= refreshMs()) {
            loadAll(false);
        } else {
            tick();
        }
    }

    function hideSection() {
        document.documentElement.setAttribute("data-visits", "off");
        var section = getElement("visits");
        if (section) section.hidden = true;
        var navLink = document.querySelector('.navbar a[href="#visits"]');
        if (navLink && navLink.parentNode) navLink.parentNode.hidden = true;
        var heroLink = document.querySelector('#myButtons2 a[href="#visits"]');
        if (heroLink) heroLink.hidden = true;
    }

    function init() {
        document.documentElement.setAttribute("data-visits", config.enabled ? "on" : "off");
        if (!config.enabled) {
            hideSection();
            return;
        }
        if (!getElement("visits")) return;
        cacheElements();
        if (!els.grid) return;

        if (state.demo) {
            if (els.refresh) {
                els.refresh.addEventListener("click", function () {
                    loadDemo();
                });
            }
            document.addEventListener("visibilitychange", onVisibilityChange);
            loadDemo();
            state.timer = setInterval(tick, tickMs());
            return;
        }

        state.sources = buildSources();
        if (!state.sources.length) {
            showEmpty("Visitor counting is not configured.");
            setConnection("idle", "Not configured");
            if (els.refresh) {
                els.refresh.disabled = true;
                els.refresh.textContent = "Refresh";
            }
            return;
        }

        for (var index = 0; index < state.sources.length; index += 1) {
            var source = state.sources[index];
            var card = createCard(source, index);
            source.card = card;
            state.cards.push(card);
            els.grid.appendChild(card.article);
        }

        if (els.refresh) {
            els.refresh.addEventListener("click", function () {
                loadAll(true);
            });
        }
        document.addEventListener("visibilitychange", onVisibilityChange);
        loadAll(false);
        state.timer = setInterval(tick, tickMs());
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
