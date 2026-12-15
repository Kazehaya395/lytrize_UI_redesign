/**
 * Interactive behaviors: theme switching, mobile drawer, tabs, Power BI-style
 * split showcase accordion, FAQ expand/collapse all, copy buttons, and config bindings.
 */
(function () {
  var THEME_KEY = "lytrize-site-theme";

  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    var toggle = document.getElementById("theme-toggle");
    if (toggle) {
      var sun = toggle.querySelector(".theme-icon-sun");
      var moon = toggle.querySelector(".theme-icon-moon");
      if (sun && moon) {
        sun.style.display = theme === "dark" ? "inline-flex" : "none";
        moon.style.display = theme === "dark" ? "none" : "inline-flex";
      }
      toggle.setAttribute(
        "aria-label",
        theme === "dark" ? "Switch to light mode" : "Switch to dark mode"
      );
    }
  }

  function initTheme() {
    var saved = null;
    try {
      saved = localStorage.getItem(THEME_KEY);
    } catch (e) {}
    var prefersDark =
      window.matchMedia &&
      window.matchMedia("(prefers-color-scheme: dark)").matches;
    applyTheme(saved || (prefersDark ? "dark" : "light"));

    var toggle = document.getElementById("theme-toggle");
    if (toggle) {
      toggle.addEventListener("click", function () {
        var next =
          document.documentElement.getAttribute("data-theme") === "dark"
            ? "light"
            : "dark";
        applyTheme(next);
        try {
          localStorage.setItem(THEME_KEY, next);
        } catch (e) {}
      });
    }
  }

  function initMobileMenu() {
    var btn = document.getElementById("menu-toggle");
    var drawer = document.getElementById("mobile-nav");
    if (!btn || !drawer) return;
    btn.addEventListener("click", function () {
      var open = drawer.classList.toggle("open");
      btn.setAttribute("aria-expanded", open ? "true" : "false");
    });
  }

  function initTabs() {
    document.querySelectorAll("[data-tab-group]").forEach(function (group) {
      var buttons = group.querySelectorAll("[data-tab-target]");
      var panels = group.querySelectorAll("[data-tab-panel]");
      buttons.forEach(function (btn) {
        btn.addEventListener("click", function () {
          var target = btn.getAttribute("data-tab-target");
          buttons.forEach(function (b) {
            var active = b === btn;
            b.classList.toggle("active", active);
            b.setAttribute("aria-selected", active ? "true" : "false");
          });
          panels.forEach(function (p) {
            p.classList.toggle(
              "active",
              p.getAttribute("data-tab-panel") === target
            );
          });
        });
      });
    });
  }

  function initSplitShowcase() {
    document.querySelectorAll("[data-showcase]").forEach(function (root) {
      var items = root.querySelectorAll(".rail-item");
      var visuals = root.querySelectorAll("[data-showcase-panel]");
      items.forEach(function (item) {
        item.addEventListener("click", function () {
          var target = item.getAttribute("data-showcase-target");
          items.forEach(function (el) {
            var isAct = el === item;
            el.classList.toggle("active", isAct);
            var btn = el.querySelector(".rail-trigger");
            if (btn) btn.setAttribute("aria-expanded", isAct ? "true" : "false");
          });
          visuals.forEach(function (v) {
            v.classList.toggle(
              "active",
              v.getAttribute("data-showcase-panel") === target
            );
          });
        });
      });
    });
  }

  function initFaq() {
    document.querySelectorAll(".faq-trigger").forEach(function (trigger) {
      trigger.addEventListener("click", function () {
        var expanded = trigger.getAttribute("aria-expanded") === "true";
        var panel = document.getElementById(
          trigger.getAttribute("aria-controls")
        );
        trigger.setAttribute("aria-expanded", expanded ? "false" : "true");
        if (panel) panel.classList.toggle("open", !expanded);
      });
    });

    document.querySelectorAll("[data-faq-action]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var openAll = btn.getAttribute("data-faq-action") === "expand";
        var scope = btn.closest("section") || document;
        scope.querySelectorAll(".faq-trigger").forEach(function (trigger) {
          var panel = document.getElementById(
            trigger.getAttribute("aria-controls")
          );
          trigger.setAttribute("aria-expanded", openAll ? "true" : "false");
          if (panel) panel.classList.toggle("open", openAll);
        });
      });
    });
  }

  function initCopyButtons() {
    document.querySelectorAll(".code-block").forEach(function (block) {
      var code = block.querySelector("code");
      if (!code || block.querySelector(".copy-btn")) return;
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "copy-btn";
      btn.textContent = "Copy";
      btn.addEventListener("click", function () {
        var text = code.textContent || "";
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(function () {
            btn.textContent = "Copied";
            setTimeout(function () {
              btn.textContent = "Copy";
            }, 1600);
          });
        }
      });
      block.appendChild(btn);
    });
  }

  function bindDownloadsAndVideos() {
    var cfg = window.LYTRIZE_CONFIG;
    if (!cfg) return;

    document.querySelectorAll("[data-download-key]").forEach(function (card) {
      var key = card.getAttribute("data-download-key");
      var info = cfg.downloads && cfg.downloads[key];
      if (!info) return;
      var fnEl = card.querySelector("[data-dl-filename]");
      var archEl = card.querySelector("[data-dl-arch]");
      var shaEl = card.querySelector("[data-dl-sha]");
      var btnEl = card.querySelector("[data-dl-btn]");
      var statusEl = card.querySelector("[data-dl-status]");
      if (fnEl) fnEl.textContent = info.filename;
      if (archEl) archEl.textContent = info.arch;
      if (shaEl) shaEl.textContent = info.sha256;
      if (btnEl) {
        if (info.url) {
          btnEl.href = info.url;
          btnEl.textContent = "Download " + info.filename;
          if (statusEl) {
            statusEl.textContent = "Ready";
            statusEl.className = "status-tag success";
          }
        } else {
          btnEl.href = cfg.links.githubReleases || "#";
          btnEl.target = "_blank";
          btnEl.rel = "noopener noreferrer";
          btnEl.textContent = "View GitHub Releases (URL Pending)";
          if (statusEl) {
            statusEl.textContent = "Release Link Pending";
            statusEl.className = "status-tag warning";
          }
        }
      }
    });

    var videoGrid = document.getElementById("video-tutorials-grid");
    if (videoGrid && Array.isArray(cfg.videos)) {
      videoGrid.innerHTML = cfg.videos
        .map(function (v) {
          var media = v.embedUrl
            ? '<iframe src="' +
              v.embedUrl +
              '" title="' +
              v.title +
              '" allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture" allowfullscreen loading="lazy"></iframe>'
            : '<span class="status-tag" style="margin-bottom:8px;">Video Placeholder</span>' +
              '<p style="margin:0;font-size:0.86rem;color:var(--text-muted);">Set <code>embedUrl</code> in <code>assets/js/site-config.js</code> to embed.</p>';
          return (
            '<article class="card">' +
            '  <div class="video-frame">' + media + "</div>" +
            '  <h3 style="margin-bottom:4px;">' + v.title + "</h3>" +
            '  <p style="font-size:0.84rem;">Status: ' + v.duration + "</p>" +
            "</article>"
          );
        })
        .join("");
    }
  }

  initTheme();
  initMobileMenu();
  initTabs();
  initSplitShowcase();
  initFaq();
  initCopyButtons();
  bindDownloadsAndVideos();
})();
