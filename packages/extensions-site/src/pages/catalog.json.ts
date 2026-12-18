import type { APIRoute } from "astro";
import { CORE_TAGS, loadExtensionsCatalog } from "../lib/catalog";

export const GET: APIRoute = () => {
  const extensions = loadExtensionsCatalog();
  const body = JSON.stringify(
    {
      schema_version: 1,
      core_tags: CORE_TAGS,
      extensions,
    },
    null,
    2,
  );
  return new Response(body + "\n", {
    headers: {
      "Content-Type": "application/json; charset=utf-8",
    },
  });
};
