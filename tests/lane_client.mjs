// The client's dev server for one lane of tests/run_all.sh: the real vite.config.js, with its
// own port and cache folder so lanes (and your own `npm run dev`) don't share one.
// Usage: node lane_client.mjs <client dir> <port> <cache dir>
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const [client, port, cacheDir] = process.argv.slice(2);
process.chdir(client);
const { createServer } = await import(pathToFileURL(path.join(client, 'node_modules/vite/dist/node/index.js')));
const server = await createServer({
  root: client, configFile: path.join(client, 'vite.config.js'), cacheDir, logLevel: 'warn',
  server: { host: 'localhost', port: Number(port), strictPort: true, hmr: false, watch: null },
});
await server.listen();
