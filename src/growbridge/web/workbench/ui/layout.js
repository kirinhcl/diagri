// The signed-in frame: sidebar navigation, top bar with breadcrumbs, language and sign-out.
import { singleFlight } from "../api.js";
import { LANGS, labelOr } from "../i18n.js";
import { hrefFor } from "../router.js";
import { clear, h, svg } from "./dom.js";
import { errorLines } from "./forms.js";
import { themeSwitch } from "./theme.js";

// 24x24 stroke icons; each entry is the list of path data for one icon.
const ICONS = {
  brand: ["M5 19c0-8 6-14 14-14 0 8-6 14-14 14z", "M5 19l8-8"],
  inbox: ["M4 13l2-8h12l2 8v6H4z", "M4 13h4l2 3h4l2-3h4"],
  workspace: ["M3 5h18v14H3z", "M9 5v14", "M16 5v14"],
  environment: ["M12 3v4", "M12 17v4", "M3 12h4", "M17 12h4", "M12 8a4 4 0 1 0 0 8a4 4 0 1 0 0-8z"],
  projects: ["M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"],
  alerts: ["M6 16v-5a6 6 0 0 1 12 0v5l2 2H4z", "M10 20a2 2 0 0 0 4 0"],
  evidence: ["M7 3h7l5 5v13H7z", "M14 3v5h5", "M10 14l2 2 4-4"],
  rulebook: ["M5 4h11a3 3 0 0 1 3 3v13H8a3 3 0 0 1-3-3z", "M5 17a3 3 0 0 1 3-3h11", "M9 8h6"],
  compute: ["M7 7h10v10H7z", "M10 3v4M14 3v4M10 17v4M14 17v4M3 10h4M3 14h4M17 10h4M17 14h4"],
  safety: ["M12 3l7 3v5c0 5-3 8-7 10-4-2-7-5-7-10V6z"],
  greenhouses: ["M3 11l9-7 9 7", "M5 10v10h14V10", "M12 20v-6"],
  catalog: ["M5 4h11a3 3 0 0 1 3 3v13H8a3 3 0 0 1-3-3z", "M5 17a3 3 0 0 1 3-3h11", "M9 8h6"],
  admin: ["M12 12a4 4 0 1 0 0-8a4 4 0 1 0 0 8z", "M4 21c0-4 4-6 8-6s8 2 8 6"],
  more: ["M5 12h.01", "M12 12h.01", "M19 12h.01"],
};
const NAV = [
  { page: "workspace", group: "primary" },
  { page: "environment", group: "primary" },
  { page: "projects", also: ["project", "round", "stage"], group: "primary" },
  { page: "inbox", countKey: "inbox", group: "primary" },
  { page: "alerts", countKey: "alerts", group: "secondary" },
  { page: "greenhouses", multiUser: true, group: "secondary" },
  { page: "evidence", group: "secondary" },
  { page: "catalog", group: "secondary" },
  { page: "rulebook", group: "secondary" },
  { page: "compute", group: "secondary" },
  { page: "safety", group: "secondary" },
  { page: "admin", multiUser: true, adminOnly: true, group: "secondary" },
];

// The pages this operator's sidebar lists: greenhouses only with multi-user, administration only for administrators.
export function navItems(me) {
  const multi = Boolean(me && me.multi_user);
  const admin = multi && me.role === "admin";
  return NAV.filter((item) => (!item.multiUser || multi) && (!item.adminOnly || admin));
}

export function navGroups(me) {
  const items = navItems(me);
  return {
    primary: items.filter((item) => item.group === "primary"),
    secondary: items.filter((item) => item.group === "secondary"),
  };
}
const LANGUAGE_NAMES = { zh: "中文", en: "English" };

function icon(name) {
  const attrs = { viewBox: "0 0 24 24", class: "icon", "aria-hidden": "true", focusable: "false" };
  return svg("svg", attrs, ICONS[name].map((d) => svg("path", { d })));
}

function navItemElement(t, item, links, counts) {
  const countClass = ["wb-count", `wb-count-${item.countKey}`];
  const count = item.countKey ? h("span", { class: countClass, attrs: { hidden: true } }) : null;
  if (count) counts.set(item.countKey, count);
  const link = h(
    "a",
    { class: "wb-nav-link", attrs: { href: hrefFor(item.page) } },
    icon(item.page),
    h("span", { class: "wb-nav-label", text: t(`nav.${item.page}`) }),
    count,
  );
  links.set(item, link);
  return h("li", {}, link);
}

function navigation(t, me) {
  const links = new Map();
  const counts = new Map();
  const { primary, secondary } = navGroups(me);
  const primaryList = h(
    "ul",
    { class: "wb-nav-primary" },
    primary.map((item) => navItemElement(t, item, links, counts)),
  );
  const moreAlertsBadge = h("span", { class: "wb-count wb-count-alerts wb-nav-more-badge", attrs: { hidden: true } });
  const moreDetails = secondary.length
    ? h(
        "details",
        { class: "wb-nav-more" },
        h(
          "summary",
          { class: "wb-nav-more-summary" },
          icon("more"),
          h("span", { class: "wb-nav-label", text: t("nav.more") }),
          moreAlertsBadge,
        ),
        h(
          "ul",
          { class: "wb-nav-secondary" },
          secondary.map((item) => navItemElement(t, item, links, counts)),
        ),
      )
    : null;
  const nav = h("nav", { class: "wb-nav", attrs: { "aria-label": t("nav.main") } }, primaryList, moreDetails);
  return { nav, links, counts, moreDetails, moreAlertsBadge, secondaryItems: secondary };
}

// Shared with the sign-in page, which has no frame but still offers both languages.
export function languageSwitch(ctx, id = "wb-language") {
  const options = LANGS.map((lang) =>
    h("option", { attrs: { value: lang, selected: lang === ctx.lang }, text: LANGUAGE_NAMES[lang] || lang }),
  );
  const select = h("select", { class: "wb-language", attrs: { id }, on: { change: () => ctx.setLang(select.value) } }, options);
  const label = h("label", { class: "sr-only", attrs: { for: id }, text: ctx.t("common.language") });
  return h("div", { class: "wb-language-field" }, label, select);
}

function signOutButton(ctx) {
  const button = h("button", { class: "button button-quiet", attrs: { type: "button" }, text: ctx.t("nav.logout") });
  const signOut = singleFlight(async () => {
    button.disabled = true;
    try {
      await ctx.api.post("/logout");
      ctx.navigate(hrefFor("login"));
    } catch (error) {
      ctx.notify(errorLines(error, ctx.lang, ctx.t, ctx).join(" "), "error");
    } finally {
      button.disabled = false;
    }
  });
  button.addEventListener("click", () => signOut());
  return button;
}

// The product mark: a link home inside the frame, plain on the sign-in page.
export function brand(t, tag = "a") {
  const attrs = tag === "a" ? { href: hrefFor("workspace") } : {};
  return h(
    tag,
    { class: "wb-brand", attrs },
    h("span", { class: "wb-brand-mark" }, icon("brand")),
    h("span", { class: "wb-brand-name" }, "DiAGRI", h("small", { text: t("app.subtitle") })),
  );
}

export function sidebar(ctx, nav) {
  const entry = ctx.me && ctx.me.entry ? ctx.me.entry : "unknown";
  const zone = (ctx.me && ctx.me.timezone) || "UTC";
  const entryText = labelOr(ctx.t, "entry", entry);
  return h(
    "aside",
    { class: "wb-sidebar" },
    brand(ctx.t),
    nav,
    h(
      "details",
      { class: ["wb-entry", `wb-entry-${entry}`] },
      h(
        "summary",
        { class: "wb-entry-summary", attrs: { title: `${ctx.t("entry.label")}: ${entryText} · ${ctx.t("frame.timezone")}: ${zone}` } },
        h("span", { class: "wb-entry-dot", attrs: { "aria-hidden": "true" } }),
        h("strong", { class: "wb-entry-mode", text: entryText }),
        h("span", { class: "wb-entry-sep", attrs: { "aria-hidden": "true" }, text: "·" }),
        h("strong", { class: "wb-entry-zone", text: zone }),
      ),
      h("p", { class: "wb-entry-note", text: ctx.t("entry.onsiteHint") }),
    ),
  );
}

const TABBAR_PAGES = ["workspace", "environment", "projects", "inbox"];

function bottomTabBar(t, me) {
  const byPage = new Map(navItems(me).map((item) => [item.page, item]));
  const links = new Map();
  const items = TABBAR_PAGES.filter((page) => byPage.has(page)).map((page) => {
    const item = byPage.get(page);
    const link = h(
      "a",
      { class: "wb-tabbar-link", attrs: { href: hrefFor(item.page) } },
      icon(item.page),
      h("span", { class: "wb-tabbar-label", text: t(`nav.${item.page}`) }),
    );
    links.set(item, link);
    return link;
  });
  const bar = h("nav", { class: "wb-tabbar", attrs: { "aria-label": t("nav.tabbar") } }, items);
  return { bar, tabLinks: links };
}

function topBar(ctx, crumbs, themeControl) {
  const operator = ctx.me && ctx.me.operator ? ctx.me.operator : "";
  return h(
    "header",
    { class: "wb-topbar" },
    h("nav", { class: "wb-crumbs", attrs: { "aria-label": ctx.t("nav.breadcrumb") } }, crumbs),
    h(
      "div",
      { class: "wb-topbar-tools" },
      themeControl,
      languageSwitch(ctx),
      h("span", { class: "wb-operator" }, h("span", { class: "sr-only", text: ctx.t("nav.signedInAs") }), operator),
      signOutButton(ctx),
    ),
  );
}

function crumbItem(item, isLast) {
  if (isLast || !item.href) {
    return h("li", {}, h("span", { attrs: { "aria-current": isLast ? "page" : null }, text: item.label }));
  }
  return h("li", {}, h("a", { attrs: { href: item.href }, text: item.label }));
}

function skipLink(ctx, main) {
  const focusMain = (event) => {
    event.preventDefault();
    main.focus();
  };
  return h("a", { class: "skip-link", attrs: { href: "#wb-main" }, on: { click: focusMain }, text: ctx.t("nav.skip") });
}

// Beyond the contract it also returns setActive(page) and setTheme(theme) for main.js.
export function shell(ctx) {
  const { nav, links, counts, moreDetails, moreAlertsBadge, secondaryItems } = navigation(ctx.t, ctx.me);
  const { bar: tabbar, tabLinks } = bottomTabBar(ctx.t, ctx.me);
  const themeControl = themeSwitch(ctx);
  const crumbs = h("ol", {});
  const main = h("main", { class: "wb-main", attrs: { id: "wb-main", tabindex: "-1" } });
  const root = h(
    "div",
    { class: "wb-shell" },
    skipLink(ctx, main),
    sidebar(ctx, nav),
    h("div", { class: "wb-body" }, topBar(ctx, crumbs, themeControl), main),
    tabbar,
  );
  const setBreadcrumbs = (items) => {
    clear(crumbs);
    items.forEach((item, index) => crumbs.append(crumbItem(item, index === items.length - 1)));
  };
  const setCounts = (values) => {
    for (const [key, badge] of counts) {
      const value = values ? values[key] : null;
      badge.textContent = Number.isFinite(value) && value > 0 ? String(value) : "";
      badge.hidden = !badge.textContent;
    }
    const alertsCount = values ? values.alerts : null;
    moreAlertsBadge.textContent = Number.isFinite(alertsCount) && alertsCount > 0 ? String(alertsCount) : "";
    moreAlertsBadge.hidden = !moreAlertsBadge.textContent;
  };
  const setActive = (page) => {
    let inSecondary = false;
    for (const [item, link] of [...links, ...tabLinks]) {
      const active = item.page === page || (item.also || []).includes(page);
      if (active) {
        link.setAttribute("aria-current", "page");
        if (secondaryItems.includes(item)) inSecondary = true;
      } else {
        link.removeAttribute("aria-current");
      }
    }
    if (moreDetails && inSecondary) moreDetails.open = true;
  };
  const setTheme = (theme) => {
    if (themeControl && typeof themeControl.syncTheme === "function") themeControl.syncTheme(theme);
  };
  return { root, main, setBreadcrumbs, setCounts, setActive, setTheme };
}
