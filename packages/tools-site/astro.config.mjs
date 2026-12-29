import fs from "node:fs";
import path from "node:path";
import { defineConfig } from "astro/config";

const localIndexDir = path.resolve(import.meta.dirname, "../../docs/tools");

/** Serve local docs/tools/ during `astro dev` / `astro preview` for live offline testing. */
function serveLocalStrongroomIndex() {
  const middleware = (req, res, next) => {
    const rawUrl = (req.url || "").split("?")[0];
    const allowed =
      rawUrl === "/pointer.cbor" ||
      rawUrl === "/keys.cbor" ||
      rawUrl === "/listing.cbor" ||
      rawUrl === "/strongroom.cbor" ||
      rawUrl === "/catalog.json" ||
      rawUrl === "/THIRD-PARTY-LICENSES" ||
      rawUrl.startsWith("/objects/");
    if (!allowed) return next();
    const target = path.resolve(localIndexDir, "." + rawUrl);
    if (!target.startsWith(localIndexDir) || !fs.existsSync(target) || !fs.statSync(target).isFile()) {
      return next();
    }
    const contentType =
      rawUrl === "/THIRD-PARTY-LICENSES"
        ? "text/plain; charset=utf-8"
        : rawUrl.endsWith(".cbor")
          ? "application/cbor"
          : "application/json; charset=utf-8";
    res.setHeader("Content-Type", contentType);
    fs.createReadStream(target).pipe(res);
  };
  return {
    name: "local-strongroom-index",
    configureServer(server) {
      server.middlewares.use(middleware);
    },
    configurePreviewServer(server) {
      server.middlewares.use(middleware);
    },
  };
}

export default defineConfig({
  site: "https://tools.livery.sh",
  output: "static",
  build: {
    assets: "_astro",
  },
  vite: {
    resolve: {
      alias: {
        "@livery/chrome": path.resolve(import.meta.dirname, "../website/src/chrome"),
      },
    },
    plugins: [serveLocalStrongroomIndex()],
  },
});
