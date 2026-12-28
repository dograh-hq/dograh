import { FlatCompat } from "@eslint/eslintrc";
import simpleImportSort from "eslint-plugin-simple-import-sort";
import unusedImports from "eslint-plugin-unused-imports";
import { dirname } from "path";
import { fileURLToPath } from "url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);

const compat = new FlatCompat({
  baseDirectory: __dirname,
});

const eslintConfig = [
  // Ignore auto-generated hey-api client files
  { ignores: ["src/client/client/", "src/client/core/", "src/client/client.gen.ts", "src/client/sdk.gen.ts", "src/client/types.gen.ts", "src/client/index.ts", "src/enterprise/client/", "src/ee/client/", "src/app/(cloud)/_client/"] },
  ...compat.extends("next/core-web-vitals", "next/typescript"),
  {
    plugins: {
      "simple-import-sort": simpleImportSort,
      "unused-imports": unusedImports,
    },
    rules: {
      /* formatting / layout */
      "no-multiple-empty-lines": ["error", { max: 2, maxBOF: 1, maxEOF: 1 }],
      "eol-last": ["error", "always"],
      "no-trailing-spaces": "error",

      /* imports */
      "simple-import-sort/imports": "error",
      "simple-import-sort/exports": "error",
      "unused-imports/no-unused-imports": "error",
      "unused-imports/no-unused-vars": ["warn", { vars: "all", args: "after-used" }],

      /* crypto.randomUUID only exists in secure contexts (HTTPS or localhost), so it
         crashes self-hosted installs opened over a LAN IP or 0.0.0.0. */
      "no-restricted-properties": ["error", {
        property: "randomUUID",
        message: "Use createUuid() from @/lib/uuid: crypto.randomUUID is undefined on non-HTTPS origins such as a LAN IP or 0.0.0.0.",
      }],
    },
    languageOptions: {
      sourceType: "module",
      ecmaVersion: "latest"
    }
  },
  // The helper itself is the one place allowed to touch crypto.randomUUID.
  {
    files: ["src/lib/uuid.ts"],
    rules: { "no-restricted-properties": "off" },
  },
  // src/ee is the separately licensed Enterprise UI. Everything else uses it
  // through its entry point only, so that file lists the whole surface the
  // open-source UI depends on.
  {
    files: ["src/**/*.{ts,tsx}"],
    ignores: ["src/ee/**"],
    rules: {
      "no-restricted-imports": ["error", {
        patterns: [{
          group: ["@/ee/*", "**/ee/*"],
          message: "Import Enterprise UI from \"@/ee\" (src/ee/index.ts), not from a file inside it.",
        }],
      }],
    },
  },
];

export default eslintConfig;
