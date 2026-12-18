import path from "node:path";
import { defineConfig } from "astro/config";

export default defineConfig({
  site: "https://extensions.livery.sh",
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
  },
});
