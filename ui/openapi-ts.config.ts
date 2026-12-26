import { defineConfig } from '@hey-api/openapi-ts';

// The spec comes from the code in this checkout, not from a running server:
// `npm run generate-client` (scripts/generate_ui_client.py) dumps it and passes
// its path here.
const input = process.env.OPENAPI_TS_INPUT;
if (!input) {
    throw new Error('Run `npm run generate-client`: it supplies the OpenAPI spec to generate from.');
}

export default defineConfig({
    input,
    output: process.env.OPENAPI_TS_OUTPUT || 'src/client',
    plugins: [{
        name: '@hey-api/client-fetch',
        runtimeConfigPath: process.env.OPENAPI_TS_RUNTIME_CONFIG || './src/lib/apiClient',
    }],
});
