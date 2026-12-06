import { defineConfig } from "astro/config";

export default defineConfig({
  site: "https://livery.sh",
  output: "static",
  build: {
    assets: "_astro",
  },
});
