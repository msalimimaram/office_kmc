(function () {
  "use strict";
  var root = document.documentElement;
  var themeIcon = document.querySelector("[data-theme-icon]");
  var sidebarToggle = document.querySelector("[data-sidebar-toggle]");
  var sidebarCollapse = document.querySelector("[data-sidebar-collapse]");
  var backdrop = document.querySelector("[data-sidebar-backdrop]");
  var sidebar = document.getElementById("app-sidebar");

  var themePreference = root.dataset.themePreference || "system";
  var systemTheme = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  function setTheme(preference) {
    if (["light", "dark", "system"].indexOf(preference) === -1) return;
    themePreference = preference;
    var effective = preference === "system" && systemTheme ? (systemTheme.matches ? "dark" : "light") : preference;
    root.dataset.themePreference = preference;
    root.dataset.theme = effective;
    if (themeIcon) themeIcon.textContent = preference === "system" ? "◐" : (effective === "dark" ? "☀" : "☾");
    document.querySelectorAll("[data-theme-choice]").forEach(function (button) {
      button.setAttribute("aria-pressed", button.dataset.themeChoice === preference ? "true" : "false");
    });
    try { localStorage.setItem("office-kmc-theme", preference); } catch (_) {}
  }
  function setAccent(accent) {
    if (["role", "ocean", "teal", "violet", "amber", "rose"].indexOf(accent) === -1) return;
    root.dataset.accent = accent;
    document.querySelectorAll("[data-accent-choice]").forEach(function (button) {
      button.setAttribute("aria-pressed", button.dataset.accentChoice === accent ? "true" : "false");
    });
    try { localStorage.setItem("office-kmc-accent", accent); } catch (_) {}
  }
  setTheme(themePreference);
  setAccent(root.dataset.accent || "role");
  document.querySelectorAll("[data-theme-choice]").forEach(function (button) {
    button.addEventListener("click", function () {
      setTheme(button.dataset.themeChoice);
    });
  });
  document.querySelectorAll("[data-accent-choice]").forEach(function (button) {
    button.addEventListener("click", function () {
      setAccent(button.dataset.accentChoice);
    });
  });
  if (systemTheme) {
    var onSystemThemeChange = function () { if (themePreference === "system") setTheme("system"); };
    if (systemTheme.addEventListener) systemTheme.addEventListener("change", onSystemThemeChange);
    else if (systemTheme.addListener) systemTheme.addListener(onSystemThemeChange);
  }

  function setMobileSidebar(open) {
    root.dataset.sidebarOpen = open ? "true" : "false";
    if (sidebarToggle) sidebarToggle.setAttribute("aria-expanded", open ? "true" : "false");
    if (backdrop) backdrop.hidden = !open;
    if (open && sidebar) {
      var firstLink = sidebar.querySelector("a");
      if (firstLink) firstLink.focus();
    } else if (sidebarToggle) sidebarToggle.focus();
  }
  if (sidebarToggle) sidebarToggle.addEventListener("click", function () { setMobileSidebar(root.dataset.sidebarOpen !== "true"); });
  if (backdrop) backdrop.addEventListener("click", function () { setMobileSidebar(false); });
  if (sidebarCollapse) sidebarCollapse.addEventListener("click", function () {
    var collapsed = root.dataset.sidebarCollapsed !== "true";
    root.dataset.sidebarCollapsed = collapsed ? "true" : "false";
    try { localStorage.setItem("office-kmc-sidebar-collapsed", collapsed ? "true" : "false"); } catch (_) {}
    sidebarCollapse.setAttribute("aria-label", collapsed ? "باز کردن منو" : "جمع کردن منو");
  });
  try {
    if (window.matchMedia && window.matchMedia("(min-width: 761px)").matches &&
        localStorage.getItem("office-kmc-sidebar-collapsed") === "true") {
      root.dataset.sidebarCollapsed = "true";
    }
  } catch (_) {}
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && root.dataset.sidebarOpen === "true") setMobileSidebar(false);
  });
  var accountSearch = document.querySelector("[data-account-search-input=\"user\"]");
  var accountSelect = document.querySelector("[data-account-search-select=\"true\"]");
  if (accountSearch && accountSelect) {
    accountSearch.addEventListener("input", function () {
      var query = accountSearch.value.trim().toLocaleLowerCase();
      Array.prototype.forEach.call(accountSelect.options, function (option) {
        if (!option.value) { option.hidden = false; return; }
        option.hidden = !!query && option.text.toLocaleLowerCase().indexOf(query) === -1;
      });
      if (accountSelect.selectedOptions.length && accountSelect.selectedOptions[0].hidden) accountSelect.value = "";
    });
  }
  if (sidebar) {
    var nav = sidebar.querySelector(".sidebar-nav");
    if (nav) {
      /* Turn long flat navigation into focused, collapsible work areas. */
      var labels = Array.prototype.slice.call(nav.querySelectorAll(":scope > .sidebar-section-label"));
      labels.forEach(function (label, index) {
        var group = document.createElement("details");
        group.className = "nav-group";
        var summary = document.createElement("summary");
        var heading = document.createElement("span");
        heading.textContent = label.textContent.trim();
        summary.appendChild(heading);
        var links = document.createElement("div");
        links.className = "nav-group-links";
        nav.insertBefore(group, label);
        group.appendChild(summary);
        group.appendChild(links);
        var node = label.nextSibling;
        while (node && !(node.nodeType === 1 && node.classList.contains("sidebar-section-label"))) {
          var next = node.nextSibling;
          if (node.nodeType === 1 && node.matches("a.sidebar-link")) links.appendChild(node);
          else if (node.nodeType === 3 && !node.textContent.trim()) node.remove();
          else if (node.nodeType === 1) links.appendChild(node);
          node = next;
        }
        label.remove();
        if (index === 0) group.open = true;
        group.addEventListener("toggle", function () {
          if (group.open && root.dataset.sidebarCollapsed !== "true") {
            nav.querySelectorAll(".nav-group[open]").forEach(function (other) {
              if (other !== group) other.open = false;
            });
          }
        });
      });
      var activeLink = nav.querySelector(".sidebar-link[aria-current='page']");
      if (activeLink) {
        var activeGroup = activeLink.closest(".nav-group");
        if (activeGroup) activeGroup.open = true;
      }
    }
    var menuSearch = sidebar.querySelector("[data-sidebar-search]");
    if (menuSearch && nav) {
      menuSearch.addEventListener("input", function () {
        var term = menuSearch.value.trim().toLocaleLowerCase();
        nav.querySelectorAll(".nav-group").forEach(function (group) {
          var links = Array.prototype.slice.call(group.querySelectorAll(".sidebar-link"));
          var visible = 0;
          links.forEach(function (link) {
            var match = !term || link.textContent.toLocaleLowerCase().indexOf(term) !== -1;
            link.hidden = !match;
            if (match) visible++;
          });
          group.hidden = visible === 0;
          if (term && visible) group.open = true;
        });
      });
    }
  }
  if (sidebar) {
    var currentPath = window.location.pathname.replace(/\/$/, "");
    sidebar.querySelectorAll("a.sidebar-link").forEach(function (link) {
      var path;
      try { path = new URL(link.href, window.location.origin).pathname.replace(/\/$/, ""); } catch (_) { return; }
      if (path && path === currentPath) link.setAttribute("aria-current", "page");
    });
    var currentLink = sidebar.querySelector(".sidebar-link[aria-current='page']");
    if (currentLink) {
      var currentGroup = currentLink.closest(".nav-group");
      if (currentGroup) currentGroup.open = true;
    }
  }
}());
