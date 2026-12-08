/**
 * Lazy chunks are requested at high fetch priority.
 *
 * A script tag webpack inserts for a lazy chunk is a low-priority request.
 * During a folder scan the page's slow calls kept it from starting: the
 * D3Renderer chunk waited 13.8 s, and no diagram can start without it,
 * while requests sent after it at high priority were answered in under a
 * second.
 *
 * Exercised end to end: the real craco hook configures a real webpack build
 * of a two-file project, and the emitted runtime is inspected.
 *
 * @jest-environment node
 */
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

const FRONTEND = path.join(__dirname, '..', '..', '..');
// eslint-disable-next-line @typescript-eslint/no-var-requires
const craco = require(path.join(FRONTEND, 'craco.config.js'));
// eslint-disable-next-line @typescript-eslint/no-var-requires
const webpack = require(path.join(FRONTEND, 'node_modules/webpack'));

function buildThroughCraco(): Promise<string> {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'ziya-fetch-priority-'));
    fs.writeFileSync(path.join(dir, 'lazy.js'), 'export default () => 1;\n');
    fs.writeFileSync(path.join(dir, 'index.js'), "import('./lazy.js').then(m => m.default());\n");
    const cfg = craco.webpack.configure({
        mode: 'development', devtool: false, context: dir, entry: './index.js',
        output: { path: path.join(dir, 'out'), filename: 'main.js', chunkFilename: '[name].chunk.js' },
        module: { rules: [] }, resolve: {}, plugins: [],
    });
    return new Promise((resolve, reject) => webpack(cfg, (err: any, stats: any) => {
        try {
            if (err || stats.hasErrors()) {
                reject(err || new Error(stats.toString('errors-only')));
                return;
            }
            resolve(fs.readFileSync(path.join(dir, 'out', 'main.js'), 'utf8'));
        } finally {
            fs.rmSync(dir, { recursive: true, force: true });
        }
    }));
}

describe('lazy chunk fetch priority', () => {
    let main = '';
    beforeAll(async () => {
        main = await buildThroughCraco();
    }, 120000);

    it('builds a bundle that loads a lazy chunk (positive control)', () => {
        expect(main).toMatch(/__webpack_require__\.e\(\/\*! import\(\) \*\/ "[^"]+"/);
    });

    it('import() asks for the chunk at high priority', () => {
        expect(main).toMatch(/__webpack_require__\.e\(\/\*! import\(\) \*\/ "[^"]+", "high"\)/);
    });

    it('the chunk loader puts that priority on the script tag', () => {
        expect(main).toMatch(/setAttribute\("fetchpriority", fetchPriority\)/);
    });

    it('keeps parser options that were set before the hook ran', () => {
        const cfg = craco.webpack.configure({
            mode: 'development',
            module: { rules: [], parser: { javascript: { importMeta: false }, asset: { dataUrlCondition: { maxSize: 1 } } } },
            resolve: {}, plugins: [],
        });
        expect(cfg.module.parser.javascript).toEqual({ importMeta: false, dynamicImportFetchPriority: 'high' });
        expect(cfg.module.parser.asset).toEqual({ dataUrlCondition: { maxSize: 1 } });
    });
});
