/**
 * Shared Enterprise Header, Mobile Drawer, and 4-Column Directory Footer.
 */
(function () {
  var cfg = window.LYTRIZE_CONFIG || {};
  var links = cfg.links || {};
  var brand = cfg.brand || {
    name: "Lytrize",
    subtitle: "Analytics Desktop",
    version: "2.0.0",
    copyrightYear: "2026",
    license: "MIT License",
    tagline:
      "An open-source analytics tool for analysts, built by an analyst — with privacy, simplicity, and universal compatibility at its core."
  };

  var NAV_ITEMS = [
    { href: "index.html", label: "Overview" },
    { href: "about.html", label: "About" },
    { href: "user-guide.html", label: "User Guide" },
    { href: "developer-guide.html", label: "Developer Guide" },
    { href: "downloads.html", label: "Downloads" }
  ];

  function currentPage() {
    var path = window.location.pathname || "";
    var file = path.split("/").pop();
    return file || "index.html";
  }

  var GITHUB_SVG =
    '<svg width="17" height="17" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 .5C5.65.5.5 5.65.5 12c0 5.08 3.29 9.39 7.86 10.91.58.11.79-.25.79-.56 0-.28-.01-1.02-.02-2-3.2.7-3.88-1.54-3.88-1.54-.52-1.33-1.28-1.69-1.28-1.69-1.05-.72.08-.7.08-.7 1.16.08 1.77 1.19 1.77 1.19 1.03 1.77 2.71 1.26 3.37.96.1-.75.4-1.26.73-1.55-2.55-.29-5.24-1.28-5.24-5.69 0-1.26.45-2.29 1.19-3.1-.12-.29-.52-1.46.11-3.05 0 0 .97-.31 3.18 1.18a11.04 11.04 0 0 1 5.79 0c2.21-1.49 3.18-1.18 3.18-1.18.63 1.59.23 2.76.11 3.05.74.81 1.19 1.84 1.19 3.1 0 4.42-2.69 5.4-5.26 5.68.41.36.78 1.07.78 2.15 0 1.55-.01 2.8-.01 3.18 0 .31.21.68.8.56A11.51 11.51 0 0 0 23.5 12C23.5 5.65 18.35.5 12 .5z"/></svg>';

  var LINKEDIN_SVG =
    '<svg width="17" height="17" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M19 3a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h14m-.5 15.5v-5.3a3.26 3.26 0 0 0-3.26-3.26c-.85 0-1.84.52-2.28 1.3v-1.11h-2.79v8.37h2.79v-4.93c0-.77.62-1.4 1.39-1.4a1.4 1.4 0 0 1 1.4 1.4v4.93h2.75M6.88 8.56a1.68 1.68 0 0 0 1.68-1.68c0-.93-.75-1.69-1.68-1.69a1.69 1.69 0 0 0-1.69 1.69c0 .93.76 1.68 1.69 1.68m1.39 9.94v-8.37H5.5v8.37h2.77z"/></svg>';

  var MAIL_SVG =
    '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="4" width="20" height="16" rx="2"/><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/></svg>';

  var SUN_SVG =
    '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>';

  var MOON_SVG =
    '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';

  function renderHeader() {
    var mount = document.getElementById("site-header-mount");
    if (!mount) return;
    var active = currentPage();
    var navHtml = NAV_ITEMS.map(function (item) {
      var cur = active === item.href ? ' aria-current="page"' : "";
      return '<li><a href="' + item.href + '"' + cur + ">" + item.label + "</a></li>";
    }).join("");

    mount.innerHTML =
      '<header class="site-header">' +
      '  <div class="container header-inner">' +
      '    <div class="header-left">' +
      '      <a class="brand" href="index.html" aria-label="Lytrize Home">' +
      '        <img src="assets/img/lytrize.png" alt="Lytrize logo" width="32" height="32">' +
      '        <span class="brand-text">' +
      '          <span class="brand-name">' + brand.name + "</span>" +
      '          <span class="brand-sub">' + brand.subtitle + "</span>" +
      "        </span>" +
      "      </a>" +
      '      <nav aria-label="Primary navigation">' +
      '        <ul class="nav-links">' + navHtml + "</ul>" +
      "      </nav>" +
      "    </div>" +
      '    <div class="header-actions">' +
      '      <a class="icon-btn" href="' + (links.githubRepo || "#") + '" target="_blank" rel="noopener noreferrer" aria-label="Lytrize on GitHub" title="GitHub Repository">' + GITHUB_SVG + "</a>" +
      '      <button type="button" class="icon-btn" id="theme-toggle" aria-label="Toggle color theme" title="Toggle light/dark mode">' +
      '        <span class="theme-icon-sun" style="display:none">' + SUN_SVG + "</span>" +
      '        <span class="theme-icon-moon">' + MOON_SVG + "</span>" +
      "      </button>" +
      '      <a class="btn btn-primary btn-sm header-cta" href="downloads.html">Download</a>' +
      '      <button type="button" class="icon-btn menu-toggle" id="menu-toggle" aria-expanded="false" aria-controls="mobile-nav" aria-label="Open navigation menu">' +
      '        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h16"/></svg>' +
      "      </button>" +
      "    </div>" +
      "  </div>" +
      '  <nav id="mobile-nav" class="mobile-nav" aria-label="Mobile navigation">' +
      "    <ul>" + navHtml + "</ul>" +
      "  </nav>" +
      "</header>";
  }

  function renderFooter() {
    var mount = document.getElementById("site-footer-mount");
    if (!mount) return;

    var linkedinUrl = links.linkedinProfile;
    var linkedinHtml = linkedinUrl
      ? '<a href="' + linkedinUrl + '" target="_blank" rel="noopener noreferrer">' + LINKEDIN_SVG + "<span>LinkedIn</span></a>"
      : '<span class="status-tag" title="Configure links.linkedinProfile in assets/js/site-config.js">' + LINKEDIN_SVG + "<span>LinkedIn (Placeholder)</span></span>";

    var email = links.contactEmail || "vnat8638@gmail.com";

    mount.innerHTML =
      '<footer class="site-footer">' +
      '  <div class="container">' +
      '    <div class="footer-grid">' +
      "      <div>" +
      '        <a class="brand" href="index.html">' +
      '          <img src="assets/img/lytrize.png" alt="Lytrize logo" width="32" height="32">' +
      '          <span class="brand-text">' +
      '            <span class="brand-name">' + brand.name + "</span>" +
      '            <span class="brand-sub">Open-Source Local-First BI</span>' +
      "          </span>" +
      "        </a>" +
      '        <p style="margin:14px 0 0;color:var(--text-muted);font-size:0.88rem;max-width:38ch;">' +
      "          " + brand.tagline +
      "        </p>" +
      "      </div>" +
      '      <div class="footer-col">' +
      "        <h3>Product</h3>" +
      '        <ul class="footer-links">' +
      '          <li><a href="index.html">Overview</a></li>' +
      '          <li><a href="downloads.html">Downloads (v' + brand.version + ")</a></li>" +
      '          <li><a href="about.html">About &amp; History</a></li>' +
      "        </ul>" +
      "      </div>" +
      '      <div class="footer-col">' +
      "        <h3>Documentation</h3>" +
      '        <ul class="footer-links">' +
      '          <li><a href="user-guide.html">User Guide</a></li>' +
      '          <li><a href="user-guide.html#formulas-metrics">Formulas &amp; Metrics</a></li>' +
      '          <li><a href="developer-guide.html">Developer Guide</a></li>' +
      '          <li><a href="developer-guide.html#roadmap">Roadmap</a></li>' +
      "        </ul>" +
      "      </div>" +
      '      <div class="footer-col">' +
      "        <h3>Connect</h3>" +
      '        <ul class="footer-links">' +
      '          <li><a href="' + (links.githubRepo || "#") + '" target="_blank" rel="noopener noreferrer">' + GITHUB_SVG + "<span>GitHub Repository</span></a></li>" +
      "          <li>" + linkedinHtml + "</li>" +
      '          <li><a href="mailto:' + email + '">' + MAIL_SVG + "<span>" + email + "</span></a></li>" +
      "        </ul>" +
      "      </div>" +
      "    </div>" +
      '    <div class="footer-bottom">' +
      "      <span>&copy; " + brand.copyrightYear + " Lytrize Contributors &middot; " + brand.license + "</span>" +
      '      <span><a href="' + (links.githubRepo || "#") + '/blob/main/docs/PRIVACY_POLICY.md" target="_blank" rel="noopener noreferrer">Privacy Policy</a> &middot; <a href="' + (links.githubRepo || "#") + '/blob/main/docs/TERMS_OF_SERVICE.md" target="_blank" rel="noopener noreferrer">Terms of Service</a></span>' +
      "    </div>" +
      "  </div>" +
      "</footer>";
  }

  renderHeader();
  renderFooter();
})();
