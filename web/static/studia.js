// Studia's page. Each part lives in app/, listed here in the order the page was written in; this file adds the
// page-wide click handlers in their order and starts the page.
import "./app/base.js";
import "./app/api.js";
import "./app/sidebar.js";
import "./app/motion.js";
import "./app/units.js";
import "./app/admin.js";
import "./app/board.js";
import "./app/views.js";
import "./app/account.js";
import "./app/issues.js";
import "./app/adapt.js";
import "./app/settings.js";
import "./app/course.js";
import "./app/player.js";
import "./app/jobs.js";
import "./app/login.js";
import "./app/input.js";
import "./app/router.js";
import { confirmClick } from "./app/api.js";
import { closeFacet } from "./app/admin.js";
import { pageClick } from "./app/input.js";
import { boot } from "./app/router.js";

// A risky button's first press only arms it (data-confirm): its handler goes first, in the capture phase, so it can
// stop the click before the button's own handler or any other sees it.
document.addEventListener("click", confirmClick, true);
document.addEventListener("click", closeFacet, true);  // before the click's own handler repaints the page
document.addEventListener("keydown", closeFacet);
document.addEventListener("click", pageClick);
boot();
