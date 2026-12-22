import { fileURLToPath } from 'node:url';
import path from 'node:path';

import mdx from '@astrojs/mdx';
import { defineConfig } from 'astro/config';

const here = path.dirname(fileURLToPath(import.meta.url));
// Written by build.py: release.json and the files published as they are.
const data = path.resolve(here, process.env.SITE_DATA ?? 'generated');

export default defineConfig({
  site: 'https://nntin.xyz',
  base: '/pi-forge',
  trailingSlash: 'always',
  publicDir: path.join(data, 'public'),
  outDir: path.resolve(here, process.env.SITE_OUT ?? '../public'),
  integrations: [mdx()],
  markdown: { syntaxHighlight: false },
  vite: {
    resolve: { alias: { 'virtual:release': path.join(data, 'release.json') } },
  },
});
