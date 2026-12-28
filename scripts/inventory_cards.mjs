// Exercise the same pure model as the canvas. No project JavaScript runs.
import {readFileSync} from "node:fs";
import {parseWireframe} from "../distr/gui/web/static/development/planning/wireframe.js";
import {buildIfaceModel} from "../distr/gui/web/static/development/planning/iface-model.js";

const {sitemap, source} = JSON.parse(readFileSync(0, "utf8"));
const {nodes, hidden, orphans} = buildIfaceModel({
    sitemap, source, screens: parseWireframe(source).screens || []
});
const cards = nodes.map(({key, route, kind, lane, screenId, method}) =>
    ({key, route: route || "", kind, lane, screenId, method}));
console.log(JSON.stringify({cards, hidden: hidden.length, orphans: orphans.length}));
