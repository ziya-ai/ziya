const path = require('path');
const webpack = require('webpack');

module.exports = {
  webpack: {
    configure: (webpackConfig) => {
      webpackConfig.module.rules.push({
        test: /\.m?js$/,
        resolve: {
          fullySpecified: false,
        },
      });

      // Lazy chunks load at high fetch priority.  A script tag webpack
      // inserts is a low-priority request, and during a folder scan it was
      // not started while the page's slow calls were in flight (/bench,
      // /api/default-included-folders, the 1 Hz progress polls): the
      // D3Renderer chunk waited 13.8 s and no diagram could start, while
      // requests sent after it at high priority were answered in under a
      // second.  lazyChunkFetchPriority.test.ts builds through this hook.
      webpackConfig.module.parser = {
        ...(webpackConfig.module.parser || {}),
        javascript: {
          ...((webpackConfig.module.parser || {}).javascript || {}),
          dynamicImportFetchPriority: 'high',
        },
      };

      // satellite.js re-exports an optional WASM bulk propagator whose
      // runtimes dynamically import '#wasm-single-thread' /
      // '#wasm-multi-thread' (Emscripten builds that contain
      // import("node:module")).  Webpack bundles every dynamic import, so the
      // build failed with UnhandledSchemeError on "node:module".  The orbit
      // plugin uses only the pure-JS SGP4 path (twoline2satrec / propagate),
      // so skip those two imports; calling the WASM runtime would reject with
      // "Cannot find module" instead of breaking the build.
      webpackConfig.plugins = webpackConfig.plugins || [];
      // Scope the close watchdog to rc-dialog (including static Modal.confirm),
      // not every animation in antd. Keep the adapter's own rc-motion import real.
      webpackConfig.plugins.push(new webpack.NormalModuleReplacementPlugin(/^rc-motion$/, resource => {
        if (/[\\/]rc-dialog[\\/]/.test(resource.context)) {
          resource.request = path.resolve(__dirname, 'src/utils/DialogMotion.tsx');
        }
      }));
      webpackConfig.plugins.push(new webpack.IgnorePlugin({
        resourceRegExp: /^#wasm-(single|multi)-thread$/,
        contextRegExp: /[\\/]satellite\.js[\\/]/,
      }));

      // vexflow (music notation) is an OPTIONAL dependency — see
      // optionalDependencies in package.json.  If it isn't installed,
      // webpack's normal behavior is to fail the ENTIRE build the moment
      // any module does `import('vexflow')`, even though the only affected
      // feature is music notation rendering.  Alias it to a tiny stub in
      // that case so the build succeeds; the stub throws a clear,
      // actionable error at the point of use (caught by both the inline
      // codespan renderer and the fenced-block plugin's error panel).
      let vexflowInstalled = true;
      try {
        require.resolve('vexflow');
      } catch {
        vexflowInstalled = false;
      }
      if (!vexflowInstalled) {
        webpackConfig.resolve = webpackConfig.resolve || {};
        webpackConfig.resolve.alias = {
          ...(webpackConfig.resolve.alias || {}),
          vexflow: path.resolve(__dirname, 'src/utils/d3Plugins/vexflowStub.js'),
        };
        console.warn(
          '\n⚠️  vexflow not installed — music notation rendering will be ' +
          'disabled.\n   Run `npm install vexflow` to enable it.\n'
        );
      }

      // Profile build: emit source maps and keep React component names
      // readable in the browser profiler.  Activated by:
      //   npm run build:profile
      if (process.env.REACT_APP_PROFILE === 'true') {
        // 'source-map' produces full-fidelity maps with original file/line
        // info.  'hidden-source-map' is the CRA default (maps exist but
        // browsers can't find them without manual loading).
        webpackConfig.devtool = 'source-map';

        // Alias the production React scheduler to the profiling build so
        // component names and timings survive dead-code elimination.
        webpackConfig.resolve = webpackConfig.resolve || {};
        webpackConfig.resolve.alias = {
          ...(webpackConfig.resolve.alias || {}),
          'react-dom$': 'react-dom/profiling',
          'scheduler/tracing': 'scheduler/tracing-profiling',
        };
      }

      // Production: drop console.log / debug / trace.  ~1,500 log calls
      // shipped (vegaLitePlugin alone has 320), several on per-flush and
      // per-save paths; once DevTools has been opened the console keeps
      // every logged object alive for the page's lifetime, and
      // console.trace captures a stack per call.  pure_funcs drops only the
      // call: arguments with side effects are still evaluated.  warn,
      // error and info are kept -- the window.debug* helpers print through
      // console.info for that reason.
      //
      // pure_funcs drops a call only when its VALUE is unused and only when
      // it is the literal console.log: `m => console.log(m)` (returned) and
      // `debug ? console.log : noop` (aliased) both survive.  Write those
      // with a block body; consoleStripBuild.test.ts scans for both shapes.
      // Groups are stripped too: their logs are gone, so they'd print empty.
      if (webpackConfig.mode === 'production') {
        const STRIP = ['console.log', 'console.debug', 'console.trace',
          'console.group', 'console.groupCollapsed', 'console.groupEnd'];
        for (const plugin of (webpackConfig.optimization && webpackConfig.optimization.minimizer) || []) {
          // terser-webpack-plugin v5 keeps terserOptions here.
          const terserOptions = plugin && plugin.options && plugin.options.minimizer
            && plugin.options.minimizer.options;
          if (!terserOptions || plugin.constructor.name !== 'TerserPlugin') continue;
          const compress = terserOptions.compress && typeof terserOptions.compress === 'object'
            ? terserOptions.compress : {};
          terserOptions.compress = {
            ...compress,
            pure_funcs: Array.from(new Set([...(compress.pure_funcs || []), ...STRIP])),
          };
        }
      }

      return webpackConfig;
    },
  },
  jest: {
    configure: (jestConfig) => {
      // D3Renderer does `await import('d3')`, which resolves to d3's ESM
      // entry; jest cannot parse it without a transform. Use the UMD bundle
      // under test instead.
      jestConfig.moduleNameMapper = {
        ...(jestConfig.moduleNameMapper || {}),
        '^d3$': '<rootDir>/node_modules/d3/dist/d3.min.js',
      };
      // satellite.js ships ESM only ("type": "module", no CJS/UMD build), so
      // babel-jest must transform it like source.  Everything else in
      // node_modules stays untransformed, as in CRA's default.
      jestConfig.transformIgnorePatterns = [
        '[/\\\\]node_modules[/\\\\](?!satellite\\.js[/\\\\]).+\\.(js|jsx|mjs|cjs|ts|tsx)$',
        '^.+\\.module\\.(css|sass|scss)$',
      ];
      return jestConfig;
    },
  },
};
